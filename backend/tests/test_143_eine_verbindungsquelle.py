"""
#143 (Klassenlösung): Der Restore lehnt ab, solange irgendeine Datenbank-Arbeit
der App eine Verbindung hält (`app.database.verbindungen_ausgeliehen`). Das
trägt nur, wenn JEDE Datenbank-Arbeit der App ihre Verbindung aus `engine.pool`
leiht. Diese Datei hält das über ALLE Module unter `app/` fest: keine zweite
Engine, keine Session an `engine` vorbei, keine rohe Treiber-Verbindung.

Erlaubt ist je Aufrufstelle, nicht je Datei: genau EIN `create_engine` und
genau EIN `sessionmaker` in `database.py`; ein zweiter dort ist ein Fund.
Umbenennungen beim Import (`create_engine as ce`) werden aufgelöst, ein
Umbinden der Fabrik (`SessionLocal.configure(...)`) ist ein Fund.

GRENZE (statische Prüfung): Dynamische Formen — `getattr(sqlalchemy, "create_"
"engine")`, `importlib.import_module("psycopg2")`, ein über eine Variable
weitergereichter Konstruktor — sieht der Scan nicht. Ebenso wenig einen Lauf,
der committet und danach weiter wartet und schreibt: Der Scan prüft die
Verbindungsquelle, nicht die Form der Transaktionen. Die laufende Probe über die
echten Einstiege (Bild-Nachladen, Backfill, eigene Session) steht in
`test_129_restore_reihenfolge.py`.
"""

import ast
from collections import Counter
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

# Die einzigen erlaubten Aufrufstellen: die eine Engine und die eine Session-Fabrik.
_ERLAUBT = Counter({("database.py", "create_engine"): 1, ("database.py", "sessionmaker"): 1})

# Untergrenze für den Scan: Heute liegen 70 Module unter `app/` (gezählt am
# 05.12.2026). Fände der Scan deutlich weniger, prüfte er nicht mehr die App
# (verschobener Ordner, falscher Pfad) — ein leeres Ergebnis bewiese dann nichts.
_MINDEST_MODULE = 50


def _name(knoten: ast.expr) -> str | None:
    if isinstance(knoten, ast.Name):
        return knoten.id
    if isinstance(knoten, ast.Attribute):
        return knoten.attr
    return None


def _scan(quelle: str, rel: str) -> list[tuple[str, int, str]]:
    """ALLE Aufrufstellen in EINER Quelle, auch die erlaubten — dieselbe Funktion
    für die App und die Selbstprobe. Was davon erlaubt ist, entscheidet `_unerlaubt`."""
    baum = ast.parse(quelle, filename=rel)
    # Umbenennungen beim Import: `from sqlalchemy import create_engine as ce`.
    alias = {}
    for knoten in ast.walk(baum):
        if isinstance(knoten, ast.ImportFrom):
            for a in knoten.names:
                if a.asname and a.name in _BAUER:
                    alias[a.asname] = a.name
    funde = []
    for knoten in ast.walk(baum):
        if isinstance(knoten, (ast.Import, ast.ImportFrom)):
            module = [a.name for a in knoten.names] if isinstance(knoten, ast.Import) else [knoten.module or ""]
            for m in module:
                if m.split(".")[0] in _TREIBER:
                    funde.append((rel, knoten.lineno, f"import {m}"))
            continue
        if not isinstance(knoten, ast.Call):
            continue
        name = _name(knoten.func)
        if isinstance(knoten.func, ast.Name):
            name = alias.get(name, name)
        if name == "configure" and isinstance(knoten.func, ast.Attribute) and _name(knoten.func.value) == "SessionLocal":
            # Bindet die eine Fabrik an eine andere Engine um (Gegenprüfer der Klassenlösung).
            funde.append((rel, knoten.lineno, "SessionLocal.configure"))
            continue
        if name not in _BAUER:
            continue
        if name == "connect":
            # `engine.connect()` leiht aus dem Pool — erlaubt; jedes andere
            # `.connect()` (Treiber, fremde Engine) nicht.
            ziel = knoten.func.value if isinstance(knoten.func, ast.Attribute) else None
            if ziel is not None and _name(ziel) == "engine":
                continue
        funde.append((rel, knoten.lineno, name))
    return sorted(funde, key=lambda f: f[1])


def _unerlaubt(funde: list[tuple[str, int, str]]) -> list[tuple[str, int, str]]:
    """Zieht je erlaubter (Datei, Name) genau so viele Aufrufstellen ab, wie erlaubt sind."""
    rest = Counter(_ERLAUBT)
    ergebnis = []
    for f in funde:
        if rest[(f[0], f[2])] > 0:
            rest[(f[0], f[2])] -= 1
            continue
        ergebnis.append(f)
    return ergebnis


def _alle_module():
    return sorted(APP.rglob("*.py"))


def _fundstellen():
    funde = []
    for datei in _alle_module():
        funde += _scan(datei.read_text(encoding="utf-8"), datei.relative_to(APP).as_posix())
    return funde


def test_keine_verbindung_an_engine_pool_vorbei():
    module = _alle_module()
    assert len(module) >= _MINDEST_MODULE, (len(module), APP)
    funde = _fundstellen()
    # Der Scan sieht die eine Engine und die eine Fabrik — sonst prüft er die App nicht.
    assert sorted((f[0], f[2]) for f in funde if f[0] == "database.py") == sorted(_ERLAUBT), funde
    unerlaubt = _unerlaubt(funde)
    assert unerlaubt == [], (
        "Datenbank-Zugang an `app.database.engine` vorbei — der Restore sähe diese Arbeit "
        f"nicht und könnte in fremde Zeilen schreiben lassen (#143): {unerlaubt}"
    )


def test_die_eine_engine_und_session_fabrik():
    import app.database as database

    assert database.SessionLocal.kw["bind"] is database.engine
    # `verbindungen_ausgeliehen` liest den Zähler des Pools; ein Pool ohne ihn
    # (etwa NullPool) ließe die Prüfung still wegfallen.
    assert callable(getattr(database.engine.pool, "checkedout", None)), type(database.engine.pool)


def test_waechter_schlaegt_an():
    # Selbstprobe über DIESELBEN Funktionen wie der Wächter (`_scan` + `_unerlaubt`):
    # Der Scan muss eine zweite Engine, eine fremde Session, einen rohen Treiber und
    # eine umbenannte Engine finden — sonst bewiese das leere Ergebnis oben nichts.
    quelle = (
        "import psycopg2\n"
        "from sqlalchemy import create_engine\n"
        "from sqlalchemy import create_engine as baue\n"
        "from sqlalchemy.orm import Session, sessionmaker\n"
        "e = create_engine('x')\n"
        "s = Session(bind=e)\n"
        "c = e.connect()\n"
        "ok = engine.connect()\n"
        "f = sessionmaker(bind=e)\n"
        "zweite = baue('y')\n"
        "SessionLocal.configure(bind=e)\n"
    )
    namen = [f[2] for f in _unerlaubt(_scan(quelle, "probe.py"))]
    assert namen == ["import psycopg2", "create_engine", "Session", "connect", "sessionmaker", "create_engine",
                     "SessionLocal.configure"], namen
    # Dieselben Zeilen in database.py: je EINE Engine und EINE Fabrik erlaubt —
    # die zweite (umbenannte) Engine und das Umbinden bleiben Funde.
    namen = [f[2] for f in _unerlaubt(_scan(quelle, "database.py"))]
    assert namen == ["import psycopg2", "Session", "connect", "create_engine", "SessionLocal.configure"], namen
