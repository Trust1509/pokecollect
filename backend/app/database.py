from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import settings

engine = create_engine(settings.database_url, pool_pre_ping=True)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# #143 NA2: Zahl der gerade laufenden Hintergrund-/Cron-Läufe. Alle laufen als
# Coroutinen auf derselben Ereignisschleife (ein uvicorn-Prozess); der Restore
# liest den Wert und lehnt ab, solange einer läuft (siehe api/v1/data.py).
_laufende_hintergrundlaeufe = 0


def hintergrundlaeufe_aktiv() -> int:
    """Wie viele Läufe über `run_with_session` gerade aktiv sind (#143 NA2)."""
    return _laufende_hintergrundlaeufe


def verbindungen_ausgeliehen() -> int:
    """
    Wie viele Verbindungen dieses Prozesses gerade aus dem Pool ausgeliehen sind
    (#143, Klassenlösung nach dem NA2-Befund).

    Die eine Stelle, durch die jede Datenbank-Arbeit der App geht, SOLANGE SIE
    EINE VERBINDUNG HÄLT: jede Session (`SessionLocal`, `get_db`,
    `run_with_session`, eigene Sessions der Hintergrundläufe wie
    `_trigger_image_fetch`, `backfill_images_task`, `cache_one_on_demand`) und
    jedes `engine.connect()`/`engine.begin()` leiht sich eine Verbindung aus
    `engine.pool` und hält sie, solange ihre Transaktion offen ist — auch über
    `await`s hinweg. Ein statischer Test hält fest, dass `app/` keine zweite
    Engine und keine Session an `engine` vorbei baut
    (`test_143_eine_verbindungsquelle.py`, Grenzen im Kopf dort).
    NICHT erfasst: Arbeit, die gerade KEINE Verbindung hält — eine Session vor
    ihrer ersten Abfrage, ein Lauf zwischen zwei Transaktionen. Für Läufe über
    `run_with_session` deckt das der Zähler `hintergrundlaeufe_aktiv`; ein
    eigener Lauf, der committet und danach weiter wartet und schreibt, wäre
    eine neue Lücke derselben Klasse, die kein Test findet.
    """
    return engine.pool.checkedout()


async def run_with_session(fn, *args, **kwargs):
    """
    Führt eine async Service-Funktion mit eigener, frischer Session aus —
    EINE Routine für alle Hintergrund-/Cron-Einstiege (Issue #9). Services
    nehmen `db` als ersten Parameter statt SessionLocal selbst zu erzeugen;
    BackgroundTasks laufen nach dem Schließen der Request-Session und
    brauchen deshalb diese eigene.
    """
    global _laufende_hintergrundlaeufe
    _laufende_hintergrundlaeufe += 1
    # Der Zähler sinkt auch, wenn SessionLocal() oder close() wirft — sonst
    # lehnte jeder weitere Restore mit 409 ab, bis die App neu startet (#143;
    # der Konstruktor stand bis #147 außerhalb des try).
    try:
        db = SessionLocal()
        try:
            return await fn(db, *args, **kwargs)
        finally:
            db.close()
    finally:
        _laufende_hintergrundlaeufe -= 1
