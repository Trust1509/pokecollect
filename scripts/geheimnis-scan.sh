#!/bin/sh
# Eigener Geheimnis-Scanner (#115): gitleaks im Container, immer --redact.
#
#   sh scripts/geheimnis-scan.sh bereich <git-log-argumente …>
#       scannt die HINZUGEFÜGTEN Zeilen und die Nachrichten der genannten
#       Commits (und annotierten Tags) im Repo des aktuellen Verzeichnisses.
#       Der Hook .githooks/pre-push ruft so, mit `--stdin`: Die Ausschlüsse
#       (`^<sha>`, einer je Zeile) kommen dann über die Standardeingabe — als
#       Argumente sprengten sie ab etwa 750 Refs die Befehlszeile (Blindprüfer
#       #115, Nacharbeit 1, gemessen).
#   sh scripts/geheimnis-scan.sh historie [<repo-wurzel>]
#       scannt die ganze Historie aller Refs samt Commit- und Tag-Nachrichten
#       (CI-Job „Geheimnisse“).
#
# Exit 0: kein Fund. Exit 1: Fund (Regel und Fundstelle stehen in der
# Ausgabe, der Wert nie). Exit 2: Aufruf- oder Werkzeugfehler — Docker nicht
# erreichbar, git scheitert, gitleaks bricht ab, Konfiguration fehlt oder hat
# keine Standardregeln, ein Tag zeigt (auch über andere Tags) auf etwas anderes
# als einen Commit. Der Hook lehnt bei 1 UND 2 ab: Ein Scanner, der nicht lief,
# ist kein grüner Scanner.
#
# EIN Weg für beide Modi: git baut auf dem Host einen Patch aus Nachrichten und
# hinzugefügten Zeilen, gitleaks liest ihn über die Standardeingabe. Bis
# Nacharbeit 1 las gitleaks die Historie selbst (Modus git); das hatte drei
# Fehlerorte, die es so nicht mehr gibt (Blindprüfer #115, Nacharbeit 1):
#   - Die Standardkonfiguration nimmt Pfade aus (Bilder, PDF, Sperrdateien wie
#     package-lock.json, Dateien namens *gitleaks.toml) — der gepushte Inhalt
#     bestimmte über seinen Dateinamen selbst, was geprüft wird. Über die
#     Standardeingabe hat keine Zeile einen Pfad, die Ausnahmen greifen nie.
#   - git im Container scheiterte still (ERR-Zeile, Exit 0, „0 commits
#     scanned“); dafür brauchte es Wachen. Jetzt läuft git auf dem Host, sein
#     Exit-Code zählt.
#   - Nachrichten liefen über einen zweiten, getrennten Weg.
#
# Ein Ort für Abbild, Konfiguration und Schalter: Hook, CI und Selbstprobe
# rufen nur dieses Skript. Das Abbild ist auf den Digest gepinnt; ein Wechsel
# der Version ist ein eigener Schnitt, denn neue Regeln sind neue Funde.
#
# Ausnahmen gibt es nur in .gitleaks.toml: Ein `gitleaks:allow` in der Zeile
# zählt nicht (--ignore-gitleaks-allow), eine .gitleaksignore wird nicht
# gelesen (--gitleaks-ignore-path auf einen Pfad, den es im Container nicht
# gibt; der Container sieht ohnehin nur Konfiguration und Patch). Ohne die
# beiden Schalter könnte jede gepushte Zeile sich selbst freistellen
# (Gegenprüfer #115).
#
# Gleiche git-Optionen in beiden Modi (GIT_LOG unten):
#   --text: sonst übergeht git jede Datei, die .gitattributes als binär erklärt
#     (Blind- und Gegenprüfer #115, gemessen);
#   --diff-merges=first-parent: ein Merge-Commit zeigt den ganzen Unterschied
#     zum ersten Elternteil, also auch die Zeilen seiner Konfliktauflösung
#     (ohne zeigt `git log -p` für Merges nichts; Fremdprüfer #115);
#   GIT_NO_REPLACE_OBJECTS: ein lokaler refs/replace/* verdeckte sonst den
#     Commit, der wirklich hinausgeht (Blindprüfer #115, Nacharbeit 1).
#
# GRENZEN: Was die Regeln nicht kennen, findet der Scan nicht (Grenzen in
# .gitleaks.toml). Wer ein Geheimnis LÖSCHT, wird nicht gemeldet — gescannt
# werden nur hinzugefügte Zeilen. Patch und Nachrichten liegen während des
# Laufs ungeschwärzt in einem Wegwerf-Ordner unter $TMPDIR; ein harter Abbruch
# (kill -9, Absturz) lässt ihn liegen.

set -u
BILD="zricethezav/gitleaks:v8.30.1@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f"
SCHALTER="--redact --exit-code 3 --no-banner --ignore-gitleaks-allow --gitleaks-ignore-path /kein-ignore"
GIT_NO_REPLACE_OBJECTS=1
export GIT_NO_REPLACE_OBJECTS

HIER=$(cd "$(dirname "$0")/.." && pwd)

host_path() {
  if command -v cygpath >/dev/null 2>&1; then cygpath -w "$1"; else printf '%s' "$1"; fi
}

fehler() { echo "Geheimnis-Scan: Werkzeugfehler — $1" >&2; exit 2; }

# Die Standardeingabe gehört im Modus bereich git log (--stdin) — nichts davor
# darf sie lesen.
docker info >/dev/null 2>&1 < /dev/null || fehler "Docker ist nicht erreichbar. Ohne Scan kein Push; bewusst ohne Scan nur mit --no-verify, dann prüft erst die CI."

# Eine Konfiguration ohne Standardregeln (leer, nur ein Titel) liefe mit null
# Regeln und meldete „kein Fund“ (Blindprüfer #115, gemessen).
konfiguration_pruefen() {
  [ -f "$1" ] || fehler "$1 fehlt"
  grep -qx 'useDefault = true' "$1" < /dev/null
  case $? in
    0) ;;
    1) fehler "$1 ohne 'useDefault = true' — ohne Standardregeln prüft der Scan fast nichts" ;;
    *) fehler "grep auf $1 scheiterte" ;;
  esac
}

# Nachrichten als „hinzugefügte Zeilen“ eines Pseudo-Diffs. Die Marke ist je
# Lauf zufällig — eine feste könnte eine Nachricht selbst enthalten und damit
# ihren Rest der Prüfung entziehen.
MARKE="@@nachricht-$(head -c 8 /dev/urandom | od -An -tx1 | tr -d ' \n')@@"
NACHRICHT_AWK='
  $0 == m " ENDE" { innen = 0; next }
  index($0, m " ") == 1 { split($0, f, " "); print "commit " f[2]; print "+++ b/(" art ")"; innen = 1; next }
  innen { print "+" $0; next }
'

# patch_bauen <ziel> <git-log-argumente …>: Nachrichten, Dateiköpfe und
# hinzugefügte Zeilen. -U0: nur geänderte Zeilen; --no-ext-diff/--no-textconv:
# kein fremdes Diff-Programm. Exit-Code von git NICHT durch eine Pipe
# (lehren.md). Entfernte Zeilen und Kontext fallen weg.
#
# Die Ausgabe darf nicht von der Konfiguration des Nutzers abhängen (#148,
# Blindprüfer #115, Nacharbeit 2, gemessen): log.showRoot=false unterdrückte den
# Diff des Wurzel-Commits — beim ersten Push einer neuen Historie oder eines
# verwaisten Zweigs blieben dessen Zeilen ungeprüft; diff.noprefix bzw.
# diff.mnemonicPrefix verschöben den Dateinamen in der Fundmeldung;
# diff.relative beschränkte den Diff auf das aktuelle Unterverzeichnis;
# i18n.logOutputEncoding=UTF-16 kodierte die Marken um, und alle
# Commit-Nachrichten fielen aus dem Patch (Gegenprüfer #148, gemessen) — daher
# --encoding=UTF-8.
patch_bauen() {
  ziel=$1; shift
  git -c core.quotePath=false -c log.showRoot=true log -p --diff-merges=first-parent --text -U0 --no-color \
      --no-ext-diff --no-textconv --no-relative --src-prefix=a/ --dst-prefix=b/ --encoding=UTF-8 \
      --format="$MARKE %H%n%B%n$MARKE ENDE" "$@" > "$T/log.txt" \
    || fehler "git log scheiterte"
  awk -v m="$MARKE" -v art="Commit-Nachricht" "$NACHRICHT_AWK"'
    /^\+\+\+ / { print; next }
    /^\+/ { print }' "$T/log.txt" > "$ziel" || fehler "awk scheiterte"
}

# tag_kette <ziel> <sha eines Tag-Objekts>: hängt die Nachricht dieses Tags und
# jedes Tags an, auf den er zeigt — bis zum Commit. Endet die Kette nicht an
# einem Commit, kann `git log` das Ziel nicht zeigen: ablehnen statt still
# durchlassen (Gegenprüfer #115: Tag auf einen Blob; Blindprüfer #115,
# Nacharbeit 1: die Nachricht eines inneren Tags blieb ungeprüft).
#
# Jedes Tag-Objekt wird je Lauf nur einmal gelesen ($T/tags-gelesen.txt): Ein
# innerer Tag, der selbst unter einem Ref steht, erschien sonst zweimal in der
# Fundliste und in der Zählung (Gegenprüfer #148). Rückgabe 0 = neu gelesen,
# 3 = schon bekannt (die Kette dahinter auch).
tag_kette() {
  ziel=$1 obj=$2
  grep -qx "$obj" "$T/tags-gelesen.txt" 2>/dev/null < /dev/null && return 3
  while :; do
    echo "$obj" >> "$T/tags-gelesen.txt" || fehler "Tag-Liste nicht schreibbar"
    { echo "$MARKE $obj"; git cat-file tag "$obj" || fehler "git cat-file tag $obj"; echo "$MARKE ENDE"; } > "$T/tag.txt" < /dev/null
    awk -v m="$MARKE" -v art="Tag-Nachricht" "$NACHRICHT_AWK" "$T/tag.txt" >> "$ziel" || fehler "awk (Tag)"
    # Zeile 1 ist die Marke, Zeile 2 der Kopf `object <sha>` des Tags.
    obj=$(sed -n '2s/^object \([0-9a-f]*\)$/\1/p' "$T/tag.txt")
    [ -n "$obj" ] || fehler "Tag ohne Zielobjekt"
    typ=$(git cat-file -t "$obj" < /dev/null) || fehler "Ziel $obj eines Tags lässt sich nicht lesen"
    case $typ in
      tag) grep -qx "$obj" "$T/tags-gelesen.txt" < /dev/null && return 0 ;;   # Rest der Kette schon gelesen
      commit) return 0 ;;
      *) fehler "Tag zeigt auf ein $typ ($obj), nicht auf einen Commit — wird nicht geprüft, also abgelehnt" ;;
    esac
  done
}

# gitleaks über die Standardeingabe. $1 = Patch-Datei, $2 = Konfiguration.
# Exit 0 kein Fund, 1 Fund (Fundstellen gedruckt), sonst fehler().
stdin_scan() {
  printf '%s\n' '{{ range . }}{{ .RuleID }} {{ .StartLine }}{{ "\n" }}{{ end }}' > "$T/vorlage.tmpl"
  rm -f "$T/funde.txt"
  # shellcheck disable=SC2086
  MSYS_NO_PATHCONV=1 docker run --rm -i --network none \
    -v "$(host_path "$2"):/k/gitleaks.toml:ro" -v "$(host_path "$T"):/t" \
    "$BILD" stdin --config /k/gitleaks.toml $SCHALTER --log-level warn \
    --report-format template --report-template /t/vorlage.tmpl --report-path /t/funde.txt \
    < "$1" > "$T/ausgabe.txt" 2>&1
  rc=$?
  # --exit-code 3 trennt den Fund vom Absturz: gitleaks endet bei beiden
  # sonst mit 1.
  if [ "$rc" -eq 0 ]; then return 0; fi
  if [ "$rc" -ne 3 ] || [ ! -s "$T/funde.txt" ]; then
    cat "$T/ausgabe.txt" >&2
    fehler "gitleaks endete mit $rc (Fundliste: $([ -s "$T/funde.txt" ] && echo da || echo leer))"
  fi
  # Zeilennummer im Patch → Commit und Datei (der Patch kennt beide).
  awk 'NR == FNR { f[$2] = (f[$2] ? f[$2] "," : "") $1; next }
       /^commit / { c = substr($2, 1, 12); next }
       /^\+\+\+ / { d = substr($0, 7); next }
       (FNR in f) { printf "  Regel %s · Commit %s · Datei %s\n", f[FNR], c, d }' \
    "$T/funde.txt" "$1"
  return 1
}

# Exit 1 von grep heißt „keine Zeile“, alles darüber ist ein Fehler — nie als
# „nichts zu prüfen“ werten (Fremdprüfer #115: mit `! grep -q` ging ein
# scheiternder grep als leerer Patch durch). Exit 0 = es gibt etwas zu prüfen.
zu_pruefen() {
  grep -q '^+' "$1" < /dev/null
  rc=$?
  case $rc in
    0) return 0 ;;
    1) return 1 ;;
    *) fehler "grep endete mit $rc" ;;
  esac
}

MODUS=${1:-}
[ $# -gt 0 ] && shift
T=$(mktemp -d "${TMPDIR:-/tmp}/geheimnis-scan.XXXXXX") || fehler "mktemp"
trap 'rm -rf "$T"' EXIT INT TERM

case "$MODUS" in
  bereich)
    [ $# -gt 0 ] || fehler "bereich ohne git-log-Argumente"
    # Die Konfiguration kommt aus dem Repo, in dem gepusht wird — in einem
    # worktree also dessen eigene Fassung.
    WURZEL=$(git rev-parse --show-toplevel < /dev/null) || fehler "kein git-Arbeitsbaum"
    KONF="$WURZEL/.gitleaks.toml"
    konfiguration_pruefen "$KONF"
    patch_bauen "$T/patch.txt" "$@"
    # Tag-Objekte unter den Argumenten (der Hook übergibt den gepushten Stand
    # als Argument, die Ausschlüsse über --stdin).
    for a in "$@"; do
      case $a in *[!0-9a-f]*|'') continue ;; esac
      [ "$(git cat-file -t "$a" 2>/dev/null < /dev/null)" = tag ] || continue
      tag_kette "$T/patch.txt" "$a"
    done
    if ! zu_pruefen "$T/patch.txt"; then
      echo "Geheimnis-Scan: keine hinzugefügten Zeilen — nichts zu prüfen."; exit 0
    fi
    if stdin_scan "$T/patch.txt" "$KONF"; then
      echo "Geheimnis-Scan: kein Fund in $(grep -c '^commit ' "$T/patch.txt") Commit(s) und Tag(s)."
      exit 0
    fi
    echo "Geheimnis-Scan: FUND — Push abgelehnt. Die Werte stehen hier nicht."
    echo "Den Wert aus der Änderung nehmen (Commit umschreiben, bevor er gepusht ist) und dem Owner melden."
    echo "Ein erfundener Testwert gehört mit Grund als exakter Wert in die Allowlist in .gitleaks.toml."
    exit 1
    ;;
  historie)
    WURZEL=${1:-$HIER}
    cd "$WURZEL" 2>/dev/null || fehler "$WURZEL nicht lesbar"
    git rev-parse --git-dir > /dev/null 2>&1 < /dev/null || fehler "$WURZEL ist kein git-Repo"
    KONF="$WURZEL/.gitleaks.toml"
    konfiguration_pruefen "$KONF"
    # --all: alle Refs, in der CI alles, was der Server führt (der Job holt
    # refs/* — auch Pull-Request-Refs und Notizen).
    patch_bauen "$T/patch.txt" --all < /dev/null
    commits=$(grep -c '^commit ' "$T/patch.txt")
    # Refs, die auf etwas anderes als einen Commit zeigen — unter JEDEM Namen,
    # nicht nur refs/tags: In der CI liegen die geholten Tags zusätzlich unter
    # refs/remotes/alle/tags, und ein annotierter Tag kann unter jedem Ref
    # hängen (#148). Ein annotierter Tag bringt seine Nachricht (und die
    # innerer Tags) mit, je Tag-Objekt einmal; alles andere sieht `git log`
    # nicht — ablehnen statt übergehen.
    git for-each-ref --format='%(objecttype) %(objectname) %(refname)' > "$T/refs.txt" < /dev/null \
      || fehler "git for-each-ref scheiterte"
    awk '$1 != "commit" && !gesehen[$2]++' "$T/refs.txt" > "$T/tags.txt" || fehler "awk (Refs)"
    while read -r typ sha name; do
      case $typ in
        tag) tag_kette "$T/patch.txt" "$sha" ;;
        *) fehler "Ref $name zeigt auf ein $typ, nicht auf einen Commit — wird nicht geprüft, also abgelehnt" ;;
      esac
    done < "$T/tags.txt"
    # gezählt werden gelesene Tag-Objekte, auch innere, jedes einmal
    tags=$(grep -c "" "$T/tags-gelesen.txt" 2>/dev/null) || tags=0
    if ! zu_pruefen "$T/patch.txt"; then
      echo "Geheimnis-Scan: Historie ohne hinzugefügte Zeilen — nichts zu prüfen."; exit 0
    fi
    if stdin_scan "$T/patch.txt" "$KONF"; then
      echo "Geheimnis-Scan: Historie ohne Fund ($commits Commits und $tags annotierte Tags samt Nachrichten geprüft)."
      exit 0
    fi
    echo "Geheimnis-Scan: FUND in der Historie (Werte geschwärzt, Fundstellen oben)."
    exit 1
    ;;
  *)
    echo "Nutzung: sh scripts/geheimnis-scan.sh bereich <git-log-argumente …> | historie [<repo-wurzel>]" >&2
    exit 2
    ;;
esac
