"""Pydantic-Schemas für den Karten-Scan."""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, field_validator

from app.schemas._grenzen import PgNichtNegativ  # #117
from app.schemas._validators import reject_control_chars

ScanMode = Literal["single", "multi", "binder"]


class ScanRawRead(BaseModel):
    """Rohe Erkennung (vor TCGdex-Auflösung)."""
    # #138: keine inf/nan — über POST /scan/resolve kämen sie sonst vom Client
    # (NaN-Konfidenz wurde in der Auflösung zu voller Sicherheit 1.0), und als
    # „Infinity" ist die Antwort kein gültiges JSON. Die Leser aus Modell-JSON
    # (scan/vlm.py) verwerfen solche Werte schon vorher.
    model_config = ConfigDict(allow_inf_nan=False)
    name: Optional[str] = None
    set_code: Optional[str] = None      # aufgedrucktes Kürzel, z.B. "PAF"
    number: Optional[str] = None        # aufgedruckte Nummer, z.B. "007/091"
    language: Optional[str] = None       # DE/EN/CN/JP …
    position: Optional[PgNichtNegativ] = None  # Slot-Index bei Binder-Scan (0-basiert); #138: 0..int4
    confidence: Optional[float] = None   # Roh-Sicherheit der Engine (0..1)
    bbox: Optional[list[float]] = None   # [x,y,w,h] als Anteil 0..1 des Bildes
    quad: Optional[list[list[float]]] = None  # 4 Eckpunkte [[x,y]…] (0..1) TL,TR,BR,BL

    # POST /scan/resolve nimmt diese Struktur direkt vom Client entgegen
    _v_ctrl = field_validator("*", mode="before")(reject_control_chars)


class ScanMatch(BaseModel):
    """Aufgelöste TCGdex-Karte."""
    tcgdex_card_id: Optional[str] = None
    name: Optional[str] = None
    englischer_name: Optional[str] = None
    set_id: Optional[str] = None
    set_code: Optional[str] = None
    set_name: Optional[str] = None
    local_id: Optional[str] = None
    rarity: Optional[str] = None
    dex_id: Optional[int] = None
    image_url: Optional[str] = None
    variants_normal: Optional[bool] = None
    variants_reverse: Optional[bool] = None
    variants_holo: Optional[bool] = None
    variants_firstedition: Optional[bool] = None


class ScanCandidate(BaseModel):
    """
    Ein Scan-Treffer inkl. Vorbefüllung für den Bestätigungs-Dialog.
    `suggested` ist direkt als Karten-Anlage verwendbar (editierbar im UI).
    """
    position: Optional[int] = None
    confidence: float = 0.0
    uncertain_fields: list[str] = []
    raw: ScanRawRead
    match: Optional[ScanMatch] = None
    suggested: dict = {}
    foil_options: list[str] = []          # erlaubte Folierungen laut variants


class ScanResponse(BaseModel):
    engine: str                            # "gemini" | "openai" | "openrouter" | "ocr"
    mode: ScanMode
    candidates: list[ScanCandidate]
    limit_erreicht: bool = False           # ein LIMIT (Tages- ODER Rate-Limit) griff → OCR-Fallback
    hinweis: Optional[str] = None          # menschenlesbarer Hinweis (DE)
    # Maschinenlesbare Fallback-Ursache (Issue #21): erlaubt dem UI, „Rate-Limit
    # erreicht" von „Key ungültig" zu unterscheiden. None = kein Hinweis.
    # "gemini_fehler" = harter Gemini-Fehler; "reader_fehler" = harter Fehler
    # eines OpenAI-/OpenRouter-Lesemodells (Issue #57). "zaehlung_fehler" (#145):
    # der Gemini-Versuch ließ sich nicht zählen und wurde deshalb nicht gesendet.
    hinweis_art: Optional[Literal[
        "tageslimit", "rate_limit", "key_ungueltig", "gemini_fehler", "reader_fehler",
        "zaehlung_fehler",
    ]] = None


# ── Commit (bestätigte Karten ablegen) ───────────────────────────────────────

class ScanCommitItem(BaseModel):
    kartenname: str
    pokedex_nr: Optional[PgNichtNegativ] = None
    englischer_name: Optional[str] = None
    set_edition: Optional[str] = None
    karten_nr: Optional[str] = None
    seltenheit: Optional[str] = None
    kartenversion: Optional[str] = None
    folierung: Optional[str] = None
    muster: Optional[str] = None           # Folierungs-Muster (#63)
    sprache: Optional[str] = "DE"
    zustand: Optional[str] = None
    notizen: Optional[str] = None
    tcgdex_card_id: Optional[str] = None
    set_id: Optional[str] = None
    dex_id: Optional[PgNichtNegativ] = None
    bild_karte_url: Optional[str] = None   # TCGdex high.webp (wird host-validiert)
    position: Optional[PgNichtNegativ] = None  # Binder-Slot (0-basiert) für die Ablage
    im_pokedex: bool = False               # je Karte: als Pokédex-Vertreter setzen
    prioritaet: Optional[str] = None       # nur für Wunschliste

    # Scan-Commit legt Karten an → dieselbe Steuerzeichen-Sperre wie CardBase
    # (ein NUL im erkannten Namen endete sonst als 500, #55).
    _v_ctrl = field_validator("*", mode="before")(reject_control_chars)


class ScanCommitRequest(BaseModel):
    # Ziel: Pokédex (besessen), Sammlung, oder Wunschliste (nicht besessen)
    target: Literal["pokedex", "collection", "wishlist"] = "pokedex"
    collection_id: Optional[int] = None
    items: list[ScanCommitItem]


class ScanCommitResponse(BaseModel):
    created: int
    card_ids: list[int]
