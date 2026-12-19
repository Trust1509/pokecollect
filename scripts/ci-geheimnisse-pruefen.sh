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
#
# WAS: Der Block des Jobs `geheimnisse` (von seiner Kopfzeile bis zum nächsten
# Job) muss WÖRTLICH dem Block unten in pruefen() entsprechen — Zeile für Zeile,
# in dieser Reihenfolge; Kommentare und Leerraum am Zeilenende zählen nicht.
# Weder eine Liste verbotener Zeilen noch eine Liste erlaubter Schlüssel hielt
# (#115 und #148): Nach `if:`, `|| true`, `"if":` und `shell:` fand der
# Gegenprüfer #148 gegen die Positivliste einen Blockskalar (`name: |`, dessen
# Inhaltszeile wie `run: sh …` aussah) und die vertauschte Reihenfolge (Scan vor
# dem Abruf der Refs) — beide grün bei wirkungslosem Scan. Gegen den Wortlaut
# gibt es nichts mehr aufzuzählen. Dazu:
#   - genau EIN Job namens geheimnisse (ein zweiter gleichen Namens ersetzte
#     nach YAML den ersten; Gegenprüfer #148);
#   - actions/checkout überall auf denselben Commit gepinnt — ein Update der
#     Pins (Dependabot) trifft alle Jobs gleich und bleibt grün, ein
#     abweichender Commit im Job fällt auf;
#   - oberste Ebene nur name, permissions, concurrency, on, jobs (ein env: oder
#     defaults: dort gälte für jeden Job);
#   - der `on`-Block als POSITIVLISTE (#149): genau `push:` (einmal, mit
#     `branches: [main]` einmal und höchstens einem `paths-ignore:` mit den
#     zwei heutigen Mustern) und `workflow_dispatch:` (einmal); jede andere
#     Zeile — andere Trigger, andere Schlüssel, andere Schreibweisen — ist rot
#     (ohne diese Trigger liefe der Job nie; Fremdprüfer #148);
#   - Job-Schlüssel: jeder, der `geheimnisse` enthält oder mit ?, ! oder einem
#     Anführungszeichen beginnt, ist rot, außer dem einen `  geheimnisse:`.
# Wer den Job ändern will, ändert ihn hier mit — das ist gewollt.
#
# GRENZE: Die Prüfung liest Zeilen, kein YAML. Ein YAML-Fehler an anderer Stelle,
# ein Anker/Alias außerhalb des Blocks oder ein paths-ignore, der einen Lauf
# auslässt, bleiben grün; ob der Job wirklich läuft, zeigt nur der CI-Lauf.

set -u

pruefen() {  # $1 = Datei; Exit 0 grün, 1 rot
  # -v, nicht als Zuweisung hinter dem Programm: Die gälte erst NACH BEGIN.
  awk -v FETCH="git fetch --no-tags \"https://github.com/\${GITHUB_REPOSITORY}.git\" '+refs/*:refs/remotes/alle/*'" \
      -v SCAN='sh scripts/geheimnis-scan.sh historie "$GITHUB_WORKSPACE"' '
    BEGIN {
      n = split("", e)
      e[++n] = "  geheimnisse:"
      e[++n] = "    name: Geheimnisse (gitleaks, ganze Historie)"
      e[++n] = "    runs-on: ubuntu-latest"
      e[++n] = "    timeout-minutes: 15"
      e[++n] = "    steps:"
      e[++n] = "      - uses: actions/checkout@SHA"
      e[++n] = "        with:"
      e[++n] = "          fetch-depth: 0"
      e[++n] = "          persist-credentials: false"
      e[++n] = "      - name: Alle Refs des Servers holen"
      e[++n] = "        run: " FETCH
      e[++n] = "      - name: Historie scannen"
      e[++n] = "        run: " SCAN
    }
    # Kommentar am Zeilenende und Leerraum am Ende zählen nicht.
    { z = $0; sub(/[ \t]+#.*$/, "", z); sub(/[ \t]+$/, "", z) }
    # Jede checkout-Zeile der Datei: derselbe Commit überall (ein Update der
    # Pins trifft alle Jobs gleich; ein abweichender Commit — etwa aus einem
    # Fork — fällt auf).
    z ~ /uses:[ \t]*actions\/checkout@/ {
      s = z; sub(/.*actions\/checkout@/, "", s)
      if (s !~ /^[0-9a-f]+$/ || length(s) != 40) { print "FEHLER: actions/checkout nicht auf einen Commit gepinnt: " s; rot = 1 }
      else if (sha == "") sha = s
      else if (s != sha) { print "FEHLER: actions/checkout auf verschiedene Commits gepinnt"; rot = 1 }
    }
    # Oberste Ebene: nur bekannte Schlüssel (ein env: oder defaults: dort gälte
    # für jeden Job); Trigger push auf main und workflow_dispatch verlangt.
    /^[^ \t#]/ {
      k = z; sub(/:.*/, "", k); oben = k; if (k == "on") onn++
      if (k !~ /^(name|permissions|concurrency|on|jobs)$/) { print "FEHLER: oberste Ebene: Schlüssel " k " nicht erlaubt"; rot = 1 }
    }
    # Der `on`-Block als POSITIVLISTE (#149, NA1): Eine Negativliste („paths: ist
    # rot“) ließ `"paths":`, `paths` mit Anführungszeichen (auch mit Leerzeichen vor dem Doppelpunkt), `? paths`, einen zweiten `push:`, ein
    # doppeltes `branches` und `branches-ignore` durch. Erlaubt ist genau, was
    # ci.yml heute trägt:
    #   on:                      (die Zeile selbst, ohne Flow-Mapping dahinter)
    #     push:                  genau einmal
    #       branches: [main]     genau einmal
    #       paths-ignore:        höchstens einmal, mit genau diesen Mustern
    #         die zwei Muster *.md und .github/**/*.md als Listeneinträge
    #     workflow_dispatch:     genau einmal
    # Jede andere Zeile im `on`-Block — andere Trigger, andere Schlüssel unter
    # push, jede andere Schreibweise — ist rot.
    oben == "on" && z != "" && z != "on:" {
      if (z ~ /^  [^ \t]/) {
        trig = z
        if (z == "  push:") pushn++
        else if (z == "  workflow_dispatch:") dispn++
        else { print "FEHLER: Trigger nicht erlaubt: " z; rot = 1 }
      } else if (trig == "  push:" && z ~ /^    [^ \t]/) {
        if (z == "    branches: [main]") brn++
        else if (z == "    paths-ignore:") pin++
        else { print "FEHLER: Schlüssel unter push nicht erlaubt: " z; rot = 1 }
      } else if (trig == "  push:" && pin && (z == "      - '"'"'*.md'"'"'" || z == "      - '"'"'.github/**/*.md'"'"'")) {
        pmust++
      } else { print "FEHLER: Zeile im on-Block nicht erlaubt: " z; rot = 1 }
    }
    oben == "on" && /^[^ \t#]/ && z != "on:" { print "FEHLER: on: mit Inhalt in derselben Zeile (Flow-Mapping): " z; rot = 1 }
    # Job-Schlüssel (#149): Jeder Schlüssel, der geheimnisse enthält oder mit ?,
    # ! oder einem Anführungszeichen beginnt, ist rot — außer genau dem einen
    # `  geheimnisse:`. YAML kennt für denselben Schlüssel viele Schreibweisen
    # (`? geheimnisse`, `!!str geheimnisse:`); ein zweiter Job gleichen Namens
    # ersetzte den geprüften.
    oben == "jobs" && z ~ /^  [^ \t]/ && z != "  geheimnisse:" && (tolower(z) ~ /geheimnisse/ || z ~ /^  [?!"'\'']/) {
      print "FEHLER: Job-Schlüssel nicht erlaubt: " z; rot = 1
    }
    # Der Block des Jobs: von seiner Kopfzeile bis zum nächsten Job.
    oben == "jobs" && z ~ /^  [^ \t]/ { im = (z ~ /^  ["'\'']?geheimnisse["'\'']?[ \t]*:/); if (im) jobs++ }
    im && z != "" {
      if (z ~ /^      - uses: actions\/checkout@/) { s = z; sub(/actions\/checkout@.*/, "actions/checkout@SHA", s); z = s }
      i++
      if (i > n) { print "FEHLER: Job geheimnisse: Zeile zu viel: " z; rot = 1 }
      else if (z != e[i]) { print "FEHLER: Job geheimnisse, Zeile " i ": erwartet „" e[i] "“, gefunden „" z "“"; rot = 1 }
    }
    END {
      if (jobs != 1) { print "FEHLER: " jobs + 0 " Jobs namens geheimnisse (verlangt: genau einer)"; rot = 1 }
      if (jobs == 1 && i < n) { print "FEHLER: Job geheimnisse endet nach Zeile " i " von " n; rot = 1 }
      if (pushn != 1 || brn != 1) { print "FEHLER: Trigger push auf main fehlt oder kommt mehrfach vor (push " pushn + 0 "x, branches " brn + 0 "x)"; rot = 1 }
      if (pin > 1) { print "FEHLER: paths-ignore mehrfach unter push"; rot = 1 }
      if (onn != 1) { print "FEHLER: " onn + 0 " oberste on:-Blöcke (verlangt: genau einer)"; rot = 1 }
      if (dispn != 1) { print "FEHLER: Trigger workflow_dispatch fehlt oder kommt mehrfach vor"; rot = 1 }
      exit rot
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
  verstuemmelt "Refs-Abruf gestrichen" '/refs\/remotes\/alle/d'
  verstuemmelt "fetch-depth 1"         's/fetch-depth: 0/fetch-depth: 1/'
  verstuemmelt "Scan-Schritt gestrichen" '/run: sh scripts\/geheimnis-scan\.sh historie/d'
  verstuemmelt "Scan mit || true"      's/(run: sh scripts\/geheimnis-scan\.sh historie .*)$/\1 || true/'
  verstuemmelt "if in Anführungszeichen" 's/^  geheimnisse:.*/&\n    "if": false/'
  verstuemmelt "Pull-Ref nur ausgegeben" 's/run: git fetch --no-tags/run: echo git fetch --no-tags/'
  verstuemmelt "shell: am Scan-Schritt" 's/^([ \t]+)run: sh scripts\/geheimnis-scan\.sh historie.*/&\n\1shell: bash -c "true" {0}/'
  verstuemmelt "continue-on-error"     's/^([ \t]+)- name: Historie scannen/&\n\1  continue-on-error: true/'
  verstuemmelt "env: am Job"           's/^  geheimnisse:.*/&\n    env:\n      TMPDIR: \/nirgends/'
  verstuemmelt "zusätzlicher Schritt"  's/^([ \t]+)- name: Historie scannen/\1- name: weg\n\1  run: rm -rf .git\n&/'
  verstuemmelt "fremde Action"         's/uses: actions\/checkout@[0-9a-f]+/uses: fremd\/checkout@v1/'
  verstuemmelt "with: ref"             's/^([ \t]+)fetch-depth: 0/&\n\1ref: alt/'
  verstuemmelt "nur Pull-Refs geholt"  's/refs\/\*:refs\/remotes\/alle\/\*/refs\/pull\/*\/head:refs\/remotes\/origin\/pull\/*/'
  verstuemmelt "env: oberste Ebene"    's/^jobs:/env:\n  GIT_CONFIG_GLOBAL: \/nirgends\n&/'
  verstuemmelt "Blockskalar im Namen"  '/- name: Historie scannen/,+1d; s/^    name: Geheimnisse.*/    name: |\n      run: sh scripts\/geheimnis-scan.sh historie "$GITHUB_WORKSPACE"/'
  verstuemmelt "Scan vor dem Abruf"    '/- name: Alle Refs des Servers holen/{N;h;d}; /run: sh scripts\/geheimnis-scan\.sh historie/G'
  verstuemmelt "zweiter Job gleichen Namens" 's/^  web:/  geheimnisse:\n    runs-on: ubuntu-latest\n&/'
  verstuemmelt "anderer Commit im Job" '/^  geheimnisse:/,/^  web:/s/checkout@[0-9a-f]+/checkout@aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/'
  verstuemmelt "push-Trigger entfernt" 's/^  push:$/  pull_request:/'
  verstuemmelt "workflow_dispatch entfernt" '/^  workflow_dispatch:/d'
  verstuemmelt "zweiter checkout vor dem Scan" 's/^(      )- name: Historie scannen/\1- uses: actions\/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n&/'
  verstuemmelt "Job-Schlüssel mit ?"       's/^  web:/  ? geheimnisse\n    runs-on: ubuntu-latest\n&/'
  verstuemmelt "Job-Schlüssel mit !!str"   's/^  web:/  !!str geheimnisse:\n    runs-on: ubuntu-latest\n&/'
  verstuemmelt "Job-Schlüssel in Anführungszeichen" 's/^  web:/  "geheimnisse-x":\n    runs-on: ubuntu-latest\n&/'
  verstuemmelt "branches main nur unter pull_request" 's/^    branches: \[main\]/    branches: [dev]/; s/^  workflow_dispatch:/  pull_request:\n    branches: [main]\n&/'
  verstuemmelt "paths unter push"          's/^    paths-ignore:/    paths:/'
  verstuemmelt "paths in Anführungszeichen unter push" 's/^    branches: \[main\]/&\n    "paths": [x]/'
  verstuemmelt "paths mit Leerzeichen vor dem Doppelpunkt" "s/^    branches: \\[main\\]/&\\n    'paths' : [x]/"
  verstuemmelt "paths als ? -Schlüssel unter push" 's/^    branches: \[main\]/&\n    ? paths\n    : [x]/'
  verstuemmelt "zweiter push-Trigger"      's/^  workflow_dispatch:/  push:\n    branches: [dev]\n&/'
  verstuemmelt "branches doppelt"          's/^    branches: \[main\]/&\n    branches: [dev]/'
  verstuemmelt "branches-ignore neben branches" 's/^    branches: \[main\]/&\n    branches-ignore: [dev]/'
  verstuemmelt "tags unter push"           's/^    branches: \[main\]/&\n    tags: [x]/'
  verstuemmelt "fremdes Muster in paths-ignore" "s/^      - '\\*\\.md'/&\\n      - 'src\\/**'/"
  verstuemmelt "on als Flow-Mapping"       's/^on:$/on: {push: {branches: [main]}, workflow_dispatch: {}}/'
  verstuemmelt "pull_request-Trigger"      's/^  workflow_dispatch:/  pull_request:\n&/'
  verstuemmelt "zweiter oberster on-Block"  's/^jobs:/on:\n  workflow_dispatch:\n&/'
  verstuemmelt "Job-Schlüssel in Großschreibung" 's/^  web:/  Geheimnisse:\n    runs-on: ubuntu-latest\n&/'
  echo "ci-geheimnisse-pruefen Selbstprobe grün: $n Verstümmelungen erkannt"
  exit 0
fi

CI=${1:?Aufruf: sh scripts/ci-geheimnisse-pruefen.sh [--selbstprobe] <ci.yml>}
[ -f "$CI" ] || { echo "Aufruffehler: $CI fehlt" >&2; exit 2; }
pruefen "$CI" || exit 1
echo "ci.yml scannt die ganze Historie auf Geheimnisse"
