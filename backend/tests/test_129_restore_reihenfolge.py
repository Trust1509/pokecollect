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


def _fremde_verbindung():
    """
    Verbindung eines FREMDEN Prozesses (psql, ein zweiter Worker): eigene Engine,
    nicht der Pool der App. Eine offene Verbindung aus dem App-Pool lehnt der
    Restore seit #143 (Klassenlösung) sofort mit 409 ab — die Sperr-Proben
    brauchen deshalb eine Sitzung, die die App nicht sieht.
    """
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    fremd = create_engine(settings.database_url, poolclass=NullPool)
    return fremd, fremd.connect()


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
    # Genau 256 Bytes — eins über der Grenze (NA2: vorher 260, die Lücke 256–259 war offen).
    r = _restore(client, _umbauen(stand["zip_a"], extra=[("images/" + "n" * 252 + ".jpg", b"x")]))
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

    # Ein gut komprimierbares Bild: entpackt viel größer als gepackt. Frei ist
    # genau ein Byte zu wenig für die ENTPACKTE Summe — so wird auch eine
    # Rechnung mit compress_size, total oder used rot (Mutationsprobe NA2).
    zip_bytes = _umbauen(stand["zip_a"], extra=[("images/gross_129.jpg", b"\xff\xd8" + b"0" * 200_000)])
    bilder = [i for i in zipfile.ZipFile(io.BytesIO(zip_bytes)).infolist() if i.filename.startswith("images/")]
    entpackt = sum(i.file_size for i in bilder)
    assert entpackt > 10 * sum(i.compress_size for i in bilder)
    nutzung = collections.namedtuple("nutzung", "total used free")
    monkeypatch.setattr(data_api.shutil, "disk_usage", lambda _p: nutzung(10**15, 10**15 - entpackt + 1, entpackt - 1))
    r = _restore(client, zip_bytes)
    assert r.status_code == 507, r.text
    _stand_b_unveraendert(client, stand["karte_b"])
    # Genau genug Platz → kein 507.
    monkeypatch.setattr(data_api.shutil, "disk_usage", lambda _p: nutzung(10**15, 10**15 - entpackt, entpackt))
    r = _restore(client, zip_bytes)
    try:
        assert r.status_code == 200, r.text
    finally:
        (_bilder() / "gross_129.jpg").unlink(missing_ok=True)


def _bildordner_liste() -> list[str]:
    return sorted(p.relative_to(_bilder()).as_posix() for p in _bilder().rglob("*"))


def test_tausch_scheitert_mittendrin_alles_zurueck(client, stand, monkeypatch):
    # Der zweite Teil des Tauschs (Zwischenordner → oben) scheitert beim
    # ZWEITEN rename, etwa an voller Platte — ein Bild, das nur im Backup
    # steht, ist dann schon oben (NA2: sonst liefe die erste Hälfte des
    # Zurücknehmens nie). Erwartet: Bildordner GENAU wie vorher (ganze Liste),
    # Datenbank zurückgerollt, keine Reste. Ein Server-Fehler bleibt ein
    # Server-Fehler (500); der TestClient reicht ihn als Ausnahme durch.
    import errno
    import pathlib

    zip_bytes = _umbauen(stand["zip_a"], extra=[("images/aaa_nur_im_backup_129.jpg", INHALT_A)])
    vorher = _bildordner_liste()
    original = pathlib.Path.rename
    aus_zwischen = []

    def scheitert(self, ziel):
        if self.parent.name.startswith(".restore-neu-") and not Path(ziel).parent.name.startswith(".restore-"):
            aus_zwischen.append(self.name)
            if len(aus_zwischen) == 2:
                raise OSError(errno.ENOSPC, "simuliert: Platte voll")
        return original(self, ziel)

    monkeypatch.setattr(pathlib.Path, "rename", scheitert)
    with pytest.raises(OSError, match="simuliert"):
        _restore(client, zip_bytes)
    monkeypatch.setattr(pathlib.Path, "rename", original)
    assert len(aus_zwischen) == 2, f"Simulation griff nicht wie gedacht: {aus_zwischen}"
    assert _bildordner_liste() == vorher, "Bildordner nach dem Zurücknehmen nicht wie vorher"
    _stand_b_unveraendert(client, stand["karte_b"])


def test_zuruecknehmen_scheitert_ehrliche_500_und_reste_bleiben(client, stand, monkeypatch):
    # Doppelfehler: der Tausch scheitert UND das Zurücktauschen auch. Dann darf
    # die Antwort nicht „nichts geändert" sagen, und die Ordner mit den Bildern
    # bleiben liegen (NA2).
    import errno
    import pathlib
    import shutil

    original = pathlib.Path.rename

    def scheitert(self, ziel):
        quelle, ziel_eltern = self.parent.name, Path(ziel).parent.name
        if quelle.startswith(".restore-neu-") and not ziel_eltern.startswith(".restore-"):
            raise OSError(errno.ENOSPC, "simuliert: Tausch")
        if quelle.startswith(".restore-alt-"):
            raise OSError(errno.EIO, "simuliert: Zurücktauschen")
        return original(self, ziel)

    monkeypatch.setattr(pathlib.Path, "rename", scheitert)
    r = _restore(client, stand["zip_a"])
    monkeypatch.setattr(pathlib.Path, "rename", original)
    reste = _zwischenordner()
    try:
        assert r.status_code == 500, r.text
        assert "von Hand" in r.json()["detail"]
        assert "nichts geändert" not in r.json()["detail"]
        assert any(n.startswith(".restore-alt-") for n in reste), reste
        # #136: auch der Zwischenordner (neue Bilder) bleibt — so sagt es die 500-Meldung.
        assert any(n.startswith(".restore-neu-") for n in reste), reste
        alt = _bilder() / next(n for n in reste if n.startswith(".restore-alt-"))
        assert (alt / BILD_B).read_bytes() == INHALT_B, "alter Bestand nicht im Alt-Ordner erhalten"
        assert client.get(f"/api/v1/cards/{stand['karte_b']}").status_code == 200, "Datenbank nicht zurückgerollt"
    finally:
        # Aufräumen wie ein Mensch: alten Bestand zurück, Reste weg.
        for name in reste:
            ordner = _bilder() / name
            if name.startswith(".restore-alt-"):
                for kind in ordner.iterdir():
                    ziel = _bilder() / kind.name
                    if not ziel.exists():
                        kind.rename(ziel)
            shutil.rmtree(ordner, ignore_errors=True)


def test_fruehe_ablehnung_dreht_sequenzen_nicht_zurueck(client, stand):
    # Die Reparatur der Sequenzen läuft nur, wenn setval gelaufen ist (NA2).
    # Eine frühe Ablehnung darf eine Sequenz, die über MAX(id) steht, nicht
    # zurückdrehen — sonst würden IDs gelöschter Karten wiederverwendet.
    # besessen: Nicht-besessene Karten (Pokédex-Platzhalter) lassen sich nicht
    # löschen — ein still gescheitertes Löschen ließ den Test auch gegen den
    # Mutanten „immer reparieren" grün (Mutationsprobe NA2).
    r = client.post("/api/v1/cards", json={"kartenname": "Geloescht-129", "besessen": True})
    geloescht = r.json()["id"]
    assert client.delete(f"/api/v1/cards/{geloescht}").status_code == 204
    marker = b"MARKER-129-SEQ"
    zip_bytes = _byte_kippen(
        _umbauen(stand["zip_a"], extra=[("images/seq_129.jpg", b"\xff\xd8" + marker)], gespeichert=True), marker
    )
    assert _restore(client, zip_bytes).status_code == 400
    r = client.post("/api/v1/cards", json={"kartenname": "Nach-Seq-129"})
    try:
        assert r.json()["id"] > geloescht, "Sequenz wurde zurückgedreht — ID einer gelöschten Karte wiederverwendet"
    finally:
        client.delete(f"/api/v1/cards/{r.json()['id']}")


def _zentralkopf_aendern(zip_bytes: bytes, name: str, versatz: int, wert: bytes, namens_ersatz=None) -> bytes:
    """Ein Feld im Zentralverzeichnis-Eintrag von `name` überschreiben (Versatz ab Signatur)."""
    roh = bytearray(zip_bytes)
    ziel = name.encode("utf-8")
    idx = roh.rfind(ziel)
    kopf = idx - 46
    assert roh[kopf:kopf + 4] == b"PK\x01\x02", "Zentralkopf nicht gefunden"
    roh[kopf + versatz:kopf + versatz + len(wert)] = wert
    if namens_ersatz is not None:
        roh[idx:idx + len(namens_ersatz)] = namens_ersatz
    return bytes(roh)


def test_zip_mit_unbekannter_version_gibt_400(client, stand):
    # Versatz 6: „version needed to extract" — 9.9 kennt zipfile nicht und wirft
    # im KONSTRUKTOR NotImplementedError (NA2, vom Blindprüfer gefunden).
    zip_bytes = _zentralkopf_aendern(stand["zip_a"], "data.json", 6, (99).to_bytes(2, "little"))
    r = _restore(client, zip_bytes)
    assert r.status_code == 400, r.text
    _stand_b_unveraendert(client, stand["karte_b"])


def test_zip_mit_kaputtem_utf8_namen_gibt_400(client, stand):
    # Versatz 8: Flags — Bit 11 sagt „Name ist UTF-8"; ein 0xFF im Namen ist kein
    # UTF-8 → UnicodeDecodeError im Konstruktor (NA2).
    name = "images/x_129.jpg"
    zip_bytes = _umbauen(stand["zip_a"], extra=[(name, b"x")])
    flags = zipfile.ZipFile(io.BytesIO(zip_bytes)).getinfo(name).flag_bits | 0x800
    zip_bytes = _zentralkopf_aendern(zip_bytes, name, 8, flags.to_bytes(2, "little"), namens_ersatz=b"images/x\xff")
    r = _restore(client, zip_bytes)
    assert r.status_code == 400, r.text
    _stand_b_unveraendert(client, stand["karte_b"])


def test_data_json_ueber_der_grenze_wird_nicht_gelesen(client, stand, monkeypatch):
    # data.json geht in den Speicher; ihre angegebene entpackte Größe ist nach
    # oben begrenzt (NA2). Die Grenze für den Test klein setzen, statt 500 MB zu
    # bauen; gelesen werden darf dann gar nichts.
    import app.api.v1.data as data_api

    gelesen = []
    original = data_api._lese_eintrag
    grenze = data_api._DATA_JSON_MAX_BYTES
    monkeypatch.setattr(data_api, "_DATA_JSON_MAX_BYTES", 10)
    monkeypatch.setattr(data_api, "_lese_eintrag", lambda zf, info, ziel=None: gelesen.append(info.filename) or original(zf, info, ziel))
    r = _restore(client, stand["zip_a"])
    monkeypatch.setattr(data_api, "_DATA_JSON_MAX_BYTES", grenze)
    monkeypatch.setattr(data_api, "_lese_eintrag", original)
    assert r.status_code == 400, r.text
    assert "data.json" in r.json()["detail"]
    assert "data.json" not in gelesen, "data.json wurde trotz Grenze gelesen"
    _stand_b_unveraendert(client, stand["karte_b"])


def test_commit_scheitert_nach_dem_tausch_alles_zurueck(client, stand, monkeypatch):
    # Der Tausch ist durch, dann scheitert der Commit am Server (Verbindung
    # verloren). Erwartet: Datenbank unverändert, Bilder genau zurückgetauscht,
    # keine Reste — und KEIN 400 „Backup passt nicht" (NA2: ein Serverfehler
    # bleibt ein Serverfehler, der TestClient reicht ihn als Ausnahme durch).
    import psycopg2
    from sqlalchemy.exc import OperationalError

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

    vorher = _bildordner_liste()
    monkeypatch.setattr(engine.dialect, "do_commit", commit_scheitert)
    with pytest.raises(OperationalError, match="simuliert"):
        _restore(client, stand["zip_a"])
    # Nur diesen Patch zurücknehmen — monkeypatch.undo() nähme auch den
    # autouse-Netzschutz aus conftest.py zurück (NA2, Blindprüfer).
    monkeypatch.setattr(engine.dialect, "do_commit", original)
    assert gescheitert, "Commit-Simulation griff nicht"
    assert _bildordner_liste() == vorher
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


# ── #136: Restfunde ──────────────────────────────────────────────────────────


def _naechste_karten_id_nach_loeschen(client) -> int:
    """Karte anlegen und löschen: die Sequenz steht danach ÜBER MAX(id)."""
    r = client.post("/api/v1/cards", json={"kartenname": "Geloescht-136", "besessen": True})
    kid = r.json()["id"]
    assert client.delete(f"/api/v1/cards/{kid}").status_code == 204
    return kid


def _neue_karte_id(client) -> int:
    r = client.post("/api/v1/cards", json={"kartenname": "Nach-136"})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _lokalen_kopf_utf8_kaputt(zip_bytes: bytes, name: str) -> bytes:
    """Im LOKALEN Kopf von `name` das UTF-8-Flag setzen und ein Byte des Namens ungültig machen."""
    info = zipfile.ZipFile(io.BytesIO(zip_bytes)).getinfo(name)
    roh = bytearray(zip_bytes)
    o = info.header_offset
    assert roh[o:o + 4] == b"PK\x03\x04"
    flags = int.from_bytes(roh[o + 6:o + 8], "little") | 0x800
    roh[o + 6:o + 8] = flags.to_bytes(2, "little")
    roh[o + 30 + len("images/")] = 0xFF  # erstes Zeichen nach „images/"
    return bytes(roh)


def test_lokaler_utf8_kopf_ungueltig_gibt_400(client, stand):
    name = "images/u136.jpg"
    zip_bytes = _lokalen_kopf_utf8_kaputt(_umbauen(stand["zip_a"], extra=[(name, b"\xff\xd8x")]), name)
    r = _restore(client, zip_bytes)
    assert r.status_code == 400, r.text
    _stand_b_unveraendert(client, stand["karte_b"])


def test_gesamtpfad_ueber_path_max_gibt_400(client, stand):
    # Jeder Teil unter NAME_MAX, der ganze Pfad über PATH_MAX (vorher ENAMETOOLONG → 500).
    tief = "/".join(["d" * 200] * 21)  # 21 × 201 Bytes ≈ 4,2 KB
    r = _restore(client, _umbauen(stand["zip_a"], extra=[(f"images/{tief}/x.jpg", b"x")]))
    assert r.status_code == 400, r.text
    _stand_b_unveraendert(client, stand["karte_b"])


def test_rest_im_backup_wird_umbenannt_und_blockiert_nicht(client, stand):
    import shutil

    rest = ".restore-alt-" + "b" * 32
    zip_bytes = _umbauen(stand["zip_a"], extra=[(f"images/{rest}/gerettet.jpg", INHALT_A)])
    try:
        r = _restore(client, zip_bytes)
        assert r.status_code == 200, r.text
        assert (_bilder() / rest[1:] / "gerettet.jpg").read_bytes() == INHALT_A, "Bild aus dem Rest verloren"
        assert not (_bilder() / rest).exists(), "Rest wurde unverändert eingespielt"
        r = _restore(client, stand["zip_a"])
        assert r.status_code == 200, f"nächstes Restore blockiert: {r.text}"
    finally:
        shutil.rmtree(_bilder() / rest[1:], ignore_errors=True)
        shutil.rmtree(_bilder() / rest, ignore_errors=True)


def test_scheiternde_light_migrations_nach_restore_ehrliche_500(client, stand, monkeypatch):
    # #136 NA1: kein stilles 200 (die Oberfläche zeigt dann nur „erfolgreich"),
    # sondern 500 mit klarer Meldung — die Daten SIND eingespielt.
    import app.main as main_mod

    def scheitert(**_):  # #143: der Restore übergibt lock_timeout
        raise RuntimeError("simuliert: Migration")

    monkeypatch.setattr(main_mod, "_run_light_migrations", scheitert)
    r = _restore(client, stand["zip_a"])
    assert r.status_code == 500, r.text
    assert "eingespielt" in r.json()["detail"] and "neu starten" in r.json()["detail"]
    assert client.get(f"/api/v1/cards/{stand['karte_b']}").status_code == 404, "Restore wurde nicht eingespielt"


def test_doppeltes_ziel_im_zip_gibt_400(client, stand):
    # #136 NA1: ein umbenannter Rest neben einem gleichnamigen echten Ordner —
    # vorher überschrieb der spätere Eintrag den früheren still (gemessen).
    hexa = "c" * 32
    zip_bytes = _umbauen(stand["zip_a"], extra=[(f"images/.restore-alt-{hexa}/a.jpg", b"REST"),
                                                (f"images/restore-alt-{hexa}/a.jpg", b"ECHT")])
    r = _restore(client, zip_bytes)
    assert r.status_code == 400, r.text
    _stand_b_unveraendert(client, stand["karte_b"])


def _pfad_mit_laenge(gesamt_bytes: int) -> str:
    """Relativer Bildpfad, der zusammen mit dem Zwischenordner genau `gesamt_bytes` lang ist."""
    import os

    praefix = len(os.fsencode(_bilder() / (".restore-neu-" + "0" * 32))) + 1  # +1 für den Trenner
    rest = gesamt_bytes - praefix
    teile = []
    while rest > 255:
        teile.append("p" * 200)
        rest -= 201
    teile.append("q" * rest)
    return "/".join(teile)


def test_path_max_grenze_genau(client, stand):
    # Mutationsprobe #136: `>=` → `>` blieb grün. 4095 Bytes (PATH_MAX minus
    # Nullbyte) gehen, 4096 nicht.
    import shutil

    lang_ok = _pfad_mit_laenge(4095)
    r = _restore(client, _umbauen(stand["zip_a"], extra=[(f"images/{lang_ok}", b"x")]))
    try:
        assert r.status_code == 200, r.text
    finally:
        shutil.rmtree(_bilder() / lang_ok.split("/")[0], ignore_errors=True)
    lang_zu = _pfad_mit_laenge(4096)
    r = _restore(client, _umbauen(stand["zip_a"], extra=[(f"images/{lang_zu}", b"x")]))
    assert r.status_code == 400, r.text


@pytest.mark.parametrize("feld, wert", [("wert_eur", 1e20), ("kartenname", {"ist": "ein Objekt"})],
                         ids=["DataError-Wertebereich", "ProgrammingError-kein-Text"])
def test_backup_wert_passt_nicht_zur_spalte_gibt_400(client, stand, feld, wert):
    # Mutationsprobe #129 NA2: der Fang auf (IntegrityError,) verkürzt blieb grün —
    # DataError und ProgrammingError aus dem Backup brauchen je einen Fall.
    payload = _payload(stand["zip_a"])
    payload["tables"]["pokemon_cards"][0][feld] = wert
    r = _restore(client, _umbauen(stand["zip_a"], ersetze_data_json=json.dumps(payload).encode("utf-8")))
    assert r.status_code == 400, r.text
    _stand_b_unveraendert(client, stand["karte_b"])


def test_aufraeumen_nach_dem_commit_scheitert_restore_bleibt_200(client, stand, monkeypatch, caplog):
    # Mutationsprobe #129 NA2: ohne den Fang in _Tausch.abschliessen gäbe ein
    # gelungener Restore 500. Der Alt-Ordner bleibt liegen (→ 409 bis zur Prüfung).
    import shutil

    import app.api.v1.data as data_api

    echt = data_api.shutil.rmtree

    def scheitert_am_alt_ordner(pfad, *a, **k):
        if Path(pfad).name.startswith(".restore-alt-"):
            raise OSError("simuliert: rmtree")
        return echt(pfad, *a, **k)

    monkeypatch.setattr(data_api.shutil, "rmtree", scheitert_am_alt_ordner)
    with caplog.at_level("ERROR"):
        r = _restore(client, stand["zip_a"])
    monkeypatch.setattr(data_api.shutil, "rmtree", echt)
    try:
        assert r.status_code == 200, r.text
        assert "Alt-Ordner" in caplog.text
        assert any(n.startswith(".restore-alt-") for n in _zwischenordner())
    finally:
        for n in _zwischenordner():
            shutil.rmtree(_bilder() / n, ignore_errors=True)


# ── #142: Reste aus #136 ─────────────────────────────────────────────────────


def test_kaputtes_backup_bei_fremder_einfuegung_bleibt_400(client, stand):
    # #142 Punkt 2 durch die Tür: Tabellenfehler (VOR setval) und eine fremde,
    # noch offene Einfügung, die schon eine id gezogen hat (die Sequenz weicht also
    # vom gemerkten Stand ab) → 400 sofort; vorher 500 nach dem Zeitlimit
    # (Blindprüfer gemessen; NA1: Gegenprüfer — die erste Fassung half nur bei
    # Sperren ohne gezogene id).
    import time

    from sqlalchemy import text


    payload = _payload(stand["zip_a"])
    zeilen = payload["tables"]["pokemon_cards"]
    zeilen.append(dict(zeilen[0]))  # doppelte id → IntegrityError VOR setval
    kaputt = _umbauen(stand["zip_a"], ersetze_data_json=json.dumps(payload).encode())
    fremd, halter = _fremde_verbindung()
    trans = halter.begin()
    try:
        halter.execute(text("INSERT INTO pokemon_cards (kartenname, besessen, wunschliste, im_pokedex) "
                            "VALUES ('Offen-142b', true, false, false)"))
        start = time.monotonic()
        r = _restore(client, kaputt)
        dauer = time.monotonic() - start
    finally:
        trans.rollback()
        halter.close()
        fremd.dispose()
    assert r.status_code == 400, r.text
    assert dauer < 3, f"wartete {dauer:.1f} s auf die fremde Sitzung?"
    _stand_b_unveraendert(client, stand["karte_b"])


def test_gueltiger_restore_dreht_zaehler_nicht_zurueck(client, stand):
    # #142 NA1 (Blind- und Gegenprüfer, gemessen): Der Rat „frisches Backup einspielen"
    # setzte jede Sequenz auf MAX(id) — die nächste Karte bekam die id einer
    # gelöschten. Stand B hat eine Karte NACH dem Backup; nach dem Einspielen von A
    # darf ihre id nicht wieder vergeben werden.
    r = _restore(client, stand["zip_a"])
    assert r.status_code == 200, r.text
    r = client.post("/api/v1/cards", json={"kartenname": "Nach-Restore-142", "besessen": True})
    assert r.status_code == 201, r.text
    neu = r.json()["id"]
    client.delete(f"/api/v1/cards/{neu}")
    assert neu > stand["karte_b"], f"id {neu} wieder vergeben (Karte B hatte {stand['karte_b']})"


def _karte_mit_hoher_id(zip_bytes: bytes, abstand: int) -> tuple[bytes, int]:
    """Backup, in dem die Stand-A-Karte eine id weit über allen bisherigen hat."""
    from sqlalchemy import text

    from app.database import engine

    with engine.connect() as conn:
        letzter = conn.execute(text("SELECT last_value FROM pokemon_cards_id_seq")).scalar()
    payload = _payload(zip_bytes)
    zeile = next(z for z in payload["tables"]["pokemon_cards"] if z["kartenname"] == "Stand-A-Karte-129")
    zeile["id"] = int(letzter) + abstand
    return _umbauen(zip_bytes, ersetze_data_json=json.dumps(payload).encode()), zeile["id"]


def test_backup_mit_hoeheren_ids_hebt_den_zaehler(client, stand):
    # #142 NA2 (Blindprüfer, Mutanten „ohne +1“ und „ohne MAX-Arm“ überlebten): Der
    # setval-Schritt muss die Sequenz über die höchste eingespielte id heben —
    # sonst kollidiert der erste INSERT nach dem Restore (etwa auf einer frischen Installation).
    zip_hoch, hoch = _karte_mit_hoher_id(stand["zip_a"], 1000)
    r = _restore(client, zip_hoch)
    assert r.status_code == 200, r.text
    r = client.post("/api/v1/cards", json={"kartenname": "Nach-Hoch-142", "besessen": True})
    assert r.status_code == 201, f"INSERT nach Restore kollidiert: {r.text}"
    assert r.json()["id"] > hoch
    client.delete(f"/api/v1/cards/{r.json()['id']}")
    client.delete(f"/api/v1/cards/{hoch}")


def test_fehler_nach_setval_laesst_keine_sequenz_unter_max(client, stand, monkeypatch):
    # #142 NA2: Nach einem Rückrollen wird nichts mehr zurückgesetzt — das geht nur
    # gut, weil der setval-Schritt NUR anhebt. Scheitert der Restore nach setval,
    # muss die nächste Karte (a) anlegbar sein und (b) keine früher vergebene id
    # bekommen — auch nicht die der gelöschten oder die von Karte B.
    import app.api.v1.data as data_api

    geloescht = _naechste_karten_id_nach_loeschen(client)
    echt = data_api._sequenzen_nachziehen

    def setval_dann_fehler(conn):
        echt(conn)
        raise ValueError("simuliert: Fehler nach setval")

    monkeypatch.setattr(data_api, "_sequenzen_nachziehen", setval_dann_fehler)
    try:
        r = _restore(client, stand["zip_a"])
    finally:
        # gezielt zurück, nicht monkeypatch.undo() (nähme den conftest-Netzschutz mit)
        monkeypatch.setattr(data_api, "_sequenzen_nachziehen", echt)
    assert r.status_code == 400, r.text
    r = client.post("/api/v1/cards", json={"kartenname": "Nach-Fehler-142", "besessen": True})
    assert r.status_code == 201, f"INSERT nach abgebrochenem Restore kollidiert: {r.text}"
    neu = r.json()["id"]
    client.delete(f"/api/v1/cards/{neu}")
    assert neu > max(geloescht, stand["karte_b"]), f"id {neu} wieder vergeben"
    _stand_b_unveraendert(client, stand["karte_b"])


def test_fehler_nach_angehobenem_zaehler_bleibt_anlegbar(client, stand, monkeypatch):
    # #142 NA2: Hob der setval-Schritt eine Sequenz (Backup mit höheren ids) und
    # rollt danach alles zurück, bleibt sie oben — nur eine Lücke, kein Schaden.
    import app.api.v1.data as data_api

    zip_hoch, hoch = _karte_mit_hoher_id(stand["zip_a"], 1000)
    echt_tauschen = data_api._Tausch.tauschen

    def tausch_scheitert(self):
        raise OSError("simuliert: Tausch")

    monkeypatch.setattr(data_api._Tausch, "tauschen", tausch_scheitert)
    # Fehler aus dem Bildtausch bleibt ein Server-Fehler (#129); der TestClient reicht ihn durch.
    with pytest.raises(OSError, match="simuliert"):
        _restore(client, zip_hoch)
    monkeypatch.setattr(data_api._Tausch, "tauschen", echt_tauschen)
    r = client.post("/api/v1/cards", json={"kartenname": "Nach-Luecke-142", "besessen": True})
    assert r.status_code == 201, r.text
    client.delete(f"/api/v1/cards/{r.json()['id']}")
    assert r.json()["id"] > hoch, "Sequenz nach dem Rückrollen wieder gesenkt?"
    _stand_b_unveraendert(client, stand["karte_b"])


# ── #143: fremde Zeilensperre ────────────────────────────────────────────────


def test_fremde_zeilensperre_gibt_503_statt_zu_haengen(client, stand):
    # #143 Punkt 2 (Blindprüfer #142, gemessen: nach 20 s hing der Restore noch):
    # Hält eine fremde Sitzung eine Zeilensperre, wartete das DELETE in
    # _restore_tables unbegrenzt — der Endpunkt läuft synchron auf der
    # Ereignisschleife, die ganze App stand. Fenster erzwungen: Die Sperre steht,
    # BEVOR der Restore beginnt. Erwartet: ehrliche 503 nach dem Zeitlimit,
    # nichts geändert, keine Reste.
    import threading
    import time

    from sqlalchemy import text


    ergebnis = {}
    fremd, halter = _fremde_verbindung()
    trans = halter.begin()
    faden = None
    try:
        halter.execute(text("UPDATE pokemon_cards SET kartenname = kartenname WHERE id = :i"),
                       {"i": stand["karte_b"]})

        def einspielen():
            t0 = time.monotonic()
            r = _restore(client, stand["zip_a"])
            ergebnis["r"] = r
            ergebnis["dauer"] = time.monotonic() - t0

        faden = threading.Thread(target=einspielen)
        faden.start()
        faden.join(20)
        hing = faden.is_alive()
    finally:
        trans.rollback()
        halter.close()
        fremd.dispose()
        if faden is not None:  # #143 NA2: sonst verdeckt ein NameError die Ursache
            faden.join(60)
    assert not hing, "Restore hing länger als 20 s an der fremden Sperre"
    r = ergebnis["r"]
    assert r.status_code == 503, r.text
    assert "nichts geändert" in r.json()["detail"], r.text
    # #143 NA1 (Blind- und Gegenprüfer: „12s" überlebte „< 15"): Das Zeitlimit von 5 s
    # muss wirklich abgewartet und darf nicht wesentlich überschritten werden.
    # Untergrenze 4,9 s: Vor 5 s kann Postgres das Zeitlimit nicht melden — ein „4s"
    # wird rot (Gegenprüfer der Klassenlösung). Die Obergrenze bleibt mit Spielraum
    # für einen belasteten Rechner; ein „6s" überlebt sie (bewusst, Wanduhr).
    assert 4.9 <= ergebnis["dauer"] < 7, f"{ergebnis['dauer']:.1f} s"  # NA2: „7s" überlebte „< 8"
    _stand_b_unveraendert(client, stand["karte_b"])


def test_zeitlimit_bleibt_nicht_an_der_pool_verbindung(client, stand):
    # #143 NA1 (Blind- und Gegenprüfer, gemessen): Mit SET statt SET LOCAL blieb
    # lock_timeout = 5s nach dem Restore an einer Pool-Verbindung hängen — fremde
    # Anfragen bekämen danach zufällig 55P03. Alle Pool-Verbindungen gleichzeitig ansehen.
    from sqlalchemy import text

    from app.database import engine

    assert _restore(client, stand["zip_a"]).status_code == 200
    offen = [engine.connect() for _ in range(engine.pool.size())]
    try:
        werte = [c.execute(text("SHOW lock_timeout")).scalar() for c in offen]
    finally:
        for c in offen:
            c.close()
    assert set(werte) == {"0"}, f"lock_timeout an Pool-Verbindungen: {werte}"


def test_lesende_fremdsitzung_laesst_light_migrations_nicht_haengen(client, stand):
    # #143 NA1 (Blind- und Gegenprüfer, gemessen: nach 20 s noch hängend): Nach dem
    # Commit braucht jedes ALTER der Light-Migrations ACCESS EXCLUSIVE und wartete
    # unbegrenzt auf eine fremde, nur LESENDE offene Transaktion — in der App etwa
    # der Preis-Abgleich auf derselben Ereignisschleife, der so nie freikäme.
    # Erwartet: nach dem Zeitlimit die ehrliche 500 „eingespielt, App neu starten".
    import threading
    import time

    from sqlalchemy import text


    ergebnis = {}
    fremd, halter = _fremde_verbindung()
    trans = halter.begin()
    faden = None
    try:
        halter.execute(text("SELECT count(*) FROM pokemon_cards")).scalar()

        def einspielen():
            t0 = time.monotonic()
            ergebnis["r"] = _restore(client, stand["zip_a"])
            ergebnis["dauer"] = time.monotonic() - t0

        faden = threading.Thread(target=einspielen)
        faden.start()
        faden.join(20)
        hing = faden.is_alive()
    finally:
        trans.rollback()
        halter.close()
        fremd.dispose()
        if faden is not None:
            faden.join(60)
    assert not hing, "Restore hing länger als 20 s in den Light-Migrations"
    r = ergebnis["r"]
    assert r.status_code == 500, r.text
    assert "eingespielt" in r.json()["detail"] and "neu starten" in r.json()["detail"], r.text
    # NA2 (Blindprüfer): „1ms" statt des übergebenen Werts überlebte „< 12" — Untergrenze dazu.
    assert 4 <= ergebnis["dauer"] < 12, f"{ergebnis['dauer']:.1f} s"
    assert client.get(f"/api/v1/cards/{stand['karte_b']}").status_code == 404, "Restore wurde nicht eingespielt"


def test_laufender_hintergrundlauf_lehnt_restore_ab(client, stand, monkeypatch):
    # #143 NA2 (Blindprüfer): Ein laufender Preis-Abgleich hält geladene Karten über
    # seine `await`s und schreibt sie am Ende per id zurück — nach einem Restore in
    # fremde, eingespielte Zeilen. Solange ein Lauf aktiv ist: 409, nichts geändert.
    import app.database as database

    monkeypatch.setattr(database, "_laufende_hintergrundlaeufe", 1)
    try:
        r = _restore(client, stand["zip_a"])
    finally:
        monkeypatch.setattr(database, "_laufende_hintergrundlaeufe", 0)
    assert r.status_code == 409, r.text
    assert "nichts geändert" in r.json()["detail"], r.text
    _stand_b_unveraendert(client, stand["karte_b"])


def test_run_with_session_zaehlt_laufende_hintergrundlaeufe():
    # #143 NA2: Der Zähler steigt während des Laufs und fällt danach — auch, wenn
    # der Lauf mit einer Ausnahme endet (sonst sperrte ein einziger Fehler jeden Restore).
    import asyncio

    import app.database as database

    gesehen = []

    async def lauf(db):
        gesehen.append(database.hintergrundlaeufe_aktiv())

    async def kaputt(db):
        gesehen.append(database.hintergrundlaeufe_aktiv())
        raise RuntimeError("simuliert")

    vorher = database.hintergrundlaeufe_aktiv()
    asyncio.run(database.run_with_session(lauf))
    with pytest.raises(RuntimeError):
        asyncio.run(database.run_with_session(kaputt))
    assert gesehen == [vorher + 1, vorher + 1]
    assert database.hintergrundlaeufe_aktiv() == vorher


def test_run_with_session_zaehler_sinkt_auch_wenn_close_wirft(monkeypatch):
    # #143 NA1 der Klassenlösung (Blindprüfer, gemessen: Zähler blieb 1): Wirft
    # `db.close()`, muss der Zähler trotzdem sinken — sonst lehnte jeder weitere
    # Restore mit 409 ab, bis die App neu startet.
    import asyncio

    import app.database as database

    class _KaputteSitzung:
        def close(self):
            raise RuntimeError("close simuliert")

    monkeypatch.setattr(database, "SessionLocal", _KaputteSitzung)

    async def lauf(db):
        return "ok"

    vorher = database.hintergrundlaeufe_aktiv()
    with pytest.raises(RuntimeError, match="close simuliert"):
        asyncio.run(database.run_with_session(lauf))
    assert database.hintergrundlaeufe_aktiv() == vorher


# ── #143 Klassenlösung: jede offene Datenbank-Arbeit der App sperrt den Restore ──
#
# Blindprüfer nach NA2 (gemessen): Der Zähler in `run_with_session` sah nur
# Preis-Abgleich und Katalog-Sync. `_trigger_image_fetch` (Bild nach dem Anlegen
# einer Karte), `backfill_images_task`, `cache_one_on_demand` öffnen ihre Session
# selbst — ein Restore mitten in deren `await` endete mit 500 aus den
# Light-Migrations, danach schrieb der Lauf eine Bild-URL in eine FREMDE Karte.
# Jetzt zählt der Pool: Wer eine Transaktion offen hat, hält eine Verbindung.
# Fenster erzwungen: Der Lauf steht nachweislich in seinem `await`, bevor der
# Restore beginnt; er läuft in eigenem Faden auf eigener Ereignisschleife, mit
# derselben Engine wie die App.

import app.services.card_creation as _card_creation_modul

# Beim Sammeln gegriffen — der autouse-Netzschutz in conftest ersetzt die
# Funktion erst zur Testlaufzeit durch einen No-op.
_ECHTES_BILD_NACHLADEN = _card_creation_modul._trigger_image_fetch


def _haltepunkt(monkeypatch, modul, *namen):
    """Ersetzt die genannten Netz-Abrufe durch einen Halt, bis `weiter` gesetzt ist."""
    import asyncio
    import threading

    angekommen, weiter = threading.Event(), threading.Event()

    async def halten(*args, **kwargs):
        angekommen.set()
        while not weiter.is_set():
            await asyncio.sleep(0.01)
        return None

    for name in namen:
        monkeypatch.setattr(modul, name, halten)
    return angekommen, weiter


def _lauf_im_faden(coro):
    import asyncio
    import threading

    fehler = []

    def ziel():
        try:
            asyncio.run(coro)
        except BaseException as exc:  # im Test sichtbar machen, nicht im Faden verlieren
            fehler.append(exc)

    faden = threading.Thread(target=ziel)
    faden.start()
    return faden, fehler


def _karte_besessen(client, name: str) -> int:
    r = client.post("/api/v1/cards", json={"kartenname": name, "besessen": True})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _einstieg_bild_nach_anlegen(client, monkeypatch):
    karte = _karte_besessen(client, "Bild-Nachladen-143")
    halt = _haltepunkt(monkeypatch, _card_creation_modul, "fetch_tcgdex_card", "fetch_tcgdex_card_by_name")
    return halt, _ECHTES_BILD_NACHLADEN(karte), karte


def _einstieg_bilder_backfill(client, monkeypatch):
    import app.services.card_images as card_images

    karte = _karte_besessen(client, "Backfill-143")
    monkeypatch.setattr(card_images, "resolve_set_id", lambda db, edition: "set-143")
    halt = _haltepunkt(monkeypatch, card_images, "fetch_tcgdex_card")
    return halt, card_images.backfill_images_task(), karte


def _einstieg_eigene_session(client, monkeypatch):
    # Stellvertreter für jeden künftigen Einstieg mit eigener Session (wie
    # `cache_one_on_demand`): liest, wartet, hält die Transaktion offen.
    import asyncio
    import threading

    from sqlalchemy import text

    from app.database import SessionLocal

    angekommen, weiter = threading.Event(), threading.Event()

    async def lauf():
        db = SessionLocal()
        try:
            db.execute(text("SELECT count(*) FROM pokemon_cards")).scalar()
            angekommen.set()
            while not weiter.is_set():
                await asyncio.sleep(0.01)
        finally:
            db.close()

    return (angekommen, weiter), lauf(), None


@pytest.mark.parametrize("einstieg", [
    _einstieg_bild_nach_anlegen,
    _einstieg_bilder_backfill,
    _einstieg_eigene_session,
], ids=["bild_nach_anlegen", "bilder_backfill", "eigene_session"])
def test_offene_datenbank_arbeit_der_app_lehnt_restore_ab(client, stand, monkeypatch, einstieg):
    import time

    from app.database import verbindungen_ausgeliehen

    (angekommen, weiter), coro, karte = einstieg(client, monkeypatch)
    try:
        faden, fehler = _lauf_im_faden(coro)
        try:
            assert angekommen.wait(10), "Lauf erreichte seinen Haltepunkt nicht"
            t0 = time.monotonic()
            r = _restore(client, stand["zip_a"])
            dauer = time.monotonic() - t0
        finally:
            weiter.set()
            faden.join(30)
        assert not faden.is_alive(), "Lauf endete nicht"
        assert fehler == [], fehler
        assert r.status_code == 409, r.text
        assert "nichts geändert" in r.json()["detail"], r.text
        assert dauer < 3, f"{dauer:.1f} s — wartete der Restore, statt abzulehnen?"
    finally:
        # Aufräumen auch, wenn eine Prüfung oben scheitert (Fremdprüfer, NIT).
        if karte is not None:
            client.delete(f"/api/v1/cards/{karte}")
    _stand_b_unveraendert(client, stand["karte_b"])
    assert verbindungen_ausgeliehen() == 0, "Verbindung blieb ausgeliehen — jeder weitere Restore wäre gesperrt"


def test_ohne_offene_arbeit_ist_nichts_ausgeliehen_und_restore_geht(client, stand):
    # Gegenstück: Die Sperre darf nicht dauerhaft greifen. Nach normalen Anfragen
    # ist jede Verbindung zurück im Pool, und der Restore läuft durch.
    from app.database import verbindungen_ausgeliehen

    assert client.get(f"/api/v1/cards/{stand['karte_b']}").status_code == 200
    assert verbindungen_ausgeliehen() == 0
    assert _restore(client, stand["zip_a"]).status_code == 200
    assert verbindungen_ausgeliehen() == 0


class _PgFehler(Exception):
    """Stellvertreter für den Treiberfehler: trägt nur den SQLSTATE."""

    def __init__(self, pgcode):
        super().__init__(f"simuliert {pgcode}")
        self.pgcode = pgcode


@pytest.mark.parametrize("pgcode", ["40P01", "57014"], ids=["deadlock", "von_aussen_abgebrochen"])
def test_belegte_datenbank_gibt_503_auch_bei_deadlock_und_abbruch(client, stand, monkeypatch, pgcode):
    # #143 NA1 der Klassenlösung (Fremdprüfer): Deadlock und ein Abbruch von außen
    # rollen die Restore-Transaktion vor dem Commit zurück wie das Sperr-Zeitlimit —
    # nichts ist geändert, ein zweiter Versuch kann gelingen. Vorher: 500.
    from sqlalchemy.exc import OperationalError

    import app.api.v1.data as data

    def belegt(payload, vor_commit=None):
        raise OperationalError("DELETE FROM pokemon_cards", {}, _PgFehler(pgcode))

    monkeypatch.setattr(data, "_restore_tables", belegt)
    r = _restore(client, stand["zip_a"])
    assert r.status_code == 503, r.text
    assert "nichts geändert" in r.json()["detail"], r.text
    _stand_b_unveraendert(client, stand["karte_b"])


def test_verbindungsabbruch_bleibt_ein_fehler_des_servers(client, stand, monkeypatch):
    # Gegenstück: Bei einem Verbindungsabbruch (08006) ist offen, ob der Commit
    # ankam — er darf NICHT als „nichts geändert“ (503) erscheinen.
    from sqlalchemy.exc import OperationalError

    import app.api.v1.data as data

    def abbruch(payload, vor_commit=None):
        raise OperationalError("COMMIT", {}, _PgFehler("08006"))

    monkeypatch.setattr(data, "_restore_tables", abbruch)
    with pytest.raises(OperationalError):
        _restore(client, stand["zip_a"])


# ── #147: Reste aus #143 ──


def test_deadlock_beim_commit_nach_dem_tausch_gibt_503_und_bilder_zurueck(client, stand, monkeypatch):
    # #147 (Blindprüfer #143, Sonde): Der SQLSTATE kommt erst beim COMMIT — der
    # Bildtausch ist da schon gelaufen. Die Antwort sagt „nichts geändert“; das
    # stimmt nur, wenn der Fehlerzweig die Bilder zurücktauscht und die Datenbank
    # zurückrollt. Vorher war nur der Fall vor dem Commit getestet.
    import psycopg2

    from app.database import engine

    class _DeadlockBeimCommit(psycopg2.OperationalError):
        # Treiberfehler mit SQLSTATE: die Klasse überdeckt das schreibgeschützte
        # Attribut des Treibers, SQLAlchemy verpackt ihn als OperationalError.
        pgcode = "40P01"

    original = engine.dialect.do_commit
    gescheitert = []

    def commit_scheitert(dbapi_connection):
        if not gescheitert:
            gescheitert.append(1)
            raise _DeadlockBeimCommit("simuliert: Deadlock beim Commit")
        return original(dbapi_connection)

    vorher = _bildordner_liste()
    monkeypatch.setattr(engine.dialect, "do_commit", commit_scheitert)
    try:
        r = _restore(client, stand["zip_a"])
    finally:
        # Nur diesen Patch zurücknehmen — monkeypatch.undo() nähme auch den
        # autouse-Netzschutz aus conftest.py zurück.
        monkeypatch.setattr(engine.dialect, "do_commit", original)
    assert gescheitert, "Commit-Simulation griff nicht"
    assert issubclass(_DeadlockBeimCommit, psycopg2.OperationalError) and _DeadlockBeimCommit("x").pgcode == "40P01"
    assert r.status_code == 503, r.text
    assert "nichts geändert" in r.json()["detail"], r.text
    assert _bildordner_liste() == vorher
    _stand_b_unveraendert(client, stand["karte_b"])


import app.api.v1.data as _data_modul  # noqa: E402

_ECHTER_ZAEHLER = _data_modul.hintergrundlaeufe_aktiv
_ECHTE_VERBINDUNGEN = _data_modul.verbindungen_ausgeliehen


@pytest.mark.parametrize(
    "laeufe, verbindungen",
    [(2, 0), (0, 3), (2, 3)],
    ids=["nur-laeufe", "nur-verbindungen", "beide"],
)
def test_409_log_nennt_den_stand_der_entscheidung(client, stand, monkeypatch, caplog, laeufe, verbindungen):
    # #147: Das Log der 409-Ablehnung hatte keinen Test und las die Zähler ein
    # zweites Mal. Jetzt zeigt es genau die Werte, nach denen entschieden wurde.
    # JEDER Zähler liefert beim ERSTEN Lesen seinen Wert, danach 0 — ein zweites
    # Lesen fürs Log fiele also auf (Blindprüfer #147: mit festem Wert blieb es
    # grün). #150: auch für `verbindungen_ausgeliehen` — dort ist der echte Wert
    # vor und nach 0, ein zweites Lesen fiele sonst nicht auf.
    import app.api.v1.data as data

    lesungen_laeufe, lesungen_verbindungen = iter([laeufe]), iter([verbindungen])
    monkeypatch.setattr(data, "hintergrundlaeufe_aktiv", lambda: next(lesungen_laeufe, 0))
    monkeypatch.setattr(data, "verbindungen_ausgeliehen", lambda: next(lesungen_verbindungen, 0))
    try:
        with caplog.at_level("WARNING"):
            r = _restore(client, stand["zip_a"])
    finally:
        monkeypatch.setattr(data, "hintergrundlaeufe_aktiv", _ECHTER_ZAEHLER)
        monkeypatch.setattr(data, "verbindungen_ausgeliehen", _ECHTE_VERBINDUNGEN)
    assert r.status_code == 409, r.text
    zeilen = [z.getMessage() for z in caplog.records if "Restore abgelehnt (409)" in z.getMessage()]
    assert len(zeilen) == 1, caplog.text
    assert f"Hintergrundläufe={laeufe}" in zeilen[0] and f"ausgeliehene Verbindungen={verbindungen}" in zeilen[0], zeilen[0]
    _stand_b_unveraendert(client, stand["karte_b"])


def test_run_with_session_zaehler_sinkt_auch_wenn_sessionlocal_wirft(monkeypatch):
    # #147: Der Zähler stieg vor `SessionLocal()` und außerhalb des try — wirft
    # der Konstruktor, blieb er hängen, und jeder weitere Restore lehnte mit 409 ab.
    import asyncio

    import app.database as database

    def kaputte_fabrik():
        raise RuntimeError("Konstruktor simuliert")

    monkeypatch.setattr(database, "SessionLocal", kaputte_fabrik)

    async def lauf(db):
        return "nie"

    vorher = database.hintergrundlaeufe_aktiv()
    with pytest.raises(RuntimeError, match="Konstruktor simuliert"):
        asyncio.run(database.run_with_session(lauf))
    assert database.hintergrundlaeufe_aktiv() == vorher
