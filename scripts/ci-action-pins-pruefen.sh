#!/bin/sh
# Prüft, dass JEDE `uses:`-Zeile in JEDEM Workflow auf einen Commit gepinnt ist
# und die genaue Version im Kommentar trägt (#131).
#
#   sh scripts/ci-action-pins-pruefen.sh <workflow-verzeichnis>
#   sh scripts/ci-action-pins-pruefen.sh --selbstprobe <workflow-verzeichnis>
#
# Exit 0 grün, 1 rot, 2 Aufruffehler. Gate P ruft beides.
#
# WARUM: Ein Tag (`@v4`) lässt sich beim Action-Betreiber umhängen; nur ein
# 40-stelliger Commit ist fest. Der Kommentar `# vX.Y.Z` macht den Pin lesbar
# und ist die Form, in der Dependabot Pin UND Kommentar gemeinsam fortschreibt
# (`.github/dependabot.yml`). Ein Kommentar `# v7` sagt nicht, WELCHE Version
# geprüft wurde. `ci-geheimnisse-pruefen.sh` prüft nur actions/checkout in
# ci.yml; dieses Skript deckt ALLE Actions in ALLEN Workflows ab.
#
# WAS: Jede Zeile mit dem Schlüssel `uses` (Listenform `- uses:` und Schlüssel
# unter `- name:`; Groß-/Kleinschreibung des Schlüssels egal beim ERKENNEN)
# muss genau so aussehen:
#     uses: <besitzer>/<repo>[/pfad]@<40 Zeichen 0-9a-f>  # vX.Y.Z
# — Schlüssel klein geschrieben, vor dem `#` ein oder mehrere LEERZEICHEN (kein
# Tab), nach dem `#` genau ein Leerzeichen, dann `v` und drei Zahlen, nichts
# dahinter. `#v1.2.3`, `<Tab>#<Tab>v1.2.3` und `# v7` sind rot: Es ist die
# Form, die Dependabot fortschreibt, und `# v7` sagt nicht, WELCHE Version
# geprüft wurde.
# Geprüft wird jede Datei mit der Endung yml oder yaml in BELIEBIGER
# Schreibweise (`.YML`, `.Yaml`), auch Punktdateien, auch in Unterordnern —
# nicht nur das, was ein `*.yml`-Glob trifft. Kommentarzeilen zählen nicht.
#
# ROT statt ausgelassen (jede dieser Formen kann eine ungepinnte Action
# verstecken oder passt nicht auf die feste Form):
#  - lokale Actions (`uses: ./…`) und `docker://`: kein Commit-Pin möglich. Es
#    gibt heute keine; kommt eine dazu, muss dieses Skript bewusst mit ihr
#    geändert werden (Begründung dort, nicht eine stille Ausnahme).
#  - ein Schlüssel in Anführungszeichen (`"uses":`, `'uses':`), auch mitten in
#    einer Flow-Zeile (`- {name: a, "uses": …}`, JSON-Einzeiler), und jeder
#    doppelt gequotete Schlüssel mit Escape (`"\x75ses":`, `"\u0075ses":`)
#    irgendwo in der Zeile; ebenso die Flow-Schreibweise (`- {uses: …}`).
#  - die explizite Schlüsselform: jede Zeile, die mit optionalem `- ` und `?`
#    beginnt (`- ? uses` / `  : actions/checkout@v4`). In einem Workflow hat
#    ein expliziter Schlüssel keinen Grund; er versteckte den Wert in der
#    Folgezeile.
#  - ein Schlüssel `USES:` oder `Uses:` (kein Treffer der festen Form).
# Ein Verzeichnis ohne jede `uses:`-Zeile ist rot (dann prüft das Skript nichts).
#
# GRENZEN: Die Prüfung liest Zeilen, kein YAML. Ein `uses:` in einem
# Blockskalar (etwa in einem `run: |`) wird als Schlüssel gelesen und ist rot;
# mehrzeilige Flow-Schlüssel, YAML-Anker/Aliase und absichtliche Verschleierung
# jenseits der oben genannten Formen werden nicht erkannt. (Ein Wert in der
# Folgezeile nach einem alleinstehenden `uses:` ist dagegen ROT: die Zeile
# passt nicht auf die feste Form.) Ob der Pin zum
# angegebenen Tag gehört, prüft nichts hier (nur `gh api` am Action-Repo). Die
# Selbstprobe kopiert alle yml/yaml-Dateien des Verzeichnisses, braucht aber
# mindestens eine mit einer `uses:`-Zeile, deren Kommentar `# vX.Y.Z` trägt,
# für die Verstümmelungen per sed (sonst meldet sie „ändert nichts“ und ist rot).

set -u

dateiliste() {  # $1 = Verzeichnis; eine Datei je Zeile, sortiert
  find "$1" -type f \( -iname '*.yml' -o -iname '*.yaml' \) | sort
}

pruefen() {  # $1 = Verzeichnis; Exit 0 grün, 1 rot; Erfolgszeile nach stdout
  liste=$(dateiliste "$1") || { echo "FEHLER: find scheitert in $1"; return 1; }
  [ -n "$liste" ] || { echo "FEHLER: keine Workflow-Dateien gefunden"; return 1; }
  set --
  while IFS= read -r f; do set -- "$@" "$f"; done <<LISTE
$liste
LISTE
  awk '
    FNR == 1 { dateien++ }
    { z = $0; sub(/\r$/, "", z); sub(/[ \t]+$/, "", z) }
    z ~ /^[ \t]*#/ { next }
    z ~ /^[ \t]*(- +)*\?([ \t]|$)/ { print FILENAME ":" FNR ": FEHLER: expliziter Schlüssel (`?`) nicht erlaubt: " z; rot = 1; n++; next }
    z ~ /"[^"]*\\[^"]*"[ \t]*:/ { print FILENAME ":" FNR ": FEHLER: Schlüssel mit Escape in Anführungszeichen (irgendwo in der Zeile): " z; rot = 1; n++; next }
    tolower(z) ~ /(^|[^A-Za-z0-9_.\/-])["'\'']?uses["'\'']?[ \t]*:/ {
      n++
      ort = FILENAME ":" FNR ": "
      if (z !~ /^[ \t]*(- +)?uses:[ \t]+/) { print "FEHLER: " ort "uses nicht in der Form `uses: <ref>  # vX.Y.Z`: " z; rot = 1; next }
      rest = z; sub(/^[ \t]*(- +)?uses:[ \t]+/, "", rest)
      kom = ""
      if (match(rest, /[ \t]+#.*$/)) { kom = substr(rest, RSTART); rest = substr(rest, 1, RSTART - 1) }
      sub(/[ \t]+$/, "", rest)
      if (rest !~ /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.\/-]+@[^ \t]+$/) { print "FEHLER: " ort "keine Action mit @Commit (lokal, docker:// oder fremde Form): " rest; rot = 1; next }
      sha = rest; sub(/^.*@/, "", sha)
      if (sha !~ /^[0-9a-f]+$/ || length(sha) != 40) { print "FEHLER: " ort "nicht auf einen 40-stelligen Commit gepinnt: " rest; rot = 1; next }
      if (kom !~ /^ +# v[0-9]+\.[0-9]+\.[0-9]+$/) { print "FEHLER: " ort "Kommentar ist nicht genau `  # vX.Y.Z` (Leerzeichen, ein Leerzeichen nach #, drei Zahlen, sonst nichts): \"" kom "\""; rot = 1; next }
    }
    END {
      if (n == 0) { print "FEHLER: keine einzige uses:-Zeile gefunden — die Prüfung sähe nichts"; rot = 1 }
      if (!rot) print "Action-Pins gruen: " n " uses-Zeilen in " dateien " Workflow-Dateien, alle auf Commit gepinnt mit Versionskommentar vX.Y.Z"
      exit rot
    }' "$@"
}

if [ "${1:-}" = --selbstprobe ]; then
  WF=${2:?Aufruf: --selbstprobe <workflow-verzeichnis>}
  [ -d "$WF" ] || { echo "Aufruffehler: $WF fehlt" >&2; exit 2; }
  T=$(mktemp -d "${TMPDIR:-/tmp}/ci-action-pins.XXXXXX") || exit 2
  trap 'rm -rf "$T"' EXIT
  pruefen "$WF" > /dev/null || { echo "Selbstprobe: das Original ist schon rot"; exit 1; }
  n=0
  # Kopiert alle yml/yaml-Dateien (auch Punktdateien, beliebige Schreibweise),
  # Unterordner flach unter ihrem Pfad mit "__" statt "/".
  frisch() {
    rm -rf "$T/w"; mkdir "$T/w"
    dateiliste "$WF" | while IFS= read -r f; do
      rel=${f#"$WF"/}; cp "$f" "$T/w/$(printf '%s' "$rel" | sed 's|/|__|g')"
    done
  }
  inhalt() { dateiliste "$1" | while IFS= read -r f; do cat "$f"; done | cksum; }
  # $1 = Fallname, $2 = sed-Ausdruck, angewandt auf alle Dateien (muss etwas ändern)
  verstuemmelt() {
    frisch
    dateiliste "$T/w" | while IFS= read -r f; do sed -E "$2" "$f" > "$f.neu" && mv "$f.neu" "$f"; done
    if [ "$(inhalt "$WF")" = "$(inhalt "$T/w")" ]; then echo "Selbstprobe: Fall '$1' ändert nichts"; exit 1; fi
    if pruefen "$T/w" > /dev/null; then echo "Selbstprobe: Fall '$1' blieb grün"; exit 1; fi
    n=$((n + 1))
  }
  # $1 = Fallname, $2 = Inhalt einer zusätzlichen Datei, $3 = Dateiname
  zusatz() {
    frisch
    mkdir -p "$(dirname "$T/w/$3")"
    printf '%s\n' "$2" > "$T/w/$3"
    if pruefen "$T/w" > /dev/null; then echo "Selbstprobe: Fall '$1' blieb grün"; exit 1; fi
    n=$((n + 1))
  }
  # Gegenprobe: eine zusätzliche, korrekte Datei bleibt grün (sonst wäre alles rot).
  frisch
  printf '%s\n' 'jobs:' '  x:' '    steps:' \
    '      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1' \
    '      - name: Schlüsselform' \
    '        uses: org/repo/.github/workflows/a.yml@3d3c42e5aac5ba805825da76410c181273ba90b1  # v10.20.30' \
    '      # uses: actions/checkout@v1' > "$T/w/gut.yml"
  pruefen "$T/w" > /dev/null || { echo "Selbstprobe: korrekte Zusatzdatei wurde rot"; exit 1; }
  frisch
  dateiliste "$T/w" | while IFS= read -r f; do sed 's/$/\r/' "$f" > "$f.neu" && mv "$f.neu" "$f"; done
  pruefen "$T/w" > /dev/null || { echo "Selbstprobe: Windows-Zeilenenden wurden rot"; exit 1; }

  verstuemmelt "Tag statt Commit"        '0,/@[0-9a-f]{40}/s//@v4/'
  verstuemmelt "alle Pins auf Tag"       's/@[0-9a-f]{40}/@v4/'
  verstuemmelt "kurzer Commit"           '0,/@[0-9a-f]{40}/s//@3d3c42e/'
  verstuemmelt "Commit mit 39 Zeichen"   '0,/@[0-9a-f]{40}/s//@3d3c42e5aac5ba805825da76410c181273ba90b/'
  verstuemmelt "Commit mit 41 Zeichen"   '0,/@[0-9a-f]{40}/s//&0/'
  verstuemmelt "Commit in Großbuchstaben" '0,/@[0-9a-f]{40}/s//@3D3C42E5AAC5BA805825DA76410C181273BA90B1/'
  verstuemmelt "Kommentar fehlt"         '0,/  # v[0-9.]+$/s///'
  verstuemmelt "Kommentar nur # v7"      '0,/# v[0-9]+\.[0-9]+\.[0-9]+$/s//# v7/'
  verstuemmelt "Kommentar mit zwei Zahlen" '0,/# v[0-9]+\.[0-9]+\.[0-9]+$/s//# v7.0/'
  verstuemmelt "Kommentar ohne v"        '0,/# v[0-9]+\.[0-9]+\.[0-9]+$/s//# 7.0.1/'
  verstuemmelt "Kommentar mit Zusatz"    '0,/# v[0-9]+\.[0-9]+\.[0-9]+$/s/(# v[0-9.]+)$/\1 latest/'
  verstuemmelt "Kommentar nur das Zeichen #" '0,/# v[0-9]+\.[0-9]+\.[0-9]+$/s//#/'
  verstuemmelt "alle Kommentare # v7"    's/# v[0-9]+\.[0-9]+\.[0-9]+$/# v7/'
  verstuemmelt "Kommentar ohne Leerzeichen vor #" '0,/  # v[0-9]+\.[0-9]+\.[0-9]+$/s//# v7.0.1/'
  verstuemmelt "lokale Action"           '0,/uses: actions\/[a-z-]+@[0-9a-f]{40}  # v[0-9.]+/s//uses: .\/aktion/'
  verstuemmelt "docker-Action"           '0,/uses: actions\/[a-z-]+@[0-9a-f]{40}  # v[0-9.]+/s//uses: docker:\/\/alpine:3.20/'
  verstuemmelt "uses in Anführungszeichen" '0,/uses:/s//"uses":/'
  verstuemmelt "uses als Flow-Mapping"   '0,/- uses: (actions\/[a-z-]+@[0-9a-f]{40}  # v[0-9.]+)/s//- {uses: \1}/'
  verstuemmelt "Leerzeichen im Wert"     '0,/uses: actions\//s//uses: actions \//'
  zusatz "zweite Datei ungepinnt (Listenform)" 'jobs:
  x:
    steps:
      - uses: actions/checkout@v4' zweite.yml
  zusatz "zweite Datei ungepinnt (Schlüssel unter name)" 'jobs:
  x:
    steps:
      - name: weg
        uses: actions/setup-node@v4  # v4.0.0' zweite.yml
  zusatz "zweite Datei .yaml ungepinnt" 'jobs:
  x:
    steps:
      - uses: actions/checkout@v4' zweite.yaml
  zusatz "zweite Datei mit Zweig als Ref" 'jobs:
  x:
    steps:
      - uses: actions/checkout@main  # v4.0.0' zweite.yml
  zusatz "zweite Datei: Pin ohne Kommentar" 'jobs:
  x:
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1' zweite.yml
  # Nacharbeit 1 (Panel #131): Formen, die vorher grün blieben.
  verstuemmelt "Kommentar #v1.2.3 ohne Leerzeichen" '0,/  # v[0-9]+\.[0-9]+\.[0-9]+$/s//  #v7.0.1/'
  verstuemmelt "Kommentar mit Tabs um #" '0,/  # v[0-9]+\.[0-9]+\.[0-9]+$/s//\t#\tv7.0.1/'
  verstuemmelt "Kommentar mit Tab vor #" '0,/  # v[0-9]+\.[0-9]+\.[0-9]+$/s//\t# v7.0.1/'
  verstuemmelt "Kommentar mit zwei Leerzeichen nach #" '0,/  # v[0-9]+\.[0-9]+\.[0-9]+$/s//  #  v7.0.1/'
  verstuemmelt "Schlüssel USES"          '0,/uses:/s//USES:/'
  verstuemmelt "Schlüssel Uses"          '0,/uses:/s//Uses:/'
  verstuemmelt "Schlüssel mit Escape"    '0,/uses:/s//"\\x75ses":/'
  verstuemmelt "Schlüssel in einfachen Anführungszeichen" "0,/uses:/s//'uses':/"
  verstuemmelt "expliziter Schlüssel"    '0,/uses: (actions\/[a-z-]+@[0-9a-f]{40}  # v[0-9.]+)/s//? uses\n    : \1/'
  verstuemmelt "expliziter Schlüssel in Listenform" '0,/- uses: (actions\/[a-z-]+@[0-9a-f]{40}  # v[0-9.]+)/s//- ? uses\n        : \1/'
  zusatz "Datei .YML ungepinnt" 'jobs:
  x:
    steps:
      - uses: actions/checkout@v4' gross.YML
  zusatz "Datei .Yaml ungepinnt" 'jobs:
  x:
    steps:
      - uses: actions/checkout@v4' gemischt.Yaml
  zusatz "Punktdatei ungepinnt" 'jobs:
  x:
    steps:
      - uses: actions/checkout@v4' .versteckt.yml
  zusatz "Datei im Unterordner ungepinnt" 'jobs:
  x:
    steps:
      - uses: actions/checkout@v4' sub/tief.yml
  zusatz "explizite Form in zweiter Datei" 'jobs:
  x:
    steps:
      - ? uses
        : actions/checkout@v4' zweite.yml
  # Nacharbeit 2 (Panel #131): Schlüssel in Flow-Form und JSON.
  zusatz "Flow: Escape-Schlüssel" 'jobs:
  x:
    steps:
      - {"\x75ses": actions/checkout@v4}' flow1.yml
  zusatz "Flow: gequoteter Schlüssel hinter anderem Eintrag" 'jobs:
  x:
    steps:
      - {name: a, "uses": actions/checkout@v4}' flow2.yml
  zusatz "JSON-Einzeiler mit uses" '{"jobs": {"x": {"steps": [{"uses": "actions/checkout@v4"}]}}}' json1.yml
  zusatz "JSON-Einzeiler mit Escape-Schlüssel" '{"jobs": {"x": {"steps": [{"\u0075ses": "actions/checkout@v4"}]}}}' json2.yml
  # Gegenprobe: korrekt gepinnte Punkt-/Großschreibungs-/Unterordner-Dateien bleiben grün.
  frisch
  mkdir -p "$T/w/sub"
  printf '%s\n' 'steps:' '  - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1' > "$T/w/.punkt.YML"
  cp "$T/w/.punkt.YML" "$T/w/sub/tief.yaml"
  pruefen "$T/w" > /dev/null || { echo "Selbstprobe: korrekte Punkt-/Unterordner-Dateien wurden rot"; exit 1; }
  # Blind: ein Verzeichnis ohne jede uses:-Zeile darf nicht grün sein.
  rm -rf "$T/w"; mkdir "$T/w"; printf 'name: x\njobs: {}\n' > "$T/w/leer.yml"
  if pruefen "$T/w" > /dev/null; then echo "Selbstprobe: Verzeichnis ohne uses blieb grün"; exit 1; fi
  n=$((n + 1))
  rm -rf "$T/w"; mkdir "$T/w"
  if pruefen "$T/w" > /dev/null; then echo "Selbstprobe: leeres Verzeichnis blieb grün"; exit 1; fi
  n=$((n + 1))
  echo "ci-action-pins Selbstprobe grün: $n Verstümmelungen erkannt"
  exit 0
fi

WF=${1:?Aufruf: sh scripts/ci-action-pins-pruefen.sh [--selbstprobe] <workflow-verzeichnis>}
[ -d "$WF" ] || { echo "Aufruffehler: $WF fehlt" >&2; exit 2; }
pruefen "$WF" || exit 1
