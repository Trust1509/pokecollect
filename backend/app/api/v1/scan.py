"""
Karten-Scan (Web: Webcam/Foto-Upload).

POST /api/v1/scan          Bild + Modus → Kandidaten (Hybrid: Gemini, sonst OCR)
POST /api/v1/scan/commit   bestätigte Karten ablegen (Pokédex oder Sammlung)
GET  /api/v1/scan/status   welche Engine aktiv ist (für die UI)
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal, get_db
from app.models.card import PokemonCard
from app.models.collection import Collection, collection_cards
from app.models.gemini_usage import GeminiUsage
from app.models.setting import AppSetting
from app.schemas.scan import (
    ScanCandidate, ScanCommitRequest, ScanCommitResponse, ScanMode,
    ScanRawRead, ScanResponse,
)
from app.services.card_creation import create_owned_card
from app.services.catalog_lookup import catalog_row_for
from app.services.collection_slots import next_free_position
from app.services.scan import crop_hints, gemini, model_catalog, ocr, vlm
from app.services.scan.rate_window import gemini_rate
from app.services.scan.resolver import resolve_one, resolve_reads
from app.services.tcgdex import is_allowed_image_url
from app.services.zahlen import INT4_MAX, einstellung_als_zahl

log = logging.getLogger(__name__)
router = APIRouter(prefix="/scan", tags=["scan"])

_MAX_BYTES = 12 * 1024 * 1024  # 12 MB


def _setting(db: Session, key: str, env_default: str) -> str:
    """DB-Einstellung mit Fallback auf .env/Config."""
    row = db.get(AppSetting, key)
    return (row.value if row and row.value else env_default) or ""


def _gemini_config(db: Session) -> tuple[str, str]:
    key = _setting(db, "gemini_api_key", settings.gemini_api_key)
    model = _setting(db, "gemini_model", settings.gemini_model)
    return key, model


# ── Scan-Stufe B: pluggbares Lese-Modell (Issue #57) ─────────────────────────
# OpenAI und OpenRouter teilen die OpenAI-kompatible chat/completions-API und
# unterscheiden sich nur in der base_url. Gemini spricht seine eigene REST-API.
_OPENAI_BASE = "https://api.openai.com/v1"
_OPENROUTER_BASE = "https://openrouter.ai/api/v1"
_READER_PROVIDERS = {"gemini", "openai", "openrouter", "ocr"}


def _reader_config(db: Session) -> tuple[str, str, str, str | None]:
    """
    (provider, api_key, model, base_url) der aktiven Lese-Stufe. Unbekannte
    Provider fallen sicher auf "gemini" (rückwärtskompatibler Default) zurück;
    base_url ist None für Gemini/OCR (kein OpenAI-kompatibler Endpunkt).
    """
    provider = (_setting(db, "scan_reader_provider", "gemini") or "gemini").lower()
    if provider not in _READER_PROVIDERS:
        provider = "gemini"
    if provider == "openai":
        return (provider, _setting(db, "openai_api_key", ""),
                _setting(db, "openai_model", "gpt-4o-mini") or "gpt-4o-mini",
                _OPENAI_BASE)
    if provider == "openrouter":
        return (provider, _setting(db, "openrouter_api_key", ""),
                _setting(db, "openrouter_model", "google/gemini-2.5-flash")
                or "google/gemini-2.5-flash",
                _OPENROUTER_BASE)
    if provider == "gemini":
        key, model = _gemini_config(db)
        return provider, key, model, None
    return "ocr", "", "", None


# Menschenlesbarer Hinweis je harter Fehlerart eines OpenAI-/OpenRouter-Lese-
# modells (Issue #57). Das UI zeigt per hinweis_art eigene i18n-Texte.
_READER_HINWEIS = {
    vlm.FEHLER_RATE: "Rate-Limit des Lesemodells erreicht – Erkennung über lokale OCR.",
    vlm.FEHLER_KEY: "API-Key des Lesemodells ungültig oder fehlt – Erkennung über lokale OCR.",
    vlm.FEHLER_VLM: "Lesemodell nicht erreichbar – Erkennung über lokale OCR.",
}


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def gemini_tageslimit(db: Session) -> int:
    """
    Setting gemini_daily_limit als Zahl; 0 oder negativ = unbegrenzt. #124:
    Gelesen mit DERSELBEN Routine wie die Einstellungsseite
    (`zahlen.einstellung_als_zahl`, auch „+25" → 25). Ein unlesbarer Wert
    („²", „abc", über 4300 Stellen — etwa aus dem Restore eines Alt-Backups)
    ist 0, wie die Seite ihn anzeigt, mit Warnung im Log. Vorher: `int()`
    warf, jeder Scan gab 500. Negative Werte zeigt die Seite an, hier wirken
    sie wie 0 (unbegrenzt) — wie schon vorher.
    """
    return max(0, einstellung_als_zahl(_setting(db, "gemini_daily_limit", "0"), 0))


# #145 Punkt 4: Eine Buchung wartet höchstens so lange auf eine fremde Sperre der
# Tageszeile und gibt dann auf, statt den Scan unbegrenzt hängen zu lassen.
# „Fremd“ heißt: eine andere Sitzung hält die Zeile, etwa psql oder ein zweiter
# Prozess. Ein Restore im selben Prozess gehört nicht dazu — er lehnt während
# eines laufenden Scans mit 409 ab. Gewöhnliche Buchungen halten die Sperre nur
# Millisekunden.
_SPERRFRIST = "2s"

# #145: EIN Versuch = EIN Platz im Tageszähler, atomar mit der Limit-Prüfung.
# Die WHERE-Klausel des Konflikt-Zweigs lässt die Zeile unverändert, wenn das
# Limit erreicht ist — dann liefert RETURNING keine Zeile. Die Neuanlage (noch
# keine Tageszeile) bucht 1, was jedes Limit ab 1 erlaubt. Gerechnet in bigint,
# gedeckelt bei INT4_MAX (#138/#140).
_VERSUCH_SQL = text(
    "INSERT INTO gemini_usage (day, requests, tokens) VALUES (:day, 1, 0) "
    "ON CONFLICT (day) DO UPDATE SET "
    "requests = LEAST(gemini_usage.requests::bigint + 1, :kappe) "
    "WHERE CAST(:grenze AS bigint) <= 0 OR gemini_usage.requests < CAST(:grenze AS bigint) "
    "RETURNING requests"
)

_TOKENS_SQL = text(
    "INSERT INTO gemini_usage (day, requests, tokens) VALUES (:day, 0, :tok) "
    "ON CONFLICT (day) DO UPDATE SET "
    "tokens = LEAST(gemini_usage.tokens::bigint + :tok, :kappe)"
)


def _fehler_kurz(exc: Exception) -> str:
    """#145 Punkt 9: Fehlerart + SQLSTATE statt des ganzen SQL samt Parametern."""
    code = getattr(getattr(exc, "orig", None), "pgcode", None)
    return type(exc).__name__ + (f" (SQLSTATE {code})" if code else "")


def _buchen(sql, params: dict) -> bool:
    """
    Führt eine Buchung in EIGENER, kurzer Transaktion aus (#145 Punkt 3): Die
    Request-Session des Scans wird weder bestätigt noch zurückgerollt, egal was
    sie schon trägt. Rückgabe: ob eine Zeile zurückkam (nur für RETURNING).
    Wirft bei Datenbankfehlern; die Aufrufer entscheiden, was das heißt.
    """
    with SessionLocal() as s:
        try:
            s.execute(text(f"SET LOCAL lock_timeout = '{_SPERRFRIST}'"))
            res = s.execute(sql, params)
            zeile = res.first() if res.returns_rows else None
            s.commit()
        except Exception:
            s.rollback()
            raise
    return zeile is not None


def _versuch_buchen(tag: str, limit: int) -> Optional[str]:
    """
    #145 (Owner 06.12.2026: jeder Versuch zählt): bucht EINEN Gemini-Versuch für
    `tag`, BEVOR er gesendet wird — auch Wiederholungen nach 429/5xx und
    Versuche, die endgültig scheitern.

    Rückgabe: None = gebucht, senden; `gemini.FEHLER_TAGESLIMIT` = Limit
    erreicht, nicht senden, nicht gezählt; `gemini.FEHLER_ZAEHLUNG` = die
    Buchung selbst scheiterte (Datenbankfehler, Sperrfrist abgelaufen) — dann
    wird ebenfalls NICHT gesendet (#145 NA1, Fremdprüfer): ein Versuch, der sich
    nicht zählen lässt, darf nicht hinausgehen. Das ersetzt das „Nutzung zählen
    stört den Scan nie" aus #140; der Scan läuft weiter, nur über die lokale OCR.

    Atomar mit der Limit-Prüfung (#145 Punkt 2): Gleichzeitige Scans können das
    Limit nicht mehr um ihre Anzahl überschreiten — die Zeilensperre des Upserts
    serialisiert sie, und jeder sieht den Stand des vorigen.

    Das Limit wird auf INT4_MAX geklemmt (#145 NA1, beide Prüfer): Der Zähler
    deckelt dort; ein höheres Limit erlaubte am Deckel unbegrenzt weiter, und
    ein Rohwert über bigint (Restore eines Alt-Backups) ließ das CAST scheitern.
    """
    try:
        if _buchen(_VERSUCH_SQL, {"day": tag, "grenze": min(limit, INT4_MAX), "kappe": INT4_MAX}):
            return None
        return gemini.FEHLER_TAGESLIMIT
    except Exception as exc:
        log.warning("Gemini-Versuch konnte nicht gezählt werden – nicht gesendet: %s",
                    _fehler_kurz(exc))
        return gemini.FEHLER_ZAEHLUNG


def _tokens_buchen(tag: str, total_tokens: int) -> None:
    """Bucht die Tokens einer gültigen Antwort für `tag` (der Versuch selbst ist
    schon gezählt). Scheitern ist nur eine Warnung im Log (#140)."""
    try:
        _buchen(_TOKENS_SQL, {"day": tag, "tok": vlm.token_zahl(total_tokens), "kappe": INT4_MAX})
    except Exception as exc:
        log.warning("Gemini-Tokens konnten nicht gezählt werden: %s", _fehler_kurz(exc))


@router.get("/models")
async def scan_models(provider: str = "openrouter"):
    """
    Bild-fähige Modell-Vorschläge für die Combobox der Lese-Stufe (Issue #57).
    OpenRouter live (öffentlich, ohne Key); OpenAI/Gemini kuratiert. Nur
    Vorschläge — das Modellfeld bleibt frei tippbar.
    """
    return await model_catalog.list_models(provider)


@router.get("/status")
def scan_status(db: Session = Depends(get_db)):
    """Welche Erkennungs-Engine ist aktiv? (provider-bewusste Anzeige im UI)"""
    provider, key, model, _base = _reader_config(db)
    ocr_on = ocr.is_enabled()
    if provider == "gemini":
        reader_on = gemini.is_enabled(key)
    elif provider in ("openai", "openrouter"):
        reader_on = vlm.is_enabled(key)
    else:  # "ocr": bewusst nur lokale Erkennung
        reader_on = False
    active = provider if reader_on else ("ocr" if ocr_on else "none")
    return {
        "provider": provider,
        "model": model,
        # Rückwärtskompatibel: alte Clients lesen weiter gemini/ocr/active.
        "gemini": provider == "gemini" and reader_on,
        "ocr": ocr_on,
        "active": active,
    }


# Google-AI-Studio Free-Tier-Limits (Stand 2025/2026). Flash vs Pro.
_GEMINI_FREE_LIMITS = {
    "flash": {"rpd": 1500, "rpm": 15, "tpm": 1_000_000},
    "pro": {"rpd": 50, "rpm": 2, "tpm": 2_000_000},
}

# Menschenlesbarer Hinweis je harter Gemini-Fehlerart (Issue #21). Das UI zeigt
# per hinweis_art eigene, i18n-fähige Texte; dieser DE-Text dient Logs und
# nicht-i18n-Konsumenten.
_GEMINI_HINWEIS = {
    gemini.FEHLER_RATE: "Gemini-Rate-Limit erreicht – Erkennung über lokale OCR.",
    gemini.FEHLER_KEY: "Gemini-API-Key ungültig oder fehlt – Erkennung über lokale OCR.",
    gemini.FEHLER_GEMINI: "Gemini nicht erreichbar – Erkennung über lokale OCR.",
    gemini.FEHLER_TAGESLIMIT: "Gemini-Tageslimit erreicht – Erkennung über lokale OCR.",
    gemini.FEHLER_ZAEHLUNG: "Gemini-Nutzung ließ sich nicht zählen – Erkennung über lokale OCR.",
}


@router.get("/usage")
def scan_usage(db: Session = Depends(get_db)):
    """Gemini-Nutzung + Free-Tier-Limits (zur Kostenkontrolle / Überblick)."""
    today = _today_utc()
    rows = db.scalars(
        select(GeminiUsage).order_by(GeminiUsage.day.desc()).limit(30)
    ).all()
    today_row = next((r for r in rows if r.day == today), None)
    total_req = int(db.scalar(select(func.coalesce(func.sum(GeminiUsage.requests), 0))) or 0)
    total_tok = int(db.scalar(select(func.coalesce(func.sum(GeminiUsage.tokens), 0))) or 0)

    _, model = _gemini_config(db)
    tier = "pro" if "pro" in (model or "").lower() else "flash"
    limits = dict(_GEMINI_FREE_LIMITS[tier])
    # Manuelles Tageslimit überschreibt (falls gesetzt > 0)
    manual = gemini_tageslimit(db)
    if manual > 0:
        limits["rpd"] = manual

    avg_tokens = round(total_tok / total_req) if total_req else 0
    # Live-Verbrauch der letzten 60s (RPM/TPM) je Prozess (Issue #22); flüchtig,
    # Reset bei Neustart – kein DB-Wert.
    rpm_used, tpm_used = gemini_rate.snapshot()
    return {
        "today": {
            "day": today,
            "requests": today_row.requests if today_row else 0,
            "tokens": today_row.tokens if today_row else 0,
        },
        "total": {"requests": total_req, "tokens": total_tok},
        "avg_tokens_per_scan": avg_tokens,
        "model": model,
        "limits": limits,
        "rpm_used": rpm_used,
        "tpm_used": tpm_used,
        "days": [{"day": r.day, "requests": r.requests, "tokens": r.tokens} for r in rows],
    }


@router.post("", response_model=ScanResponse)
async def scan(
    file: UploadFile = File(...),
    mode: ScanMode = Form("single"),
    rows: int = Form(0),
    cols: int = Form(0),
    default_language: str = Form("DE"),
    db: Session = Depends(get_db),
):
    """
    Erkennt Karten auf einem Foto.
    - mode=single  : eine Karte
    - mode=multi   : mehrere lose Karten (Gemini empfohlen)
    - mode=binder  : ganze Mappenseite; rows×cols = Raster (z.B. 3×3)
    """
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Leeres Bild")
    if len(data) > _MAX_BYTES:
        raise HTTPException(status_code=413, detail="Bild zu groß (max. 12 MB)")

    mime = (file.content_type or "image/jpeg").lower()
    if not mime.startswith("image/"):
        raise HTTPException(status_code=400, detail="Content-Type muss image/* sein")

    engine = "none"
    reads = None
    hinweis: str | None = None
    hinweis_art: str | None = None
    limit_erreicht = False
    # Lese-Stufe B (Issue #57): das in den Einstellungen gewählte Modell liest
    # die Karte; bei fehlendem Key/hartem Fehler/„ocr" greift die lokale OCR.
    provider, reader_key, reader_model, reader_base = _reader_config(db)
    if provider == "gemini" and gemini.is_enabled(reader_key):
        # #145 (Owner 06.12.2026: jeder Versuch zählt): Jeder Versuch — auch
        # eine Wiederholung nach 429/5xx, auch einer, der endgültig scheitert —
        # bucht VOR dem Senden atomar einen Platz im Tageszähler; ist das Limit
        # erreicht oder scheitert die Buchung, wird nicht gesendet
        # (FEHLER_TAGESLIMIT bzw. FEHLER_ZAEHLUNG). Das ersetzt die
        # frühere Vorprüfung, die nicht atomar mit dem Aufruf war (#145
        # Punkt 2). EIN Tag je Scan, damit Versuche und Tokens eines Scans nicht
        # über Mitternacht auseinanderfallen.
        tag = _today_utc()
        limit = gemini_tageslimit(db)

        async def vor_versuch() -> Optional[str]:
            # Im Thread (#145 NA1): Die Buchung wartet ggf. auf eine Verbindung
            # aus dem Pool oder auf die Sperrfrist — das darf die Ereignisschleife
            # und damit andere Anfragen nicht anhalten.
            art = await asyncio.to_thread(_versuch_buchen, tag, limit)
            if art is None:
                # Live-Verbrauch (RPM/TPM) im 60s-Fenster mitzählen (Issue #22).
                gemini_rate.record(requests=1, tokens=0)
            return art

        result = await gemini.extract(
            data, api_key=reader_key, model=reader_model, mime_type=mime,
            vor_versuch=vor_versuch)
        if result.tokens:
            await asyncio.to_thread(_tokens_buchen, tag, result.tokens)
            gemini_rate.record(requests=0, tokens=result.tokens)
        if result.reads is not None:
            reads = result.reads
            engine = "gemini"
        elif result.fehler_art:
            # Harter Gemini-Fehler oder Tageslimit → OCR-Fallback, Ursache nach
            # außen melden.
            hinweis_art = result.fehler_art
            hinweis = _GEMINI_HINWEIS.get(result.fehler_art)
            if result.fehler_art == gemini.FEHLER_TAGESLIMIT:
                log.info("Gemini-Tageslimit erreicht – Scan fällt auf lokale OCR zurück.")
            # Rate-Limit ist wie das Tageslimit ein erreichtes Kontingent →
            # limit_erreicht (grobes Bool für Bestandskonsumenten).
            limit_erreicht = result.fehler_art in (gemini.FEHLER_RATE, gemini.FEHLER_TAGESLIMIT)
    elif provider in ("openai", "openrouter") and vlm.is_enabled(reader_key):
        result = await vlm.extract(
            data, base_url=reader_base, api_key=reader_key, model=reader_model,
            mime_type=mime, title="PokeCollect")  # ASCII: HTTP-Header vertragen kein „é"
        if result.reads is not None:
            reads = result.reads
            engine = provider
        elif result.fehler_art:
            # Harter Fehler des Lesemodells → OCR-Fallback, Ursache melden.
            hinweis_art = result.fehler_art
            hinweis = _READER_HINWEIS.get(result.fehler_art)
            limit_erreicht = result.fehler_art == vlm.FEHLER_RATE
    if reads is None:
        reads = ocr.extract(data, mode=mode, rows=rows, cols=cols)
        engine = "ocr"

    reads = reads or []
    # Koordinaten-Vorstufe (Panel-Runde 3, Auflage A1 — Regression aus Runde
    # 2): MUSS vor der Auswahl laufen. Ohne sie liest die Auswahl unten die
    # ROHE bbox-Fläche ohne Gültigkeitsfilter — ein Koordinaten-Müll-Wert wie
    # [2.0, 0.1, 0.63, 0.88] (vlm.py-Fallback-Bug) hat trotzdem eine reale,
    # aber bedeutungslose Fläche und kann eine echte, nur unplausibel-
    # großformatige Hauptkarte aus der Auswahl verdrängen. Prüft NUR
    # Koordinaten, kein Bild nötig (Details: crop_hints.py).
    reads = crop_hints.discard_invalid_coords(reads)
    # Einzelkarten-Modus: nur die Hauptkarte behalten (größte Bounding-Box),
    # falls versehentlich eine Karte darunter mit erkannt wurde. MUSS vor der
    # Sanitierung laufen (Panel-Nacharbeit #36, Auflage 1 — Blocker): die
    # Auswahl entscheidet, WELCHER Read die Hauptkarte ist, und dafür ist auch
    # eine (später ggf. verworfene) unplausible, aber KOORDINATEN-gültige Box
    # ein gültiges Größensignal. In der Runde-1-Reihenfolge (Sanitierung
    # zuerst) zählte eine verworfene bbox als Fläche 0.0 — eine
    # überdimensionierte, aber richtig sitzende Hauptkarten-Box verlor dann
    # gegen einen winzigen plausiblen Nachbarn, und der GANZE Read der
    # Hauptkarte (Name, Nummer, alles) ging verloren, nicht nur ihr
    # Zuschnitt.
    if mode == "single" and len(reads) > 1:
        def _area(r) -> float:
            return (r.bbox[2] * r.bbox[3]) if (r.bbox and len(r.bbox) == 4) else 0.0
        reads = [max(reads, key=_area)]
    # Plausibilitäts-Sanitierung der Zuschnitt-Hinweise (#36): verwirft (None)
    # unplausible bbox/quad AM GEWINNER, bevor das Frontend sie sieht — die
    # Auswahl oben ist bereits entschieden, hier geht nur noch die
    # Zuschnitt-EIGNUNG des Hinweises verloren, nicht mehr der ganze Read.
    # Verworfen heißt: kein eigener Foto-Zuschnitt, die Karte bekommt das
    # Katalogbild statt eines eigenen Fotos (das Frontend hat KEINE Kaskade
    # auf eine "nächste Stufe" — Details in crop_hints.py). `mode` steuert
    # zusätzlich die Flächen-Kappe (nur multi/binder, Auflage 2). Braucht die
    # echten Bildmaße, die nur der Aufrufer hier hat.
    reads = crop_hints.sanitize_crop_hints(reads, data, mode=mode)

    candidates = await resolve_reads(db, reads, default_lang=default_language)
    return ScanResponse(
        engine=engine, mode=mode, candidates=candidates,
        limit_erreicht=limit_erreicht, hinweis=hinweis, hinweis_art=hinweis_art,
    )


@router.post("/resolve", response_model=ScanCandidate)
async def scan_resolve(read: ScanRawRead, db: Session = Depends(get_db)):
    """
    Löst eine (manuell angepasste) Erkennung neu gegen TCGdex auf – für die
    Live-Vorschau im Bestätigungs-Dialog, wenn der Nutzer Set/Nummer ändert.
    """
    return await resolve_one(db, read, default_lang=read.language or "DE")


@router.post("/commit", response_model=ScanCommitResponse)
def scan_commit(payload: ScanCommitRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """
    Legt die bestätigten Karten an. Ziel:
      - pokedex     → besessen, Pokédex-Vertreter automatisch (exklusiv)
      - collection  → besessen + Sammlung (mit Binder-Slot)
      - wishlist    → nicht besessen, auf Wunschliste (mit Priorität)
    Besessene Karten laufen über den Domain-Service (Adoption + Auto-Flag
    + Bild-Fetch, Issue #4).
    """
    is_wishlist = payload.target == "wishlist"

    collection: Collection | None = None
    if payload.target == "collection":
        if not payload.collection_id:
            raise HTTPException(status_code=400, detail="collection_id fehlt")
        collection = db.get(Collection, payload.collection_id)
        if not collection:
            raise HTTPException(status_code=404, detail="Sammlung nicht gefunden")

    created_ids: list[int] = []
    for item in payload.items:
        fields = dict(
            kartenname=item.kartenname,
            pokedex_nr=item.pokedex_nr,
            englischer_name=item.englischer_name,
            set_edition=item.set_edition,
            karten_nr=item.karten_nr,
            seltenheit=item.seltenheit,
            kartenversion=item.kartenversion,
            folierung=item.folierung,
            muster=item.muster,
            sprache=item.sprache or "DE",
            zustand=item.zustand,
            notizen=item.notizen,
            tcgdex_card_id=item.tcgdex_card_id,
            set_id=item.set_id,
            dex_id=item.dex_id,
            bild_karte_url=item.bild_karte_url if is_allowed_image_url(item.bild_karte_url) else None,
        )
        if is_wishlist:
            # EN-Namen-Fill wie in create_owned_card (Wunschliste läuft daran
            # vorbei; typisch JP: TCGdex kennt keinen EN-Namen, v1.7.3).
            if not fields.get("englischer_name") and fields.get("tcgdex_card_id"):
                row = catalog_row_for(db, fields["tcgdex_card_id"])
                if row is not None and row.name_en:
                    fields["englischer_name"] = row.name_en
            card = PokemonCard(**fields, besessen=False, wunschliste=True, prioritaet=item.prioritaet)
            db.add(card)
            db.flush()  # ID
        else:
            card = create_owned_card(db, fields, background_tasks=background_tasks, commit=False)

        # Sammlung + Binder-Slot. Binder-Scan liefert den Slot mit; sonst den
        # nächsten freien Slot vergeben (nie None → keine Kompaktierung, #30).
        if collection:
            slot = item.position if item.position is not None else next_free_position(db, collection.id)
            db.execute(
                collection_cards.insert().values(
                    collection_id=collection.id,
                    card_id=card.id,
                    position=slot,
                )
            )

        created_ids.append(card.id)

    db.commit()
    return ScanCommitResponse(created=len(created_ids), card_ids=created_ids)
