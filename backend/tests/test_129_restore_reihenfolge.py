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
    # setval ist nicht transaktional: Nach einem Rückrollen müssen die
    # Sequenzen wieder zum alten Tabellenstand passen (im Lauf gemessen).
    r = client.post("/api/v1/cards", json={"kartenname": "Nach-Ablehnung-129"})
    assert r.status_code == 201, f"INSERT nach abgelehntem Restore kollidiert (Sequenz?): {r.text}"
    client.delete(f"/api/v1/cards/{r.json()['id']}")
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




def test_dateiname_zugleich_ordner_gibt_400(client, stand):
    zip_bytes = _umbauen(stand["zip_a"], extra=[("images/doppelt_129", b"x"), ("images/doppelt_129/b.jpg", b"y")])
    r = _restore(client, zip_bytes)
    assert r.status_code == 400, r.text
    _stand_b_unveraendert(client, stand["karte_b"])


# ── Nacharbeit 1 (Panel-Funde): jede Ablehnung 400/409/507, nie 500 ──────────


def _payload(zip_bytes: bytes) -> dict:
    return json.loads(zipfile.ZipFile(io.BytesIO(zip_bytes)).read("data.json"))


def _datenstrom_kippen(zip_bytes: bytes, name: str) -> bytes:
    """Ein Byte mitten im KOMPRIMIERTEN Datenstrom eines Eintrags kippen."""
    info = zipfile.ZipFile(io.BytesIO(zip_bytes)).getinfo(name)
    roh = bytearray(zip_bytes)
    o = info.header_offset
    assert roh[o:o + 4] == b"PK\x03\x04"
    start = o + 30 + int.from_bytes(roh[o + 26:o + 28], "little") + int.from_bytes(roh[o + 28:o + 30], "little")
    roh[start + info.compress_size // 2] ^= 0xFF
    return bytes(roh)


def _mit_kompression(zip_bytes: bytes, name: str, daten: bytes, art: int) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zin, zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            zout.writestr(info.filename, zin.read(info.filename))
        zout.writestr(name, daten, compress_type=art)
    return buf.getvalue()


def test_nul_in_einem_text_gibt_400(client, stand):
    payload = _payload(stand["zip_a"])
    payload["tables"]["pokemon_cards"][0]["kartenname"] = "Null\x00Karte"
    r = _restore(client, _umbauen(stand["zip_a"], ersetze_data_json=json.dumps(payload).encode("utf-8")))
    assert r.status_code == 400, r.text
    _stand_b_unveraendert(client, stand["karte_b"])


@pytest.mark.parametrize("art", [zipfile.ZIP_LZMA, zipfile.ZIP_BZIP2], ids=["lzma", "bzip2"])
def test_kaputter_datenstrom_lzma_bzip2_gibt_400(client, stand, art):
    name = "images/strom_129.jpg"
    zip_bytes = _mit_kompression(stand["zip_a"], name, b"\xff\xd8" + b"STROM-129-" * 5000, art)
    r = _restore(client, _datenstrom_kippen(zip_bytes, name))
    assert r.status_code == 400, r.text
    _stand_b_unveraendert(client, stand["karte_b"])


def test_zu_langer_bildname_gibt_400(client, stand):
    r = _restore(client, _umbauen(stand["zip_a"], extra=[("images/" + "n" * 256 + ".jpg", b"x")]))
    assert r.status_code == 400, r.text
    _stand_b_unveraendert(client, stand["karte_b"])


def test_bildname_genau_255_bytes_wird_angenommen(client, stand):
    name = "m" * 251 + ".jpg"
    r = _restore(client, _umbauen(stand["zip_a"], extra=[("images/" + name, INHALT_A)]))
    try:
        assert r.status_code == 200, r.text
        assert (_bilder() / name).read_bytes() == INHALT_A
    finally:
        (_bilder() / name).unlink(missing_ok=True)


def test_bildordner_selbst_als_eintrag_gibt_400(client, stand):
    r = _restore(client, _umbauen(stand["zip_a"], extra=[("images/.", b"x")]))
    assert r.status_code == 400, r.text
    _stand_b_unveraendert(client, stand["karte_b"])


def test_data_json_doppelt_gibt_400(client, stand):
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # zipfile warnt bei doppelten Namen
        # Eine GÜLTIGE zweite data.json: sonst lehnte schon die Strukturprüfung
        # ab, und der Test bestünde auch ohne die Prüfung auf Mehrdeutigkeit
        # (Rot-Beweis gegen den Stand der Erstrunde gemessen).
        zweite = zipfile.ZipFile(io.BytesIO(stand["zip_a"])).read("data.json")
        zip_bytes = _umbauen(stand["zip_a"], extra=[("data.json", zweite)])
    r = _restore(client, zip_bytes)
    assert r.status_code == 400, r.text
    _stand_b_unveraendert(client, stand["karte_b"])


def test_tief_verschachteltes_json_gibt_400(client, stand):
    r = _restore(client, _umbauen(stand["zip_a"], ersetze_data_json=b"[" * 100_000 + b"]" * 100_000))
    assert r.status_code == 400, r.text
    _stand_b_unveraendert(client, stand["karte_b"])


def test_zu_wenig_platz_gibt_507(client, stand, monkeypatch):
    import collections

    import app.api.v1.data as data_api

    nutzung = collections.namedtuple("nutzung", "total used free")
    monkeypatch.setattr(data_api.shutil, "disk_usage", lambda _p: nutzung(10, 10, 0))
    r = _restore(client, stand["zip_a"])
    assert r.status_code == 507, r.text
    _stand_b_unveraendert(client, stand["karte_b"])


def test_tausch_scheitert_mittendrin_alles_zurueck(client, stand, monkeypatch):
    # Der zweite Teil des Tauschs (Zwischenordner → oben) scheitert, etwa an
    # voller Platte. Erwartet: Bilder genau zurückgetauscht, Datenbank zurück-
    # gerollt, keine Reste. Ein Server-Fehler bleibt ein Server-Fehler (500);
    # der TestClient reicht ihn als Ausnahme durch.
    import errno
    import pathlib

    original = pathlib.Path.rename

    def scheitert(self, ziel):
        if self.parent.name.startswith(".restore-neu-"):
            raise OSError(errno.ENOSPC, "simuliert: Platte voll")
        return original(self, ziel)

    monkeypatch.setattr(pathlib.Path, "rename", scheitert)
    with pytest.raises(OSError, match="simuliert"):
        _restore(client, stand["zip_a"])
    monkeypatch.setattr(pathlib.Path, "rename", original)
    _stand_b_unveraendert(client, stand["karte_b"])


def test_commit_scheitert_nach_dem_tausch_alles_zurueck(client, stand, monkeypatch):
    # Der Tausch ist durch, dann scheitert der Commit. Erwartet: Datenbank
    # unverändert, Bilder genau zurückgetauscht, keine Reste, 400 ohne Interna.
    import psycopg2

    from app.database import engine

    original = engine.dialect.do_commit
    gescheitert = []

    def commit_scheitert(dbapi_connection):
        # Am Treiber, damit SQLAlchemy den Fehler selbst verpackt und den
        # Transaktionszustand richtig führt. Nur der ERSTE Commit (der des
        # Restore) scheitert; die Reparatur der Sequenzen danach geht durch.
        if not gescheitert:
            gescheitert.append(1)
            raise psycopg2.OperationalError("simuliert: Verbindung beim Commit verloren")
        return original(dbapi_connection)

    monkeypatch.setattr(engine.dialect, "do_commit", commit_scheitert)
    r = _restore(client, stand["zip_a"])
    monkeypatch.undo()
    assert r.status_code == 400, r.text
    _stand_b_unveraendert(client, stand["karte_b"])


def test_reste_eines_abgestuerzten_restore_verweigern_und_kommen_ins_backup(client, stand):
    # Stirbt der Prozess mitten im Tausch, bleiben Ordner liegen, die die
    # einzigen Kopien von Bildern sein können. Sie verschwinden nicht still:
    # das nächste Restore verweigert (409), das Backup nimmt sie mit.
    rest = _bilder() / (".restore-alt-" + "a" * 32)
    rest.mkdir()
    (rest / "gerettet.jpg").write_bytes(INHALT_A)
    try:
        r = _restore(client, stand["zip_a"])
        assert r.status_code == 409, r.text
        assert rest.name in r.json()["detail"]
        assert (rest / "gerettet.jpg").read_bytes() == INHALT_A
        r = client.get(f"/api/v1/cards/{stand['karte_b']}")
        assert r.status_code == 200, "Datenbank trotz 409 ersetzt"
        zf = zipfile.ZipFile(io.BytesIO(client.get("/api/v1/data/backup").content))
        assert f"images/{rest.name}/gerettet.jpg" in zf.namelist()
    finally:
        import shutil

        shutil.rmtree(rest, ignore_errors=True)
