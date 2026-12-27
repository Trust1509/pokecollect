#!/bin/sh
# Eigener Geheimnis-Scanner (#115): gitleaks im Container, immer --redact.
#
#   sh scripts/geheimnis-scan.sh bereich <git-log-argumente …>
#       scannt die HINZUGEFÜGTEN Zeilen, die Nachrichten und die KÖPFE der
#       genannten Commits (und die annotierten Tags) im Repo des aktuellen
#       Verzeichnisses. Der Kopf (mergetag, author, committer, encoding, gpgsig,
#       unbekannte Zeilen) kommt roh als Pseudo-Datei „Commit-Kopf“ dazu, und wie
#       die Nachricht nach `encoding` umgewandelt als „Commit-Kopf, umgewandelt“
#       (#158); ein Kopf, der sich nicht treu lesen lässt, lehnt ab (Exit 2).
#       Der Hook .githooks/pre-push ruft so, mit `--stdin`: Die Ausschlüsse
#       (`^<sha>`, einer je Zeile) kommen dann über die Standardeingabe — als
#       Argumente sprengten sie ab etwa 750 Refs die Befehlszeile (Blindprüfer
#       #115, Nacharbeit 1, gemessen).
#   sh scripts/geheimnis-scan.sh historie [<repo-wurzel>]
#       scannt die ganze Historie aller Refs samt Commit-Köpfen, Commit- und
#       Tag-Nachrichten (CI-Job „Geheimnisse“).
#
# Exit 0: kein Fund. Exit 1: Fund (Regel und Fundstelle stehen in der
# Ausgabe, der Wert nie). Exit 2: Aufruf- oder Werkzeugfehler — Docker nicht
# erreichbar, git scheitert, gitleaks bricht ab, Konfiguration fehlt oder hat
# keine Standardregeln, ein Tag zeigt (auch über andere Tags) auf etwas anderes
# als einen Commit, eine Commit- oder Tag-Nachricht, die sich nicht treu lesen
# lässt (Kodierung unbekannt, Umwandlung scheitert, NUL, ungültiges UTF-8; #149) —
# das gilt auch für den Kopf; seine Ablehnung wird erst nach dem Scan gemeldet
# (ein Fund hat Vorrang, Exit 1).
# Der Hook lehnt bei 1 UND 2 ab: Ein Scanner, der nicht lief,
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

# iconv wandelt Nachrichten in anderen Kodierungen um (#149): Fehlt es, kann der
# Scan sie nicht treu lesen — Werkzeugfehler, nie grün. Git Bash (libiconv),
# ubuntu-latest (glibc) und die Gate-Läufe auf dem Host haben es.
command -v iconv >/dev/null 2>&1 || fehler "iconv fehlt — Commit-Nachrichten in anderen Kodierungen ließen sich nicht treu prüfen"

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
# Nachrichten werden ROH und TREU gelesen (#149, NA1/NA2). `%B` ist keine
# Rohnachricht: Bei `encoding UTF-16LE` im Kopf gab git `%B` je nach Länge leer
# oder nur bis zum ersten NUL (gemessen mit git 2.55.0.windows.3: bei GERADER
# Länge leer — je nach git-Version kann das kippen), `git cat-file commit`
# zeigt die Nachricht intakt. Regel, nicht Einzelfälle: Jeder Commit im Bereich
# wird entweder TREU gescannt oder der Lauf lehnt ab (Exit 2, „Nachricht nicht
# prüfbar“) — nie still grün.
#
# EINE Entscheidung je Commit, an EINER Stelle (NA2): Der awk-Durchlauf über die
# Rohbytes liest den Kodierungs-Kopf genau einmal, normalisiert ihn (Leerraum
# außen weg, Groß/klein und Bindestrich egal) und schreibt je Commit EINE Zeile
# nach entsch.txt:
#     <sha> utf8 <Kopflänge>              Nachricht ist UTF-8 (kein Kopf oder UTF-8)
#     <sha> wandeln <Kopflänge> <Name>    andere Kodierung, Name ohne Leerraum
#     <sha> ablehnen 0 <Grund>            leerer Name, Leerraum/Sonderzeichen im Namen
# Alle späteren Schritte lesen nur diese Datei; keiner parst den Kopf neu (zwei
# Parser entschieden „UTF-8 “ mit Leerraum verschieden: awk „anders kodiert“,
# `read` „UTF-8“ — UTF-16 und IBM037 mit Geheimnis liefen grün). Die Kopflänge
# zählt derselbe awk in Bytes; body_roh schneidet damit den Rumpf — nirgends
# trennen sed/grep Kopf und Rumpf (sed in Git Bash entfernt CR vor LF).
#   - Rohfassung: die Bytes aus `git cat-file --batch`, NUL → \001, CR → \002
#     VOR dem Lesen, damit kein awk sie verschluckt (gawk unter Git Bash liest im
#     Textmodus und entfernt \r vor \n; das verschob die Byte-Zählung je CRLF).
#     Die \002 fallen danach weg (wie schon der Textmodus es tat).
#   - Treue Fassung (art wandeln): `iconv -f <Name> -t UTF-8`, diese Fassung wird
#     zusätzlich gescannt („Commit-Nachricht, umgewandelt“). Dazu, wenn die
#     Rohnachricht NUL enthält, die Fassung MIT ENTFERNTEN NUL („Commit-
#     Nachricht, ohne NUL“): ASCII in UTF-16/32 jeder Bytereihenfolge wird so
#     lesbar, auch bei falschem Kopf (`UTF-16BE` auf UTF-16LE-Bytes gibt
#     Kauderwelsch, aber ohne NUL steht der Wert da).
#   - Ablehnen (Exit 2) für JEDEN Commit, nach der Entscheidung: art ablehnen;
#     Umwandlung scheitert (Name unbekannt, unvollständig); die umgewandelte
#     Fassung enthält NUL; art utf8, aber kein gültiges UTF-8 oder NUL.
# Kein Stück davon hängt von `%B`: git log liefert nur die Commit-Liste (und den
# Diff).
body_roh() {  # $1 = Commit, $2 = Länge des Kopfs in Bytes (aus entsch.txt); Rohbytes der Nachricht nach stdout
  git cat-file commit "$1" > "$T/c.bin" < /dev/null || fehler "git cat-file commit $1 scheiterte"
  tail -c +$(($2 + 1)) "$T/c.bin" || fehler "tail scheiterte"
}
kopf_roh() {  # $1 = Commit, $2 = Länge des Kopfs in Bytes; Rohbytes des Kopfs (samt Leerzeile) nach stdout
  git cat-file commit "$1" > "$T/c.bin" < /dev/null || fehler "git cat-file commit $1 scheiterte"
  head -c "$2" "$T/c.bin" || fehler "head scheiterte"
}
kopf_ablehnen() { echo "Commit $1: Kopf nicht prüfbar ($2) — Commit mit UTF-8-Kopf neu schreiben" >> "$T/kopf-abgelehnt.txt"; }
# Nach dem Scan: Ein Kopf, der sich nicht treu lesen ließ, ist nie grün (Exit 2).
kopf_abgelehnt_pruefen() {
  [ -s "$T/kopf-abgelehnt.txt" ] || return 0
  fehler "$(head -1 "$T/kopf-abgelehnt.txt")"
}
hat_nul() { tr -d '\000' < "$1" | cmp -s - "$1" && return 1; return 0; }   # 0 = enthält NUL
nicht_pruefbar() { fehler "Commit $1: Nachricht nicht prüfbar ($2) — Nachricht in UTF-8 neu schreiben"; }

patch_bauen() {
  ziel=$1; shift
  git -c core.quotePath=false -c log.showRoot=true log -p --diff-merges=first-parent --text -U0 --no-color \
      --no-ext-diff --no-textconv --no-relative --src-prefix=a/ --dst-prefix=b/ --encoding=UTF-8 \
      --format="$MARKE %H" "$@" > "$T/log.txt" \
    || fehler "git log scheiterte"
  # Die Commits, die git log zeigt (die Standardeingabe ist verbraucht — ein
  # zweites git log hätte sie nicht mehr).
  LC_ALL=C awk -v m="$MARKE" 'index($0, m " ") == 1 { split($0, f, " "); print f[2] }' \
      "$T/log.txt" > "$T/hashes.txt" || fehler "awk (Commit-Liste)"
  git cat-file --batch < "$T/hashes.txt" > "$T/roh.bin" || fehler "git cat-file --batch scheiterte"
  tr '\000\r' '\001\002' < "$T/roh.bin" > "$T/roh.txt" || fehler "tr scheiterte"
  # Rohrumpf je Commit in der Form der Marken: „MARKE <sha>“, Rumpf, „MARKE ENDE“;
  # dazu u8.txt (nur die Rümpfe der Commits mit Entscheidung utf8, für die
  # UTF-8-Prüfung) und entsch.txt (die Entscheidung, siehe oben). Gezählt wird
  # nach Bytes; die Objekte müssen in der Reihenfolge der Commit-Liste kommen
  # und genau aufgehen.
  : > "$T/entsch.txt"; : > "$T/rumpf.txt"; : > "$T/u8.txt"; : > "$T/kopf.txt"; : > "$T/ku8.txt"; : > "$T/knul.txt"
  LC_ALL=C awk -v m="$MARKE" -v ausg="$T/rumpf.txt" -v u8="$T/u8.txt" -v ent="$T/entsch.txt" -v kopfd="$T/kopf.txt" -v ku8="$T/ku8.txt" -v knulf="$T/knul.txt" '
    function trim(s) { gsub(/^[ \t\001\002]+/, "", s); gsub(/[ \t\001\002]+$/, "", s); return s }
    function sichtbar(s) { gsub(/[^ -~]/, "?", s); return s }
    function entscheide(   d, n) {
      art = "utf8"; arg = ""
      if (!hat_enc) return
      # Auch bei „UTF-8“ nach dem Normalisieren steht der Kopf im Grund (#158):
      # „UTF-8 “ mit Leerzeichen ist ein Kopf, kein fehlender.
      arg = "Kopf encoding \"" sichtbar(enc) "\" gilt als UTF-8"
      d = trim(enc)
      if (d == "") { art = "ablehnen"; arg = "leerer Kodierungs-Kopf"; return }
      if (d !~ /^[A-Za-z0-9._:+-]+$/) { art = "ablehnen"; arg = "Kodierungsname mit Leerraum oder Sonderzeichen"; return }
      n = toupper(d); gsub(/[-_]/, "", n)
      if (n != "UTF8") { art = "wandeln"; arg = d }
    }
    function kopf_ende() {
      entscheide(); kopf = 0
      print m " ENDE" > kopfd
      # Der Kopf folgt derselben Regel wie der Rumpf (#158, NA1): UTF-8 (kein
      # oder gültiger encoding-Kopf) → gültiges UTF-8 und kein NUL, sonst
      # abgelehnt; andere Kodierung → umwandeln und die Fassung scannen.
      if (art == "utf8") { printf "%s", khold > ku8; if (knul) print h > knulf }
      printf "%s %s %d %s\n", h, art, (art == "ablehnen" ? 0 : hl), arg > ent
      uf = (art == "utf8")
    }
    NR == FNR { erw[++nerw] = $1; next }
    zustand == "trenn" { zustand = ""; next }
    zustand == "" {
      if (NF != 3 || $2 != "commit" || $3 !~ /^[0-9]+$/ || $1 != erw[nobj + 1]) {
        print "Objekt " $1 " lässt sich nicht lesen: " $0 > "/dev/stderr"; bad = 1; exit 3
      }
      nobj++; h = $1; rest = $3; kopf = 1; hl = 0; hat_enc = 0; uf = 0; khold = ""; knul = 0; print m " " h > ausg; print m " ^" h > kopfd; zustand = "inhalt"; next
    }
    {
      rest -= length($0) + 1
      if (kopf) {
        hl += length($0) + 1
        if ($0 == "") kopf_ende()
        else {
          # Der ganze Kopf geht als eigene Pseudo-Datei in den Scan (#158):
          # mergetag (eingebettete Tag-Nachricht samt Fortsetzungszeilen),
          # author, committer, encoding, gpgsig und unbekannte Kopfzeilen.
          khold = khold $0 "\n"; if (index($0, "\001")) knul = 1
          kz = $0; gsub(/\001/, "", kz); gsub(/\002/, "", kz); print kz > kopfd
          if (index($0, "encoding ") == 1 && !hat_enc) { hat_enc = 1; enc = substr($0, 10) }
        }
      } else { print > ausg; if (uf) print > u8 }
      if (rest <= 0) { if (kopf) kopf_ende(); print m " ENDE" > ausg; zustand = (rest == 0 ? "trenn" : "") }
    }
    END { if (bad) exit 3; if (zustand != "" || nobj != nerw) { print "Objektstrom endet unvollständig (" nobj " von " nerw ")" > "/dev/stderr"; exit 3 } }' \
      "$T/hashes.txt" "$T/roh.txt" || fehler "Rohnachrichten nicht lesbar"
  # 1. Abgelehnt schon bei der Entscheidung.
  while read -r h art kl rest; do
    [ "$art" != ablehnen ] || nicht_pruefbar "$h" "$rest"
  done < "$T/entsch.txt"
  # 2. Entscheidung utf8: gültiges UTF-8 und kein NUL (schnell über alle, einzeln
  #    erst bei einem Treffer, um den Commit zu nennen).
  if ! iconv -f UTF-8 -t UTF-8 < "$T/u8.txt" > /dev/null 2>&1; then
    while read -r h art kl rest; do
      [ "$art" = utf8 ] || continue
      body_roh "$h" "$kl" > "$T/b.bin"
      iconv -f UTF-8 -t UTF-8 < "$T/b.bin" > /dev/null 2>&1 || nicht_pruefbar "$h" "kein gültiges UTF-8, ${rest:-kein Kodierungs-Kopf}"
    done < "$T/entsch.txt"
    fehler "UTF-8-Prüfung schlug an, aber kein einzelner Commit wurde gefunden"
  fi
  if hat_nul "$T/roh.bin"; then
    while read -r h art kl rest; do
      [ "$art" = utf8 ] || continue
      body_roh "$h" "$kl" > "$T/b.bin"
      ! hat_nul "$T/b.bin" || nicht_pruefbar "$h" "enthält NUL, ${rest:-kein Kodierungs-Kopf, also UTF-8}"
    done < "$T/entsch.txt"
  fi
  # 3. Entscheidung wandeln: nach UTF-8 umwandeln (gültig, kein NUL), Fassung
  #    zusätzlich scannen; enthält die Rohnachricht NUL, auch die Fassung ohne NUL.
  : > "$T/umgew.txt"
  while read -r h art kl enc; do
    [ "$art" = wandeln ] || continue
    body_roh "$h" "$kl" > "$T/b.bin"
    iconv -f "$enc" -t UTF-8 < "$T/b.bin" > "$T/b.utf8" 2> /dev/null \
      || nicht_pruefbar "$h" "Kodierung '$enc' unbekannt oder Umwandlung scheitert"
    ! hat_nul "$T/b.utf8" || nicht_pruefbar "$h" "umgewandelte Fassung enthält NUL"
    iconv -f UTF-8 -t UTF-8 < "$T/b.utf8" > /dev/null 2>&1 || nicht_pruefbar "$h" "umgewandelte Fassung ist kein gültiges UTF-8"
    { echo "$MARKE =$h"; cat "$T/b.utf8"; echo; echo "$MARKE ENDE"; } >> "$T/umgew.txt"
    if hat_nul "$T/b.bin"; then
      tr -d '\000' < "$T/b.bin" > "$T/b.nonul" || fehler "tr scheiterte"
      { echo "$MARKE ~$h"; cat "$T/b.nonul"; echo; echo "$MARKE ENDE"; } >> "$T/umgew.txt"
    fi
  done < "$T/entsch.txt"
  # 4. Der Kopf (#158, NA1): dieselbe Regel wie beim Rumpf. Ablehnungen werden
  #    gesammelt und erst NACH dem Scan gemeldet (kopf_abgelehnt_pruefen): Ein Fund
  #    hat Vorrang (Exit 1), sonst Exit 2 — nie grün.
  : > "$T/kopf-abgelehnt.txt"; : > "$T/kumgew.txt"
  while read -r h; do kopf_ablehnen "$h" "enthält NUL, Kodierung UTF-8"; done < "$T/knul.txt"
  if ! iconv -f UTF-8 -t UTF-8 < "$T/ku8.txt" > /dev/null 2>&1; then
    while read -r h art kl rest; do
      [ "$art" = utf8 ] || continue
      kopf_roh "$h" "$kl" > "$T/k.bin"
      iconv -f UTF-8 -t UTF-8 < "$T/k.bin" > /dev/null 2>&1 || kopf_ablehnen "$h" "kein gültiges UTF-8, ${rest:-kein Kodierungs-Kopf}"
    done < "$T/entsch.txt"
  fi
  while read -r h art kl enc; do
    [ "$art" = wandeln ] || continue
    kopf_roh "$h" "$kl" > "$T/k.bin"
    if ! iconv -f "$enc" -t UTF-8 < "$T/k.bin" > "$T/k.utf8" 2> /dev/null; then
      kopf_ablehnen "$h" "Kodierung '$enc' unbekannt oder Umwandlung scheitert"; continue
    fi
    if hat_nul "$T/k.utf8"; then kopf_ablehnen "$h" "umgewandelte Fassung enthält NUL"; continue; fi
    if ! iconv -f UTF-8 -t UTF-8 < "$T/k.utf8" > /dev/null 2>&1; then kopf_ablehnen "$h" "umgewandelte Fassung ist kein gültiges UTF-8"; continue; fi
    { echo "$MARKE +$h"; cat "$T/k.utf8"; echo; echo "$MARKE ENDE"; } >> "$T/kumgew.txt"
    if hat_nul "$T/k.bin"; then
      tr -d '\000' < "$T/k.bin" > "$T/k.nonul" || fehler "tr scheiterte"
      { echo "$MARKE -$h"; cat "$T/k.nonul"; echo; echo "$MARKE ENDE"; } >> "$T/kumgew.txt"
    fi
  done < "$T/entsch.txt"
  cat "$T/rumpf.txt" "$T/umgew.txt" "$T/kopf.txt" "$T/kumgew.txt" > "$T/bloecke.txt" || fehler "cat scheiterte"
  LC_ALL=C awk -v m="$MARKE" -v art="Commit-Nachricht" '
    FILENAME == ARGV[1] {
      if ($0 == m " ENDE") { rin = 0; next }
      if (index($0, m " ") == 1) { split($0, f, " "); k = f[2]; rin = 1; txt[k] = ""; next }
      if (rin) { gsub(/\002/, ""); txt[k] = txt[k] "+" $0 "\n" }
      next
    }
    index($0, m " ") == 1 {
      split($0, f, " "); h = f[2]
      print "commit " h; print "+++ b/(" art ")"; printf "%s", txt[h]
      if (("=" h) in txt) { print "+++ b/(" art ", umgewandelt)"; printf "%s", txt["=" h] }
      if (("~" h) in txt) { print "+++ b/(" art ", ohne NUL)"; printf "%s", txt["~" h] }
      if (("^" h) in txt) { print "+++ b/(Commit-Kopf)"; printf "%s", txt["^" h] }
      if (("+" h) in txt) { print "+++ b/(Commit-Kopf, umgewandelt)"; printf "%s", txt["+" h] }
      if (("-" h) in txt) { print "+++ b/(Commit-Kopf, ohne NUL)"; printf "%s", txt["-" h] }
      next
    }
    /^\+\+\+ / { print; next }
    /^\+/ { print }' "$T/bloecke.txt" "$T/log.txt" > "$ziel" || fehler "awk scheiterte"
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
    # Ein Tag hat keinen Kodierungs-Kopf (= UTF-8): NUL oder ungültiges UTF-8
    # ließe sich nicht treu prüfen — ablehnen (#149, NA1).
    if hat_nul "$T/tag.txt"; then fehler "Tag $obj: Nachricht nicht prüfbar (enthält NUL) — Nachricht in UTF-8 neu schreiben"; fi
    iconv -f UTF-8 -t UTF-8 < "$T/tag.txt" > /dev/null 2>&1 || fehler "Tag $obj: Nachricht nicht prüfbar (kein gültiges UTF-8) — Nachricht in UTF-8 neu schreiben"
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
      kopf_abgelehnt_pruefen
      echo "Geheimnis-Scan: keine hinzugefügten Zeilen — nichts zu prüfen."; exit 0
    fi
    if stdin_scan "$T/patch.txt" "$KONF"; then
      kopf_abgelehnt_pruefen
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
      kopf_abgelehnt_pruefen
      echo "Geheimnis-Scan: Historie ohne hinzugefügte Zeilen — nichts zu prüfen."; exit 0
    fi
    if stdin_scan "$T/patch.txt" "$KONF"; then
      kopf_abgelehnt_pruefen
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
