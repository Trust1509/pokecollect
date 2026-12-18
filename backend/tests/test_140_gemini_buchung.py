"""
#140: Die Gemini-Tagesbuchung ist ein atomares Upsert; die Zahlengrenzen sind
festgehalten; jedes Modul unter app/ lässt sich als erstes importieren.
#145: gebucht wird je Versuch (`_versuch_buchen`, atomar mit dem Tageslimit)
und je gültiger Antwort die Tokens (`_tokens_buchen`), beides in eigener
Transaktion mit Sperrfrist.

Nebenläufigkeit mit ERZWUNGENEM Fenster: Sitzung A bucht in einer offenen
Transaktion (hält die Zeilen- bzw. Schlüsselsperre), die Buchung läuft in
einem Thread, der Test belegt über pg_stat_activity, dass der Thread wirklich
auf die Sperre wartet, und bestätigt erst dann. Ohne dieses Fenster beweist ein
Nebenläufigkeitstest nichts. Alle Werte erfunden (Testtage 2099-*, Tokenwerte
7 und 3).
"""

import logging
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


def _buche(tag, tokens, limit=0):
    """Ein Versuch samt Tokens seiner Antwort, wie der Scan es tut (#145)."""
    erlaubt = scan_api._versuch_buchen(tag, limit) is None
    if erlaubt:
        scan_api._tokens_buchen(tag, tokens)
    return erlaubt


def _gleichzeitig(tag, vorher, a_schreibt=None, thread=None):
    """Sitzung A bucht (Tokens 7) OHNE Bestätigung, Thread bucht (Tokens 3); dann A bestätigen.

    `a_schreibt`/`thread` ersetzen die Standard-Buchungen (Limit-Proben unten).
    Rückgabe: (requests, tokens) danach und das Ergebnis des Threads."""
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
            if a_schreibt is not None:
                a.execute(text(a_schreibt), {"d": tag})
            elif vorher is None:
                a.execute(text("INSERT INTO gemini_usage (day, requests, tokens) VALUES (:d, 1, 7)"), {"d": tag})
            else:
                a.execute(text("UPDATE gemini_usage SET requests = requests + 1, tokens = tokens + 7 "
                               "WHERE day = :d"), {"d": tag})

            ergebnis = []

            def lauf():
                try:
                    ergebnis.append(thread() if thread else _buche(tag, 3))
                except Exception as exc:  # pragma: no cover
                    fehler.append(exc)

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
            return (row.requests, row.tokens), ergebnis
        finally:
            db.close()
    finally:
        _tag_aufraeumen(tag)


def test_zwei_gleichzeitige_buchungen_mit_tageszeile(client):
    assert _gleichzeitig("2099-03-01", (5, 10))[0] == (7, 20)


def test_zwei_gleichzeitige_buchungen_ohne_tageszeile(client):
    assert _gleichzeitig("2099-03-02", None)[0] == (2, 10)


def test_einzelbuchung_bleibt_plus_eins(client):
    _tag_aufraeumen("2099-03-03")
    db = SessionLocal()
    try:
        assert _buche("2099-03-03", 7)
        assert _buche("2099-03-03", 3)
        db.expire_all()
        row = db.get(GeminiUsage, "2099-03-03")
        assert (row.requests, row.tokens) == (2, 10)
    finally:
        db.close()
        _tag_aufraeumen("2099-03-03")


@pytest.mark.parametrize("vorher", [(INT4_MAX, 0), (INT4_MAX, INT4_MAX), (INT4_MAX - 1, INT4_MAX - 3)])
def test_requests_und_tokens_laufen_nicht_ueber_int4(client, vorher):
    tag = "2099-03-04"
    _tag_aufraeumen(tag)
    db = SessionLocal()
    try:
        db.add(GeminiUsage(day=tag, requests=vorher[0], tokens=vorher[1]))
        db.commit()
        assert _buche(tag, 7)
        assert _buche(tag, 7)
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


def _import_umgebung(backend):
    """#145 Punkt 8: `backend` ausdrücklich in den Suchpfad. Vorher verließ sich
    der Wächter darauf, dass `python -c` das Arbeitsverzeichnis einträgt — mit
    gesetztem PYTHONSAFEPATH tut es das nicht, und jedes Modul schlug fehl."""
    env = os.environ.copy()
    env.pop("PYTHONSAFEPATH", None)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(backend), env.get("PYTHONPATH", "")) if p)
    return env


def test_jedes_modul_unter_app_laesst_sich_als_erstes_importieren():
    # Frischer Interpreter je Modul: app.main und die conftest laden sonst zuerst
    # andere Module und verdecken Import-Zyklen (#138 NA1). Vier zugleich
    # (#145 Punkt 8: seriell rund 30 s); jeder bleibt ein eigener Prozess.
    from concurrent.futures import ThreadPoolExecutor

    backend, mods = _alle_module()
    assert len(mods) >= 60, "Modulliste unplausibel klein"
    env = _import_umgebung(backend)

    def probe(modul):
        r = subprocess.run([sys.executable, "-c", f"import {modul}"], cwd=backend, env=env,
                           capture_output=True, text=True, timeout=120)
        return None if r.returncode == 0 else (modul, r.stderr[-300:])

    with ThreadPoolExecutor(max_workers=4) as pool:
        rot = [x for x in pool.map(probe, mods) if x is not None]
    assert not rot, f"{len(rot)} Module nicht importierbar: {rot}"


def test_import_waechter_haelt_mit_pythonsafepath(monkeypatch, tmp_path):
    # Gegenprobe zu Punkt 8: mit PYTHONSAFEPATH und fremdem Arbeitsverzeichnis
    # findet die Wächter-Umgebung app.* trotzdem.
    backend, _ = _alle_module()
    monkeypatch.setenv("PYTHONSAFEPATH", "1")
    r = subprocess.run([sys.executable, "-c", "import app.services.zahlen"], cwd=tmp_path,
                       env=_import_umgebung(backend), capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-800:]


# ── #145: Limit atomar je Versuch, eigene Transaktion, Sperrfrist, Log ────────


def test_limit_erlaubt_genau_bis_zur_grenze(client):
    tag = "2099-03-10"
    _tag_aufraeumen(tag)
    try:
        assert [scan_api._versuch_buchen(tag, 2) for _ in range(3)] == [None, None, "tageslimit"]
        db = SessionLocal()
        try:
            assert db.get(GeminiUsage, tag).requests == 2, "ein abgelehnter Versuch darf nicht zählen"
        finally:
            db.close()
    finally:
        _tag_aufraeumen(tag)


def test_limit_0_ist_unbegrenzt(client):
    tag = "2099-03-11"
    _tag_aufraeumen(tag)
    try:
        assert [scan_api._versuch_buchen(tag, 0) for _ in range(3)] == [None, None, None]
        db = SessionLocal()
        try:
            assert db.get(GeminiUsage, tag).requests == 3
        finally:
            db.close()
    finally:
        _tag_aufraeumen(tag)


def test_limit_haelt_bei_gleichzeitigem_versuch_mit_tageszeile(client):
    # #145 Punkt 2: A hebt den Zähler auf die Grenze (3), ohne zu bestätigen; der
    # Thread wartet auf die Sperre und muss DANACH den neuen Stand sehen. Vorher
    # las die Prüfung 2 und ließ den Scan laufen.
    tag = "2099-03-12"
    stand, ergebnis = _gleichzeitig(
        tag, (2, 0), a_schreibt="UPDATE gemini_usage SET requests = requests + 1 WHERE day = :d",
        thread=lambda: scan_api._versuch_buchen(tag, 3))
    assert ergebnis == ["tageslimit"]
    assert stand == (3, 0)


def test_limit_haelt_bei_gleichzeitigem_versuch_ohne_tageszeile(client):
    tag = "2099-03-13"
    stand, ergebnis = _gleichzeitig(
        tag, None, a_schreibt="INSERT INTO gemini_usage (day, requests, tokens) VALUES (:d, 1, 0)",
        thread=lambda: scan_api._versuch_buchen(tag, 1))
    assert ergebnis == ["tageslimit"]
    assert stand == (1, 0)


def test_buchung_laesst_die_request_session_unberuehrt(client):
    # #145 Punkt 3: Vorher bestätigte die Buchung die Request-Session mit — samt
    # allem, was sie schon trug. Jetzt bucht sie in eigener Transaktion.
    tag, fremd = "2099-03-14", "2099-03-15"
    _tag_aufraeumen(tag)
    _tag_aufraeumen(fremd)
    db = SessionLocal()
    try:
        db.add(GeminiUsage(day=fremd, requests=5, tokens=5))
        db.flush()  # offene Änderung der Request-Session
        assert _buche(tag, 7)
        anders = SessionLocal()
        try:
            assert anders.get(GeminiUsage, fremd) is None, "Buchung hat die Request-Session bestätigt"
            row = anders.get(GeminiUsage, tag)
            assert (row.requests, row.tokens) == (1, 7)
        finally:
            anders.close()
        assert db.get(GeminiUsage, fremd) is not None, "Buchung hat die Request-Session zurückgerollt"
        db.rollback()
    finally:
        db.close()
        _tag_aufraeumen(tag)
        _tag_aufraeumen(fremd)


def _warnungen(caplog):
    return [r for r in caplog.records if r.name == scan_api.log.name and r.levelno == logging.WARNING]


def test_gescheiterte_tokenbuchung_warnt_kurz_und_laesst_die_session_nutzbar(client, monkeypatch,
                                                                            caplog):
    # #140 NA1 / #145 Punkte 5, 6, 9: Tokenwert 2**40 erzwingt den int4-Überlauf.
    # Die Warnung steht auf Stufe WARNING (Mutante → debug fällt hier), nennt die
    # Fehlerart samt SQLSTATE und NICHT das ganze SQL. Die Request-Session bleibt
    # nutzbar (der Scan liest danach mit ihr weiter).
    from app.services.scan import vlm

    tag = "2099-03-09"
    _tag_aufraeumen(tag)
    db = SessionLocal()
    try:
        db.execute(text("SELECT 1"))  # offene Lese-Transaktion wie im Scan-Request
        assert scan_api._versuch_buchen(tag, 0) is None
        monkeypatch.setattr(vlm, "token_zahl", lambda t: 2**40)
        caplog.set_level(logging.DEBUG, logger=scan_api.log.name)
        scan_api._tokens_buchen(tag, 1)
        w = _warnungen(caplog)
        assert len(w) == 1, caplog.records
        assert "SQLSTATE 22003" in w[0].getMessage()
        assert "INSERT" not in w[0].getMessage(), "das ganze SQL gehört nicht ins Log"
        assert db.execute(text("SELECT 42")).scalar() == 42
    finally:
        db.rollback()
        db.close()
        _tag_aufraeumen(tag)


def test_gescheiterte_versuchsbuchung_sendet_nicht_und_warnt(client, monkeypatch, caplog):
    # #145 NA1 (Fremdprüfer, BLOCKER): Ein Versuch, der sich nicht zählen lässt,
    # geht nicht hinaus — vorher lief er ungezählt (fail-open). Ausgelöst über
    # eine Buchungsanweisung, die in der Datenbank scheitert (Division durch 0).
    tag = "2099-03-16"
    _tag_aufraeumen(tag)
    monkeypatch.setattr(scan_api, "_VERSUCH_SQL", text("SELECT 1 / 0 WHERE :day <> '' OR :grenze > 0 OR :kappe > 0"))
    caplog.set_level(logging.DEBUG, logger=scan_api.log.name)
    try:
        assert scan_api._versuch_buchen(tag, 0) == "zaehlung_fehler"
        w = _warnungen(caplog)
        assert len(w) == 1 and "SQLSTATE 22012" in w[0].getMessage(), caplog.records
    finally:
        _tag_aufraeumen(tag)


@pytest.mark.parametrize("stand, limit, erwartet, danach", [
    # Limit über INT4_MAX, Zähler am Deckel: vorher erlaubt (der Deckel hielt den
    # Zähler fest, „requests < Limit" blieb wahr) — Fremdprüfer NA1.
    (INT4_MAX, INT4_MAX + 1, "tageslimit", INT4_MAX),
    (INT4_MAX, 2**40, "tageslimit", INT4_MAX),
    # Rohwert über bigint (Restore eines Alt-Backups): vorher scheiterte das CAST,
    # und der Versuch lief ungezählt — Blindprüfer NA1. Jetzt zählt er.
    (2, 10**20, None, 3),
    # Zähler am Deckel ohne Limit: weiter erlaubt, ohne Warnung, bleibt gedeckelt
    # (die Mutante „ohne LEAST/bigint“ scheitert hier mit 22003 — Blindprüfer NA1).
    (INT4_MAX, 0, None, INT4_MAX),
])
def test_limit_an_der_int4_grenze(client, caplog, stand, limit, erwartet, danach):
    tag = "2099-03-18"
    _tag_aufraeumen(tag)
    caplog.set_level(logging.DEBUG, logger=scan_api.log.name)
    try:
        db = SessionLocal()
        db.add(GeminiUsage(day=tag, requests=stand, tokens=0))
        db.commit()
        db.close()
        assert scan_api._versuch_buchen(tag, limit) == erwartet
        assert not _warnungen(caplog), caplog.records
        db = SessionLocal()
        try:
            assert db.get(GeminiUsage, tag).requests == danach
        finally:
            db.close()
    finally:
        _tag_aufraeumen(tag)


def test_sperrfrist_bleibt_nicht_an_den_pool_verbindungen_haengen(client):
    # #145 NA1 (Blindprüfer): `SET` statt `SET LOCAL` ließe lock_timeout an der
    # Verbindung kleben, die in den Pool zurückgeht — alle Pool-Verbindungen
    # gleichzeitig ausleihen und nachsehen.
    tag = "2099-03-19"
    _tag_aufraeumen(tag)
    try:
        assert _buche(tag, 1)
        n = engine.pool.checkedin()
        assert n >= 1
        konns = [engine.connect() for _ in range(n)]
        try:
            werte = {k.execute(text("SHOW lock_timeout")).scalar() for k in konns}
        finally:
            for k in konns:
                k.close()
        assert werte == {"0"}, werte
    finally:
        _tag_aufraeumen(tag)


def test_buchung_wartet_nur_begrenzt_auf_eine_fremde_sperre(client, caplog):
    # #145 Punkt 4: A hält die Tageszeile gesperrt (wie eine fremde Sitzung, etwa
    # psql oder ein zweiter Prozess). Die Buchung gibt nach der Sperrfrist (2 s)
    # auf, statt unbegrenzt zu warten; der Versuch wird dann NICHT gesendet (NA1),
    # mit Warnung.
    tag = "2099-03-17"
    _tag_aufraeumen(tag)
    caplog.set_level(logging.DEBUG, logger=scan_api.log.name)
    a = None
    t = None
    try:
        db = SessionLocal()
        db.add(GeminiUsage(day=tag, requests=4, tokens=4))
        db.commit()
        db.close()
        a = SessionLocal()
        a.execute(text("UPDATE gemini_usage SET requests = requests WHERE day = :d"), {"d": tag})
        ergebnis = []

        dauer = []

        def lauf():
            start = time.monotonic()
            ergebnis.append(scan_api._versuch_buchen(tag, 0))
            dauer.append(time.monotonic() - start)
            scan_api._tokens_buchen(tag, 3)
            ergebnis.append("fertig")

        # Im Thread mit Frist: Ohne Sperrfrist wartete die Buchung unbegrenzt —
        # der Test soll dann rot werden, nicht hängen (a.rollback() unten löst
        # ihn). Zwei Buchungen à 2 s passen in 7 s, eine Frist ab ~4 s je
        # Buchung nicht mehr (NA1, Blindprüfer: vorher hielt der Test 6 s für richtig).
        t = threading.Thread(target=lauf)
        t.start()
        t.join(timeout=7)
        assert not t.is_alive(), "Buchung wartet zu lange auf die fremde Sperre"
        assert ergebnis == ["zaehlung_fehler", "fertig"]
        # NA2 (Blindprüfer) + #155: die Sperrfrist selbst festhalten — 2 s, nicht
        # „irgendwas unter 3,5 s". lock_timeout löst nie vor der Frist aus, darum
        # genügt unten ein Abstand von nur 0,05 s (gemessen 2,01 s); oben 0,5 s
        # Luft für Last. Mutanten ab 2,5 s und unter 1,95 s (z. B. 1900 ms) fallen heraus.
        assert 1.95 <= dauer[0] < 2.5, f"Sperrfrist {dauer[0]:.2f} s statt 2 s"
        w = _warnungen(caplog)
        assert len(w) == 2 and all("SQLSTATE 55P03" in x.getMessage() for x in w), caplog.records
        if a is not None:
            a.rollback()
        db = SessionLocal()
        try:
            row = db.get(GeminiUsage, tag)
            assert (row.requests, row.tokens) == (4, 4)
        finally:
            db.close()
    finally:
        # NA2 (Blindprüfer): Aufräumen auch im roten Weg.
        if a is not None:
            a.rollback()
            a.close()
        if t is not None:
            t.join(timeout=15)
        _tag_aufraeumen(tag)
