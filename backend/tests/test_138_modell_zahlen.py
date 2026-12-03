"""
#138: Zahlen aus dem JSON eines Sprachmodells dürfen den Scan nie mit 500
abbrechen. `json.loads` macht aus `1e999` und `Infinity` ein `inf`, aus `NaN`
ein `nan`, und eine ganze Zahl mit über 308 Stellen bleibt ein Python-int —
`int(inf)` und `float(10**400)` werfen OverflowError, der nicht gefangen war.
Nicht endliche Werte, die durchrutschen, landen als „Infinity" in der
JSON-Antwort, die der Browser nicht lesen kann.

Erwartet: Feld verwerfen (Position → Reihenfolge, Konfidenz/Box/Ecken → None,
Tokens → 0), die Lesung selbst bleibt. Rein, ohne Netz; Antworten erfunden.
"""

import json
import math

import pytest

from app.services.scan import gemini, vlm
from app.services.zahlen import INT4_MAX

RIESIG = 10**400          # Python-int, float() wirft OverflowError
UNENDLICH = json.loads("1e999")
NAN = json.loads("NaN")
UNENDLICH_LITERAL = json.loads("Infinity")


class FakeResp:
    def __init__(self, status_code, json_data=None, text=""):
        self.status_code = status_code
        self._json = json_data
        self.text = text

    def json(self):
        return self._json


def _endlich_oder_none(x):
    return x is None or (isinstance(x, (int, float)) and math.isfinite(x))


def _lesung(**felder):
    reads = vlm.reads_from_json([{"name": "Pikachu", "number": "025/165", **felder}])
    assert reads is not None and len(reads) == 1, "die Lesung selbst muss bleiben"
    return reads[0]


@pytest.mark.parametrize("wert", [UNENDLICH, UNENDLICH_LITERAL, -UNENDLICH, NAN, RIESIG, -3, INT4_MAX + 1])
def test_position_unlesbar_wird_reihenfolge(wert):
    assert _lesung(position=wert).position == 0


@pytest.mark.parametrize("wert", [UNENDLICH, NAN, RIESIG, -UNENDLICH])
def test_konfidenz_unlesbar_wird_none(wert):
    assert _lesung(confidence=wert).confidence is None


@pytest.mark.parametrize("box", [[100, 200, 300, UNENDLICH], [100, 200, 300, RIESIG], [NAN, 200, 300, 400]])
def test_box_2d_unlesbar_wird_none(box):
    assert _lesung(box_2d=box).bbox is None


@pytest.mark.parametrize("box", [[0.1, 0.1, 0.2, UNENDLICH], [0.1, 0.1, 0.2, RIESIG], [NAN, 0.1, 0.2, 0.2]])
def test_bbox_unlesbar_wird_none(box):
    assert _lesung(bbox=box).bbox is None


@pytest.mark.parametrize("ecke", [[UNENDLICH, 0.5], [RIESIG, 0.5], [0.5, NAN]])
def test_ecken_unlesbar_werden_none(ecke):
    ecken = [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], ecke]
    assert _lesung(corners=ecken).quad is None


def test_gueltige_werte_bleiben_wie_vorher():
    r = _lesung(position=3, confidence=0.87, box_2d=[100, 200, 300, 400],
                corners=[[100, 100], [900, 100], [900, 900], [100, 900]])
    assert r.position == 3 and r.confidence == 0.87
    assert r.bbox == [0.2, 0.1, 0.2, 0.2]
    assert r.quad == [[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]]


def test_keine_nicht_endliche_zahl_erreicht_die_antwort():
    # Alles auf einmal: was die Lesung trägt, muss als JSON serialisierbar sein,
    # ohne „Infinity"/„NaN" (allow_nan=False wirft sonst ValueError).
    r = _lesung(position=UNENDLICH, confidence=NAN, box_2d=[1, 2, 3, UNENDLICH],
                corners=[[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [UNENDLICH, 0.9]])
    json.dumps(r.model_dump(), allow_nan=False)
    assert all(_endlich_oder_none(x) for x in (r.position, r.confidence))


# ── Token-Zähler: vlm (OpenAI-kompatibel) und Gemini ─────────────────────────


@pytest.mark.parametrize("tokens, erwartet", [(42, 42), (0, 0), ("17", 17), (UNENDLICH, 0), (UNENDLICH_LITERAL, 0),
                                              (NAN, 0), (RIESIG, 0), (-5, 0), (INT4_MAX + 1, 0), (INT4_MAX, INT4_MAX),
                                              ("abc", 0), (None, 0)])
def test_vlm_tokens_wirft_nie(tokens, erwartet):
    body = {"choices": [{"message": {"content": '[{"name": "Pikachu"}]'}}], "usage": {"total_tokens": tokens}}
    res = vlm.classify(FakeResp(200, body))
    assert res.tokens == erwartet


@pytest.mark.parametrize("tokens, erwartet", [(42, 42), (UNENDLICH, 0), (NAN, 0), (RIESIG, 0), (-5, 0),
                                              (INT4_MAX + 1, 0)])
def test_gemini_tokens_wirft_nie(tokens, erwartet):
    body = {
        "candidates": [{"content": {"parts": [{"text": '[{"name": "Pikachu"}]'}]}}],
        "usageMetadata": {"totalTokenCount": tokens},
    }
    res = gemini._klassifiziere(FakeResp(200, body))
    assert res.tokens == erwartet


def test_vlm_ganze_antwort_mit_unendlichen_werten_liefert_lesung():
    inhalt = '[{"name": "Pikachu", "position": 1e999, "confidence": 1e999, "box_2d": [1, 2, 3, 1e999]}]'
    body = {"choices": [{"message": {"content": inhalt}}], "usage": {"total_tokens": 1e999}}
    res = vlm.classify(FakeResp(200, body))
    assert res.reads and res.reads[0].name == "Pikachu"
    assert res.tokens == 0


# ── Nacharbeit 1 (Panel-Funde) ───────────────────────────────────────────────


def test_unlesbare_position_wird_reihenfolge_auch_ab_index_1():
    # Mutationen „Rückfall auf 0" und „Position 0 verwerfen" blieben an Index 0
    # unsichtbar (Blindprüfer) — hier steht die kaputte Lesung an zweiter Stelle.
    reads = vlm.reads_from_json([{"name": "A", "position": 0}, {"name": "B", "position": UNENDLICH},
                                 {"name": "C", "position": INT4_MAX}])
    assert [r.position for r in reads] == [0, 1, INT4_MAX]


def test_box_2d_mit_ueberlauf_in_der_differenz_wird_none():
    # Vier endliche Werte, aber xmax − xmin läuft über (Blind- und Fremdprüfer).
    assert _lesung(box_2d=[-1.7e308, -1.7e308, 1.7e308, 1.7e308]).bbox is None


@pytest.mark.parametrize("usage", ["abc", 5, [1, 2]])
def test_vlm_usage_kein_objekt_tokens_0(usage):
    body = {"choices": [{"message": {"content": '[{"name": "Pikachu"}]'}}], "usage": usage}
    assert vlm.classify(FakeResp(200, body)).tokens == 0


@pytest.mark.parametrize("meta", ["abc", 5, [1, 2]])
def test_gemini_usage_kein_objekt_tokens_0(meta):
    body = {"candidates": [{"content": {"parts": [{"text": '[{"name": "Pikachu"}]'}]}}], "usageMetadata": meta}
    assert gemini._klassifiziere(FakeResp(200, body)).tokens == 0


def test_tief_verschachtelter_modelltext_wirft_nicht():
    assert vlm.loads_tolerant("[" * 100_000 + "]" * 100_000) is None
    body = {"choices": [{"message": {"content": "[" * 100_000 + "]" * 100_000}}], "usage": {"total_tokens": 9}}
    res = vlm.classify(FakeResp(200, body))
    assert res.reads is None and res.tokens == 9


class _KeinJson(FakeResp):
    def json(self):
        raise ValueError("kein JSON")


def test_gemini_200_ohne_json_zaehlt_gegen_das_limit():
    # Der Aufruf fand statt; vorher tokens=None → gar nicht gebucht (Fremdprüfer).
    res = gemini._klassifiziere(_KeinJson(200))
    assert res.reads is None and res.tokens == 0 and res.fehler_art is None


def test_tagessumme_der_tokens_bleibt_unter_int4_und_zaehlt_weiter(client, monkeypatch):
    # Gemessen vom Blindprüfer auf PostgreSQL: nach einer Antwort mit INT4_MAX
    # Tokens scheiterte jedes weitere Buchen still, requests blieb stehen, das
    # Tageslimit griff nicht mehr.
    import app.api.v1.scan as scan_api
    from app.database import SessionLocal
    from app.models.gemini_usage import GeminiUsage

    tag = "2099-01-38"  # erfundener Tag, kollidiert mit keinem echten
    monkeypatch.setattr(scan_api, "_today_utc", lambda: tag)
    db = SessionLocal()
    try:
        for t in (INT4_MAX, 500, 1, RIESIG):
            scan_api._record_usage(db, t)
        db.expire_all()
        row = db.get(GeminiUsage, tag)
        assert row.requests == 4, "Anfragen wurden nicht alle gezählt"
        assert row.tokens == INT4_MAX
    finally:
        row = db.get(GeminiUsage, tag)
        if row is not None:
            db.delete(row)
            db.commit()
        db.close()


@pytest.mark.parametrize("roh", [b'{"name": "Pikachu", "position": Infinity}',
                                 b'{"name": "Pikachu", "confidence": NaN}',
                                 b'{"name": "Pikachu", "bbox": [0, 0, 1, Infinity]}',
                                 b'{"name": "Pikachu", "position": -5}'])
def test_scan_resolve_lehnt_unendlich_nan_und_negativ_mit_422_ab(client, roh):
    # Über /scan/resolve kommt dieselbe Struktur vom Client. Vorher: NaN-Konfidenz
    # wurde zu voller Sicherheit 1.0, Infinity sollte einen 500 auslösen (Blindprüfer).
    r = client.post("/api/v1/scan/resolve", content=roh, headers={"Content-Type": "application/json"})
    assert r.status_code == 422, r.text


# ── Nacharbeit 2 (Blindprüfer) ───────────────────────────────────────────────


def _tiefer_rumpf():
    import httpx

    return httpx.Response(200, content=b"[" * 100_000 + b"]" * 100_000)


def test_vlm_tief_verschachtelter_rumpf_wirft_nicht():
    # BLOCKER der NA1: im OpenAI-/OpenRouter-Pfad endete das mit 500 (gemessen
    # an der echten App), im Gemini-Pfad war es schon behoben.
    res = vlm.classify(_tiefer_rumpf())
    assert res.reads is None and res.fehler_art is None


def test_gemini_tief_verschachtelter_rumpf_zaehlt_mit_0_tokens():
    res = gemini._klassifiziere(_tiefer_rumpf())
    assert res.reads is None and res.tokens == 0 and res.fehler_art is None


def test_neuanlage_des_tages_mit_unlesbaren_tokens(client, monkeypatch):
    import app.api.v1.scan as scan_api
    from app.database import SessionLocal
    from app.models.gemini_usage import GeminiUsage

    tag = "2099-02-38"
    monkeypatch.setattr(scan_api, "_today_utc", lambda: tag)
    db = SessionLocal()
    try:
        scan_api._record_usage(db, RIESIG)
        db.expire_all()
        row = db.get(GeminiUsage, tag)
        assert (row.requests, row.tokens) == (1, 0)
    finally:
        row = db.get(GeminiUsage, tag)
        if row is not None:
            db.delete(row)
            db.commit()
        db.close()


@pytest.mark.parametrize("modul", ["app.services.zahlen", "app.services.cron", "app.schemas._grenzen",
                                   "app.services.fremdbild_abruf"])
def test_module_lassen_sich_als_erstes_importieren(modul):
    # NA1 hatte einen Import-Zyklus eingebaut (zahlen → app.schemas → card →
    # bild_spiegel → fremdbild_abruf → zahlen); verdeckt, weil app.main und die
    # conftest zuerst andere Module laden. Frischer Interpreter je Modul.
    import os
    import subprocess
    import sys
    from pathlib import Path

    backend = Path(__file__).resolve().parents[1]
    r = subprocess.run([sys.executable, "-c", f"import {modul}"], cwd=backend, env=os.environ.copy(),
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-800:]
