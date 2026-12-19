"""#146: Die Sperrdateien bleiben vollständig, gehasht und gepaart.

Wahr bleiben MUSS: Jede Zeile von requirements.txt und requirements-dev.txt hat
eine Prüfsumme (sonst schaltet pip --require-hashes nicht durch), und die
Dev-Datei trägt jedes Prod-Paket mit derselben Version und denselben
Prüfsummen — Gate/CI testen also genau das, was das Abbild ausliefert.

Pfade: relativ zu dieser Datei. Im Testlauf liegen beide Dateien unter /app/,
in der CI ist es backend/.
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
