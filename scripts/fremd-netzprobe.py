"""Netzprobe für den Lauf fremden Codes (#152). Läuft IM Container.

Aufruf (je Ziel eine Erwartung):
    python3 -I -S fremd-netzprobe.py gesperrt=1.1.1.1:443 aufloesung-gesperrt=github.com erreichbar=db:5432

  gesperrt=HOST:PORT        TCP-Verbindung muss scheitern
  erreichbar=HOST:PORT      TCP-Verbindung muss gelingen
  aufloesung-gesperrt=NAME  Namensauflösung muss scheitern (DNS ist ein
                            Ausleitungsweg, auch ohne TCP-Verbindung)
  aufloesung-erreichbar=NAME  Namensauflösung muss gelingen (Selbstprobe)
  schnittstellen=nur-lo     außer `lo` darf es keine Netz-Schnittstelle geben
                            (kein Gateway, kein Weg in die Docker-VM)
  schnittstellen=mehr-als-lo  Selbstprobe dazu: im normalen Netz gibt es mehr

Gibt je Ziel eine Zeile aus. Exit 0 nur, wenn ALLE Erwartungen stimmen;
sonst 4. Ein unlesbares Argument ist Exit 2 — eine Probe, die nichts prüft,
darf nicht grün sein.
"""
import socket
import sys

ZEIT = 3.0


def verbinden(host: str, port: int) -> str:
    try:
        with socket.create_connection((host, port), timeout=ZEIT):
            return "erreichbar"
    except OSError as e:
        return f"gesperrt ({type(e).__name__})"


def schnittstellen() -> list[str]:
    # /proc/net/dev: zwei Kopfzeilen, dann je Schnittstelle "name: zähler…"
    zeilen = open("/proc/net/dev", encoding="ascii").read().splitlines()[2:]
    return sorted(z.split(":", 1)[0].strip() for z in zeilen if ":" in z)


def aufloesen(name: str) -> str:
    try:
        socket.setdefaulttimeout(ZEIT)
        adressen = socket.getaddrinfo(name, None)
        return f"erreichbar ({adressen[0][4][0]})"
    except OSError as e:
        return f"gesperrt ({type(e).__name__})"


def main(args: list[str]) -> int:
    if not args:
        print("FEHLER: keine Ziele")
        return 2
    ok = True
    for arg in args:
        art, _, ziel = arg.partition("=")
        if not ziel:
            print(f"FEHLER: unlesbares Ziel {arg!r}")
            return 2
        if art in ("gesperrt", "erreichbar"):
            host, _, port = ziel.rpartition(":")
            if not host or not port.isdecimal():
                print(f"FEHLER: unlesbares Ziel {arg!r}")
                return 2
            ist = verbinden(host, int(port))
            soll = art
        elif art == "schnittstellen" and ziel in ("nur-lo", "mehr-als-lo"):
            namen = schnittstellen()
            ist = ("nur-lo" if namen == ["lo"] else "mehr-als-lo") + f" ({', '.join(namen)})"
            soll = ziel
        elif art in ("aufloesung-gesperrt", "aufloesung-erreichbar"):
            ist = aufloesen(ziel)
            soll = art.removeprefix("aufloesung-")
        else:
            print(f"FEHLER: unbekannte Erwartung {art!r}")
            return 2
        passt = ist.startswith(soll)
        ok &= passt
        print(f"{'ok  ' if passt else 'FALSCH'} {art}={ziel}: {ist}")
    return 0 if ok else 4


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
