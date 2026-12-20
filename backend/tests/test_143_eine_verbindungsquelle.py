"""
#143 (Klassenlösung): Der Restore lehnt ab, solange irgendeine Datenbank-Arbeit
der App eine Verbindung hält (`app.database.verbindungen_ausgeliehen`). Das
trägt nur, wenn JEDE Datenbank-Arbeit der App ihre Verbindung aus `engine.pool`
leiht. Diese Datei hält das über ALLE Module unter `app/` fest: keine zweite
Engine, keine Session an `engine` vorbei, keine rohe Treiber-Verbindung.

Erlaubt ist je Aufrufstelle, nicht je Datei: genau EIN `create_engine` und
genau EIN `sessionmaker` in `database.py`; ein zweiter dort ist ein Fund.
Umbenennungen beim Import (`create_engine as ce`) werden aufgelöst. Ein
Umbinden der Fabrik ist ein Fund (#147 und NA1): jeder Zugriff auf `<x>.kw`,
jedes Schreiben auf `<x>.bind`, jedes Argument `bind=`, `binds=` oder
`bind_arguments=` und jedes `configure(**...)`. `.connect()` ist nur auf der
EINEN Engine erlaubt — dem Namen, den `from app.database import engine [as x]`
(oder relativ — nur in der Tiefe, die vom Modul aus wirklich auf `app.database` zeigt:
`from .database` in `app/x.py`, `from ..database` in `app/pkg/x.py`) bindet, `database.engine` und
`app.database.engine`, auch hinter `.execution_options(...)` und auf
`engine.pool`; ein `engine` aus jedem anderen Modul — auch `fremd.database` —
ist schon beim Import ein Fund. Ebenso (#150): `dispose()` auf irgendetwas (der
Pool würde getauscht, `checkedout()` sähe danach 0, obwohl eine Session ihre
Verbindung aus dem alten Pool hält) und jedes Schreiben auf `.pool`
(`engine.pool = engine.pool.recreate()`). Ebenso (#162): `.detach()` auf
irgendetwas (die Verbindung verließe den Pool, `checkedout()` sähe 0, die
Transaktion liefe weiter), `del engine.pool`, jeder Zugriff auf ein
Unterstrich-Attribut von `.pool` (`_overflow`, `_do_return_conn` …) und ein
Alias auf `dispose` (`d = engine.dispose; d()`). jede Zuweisung an ein
Attribut von `engine.pool` (`engine.pool.checkedout = …`) und Unterstrich-Zugriffe
auf `type(engine.pool)`. `engine.pool.raw_connection()` bleibt ein Fund: Die
Methode gibt es auf `Pool` nicht, `engine.raw_connection()` ist erlaubt. Die Selbstprobe unten listet je Form eine Zeile.

GRENZE (statische Prüfung, die Liste der Formen ist eine Aufzählung, keine
Garantie): `pool` als Name (`p = engine.pool; p._overflow`) verfolgt der Scan nicht
über die Zuweisung hinaus; Unterstrich-Zugriffe prüft er nur direkt auf `.pool`.
Dynamische Formen — `getattr(sqlalchemy, "create_" "engine")`,
`importlib.import_module("psycopg2")`, ein über eine Variable weitergereichter
Konstruktor oder eine Engine, `setattr(fabrik, "kw", ...)`, `vars(fabrik)` —
sieht der Scan nicht; ebenso wenig `.begin()` auf einer fremden Engine (der
Name `begin` gehört auch Sessions und Verbindungen und wird nicht geprüft) und
keine Engine, die eine Bibliothek außerhalb von `app/` baut. Ebenso wenig einen Lauf,
der committet und danach weiter wartet und schreibt: Der Scan prüft die
Verbindungsquelle, nicht die Form der Transaktionen. Die laufende Probe über die
echten Einstiege (Bild-Nachladen, Backfill, eigene Session) steht in
`test_129_restore_reihenfolge.py`.
"""

import ast
from collections import Counter
from pathlib import Path, PurePosixPath

APP = Path(__file__).resolve().parent.parent / "app"

# Was eine Verbindung oder Session an `engine.pool` vorbei bauen kann.
_BAUER = {
    "create_engine", "create_async_engine", "engine_from_config",
    "async_engine_from_config", "create_pool_from_url", "Engine",
    "sessionmaker", "async_sessionmaker", "scoped_session", "async_scoped_session",
    "Session", "AsyncSession", "connect",
    # private Wege am Zähler `checkedout()` vorbei (Blind- und Gegenprüfer #147)
    "_creator", "_create_connection", "_invoke_creator", "_ConnectionRecord",
    # #150: Pool der einen Engine tauschen / eine Session-Klasse an eine fremde
    # Engine binden (`SessionLocal.class_(pg)`)
    "dispose", "class_",
}
# Dazu jeder Aufruf eines Namens, der auf „Pool" endet (QueuePool, NullPool …).
# Rohe Treiber, die eine Verbindung ohne SQLAlchemy öffnen.
_TREIBER = {"psycopg", "psycopg2", "psycopg_pool", "asyncpg", "pg8000"}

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


def _ebene_zu_app(rel: str) -> int:
    """Wie viele Punkte ein relativer Import braucht, um von diesem Modul aus das
    Paket `app` zu erreichen: `main.py` → 1 (`from .database`), `services/x.py` → 2
    (`from ..database`) (#162 Punkt 3)."""
    return len(PurePosixPath(rel).parts)


def _ist_app_database(knoten: ast.ImportFrom, rel: str) -> bool:
    """`from app.database import …` oder relativ in GENAU der Tiefe, die auf
    `app.database` zeigt (#150: nicht jedes Modul, dessen Name auf `database` endet;
    #162: nicht jede Tiefe — `from .database` in `app/services/x.py` meint
    `app.services.database`)."""
    herkunft = knoten.module or ""
    if knoten.level:
        return herkunft == "database" and knoten.level == _ebene_zu_app(rel)
    return herkunft == "app.database"


def _engine_quelle(baum: ast.AST, rel: str) -> tuple[set[str], set[str], list[tuple[str, int, str]]]:
    """Welche Namen in dieser Quelle die EINE Engine bzw. das Modul `app.database`
    meinen (#147 NA1): `from app.database import engine [as x]`, `from .database
    import engine`, `import app.database as d`, `from app import database`. Ein
    Name `engine` aus einem ANDEREN Modul ist ein Fund (Fremdprüfer #147: `from
    fremd import engine; engine.connect()` blieb grün)."""
    engines = {"engine"} if rel == "database.py" else set()
    module = set()
    funde = []
    for knoten in ast.walk(baum):
        if isinstance(knoten, ast.ImportFrom):
            herkunft = knoten.module or ""
            for a in knoten.names:
                if a.name == "engine":
                    if _ist_app_database(knoten, rel):
                        engines.add(a.asname or "engine")
                    else:
                        funde.append((rel, knoten.lineno, f"engine aus {'.' * knoten.level}{herkunft}"))
                elif a.name == "database" and (
                        (knoten.level == 0 and herkunft == "app")
                        or (knoten.level == _ebene_zu_app(rel) and not herkunft)):
                    module.add(a.asname or "database")
        elif isinstance(knoten, ast.Import):
            for a in knoten.names:
                if a.name == "app.database" and a.asname:
                    module.add(a.asname)
    return engines, module, funde


def _ist_die_engine(knoten: ast.expr, engines: set[str], module: set[str]) -> bool:
    """`engine`, ein Alias davon, `database.engine`, `app.database.engine` —
    auch hinter `.execution_options(...)`."""
    if isinstance(knoten, ast.Name):
        return knoten.id in engines
    if isinstance(knoten, ast.Attribute) and knoten.attr == "engine":
        wert = knoten.value
        return (isinstance(wert, ast.Name) and wert.id in module) or (
            isinstance(wert, ast.Attribute) and wert.attr == "database"
            and isinstance(wert.value, ast.Name) and wert.value.id == "app")
    if isinstance(knoten, ast.Call) and isinstance(knoten.func, ast.Attribute) \
            and knoten.func.attr == "execution_options":
        return _ist_die_engine(knoten.func.value, engines, module)
    return False


def _ist_pool(knoten: ast.expr) -> bool:
    """`<x>.pool` oder ein Name `pool` (#162)."""
    if isinstance(knoten, ast.Call) and isinstance(knoten.func, ast.Name) \
            and knoten.func.id == "type" and len(knoten.args) == 1:
        knoten = knoten.args[0]  # `type(engine.pool)._x`
    return (isinstance(knoten, ast.Attribute) and knoten.attr == "pool") or (
        isinstance(knoten, ast.Name) and knoten.id == "pool")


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
    engines, module, funde = _engine_quelle(baum, rel)
    als_aufruf = {id(k.func) for k in ast.walk(baum) if isinstance(k, ast.Call)}
    for knoten in ast.walk(baum):
        if isinstance(knoten, (ast.Import, ast.ImportFrom)):
            namen = [a.name for a in knoten.names] if isinstance(knoten, ast.Import) else [knoten.module or ""]
            for m in namen:
                if m.split(".")[0] in _TREIBER:
                    funde.append((rel, knoten.lineno, f"import {m}"))
            continue
        if isinstance(knoten, ast.Attribute):
            # Die Fabrik umbinden, gleich in welcher Form (#147 NA1, Blind- und
            # Gegenprüfer: kw.update, kw |=, kw = {…}, Zuweisung mit Typangabe,
            # Tupel-Ziel blieben grün): JEDER Zugriff auf `.kw`, jedes Schreiben
            # auf `.bind`.
            if knoten.attr == "kw":
                funde.append((rel, knoten.lineno, "kw"))
            elif knoten.attr == "bind" and isinstance(knoten.ctx, ast.Store):
                funde.append((rel, knoten.lineno, "bind-Zuweisung"))
            elif knoten.attr == "pool" and isinstance(knoten.ctx, ast.Store):
                # #150: `engine.pool = …` (auch `+=`, Tupel-Ziel, Typangabe) —
                # der Zähler läse danach einen anderen Pool.
                funde.append((rel, knoten.lineno, "pool-Zuweisung"))
            elif knoten.attr == "pool" and isinstance(knoten.ctx, ast.Del):
                # #162: `del engine.pool` — der Zähler fände keinen Pool mehr.
                funde.append((rel, knoten.lineno, "pool-Löschung"))
            elif isinstance(knoten.ctx, ast.Store) and _ist_pool(knoten.value) and not knoten.attr.startswith("_"):
                # #162 NA1: jede Zuweisung an ein Attribut des Pools
                # (`engine.pool.checkedout = …`) täuscht den Zähler.
                funde.append((rel, knoten.lineno, "pool-attribut"))
            elif knoten.attr == "detach":
                # #162: `.detach()` löst die Verbindung aus dem Pool (Platz frei,
                # Verbindung und Transaktion laufen weiter). Gleich auf welchem
                # Ausdruck — auch als Alias `d = c.detach`.
                funde.append((rel, knoten.lineno, "detach"))
            elif knoten.attr == "dispose" and id(knoten) not in als_aufruf:
                # #162: Alias auf `dispose` (`d = engine.dispose; d()`); der Aufruf
                # `engine.dispose()` selbst steht schon bei den Bauern.
                funde.append((rel, knoten.lineno, "dispose"))
            elif knoten.attr.startswith("_") and _ist_pool(knoten.value):
                # #162: Unterstrich-Attribute des Pools (`_overflow`, `_dec_overflow`,
                # `_do_return_conn` …) — private Wege am Zähler vorbei. Der Aufruf
                # `engine.pool._creator()` meldet zusätzlich unter seinem Namen.
                funde.append((rel, knoten.lineno, "pool-privat"))
            continue
        if not isinstance(knoten, ast.Call):
            continue
        name = _name(knoten.func)
        if isinstance(knoten.func, ast.Name):
            name = alias.get(name, name)
        if name == "raw_connection":
            # #150: leiht aus dem Pool der EINEN Engine — erlaubt; auf einer
            # fremden Engine (`pg.raw_connection()`) ein Fund — ebenso
            # `engine.pool.raw_connection()` (#162: `Pool` hat die Methode nicht).
            ziel = knoten.func.value if isinstance(knoten.func, ast.Attribute) else None
            if ziel is None or not _ist_die_engine(ziel, engines, module):
                funde.append((rel, knoten.lineno, name))
            continue
        if name in _BAUER or (name or "").endswith("Pool"):
            if name == "connect":
                # `.connect()` leiht aus dem Pool, wenn er auf der EINEN Engine
                # sitzt — erlaubt; jedes andere (Treiber, fremde Engine) nicht.
                # #150: auch `engine.pool.connect()` (leiht ebenfalls aus dem Pool).
                ziel = knoten.func.value if isinstance(knoten.func, ast.Attribute) else None
                if isinstance(ziel, ast.Attribute) and ziel.attr == "pool":
                    ziel = ziel.value
                if ziel is not None and _ist_die_engine(ziel, engines, module):
                    continue
            funde.append((rel, knoten.lineno, name))
            continue
        # Eine Engine je Aufruf übergeben: `SessionLocal(bind=e)`,
        # `configure(bind=e)`, `binds=`, `execute(…, bind_arguments=…)`;
        # `configure(**{…})` (Gegenprüfer #147). Bei den Bauern oben zählt schon
        # der Aufruf selbst. Erlaubt: `bind=` auf die EINE Engine
        # (`Base.metadata.create_all(bind=engine)` in main.py).
        for k in knoten.keywords:
            if k.arg == "bind" and _ist_die_engine(k.value, engines, module):
                continue
            if k.arg in ("bind", "binds", "bind_arguments"):
                funde.append((rel, knoten.lineno, f"{k.arg}="))
            elif k.arg is None and name == "configure":
                funde.append((rel, knoten.lineno, "configure(**...)"))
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
    # je Zeile eine Form; rot muss jede Form werden, die eine Verbindung oder
    # Session an `engine.pool` vorbei baut oder die Fabrik umbindet — sonst
    # bewiese das leere Ergebnis oben nichts (Formen aus den Panels #143 und #147).
    rot = {
        "import psycopg2": "import psycopg2",
        "import psycopg_pool": "import psycopg_pool",
        "e = create_engine('x')": "create_engine",
        "zweite = baue('y')": "create_engine",
        "a = async_engine_from_config({})": "async_engine_from_config",
        "p = create_pool_from_url('z')": "create_pool_from_url",
        "f = sessionmaker(bind=e)": "sessionmaker",
        "s = Session(bind=e)": "Session",
        "s = async_scoped_session(f, scopefunc=g)": "async_scoped_session",
        "c = e.connect()": "connect",
        "c = fremd.engine.connect()": "connect",
        "c = fremd_engine.connect()": "connect",
        "q = QueuePool(erzeuger)": "QueuePool",
        "n = NullPool(erzeuger)": "NullPool",
        "x = Engine(p, d, u)": "Engine",
        "r = engine.pool._creator()": "_creator",
        "r = engine.pool._create_connection()": "_create_connection",
        "db = SessionLocal(bind=e)": "bind=",
        "SessionLocal.configure(bind=e)": "bind=",
        "fabrik.configure(bind=e)": "bind=",
        "SessionLocal.configure(binds={Karte: e})": "binds=",
        "SessionLocal.configure(**{'bind': e})": "configure(**...)",
        "db.execute(q, bind_arguments={'bind': e})": "bind_arguments=",
        "SessionLocal.kw['bind'] = e": "kw",
        "SessionLocal.kw.update(bind=e)": "kw",
        "fabrik.kw = {'bind': e}": "kw",
        "fabrik.kw |= {'bind': e}": "kw",
        "fabrik.kw['bind']: object = e": "kw",
        "a, fabrik.kw['bind'] = 1, e": "kw",
        "db.bind = e": "bind-Zuweisung",
        # #150: Pool der einen Engine tauschen (checkedout() läse danach 0)
        "engine.dispose()": "dispose",
        "database.engine.dispose()": "dispose",
        "e.dispose(close=False)": "dispose",
        "engine.pool = engine.pool.recreate()": "pool-Zuweisung",
        "engine.pool = QueuePool(erzeuger)": "pool-Zuweisung",
        "engine.pool += 1": "pool-Zuweisung",
        "engine.pool: object = p": "pool-Zuweisung",
        "a, engine.pool = 1, p": "pool-Zuweisung",
        "engine.pool.dispose()": "dispose",
        # #150: fremde Engine unter anderem Namen, private Wege
        "r = pg.raw_connection()": "raw_connection",
        "s = SessionLocal.class_(pg)": "class_",
        "r = _ConnectionRecord(engine.pool)": "_ConnectionRecord",
        "r = engine.pool._invoke_creator(rec)": "_invoke_creator",
        # #162: Verbindung aus dem Pool lösen und Pool-Interna
        "c = engine.connect()\nc.detach()": "detach",
        "engine.pool.connect().detach()": "detach",
        "d = c.detach": "detach",
        "del engine.pool": "pool-Löschung",
        "engine.pool._overflow = 5": "pool-privat",
        "engine.pool._dec_overflow()": "pool-privat",
        "engine.pool._do_return_conn(r)": "pool-privat",
        "n = engine.pool._overflow": "pool-privat",
        "d = engine.dispose\nd()": "dispose",
        "from app.database import engine\nc = engine.pool.raw_connection()": "raw_connection",
        "engine.pool.checkedout = lambda: 0": "pool-attribut",
        "engine.pool.size = 99": "pool-attribut",
        "engine.pool.checkedin = 0": "pool-attribut",
        "n = type(engine.pool)._overflow": "pool-privat",
        "n = pool._overflow": "pool-privat",
    }
    for zeile, erwartet in rot.items():
        kopf = "from sqlalchemy import create_engine as baue\nfrom fremd import nichts\n"
        namen = [f[2] for f in _unerlaubt(_scan(kopf + zeile + "\n", "probe.py"))]
        assert erwartet in namen, (zeile, namen)

    # Ein Name `engine` aus einem fremden Modul ist schon beim Import ein Fund.
    namen = [f[2] for f in _unerlaubt(_scan("from fremd import engine\nc = engine.connect()\n", "probe.py"))]
    assert namen == ["engine aus fremd", "connect"], namen

    # #150: Ein Modul, dessen Name nur AUF `database` endet, ist nicht `app.database`.
    for fremd in ("from fremd.database import engine\nc = engine.connect()\n",
                  "from app.fremd.database import engine\nc = engine.connect()\n",
                  "from .fremd.database import engine\nc = engine.connect()\n",
                  "import fremd.database as database\nc = database.engine.connect()\n",
                  "from fremd import database\nc = database.engine.connect()\n",
                  "c = fremd.database.engine.connect()\n"):
        namen = [f[2] for f in _unerlaubt(_scan(fremd, "probe.py"))]
        assert "connect" in namen or any(n.startswith("engine aus") for n in namen), (fremd, namen)

    # Legitime Formen der EINEN Engine bleiben grün (Gegen- und Blindprüfer #147:
    # Alias, Modul-Zugriff und execution_options wurden fälschlich rot).
    gruen = [
        "from app.database import engine\nc = engine.connect()\n",
        "from app.database import engine as db_engine\nc = db_engine.connect()\n",
        "import app.database as database\nc = database.engine.connect()\n",
        "from app import database\nc = database.engine.connect()\n",
        "import app.database\nc = app.database.engine.connect()\n",
        "from app.database import engine\nc = engine.execution_options(isolation_level='AUTOCOMMIT').connect()\n",
        "from app.database import engine\nwith engine.begin() as conn:\n    pass\n",
        # #150: aus dem Pool der einen Engine geliehen — kein Fund
        "from app.database import engine\nc = engine.pool.connect()\n",
        "from app.database import engine\nc = engine.raw_connection()\n",
        "from app.database import engine\nn = engine.pool.checkedout()\n",
        "from app.database import SessionLocal\ndb = SessionLocal()\n",
        "from app.database import engine\nBase.metadata.create_all(bind=engine)\n",
    ]
    for quelle in gruen:
        assert _unerlaubt(_scan(quelle, "probe.py")) == [], quelle

    # #162 Punkt 3: relative Importe zählen nur in der Tiefe, die auf `app.database`
    # zeigt. Grün: Tiefe 1 in `app/x.py`, 2 in `app/pkg/x.py`, 3 in `app/a/b/x.py`.
    for rel, punkte in (("probe.py", "."), ("pkg/probe.py", ".."), ("a/b/probe.py", "...")):
        for quelle in (f"from {punkte}database import engine\nc = engine.connect()\n",
                       f"from {punkte} import database\nc = database.engine.connect()\n"):
            assert _unerlaubt(_scan(quelle, rel)) == [], (rel, quelle)
    # #162 NA1: ein Modul namens `app` unter einem relativen Import ist nicht das Paket `app`.
    for rel, quelle in (("services/probe.py", "from .app import database\nc = database.engine.connect()\n"),
                        ("probe.py", "from .app import database\nc = database.engine.connect()\n")):
        namen = [f[2] for f in _unerlaubt(_scan(quelle, rel))]
        assert "connect" in namen, (rel, namen)
    # Rot: jede andere Tiefe meint ein anderes Modul (`from .database` in
    # `app/pkg/x.py` ist `app.pkg.database`; `from ...database` in `app/x.py`
    # reicht über `app` hinaus).
    for rel, punkte in (("probe.py", ".."), ("probe.py", "..."), ("pkg/probe.py", "."),
                        ("pkg/probe.py", "..."), ("a/b/probe.py", "..")):
        namen = [f[2] for f in _unerlaubt(_scan(
            f"from {punkte}database import engine\nc = engine.connect()\n", rel))]
        assert namen == [f"engine aus {punkte}database", "connect"], (rel, punkte, namen)
        namen = [f[2] for f in _unerlaubt(_scan(
            f"from {punkte} import database\nc = database.engine.connect()\n", rel))]
        assert "connect" in namen, (rel, punkte, namen)

    # In database.py: je EINE Engine und EINE Fabrik erlaubt — eine zweite bleibt ein Fund.
    db_quelle = ("from sqlalchemy import create_engine\nfrom sqlalchemy.orm import sessionmaker\n"
                 "engine = create_engine('x')\nSessionLocal = sessionmaker(bind=engine)\n"
                 "c = engine.connect()\nzweite = create_engine('y')\n")
    namen = [f[2] for f in _unerlaubt(_scan(db_quelle, "database.py"))]
    assert namen == ["create_engine"], namen
