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
import csv
import io
import json
import logging
import os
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
from sqlalchemy.exc import SQLAlchemyError
from starlette.background import BackgroundTask

from app.config import settings
from app.database import Base, engine
from app.models.card import PokemonCard
from app.services import bild_spiegel
from app.services.card_images import MEDIA_PATH_COLUMNS, safe_media_path

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/data", tags=["data"])

# Versionsfeld des Backup-Formats — Restore prüft darauf. Bei inkompatiblen
# Format-Änderungen hochzählen und im Restore eine Migration/Absage einbauen.
BACKUP_FORMAT = 1
RESTORE_MAX_BYTES = 500 * 1024 * 1024  # 500 MB
RESTORE_CONFIRM = "JA_WIRKLICH"

# #129: Zwischen- und Alt-Ordner des Restore liegen IM Bildordner (gleiches
# Dateisystem → rename atomar). Das Backup lässt sie aus, falls ein
# abgebrochener Lauf einen zurückgelassen hat.
_RESTORE_PRAEFIX = ".restore-"
_ZIP_VERSCHLUESSELT = 0x1  # Bit 0 der Allzweck-Flags (APPNOTE 4.4.4)
# Lesefehler eines ZIP-Eintrags (siehe _lese_eintrag). RuntimeError: zipfile
# meldet so einen verschlüsselten Eintrag ohne Passwort.
_ZIP_LESEFEHLER = (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError)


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
    """
    dump: dict[str, list[dict]] = {}
    with engine.connect() as conn:
        for table in Base.metadata.sorted_tables:
            result = conn.execute(table.select())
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
                        # #129: Reste eines abgebrochenen Restore sind kein Bestand.
                        if rel.startswith(_RESTORE_PRAEFIX):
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
    except (ValueError, UnicodeDecodeError):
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
    return payload


def _restore_tables(payload: dict) -> dict[str, int]:
    """
    DESTRUKTIV: alle Tabellen leeren (umgekehrte FK-Ordnung), dann aus dem
    Backup befüllen (FK-Ordnung via sorted_tables). Eine Transaktion —
    schlägt etwas fehl, bleibt die alte DB unangetastet.
    """
    tables = list(Base.metadata.sorted_tables)
    counts: dict[str, int] = {}
    backup_tables: dict = payload["tables"]

    unknown = set(backup_tables) - {t.name for t in tables}
    if unknown:
        logger.warning("Restore: unbekannte Tabellen im Backup werden ignoriert: %s", sorted(unknown))

    with engine.begin() as conn:
        for table in reversed(tables):
            conn.execute(table.delete())
        for table in tables:
            rows = backup_tables.get(table.name, [])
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

        # PostgreSQL-Sequenzen auf MAX(id) nachziehen — sonst kollidiert der
        # nächste INSERT nach dem Restore mit bestehenden IDs.
        for table in tables:
            pk_cols = list(table.primary_key.columns)
            if len(pk_cols) != 1 or not isinstance(pk_cols[0].type, Integer):
                continue
            col = pk_cols[0]
            seq = conn.execute(
                text("SELECT pg_get_serial_sequence(:t, :c)"),
                {"t": table.name, "c": col.name},
            ).scalar()
            if seq:
                # Tabellen-/Spaltennamen stammen aus den eigenen Models (kein User-Input).
                conn.execute(text(
                    f"SELECT setval('{seq}', COALESCE((SELECT MAX({col.name}) FROM {table.name}), 1), "
                    f"(SELECT MAX({col.name}) FROM {table.name}) IS NOT NULL)"
                ))
    return counts


def _lese_eintrag(zf: zipfile.ZipFile, info: zipfile.ZipInfo, ziel=None) -> bytes | None:
    """
    Einen ZIP-Eintrag vollständig lesen (#129) — in den Speicher oder, mit
    `ziel`, blockweise in eine offene Datei. Jeder LESEfehler wird 400: falsche
    Prüfsumme (BadZipFile „Bad CRC-32"), kaputter Datenstrom (zlib.error,
    EOFError), Verschlüsselung (RuntimeError), unbekannte Kompression
    (NotImplementedError). Ein SCHREIBfehler (`ziel.write`, z. B. volle Platte)
    bleibt bewusst ungefangen: Das ist kein kaputtes Backup, sondern ein Problem
    des Servers.
    """
    if info.flag_bits & _ZIP_VERSCHLUESSELT:
        raise HTTPException(status_code=400, detail=f"Verschlüsselter Eintrag im ZIP: {info.filename}")
    teile = []
    try:
        with zf.open(info) as src:
            while True:
                try:
                    block = src.read(1024 * 1024)
                except _ZIP_LESEFEHLER:
                    raise HTTPException(status_code=400, detail=f"Eintrag im ZIP ist beschädigt: {info.filename}")
                if not block:
                    break
                if ziel is None:
                    teile.append(block)
                else:
                    ziel.write(block)
    except _ZIP_LESEFEHLER:
        # zf.open selbst (lokaler Kopf kaputt, Verschlüsselung, Kompression)
        raise HTTPException(status_code=400, detail=f"Eintrag im ZIP ist beschädigt: {info.filename}")
    return b"".join(teile) if ziel is None else None


def _bild_eintraege(zf: zipfile.ZipFile) -> list[tuple[zipfile.ZipInfo, tuple[str, ...]]]:
    """
    Alle Bild-Einträge prüfen, BEVOR irgendetwas geschrieben wird (#129):
    Pfad (kein absoluter Pfad, kein „..", kein leerer Teil) und keine Datei,
    die zugleich Ordner eines anderen Eintrags wäre. Liefert (Eintrag, Pfadteile).
    """
    eintraege: list[tuple[zipfile.ZipInfo, tuple[str, ...]]] = []
    for info in zf.infolist():
        name = info.filename
        if info.is_dir() or not name.startswith("images/"):
            continue
        rel = PurePosixPath(name).relative_to("images")
        teile = rel.parts
        if not teile or rel.is_absolute() or any(t in ("", ".", "..") for t in teile):
            raise HTTPException(status_code=400, detail=f"Unsicherer Pfad im ZIP: {name}")
        eintraege.append((info, teile))
    dateien = {teile for _, teile in eintraege}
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
    for info, teile in eintraege:
        ziel = zwischen.joinpath(*teile)
        ziel.parent.mkdir(parents=True, exist_ok=True)
        with open(ziel, "wb") as dst:
            _lese_eintrag(zf, info, ziel=dst)
    return len(eintraege)


def _bilder_tauschen(images_dir: Path, zwischen: Path, token: str) -> None:
    """
    Bestand gegen den Zwischenordner tauschen (#129). Alles Bisherige (auch die
    Ablage des Bild-Spiegels und Reste abgebrochener Läufe) wandert zuerst in
    einen Alt-Ordner, dann rückt der Inhalt des Zwischenordners nach oben, dann
    wird der Alt-Ordner gelöscht. Beide Ordner liegen IM Bildordner — er kann ein
    eingehängtes Volume sein, das sich selbst nicht umbenennen lässt; innerhalb
    desselben Dateisystems ist jedes rename atomar.

    GRENZE: Scheitert ein rename mittendrin (Rechte, Platte), ist die Datenbank
    schon ersetzt und der Bildordner gemischt; der Alt-Ordner bleibt dann stehen
    (nichts ist gelöscht) und der Fehler steht im Log.
    """
    alt = images_dir / f"{_RESTORE_PRAEFIX}alt-{token}"
    alt.mkdir()
    for kind in list(images_dir.iterdir()):
        if kind.name in (zwischen.name, alt.name):
            continue
        kind.rename(alt / kind.name)
    for kind in list(zwischen.iterdir()):
        kind.rename(images_dir / kind.name)
    zwischen.rmdir()
    shutil.rmtree(alt, ignore_errors=True)


def _tabellen_einspielen(payload: dict) -> dict[str, int]:
    """
    `_restore_tables` mit sauberer Ablehnung (#129): Passt das Backup nicht zur
    Datenbank (doppelte Schlüssel, Werte außerhalb des Spaltentyps, verletzte
    Fremdschlüssel), rollt die Transaktion zurück und die Antwort ist 400 —
    nicht 500 und ohne Datenbank-Interna; die Einzelheit steht im Log.
    """
    try:
        return _restore_tables(payload)
    except SQLAlchemyError as exc:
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
        except zipfile.BadZipFile:
            raise HTTPException(status_code=400, detail="Datei ist kein gültiges ZIP")
        with zf:
            if "data.json" not in zf.namelist():
                raise HTTPException(status_code=400, detail="ZIP enthält keine data.json — kein PokéCollect-Backup")
            payload = _validate_payload(_lese_eintrag(zf, zf.getinfo("data.json")))
            eintraege = _bild_eintraege(zf)

            # #129: Reihenfolge — (1) alles prüfen und vollständig lesen, Bilder
            # in einen Zwischenordner; (2) Tabellen in EINER Transaktion; (3)
            # Bilder tauschen. Scheitert (1) oder (2), ist nichts Bestehendes
            # angefasst und der Zwischenordner wird abgeräumt.
            images_dir = Path(settings.images_dir)
            images_dir.mkdir(parents=True, exist_ok=True)
            token = uuid.uuid4().hex
            zwischen = images_dir / f"{_RESTORE_PRAEFIX}neu-{token}"
            zwischen.mkdir()
            try:
                images = _bilder_bereitstellen(zf, eintraege, zwischen)
                counts = _tabellen_einspielen(payload)
            except BaseException:
                shutil.rmtree(zwischen, ignore_errors=True)
                raise
            _bilder_tauschen(images_dir, zwischen, token)
    finally:
        os.unlink(tmp.name)

    # Light-Migrations nachziehen (idempotent): ein Backup älterer Versionen
    # bringt Alt-Semantik zurück (z. B. Kombi-Folierungen vor #63, leere
    # EN-Namen) — ohne diesen Lauf gälte sie bis zum nächsten Container-
    # Neustart (Panel-Fund v1.8.0). Lokaler Import: main importiert die Router,
    # ein Top-Level-Import wäre zirkulär.
    from app.main import _run_light_migrations
    _run_light_migrations()

    logger.info("Restore eingespielt: %s Tabellen, %d Bilder (Backup-App-Version %s)",
                len(counts), images, payload.get("app_version"))
    return {
        "detail": "Backup eingespielt — alle Daten wurden ersetzt.",
        "backup_app_version": payload.get("app_version"),
        "restored": counts,
        "images": images,
    }
