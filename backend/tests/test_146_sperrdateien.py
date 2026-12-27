"""#146: Die Sperrdateien bleiben vollständig, gehasht und gepaart.

Wahr bleiben MUSS: Jede Zeile von requirements.txt und requirements-dev.txt hat
eine Prüfsumme (sonst schaltet pip --require-hashes nicht durch), und die
Dev-Datei trägt jedes Prod-Paket mit derselben Version und denselben
Prüfsummen — Gate/CI testen also genau das, was das Abbild ausliefert.

Pfade: relativ zu dieser Datei. Im Testlauf liegen beide Dateien unter /app/,
in der CI ist es backend/. Seit #160 gleicht der Test zusätzlich die .in-Dateien
gegen die .txt ab (Abschnitt unten).
"""
import re
from pathlib import Path

WURZEL = Path(__file__).resolve().parents[1]
ANFORDERUNG = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==(\S+)")
PRUEFSUMME = re.compile(r"--hash=sha256:([0-9a-f]{64})")


def _lesen(name):
    """Datei → {paket: (version, {prüfsummen})}; Paket ohne Prüfsumme bleibt mit leerer Menge."""
    pakete, aktuell = {}, None
    text = (WURZEL / name).read_text(encoding="utf-8")
    # Fortsetzungszeilen (\) zu einer logischen Zeile zusammenfassen
    for zeile in text.replace("\\\n", " ").splitlines():
        zeile = zeile.strip()
        if not zeile or zeile.startswith("#"):
            continue
        treffer = ANFORDERUNG.match(zeile)
        assert treffer, f"{name}: Zeile ohne ==-Pin: {zeile[:60]!r}"
        pakete[treffer.group(1).lower().replace("_", "-")] = (
            treffer.group(2), set(PRUEFSUMME.findall(zeile)))
    return pakete


def test_jede_zeile_hat_mindestens_eine_pruefsumme():
    for name in ("requirements.txt", "requirements-dev.txt"):
        pakete = _lesen(name)
        assert len(pakete) > 40, f"{name}: verdächtig kurz ({len(pakete)} Pakete)"
        ohne = sorted(p for p, (_v, h) in pakete.items() if not h)
        assert not ohne, f"{name}: ohne Prüfsumme: {ohne}"


def test_dev_datei_traegt_jedes_prod_paket_gleich():
    prod, dev = _lesen("requirements.txt"), _lesen("requirements-dev.txt")
    fehlt = sorted(p for p in prod if p not in dev)
    assert not fehlt, f"in der Dev-Datei fehlen Prod-Pakete: {fehlt}"
    abweichend = sorted(
        f"{p}: Prod {prod[p][0]} / Dev {dev[p][0]}" for p in prod if prod[p][0] != dev[p][0])
    assert not abweichend, f"Version weicht ab: {abweichend}"
    andere_summen = sorted(p for p in prod if prod[p][1] != dev[p][1])
    assert not andere_summen, f"Prüfsummen weichen ab: {andere_summen}"


# ── #160: Eingabe (.in) und Abbild (.txt) sagen dasselbe ────────────────────
#
# UMFANG, ehrlich: Dieser Test arbeitet OFFLINE und prüft nur, was sich ohne
# Auflösung der Abhängigkeiten sagen lässt: Jedes Paket der .in steht in der
# .txt mit passender Version (==-Pin nach PEP 440, Bereiche per
# SpecifierSet), und jedes Paket, das die .txt als direkt ausweist
# (`# via -r <datei>.in`), steht in der .in (auch über `-r`-Einbindungen).
# Dazu: kein Paket doppelt in einer .in, keine Optionszeilen in einer .txt.
# NICHT sichtbar offline: ein Paket nur in der .txt (ohne Herkunftsvermerk),
# die Version eines transitiven Pakets, Extras und Marker der .in
# (`--strip-extras` löscht die Extras aus der .txt), ein entfernter
# Herkunftsvermerk. Diese Klasse deckt die Neuerzeugungs-Probe
# scripts/sperrdateien-pruefen.sh ab (Byte-Gleichheit gegen pip-compile).
#
# Geprüfte Paare (fünf): backend/requirements{,-dev}, .github/werkzeuge/
# pip-audit, schemathesis und pip-tools. Namen nach PEP 503 normalisiert.
#
# Die .in-Dateien liegen nicht in jedem Testlauf neben den Tests: gates.sh und
# die CI binden sie ein (in der CI per Checkout); ein Lauf ohne sie
# (scripts/fremd-pruefen.sh kopiert nur die .txt ins Abbild) überspringt die
# Paarung mit Meldung. In der CI (CI gesetzt) oder mit gesetztem
# SPERRDATEIEN_PFLICHT ist eine fehlende Datei ROT, kein Überspringen. „Gesetzt“
# heißt: jeder nicht leere Wert außer 0, false, nein — wer die Pflicht
# einschaltet (auch mit „true“ oder „ja“), soll nicht an einer Schreibweise
# scheitern und dann still überspringen.
import os
import re as _re

import pytest
from packaging.requirements import Requirement

WERKZEUGE = WURZEL.parent / ".github" / "werkzeuge"
PAARE = [
    (WURZEL, "requirements.in", "requirements.txt"),
    (WURZEL, "requirements-dev.in", "requirements-dev.txt"),
    (WERKZEUGE, "pip-audit.in", "pip-audit.txt"),
    (WERKZEUGE, "schemathesis.in", "schemathesis.txt"),
    (WERKZEUGE, "pip-tools.in", "pip-tools.txt"),
]
DIREKT = _re.compile(r"(?:^|\s)-r\s+(\S+\.in)\b")
# pip kennt -r datei, -rdatei, --requirement datei und --requirement=datei
EINBINDUNG = _re.compile(r"^(?:-r\s*|--requirement(?:=|\s+))(\S+)\s*$")
# -c/--constraint bindet nur Versionsgrenzen ein, fügt aber kein Paket hinzu
# (requirements-dev.in: `-c requirements.txt` hält die Prod-Pins) — für die
# Paarung ohne Belang, darum bewusst übergangen.
CONSTRAINT = _re.compile(r"^(?:-c\s*|--constraint(?:=|\s+))\S+")


def _norm(name):
    """PEP 503: klein, Folgen aus - _ . → ein Bindestrich."""
    return _re.sub(r"[-_.]+", "-", name).lower()


def _eingabe_lesen(pfad, pakete=None, doppelt=None, besucht=None):
    """.in → ({paket: Requirement}, [Doppelte]); Einbindungen relativ zur einbindenden Datei."""
    pakete = {} if pakete is None else pakete
    doppelt = [] if doppelt is None else doppelt
    besucht = set() if besucht is None else besucht
    pfad = Path(pfad)
    if pfad.resolve() in besucht:
        return pakete, doppelt
    besucht.add(pfad.resolve())
    for zeile in pfad.read_text(encoding="utf-8").replace("\\\n", " ").splitlines():
        zeile = _re.sub(r"(^|\s)#.*$", "", zeile).strip()
        if not zeile or CONSTRAINT.match(zeile):
            continue
        einbindung = EINBINDUNG.match(zeile)
        if einbindung:
            _eingabe_lesen(pfad.parent / einbindung.group(1), pakete, doppelt, besucht)
        elif zeile.startswith("-"):
            continue
        else:
            anforderung = Requirement(zeile)
            name = _norm(anforderung.name)
            if name in pakete:
                doppelt.append(f"{name}: mehrfach in der Eingabe ({zeile!r})")
            pakete[name] = anforderung
    return pakete, doppelt


def _sperre_lesen(pfad):
    """.txt → ({paket: (version, direkt)}, [Zeilen, die kein ==-Pin und kein Kommentar sind])."""
    pakete, fremd, aktuell = {}, [], None
    for zeile in Path(pfad).read_text(encoding="utf-8").replace("\\\n", " ").splitlines():
        stripped = zeile.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            if aktuell is not None and DIREKT.search(stripped[1:]):
                pakete[aktuell] = (pakete[aktuell][0], True)
            continue
        treffer = ANFORDERUNG.match(stripped)
        if treffer:
            aktuell = _norm(treffer.group(1))
            pakete[aktuell] = (treffer.group(2), False)
        else:
            fremd.append(stripped[:70])
    return pakete, fremd


def _abgleich(eingabe, sperre):
    """Liste der Abweichungen (leer = Eingabe und Sperrdatei sagen dasselbe)."""
    fehler = []
    for paket, anforderung in sorted(eingabe.items()):
        if paket not in sperre:
            fehler.append(f"{paket}: steht in der .in, fehlt in der .txt")
            continue
        version = sperre[paket][0]
        if anforderung.specifier and not anforderung.specifier.contains(version, prereleases=True):
            fehler.append(f"{paket}: .txt hat {version}, außerhalb von .in ({anforderung.specifier})")
    for paket, (version, direkt) in sorted(sperre.items()):
        if direkt and paket not in eingabe:
            fehler.append(f"{paket}=={version}: .txt führt es als direkt, .in kennt es nicht")
    return fehler


def _gesetzt(wert):
    """Jeder nicht leere Wert außer 0/false/nein (ohne Beachtung der Groß-/Kleinschreibung)."""
    return bool(wert) and wert.strip().lower() not in ("", "0", "false", "nein")


def _pflicht():
    return _gesetzt(os.environ.get("CI")) or _gesetzt(os.environ.get("SPERRDATEIEN_PFLICHT"))


@pytest.mark.parametrize("ordner,eingabe_name,sperre_name", PAARE, ids=[p[2] for p in PAARE])
def test_eingabe_und_sperrdatei_sagen_dasselbe(ordner, eingabe_name, sperre_name):
    fehlend = [n for n in (eingabe_name, sperre_name) if not (ordner / n).is_file()]
    if fehlend:
        if _pflicht():
            pytest.fail(f"Sperrdatei-Paar unvollständig, fehlt: {fehlend} in {ordner}")
        pytest.skip(f"{fehlend} nicht im Testlauf (weder CI noch SPERRDATEIEN_PFLICHT gesetzt)")
    eingabe, doppelt = _eingabe_lesen(ordner / eingabe_name)
    sperre, fremd = _sperre_lesen(ordner / sperre_name)
    assert eingabe and len(sperre) > 5, f"{sperre_name}: verdächtig kurz"
    assert any(d for _v, d in sperre.values()), f"{sperre_name}: kein direktes Paket erkannt"
    assert not doppelt, f"{eingabe_name}: {doppelt}"
    assert not fremd, f"{sperre_name}: Zeilen, die kein ==-Pin sind (Optionen wie --no-binary?): {fremd}"
    fehler = _abgleich(eingabe, sperre)
    assert not fehler, f"{eingabe_name} ↔ {sperre_name}: {fehler}"


# ── Selbstproben der Paarung (laufen immer, auch ohne .in-Dateien) ───────────

def test_abgleich_findet_geaenderte_eingabe_und_geaenderte_sperre():
    """Beide Richtungen müssen rot werden."""
    ein = {"a": Requirement("a==1.0"), "b": Requirement("b>=2,<3"), "c": Requirement("c")}
    ok = {"a": ("1.0", True), "b": ("2.5", True), "c": ("9", True), "d": ("1", False)}
    assert _abgleich(ein, ok) == []
    assert _abgleich({**ein, "a": Requirement("a==1.1")}, ok)      # nur die .in angehoben
    assert _abgleich(ein, {**ok, "a": ("1.1", True)})              # nur die .txt getauscht
    assert _abgleich(ein, {**ok, "b": ("3.0", True)})              # Bereich verlassen
    assert _abgleich({**ein, "e": Requirement("e")}, ok)           # nur in der .in
    assert _abgleich(ein, {**ok, "f": ("1", True)})                # direkt in der .txt, nicht in der .in
    assert _abgleich(ein, {**ok, "f": ("1", False)}) == []         # transitiv darf in der .in fehlen


def test_gleichheits_pin_wird_nach_pep440_verglichen():
    """==9.0.3.0 und ==9.0.* meinen 9.0.3; ==9.0.4 nicht (kein Zeichenketten-Vergleich)."""
    sperre = {"p": ("9.0.3", True)}
    for spez, rot in (("p==9.0.3", False), ("p==9.0.3.0", False), ("p==9.0.*", False),
                      ("p==9.0.4", True), ("p==9.1.*", True)):
        assert bool(_abgleich({"p": Requirement(spez)}, sperre)) is rot, spez


def test_doppelter_eintrag_in_der_eingabe_ist_rot(tmp_path):
    (tmp_path / "a.in").write_text("x==1\n-r b.in\n", encoding="utf-8")
    (tmp_path / "b.in").write_text("X>=1  # gleicher Name, andere Schreibweise\n", encoding="utf-8")
    _pakete, doppelt = _eingabe_lesen(tmp_path / "a.in")
    assert len(doppelt) == 1 and "x" in doppelt[0]
    (tmp_path / "c.in").write_text("y==1\n", encoding="utf-8")
    (tmp_path / "d.in").write_text("-r c.in\n-r c.in\n", encoding="utf-8")   # dieselbe Datei zweimal: kein Doppelter
    assert _eingabe_lesen(tmp_path / "d.in")[1] == []


def test_alle_einbindungsformen_werden_gelesen(tmp_path):
    (tmp_path / "tief").mkdir()
    (tmp_path / "haupt.in").write_text(
        "-r s1.in\n-rs2.in\n--requirement=s3.in\n--requirement s4.in\n"
        "-r tief/s5.in\n-c gibt-es-nicht.txt\n--constraint=auch-nicht.txt\n", encoding="utf-8")
    for i in (1, 2, 3, 4):
        (tmp_path / f"s{i}.in").write_text(f"p{i}\n", encoding="utf-8")
    (tmp_path / "tief" / "s5.in").write_text("p5\n-r s6.in\n", encoding="utf-8")   # relativ zu tief/
    (tmp_path / "tief" / "s6.in").write_text("p6\n", encoding="utf-8")
    pakete, doppelt = _eingabe_lesen(tmp_path / "haupt.in")
    assert sorted(pakete) == ["p1", "p2", "p3", "p4", "p5", "p6"] and doppelt == []


def test_optionszeilen_in_der_sperrdatei_werden_gemeldet(tmp_path):
    text = "a==1 \\\n    --hash=sha256:" + "0" * 64 + "\n    # via -r x.in\n"
    (tmp_path / "ok.txt").write_text(text, encoding="utf-8")
    assert _sperre_lesen(tmp_path / "ok.txt")[1] == []
    for option in ("--no-binary=:all:", "--index-url https://example.invalid/simple",
                   "--extra-index-url https://example.invalid/simple", "--find-links /x",
                   "--trusted-host example.invalid", "-e ."):
        (tmp_path / "rot.txt").write_text(option + "\n" + text, encoding="utf-8")
        assert _sperre_lesen(tmp_path / "rot.txt")[1], option


def test_pflicht_schalter(monkeypatch):
    for wert in ("1", "true", "TRUE", "ja", "yes", "x"):
        assert _gesetzt(wert), wert
    for wert in (None, "", "0", "false", "False", "nein", " 0 "):
        assert not _gesetzt(wert), wert
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("SPERRDATEIEN_PFLICHT", "true")
    assert _pflicht()
    monkeypatch.setenv("SPERRDATEIEN_PFLICHT", "0")
    assert not _pflicht()
    monkeypatch.setenv("CI", "true")
    assert _pflicht()


def test_normalisierung_und_herkunftszeilen():
    assert _norm("Typing_Extensions.X") == "typing-extensions-x"
    assert DIREKT.search("via -r requirements-dev.in")
    assert DIREKT.search("  -r requirements.in")
    assert not DIREKT.search("-c requirements.txt")
    assert not DIREKT.search("httpx")
