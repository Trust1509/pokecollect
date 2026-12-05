#!/bin/sh
# Prüft, dass ci.yml den Geheimnis-Scan über die ganze Historie fährt (#115).
#
#   sh scripts/ci-geheimnisse-pruefen.sh <ci.yml>
#   sh scripts/ci-geheimnisse-pruefen.sh --selbstprobe <ci.yml>
#
# Exit 0 grün, 1 rot, 2 Aufruffehler. Gate P ruft beides.
#
# WARUM: Der Hook vor dem Push lässt sich mit --no-verify umgehen; ohne den Job
# prüft niemand die Historie, und die Selbstprobe des Scanners sähe das nicht.
# Gelesen wird der Block des Jobs `geheimnisse` (von seiner Kopfzeile bis zum
# nächsten Job). Verlangt, jeweils nicht auskommentiert und als GANZE Zeile
# (nichts davor, nichts danach — ein angehängtes `|| true` machte den Scan
# wirkungslos): `fetch-depth: 0`, der `git fetch` der Pull-Request-Refs und
# `run: sh scripts/geheimnis-scan.sh historie "$GITHUB_WORKSPACE"`. Verboten:
# jede `if:`-Zeile im Block, auch als `"if":` (ein `if: false` schaltete den Job
# still ab; Blind- und Gegenprüfer #115 hatten mit einem reinen grep über die
# ganze Datei drei Verstümmelungen grün gesehen, der Blindprüfer der
# Nacharbeit 1 drei weitere am Block).
#
# GRENZE: Die Prüfung liest Zeilen, kein YAML. Ein entfernter Trigger, ein
# YAML-Fehler, ein Schritt mit `continue-on-error` oder eine mehrzeilige
# `run: |`-Fassung derselben Befehle bleiben grün bzw. werden rot; ob der Job
# wirklich läuft, zeigt nur der CI-Lauf selbst.

set -u

pruefen() {  # $1 = Datei; Exit 0 grün, 1 rot
  awk '
    /^  geheimnisse:[ \t]*$/ { im = 1; job = 1; next }
    im && /^  [A-Za-z0-9_-]+:[ \t]*$/ { im = 0 }
    !im { next }
    /^[ \t]*#/ { next }
    /^[ \t]+(- )?["'\'']?if["'\'']?[ \t]*:/ { schalter = 1 }
    /^[ \t]+fetch-depth:[ \t]*0[ \t]*$/ { tiefe = 1 }
    /^[ \t]+(- )?run:[ \t]*git fetch --no-tags "https:\/\/github\.com\/\$\{GITHUB_REPOSITORY\}\.git" '\''\+refs\/pull\/\*\/head:refs\/remotes\/origin\/pull\/\*'\''[ \t]*$/ { pull = 1 }
    /^[ \t]+(- )?run:[ \t]*sh scripts\/geheimnis-scan\.sh historie "\$GITHUB_WORKSPACE"[ \t]*$/ { scan = 1 }
    END {
      if (!job)    print "FEHLER: ci.yml ohne Job geheimnisse"
      if (schalter) print "FEHLER: Job geheimnisse hat eine if:-Zeile"
      if (!tiefe)  print "FEHLER: Job geheimnisse ohne fetch-depth: 0"
      if (!pull)   print "FEHLER: Job geheimnisse holt keine refs/pull/"
      if (!scan)   print "FEHLER: Job geheimnisse ohne run: sh scripts/geheimnis-scan.sh historie"
      exit !(job && !schalter && tiefe && pull && scan)
    }' "$1"
}

if [ "${1:-}" = --selbstprobe ]; then
  CI=${2:?Aufruf: --selbstprobe <ci.yml>}
  [ -f "$CI" ] || { echo "Aufruffehler: $CI fehlt" >&2; exit 2; }
  T=$(mktemp -d "${TMPDIR:-/tmp}/ci-geheimnisse.XXXXXX") || exit 2
  trap 'rm -rf "$T"' EXIT
  pruefen "$CI" > /dev/null || { echo "Selbstprobe: das Original ist schon rot"; exit 1; }
  n=0
  # $1 = Fallname, $2 = sed-Ausdruck
  verstuemmelt() {
    sed -E "$2" "$CI" > "$T/ci.yml"
    if cmp -s "$CI" "$T/ci.yml"; then echo "Selbstprobe: Fall '$1' ändert nichts"; exit 1; fi
    if pruefen "$T/ci.yml" > /dev/null; then echo "Selbstprobe: Fall '$1' blieb grün"; exit 1; fi
    n=$((n + 1))
  }
  verstuemmelt "Job umbenannt"         's/^  geheimnisse:/  geheimnisse-alt:/'
  verstuemmelt "if: false am Job"      's/^  geheimnisse:.*/&\n    if: false/'
  verstuemmelt "if: am Schritt"        's/^([ \t]+)- name: Historie scannen/&\n\1  if: false/'
  verstuemmelt "Scan nur im Kommentar" 's/run: sh scripts\/geheimnis-scan\.sh historie/run: echo nix  # sh scripts\/geheimnis-scan.sh historie/'
  verstuemmelt "Scan auskommentiert"   's/^([ \t]+)run: sh scripts\/geheimnis-scan\.sh historie/\1# run: sh scripts\/geheimnis-scan.sh historie/'
  verstuemmelt "Pull-Refs gestrichen"  '/refs\/pull\//d'
  verstuemmelt "fetch-depth 1"         's/fetch-depth: 0/fetch-depth: 1/'
  verstuemmelt "Scan-Schritt gestrichen" '/run: sh scripts\/geheimnis-scan\.sh historie/d'
  verstuemmelt "Scan mit || true"      's/(run: sh scripts\/geheimnis-scan\.sh historie .*)$/\1 || true/'
  verstuemmelt "if in Anführungszeichen" 's/^  geheimnisse:.*/&\n    "if": false/'
  verstuemmelt "Pull-Ref nur ausgegeben" 's/run: git fetch --no-tags/run: echo git fetch --no-tags/'
  echo "ci-geheimnisse-pruefen Selbstprobe grün: $n Verstümmelungen erkannt"
  exit 0
fi

CI=${1:?Aufruf: sh scripts/ci-geheimnisse-pruefen.sh [--selbstprobe] <ci.yml>}
[ -f "$CI" ] || { echo "Aufruffehler: $CI fehlt" >&2; exit 2; }
pruefen "$CI" || exit 1
echo "ci.yml scannt die ganze Historie auf Geheimnisse"
