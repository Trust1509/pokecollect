"""
#140: Die Gemini-Tagesbuchung ist ein atomares Upsert; die Zahlengrenzen sind
festgehalten; jedes Modul unter app/ lässt sich als erstes importieren.

Nebenläufigkeit mit ERZWUNGENEM Fenster: Sitzung A bucht in einer offenen
Transaktion (hält die Zeilen- bzw. Schlüsselsperre), `_record_usage` läuft in
einem Thread mit eigener Session, der Test belegt über pg_stat_activity, dass der
Thread wirklich auf die Sperre wartet, und bestätigt erst dann. Ohne dieses
Fenster beweist ein Nebenläufigkeitstest nichts. Alle Werte erfunden (Testtage
2099-*, Tokenwerte 7 und 3).
"""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from sqlalchemy import text

import app.api.v1.scan as scan_api
from app.database import SessionLocal, engine
from app.models.gemini_usage import GeminiUsage
from app.services.zahlen import INT4_MAX


def _tag_aufraeumen(tag):
    db = SessionLocal()
    try:
        row = db.get(GeminiUsage, tag)
        if row is not None:
            db.delete(row)
            db.commit()
    finally:
        db.close()


def _wartet_auf_sperre(a_pid, frist=3.0):
    """True, sobald eine ANDERE Verbindung auf eine Sperre wartet (eigene Verbindung, Frist)."""
    ende = time.monotonic() + frist
    with engine.connect() as konn:
        while time.monotonic() < ende:
            n = konn.execute(
                text("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                     "AND pid <> :a AND datname = current_database() "
                     "AND query ILIKE '%gemini_usage%'"),
                {"a": a_pid},
            ).scalar()
            konn.rollback()
            if n:
                return True
            time.sleep(0.05)
    return False


def _gleichzeitig(monkeypatch, tag, vorher):
    """Sitzung A bucht (Tokens 7) OHNE Bestätigung, Thread bucht (Tokens 3); dann A bestätigen."""
    monkeypatch.setattr(scan_api, "_today_utc", lambda: tag)
    _tag_aufraeumen(tag)
    try:
        if vorher is not None:
            db = SessionLocal()
            db.add(GeminiUsage(day=tag, requests=vorher[0], tokens=vorher[1]))
            db.commit()
            db.close()
        a = SessionLocal()
        fehler = []
        t = None
        try:
            a_pid = a.execute(text("SELECT pg_backend_pid()")).scalar()
            if vorher is None:
                a.execute(text("INSERT INTO gemini_usage (day, requests, tokens) VALUES (:d, 1, 7)"), {"d": tag})
            else:
                a.execute(text("UPDATE gemini_usage SET requests = requests + 1, tokens = tokens + 7 "
                               "WHERE day = :d"), {"d": tag})

            def lauf():
                s = SessionLocal()
                try:
                    scan_api._record_usage(s, 3)
                except Exception as exc:  # pragma: no cover
                    fehler.append(exc)
                finally:
                    s.close()

            t = threading.Thread(target=lauf)
            t.start()
            wartet = _wartet_auf_sperre(a_pid)
            a.commit()
            t.join(timeout=15)
            assert not t.is_alive()
            assert not fehler, fehler
            assert wartet, "der Thread hat nicht auf die Sperre gewartet: Fenster nicht erzwungen"
        finally:
            a.close()  # gibt A frei (Rollback), falls oben etwas scheiterte …
            if t is not None:
                t.join(timeout=15)  # … dann endet auch der Thread (#140 NA1, Fremdprüfer)
        db = SessionLocal()
        try:
            row = db.get(GeminiUsage, tag)
            return row.requests, row.tokens
        finally:
            db.close()
    finally:
        _tag_aufraeumen(tag)


def test_zwei_gleichzeitige_buchungen_mit_tageszeile(client, monkeypatch):
    assert _gleichzeitig(monkeypatch, "2099-03-01", (5, 10)) == (7, 20)


def test_zwei_gleichzeitige_buchungen_ohne_tageszeile(client, monkeypatch):
    assert _gleichzeitig(monkeypatch, "2099-03-02", None) == (2, 10)


def test_einzelbuchung_bleibt_plus_eins(client, monkeypatch):
    monkeypatch.setattr(scan_api, "_today_utc", lambda: "2099-03-03")
    _tag_aufraeumen("2099-03-03")
    db = SessionLocal()
    try:
        scan_api._record_usage(db, 7)
        scan_api._record_usage(db, 3)
        db.expire_all()
        row = db.get(GeminiUsage, "2099-03-03")
        assert (row.requests, row.tokens) == (2, 10)
    finally:
        db.close()
        _tag_aufraeumen("2099-03-03")


@pytest.mark.parametrize("vorher", [(INT4_MAX, 0), (INT4_MAX, INT4_MAX), (INT4_MAX - 1, INT4_MAX - 3)])
def test_requests_und_tokens_laufen_nicht_ueber_int4(client, monkeypatch, vorher):
    tag = "2099-03-04"
    monkeypatch.setattr(scan_api, "_today_utc", lambda: tag)
    _tag_aufraeumen(tag)
    db = SessionLocal()
    try:
        db.add(GeminiUsage(day=tag, requests=vorher[0], tokens=vorher[1]))
        db.commit()
        scan_api._record_usage(db, 7)
        scan_api._record_usage(db, 7)
        db.expire_all()
        row = db.get(GeminiUsage, tag)
        assert row.requests == min(INT4_MAX, vorher[0] + 2), "Buchung darf nicht still scheitern"
        assert row.tokens == min(INT4_MAX, vorher[1] + 14)
    finally:
        db.close()
        _tag_aufraeumen(tag)


def test_int4_max_ist_woertlich_festgehalten():
    assert INT4_MAX == 2147483647


def test_scan_resolve_position_an_der_int4_grenze(client):
    r = client.post("/api/v1/scan/resolve", json={"position": 2**31})
    assert r.status_code == 422, r.text
    r = client.post("/api/v1/scan/resolve", json={"position": 2**31 - 1})
    # #140 NA1 (Blindprüfer): „!= 422" ließe auch einen 500 durch.
    assert r.status_code == 200, r.text


def _alle_module():
    backend = Path(__file__).resolve().parents[1]
    mods = []
    for p in sorted((backend / "app").rglob("*.py")):
        teile = list(p.relative_to(backend).with_suffix("").parts)
        if teile[-1] == "__init__":
            teile.pop()
        mods.append(".".join(teile))
    return backend, mods


def test_jedes_modul_unter_app_laesst_sich_als_erstes_importieren():
    # Frischer Interpreter je Modul: app.main und die conftest laden sonst zuerst
    # andere Module und verdecken Import-Zyklen (#138 NA1).
    backend, mods = _alle_module()
    assert len(mods) >= 60, "Modulliste unplausibel klein"
    rot = []
    for modul in mods:
        r = subprocess.run([sys.executable, "-c", f"import {modul}"], cwd=backend, env=os.environ.copy(),
                           capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            rot.append((modul, r.stderr[-300:]))
    assert not rot, f"{len(rot)} Module nicht importierbar: {rot}"


def test_gescheiterte_buchung_laesst_die_session_nutzbar(monkeypatch):
    # #140 NA1 (Blindprüfer, gemessen): Kein Test erreichte den Fehlerzweig; die
    # Mutante „db.rollback() → pass" überlebte. Der Scan nutzt dieselbe Session
    # nach der Buchung weiter (resolve_reads) — ohne Rollback: „current transaction
    # is aborted“, also ein Scan-500. Tokenwert 2**40 erzwingt den int4-Überlauf.
    from app.services.scan import vlm

    tag = "2099-03-09"
    monkeypatch.setattr(scan_api, "_today_utc", lambda: tag)
    echt = vlm.token_zahl
    monkeypatch.setattr(vlm, "token_zahl", lambda t: 2**40)
    db = SessionLocal()
    try:
        db.execute(text("SELECT 1"))  # offene Lese-Transaktion wie im Scan-Request
        scan_api._record_usage(db, 1)
        assert db.execute(text("SELECT 42")).scalar() == 42
    finally:
        monkeypatch.setattr(vlm, "token_zahl", echt)
        db.rollback()
        db.close()
        _tag_aufraeumen(tag)
