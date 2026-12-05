"""
#143 (Klassenlösung): Der Restore lehnt ab, solange irgendeine Datenbank-Arbeit
der App eine Verbindung hält (`app.database.verbindungen_ausgeliehen`). Das
trägt nur, wenn JEDE Datenbank-Arbeit der App ihre Verbindung aus `engine.pool`
leiht. Diese Datei hält das über ALLE Module unter `app/` fest: keine zweite
Engine, keine Session an `engine` vorbei, keine rohe Treiber-Verbindung.

Die Probe über die echten Einstiege (Bild-Nachladen, Backfill, eigene Session)
steht in `test_129_restore_reihenfolge.py`.
"""

import ast
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "app"

# Was eine Verbindung oder Session an `engine.pool` vorbei bauen kann.
_BAUER = {
    "create_engine", "create_async_engine", "engine_from_config",
    "sessionmaker", "async_sessionmaker", "scoped_session",
    "Session", "AsyncSession", "connect",
}
# Rohe Treiber, die eine Verbindung ohne SQLAlchemy öffnen.
_TREIBER = {"psycopg", "psycopg2", "asyncpg", "pg8000"}

# Der einzige erlaubte Ort: die eine Engine und die eine Session-Fabrik.
_ERLAUBT = {("database.py", "create_engine"), ("database.py", "sessionmaker")}


def _name(knoten: ast.expr) -> str | None:
    if isinstance(knoten, ast.Name):
        return knoten.id
    if isinstance(knoten, ast.Attribute):
        return knoten.attr
    return None


def _scan(quelle: str, rel: str) -> list[tuple[str, int, str]]:
    """Fundstellen in EINER Quelle — dieselbe Funktion für die App und die Selbstprobe."""
    funde = []
    for knoten in ast.walk(ast.parse(quelle, filename=rel)):
        if isinstance(knoten, (ast.Import, ast.ImportFrom)):
            module = [a.name for a in knoten.names] if isinstance(knoten, ast.Import) else [knoten.module or ""]
            for m in module:
                if m.split(".")[0] in _TREIBER:
                    funde.append((rel, knoten.lineno, f"import {m}"))
            continue
        if not isinstance(knoten, ast.Call):
            continue
        name = _name(knoten.func)
        if name not in _BAUER:
            continue
        if name == "connect":
            # `engine.connect()` leiht aus dem Pool — erlaubt; jedes andere
            # `.connect()` (Treiber, fremde Engine) nicht.
            ziel = knoten.func.value if isinstance(knoten.func, ast.Attribute) else None
            if ziel is not None and _name(ziel) == "engine":
                continue
        if (rel, name) in _ERLAUBT:
            continue
        funde.append((rel, knoten.lineno, name))
    return funde


def _fundstellen():
    funde = []
    for datei in sorted(APP.rglob("*.py")):
        funde += _scan(datei.read_text(encoding="utf-8"), datei.relative_to(APP).as_posix())
    return funde


def test_keine_verbindung_an_engine_pool_vorbei():
    funde = _fundstellen()
    assert funde == [], (
        "Datenbank-Zugang an `app.database.engine` vorbei — der Restore sähe diese Arbeit "
        f"nicht und könnte in fremde Zeilen schreiben lassen (#143): {funde}"
    )


def test_die_eine_engine_und_session_fabrik():
    import app.database as database

    assert database.SessionLocal.kw["bind"] is database.engine
    # `verbindungen_ausgeliehen` liest den Zähler des Pools; ein Pool ohne ihn
    # (etwa NullPool) ließe die Prüfung still wegfallen.
    assert callable(getattr(database.engine.pool, "checkedout", None)), type(database.engine.pool)


def test_waechter_schlaegt_an():
    # Selbstprobe: Der Scan muss eine zweite Engine, eine fremde Session und einen
    # rohen Treiber finden — sonst bewiese das leere Ergebnis oben nichts.
    quelle = (
        "import psycopg2\n"
        "from sqlalchemy import create_engine\n"
        "from sqlalchemy.orm import Session\n"
        "e = create_engine('x')\n"
        "s = Session(bind=e)\n"
        "c = e.connect()\n"
        "ok = engine.connect()\n"
    )
    namen = [f[2] for f in _scan(quelle, "probe.py")]
    assert namen == ["import psycopg2", "create_engine", "Session", "connect"], namen
    # Dieselben Zeilen in database.py: Engine und Fabrik erlaubt, der Rest nicht.
    namen = [f[2] for f in _scan(quelle, "database.py")]
    assert namen == ["import psycopg2", "Session", "connect"], namen
