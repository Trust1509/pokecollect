"""
Daten-Export & Backup/Restore (Issue #17).

- GET  /data/export.csv  — alle Kartenfelder als CSV (UTF-8 mit BOM, Semikolon)
- GET  /data/backup      — ZIP: data.json (ALLE Tabellen, generisch) + images/
- POST /data/restore     — ZIP-Upload, validieren, DESTRUKTIV einspielen

Alles hängt unter dem Auth-Zwang (api/v1/__init__.py, Issue #1). Das Backup
ist ein PERSÖNLICHES Voll-Backup und enthält bewusst auch die Settings-Zeilen
inkl. Passwort-Hash (bcrypt — kein Klartext-Secret, aber nicht öffentlich
teilen). Restore ist destruktiv und verlangt confirm="JA_WIRKLICH".
"""

import codecs
import collections
import csv
import io
import json
import logging
import lzma
import os
import re
import shutil
import tempfile
import uuid
import zipfile
import zlib
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path, PurePosixPath

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy import Integer, text
from sqlalchemy.exc import (
    DataError, DBAPIError, IntegrityError, OperationalError, ProgrammingError, StatementError,
)
from starlette.background import BackgroundTask

from app.config import settings
from app.database import Base, engine, hintergrundlaeufe_aktiv, verbindungen_ausgeliehen
from app.models.card import PokemonCard
from app.services import bild_spiegel
from app.services.card_images import MEDIA_PATH_COLUMNS, safe_media_path
from app.services.passwort import PASSWORT_HASH_SCHLUESSEL

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/data", tags=["data"])

# Versionsfeld des Backup-Formats — Restore prüft darauf. Bei inkompatiblen
# Format-Änderungen hochzählen und im Restore eine Migration/Absage einbauen.
BACKUP_FORMAT = 1
RESTORE_MAX_BYTES = 500 * 1024 * 1024  # 500 MB
RESTORE_CONFIRM = "JA_WIRKLICH"

# #129: Zwischen- und Alt-Ordner des Restore liegen IM Bildordner (gleiches
# Dateisystem → jedes einzelne rename ist atomar; der Tausch aus vielen renames
# ist es nicht, deshalb das Protokoll in _Tausch). Bleibt nach einem
# Absturz einer liegen, verweigert das nächste Restore (409), und das Backup
# nimmt ihn mit — nichts davon verschwindet still.
_RESTORE_PRAEFIX = ".restore-"
_RESTORE_REST = re.compile(r"^\.restore-(neu|alt)-[0-9a-f]{32}$")
# Lesefehler eines ZIP-Eintrags (siehe _lese_eintrag), gemessen im Panel:
# BadZipFile (Prüfsumme), zlib.error (DEFLATE), LZMAError (LZMA), OSError
# (BZIP2 „Invalid data stream"), EOFError (abgeschnitten), RuntimeError
# (verschlüsselt, zipfile verlangt ein Passwort), NotImplementedError
# (unbekannte Kompression), UnicodeDecodeError (UTF-8-Flag im LOKALEN Kopf mit
# ungültigem Namen, aus zf.open; #136). Gefangen NUR um zf.open und src.read — ein
# OSError beim Schreiben ist ein Serverproblem und bleibt ungefangen.
_ZIP_LESEFEHLER = (
    zipfile.BadZipFile, zlib.error, lzma.LZMAError, OSError, EOFError, RuntimeError, NotImplementedError,
    UnicodeDecodeError,
)
# Höchstens so lange wartet der Restore auf EINE fremde Sperre (#143): Er läuft
# synchron auf der Ereignisschleife — solange er wartet, steht die ganze App
# (vom Blindprüfer gemessen: ohne Grenze nach 20 s noch hängend). Danach 503
# beim Einspielen, 500 bei den Light-Migrations danach. GRENZE: Die Grenze gilt
# je Sperrversuch; folgen mehrere kurz gehaltene Sperren, addieren sich die
# Wartezeiten (gemessen: drei Sperren à 4 s → 12 s).
_RESTORE_SPERR_ZEITLIMIT = "5s"
# Längster Name eines Pfadteils auf ext4/ZFS/btrfs (NAME_MAX), in Bytes.
_NAME_MAX_BYTES = 255
# Längster ganzer Pfad unter Linux (PATH_MAX, einschließlich Nullbyte), in Bytes (#136).
_PATH_MAX_BYTES = 4096
# data.json geht in den Speicher (#129 NA2): dieselbe Grenze wie der Upload,
# aber für die ENTPACKTE Größe — eigener Name, damit sie getrennt prüfbar ist.
_DATA_JSON_MAX_BYTES = RESTORE_MAX_BYTES


# ── Hilfen ────────────────────────────────────────────────────────────────────

def _jsonify(value):
    """DB-Wert → JSON-serialisierbar (datetime/Decimal)."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


def _csv_cell(value) -> str:
    """DB-Wert → Excel-freundliche CSV-Zelle (deutsches Excel: Semikolon+Komma)."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "ja" if value else "nein"
    if isinstance(value, Decimal):
        return str(value).replace(".", ",")
    if isinstance(value, datetime):
        return value.isoformat(sep=" ", timespec="seconds")
    return str(value)


# ── CSV-Export ────────────────────────────────────────────────────────────────

@router.get("/export.csv")
def export_csv():
    """
    Alle PokemonCard-Felder als CSV. UTF-8 MIT BOM + Semikolon-Delimiter,
    damit (deutsches) Excel die Datei per Doppelklick korrekt öffnet.
    """
    columns = [c.name for c in PokemonCard.__table__.columns]

    # Zeilen VOR dem Response-Bau materialisieren: seit FastAPI 0.106 werden
    # yield-Dependencies (get_db) geschlossen, bevor ein StreamingResponse-
    # Generator läuft — deshalb hier eine eigene, kurze Session.
    from app.database import SessionLocal
    db = SessionLocal()
    try:
        rows = [
            [_csv_cell(getattr(card, c)) for c in columns]
            for card in db.query(PokemonCard).order_by(PokemonCard.id).all()
        ]
    finally:
        db.close()

    def _iter():
        yield codecs.BOM_UTF8  # BOM → Excel erkennt UTF-8
        buf = io.StringIO()
        writer = csv.writer(buf, delimiter=";", lineterminator="\r\n")
        writer.writerow(columns)
        for row in rows:
            writer.writerow(row)
        yield buf.getvalue().encode("utf-8")

    filename = f"pokecollect-export-{date.today().isoformat()}.csv"
    return StreamingResponse(
        _iter(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ── Backup ───────────────────────────────────────────────────────────────────

def _dump_all_tables() -> dict[str, list[dict]]:
    """
    ALLE Tabellen generisch dumpen (Base.metadata.sorted_tables = FK-Ordnung).
    Erfasst damit auch n:m-Tabellen ohne Model-Klasse (collection_cards) und
    künftige Tabellen automatisch.

    #150: Der Passwort-Hash (`app_settings`, Schlüssel `app_password_hash`) kommt
    NICHT ins Backup — eine Datei, die der Owner herumträgt, soll keinen Hash
    enthalten, und ein Restore behält ohnehin das aktuell gültige Passwort.
    """
    dump: dict[str, list[dict]] = {}
    with engine.connect() as conn:
        for table in Base.metadata.sorted_tables:
            abfrage = table.select()
            if table.name == "app_settings":
                abfrage = abfrage.where(table.c.key != PASSWORT_HASH_SCHLUESSEL)
            result = conn.execute(abfrage)
            dump[table.name] = [
                {k: _jsonify(v) for k, v in row.items()}
                for row in result.mappings()
            ]
    return dump


@router.get("/backup")
def backup():
    """
    Voll-Backup als ZIP: data.json (alle Tabellen + Versionsfeld) + der
    komplette images/-Ordner. Wird in eine Temp-Datei gebaut (Bilder können
    hunderte MB sein) und nach dem Senden gelöscht.
    """
    payload = {
        "format": BACKUP_FORMAT,
        "app_version": settings.app_version,
        "created_at": datetime.utcnow().isoformat(),
        "tables": _dump_all_tables(),
    }

    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("data.json", json.dumps(payload, ensure_ascii=False))
            images_dir = Path(settings.images_dir)
            if images_dir.is_dir():
                for p in sorted(images_dir.rglob("*")):
                    if p.is_file():
                        rel = p.relative_to(images_dir).as_posix()
                        # #120: die Ablage des Bild-Spiegels ist Zwischenspeicher
                        # fremder Bilder, kein Bestand — sie wird bei Bedarf neu
                        # geholt, und ihre Namen hängen am JWT-Geheimnis.
                        if rel.startswith(f"{bild_spiegel.UNTERORDNER}/"):
                            continue
                        zf.write(p, arcname=f"images/{rel}")
        tmp.close()
    except Exception:
        tmp.close()
        os.unlink(tmp.name)
        raise

    filename = f"pokecollect-backup-{date.today().isoformat()}.zip"
    return FileResponse(
        tmp.name,
        media_type="application/zip",
        filename=filename,
        background=BackgroundTask(os.unlink, tmp.name),
    )


# ── Restore ──────────────────────────────────────────────────────────────────

def _validate_payload(raw: bytes) -> dict:
    """Struktur + Versionsfeld prüfen — VOR jeder destruktiven Aktion."""
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):  # #129: tief verschachtelt → 400
        raise HTTPException(status_code=400, detail="data.json ist kein gültiges JSON")
    if not isinstance(payload, dict) or not isinstance(payload.get("tables"), dict):
        raise HTTPException(status_code=400, detail="data.json hat nicht die erwartete Struktur (tables fehlt)")
    if "app_version" not in payload:
        raise HTTPException(status_code=400, detail="data.json ohne Versionsfeld (app_version) — kein PokéCollect-Backup?")
    if payload.get("format") != BACKUP_FORMAT:
        raise HTTPException(
            status_code=400,
            detail=f"Backup-Format {payload.get('format')!r} wird nicht unterstützt (erwartet: {BACKUP_FORMAT})",
        )
    for name, rows in payload["tables"].items():
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise HTTPException(status_code=400, detail=f"Tabelle {name!r} in data.json ist keine Zeilenliste")
    # #162 Punkt 7: Der Schlüssel einer Einstellung ist nicht leerer Text. Ein
    # anderer Schlüssel (`["x"]`, `5`, `true`, `null`, `""`) wird abgelehnt.
    if any(not isinstance(r.get("key"), str) or r.get("key") == ""
           for r in payload["tables"].get("app_settings", [])):
        raise HTTPException(
            status_code=400,
            detail="Tabelle 'app_settings' in data.json hat einen Schlüssel, der kein nicht leerer Text ist",
        )
    return payload


def _restore_tables(payload: dict, vor_commit=None) -> dict[str, int]:
    """
    DESTRUKTIV: alle Tabellen leeren (umgekehrte FK-Ordnung), dann aus dem
    Backup befüllen (FK-Ordnung via sorted_tables). Eine Transaktion —
    schlägt etwas fehl, bleibt die alte DB unangetastet.

    #150: Die Zeile `app_password_hash` in `app_settings` fasst der Restore NICHT
    an — sie wird weder gelöscht noch aus dem Backup eingespielt. Das aktuell
    gültige Passwort bleibt (ein Alt-Backup mit Hash würde sonst ein älteres
    Passwort wieder gültig machen, ein Backup ohne Hash ließe die Umgebung
    gelten). Alle übrigen Einstellungen kommen aus dem Backup.

    `vor_commit` (#129) läuft als Letztes INNERHALB der Transaktion: Wirft es,
    rollt die Datenbank zurück. Der Restore tauscht dort die Bilder.
    """
    tables = list(Base.metadata.sorted_tables)
    counts: dict[str, int] = {}
    backup_tables: dict = payload["tables"]

    unknown = set(backup_tables) - {t.name for t in tables}
    if unknown:
        logger.warning("Restore: unbekannte Tabellen im Backup werden ignoriert: %s", sorted(unknown))

    with engine.begin() as conn:
        # #143: Hält eine fremde Sitzung eine Zeilen- oder Tabellensperre, wartete
        # das DELETE unbegrenzt. SET LOCAL: gilt nur in dieser Transaktion — ein
        # SET bliebe an der Pool-Verbindung hängen (gemessen). Die Laufzeit großer
        # INSERTs begrenzt es bewusst NICHT (kein statement_timeout).
        conn.execute(text(f"SET LOCAL lock_timeout = '{_RESTORE_SPERR_ZEITLIMIT}'"))
        for table in reversed(tables):
            loeschen = table.delete()
            if table.name == "app_settings":
                loeschen = loeschen.where(table.c.key != PASSWORT_HASH_SCHLUESSEL)
            conn.execute(loeschen)
        for table in tables:
            rows = backup_tables.get(table.name, [])
            if table.name == "app_settings":
                # Ein Hash aus einem (älteren) Backup wird verworfen.
                rows = [r for r in rows if r.get("key") != PASSWORT_HASH_SCHLUESSEL]
            # Auf die Spalten der Tabelle normalisieren: fremde Keys fallen
            # weg, fehlende werden NULL (executemany braucht homogene Dicts).
            col_names = [c.name for c in table.columns]
            prepared = [{c: row.get(c) for c in col_names} for row in rows]
            # Traversal-Schutz (#37): Medienpfad-Spalten aus dem (potenziell
            # manipulierten) Backup validieren. Ein `../…`- oder absoluter Pfad
            # würde sonst als DB-Wert landen und ein späteres unlink könnte eine
            # Datei ausserhalb des Bildordners treffen → hier auf NULL neutralisieren.
            media_cols = MEDIA_PATH_COLUMNS & set(col_names)
            for prow in prepared:
                for mc in media_cols:
                    if prow.get(mc) is not None and safe_media_path(prow[mc]) is None:
                        prow[mc] = None
            if prepared:
                conn.execute(table.insert(), prepared)
            counts[table.name] = len(prepared)

        _sequenzen_nachziehen(conn)
        if vor_commit is not None:
            vor_commit()
    return counts


def _sequenzen_nachziehen(conn) -> None:
    """
    PostgreSQL-Sequenzen über MAX(id) des eingespielten Bestands heben — sonst
    kollidiert der nächste INSERT nach dem Restore mit einer eingespielten id.

    #142: Eine Sequenz wird dabei nur ANGEHOBEN, nie zurückgedreht — nächster
    Wert ist das Größere aus MAX(id)+1 und ihrem bisherigen nächsten Wert.
    Zurückdrehen gäbe die id einer gelöschten Karte neu aus (Blind- und
    Gegenprüfer, gemessen), samt deren liegengebliebener Bilddatei
    `card_{id}.*`. Eine Lücke in den ids schadet nicht.

    Daraus folgt (#142 NA2, Blindprüfer): `setval` ist NICHT transaktional, aber
    rollt die Restore-Transaktion nach diesem Schritt zurück — oder scheitert er
    mittendrin —, steht jede Sequenz höchstens HÖHER als vorher, nie unter
    MAX(id) des alten Bestands. Es gibt nichts zurückzusetzen. Die frühere
    Rücksetz-Maschinerie (#136: Momentaufnahme, LOCK, Zeitlimit, 500 mit Rat)
    ist deshalb entfallen; sie selbst gab nach einem Rückrollen ids wieder aus,
    die eine fremde Sitzung inzwischen vergeben und gelöscht hatte (gemessen).
    GRENZE (vorbestehend): Zieht eine fremde Sitzung genau zwischen dem Lesen
    von `last_value` und `setval` eine id, kann diese einmal doppelt vergeben
    werden — der nächste INSERT scheitert dann einmal; das Fenster ist eine
    einzelne Anweisung.
    """
    for seq, tabelle, spalte in _serielle_sequenzen(conn):
        # Tabellen-/Spaltennamen stammen aus den eigenen Models (kein User-Input).
        conn.execute(text(
            f"SELECT setval('{seq}', GREATEST("
            f"COALESCE((SELECT MAX({spalte}) FROM {tabelle}), 0) + 1, "
            f"(SELECT CASE WHEN is_called THEN last_value + 1 ELSE last_value END FROM {seq})"
            f"), false)"
        ))


def _serielle_sequenzen(conn) -> list[tuple[str, str, str]]:
    """(Sequenz, Tabelle, Spalte) je Tabelle mit einspaltigem Integer-Schlüssel und Sequenz."""
    ergebnis = []
    for table in Base.metadata.sorted_tables:
        pk_cols = list(table.primary_key.columns)
        if len(pk_cols) != 1 or not isinstance(pk_cols[0].type, Integer):
            continue
        col = pk_cols[0]
        seq = conn.execute(
            text("SELECT pg_get_serial_sequence(:t, :c)"),
            {"t": table.name, "c": col.name},
        ).scalar()
        if seq:
            ergebnis.append((seq, table.name, col.name))
    return ergebnis


def _lese_eintrag(zf: zipfile.ZipFile, info: zipfile.ZipInfo, ziel=None) -> bytes | None:
    """
    Einen ZIP-Eintrag vollständig lesen (#129) — in den Speicher oder, mit
    `ziel`, blockweise in eine offene Datei. Jeder LESEfehler wird 400 (Liste
    und Belege bei `_ZIP_LESEFEHLER`). Ein SCHREIBfehler (`ziel.write`, z. B.
    volle Platte) liegt bewusst AUSSERHALB der Fänge: Das ist kein kaputtes
    Backup, sondern ein Problem des Servers.
    """
    kaputt = HTTPException(status_code=400, detail=f"Eintrag im ZIP ist beschädigt oder verschlüsselt: {info.filename}")
    try:
        src = zf.open(info)
    except _ZIP_LESEFEHLER:
        raise kaputt from None
    teile = []
    with src:
        while True:
            try:
                block = src.read(1024 * 1024)
            except _ZIP_LESEFEHLER:
                raise kaputt from None
            if not block:
                break
            if ziel is None:
                teile.append(block)
            else:
                ziel.write(block)
    return b"".join(teile) if ziel is None else None


def _bild_eintraege(zf: zipfile.ZipFile) -> list[tuple[zipfile.ZipInfo, tuple[str, ...]]]:
    """
    Alle Bild-Einträge prüfen, BEVOR irgendetwas geschrieben wird (#129):
    Pfad (kein „..", nicht der Bildordner selbst — `images/.` normalisiert
    PurePosixPath zu keinem Teil), kein Pfadteil über NAME_MAX Bytes, und keine
    Datei, die zugleich Ordner eines anderen Eintrags wäre. `./` und `//`
    normalisiert PurePosixPath und bleiben im Bildordner. Liefert (Eintrag,
    Pfadteile).
    """
    eintraege: list[tuple[zipfile.ZipInfo, tuple[str, ...]]] = []
    for info in zf.infolist():
        name = info.filename
        if info.is_dir() or not name.startswith("images/"):
            continue
        rel = PurePosixPath(name).relative_to("images")
        teile = rel.parts
        if not teile or rel.is_absolute() or ".." in teile:
            raise HTTPException(status_code=400, detail=f"Unsicherer Pfad im ZIP: {name}")
        if any(len(t.encode("utf-8", "surrogateescape")) > _NAME_MAX_BYTES for t in teile):
            raise HTTPException(status_code=400, detail=f"Name im ZIP zu lang (höchstens {_NAME_MAX_BYTES} Bytes je Teil): {name[:80]}…")
        if _RESTORE_REST.match(teile[0]):
            # #136: Ein Backup, das entstand, während ein Rest eines abgestürzten
            # Restore lag, enthält ihn. Unverändert eingespielt, verweigerte danach
            # JEDES Restore mit 409. Ohne den Punkt vorn bleiben die Bilder erhalten
            # und sichtbar („restore-alt-…"), blockieren aber nichts.
            teile = (teile[0][1:],) + teile[1:]
        eintraege.append((info, teile))
    ziele = [teile for _, teile in eintraege]
    zaehler = collections.Counter(ziele)
    doppelt = next((t for t, n in zaehler.items() if n > 1), None)
    if doppelt is not None:
        # #136 NA1: zwei Einträge mit demselben Ziel (z. B. ein umbenannter Rest
        # neben einem gleichnamigen echten Ordner, oder „images//x" neben
        # „images/x") — der spätere überschriebe den früheren still. NA2:
        # linear gezählt — die frühere Suche war quadratisch (gemessen 4,7 s bei
        # 20 000 Einträgen, auf der Ereignisschleife).
        raise HTTPException(status_code=400, detail=f"ZIP enthält images/{'/'.join(doppelt)} mehrfach")
    dateien = set(zaehler)
    ordner = {teile[:i] for _, teile in eintraege for i in range(1, len(teile))}
    konflikt = dateien & ordner
    if konflikt:
        beispiel = "/".join(sorted(konflikt)[0])
        raise HTTPException(status_code=400, detail=f"ZIP enthält images/{beispiel} als Datei und als Ordner")
    return eintraege


def _bilder_bereitstellen(zf: zipfile.ZipFile, eintraege, zwischen: Path) -> int:
    """
    Alle Bilder vollständig in den Zwischenordner lesen (#129). Erst wenn jeder
    Eintrag lesbar war, wird irgendetwas Bestehendes angefasst. Bei einem Fehler
    räumt der Aufrufer den Zwischenordner ab.
    """
    # #136: Jeder Teil darf NAME_MAX haben und der ganze Pfad trotzdem über
    # PATH_MAX liegen (viele tiefe Ordner) → sonst ENAMETOOLONG (500) mitten im
    # Schreiben. Vorab für alle Einträge prüfen — gemessen am echten Zielpfad,
    # denn der Zwischenordner im Bildordner gehört mit zur Länge. Der längste
    # Pfad wird nach dem Tausch kürzer, also ist diese Prüfung die strengere.
    for info, teile in eintraege:
        if len(os.fsencode(zwischen.joinpath(*teile))) >= _PATH_MAX_BYTES:
            raise HTTPException(status_code=400, detail=f"Pfad im ZIP zu lang: {info.filename[:80]}…")
    for info, teile in eintraege:
        ziel = zwischen.joinpath(*teile)
        ziel.parent.mkdir(parents=True, exist_ok=True)
        with open(ziel, "wb") as dst:
            _lese_eintrag(zf, info, ziel=dst)
    return len(eintraege)


class _Tausch:
    """
    Bestand gegen den Zwischenordner tauschen — mit Protokoll, damit er sich
    genau zurücknehmen lässt (#129).

    `tauschen()`: Alles Bisherige (auch die Ablage des Bild-Spiegels) wandert in
    den Alt-Ordner, dann rückt der Inhalt des Zwischenordners nach oben; jedes
    gelungene rename wird protokolliert. Läuft INNERHALB der Datenbank-
    Transaktion (`vor_commit`): wirft es, rollt auch die Datenbank zurück.
    `zuruecknehmen()`: genau die protokollierten renames rückwärts — EINE
    Stelle für beide Fälle, ein rename scheitert mitten im Tausch oder danach
    der Commit; der Restore ruft es in seinem Fehlerzweig auf.
    `abschliessen()`: erst nach dem Commit — Alt-Ordner löschen.

    Beide Ordner liegen IM Bildordner: Er kann ein eingehängtes Volume sein, das
    sich selbst nicht umbenennen lässt; im selben Dateisystem ist jedes einzelne
    rename atomar, der Tausch aus vielen renames nicht — daher das Protokoll.
    GRENZE: Scheitert auch das Zurücknehmen (oder stirbt der Prozess mitten im
    Tausch), bleiben Zwischen- und/oder Alt-Ordner liegen. Dann steht eine
    Fehlerzeile im Log, das Backup nimmt beide Ordner mit, und jedes weitere
    Restore verweigert mit 409, bis jemand sie angesehen hat (`_reste_pruefen`).
    """

    def __init__(self, images_dir: Path, zwischen: Path, alt: Path):
        self.images_dir, self.zwischen, self.alt = images_dir, zwischen, alt
        self.nach_alt: list[str] = []
        self.nach_oben: list[str] = []

    def tauschen(self) -> None:
        self.alt.mkdir()
        for kind in sorted(self.images_dir.iterdir()):
            if kind.name in (self.zwischen.name, self.alt.name):
                continue
            kind.rename(self.alt / kind.name)
            self.nach_alt.append(kind.name)
        for kind in sorted(self.zwischen.iterdir()):
            kind.rename(self.images_dir / kind.name)
            self.nach_oben.append(kind.name)

    def zuruecknehmen(self) -> bool:
        """True, wenn der Bildordner wieder im alten Stand ist (oder nie angefasst wurde)."""
        if not self.alt.exists():  # Tausch nie begonnen oder schon zurückgenommen
            return True
        try:
            for name in reversed(self.nach_oben):
                (self.images_dir / name).rename(self.zwischen / name)
            self.nach_oben.clear()
            for name in reversed(self.nach_alt):
                (self.alt / name).rename(self.images_dir / name)
            self.nach_alt.clear()
            self.alt.rmdir()
        except OSError:
            logger.error(
                "Restore: Bildordner ließ sich nicht zurücktauschen — alter Bestand liegt (teils) in %s, "
                "neuer in %s. Bitte von Hand prüfen; weitere Restores verweigern, solange die Ordner liegen.",
                self.alt, self.zwischen, exc_info=True,
            )
            return False
        return True

    def abschliessen(self) -> None:
        """Nach dem Commit: Der Restore IST gelungen — ein Fehler beim Aufräumen wird geloggt, nicht gemeldet."""
        try:
            self.zwischen.rmdir()  # leer nach dem Tausch
            shutil.rmtree(self.alt)
        except OSError:
            logger.error(
                "Restore eingespielt, aber der Alt-Ordner %s ließ sich nicht löschen — bitte von Hand entfernen; "
                "bis dahin verweigern weitere Restores mit 409.", self.alt, exc_info=True,
            )


def _reste_pruefen(images_dir: Path) -> None:
    """Reste eines abgestürzten Restore → 409, statt sie still mitzulöschen (#129)."""
    reste = sorted(p.name for p in images_dir.iterdir() if _RESTORE_REST.match(p.name))
    if reste:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Im Bildordner liegen Reste eines abgebrochenen Restore ({', '.join(reste)}). "
                "Sie können Bilder enthalten, die sonst verloren wären — bitte erst von Hand prüfen und "
                "entfernen. Es wurde nichts geändert."
            ),
        )


def _platz_pruefen(images_dir: Path, eintraege) -> None:
    """
    Der Zwischenordner braucht Platz, solange der alte Bestand noch liegt (#129).
    Vorab gegen die im ZIP angegebenen entpackten Größen prüfen → 507 statt einer
    vollen Platte mitten im Lauf (der Bildordner kann sich die Platte mit der
    Datenbank und fremden Diensten teilen).
    """
    bedarf = sum(info.file_size for info, _ in eintraege)
    frei = shutil.disk_usage(images_dir).free
    if bedarf > frei:
        raise HTTPException(
            status_code=507,
            detail=(
                f"Nicht genug freier Platz für die Bilder des Backups: benötigt {bedarf // 2**20} MB, "
                f"frei {frei // 2**20} MB (der alte Bestand bleibt bis zum Tausch liegen). Es wurde nichts geändert."
            ),
        )


def _ist_backup_fehler(exc: BaseException) -> bool:
    """
    Liegt ein Fehler beim Einspielen der Tabellen am Backup (→ 400) oder am
    Server (→ 500)? (#129, Nacharbeit 2)

    Am Backup: IntegrityError (Schlüssel), DataError (Wertebereich),
    ProgrammingError (psycopg2 „can't adapt type" für Listen/Objekte als
    Spaltenwert), ValueError (NUL im Text), und ein StatementError, den
    SQLAlchemy selbst vor dem Treiber wirft (Typumwandlung). Alles andere aus
    dem Treiber — OperationalError (Verbindung, Platte, Zeit), InternalError,
    InterfaceError — liegt am Server. Achtung: DBAPIError ist eine
    UNTERKLASSE von StatementError, deshalb die Reihenfolge der Prüfung.
    """
    if isinstance(exc, (IntegrityError, DataError, ProgrammingError)):
        return True
    if isinstance(exc, DBAPIError):
        return False
    return isinstance(exc, (StatementError, ValueError))


# #143: SQLSTATEs, bei denen die Datenbank BELEGT war oder die Anweisung
# abgebrochen hat und Postgres die Restore-Transaktion zurückgerollt hat —
# nichts ist geändert, ein zweiter Versuch kann gelingen. 55P03 = lock_timeout
# abgelaufen (lock_not_available), 40P01 = Deadlock mit einer fremden Sitzung,
# 57014 = Anweisung abgebrochen: pg_cancel_backend von außen ODER ein
# statement_timeout, den die App selbst nicht setzt, die Datenbank oder die
# Rolle aber vorgeben kann (#147: dann ist „belegt“ nicht sicher — Text und Log
# sagen deshalb „abgebrochen“, nicht „von außen“).
# NICHT hier: ein Verbindungsabbruch (08xxx) — da ist offen, ob der Commit
# ankam; er bleibt 500 (Docstring von `_tabellen_einspielen`).
_DATENBANK_BELEGT = {"55P03": "fremde Sperre länger als " + _RESTORE_SPERR_ZEITLIMIT,
                     "40P01": "Deadlock mit einer anderen Sitzung",
                     "57014": "Anweisung abgebrochen (Zeitlimit der Datenbank oder von außen)"}


def _belegt_grund(exc: BaseException) -> str | None:
    """#143: Grund, wenn die Datenbank belegt war (`_DATENBANK_BELEGT`), sonst None."""
    if not isinstance(exc, OperationalError):
        return None
    return _DATENBANK_BELEGT.get(getattr(getattr(exc, "orig", None), "pgcode", None))


def _tabellen_einspielen(payload: dict, vor_commit=None) -> dict[str, int]:
    """
    `_restore_tables` mit sauberer Ablehnung (#129): Passt das BACKUP nicht zur
    Datenbank (doppelte oder fehlende Schlüssel → IntegrityError, Werte außerhalb
    des Spaltentyps → DataError, falscher Typ → StatementError; NUL in einem
    Text — das wirft psycopg2 als ValueError, ohne dass SQLAlchemy es verpackt,
    gemessen im Panel), rollt die Transaktion zurück und die Antwort ist 400 —
    ohne Datenbank-Interna; die Einzelheit steht im Log.
    Ein Fehler des SERVERS (OperationalError: Verbindung verloren, Platte der
    Datenbank voll, Zeitüberschreitung) wird NICHT umgedeutet und bleibt 500 —
    sonst hielte man ein gutes Backup für kaputt. Ebenso ein Fehler aus
    `vor_commit` (Bildtausch, OSError).
    GRENZE: Kam der Commit an und ging nur die Quittung verloren, steht die
    Datenbank im Backup-Stand, der Fehlerzweig tauscht die Bilder aber zurück.
    Unterscheiden lässt sich das von hier aus nicht; es bleibt ein 500 mit Log.
    """
    try:
        return _restore_tables(payload, vor_commit=vor_commit)
    except (StatementError, ValueError) as exc:
        grund = _belegt_grund(exc)
        if grund:
            # #143: weder am Backup (400) noch ein Defekt (500) — die Datenbank war
            # belegt. Die Transaktion ist zurückgerollt. Kam der SQLSTATE erst beim
            # COMMIT, war der Bildtausch schon gelaufen (`vor_commit`); den nimmt
            # der Fehlerzweig in `restore` zurück, bevor dieser 503 hinausgeht —
            # misslingt das, wird daraus ein ehrlicher 500 (#147, Blindprüfer #143).
            # „Nichts geändert“ meint Daten und Bilder: Die Sequenzen hat
            # `_sequenzen_nachziehen` womöglich schon angehoben — setval ist nicht
            # transaktional, hebt aber nur an (#142 NA2); keine Zeile ändert sich
            # (Fremdprüfer #147).
            logger.warning("Restore: %s — abgebrochen.", grund)
            raise HTTPException(
                status_code=503,
                detail="Die Datenbank war belegt oder hat die Anweisung abgebrochen. "
                       "Restore abgebrochen, es wurde nichts geändert — bitte gleich erneut versuchen.",
            ) from None
        if not _ist_backup_fehler(exc):
            raise
        logger.warning("Restore: Tabellen ließen sich nicht einspielen: %s", getattr(exc, "orig", exc))
        raise HTTPException(
            status_code=400,
            detail="Backup passt nicht zur Datenbank — die Tabellen ließen sich nicht einspielen. Es wurde nichts geändert.",
        ) from None


@router.post("/restore")
async def restore(file: UploadFile = File(...), confirm: str = Form("")):
    """
    Backup-ZIP einspielen. DESTRUKTIV: ersetzt ALLE Daten und Bilder.
    Schutz: Pflichtfeld confirm="JA_WIRKLICH" (das UI verlangt zusätzlich
    Checkbox + Bestätigungsdialog).
    """
    if confirm != RESTORE_CONFIRM:
        raise HTTPException(
            status_code=400,
            detail='Restore nicht bestätigt — confirm="JA_WIRKLICH" ist Pflicht (ersetzt ALLE Daten).',
        )

    # #143: Läuft gerade irgendeine andere Datenbank-Arbeit dieses Prozesses,
    # wird abgelehnt. Ein Hintergrundlauf (Preis-Abgleich, Katalog-Sync,
    # Bild-Nachladen nach dem Anlegen einer Karte, Katalog-Bild on demand) hält
    # geladene Zeilen über seine `await`s und schreibt sie am Ende per id zurück:
    # nach einem Restore in FREMDE, eingespielte Zeilen (NA2: falsche Preise;
    # Blindprüfer nach NA2: falsche Bild-URL). Und seine offene Transaktion
    # blockiert die Light-Migrations.
    # Zwei Zeichen, beide nötig:
    # - ausgeliehene Pool-Verbindungen: jede offene Transaktion, egal über
    #   welchen Einstieg (die Klasse, nicht die Fundstelle);
    # - der Zähler in `run_with_session`: ein Lauf zwischen zwei Transaktionen,
    #   der gerade keine Verbindung hält.
    # Sicher gegen Läufe auf der Ereignisschleife, weil dieser Endpunkt danach
    # kein `await` mehr enthält: Bis er antwortet, startet dort nichts Neues.
    # Grenzen, die diese Prüfung NICHT abdeckt:
    # - Arbeit im Thread-Pool (synchrone Endpunkte und Abhängigkeiten): Wer seine
    #   erste Abfrage erst NACH dieser Prüfung stellt — auch wenn die Anfrage
    #   schon vorher begann und ihre Session schon angelegt hat, denn eine Session
    #   leiht erst bei der ersten Abfrage —, läuft gleichzeitig mit dem Restore.
    # - Arbeit außerhalb von `run_with_session`, die zwischen zwei Transaktionen
    #   gerade keine Verbindung hält (heute hält jede solche Funktion eine
    #   Transaktion über ihre Wartezeiten; erzwungen ist das nicht).
    # - Eine Anfrage mit `get_db` hält ihre Verbindung bis nach ihren
    #   BackgroundTasks (Blindprüfer #143; nicht selbst nachgemessen). Das Fenster
    #   für 409 ist dadurch länger als nötig — es lehnt mehr ab, nie weniger
    #   (#147, hingenommen).
    # Der Restore selbst hält hier noch keine Verbindung (keine `get_db`-Abhängigkeit).
    # Beide Zähler genau einmal lesen: Entscheidung und Log zeigen denselben
    # Stand (#147: das Log las sie ein zweites Mal).
    laeufe, ausgeliehen = hintergrundlaeufe_aktiv(), verbindungen_ausgeliehen()
    if laeufe or ausgeliehen:
        logger.warning(
            "Restore abgelehnt (409): andere Datenbank-Arbeit läuft (Hintergrundläufe=%s, "
            "ausgeliehene Verbindungen=%s).", laeufe, ausgeliehen,
        )
        raise HTTPException(
            status_code=409,
            detail="Gerade läuft eine andere Aktion auf der Datenbank (etwa Preis-Abgleich, Katalog-Sync "
                   "oder das Nachladen eines Kartenbilds). Restore abgelehnt, es wurde nichts geändert — "
                   "bitte kurz warten und erneut versuchen.",
        )

    # Größenlimit 500 MB (Starlette hat den Upload bereits gespoolt).
    file.file.seek(0, os.SEEK_END)
    size = file.file.tell()
    file.file.seek(0)
    if size > RESTORE_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Backup größer als 500 MB")

    # In Temp-Datei umkopieren — ZipFile braucht wahlfreien Zugriff.
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
    try:
        shutil.copyfileobj(file.file, tmp)
        tmp.close()

        try:
            zf = zipfile.ZipFile(tmp.name)
        except (zipfile.BadZipFile, NotImplementedError, UnicodeDecodeError, ValueError, EOFError):
            # #129 NA2, gemessen vom Blindprüfer: Der Konstruktor wirft bei
            # kaputtem Zentralverzeichnis auch NotImplementedError („zip file
            # version") und UnicodeDecodeError (UTF-8-Flag, ungültiger Name).
            raise HTTPException(status_code=400, detail="Datei ist kein gültiges ZIP") from None
        with zf:
            anzahl_data_json = zf.namelist().count("data.json")
            if anzahl_data_json == 0:
                raise HTTPException(status_code=400, detail="ZIP enthält keine data.json — kein PokéCollect-Backup")
            if anzahl_data_json > 1:
                raise HTTPException(status_code=400, detail="ZIP enthält data.json mehrfach — nicht eindeutig")
            info_json = zf.getinfo("data.json")
            # #129 NA2: data.json wird in den Speicher gelesen — Obergrenze wie
            # der Upload selbst. Eine kleingerechnete Größe im Kopf hilft nicht:
            # zipfile liest dann zu wenig und meldet BadZipFile (→ 400, gemessen
            # vom Blindprüfer).
            if info_json.file_size > _DATA_JSON_MAX_BYTES:
                raise HTTPException(status_code=400, detail="data.json ist entpackt größer als 500 MB")
            payload = _validate_payload(_lese_eintrag(zf, info_json))
            eintraege = _bild_eintraege(zf)

            # #129: Reihenfolge — (1) alles prüfen und vollständig lesen, Bilder
            # in einen Zwischenordner; (2) Tabellen in EINER Transaktion, an
            # deren Ende (vor dem Commit) die Bilder getauscht werden; (3) erst
            # nach dem Commit den alten Bestand löschen. Scheitert irgendetwas
            # vor dem Commit oder der Commit selbst, wird der Tausch genau
            # zurückgenommen, die Datenbank rollt zurück, der Zwischenordner
            # wird abgeräumt.
            images_dir = Path(settings.images_dir)
            images_dir.mkdir(parents=True, exist_ok=True)
            _reste_pruefen(images_dir)
            _platz_pruefen(images_dir, eintraege)
            token = uuid.uuid4().hex
            zwischen = images_dir / f"{_RESTORE_PRAEFIX}neu-{token}"
            tausch = _Tausch(images_dir, zwischen, images_dir / f"{_RESTORE_PRAEFIX}alt-{token}")
            zwischen.mkdir()
            try:
                images = _bilder_bereitstellen(zf, eintraege, zwischen)
                # Sequenzen: nach einem Rückrollen nichts zurückzusetzen — der
                # setval-Schritt hebt nur an (#142 NA2, `_sequenzen_nachziehen`).
                counts = _tabellen_einspielen(payload, vor_commit=tausch.tauschen)
            except BaseException as exc:
                zurueck = tausch.zuruecknehmen()
                if zurueck:
                    shutil.rmtree(zwischen, ignore_errors=True)
                    if zwischen.exists():
                        logger.error("Restore: Zwischenordner %s ließ sich nicht entfernen — "
                                     "weitere Restores verweigern, bis er weg ist.", zwischen)
                if not zurueck:
                    # Die ursprüngliche Antwort sagte womöglich „Es wurde nichts
                    # geändert" — das stimmt dann nicht mehr. Ehrlich melden; die
                    # Ordner bleiben liegen (409 bis zur Prüfung, Fehlerzeile im Log).
                    detail = (
                        "Restore abgebrochen, und der Bildordner ließ sich nicht vollständig zurücktauschen. "
                        "Die Daten sind im alten Stand; alte und neue Bilder liegen in .restore-Ordnern im "
                        "Bildordner — bitte von Hand prüfen."
                    )
                    raise HTTPException(status_code=500, detail=detail) from exc
                raise
            tausch.abschliessen()
    finally:
        os.unlink(tmp.name)

    # Light-Migrations nachziehen (idempotent): ein Backup älterer Versionen
    # bringt Alt-Semantik zurück (z. B. Kombi-Folierungen vor #63, leere
    # EN-Namen) — ohne diesen Lauf gälte sie bis zum nächsten Container-
    # Neustart (Panel-Fund v1.8.0). Lokaler Import: main importiert die Router,
    # ein Top-Level-Import wäre zirkulär.
    from app.main import _run_light_migrations
    try:
        # #143: mit Zeitlimit — sonst wartet das erste ALTER unbegrenzt auf jede
        # fremde offene Transaktion (siehe main._run_light_migrations).
        _run_light_migrations(lock_timeout=_RESTORE_SPERR_ZEITLIMIT)
    except Exception as exc:  # noqa: BLE001
        # #136 NA1: Der Restore IST eingespielt — aber ohne die Anpassung kann die
        # App falsch arbeiten (Alt-Semantik) oder beim nächsten Start scheitern.
        # Ein ehrlicher 500 mit klarer Meldung, kein stilles 200: Die Oberfläche
        # zeigt bei 200 nur „erfolgreich" (Blind- und Fremdprüfer).
        logger.error("Restore eingespielt, aber die Light-Migrations scheiterten.", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=(
                "Backup eingespielt, aber die Anpassung an die aktuelle Version ist gescheitert. "
                "Bitte die App neu starten und das Log prüfen, bevor weitergearbeitet wird."
            ),
        ) from exc

    logger.info("Restore eingespielt: %s Tabellen, %d Bilder (Backup-App-Version %s)",
                len(counts), images, payload.get("app_version"))
    return {
        "detail": "Backup eingespielt — alle Daten wurden ersetzt.",
        "backup_app_version": payload.get("app_version"),
        "restored": counts,
        "images": images,
    }
