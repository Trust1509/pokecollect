import logging
import mimetypes
import os
from contextlib import asynccontextmanager

from urllib.parse import unquote_plus

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from sqlalchemy import text
from sqlalchemy.exc import DataError

from app.config import settings
from app.database import Base, engine, SessionLocal
from app.api.v1 import router as v1_router
from app.api.bild_spiegel import router as bild_spiegel_router
from app.services.cron import start_scheduler
from app.schemas._validators import _CONTROL_CHARS

logging.basicConfig(level=logging.INFO)

# Set-Stammdaten (code, name, max_card_nr)
# max_card_nr = reguläre Kartennummer-Obergrenze (ohne Secret Rares)
# Secret Rares / Full Arts können höhere Nummern haben – das ist korrekt
_SET_SEED = [
    # ── MEG-Generation (parallel zu SV) ──────────────────────────────────────
    ("MEG",  "Mega-Entwicklung",                   132),
    ("MEP",  "Mega-Promos",                        None),  # TCGdex: mep (ohne Bilder)
    ("PFL",  "Fatale Flammen",                     109),
    ("ASC",  "Erhabene Helden",                   None),  # ~130, noch nicht final
    ("OCH",  "Optimale Ordnung",                  None),  # ~130, noch nicht final
    ("WCH",  "Wachsendes Chaos",                  None),  # ~130, noch nicht final
    ("DNK",  "Dunkelnacht",                       None),  # unbekannt
    # ── Karmesin & Purpur / Scarlet & Violet ─────────────────────────────────
    ("SVI",  "Karmesin & Purpur",                  198),
    ("PAL",  "Entwicklungen in Paldea",            193),
    ("OBF",  "Obsidianflammen",                    197),
    ("MEW",  "Pokémon 151",                        165),
    ("151",  "Pokémon 151",                        165),
    ("151C", "Pokémon 151 (Chinesisch)",           165),  # TCGdex: sv03.5 (Bild via EN/DE-Fallback)
    ("PAR",  "Paradoxrift",                        182),
    ("PAF",  "Paldeas Schicksale",                  91),
    ("TEF",  "Gewalten der Zeit",                  162),
    ("TWM",  "Maskerade im Zwielicht",             167),
    ("SFA",  "Nebel der Sagen",                     64),
    ("SCR",  "Stellarkrone",                       142),
    ("SSP",  "Stürmische Funken",                  191),
    ("PRE",  "Prismatische Entwicklungen",         131),
    ("JTG",  "Reisegefährten",                    168),
    ("DRI",  "Ewige Rivalen",                      131),
    ("WHT",  "Weiße Flammen",                     None),  # ~100, noch nicht final
    ("BLK",  "Schwarze Blitze",                   None),  # ~100, noch nicht final
    ("SVE",  "SV Energie-Karten",                   30),
    ("SVP",  "Karmesin & Purpur Promos",          None),  # TCGdex: svp
    # ── Schwert & Schild / Sword & Shield ────────────────────────────────────
    ("SSH",  "Schwert & Schild",                   202),
    ("RCL",  "Clash der Rebellen",                 192),
    ("DAA",  "Flammende Finsternis",               189),
    ("CPA",  "Weg des Champs",                      73),
    ("VIV",  "Farbenschock",                       185),
    ("SHF",  "Glänzendes Schicksal",                73),
    ("BST",  "Kampfstile",                         163),
    ("CRE",  "Schaurige Herrschaft",               198),
    ("EVS",  "Drachenwandel",                      203),
    ("CEL",  "Celebrations",                        25),
    ("FST",  "Fusionsangriff",                     264),
    ("BRS",  "Strahlende Sterne",                  172),
    ("ASR",  "Astralglanz",                        189),
    ("PGO",  "Pokémon GO",                          78),
    ("LOR",  "Verlorener Ursprung",                196),
    ("SIT",  "Silberne Sturmwinde",                195),
    ("CRZ",  "Zenit der Könige",                   159),
    # ── Sonne & Mond / Sun & Moon ─────────────────────────────────────────────
    ("SUM",  "Sonne & Mond",                       149),
    ("GRI",  "Stunde der Wächter",                 145),
    ("BUS",  "Nacht in Flammen",                   147),
    ("SLG",  "Schimmernde Legenden",                73),
    ("CIN",  "Aufziehen der Sturmröte",            147),
    ("UPR",  "Ultra Prisma",                       173),
    ("FLI",  "Grauen der Lichtfinsternis",         131),
    ("CES",  "Sturm am Firmament",                 168),
    ("DRM",  "Majestät der Drachen",                70),
    ("LOT",  "Echo des Donners",                   214),
    ("TEU",  "Teams sind Trumpf",                  181),
    ("DET",  "Meisterdetektiv Pikachu",             18),
    ("UNB",  "Kräfte im Einklang",                 214),
    ("UNM",  "Bund der Gleichgesinnten",           236),
    ("HIF",  "Verborgenes Schicksal",               68),
    ("COS",  "Welten im Wandel",                   236),
    # ── X & Y ────────────────────────────────────────────────────────────────
    ("XY",   "X & Y",                              146),
    ("FLF",  "Flammenmeer",                        106),
    ("FFI",  "Fliegende Fäuste",                   111),
    ("PHF",  "Phantomkräfte",                      119),
    ("PRC",  "Protoschock",                        160),
    ("ROS",  "Drachenleuchten",                    108),
    ("AOR",  "Ewiger Anfang",                       98),
    ("BKT",  "Turbostart",                         162),
    ("BKP",  "Turbofieber",                        122),
    ("FCO",  "Schicksalsschmiede",                 124),
    ("STS",  "Dampfkessel",                        114),
    ("EVO",  "Evolution",                          113),
]


def _seed_sets():
    """Upsert: neuen Sets anlegen, bei bestehenden name+max_card_nr aktualisieren."""
    from app.models.pokemon_set import PokemonSet
    db = SessionLocal()
    try:
        for code, name, max_nr in _SET_SEED:
            existing = db.get(PokemonSet, code)
            if existing:
                existing.name = name
                existing.max_card_nr = max_nr
            else:
                db.add(PokemonSet(code=code, name=name, max_card_nr=max_nr))
        db.commit()
    finally:
        db.close()


def _run_light_migrations(lock_timeout: str | None = None):
    """
    Fügt neue Spalten zu bestehenden Tabellen hinzu (kein Alembic im Einsatz).
    create_all legt nur fehlende Tabellen an, ändert aber keine bestehenden.
    Idempotent dank ADD COLUMN IF NOT EXISTS (PostgreSQL).

    `lock_timeout` (#143): Jedes ALTER braucht ACCESS EXCLUSIVE — auch wenn es
    nichts zu tun gibt — und wartet sonst unbegrenzt auf jede fremde offene
    Transaktion, selbst eine nur lesende. Der Restore ruft das synchron auf der
    Ereignisschleife auf; hält eine Coroutine derselben Schleife (Preis-Abgleich)
    die Lesesperre, käme sie nie frei (vom Blind- und Gegenprüfer gemessen). Beim
    App-Start bleibt es ohne Grenze (dort läuft nichts parallel).
    """
    stmts = [
        # bild_karte_url kam historisch per SQL-Migration – hier abgesichert,
        # damit auch Alt-Installationen vollständig sind (create_all + diese
        # Light-Migrations sind die Quelle der Wahrheit, Issue #12).
        "ALTER TABLE pokemon_cards ADD COLUMN IF NOT EXISTS bild_karte_url TEXT",
        # CHECK-Constraints der früheren migrations/001_initial.sql (Datei
        # inzwischen entfernt) auf Alt-Installationen droppen: Die gültigen Werte
        # pflegt die API (schemas/card.py). Die alten Constraints kennen neuere
        # Werte nicht (z.B. "ACE SPEC Rare", "Shiny Rare", "Mega Hyper Rare")
        # und würden Inserts/Updates ablehnen.
        "ALTER TABLE pokemon_cards DROP CONSTRAINT IF EXISTS seltenheit_check",
        "ALTER TABLE pokemon_cards DROP CONSTRAINT IF EXISTS kartenversion_check",
        "ALTER TABLE pokemon_cards DROP CONSTRAINT IF EXISTS folierung_check",
        "ALTER TABLE pokemon_cards DROP CONSTRAINT IF EXISTS sprache_check",
        "ALTER TABLE pokemon_cards DROP CONSTRAINT IF EXISTS zustand_check",
        "ALTER TABLE pokemon_cards ADD COLUMN IF NOT EXISTS wunschliste BOOLEAN DEFAULT FALSE",
        "ALTER TABLE pokemon_cards ADD COLUMN IF NOT EXISTS prioritaet TEXT",
        "CREATE INDEX IF NOT EXISTS ix_pokemon_cards_wunschliste ON pokemon_cards (wunschliste)",
        "ALTER TABLE collection_cards ADD COLUMN IF NOT EXISTS position INTEGER",
        "ALTER TABLE collections ADD COLUMN IF NOT EXISTS binder_layout TEXT DEFAULT '3x3'",
        "ALTER TABLE collections ADD COLUMN IF NOT EXISTS binder_slots INTEGER",
        "ALTER TABLE pokemon_cards ADD COLUMN IF NOT EXISTS im_pokedex BOOLEAN NOT NULL DEFAULT FALSE",
        "CREATE INDEX IF NOT EXISTS ix_pokemon_cards_im_pokedex ON pokemon_cards (im_pokedex)",
        # ── TCGdex-Integration (v0.7.0) ──────────────────────────────────────
        # Set-Anreicherung
        "ALTER TABLE pokemon_sets ADD COLUMN IF NOT EXISTS set_id TEXT",
        "ALTER TABLE pokemon_sets ADD COLUMN IF NOT EXISTS name_en TEXT",
        "ALTER TABLE pokemon_sets ADD COLUMN IF NOT EXISTS series_id TEXT",
        "ALTER TABLE pokemon_sets ADD COLUMN IF NOT EXISTS card_count_official INTEGER",
        "ALTER TABLE pokemon_sets ADD COLUMN IF NOT EXISTS card_count_total INTEGER",
        "ALTER TABLE pokemon_sets ADD COLUMN IF NOT EXISTS logo_url TEXT",
        "ALTER TABLE pokemon_sets ADD COLUMN IF NOT EXISTS symbol_url TEXT",
        "CREATE INDEX IF NOT EXISTS ix_pokemon_sets_set_id ON pokemon_sets (set_id)",
        # Karten-Anreicherung (stabile TCGdex-Referenz + Varianten)
        "ALTER TABLE pokemon_cards ADD COLUMN IF NOT EXISTS tcgdex_card_id TEXT",
        "ALTER TABLE pokemon_cards ADD COLUMN IF NOT EXISTS set_id TEXT",
        "ALTER TABLE pokemon_cards ADD COLUMN IF NOT EXISTS dex_id INTEGER",
        "ALTER TABLE pokemon_cards ADD COLUMN IF NOT EXISTS illustrator TEXT",
        "ALTER TABLE pokemon_cards ADD COLUMN IF NOT EXISTS variants_normal BOOLEAN",
        "ALTER TABLE pokemon_cards ADD COLUMN IF NOT EXISTS variants_reverse BOOLEAN",
        "ALTER TABLE pokemon_cards ADD COLUMN IF NOT EXISTS variants_holo BOOLEAN",
        "ALTER TABLE pokemon_cards ADD COLUMN IF NOT EXISTS variants_firstedition BOOLEAN",
        "CREATE INDEX IF NOT EXISTS ix_pokemon_cards_tcgdex_card_id ON pokemon_cards (tcgdex_card_id)",
        # Originalfoto (ungeschnitten) zusätzlich zum Zuschnitt aufbewahren (v0.9.10)
        "ALTER TABLE pokemon_cards ADD COLUMN IF NOT EXISTS bild_original_pfad TEXT",
        # First Edition — eigenes Ja/Nein je besessener Karte (#25)
        "ALTER TABLE pokemon_cards ADD COLUMN IF NOT EXISTS erste_edition BOOLEAN NOT NULL DEFAULT FALSE",
        # Persönlicher Einstand: Kaufpreis + Kaufdatum (#26)
        "ALTER TABLE pokemon_cards ADD COLUMN IF NOT EXISTS kaufpreis_eur NUMERIC(8,2)",
        "ALTER TABLE pokemon_cards ADD COLUMN IF NOT EXISTS kaufdatum DATE",
        # ── Set-Sammlungen / Sammelziele (Issue #16) ─────────────────────────
        # Die neue Tabelle collection_soll legt create_all an (models/collection.py);
        # hier nur die additiven Spalten auf der bestehenden collections-Tabelle.
        "ALTER TABLE collections ADD COLUMN IF NOT EXISTS typ TEXT DEFAULT 'frei'",
        "ALTER TABLE collections ADD COLUMN IF NOT EXISTS ziel_set_id TEXT",
        "ALTER TABLE collections ADD COLUMN IF NOT EXISTS ziel_folierung TEXT",
        "ALTER TABLE collections ADD COLUMN IF NOT EXISTS ziel_sprache TEXT",
        "ALTER TABLE collections ADD COLUMN IF NOT EXISTS ziel_master_set BOOLEAN DEFAULT FALSE",
        # Pokémon TCG Pocket (serie 'tcgp') ist rein digital → aus Katalog & Sets
        # entfernen, falls früher synchronisiert. Reihenfolge: erst Katalog (die
        # Subquery braucht die Set-Zeilen), dann die Sets selbst. Der Sync legt
        # sie danach nicht mehr an (services/tcgdex.EXCLUDED_SERIES).
        "DELETE FROM tcgdex_catalog WHERE set_id IN (SELECT set_id FROM pokemon_sets WHERE series_id = 'tcgp')",
        "DELETE FROM pokemon_sets WHERE series_id = 'tcgp'",
        # Einmalmigration: erste besessene Karte je Pokédex-Nr. automatisch als Pokédex-Vertreter setzen
        """
        UPDATE pokemon_cards
        SET im_pokedex = TRUE
        WHERE id IN (
            SELECT MIN(id)
            FROM pokemon_cards
            WHERE besessen = TRUE AND pokedex_nr IS NOT NULL
            GROUP BY pokedex_nr
            HAVING SUM(CASE WHEN im_pokedex = TRUE THEN 1 ELSE 0 END) = 0
        )
        """,
        # Härtung #38: Ausdrucks-Index für den case-insensitiven Set-Filter
        # (WHERE upper(set_code)=…). create_all legt ihn nur bei frischen Installs
        # an — Bestands-DBs (Tabelle existiert seit v1.6.0) bekommen ihn hier
        # idempotent nachgezogen. Ein Plain-Index auf set_code würde upper() nicht
        # bedienen, darum der Ausdruck.
        "CREATE INDEX IF NOT EXISTS ix_sealed_product_sets_set_code_upper "
        "ON sealed_product_sets (upper(set_code))",
        # v1.6.4: Regionsfeld am Katalog (west/ja/…) für den Regionsfilter.
        # Bestands-Katalogkarten sind westlich → Default „west".
        "ALTER TABLE tcgdex_catalog ADD COLUMN IF NOT EXISTS region TEXT NOT NULL DEFAULT 'west'",
        "CREATE INDEX IF NOT EXISTS ix_tcgdex_catalog_region ON tcgdex_catalog (region)",
        # Epic #41: Bildquelle je Katalogkarte (tcgdex/tcgplayer) für JP-Fallback + Provenienz.
        "ALTER TABLE tcgdex_catalog ADD COLUMN IF NOT EXISTS image_source TEXT",
        # Epic #41 #45: lokal gecachte Preise €/$ + Datenstand je Währung.
        "ALTER TABLE tcgdex_catalog ADD COLUMN IF NOT EXISTS price_eur NUMERIC(10,2)",
        "ALTER TABLE tcgdex_catalog ADD COLUMN IF NOT EXISTS price_usd NUMERIC(10,2)",
        "ALTER TABLE tcgdex_catalog ADD COLUMN IF NOT EXISTS price_eur_updated TEXT",
        "ALTER TABLE tcgdex_catalog ADD COLUMN IF NOT EXISTS price_usd_updated TEXT",
        # #46: Sealed-Katalog-Verknüpfung + Auto-Wert (Tabelle sealed_catalog
        # legt create_all an; hier nur die additiven Bestandsspalten).
        "ALTER TABLE sealed_products ADD COLUMN IF NOT EXISTS tcgplayer_product_id INTEGER",
        "ALTER TABLE sealed_products ADD COLUMN IF NOT EXISTS bild_url TEXT",
        "ALTER TABLE sealed_products ADD COLUMN IF NOT EXISTS wert_aktualisiert TIMESTAMP",
        "CREATE INDEX IF NOT EXISTS ix_sealed_products_tcgplayer_product_id "
        "ON sealed_products (tcgplayer_product_id)",
        # #63: Muster als eigene Dimension (Expand-Contract Schritt 1) + die
        # Varianten-$-Preisspalten am Katalog.
        "ALTER TABLE pokemon_cards ADD COLUMN IF NOT EXISTS muster TEXT",
        "ALTER TABLE tcgdex_catalog ADD COLUMN IF NOT EXISTS price_usd_holo NUMERIC(10,2)",
        "ALTER TABLE tcgdex_catalog ADD COLUMN IF NOT EXISTS price_usd_reverse NUMERIC(10,2)",
        "ALTER TABLE tcgdex_catalog ADD COLUMN IF NOT EXISTS price_usd_pokeball NUMERIC(10,2)",
        "ALTER TABLE tcgdex_catalog ADD COLUMN IF NOT EXISTS price_usd_masterball NUMERIC(10,2)",
        # #63: Bestands-Folierungen in Grundform + Muster aufteilen. Idempotent:
        # nach der Aufteilung matcht die WHERE-Klausel keine Zeile mehr; ein
        # bereits (z. B. nach einem Alt-Backup-Restore manuell) gesetztes muster
        # wird NIE überschrieben (Panel-Fund).
        "UPDATE pokemon_cards SET folierung='Reverse Holo', muster=COALESCE(NULLIF(muster,''),'Pokéball') WHERE folierung='Reverse Holo – Pokéball'",
        "UPDATE pokemon_cards SET folierung='Reverse Holo', muster=COALESCE(NULLIF(muster,''),'Masterball') WHERE folierung='Reverse Holo – Masterball'",
        "UPDATE pokemon_cards SET folierung='Reverse Holo', muster=COALESCE(NULLIF(muster,''),'Sterne') WHERE folierung='Reverse Holo – Sterne'",
        "UPDATE pokemon_cards SET folierung='Reverse Holo', muster=COALESCE(NULLIF(muster,''),'Energie') WHERE folierung='Reverse Holo – Energie'",
        "UPDATE pokemon_cards SET folierung='Reverse Holo', muster=COALESCE(NULLIF(muster,''),'Team Rocket R') WHERE folierung='Reverse Holo – Team Rocket R'",
        "UPDATE pokemon_cards SET folierung='Reverse Holo', muster=COALESCE(NULLIF(muster,''),'Sonstiges') WHERE folierung='Reverse Holo – Muster'",
        "UPDATE pokemon_cards SET folierung='Holo', muster=COALESCE(NULLIF(muster,''),'Cosmos') WHERE folierung='Cosmos Holo'",
        "UPDATE pokemon_cards SET folierung='Holo', muster=COALESCE(NULLIF(muster,''),'Etched') WHERE folierung='Etched Holo'",
        "UPDATE pokemon_cards SET folierung='Holo', muster=COALESCE(NULLIF(muster,''),'Bubble') WHERE folierung='Bubble Holo'",
        # #63 (Panel-MAJOR): Sammelziel-Regeln tragen dieselbe Alt-Semantik und
        # vergleichen EXAKT (set_goal) — ohne Mitmigration bräche der Fortschritt
        # still ein. Ziele werden auf die Grundform normalisiert (Muster-genaue
        # Ziele wären ein eigener Ausbau: ziel_muster/soll_muster).
        """
        UPDATE collections SET ziel_folierung =
          CASE WHEN ziel_folierung IN ('Cosmos Holo','Etched Holo','Bubble Holo')
               THEN 'Holo' ELSE 'Reverse Holo' END
        WHERE ziel_folierung IN ('Cosmos Holo','Etched Holo','Bubble Holo',
          'Reverse Holo – Sterne','Reverse Holo – Energie','Reverse Holo – Pokéball',
          'Reverse Holo – Masterball','Reverse Holo – Team Rocket R','Reverse Holo – Muster')
        """,
        """
        UPDATE collection_soll SET soll_folierung =
          CASE WHEN soll_folierung IN ('Cosmos Holo','Etched Holo','Bubble Holo')
               THEN 'Holo' ELSE 'Reverse Holo' END
        WHERE soll_folierung IN ('Cosmos Holo','Etched Holo','Bubble Holo',
          'Reverse Holo – Sterne','Reverse Holo – Energie','Reverse Holo – Pokéball',
          'Reverse Holo – Masterball','Reverse Holo – Team Rocket R','Reverse Holo – Muster')
        """,
        # v1.7.3: Funktionsindex für den case-toleranten Katalog-Lookup
        # (catalog_row_for) UND den Backfill-Join darunter — ohne ihn wäre jeder
        # upper()-Fehltreffer ein Seq-Scan über ~29k Zeilen (Panel-Fund; gleiches
        # Muster wie ix_sealed_product_sets_set_code_upper).
        "CREATE INDEX IF NOT EXISTS ix_tcgdex_catalog_card_id_upper "
        "ON tcgdex_catalog (upper(card_id))",
        # #67: Gegenstück auf der Karten-Seite — Katalog-Grid (Besessen-/
        # Pokédex-Punkt) und Set-Ziele vergleichen tcgdex_card_id jetzt
        # ebenfalls case-tolerant über upper().
        "CREATE INDEX IF NOT EXISTS ix_pokemon_cards_tcgdex_card_id_upper "
        "ON pokemon_cards (upper(tcgdex_card_id))",
        # #55: Die Ja/Nein-Flags waren nullable — ein einziges NULL (durch einen
        # fehlerhaften Client oder einen Alt-Import) machte die GANZE Karten-
        # liste unlesbar (Response-Validierung erwartet bool). Erst reparieren,
        # dann festziehen; idempotent, additiv im Sinne der Semantik (NULL war
        # nie ein gültiger Zustand).
        "UPDATE pokemon_cards SET besessen = FALSE WHERE besessen IS NULL",
        "UPDATE pokemon_cards SET wunschliste = FALSE WHERE wunschliste IS NULL",
        "UPDATE pokemon_cards SET im_pokedex = FALSE WHERE im_pokedex IS NULL",
        "ALTER TABLE pokemon_cards ALTER COLUMN besessen SET DEFAULT FALSE",
        "ALTER TABLE pokemon_cards ALTER COLUMN wunschliste SET DEFAULT FALSE",
        "ALTER TABLE pokemon_cards ALTER COLUMN besessen SET NOT NULL",
        "ALTER TABLE pokemon_cards ALTER COLUMN wunschliste SET NOT NULL",
        # v1.7.3: Nummern-Suffix („… - 032/063", ggf. + Klammerzusatz) aus
        # TCGplayer-übernommenen EN-Namen schneiden — Bestand in Katalog UND
        # Karten, idempotent (Guard-Regex), nie leerend (btrim-Ergebnis <> '').
        r"""
        UPDATE tcgdex_catalog
        SET name_en = btrim(regexp_replace(name_en, '\s*-\s*[0-9A-Za-z]+/[0-9A-Za-z]+.*$', ''))
        WHERE name_en ~ '\s*-\s*[0-9A-Za-z]+/[0-9A-Za-z]+'
          AND btrim(regexp_replace(name_en, '\s*-\s*[0-9A-Za-z]+/[0-9A-Za-z]+.*$', '')) <> ''
        """,
        r"""
        UPDATE pokemon_cards
        SET englischer_name = btrim(regexp_replace(englischer_name, '\s*-\s*[0-9A-Za-z]+/[0-9A-Za-z]+.*$', ''))
        WHERE englischer_name ~ '\s*-\s*[0-9A-Za-z]+/[0-9A-Za-z]+'
          AND btrim(regexp_replace(englischer_name, '\s*-\s*[0-9A-Za-z]+/[0-9A-Za-z]+.*$', '')) <> ''
        """,
        # v1.7.3: EN-Namen-Backfill für Bestandskarten (v. a. JP): TCGdex kennt
        # für JP-exklusive Karten keinen EN-Namen, der Katalog hat ihn aus
        # TCGplayer (v1.6.7). Case-tolerant (Scan-IDs klein, JP-Katalog groß);
        # idempotent (füllt nur leere Felder), nie überschreibend. DISTINCT ON
        # macht die Wahl bei case-gleichen Katalogzeilen deterministisch
        # (alphabetisch erste) statt Planer-Zufall (Panel-Fund).
        """
        UPDATE pokemon_cards pc
        SET englischer_name = tc.name_en
        FROM (
            SELECT DISTINCT ON (upper(card_id)) upper(card_id) AS ucid, name_en
            FROM tcgdex_catalog
            WHERE name_en IS NOT NULL AND name_en <> ''
            ORDER BY upper(card_id), card_id
        ) tc
        WHERE (pc.englischer_name IS NULL OR pc.englischer_name = '')
          AND pc.tcgdex_card_id IS NOT NULL
          AND upper(pc.tcgdex_card_id) = tc.ucid
        """,
        # #66: eigener Nachsehe-Stempel für den rollierenden €-Repass (siehe
        # Modell-Kommentar) — additiv, NULL für Bestandszeilen (kein Default
        # nötig: NULL sortiert per NULLS FIRST ohnehin vor jedem Datum).
        "ALTER TABLE tcgdex_catalog ADD COLUMN IF NOT EXISTS price_eur_checked TIMESTAMP",
        # #43: lokaler Bild-Cache-Pfad je Katalogzeile — rein additiv, KEINE
        # Datenumwandlung (NULL für jede Bestandszeile, s. Modell-Kommentar).
        "ALTER TABLE tcgdex_catalog ADD COLUMN IF NOT EXISTS image_pfad TEXT",
    ]
    with engine.begin() as conn:
        if lock_timeout is not None:
            conn.execute(text(f"SET LOCAL lock_timeout = '{lock_timeout}'"))
        for stmt in stmts:
            conn.execute(text(stmt))


def _ensure_password_configured():
    """
    Start-Guard (Issue #1): Ohne Login-Passwort startet die App nicht.
    Der frühere eingebaute Default-Hash ("secret") ist entfernt — ein Deploy
    ohne APP_PASSWORD_HASH wäre sonst mit bekanntem Passwort offen.
    Gültig ist entweder die Env-Var APP_PASSWORD_HASH oder ein per
    In-App-Passwortwechsel gesetzter Hash in der Datenbank.
    #162: Steht in der Datenbank ein nicht leerer, aber ungültiger Hash, verweigert
    die App den Start ebenfalls — auch bei gesetzter Umgebung.
    """
    from app.services.passwort import aktueller_passwort_hash, gespeicherter_hash_ungueltig
    db = SessionLocal()
    try:
        # #162 Punkt 5 (Owner-Entscheid): Ein nicht leerer, aber ungültiger Hash in
        # der Datenbank verweigert den Start — auch bei gesetztem APP_PASSWORD_HASH
        # (der frühere Frühpfad übersprang die Datenbank). Der Wert wird nicht
        # ausgegeben.
        if gespeicherter_hash_ungueltig(db):
            raise RuntimeError(
                "Passwort-Hash in der Datenbank ungültig — Eintrag app_password_hash "
                "löschen oder neu setzen. Die App startet aus Sicherheitsgründen nicht, "
                "solange dort ein kaputter Wert steht."
            )
        if os.getenv("APP_PASSWORD_HASH", "").strip():
            return
        if aktueller_passwort_hash(db):  # #150: dieselbe Ableitung wie Login und Wechsel
            return
    finally:
        db.close()
    raise RuntimeError(
        "APP_PASSWORD_HASH ist nicht gesetzt (und in der Datenbank liegt kein "
        "Passwort-Hash). Die App startet aus Sicherheitsgründen nicht ohne "
        "Login-Passwort. Abhilfe: bcrypt-Hash erzeugen mit\n"
        "  python -c \"import bcrypt; print(bcrypt.hashpw(b'DEIN_PASSWORT', bcrypt.gensalt()).decode())\"\n"
        "oder ohne lokales Python via Docker:\n"
        "  docker run --rm python:3.12-slim sh -c \"pip -q install bcrypt==4.0.1 && python -c \\\"import bcrypt; print(bcrypt.hashpw(b'DEIN_PASSWORT', bcrypt.gensalt()).decode())\\\"\"\n"
        "und den Hash als APP_PASSWORD_HASH in die .env eintragen "
        "(siehe .env.example bzw. deploy/README.md)."
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(bind=engine)
    _run_light_migrations()
    _ensure_password_configured()
    _seed_sets()
    # TCGdex-Brücke offline anwenden (set_id auf bekannten Sets setzen).
    # Der eigentliche Set-Sync (Netzzugriff) läuft täglich im Katalog-Cron
    # bzw. auf Anfrage via POST /catalog/sync (macht Sets mit).
    try:
        from app.services.set_sync import apply_bridge_to_seed
        apply_bridge_to_seed()
    except Exception as exc:  # niemals den Start blockieren
        logging.getLogger(__name__).warning("Bridge-Anwendung fehlgeschlagen: %s", exc)
    start_scheduler()
    yield


app = FastAPI(
    title="PokéCollect API",
    version=settings.app_version,
    lifespan=lifespan,
)

# #117: Steuerzeichen in Pfad oder Query-String (NUL u. a.) scheiterten erst in
# Postgres (Text kann kein 0x00) — gefunden vom API-Fuzzing. Für Körper prüft
# das reject_control_chars je Schema; Pfad und Query haben kein Schema, das
# jede Route kennt, deshalb hier zentral. Registriert VOR der CORS-Middleware:
# Starlette legt die zuletzt registrierte außen, so trägt auch die 422 die
# CORS-Header.
def _kodierbar(wert):
    """Zeichenketten so umformen, dass sie sich als JSON/UTF-8 ausgeben lassen."""
    if isinstance(wert, str):
        return wert.encode("utf-8", "backslashreplace").decode("utf-8")
    if isinstance(wert, (list, tuple)):
        return [_kodierbar(w) for w in wert]
    if isinstance(wert, dict):
        return {_kodierbar(k): _kodierbar(w) for k, w in wert.items()}
    return wert


# #117: Ohne eigenen Handler schreibt FastAPI den abgelehnten Wert als "input"
# (dazu "ctx") in die 422 — bei einem Passwortfeld das Passwort im Klartext, und
# ein nicht kodierbarer Wert (einzelnes Surrogat) machte die Antwort selbst zum
# 500. Ort, Art und Meldung reichen dem Client; das Frontend liest "input" nicht.
@app.exception_handler(RequestValidationError)
async def validierungsfehler_ohne_eingabe(request: Request, exc: RequestValidationError):
    fehler = [
        {k: _kodierbar(v) for k, v in f.items() if k not in ("input", "ctx")}
        for f in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": fehler})


# #117: Netz für den Rest der Klasse. Ein Wert, den die Datenbank nicht
# darstellen kann (Zahl außerhalb des Spaltentyps), kommt fast immer aus der
# Eingabe. NUL und einzelne Surrogate fängt es NICHT — die wirft der Treiber
# schon vor der Datenbank als ValueError/UnicodeEncodeError; dafür sind
# reject_control_chars und require_utf8 an den Schemas zuständig. GRENZE: Auch
# ein echter Programmfehler der Art DataError (z. B. Division durch null in
# einer Abfrage) käme als 422 an; die Einzelheit steht im Log (Warnung).
# Die Schemas fangen die bekannten Felder vorher ab, dieses Netz die
# übersehenen. Keine Datenbank-Interna nach außen.
@app.exception_handler(DataError)
async def datenbank_wertfehler(request: Request, exc: DataError):
    logging.getLogger(__name__).warning("DataError bei %s %s: %s", request.method, request.url.path, exc.orig)
    return JSONResponse(status_code=422, content={"detail": "Ein Wert liegt außerhalb des gültigen Bereichs"})


@app.middleware("http")
async def steuerzeichen_in_url_ablehnen(request: Request, call_next):
    query = unquote_plus(request.scope.get("query_string", b"").decode("latin-1"), errors="replace")
    if _CONTROL_CHARS.search(request.scope.get("path", "")) or _CONTROL_CHARS.search(query):
        return JSONResponse(status_code=422, content={"detail": "Steuerzeichen in Pfad oder Query sind nicht erlaubt"})
    return await call_next(request)


# allow_credentials=False: Auth läuft über den Authorization-Header, nicht
# über Cookies. Origins kommen aus CORS_ORIGINS (kommagetrennt); ohne Env
# greifen die Defaults für Prod-Web (3011) + Teststand (3021) — Details in
# config.py::cors_origins_list. Kein "*" mehr (Issue #1).
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    # Downloads (CSV-Export/Backup, Issue #17) laufen als authentifizierte
    # XHR-Blobs — der Browser darf den Dateinamen nur lesen, wenn der Header
    # per CORS freigegeben ist.
    expose_headers=["Content-Disposition"],
)

app.include_router(v1_router)
# #120: auth-frei wie der /images-Mount (der Bild-Optimizer schickt keine
# Anmeldung mit); geschützt durch die Signatur, Begründung in
# services/bild_spiegel.py.
app.include_router(bild_spiegel_router)

# #43-Nacharbeit: im python:3.12-slim-Container liefert mimetypes.guess_type()
# für ".webp" oft None (schlanke Distro-MIME-Registry ohne Bildtypen) —
# StaticFiles fällt dann auf "text/plain" zurück, obwohl die Datei ein Bild
# ist. Registrierung VOR dem Mount, gilt für den gesamten Prozess.
mimetypes.add_type("image/webp", ".webp")

# Serve uploaded card images
app.mount("/images", StaticFiles(directory=settings.images_dir), name="images")


@app.get("/health")
def health():
    return {"status": "ok", "version": settings.app_version}
