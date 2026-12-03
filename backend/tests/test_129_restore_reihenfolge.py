"""
#129: Wiederherstellen — erst alles prüfen, dann Daten und Bilder ersetzen.

Vorher ersetzte `/data/restore` zuerst die Tabellen, leerte danach den
Bildordner und prüfte die Bild-Einträge erst beim Schreiben. Ein kaputter oder
unsicherer Eintrag hinter dem ersten Bild ließ die Datenbank im Backup-Stand und
den Bildordner leer zurück. Ein beschädigter `data.json`-Eintrag gab 500.

Jeder Fall hier baut denselben Aufbau:
- Stand A wird gesichert (echtes Backup über die API),
- danach entsteht Stand B (eine weitere Karte und ein weiteres Bild),
- ein beschädigtes Backup von Stand A wird eingespielt.
Erwartet: 400 (nie 500), Stand B unverändert (Karte da, beide Bilder da und
byte-gleich), keine Zwischenordner im Bildordner.

Testdaten sind erfunden.
"""

import io
import json
import zipfile
from pathlib import Path

import pytest

from app.config import settings

BILD_A = "bild_a_129.jpg"
BILD_B = "bild_b_129.jpg"
INHALT_A = b"\xff\xd8\xff\xe0MARKER-129-BILD-A"
INHALT_B = b"\xff\xd8\xff\xe0MARKER-129-BILD-B"


def _bilder() -> Path:
    return Path(settings.images_dir)


def _restore(client, zip_bytes: bytes):
    return client.post(
        "/api/v1/data/restore",
        files={"file": ("backup.zip", zip_bytes, "application/zip")},
        data={"confirm": "JA_WIRKLICH"},
    )


def _zwischenordner() -> list[str]:
    return sorted(p.name for p in _bilder().iterdir() if p.name.startswith(".restore"))


@pytest.fixture()
def stand(client):
    """Stand A sichern, dann Stand B herstellen. Liefert das Backup von A."""
    karten = []
    r = client.post("/api/v1/cards", json={"kartenname": "Stand-A-Karte-129"})
    assert r.status_code == 201, r.text
    karten.append(r.json()["id"])
    (_bilder() / BILD_A).write_bytes(INHALT_A)

    backup = client.get("/api/v1/data/backup")
    assert backup.status_code == 200
    zip_a = backup.content

    r = client.post("/api/v1/cards", json={"kartenname": "Stand-B-Karte-129"})
    assert r.status_code == 201, r.text
    karte_b = r.json()["id"]
    karten.append(karte_b)
    (_bilder() / BILD_B).write_bytes(INHALT_B)

    yield {"zip_a": zip_a, "karte_b": karte_b}

    for kid in karten:
        client.delete(f"/api/v1/cards/{kid}")
    for name in (BILD_A, BILD_B):
        (_bilder() / name).unlink(missing_ok=True)


def _stand_b_unveraendert(client, karte_b: int):
    r = client.get(f"/api/v1/cards/{karte_b}")
    assert r.status_code == 200, "Datenbank wurde trotz Ablehnung ersetzt (Karte aus Stand B fehlt)"
    assert (_bilder() / BILD_A).read_bytes() == INHALT_A, "Bild aus Stand A verändert oder gelöscht"
    assert (_bilder() / BILD_B).read_bytes() == INHALT_B, "Bildordner wurde trotz Ablehnung geleert"
    assert _zwischenordner() == [], f"Zwischenordner blieb liegen: {_zwischenordner()}"


def _umbauen(zip_bytes: bytes, extra=None, ersetze_data_json=None, gespeichert=False) -> bytes:
    """Backup neu packen; `extra` = Liste (ZipInfo|name, bytes) hinter den Originaleinträgen."""
    art = zipfile.ZIP_STORED if gespeichert else zipfile.ZIP_DEFLATED
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zin, zipfile.ZipFile(buf, "w", art) as zout:
        for info in zin.infolist():
            daten = zin.read(info.filename)
            if info.filename == "data.json" and ersetze_data_json is not None:
                daten = ersetze_data_json
            zout.writestr(info.filename, daten, compress_type=art)
        for name, daten in extra or []:
            zout.writestr(name, daten, compress_type=art)
    return buf.getvalue()


def _byte_kippen(zip_bytes: bytes, marker: bytes) -> bytes:
    """Ein Byte im gespeicherten (unkomprimierten) Inhalt kippen → CRC-Fehler beim Lesen."""
    assert zip_bytes.count(marker) == 1, "Marker muss genau einmal im ZIP stehen"
    kaputt = marker[:-1] + bytes([marker[-1] ^ 0x01])
    return zip_bytes.replace(marker, kaputt)


# ── Ablehnungen: 400, Stand B bleibt ─────────────────────────────────────────


def test_unsicherer_bildpfad_hinter_gueltigem_bild_aendert_nichts(client, stand):
    zip_bytes = _umbauen(stand["zip_a"], extra=[("images/../boese_129.txt", b"x")])
    r = _restore(client, zip_bytes)
    assert r.status_code == 400, r.text
    _stand_b_unveraendert(client, stand["karte_b"])
    assert not (_bilder().parent / "boese_129.txt").exists()



def test_bild_mit_crc_fehler_aendert_nichts(client, stand):
    marker = b"MARKER-129-KAPUTT"
    zip_bytes = _umbauen(stand["zip_a"], extra=[("images/kaputt_129.jpg", b"\xff\xd8" + marker)], gespeichert=True)
    zip_bytes = _byte_kippen(zip_bytes, marker)
    r = _restore(client, zip_bytes)
    assert r.status_code == 400, r.text
    _stand_b_unveraendert(client, stand["karte_b"])


def _als_verschluesselt_markieren(zip_bytes: bytes, name: str) -> bytes:
    """Bit 0 der Flags („verschlüsselt") im lokalen Kopf UND im Zentralverzeichnis setzen.

    `writestr` setzt ein vorher gesetztes Bit zurück (gemessen), deshalb direkt in
    den Bytes: Der Name steht im lokalen Kopf ab Versatz 30, im Zentralverzeichnis
    ab Versatz 46; das Flag-Feld liegt bei 6 bzw. 8.
    """
    roh = bytearray(zip_bytes)
    ziel = name.encode("utf-8")
    gesetzt = 0
    start = 0
    while (idx := roh.find(ziel, start)) != -1:
        if roh[idx - 30:idx - 26] == b"PK\x03\x04":
            roh[idx - 30 + 6] |= 0x01
            gesetzt += 1
        elif roh[idx - 46:idx - 42] == b"PK\x01\x02":
            roh[idx - 46 + 8] |= 0x01
            gesetzt += 1
        start = idx + 1
    assert gesetzt == 2, f"Flag nur {gesetzt}-mal gesetzt"
    markiert = bytes(roh)
    info = zipfile.ZipFile(io.BytesIO(markiert)).getinfo(name)
    assert info.flag_bits & 0x01, "Markierung kommt beim Lesen nicht an"
    return markiert


def test_verschluesselter_bildeintrag_aendert_nichts(client, stand):
    name = "images/verschluesselt_129.jpg"
    zip_bytes = _umbauen(stand["zip_a"], extra=[(name, b"\xff\xd8geheim")])
    zip_bytes = _als_verschluesselt_markieren(zip_bytes, name)
    r = _restore(client, zip_bytes)
    assert r.status_code == 400, r.text
    _stand_b_unveraendert(client, stand["karte_b"])


def test_data_json_mit_crc_fehler_gibt_400(client, stand):
    payload = json.loads(zipfile.ZipFile(io.BytesIO(stand["zip_a"])).read("data.json"))
    payload["marker_129"] = "MARKER-129-DATAJSON"
    roh = json.dumps(payload).encode("utf-8")
    zip_bytes = _byte_kippen(
        _umbauen(stand["zip_a"], ersetze_data_json=roh, gespeichert=True), b"MARKER-129-DATAJSON"
    )
    r = _restore(client, zip_bytes)
    assert r.status_code == 400, r.text
    _stand_b_unveraendert(client, stand["karte_b"])


def test_tabellenfehler_gibt_400_und_aendert_nichts(client, stand):
    # Zwei Karten mit derselben id → Eindeutigkeitsverletzung beim Einspielen.
    payload = json.loads(zipfile.ZipFile(io.BytesIO(stand["zip_a"])).read("data.json"))
    zeilen = payload["tables"]["pokemon_cards"]
    assert zeilen, "Backup ohne Karten — Aufbau stimmt nicht"
    zeilen.append(dict(zeilen[0]))
    zip_bytes = _umbauen(stand["zip_a"], ersetze_data_json=json.dumps(payload).encode("utf-8"))
    r = _restore(client, zip_bytes)
    assert r.status_code == 400, r.text
    _stand_b_unveraendert(client, stand["karte_b"])


def test_ablehnung_nennt_keine_datenbank_interna(client, stand):
    payload = json.loads(zipfile.ZipFile(io.BytesIO(stand["zip_a"])).read("data.json"))
    zeilen = payload["tables"]["pokemon_cards"]
    zeilen.append(dict(zeilen[0]))
    r = _restore(client, _umbauen(stand["zip_a"], ersetze_data_json=json.dumps(payload).encode("utf-8")))
    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert isinstance(detail, str)
    for intern in ("duplicate key", "psycopg", "INSERT", "pokemon_cards_pkey", "sqlalchemy"):
        assert intern not in detail, f"Datenbank-Interna in der Antwort: {detail}"


# ── Erfolg: Stand A kommt zurück, Bildordner sauber ──────────────────────────


def test_gueltiges_backup_ersetzt_daten_und_bilder(client, stand):
    r = _restore(client, stand["zip_a"])
    assert r.status_code == 200, r.text
    assert client.get(f"/api/v1/cards/{stand['karte_b']}").status_code == 404, "Karte aus Stand B blieb"
    assert (_bilder() / BILD_A).read_bytes() == INHALT_A
    assert not (_bilder() / BILD_B).exists(), "Bild aus Stand B blieb nach dem Ersetzen liegen"
    assert _zwischenordner() == [], f"Zwischenordner blieb liegen: {_zwischenordner()}"


def test_unterordner_im_backup_kommen_zurueck(client, stand):
    zip_bytes = _umbauen(stand["zip_a"], extra=[("images/unter_129/tief/bild.jpg", INHALT_A)])
    r = _restore(client, zip_bytes)
    assert r.status_code == 200, r.text
    try:
        assert (_bilder() / "unter_129" / "tief" / "bild.jpg").read_bytes() == INHALT_A
        assert r.json()["images"] >= 2
    finally:
        import shutil

        shutil.rmtree(_bilder() / "unter_129", ignore_errors=True)


def test_backup_laesst_reste_eines_abgebrochenen_restore_aus(client):
    # Ein abgebrochener Lauf (Prozess beendet) kann einen Zwischenordner im
    # Bildordner hinterlassen. Er ist kein Bestand und gehört nicht ins Backup;
    # das nächste erfolgreiche Restore räumt ihn mit dem Alt-Bestand ab.
    rest = _bilder() / ".restore-neu-abgebrochen129"
    rest.mkdir()
    (rest / "bild.jpg").write_bytes(INHALT_A)
    try:
        zf = zipfile.ZipFile(io.BytesIO(client.get("/api/v1/data/backup").content))
        assert not [n for n in zf.namelist() if ".restore-" in n], zf.namelist()
    finally:
        import shutil

        shutil.rmtree(rest, ignore_errors=True)


def test_dateiname_zugleich_ordner_gibt_400(client, stand):
    zip_bytes = _umbauen(stand["zip_a"], extra=[("images/doppelt_129", b"x"), ("images/doppelt_129/b.jpg", b"y")])
    r = _restore(client, zip_bytes)
    assert r.status_code == 400, r.text
    _stand_b_unveraendert(client, stand["karte_b"])
