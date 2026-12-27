#!/bin/sh
# #160 N1 — Neuerzeugungs-Probe der Sperrdateien.
#
# WAHR BLEIBEN MUSS: Jede Sperrdatei (.txt) ist genau das, was pip-compile aus
# ihrer Eingabe (.in) heute erzeugt, wenn man von der vorhandenen .txt ausgeht
# (pip-compile hält deren Pins) — die GANZE Datei samt Kopfkommentar. Geprüft
# werden fünf Paare: backend/requirements, backend/requirements-dev und
# .github/werkzeuge/pip-audit, schemathesis, pip-tools. pip-tools selbst kommt
# aus .github/werkzeuge/pip-tools.txt (Prüfsummen, --require-hashes,
# --only-binary). Netz gibt es nur im Wegwerf-Container.
#
# DAS KOMMANDO STEHT FEST IM SKRIPT (Tabelle PAARE unten: Ordner, Eingabe,
# Ausgabe; Optionen in pruefe_paar) und wird mit Argumenten aufgerufen, nie als
# Shell-String. Der Kopfkommentar der .txt wird NIE ausgeführt und nie gelesen,
# nur verglichen: Er ist Teil der Datei, und pip-compile schreibt ihn aus
# seinem tatsächlichen Aufruf neu — ein veränderter Kopf (anderes Ziel,
# --dry-run, angehängter Befehl) bedeutet also Abweichung.
#
# WARUM: tests/test_146_sperrdateien.py arbeitet offline und sieht nicht, was
# nur die Auflösung zeigt (Paket nur in der .txt, transitive Version, Extras und
# Marker der .in — `--strip-extras` löscht die Extras aus der .txt —, ein
# entfernter Herkunftsvermerk). Byte-Gleichheit sieht alles davon. Eine zweite
# Prüfung fängt, was die Neuerzeugung nicht sieht: pip-compile übernimmt die
# Prüfsummen eines gehaltenen Pins, eine von Hand geänderte Version mit alten
# Prüfsummen bliebe sonst grün. Dafür lädt `pip download --require-hashes`
# JEDES Paket der vorhandenen Datei (eine Datei je Paket) und verlangt, dass
# deren Prüfsumme in der Liste steht. Warum download und
# nicht `pip install --dry-run`: Der Trockenlauf überspringt Pakete, die im
# Container schon in passender Version installiert sind (pip-tools, click,
# packaging …), samt Hash-Prüfung; `download` kennt keine installierten Pakete.
#
# AUFRUF
#   sh scripts/sperrdateien-pruefen.sh                 alle fünf Paare, Stand dieses Repos
#   sh scripts/sperrdateien-pruefen.sh --quelle DIR    anderer Baum (backend/ und .github/werkzeuge/ darin)
#   sh scripts/sperrdateien-pruefen.sh --paar NAME     nur ein Paar (NAME = Dateiname der .txt; sonst Exit 64)
#   sh scripts/sperrdateien-pruefen.sh --selbstprobe   Mutanten müssen rot werden (Netz, einige Minuten)
# Die Auswahl kommt NUR aus --paar, nie aus der Umgebung.
#
# EXIT  0 grün (und mindestens ein Paar wurde wirklich geprüft; ohne Auswahl
#       „5 von 5“) · 1 ROT (Abweichung samt Diff, „yanked“ in der Ausgabe,
#       Prüfsumme passt nicht, pip-compile scheitert) · 2 INFRASTRUKTUR (Docker
#       fehlt oder startet nicht, oder die Vorprobe der Erreichbarkeit von PyPI
#       scheitert; nie grün) · 64 Aufruf. Rot gewinnt vor Infrastruktur. Ob ein
#       Fehler Netz ist, entscheidet NUR die Vorprobe (ein Download aus PyPI vor
#       den Paaren), nicht ein Muster im Log: Ist PyPI erreichbar, ist jeder
#       spätere Fehler rot.
#
# GRENZEN: Eine von Hand auf eine ältere, echte Version gesetzte Zeile samt
# ihren echten Prüfsummen ist von einem Rückschritt per `--upgrade-package`
# nicht zu unterscheiden und bleibt grün (die Neuerzeugung hält jeden gültigen
# Pin). Die Prüfsummen-Liste selbst ist NICHT vollständig geprüft: pip-compile
# übernimmt die Prüfsummen eines gehaltenen Pins, und `pip download` lädt je
# Paket nur eine Datei und verlangt nur, dass IHRE Prüfsumme in der Liste
# steht — eine zusätzlich eingefügte oder eine ersetzte Prüfsumme einer
# anderen Datei (anderes Rad, sdist) bleibt grün (Folge-Issue). Das Ergebnis
# hängt von PyPI ab; fällt PyPI zwischen Vorprobe und Lauf
# aus, endet das als rot statt als Infrastruktur. Nicht geprüft: andere
# Python-Versionen oder Plattformen als linux/python:3.12-slim. Das Basisabbild
# ist per Digest festgelegt (unten); der Digest wird NICHT von Dependabot
# gepflegt (kein docker-Ökosystem in dependabot.yml, und diese Datei sähe es
# nicht) — er altert und wird von Hand erneuert: `docker pull python:3.12-slim`,
# dann `docker image inspect python:3.12-slim --format '{{index .RepoDigests 0}}'`.
set -eu
export MSYS_NO_PATHCONV=1

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# Digest gemessen 21.12.2026 (Index-Digest des Tags python:3.12-slim).
IMAGE="python:3.12-slim@sha256:b18b261e1b4974b4f321451ad5251ded85abb22c2b8b262da527dda1d031ab30"
# Ordner (relativ zum Baum)|Eingabe|Ausgabe — die einzige Quelle der Kommandos.
PAARE="backend|requirements.in|requirements.txt
backend|requirements-dev.in|requirements-dev.txt
.github/werkzeuge|pip-audit.in|pip-audit.txt
.github/werkzeuge|schemathesis.in|schemathesis.txt
.github/werkzeuge|pip-tools.in|pip-tools.txt"
ANZAHL=5

host_path() {
  if command -v cygpath >/dev/null 2>&1; then cygpath -w "$1"; else printf '%s' "$1"; fi
}

# ── Teil im Container ───────────────────────────────────────────────────────
# Eingang: /q = Baum (nur lesen), /pruefen.sh = dieses Skript, $1 = Auswahl oder leer.
innen() {
  auswahl="${1:-}"
  W=/tmp/sperr; mkdir -p "$W"
  # Vorprobe: Ist PyPI erreichbar? Nur das trennt Infrastruktur von Rot.
  if ! pip download -q --no-deps --only-binary=:all: -d "$W/vorprobe" pip >"$W/vorprobe.log" 2>&1; then
    cat "$W/vorprobe.log"; echo "INFRASTRUKTUR: PyPI nicht erreichbar (Vorprobe)"; exit 2
  fi
  if ! pip install -q --only-binary=:all: --require-hashes -r /q/.github/werkzeuge/pip-tools.txt >"$W/pt.log" 2>&1; then
    cat "$W/pt.log"; echo "ROT: pip-tools.txt nicht installierbar"; exit 1
  fi
  rot=0; geprueft=0
  while IFS='|' read -r ordner ein txt; do
    [ -z "$auswahl" ] || [ "$auswahl" = "$txt" ] || continue
    d="$W/${ordner##*/}"; mkdir -p "$d"
    # Das ganze Verzeichnis kopieren: requirements-dev.in bindet requirements.in/.txt ein.
    cp /q/"$ordner"/*.in /q/"$ordner"/*.txt "$d"/
    cp "$d/$txt" "$d/$txt.orig"
    geprueft=$((geprueft + 1))
    # Festes Kommando, Argumente statt Shell-String; der Kopf der .txt wird nicht gelesen.
    if ! (cd "$d" && pip-compile --allow-unsafe --generate-hashes --output-file="$txt" --strip-extras "$ein") </dev/null >"$d/$txt.log" 2>&1; then
      echo "ROT $txt: pip-compile scheitert"; tail -n 15 "$d/$txt.log"; rot=1
    else
      if grep -qi "yanked" "$d/$txt.log"; then
        echo "ROT $txt: pip-compile meldet ein zurückgezogenes (yanked) Paket"; grep -i "yanked" "$d/$txt.log"; rot=1
      fi
      if cmp -s "$d/$txt.orig" "$d/$txt"; then
        echo "grün $txt: byte-gleich neu erzeugt (Kopfkommentar eingeschlossen)"
      else
        echo "ROT $txt: weicht von der Neuerzeugung ab (- vorhanden / + neu erzeugt):"
        diff -u "$d/$txt.orig" "$d/$txt" | sed -n 1,80p; rot=1
      fi
    fi
    # Zweite Prüfung (siehe Kopf): jedes Paket der VORHANDENEN Datei gegen seine Prüfsumme.
    rm -rf "$d/dl"; mkdir "$d/dl"
    if ! pip download -q --no-deps --only-binary=:all: --require-hashes -d "$d/dl" -r "$d/$txt.orig" </dev/null >"$d/$txt.inst" 2>&1; then
      echo "ROT $txt: Version und Prüfsummen passen nicht (Download mit --require-hashes scheitert):"
      grep -v "^WARNING\|^\[notice" "$d/$txt.inst" | sed -n 1,15p; rot=1
    fi
  done <<LISTE
$PAARE
LISTE
  erwartet=$ANZAHL; [ -z "$auswahl" ] || erwartet=1
  echo "$geprueft von $erwartet Paaren geprüft"
  [ "$geprueft" -eq "$erwartet" ] || { echo "ROT: nicht alle gewählten Paare wurden geprüft"; exit 1; }
  [ "$rot" -eq 0 ] || exit 1
  exit 0
}

# ── Teil auf dem Host ───────────────────────────────────────────────────────
lauf() {  # $1 Baum, $2 Auswahl ("" = alle fünf)
  baum="$1"; auswahl="$2"; rc=0
  docker run --rm --name "pokecollect-sperr-$$" \
    -v "$(host_path "$baum"):/q:ro" -v "$(host_path "$ROOT/scripts/sperrdateien-pruefen.sh"):/pruefen.sh:ro" \
    "$IMAGE" sh /pruefen.sh --im-container "$auswahl" || rc=$?
  case "$rc" in 0|1|2) return "$rc" ;; *) echo "INFRASTRUKTUR: docker run endete mit $rc"; return 2 ;; esac
}

bekannt() {  # $1 Dateiname der .txt
  printf '%s\n' "$PAARE" | awk -F'|' -v n="$1" '$3 == n {f=1} END{exit !f}'
}

mutiere() {  # $1 Name, $2 Zieldatei (relativ), $3 awk-Programm
  name="$1"; datei="$2"; prog="$3"
  rm -rf "$TMP/m"; mkdir -p "$TMP/m/backend" "$TMP/m/.github"
  cp "$ROOT"/backend/requirements*.in "$ROOT"/backend/requirements*.txt "$TMP/m/backend/"
  cp -r "$ROOT/.github/werkzeuge" "$TMP/m/.github/werkzeuge"
  awk "$prog" "$TMP/m/$datei" >"$TMP/m/neu" && mv "$TMP/m/neu" "$TMP/m/$datei"
  if cmp -s "$TMP/m/$datei" "$ROOT/$datei"; then echo "FEHLER: Mutant '$name' hat nichts verändert"; exit 64; fi
}

selbstprobe() {
  TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
  fail=0
  echo "── Kontrolle: echter Stand (alle fünf Paare) muss grün sein und fünf Paare zählen"
  if lauf "$ROOT" "" >"$TMP/k.log" 2>&1 && grep -q "^5 von 5 Paaren geprüft" "$TMP/k.log"; then
    echo "  ok (Exit 0, 5 von 5)"
  else echo "  FEHLER: Kontrolle nicht grün"; cat "$TMP/k.log"; fail=1; fi
  # Name ~ Zieldatei ~ awk-Programm ~ Auswahl ~ erwarteter ROT-Text ~ verbotener Text (Befehl lief)
  while IFS='~' read -r name datei prog auswahl erwartet verboten; do
    [ -n "$name" ] || continue
    mutiere "$name" "$datei" "$prog"
    rc=0; lauf "$TMP/m" "$auswahl" >"$TMP/l.log" 2>&1 || rc=$?
    if [ "$rc" -ne 1 ]; then echo "  FEHLER: '$name' ergab Exit $rc statt 1"; sed -n 1,30p "$TMP/l.log"; fail=1
    elif ! grep -q "$erwartet" "$TMP/l.log"; then echo "  FEHLER: '$name' rot, aber ohne '$erwartet'"; sed -n 1,30p "$TMP/l.log"; fail=1
    elif [ -n "$verboten" ] && grep -q "$verboten" "$TMP/l.log"; then echo "  FEHLER: '$name': der Kopfbefehl wurde ausgeführt ($verboten)"; fail=1
    else echo "  rot wie verlangt (Exit 1): $name — $(grep -m1 "$erwartet" "$TMP/l.log")"; fi
  done <<'MUTANTEN'
neues Paket nur in der .txt~backend/requirements.txt~{print} END{print "six==1.17.0 \\"; print "    --hash=sha256:0000000000000000000000000000000000000000000000000000000000000000"; print "    # via fastapi"}~requirements.txt~weicht von der Neuerzeugung ab~
Version eines transitiven Pakets (idna) mit alten Prüfsummen~backend/requirements.txt~/^idna==/{sub(/==[^ ]*/,"==3.4")} {print}~requirements.txt~Version und Prüfsummen passen nicht~
Version von packaging (auch in pip-tools.txt, installiert) mit falschen Prüfsummen~backend/requirements.txt~/^packaging==/{b=1; print; next} b && /--hash=/{sub(/sha256:[0-9a-f]+/,"sha256:0000000000000000000000000000000000000000000000000000000000000000"); print; next} {b=0} {print}~requirements.txt~Version und Prüfsummen passen nicht~
Extras nur in der .in~backend/requirements.in~/^uvicorn\[standard\]/{sub(/\[standard\]/,"")} {print}~requirements.txt~weicht von der Neuerzeugung ab~
Marker in der .in~backend/requirements.in~/^uvicorn\[standard\]/{$0=$0 "; python_version < \"3\""} {print}~requirements.txt~weicht von der Neuerzeugung ab~
Herkunftsvermerk aus der .txt entfernt~backend/requirements.txt~!d && /^    # via -r requirements.in$/{d=1; next} {print}~requirements.txt~weicht von der Neuerzeugung ab~
Kopf mit --output-file=/dev/null plus Paket nur in der .txt~backend/requirements.txt~/^#    pip-compile/{sub(/--output-file=requirements.txt/,"--output-file=/dev/null")} {print} END{print "six==1.17.0 \\"; print "    --hash=sha256:0000000000000000000000000000000000000000000000000000000000000000"; print "    # via fastapi"}~requirements.txt~weicht von der Neuerzeugung ab~
Kopf mit angehängtem Befehl (darf nicht laufen)~backend/requirements.txt~/^#    pip-compile/{$0=$0 "; echo PWNMARKER-$(id -u) >&2"} {print}~requirements.txt~weicht von der Neuerzeugung ab~PWNMARKER-[0-9]
Kopf mit --dry-run plus Paket nur in der .txt~backend/requirements.txt~/^#    pip-compile/{sub(/--strip-extras/,"--strip-extras --dry-run")} {print} END{print "six==1.17.0 \\"; print "    --hash=sha256:0000000000000000000000000000000000000000000000000000000000000000"; print "    # via fastapi"}~requirements.txt~weicht von der Neuerzeugung ab~
Paketname mit Connection ist Rot, nicht Infrastruktur~backend/requirements.in~{print} END{print "Connection-gibt-es-nicht==1.0"}~requirements.txt~pip-compile scheitert~
MUTANTEN
  # Aufruffehler: unbekanntes oder leeres Paar → 64, nie grün; PAAR in der Umgebung zählt nicht.
  for arg in "gibts-nicht.txt" ""; do
    rc=0; sh "$ROOT/scripts/sperrdateien-pruefen.sh" --paar "$arg" >"$TMP/a.log" 2>&1 || rc=$?
    if [ "$rc" -eq 64 ]; then echo "  Exit 64 wie verlangt: --paar '$arg'"; else echo "  FEHLER: --paar '$arg' ergab Exit $rc statt 64"; fail=1; fi
  done
  rc=0; PAAR=gibts-nicht.txt sh "$ROOT/scripts/sperrdateien-pruefen.sh" --paar requirements.txt >"$TMP/a.log" 2>&1 || rc=$?
  if [ "$rc" -eq 0 ] && grep -q "^1 von 1 Paaren geprüft" "$TMP/a.log"; then echo "  Umgebungsvariable PAAR wird ignoriert (1 von 1 geprüft, Exit 0)"
  else echo "  FEHLER: PAAR aus der Umgebung wirkte (Exit $rc)"; cat "$TMP/a.log"; fail=1; fi
  [ "$fail" -eq 0 ] || { echo "Selbstprobe ROT"; exit 1; }
  echo "Selbstprobe grün: Kontrolle grün, 10 Mutanten rot, Aufruffehler 64, Auswahl nur per Option"
}

QUELLE="$ROOT"; AUSWAHL=""; MODUS=pruefen; AUSWAHL_GESETZT=""; INNEN_ARG=""
while [ $# -gt 0 ]; do
  case "$1" in
    --im-container) MODUS=innen; shift; INNEN_ARG="${1:-}" ;;
    --selbstprobe) MODUS=selbst ;;
    --quelle) shift; [ $# -gt 0 ] || { echo "--quelle braucht ein Verzeichnis" >&2; exit 64; }; QUELLE="$(cd "$1" && pwd)" ;;
    --paar) shift; [ $# -gt 0 ] || { echo "--paar braucht einen Dateinamen" >&2; exit 64; }; AUSWAHL="$1"; AUSWAHL_GESETZT=1 ;;
    *) echo "unbekannte Option: $1" >&2; exit 64 ;;
  esac
  shift
done
case "$MODUS" in
  innen) innen "$INNEN_ARG" ;;
  selbst) selbstprobe ;;
  pruefen)
    if [ -n "$AUSWAHL_GESETZT" ] && { [ -z "$AUSWAHL" ] || ! bekannt "$AUSWAHL"; }; then
      echo "unbekanntes Paar: '$AUSWAHL' (erlaubt: $(printf '%s\n' "$PAARE" | awk -F'|' '{printf "%s ", $3}'))" >&2; exit 64
    fi
    command -v docker >/dev/null 2>&1 || { echo "INFRASTRUKTUR: docker fehlt"; exit 2; }
    rc=0; lauf "$QUELLE" "$AUSWAHL" || rc=$?
    [ "$rc" -ne 0 ] || echo "✓ Sperrdateien: Neuerzeugung byte-gleich, Prüfsummen stimmen"
    exit "$rc" ;;
esac
