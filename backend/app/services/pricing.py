"""
Preis-Aktualisierung über TCGdex (pricing.cardmarket, EUR).

Ersetzt die separate Cardmarket-OAuth-Integration als Primärquelle.
Die Preise kommen im Card-Objekt gratis mit – kein API-Key nötig.

Preisquelle (Setting `price_source`, Issue #12):
  - "30d_avg" (Default): 30-Tage-Durchschnitt (avg30, bisherige Logik)
  - "daily":             Tagespreis (avg1 = 1-Tages-Durchschnitt von TCGdex),
                         Fallback auf die avg30-Kette, wenn avg1 leer ist

Folierungs-Logik:
  - Holo-Variante besessen  → *-holo-Feld (Fallback auf Nicht-Holo)
  - Reverse OHNE echte Holo-Variante der Karte → ebenfalls *-holo-Kette
    (Cardmarkets -holo-Felder bepreisen die Foil-Variante = dort die Reverse,
    v1.7.3); Reverse MIT echter Holo-Variante + Normal → Basisfeld

Chinesische Karten (zh-tw) haben oft keine Preise → Feld NICHT auf 0 setzen,
sondern unverändert lassen.

Cardmarket-OAuth bleibt optionaler Fallback; die vier Credentials kommen aus
den AppSettings (DB, Settings-Seite) und erst als Fallback aus der ENV.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models.card import PokemonCard, PreisHistorie
from app.models.setting import AppSetting
from app.services import fx
from app.services.card_image_service import fetch_tcgdex_card, resolve_set_id
from app.services.catalog_lookup import catalog_row_for
from app.services.cardmarket import CardmarketCredentials
from app.services.zahlen import ist_nullpreis, preis_aus_fremddaten
from app.services.tcgdex import CardMarketPricing

log = logging.getLogger(__name__)

CARDMARKET_CREDENTIAL_KEYS = (
    "cardmarket_app_token",
    "cardmarket_app_secret",
    "cardmarket_access_token",
    "cardmarket_access_secret",
)


def _is_holo(folierung: Optional[str]) -> bool:
    """True, wenn die besessene Variante eine echte Holo (kein Reverse) ist."""
    if not folierung:
        return False
    f = folierung.lower()
    if "reverse" in f:
        return False
    return "holo" in f


def _kette_befund(eigen: str, *paare) -> tuple[Optional[float], bool]:
    """
    Der erste gültige Preis einer Kette aus (Produkt, Wert)-Paaren in fester
    Reihenfolge (#156 NA3). `eigen` ist das Produkt der Karte („holo" bei einer
    Holo-/Reverse-Karte), alles andere ein Ausweichprodukt (Normalpreis).
    - Fehlend (None, Nullpreis) darf auf das nächste Paar ausweichen, auch auf ein
      anderes Produkt (Holo-Karte ohne Holo-Preis → Normalpreis, wie bisher).
    - KAPUTT (Text, bool, NaN, negativ, über der Grenze) ist nicht „fehlt": hat das
      EIGENE Produkt einen kaputten Wert, gilt kein Wert eines ANDEREN Produkts
      (der Holo-Preis 12,50 € würde sonst zum Normalpreis 0,02 €); Werte desselben
      Produkts (avg30 → avg7 …) zählen weiter, der erste gültige gewinnt.

    Rückgabe (preis, kaputt) (#163): `kaputt` ist wahr, wenn KEIN Preis herauskam
    UND das eigene Produkt einen kaputten Wert hatte — „kaputt", nicht „fehlt". Der
    Aufrufer darf dann nicht auf eine andere Quelle oder Variante ausweichen (der
    $-Weg nähme bei Reverse ohne Reverse-$ den Normal-$ und überschriebe den guten
    Wert). Gilt unabhängig von der Reihenfolge: ist IRGENDEIN Wert des eigenen
    Produkts kaputt (auch ein späterer), gewinnt kein Wert eines anderen Produkts —
    ein gültiger Wert des eigenen Produkts darf es weiter (der erste gültige).
    """
    def gueltig(v) -> bool:
        return preis_aus_fremddaten(v, "cardmarket", _WERT_MAX, _WERT_MIN) is not None

    vorhanden = [(p, v) for p, v in paare if v is not None and not ist_nullpreis(v)]
    eigen_kaputt = any(p == eigen and not gueltig(v) for p, v in vorhanden)
    for produkt, v in vorhanden:
        if produkt != eigen and eigen_kaputt:
            continue   # kaputt ≠ fehlt: kein Ausweichen auf ein anderes Produkt
        if gueltig(v):
            return v, False
    return None, eigen_kaputt


def normalize_price_source(value: Optional[str]) -> str:
    """
    Normalisiert das Setting `price_source` auf die zwei gültigen Werte.
    "current" ist der Alt-Wert des früheren UI-Selects und zählt als "daily"
    (Feldtyp-Wechsel: Alt-Daten in allen Konsumenten abfangen).
    """
    if value and value.strip() in ("daily", "current"):
        return "daily"
    return "30d_avg"


def pick_cardmarket_price(
    cm: CardMarketPricing,
    folierung: Optional[str],
    price_source: str = "30d_avg",
    *,
    hat_echtes_holo: bool = True,
) -> Optional[Decimal]:
    """Nur der Preis von `pick_cardmarket_befund` (siehe dort)."""
    return pick_cardmarket_befund(cm, folierung, price_source, hat_echtes_holo=hat_echtes_holo)[0]


def pick_cardmarket_befund(
    cm: CardMarketPricing,
    folierung: Optional[str],
    price_source: str = "30d_avg",
    *,
    hat_echtes_holo: bool = True,
) -> tuple[Optional[Decimal], bool]:
    """
    Rückgabe (preis, kaputt): `kaputt` heißt, es gibt keinen Preis, weil das EIGENE
    Produkt der Karte einen kaputten Wert hat (#163) — nicht, weil er fehlt.

    Wählt den Preis je nach Folierung und Preisquelle:
      - "30d_avg": 30-Tage-Durchschnitt (bisherige Logik)
      - "daily":   Tagespreis avg1 (TCGdex-Feld `avg1` bzw. `avg1-holo`),
                   Fallback auf die 30d-Kette, wenn kein Tagespreis vorliegt

    Reverse-Holo (v1.7.3, empirisch verifiziert): Cardmarkets `-holo`-Felder
    bepreisen die FOIL-Variante der Karte. Existiert KEINE echte Holo-Variante
    (`hat_echtes_holo=False`, aus TCGdex `variants.holo`), ist die Foil-Variante
    die Reverse — dann gilt für Reverse-Folierungen die `-holo`-Kette (z. B.
    0,08 € statt 0,02 €). Mit echter Holo-Variante bleibt Reverse bei der
    Basis-Kette (der Reverse-Preis ist dort nicht separat verfügbar).
    """
    if cm is None:
        return None, False
    daily = normalize_price_source(price_source) == "daily"
    ist_reverse = bool(folierung) and "reverse" in folierung.lower()
    holo_kette = _is_holo(folierung) or (ist_reverse and not hat_echtes_holo)
    if holo_kette:
        # Panel-Fixes v1.7.3: (a) trend(_holo) als letzte Rettung anhängen —
        # sonst endete eine Karte mit NUR trend-Daten preislos, obwohl die
        # Basis-Kette sie früher bepreiste; (b) im daily-Modus stehen ALLE
        # Foil-Werte vor dem Normal-Tagespreis avg1 — sonst gewänne der
        # Normal-Tagespreis (0,02 €) über den Foil-30d-Wert (0,08 €) und der
        # Reverse-Fix wäre für daily-Nutzer wirkungslos.
        chain_30d = (("holo", cm.avg30_holo), ("n", cm.avg30), ("holo", cm.avg7_holo), ("n", cm.avg7),
                     ("n", cm.avg), ("holo", cm.trend_holo), ("n", cm.trend))
        if daily:
            val, kaputt = _kette_befund(
                "holo", ("holo", cm.avg1_holo), ("holo", cm.avg30_holo), ("holo", cm.avg7_holo),
                ("n", cm.avg1), ("n", cm.avg30), ("n", cm.avg7), ("n", cm.avg),
                ("holo", cm.trend_holo), ("n", cm.trend))
        else:
            val, kaputt = _kette_befund("holo", *chain_30d)
    else:
        chain_30d = (("n", cm.avg30), ("n", cm.avg7), ("n", cm.avg), ("n", cm.trend))
        val, kaputt = (_kette_befund("n", ("n", cm.avg1), *chain_30d) if daily
                       else _kette_befund("n", *chain_30d))
    if val is None:
        return None, kaputt
    return Decimal(str(val)), False


def _setting_value(db: Session, key: str) -> str:
    row = db.get(AppSetting, key)
    return (row.value or "").strip() if row else ""


def get_price_source(db: Session) -> str:
    """Liest das Setting `price_source` aus der DB (Default "30d_avg")."""
    return normalize_price_source(_setting_value(db, "price_source"))


def get_cardmarket_credentials(db: Session) -> Optional[CardmarketCredentials]:
    """
    Löst die vier Cardmarket-OAuth-Credentials auf: je Feld zuerst das
    AppSetting aus der DB (Settings-Seite), erst dann die ENV (.env/Config).
    None, wenn nicht alle vier Werte vorhanden sind.
    """
    values = [
        _setting_value(db, key) or (getattr(settings, key, "") or "").strip()
        for key in CARDMARKET_CREDENTIAL_KEYS
    ]
    if not all(values):
        return None
    return CardmarketCredentials(*values)


# Dritter Zustand neben True/False in der Rückgabe von `_price_for_card` (#163): die
# €-Quelle ist da, aber der Wert des eigenen Produkts (oder das Preisobjekt, oder ein
# Variantenflag) ist KAPUTT. Folgen für den Preislauf: kein OAuth-Fallback, $ nur
# derselben Variante. Plain True/False bleiben wie bisher (geprüft / Ausfall).
EUR_KAPUTT = "kaputt"


async def _price_for_card(
    db: Session, card: PokemonCard, price_source: str = "30d_avg"
) -> tuple[Optional[Decimal], bool | str]:
    """
    Holt den Cardmarket-Preis für eine Karte über TCGdex.

    Rückgabe (preis, eur_geprueft): eur_geprueft=EUR_KAPUTT heißt, die Quelle ist da,
    aber ihr Wert für das EIGENE Produkt der Karte ist kaputt (#163, siehe unten);
    eur_geprueft=False heißt, die €-Quelle war
    NICHT erreichbar (TCGdex-Ausfall/kaputte Referenz) — der Aufrufer darf dann
    nicht auf den $-Fallback ausweichen, sonst würde ein transienter Ausfall
    die ganze Sammlung still auf $-Basis umbewerten (Panel-Fund). Ist die
    Quelle da, aber kaputt (#163: ein Wert des eigenen Produkts, das Preisobjekt
    oder ein Variantenflag), ist es EUR_KAPUTT: kaputt ≠ fehlt — kein OAuth-Fallback
    (er sucht ohne Folierung) und vom $-Weg nur die Variante der Karte selbst (bei
    Reverse ohne Reverse-$ bleibt der alte Wert, nie der Normal-$). Ein echtes
    „€ fehlt" geht weiter auf den $-Weg (eur_geprueft=True). Eine Karte
    ohne auflösbares Set gilt als geprüft: dort GIBT es keine €-Quelle.
    """
    set_id = card.set_id
    if not set_id:
        # set_id liegt evtl. noch nicht an der Karte – über das Set auflösen
        set_id = resolve_set_id(db, card.set_edition)
    if not set_id:
        return None, True
    tc = await fetch_tcgdex_card(set_id, card.karten_nr, card.sprache)
    if tc is None:
        return None, False   # Ausfall/nicht auffindbar → NICHT auf $ ausweichen
    if tc.pricing and tc.pricing.cardmarket_kaputt:
        return None, EUR_KAPUTT   # #163: Preisobjekt da, aber kein Objekt → kaputt, nicht fehlt
    if not tc.pricing or not tc.pricing.cardmarket:
        return None, True    # Karte da, aber ohne Cardmarket-€ (typisch JP)
    # Reverse-Semantik: ohne echte Holo-Variante sind die -holo-Felder der
    # Reverse-Preis (v1.7.3). FEHLT das variants-Objekt ganz → konservativ wie
    # bisher (Basis-Kette); ein vorhandenes variants ohne holo=True gilt als
    # „kein echtes Holo" (TCGdex liefert die Flags vollständig mit).
    # #163: Die Kettenwahl hängt NUR bei einer Reverse-Folierung am Flag `holo`
    # (`hat_echtes_holo`). Ist genau dieses Flag kaputt, ist die Wahl unsicher; jedes
    # andere kaputte Flag (normal, firstEdition, reverse) ändert die Kette nicht — dann
    # wird der € wie vor dem Slice geschrieben.
    if (tc.variants is not None and "holo" in tc.variants.kaputt_flags
            and "reverse" in (card.folierung or "").lower()):
        return None, EUR_KAPUTT
    hat_holo = bool(tc.variants.holo) if tc.variants else True
    preis, kaputt = pick_cardmarket_befund(tc.pricing.cardmarket, card.folierung, price_source,
                                           hat_echtes_holo=hat_holo)
    return preis, (EUR_KAPUTT if kaputt else True)


def convert_usd_eur(usd: Decimal, rate: Decimal) -> Decimal:
    """$ → € mit Tageskurs, kaufmännisch auf Cent gerundet (pur, unit-testbar).

    Decimal(str(…)) wie in pick_cardmarket_price: schützt vor stiller
    float-Binärdarstellung, falls ein Aufrufer je einen float durchreicht.
    """
    return (Decimal(str(usd)) * Decimal(str(rate))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP)


# Zulässiger Wertebereich für wert_eur (Numeric(8,2)). Preise außerhalb sind
# Datenfehler (0/negativ) oder würden den Commit des GANZEN Laufs sprengen
# (Überlauf → Rollback aller Karten) — beides überspringen (Panel-Fund).
_WERT_MIN = Decimal("0.01")
_WERT_MAX = Decimal("999999.99")


def _wert_plausibel(price: Decimal) -> bool:
    return _WERT_MIN <= price <= _WERT_MAX


def _usd_quelle(rate: Optional[Decimal], variante: Optional[str]) -> str:
    """
    Quellen-String für den Preisverlauf: „tcgplayer-usd@<kurs>[/<variante>]".
    Kurs UND Variante gehören zum BEWERTUNGSZEITPUNKT — das UI liest sie von
    hier, statt die inzwischen am Formular eingestellte Variante zu behaupten
    (v1.8.2, Panel-Fund).
    """
    return f"tcgplayer-usd@{rate}" + (f"/{variante}" if variante else "")


# Maximalalter des gecachten $-Preises für den Fallback. JP-Preise frischt der
# tägliche Sync auf; West-$ entsteht bislang nur beim Einmal-Enrich und kann
# beliebig alt sein — ein Monate alter Preis darf nicht als heutiger Wert in
# den Verlauf (Panel-Fund). Unparsebare/fehlende Stände gelten als zu alt.
_MAX_USD_STAND_TAGE = 30


def _usd_stand_frisch(stand: Optional[str]) -> bool:
    if not stand:
        return False
    try:
        dt = datetime.fromisoformat(stand.replace("Z", "+00:00"))
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    alter = datetime.now(timezone.utc) - dt
    if alter < -timedelta(days=1):
        return False   # #156 NA2: ein Stand in der Zukunft (Altdaten) ist nie „frisch"
    return alter.days <= _MAX_USD_STAND_TAGE


def _hat_muster_preisprodukt(card: PokemonCard) -> bool:
    """
    Pokéball-/Masterball-Muster haben EIGENE TCGplayer-Produkte (#63).
    RIEGEL (Panel-Fund): Muster zählt nur bei folierter Grundform — ein stale
    „muster" an einer Normal-Karte (UI-Wechsel zurück auf Normal) darf den
    Wert nicht auf den Muster-Preis reißen (12,78 € statt 0,02 €).
    """
    if "holo" not in (card.folierung or "").lower():
        return False
    m = (card.muster or "").lower()
    return "masterball" in m or "pokeball" in m or "pokéball" in m


def variant_usd(row: "TcgdexCatalog", folierung: Optional[str], muster: Optional[str],
                *, streng: bool = False) -> tuple[Optional[Decimal], str]:
    """
    Welcher gecachte TCGplayer-$-Preis gehört zur (Folierung, Muster)-Kombi?
    Rückgabe (Preis, Variantenschlüssel) — der Schlüssel benennt die Variante
    fürs UI („pokeball"/„masterball"/„holo"/„reverse"/„normal"), damit Anzeige
    und Bewertung dieselbe Wahrheit zeigen (v1.8.2):
      - Muster Pokéball/Masterball → Preis des Muster-PRODUKTS; KEIN Fallback
        auf andere Spalten (materiell anderes Produkt, $0.60/$12.78 vs $0.26).
      - echtes Holo → Holofoil-Subtyp; kein Fallback auf Normal (falsche Variante).
      - Reverse → Reverse-Subtyp, ersatzweise Normal (dokumentierte Näherung —
        JP-Produkte führen oft keinen Reverse-Subtyp).
      - Normal → Basispreis.
    Muster zählt nur bei folierter Grundform (Riegel wie in
    _hat_muster_preisprodukt — stale muster an Normal-Karten ignorieren).
    `streng` (#163): auch die „dokumentierte Näherung" Reverse → Normal entfällt — wer
    nach einem kaputten €-Wert den $ derselben Variante sucht, darf keine andere nehmen.
    """
    f = (folierung or "").lower()
    m = (muster or "").lower() if "holo" in f else ""
    if "masterball" in m:
        val, key = row.price_usd_masterball, "masterball"
    elif "pokeball" in m or "pokéball" in m:
        val, key = row.price_usd_pokeball, "pokeball"
    elif _is_holo(folierung):
        val, key = row.price_usd_holo, "holo"
    elif "reverse" in f:
        if row.price_usd_reverse is not None or streng:
            val, key = row.price_usd_reverse, "reverse"
        else:
            val, key = row.price_usd, "normal"   # dokumentierte Näherung
    else:
        val, key = row.price_usd, "normal"
    return (Decimal(str(val)) if val is not None else None), key


def _usd_from_catalog_mit_variante(
    db: Session, card: PokemonCard, *, streng: bool = False
) -> tuple[Optional[Decimal], Optional[str]]:
    """
    TCGplayer-$-Marktpreis aus dem Katalog-Cache, passend zur Variante der
    Karte (#63, Wahl siehe `variant_usd`) — plus deren Schlüssel, damit der
    Preisverlauf festhalten kann, WELCHE Variante den Wert erzeugt hat
    (v1.8.2, Panel-Fund: sonst behauptet das Label später die inzwischen am
    Kartenformular eingestellte Variante). None ohne Katalog-Referenz/-Preis
    oder wenn der Datenstand älter als _MAX_USD_STAND_TAGE ist.
    Case-toleranter Lookup (v1.7.3).
    """
    row = catalog_row_for(db, card.tcgdex_card_id)
    if row is None:
        return None, None
    if not _usd_stand_frisch(row.price_usd_updated):
        return None, None
    return variant_usd(row, card.folierung, card.muster, streng=streng)


def _usd_from_catalog(db: Session, card: PokemonCard) -> Optional[Decimal]:
    """Nur der Preis (siehe `_usd_from_catalog_mit_variante`)."""
    return _usd_from_catalog_mit_variante(db, card)[0]


async def refresh_prices_for_cards(db: Session, card_ids: list[int]) -> None:
    """
    Aktualisiert Preise für die angegebenen Karten und schreibt Preisverlauf in
    preis_historie. Preis-Kette (Owner-Entscheide 2026-08-11/12):
      0. Muster-Karten (Pokéball/Masterball, #63) ZUERST über ihr eigenes
         TCGplayer-Produkt ($ × EZB-Kurs) — Cardmarket kennt keine Muster-
         Preise, der Basis-€ läge um ein Vielfaches daneben ($12.78 vs 0,08 €).
         Ohne Muster-$ fällt die Karte in die normale Kette (Näherung).
      1. Cardmarket-€ über TCGdex (Folierungs-bewusst, v1.7.3)
      2. Cardmarket-OAuth-Fallback (optional, wie bisher)
      3. TCGplayer-$ aus dem Katalog-Cache, varianten-bewusst (#63: Holo-/
         Reverse-Subtyp bzw. Basis), mit EZB-Tageskurs in € umgerechnet
         (Quelle „tcgplayer-usd@<kurs>"). Greift NICHT, wenn die €-Quelle nur
         gerade ausgefallen ist.
    Karten ganz ohne Preis bleiben unverändert (kein 0-Wert). Session kommt
    injiziert (Kredo „testbar by default"); Hintergrund-Aufrufer nutzen
    database.run_with_session. Gemeinsame Routine für Cron UND /prices/refresh.
    """
    updated = 0
    usd_rate: Optional[Decimal] = None
    usd_rate_geholt = False  # Kurs nur einmal je Lauf holen (nicht je Karte)

    variante_zuletzt: Optional[str] = None   # Variante des letzten $-Treffers

    async def usd_in_eur(card: PokemonCard, streng: bool = False) -> Optional[Decimal]:
        """Varianten-$ der Karte in € (Kurs je Lauf gecacht); None wenn nicht
        bepreisbar (kein $/kein Kurs/außerhalb des Wertebereichs). Merkt die
        verwendete Variante für die Quellen-Angabe im Verlauf."""
        nonlocal usd_rate, usd_rate_geholt, variante_zuletzt
        usd, variante_zuletzt = _usd_from_catalog_mit_variante(db, card, streng=streng)
        # 0/negativ = Datenfehler in der Quelle, kein Preis (nie 0 schreiben)
        if usd is None or not usd.is_finite() or usd <= 0:
            return None
        if not usd_rate_geholt:
            usd_rate = await fx.usd_eur_rate()
            usd_rate_geholt = True
        if usd_rate is None:
            return None
        kandidat = convert_usd_eur(usd, usd_rate)
        if not _wert_plausibel(kandidat):
            log.warning("Karte %s: umgerechneter $-Preis %s außerhalb des "
                        "Wertebereichs – übersprungen.", card.id, kandidat)
            return None
        return kandidat

    try:
        price_source = get_price_source(db)
        for card_id in card_ids:
            card = db.get(PokemonCard, card_id)
            if not card:
                continue
            # #156 NA2 (R1): Die Preisfindung EINER Karte ist isoliert — ein Fehler dabei
            # (kaputte Fremddaten, Netz) lässt diese Karte ohne neuen Preis, nicht den
            # Lauf (vorher rollte er ALLE Karten zurück).
            try:
                quelle = "tcgdex-cardmarket"
                price: Optional[Decimal] = None
                eur_geprueft = True
                # Kette 0: Muster-Produktpreis hat Vorrang vor Cardmarket-Basis-€.
                if _hat_muster_preisprodukt(card):
                    price = await usd_in_eur(card)
                    if price is not None:
                        # Kurs UND Variante im Verlauf dokumentieren → die $-Basis
                        # bleibt auditierbar, auch wenn die Karte später umgestellt
                        # wird („tcgplayer-usd@0.8666/pokeball", v1.8.2).
                        quelle = _usd_quelle(usd_rate, variante_zuletzt)
                eur_kaputt = False
                if price is None:
                    price, eur_geprueft = await _price_for_card(db, card, price_source)
                    # #163: kaputter €-Wert ≠ fehlender; Stufen siehe EUR_KAPUTT
                    eur_kaputt = eur_geprueft == EUR_KAPUTT
                    if eur_kaputt:
                        eur_geprueft = True
                if price is None and not eur_kaputt:
                    # Der OAuth-Weg sucht nach Namen, ohne Folierung — bei kaputtem
                    # €-Wert würde er den Holo-Preis durch einen unfolierten ersetzen.
                    price = _cardmarket_oauth_fallback(db, card)
                    if price is not None:
                        quelle = "cardmarket-oauth"
                # $-Fallback NUR wenn die €-Quelle wirklich geprüft wurde (nicht
                # bei TCGdex-Ausfall). Varianten-Wahl (inkl. echtem Holo über den
                # Holofoil-Subtyp) übernimmt _usd_from_catalog (#63).
                # Bei kaputtem €-Wert nur der $ DERSELBEN Variante (streng): kein
                # Ausweichen auf eine andere (Reverse ohne Reverse-$ → alter Wert).
                if price is None and eur_geprueft:
                    price = await usd_in_eur(card, streng=eur_kaputt)
                    if price is not None:
                        quelle = _usd_quelle(usd_rate, variante_zuletzt)
            except Exception as exc:  # noqa: BLE001
                log.warning("Preisupdate: Karte %s ohne neuen Preis: %.200r", card_id, exc)
                continue
            if price is None:
                continue
            card.wert_eur = price
            card.wert_aktualisiert = datetime.utcnow()
            db.add(PreisHistorie(karte_id=card.id, wert_eur=price, quelle=quelle))
            updated += 1
        db.commit()
        log.info("Preisupdate (TCGdex, Quelle %s) abgeschlossen: %d/%d Karten aktualisiert",
                 price_source, updated, len(card_ids))
    except Exception as exc:
        log.error("Fehler beim Preisupdate: %s", exc)
        db.rollback()


async def refresh_sealed_prices(db: Session) -> None:
    """
    Auto-Wert für KATALOG-VERKNÜPFTE Sealed-Produkte (#46, Owner-Entscheid):
    TCGplayer-$ aus dem Sealed-Katalog × EZB-Tageskurs → wert_eur +
    wert_aktualisiert. Unverknüpfte (Freitext-)Produkte bleiben manuell.
    Dieselben Schutzplanken wie bei Karten: Frische-Guard, nie 0/negativ,
    Wertebereich, Kurs nur einmal je Lauf.
    """
    from app.models.sealed import SealedCatalog, SealedProduct

    linked = db.scalars(
        select(SealedProduct).where(SealedProduct.tcgplayer_product_id.isnot(None))
    ).all()
    if not linked:
        return
    # Katalogzeilen in EINER Query (kein N+1 je Produkt, Panel-Fund).
    rows_by_id = {r.product_id: r for r in db.scalars(
        select(SealedCatalog).where(SealedCatalog.product_id.in_(
            {p.tcgplayer_product_id for p in linked}))
    ).all()}
    usd_rate: Optional[Decimal] = None
    usd_rate_geholt = False
    updated = 0
    try:
        for product in linked:
            row = rows_by_id.get(product.tcgplayer_product_id)
            if row is None or row.price_usd is None:
                continue
            if not _usd_stand_frisch(row.price_usd_updated):
                log.debug("Sealed %s: $-Datenstand zu alt – übersprungen.", product.id)
                continue
            usd = Decimal(str(row.price_usd))
            if not usd.is_finite() or usd <= 0:   # NaN aus Altdaten (vor #156) wirft sonst im Vergleich
                continue
            if not usd_rate_geholt:
                usd_rate = await fx.usd_eur_rate()
                usd_rate_geholt = True
            if usd_rate is None:
                return  # ohne Kurs diesen Lauf auslassen (nächster Lauf holt nach)
            kandidat = convert_usd_eur(usd, usd_rate)
            if not _wert_plausibel(kandidat):
                log.warning("Sealed %s: umgerechneter $-Preis %s außerhalb des "
                            "Wertebereichs – übersprungen.", product.id, kandidat)
                continue
            product.wert_eur = kandidat
            product.wert_aktualisiert = datetime.utcnow()
            updated += 1
        db.commit()
        log.info("Sealed-Preisupdate: %d/%d verknüpfte Produkte aktualisiert.",
                 updated, len(linked))
    except Exception as exc:
        log.error("Fehler beim Sealed-Preisupdate: %s", exc)
        db.rollback()


def _cardmarket_oauth_fallback(db: Session, card: PokemonCard) -> Optional[Decimal]:
    """Optionaler Fallback auf die alte Cardmarket-OAuth-Integration."""
    creds = get_cardmarket_credentials(db)
    if creds is None:
        return None
    try:
        from app.services.cardmarket import _fetch_price
        return _fetch_price(card, creds)
    except Exception as exc:
        log.debug("Cardmarket-Fallback fehlgeschlagen für Karte %s: %s", card.id, exc)
        return None
