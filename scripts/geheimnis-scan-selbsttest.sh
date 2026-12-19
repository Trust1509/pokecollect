#!/bin/sh
# Selbstprobe für den Geheimnis-Scanner (#115): .githooks/pre-push,
# scripts/geheimnis-scan.sh und .gitleaks.toml — mit ECHTEN git-push-Aufrufen
# gegen ein Wegwerf-Remote und dem echten gitleaks-Abbild.
#
#   sh scripts/geheimnis-scan-selbsttest.sh [<quell-wurzel>]
#
# Ohne Argument prüft sie die Dateien dieses Repos, mit Argument die eines
# anderen Baums (für Rot-Beweise gegen eine geänderte Fassung). Braucht git und
# Docker auf dem Host — schwerer Lauf, nur unter der Rechner-Sperre.
#
# WAS SIE PRÜFT, je Fall:
#   "ab": git push scheitert, der Ref auf dem Remote bleibt, wie er war, die
#         Meldung nennt Regel bzw. Werkzeugfehler — und der geheime Wert steht
#         NICHT in der Ausgabe (--redact);
#   "an": git push gelingt, der Ref auf dem Remote ist der lokale Stand.
# Dazu eine Mindestzahl ausgeführter Prüfungen: Fehlen Fälle, ist sie rot.
#
# Die erfundenen Geheimnisse entstehen erst zur Laufzeit (zufälliger Teil aus
# /dev/urandom, Namen zerteilt) — sonst fände der Scan der Historie sie in
# dieser Datei.
#
# GRENZE: die des Hooks — `git push --no-verify` und eine Arbeitskopie ohne
# core.hooksPath umgehen ihn. Fall 8 nutzt --no-verify mit Absicht, um ein
# Geheimnis auf das Remote zu legen, das der Hook danach nicht mehr meldet.

set -u
LC_ALL=C
export LC_ALL
unset MSYS_NO_PATHCONV MSYS2_ARG_CONV_EXCL
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY \
      GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_CONFIG_PARAMETERS GIT_CONFIG_COUNT \
      GIT_CEILING_DIRECTORIES GIT_EDITOR GIT_TEMPLATE_DIR
GIT_CONFIG_GLOBAL=/dev/null
GIT_CONFIG_NOSYSTEM=1
export GIT_CONFIG_GLOBAL GIT_CONFIG_NOSYSTEM

MINDEST=417
MINDEST_FAELLE=59

HIER=$(cd "$(dirname "$0")/.." && pwd)
QUELLE=${1:-$HIER}
for d in .githooks/pre-push scripts/geheimnis-scan.sh .gitleaks.toml; do
  [ -f "$QUELLE/$d" ] || { echo "Aufruffehler: $QUELLE/$d fehlt" >&2; exit 2; }
done
docker info >/dev/null 2>&1 || { echo "Aufruffehler: Docker nicht erreichbar" >&2; exit 2; }

BASIS=${TMPDIR:-/tmp}
W=$(mktemp -d "$BASIS/geheimnis-probe.XXXXXX") || exit 2
trap 'rm -rf "$W"' EXIT INT TERM

zufall() { head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'; }
# Eigenes, erfundenes Token-Format — kein Partner-Anbieter kennt es.
S_EIGEN="pcx_$(zufall)"
# Passwort mit wenig Zufall: generic-api-key übersieht es, die eigene Regel nicht.
S_SCHWACH="Sommer""garten$(date +%Y)"
VAR_PG="POSTGRES_""PASSWORD"
VAR_HASH="APP_PASSWORD""_HASH"
S_BCRYPT="\$2b\$12\$$(head -c 120 /dev/urandom | od -An -tx1 | tr -d ' \n' | cut -c1-53)"

PRUEF=0
FEHL=0
# Gezählt, nicht hingeschrieben: Vor jedem Fall steht `fall`. Ein gestrichener
# Fall senkt die Zahl, und die Untergrenze (hier und in Gate P) wird rot
# (Blindprüfer #115, Nacharbeit 1: „in 35 Fällen“ war fester Text).
FAELLE=0
fall() { FAELLE=$((FAELLE + 1)); }
ok()   { PRUEF=$((PRUEF + 1)); }
rot()  { PRUEF=$((PRUEF + 1)); FEHL=$((FEHL + 1)); echo "ROT: $1"; }

git init -q --bare "$W/remote.git" || exit 2
git init -q -b main "$W/repo" 2>/dev/null || { git init -q "$W/repo" && git -C "$W/repo" checkout -q -b main; } || exit 2
cd "$W/repo" || exit 2
git config user.email probe@example.invalid
git config user.name Probe
git config core.autocrlf false
git config commit.gpgsign false
mkdir -p .githooks scripts
cp "$QUELLE/.githooks/pre-push" .githooks/pre-push
cp "$QUELLE/scripts/geheimnis-scan.sh" scripts/geheimnis-scan.sh
cp "$QUELLE/.gitleaks.toml" .gitleaks.toml
printf 'start\n' > datei.txt
git add -A
git commit -q -m Start || exit 2
git remote add origin "$W/remote.git"
git push -q --no-verify origin main || exit 2
git config core.hooksPath .githooks

# <name> = Zweig; ein Name mit refs/ vorn (Tag) wird so genommen
remote_sha() {
  case $1 in refs/*) r=$1 ;; *) r=refs/heads/$1 ;; esac
  git --git-dir="$W/remote.git" rev-parse -q --verify "$r" 2>/dev/null || echo fehlt
}

# commit_mit <datei> <zeile>
commit_mit() { printf '%s\n' "$2" >> "$1"; git add "$1"; git commit -q -m "Änderung an $1"; }

# pruefe_ab <name> <ref> <erwartete Zeile (ERE)> [<geheimer Wert>] -- <push-Argumente …>
pruefe_ab() {
  name=$1 ref=$2 muster=$3 wert=$4; shift 5
  vorher=$(remote_sha "$ref")
  git push "$@" > "$W/aus.txt" 2>&1
  rc=$?
  if [ "$rc" -ne 0 ]; then ok; else rot "$name: Push gelang (erwartet: abgelehnt)"; fi
  if [ "$(remote_sha "$ref")" = "$vorher" ]; then ok; else rot "$name: Ref $ref auf dem Remote hat sich bewegt"; fi
  if grep -qE -- "$muster" "$W/aus.txt"; then ok; else rot "$name: Meldung /$muster/ fehlt"; sed 's/^/    | /' "$W/aus.txt"; fi
  if [ -n "$wert" ]; then
    if grep -qF -- "$wert" "$W/aus.txt"; then rot "$name: geheimer Wert steht in der Ausgabe"; else ok; fi
  fi
}

# pruefe_an <name> <ref> <erwarteter Remote-Stand> -- <push-Argumente …>
pruefe_an() {
  name=$1 ref=$2 soll=$3; shift 4
  git push "$@" > "$W/aus.txt" 2>&1
  rc=$?
  if [ "$rc" -eq 0 ]; then ok; else rot "$name: Push abgelehnt (erwartet: gelingt)"; sed 's/^/    | /' "$W/aus.txt"; fi
  if [ "$(remote_sha "$ref")" = "$soll" ]; then ok; else rot "$name: Remote-Stand $(remote_sha "$ref") statt $soll"; fi
}

fall
# 1 sauberer Commit
commit_mit datei.txt "nur Text"
pruefe_an "1 sauber" main "$(git rev-parse HEAD)" -- origin main

fall
# 2 eigenes Token-Format (Standardregel generic-api-key)
commit_mit config.env "deploy_token = \"$S_EIGEN\""
SHA2=$(git rev-parse --short=12 HEAD)
pruefe_ab "2 eigenes Format" main "Regel generic-api-key" "$S_EIGEN" -- origin main
grep -q "Commit $SHA2 · Datei config.env" "$W/aus.txt" && ok || rot "2 eigenes Format: Fundstelle (Commit $SHA2, config.env) fehlt"
git reset -q --hard HEAD~1

fall
# 3 schwaches Passwort an einer Projekt-Variable (eigene Regel)
commit_mit compose.yml "      $VAR_PG: $S_SCHWACH"
pruefe_ab "3 schwaches Passwort" main "Regel pokecollect-geheimnis-variable" "$S_SCHWACH" -- origin main
git reset -q --hard HEAD~1

fall
# 4 bcrypt-Hash (eigene Regel)
commit_mit deploy.env "$VAR_HASH='$S_BCRYPT'"
pruefe_ab "4 bcrypt" main "Regel pokecollect-bcrypt-hash" "$S_BCRYPT" -- origin main
git reset -q --hard HEAD~1

fall
# 5 Wegwerf-Wert aus der Allowlist geht durch
commit_mit compose.yml "      JWT_""SECRET: ci-secret"
pruefe_an "5 Wegwerf-Wert" main "$(git rev-parse HEAD)" -- origin main

fall
# 6 hinzugefügt und im nächsten Commit wieder entfernt: die Historie zählt
commit_mit config.env "deploy_token = \"$S_EIGEN\""
git rm -q config.env && git commit -q -m "wieder weg"
pruefe_ab "6 hinzugefügt und entfernt" main "Regel generic-api-key" "$S_EIGEN" -- origin main
git reset -q --hard HEAD~2

fall
# 7 neuer Zweig mit Geheimnis
git checkout -q -b neu
commit_mit compose.yml "      $VAR_PG: $S_SCHWACH"
pruefe_ab "7 neuer Zweig" neu "Regel pokecollect-geheimnis-variable" "$S_SCHWACH" -- origin neu
git checkout -q main
git branch -q -D neu

fall
# 8 nur ausgehende Commits: ein Geheimnis, das schon auf dem Remote liegt, meldet
#   der Hook nicht mehr — dafür ist der CI-Scan der Historie da
commit_mit alt.env "deploy_token = \"$S_EIGEN\""
git push -q --no-verify origin main || rot "8: Vorbereitung (--no-verify) scheiterte"
commit_mit datei.txt "danach sauber"
pruefe_an "8 nur ausgehend" main "$(git rev-parse HEAD)" -- origin main

fall
# 9 Zweig löschen: nichts geht hinaus
git push -q --no-verify origin main:refs/heads/weg || rot "9: Vorbereitung scheiterte"
pruefe_an "9 löschen" weg fehlt -- origin --delete weg

fall
# 10 Docker nicht erreichbar: ablehnen, nicht durchwinken
commit_mit datei.txt "Docker aus"
# (Exportieren und wieder entfernen: Eine Zuweisung vor einem Funktionsaufruf
# bleibt je nach Shell danach stehen.)
DOCKER_HOST_ALT=${DOCKER_HOST-}
DOCKER_HOST=tcp://127.0.0.1:9
export DOCKER_HOST
pruefe_ab "10 Docker aus" main "Werkzeugfehler" "" -- origin main
if [ -n "$DOCKER_HOST_ALT" ]; then DOCKER_HOST=$DOCKER_HOST_ALT; else unset DOCKER_HOST; fi
git reset -q --hard HEAD~1

fall
# 11 Konfiguration fehlt im Arbeitsbaum: ablehnen
commit_mit datei.txt "ohne Konfiguration"
mv .gitleaks.toml "$W/konf.bak"
pruefe_ab "11 ohne Konfiguration" main "Werkzeugfehler.*gitleaks.toml fehlt" "" -- origin main
mv "$W/konf.bak" .gitleaks.toml
git reset -q --hard HEAD~1

fall
# 12 Historie: das Geheimnis aus Fall 8 liegt im Remote — der Scan findet es
git clone -q -b main "$W/remote.git" "$W/klon" || rot "12: Klon scheiterte"
sh scripts/geheimnis-scan.sh historie "$W/klon" > "$W/aus.txt" 2>&1
rc=$?
[ "$rc" -eq 1 ] && ok || rot "12 Historie mit Geheimnis: Exit $rc statt 1"
grep -q "generic-api-key" "$W/aus.txt" && ok || rot "12 Historie: Regel fehlt in der Ausgabe"
grep -qF -- "$S_EIGEN" "$W/aus.txt" && rot "12 Historie: geheimer Wert steht in der Ausgabe" || ok

fall
# 13 Historie ohne Geheimnis
git init -q "$W/sauber" && git -C "$W/sauber" -c user.email=p@example.invalid -c user.name=P \
  commit -q --allow-empty -m leer && cp .gitleaks.toml "$W/sauber/" || rot "13: Vorbereitung scheiterte"
sh scripts/geheimnis-scan.sh historie "$W/sauber" > "$W/aus.txt" 2>&1
rc=$?
[ "$rc" -eq 0 ] && ok || { rot "13 Historie sauber: Exit $rc statt 0"; sed 's/^/    | /' "$W/aus.txt"; }

fall
# 14 Merge: Das Geheimnis entsteht nur in der Konfliktauflösung, keiner der
#    beiden Elternteile trägt es (Fremdprüfer #115)
printf 'Zeile\n' > merge.txt && git add merge.txt && git commit -q -m "merge-Basis"
git push -q --no-verify origin main || rot "14: Vorbereitung scheiterte"
git checkout -q -b seite && printf 'Seite\n' > merge.txt && git commit -q -am "Seite"
git checkout -q main && printf 'Haupt\n' > merge.txt && git commit -q -am "Haupt"
git merge -q seite -m "Merge" > /dev/null 2>&1 && rot "14: Merge ohne Konflikt (Probe prüft nichts)"
printf '      %s: %s\n' "$VAR_PG" "$S_SCHWACH" > merge.txt
git add merge.txt && git commit -q --no-edit || rot "14: Merge-Commit scheiterte"
[ "$(git rev-list --parents -n1 HEAD | wc -w)" -eq 3 ] && ok || rot "14: HEAD ist kein Merge-Commit"
git log -p HEAD~1 seite -- merge.txt | grep -qF -- "$S_SCHWACH" && rot "14: Geheimnis steht in einem Elternteil" || ok
pruefe_ab "14 Merge-Auflösung" main "Regel pokecollect-geheimnis-variable" "$S_SCHWACH" -- origin main
git reset -q --hard origin/main
git branch -q -D seite

fall
# 15 annotierter Tag auf einem Commit mit Geheimnis
commit_mit config.env "deploy_token = \"$S_EIGEN\""
git tag -a probe-tag -m "Probe" HEAD
git reset -q --hard HEAD~1
pruefe_ab "15 Tag" refs/tags/probe-tag "Regel generic-api-key" "$S_EIGEN" -- origin probe-tag
git tag -d probe-tag > /dev/null

fall
# 16 mehrere Refs in einem Push: ein sauberer, ein geheimer — der ganze Push
#    scheitert, auch der saubere Ref kommt nicht an
git checkout -q -b sauber16 && commit_mit datei.txt "sauber 16" && git checkout -q main
git checkout -q -b geheim16 && commit_mit compose.yml "      $VAR_PG: $S_SCHWACH" && git checkout -q main
pruefe_ab "16 mehrere Refs" geheim16 "Regel pokecollect-geheimnis-variable" "$S_SCHWACH" -- origin sauber16 geheim16
[ "$(remote_sha sauber16)" = fehlt ] && ok || rot "16: sauberer Ref kam trotz abgelehntem Push an"
git branch -q -D sauber16 geheim16

fall
# 17 grep scheitert im Scan: ablehnen, nicht „nichts zu prüfen“ (Fremdprüfer #115)
mkdir -p "$W/stumm"
printf '#!/bin/sh\nexit 2\n' > "$W/stumm/grep"
chmod +x "$W/stumm/grep"
commit_mit datei.txt "grep kaputt"
vorher=$(remote_sha main)
# PATH nur für den Push — die Prüfungen danach brauchen das echte grep.
PATH="$W/stumm:$PATH" git push origin main > "$W/aus.txt" 2>&1
rc=$?
[ "$rc" -ne 0 ] && ok || rot "17 grep scheitert: Push gelang (erwartet: abgelehnt)"
[ "$(remote_sha main)" = "$vorher" ] && ok || rot "17 grep scheitert: main auf dem Remote hat sich bewegt"
grep -q "Werkzeugfehler — grep" "$W/aus.txt" && ok || { rot "17 grep scheitert: Meldung fehlt"; sed 's/^/    | /' "$W/aus.txt"; }
git reset -q --hard HEAD~1

fall
# 18 Push über die URL statt über den Remote-Namen, auf einen bestehenden Zweig
commit_mit compose.yml "      $VAR_PG: $S_SCHWACH"
pruefe_ab "18 URL mit Geheimnis" main "Regel pokecollect-geheimnis-variable" "$S_SCHWACH" -- "$W/remote.git" main
git reset -q --hard HEAD~1
commit_mit datei.txt "per URL sauber"
pruefe_an "18 URL sauber" main "$(git rev-parse HEAD)" -- "$W/remote.git" main
git fetch -q origin   # der Push über die URL hat origin/main nicht bewegt

fall
# 19 mehrere Refs, das Geheimnis auf dem ERSTEN: Entscheidet nur der letzte Ref,
#    fiele das auf (Blindprüfer #115, Sabotage c2)
git checkout -q -b geheim19 && commit_mit compose.yml "      $VAR_PG: $S_SCHWACH" && git checkout -q main
git checkout -q -b sauber19 && commit_mit datei.txt "sauber 19" && git checkout -q main
pruefe_ab "19 Geheimnis auf dem ersten Ref" geheim19 "Regel pokecollect-geheimnis-variable" "$S_SCHWACH" -- origin geheim19 sauber19
[ "$(remote_sha sauber19)" = fehlt ] && ok || rot "19: sauberer Ref kam trotz abgelehntem Push an"
git branch -q -D geheim19 sauber19

fall
# 20 Force-Push nach einem fremden Push: Der entfernte Stand ist hier unbekannt
#    (Blind- und Gegenprüfer #115, Sabotage c1/m1)
git clone -q -b main "$W/remote.git" "$W/fremd" || rot "20: Klon scheiterte"
git -C "$W/fremd" -c user.email=f@example.invalid -c user.name=F commit -q --allow-empty -m "fremd"
git -C "$W/fremd" -c core.hooksPath=/dev/null push -q origin main || rot "20: fremder Push scheiterte"
commit_mit compose.yml "      $VAR_PG: $S_SCHWACH"
git cat-file -e "$(remote_sha main)^{commit}" 2>/dev/null && rot "20: entfernter Stand ist hier bekannt (Probe prüft nichts)" || ok
pruefe_ab "20 Force-Push, Stand unbekannt" main "Regel pokecollect-geheimnis-variable" "$S_SCHWACH" -- --force origin main
git fetch -q origin && git reset -q --hard origin/main

fall
# 21 veralteter Tracking-Ref verdeckt einen Geheimnis-Commit (Blind A9, Gegen A5)
commit_mit alt2.env "deploy_token = \"$S_EIGEN\""
git update-ref refs/remotes/origin/alt HEAD
pruefe_ab "21 veralteter Tracking-Ref" neu21 "Regel generic-api-key" "$S_EIGEN" -- origin HEAD:refs/heads/neu21
git update-ref -d refs/remotes/origin/alt
git reset -q --hard HEAD~1

fall
# 22 Ausnahmen sind verankert: ein Wegwerf-Wert als TEIL eines Werts geht nicht
#    durch (Sabotage c3/m4)
# (Der Wert entsteht zur Laufzeit: Wörtlich hier fand generic-api-key ihn im
# Quelltext — gemessen am Scan der Historie, Nacharbeit 2.)
W22="$(zufall | cut -c1-8)-ci-secret"
commit_mit compose.yml "      JWT_""SECRET: $W22"
pruefe_ab "22a Verankerung ci-secret" main "Regel pokecollect-geheimnis-variable" "$W22" -- origin main
git reset -q --hard HEAD~1
commit_mit compose.yml "      $VAR_PG: Wpokecollect9"
pruefe_ab "22b Verankerung pokecollect" main "Regel pokecollect-geheimnis-variable" "Wpokecollect9" -- origin main
git reset -q --hard HEAD~1

fall
# 23 Sonderzeichen im Wert und Vorsatz am Namen (Gegenprüfer #115, A4)
for wert in "Sommer\$garten$(date +%Y)" "Som#mergarten$(date +%Y)" "Sommer($(date +%Y))garten"; do
  commit_mit compose.yml "      $VAR_PG: $wert"
  pruefe_ab "23 Wert mit Sonderzeichen" main "Regel pokecollect-geheimnis-variable" "$wert" -- origin main
  git reset -q --hard HEAD~1
done
commit_mit deploy.env "MY_JWT_""SECRET=$S_SCHWACH"
pruefe_ab "23 Name mit Vorsatz" main "Regel pokecollect-geheimnis-variable" "$S_SCHWACH" -- origin main
git reset -q --hard HEAD~1

fall
# 24 Selbstfreistellung zählt nicht: gitleaks:allow in der Zeile, .gitleaksignore
commit_mit compose.yml "      $VAR_PG: $S_SCHWACH # gitleaks:allow"
pruefe_ab "24 gitleaks:allow" main "Regel pokecollect-geheimnis-variable" "$S_SCHWACH" -- origin main
git reset -q --hard HEAD~1
printf '*:compose.yml:pokecollect-geheimnis-variable:*\n' > .gitleaksignore
git add .gitleaksignore && git commit -q -m ignore
commit_mit compose.yml "      $VAR_PG: $S_SCHWACH"
pruefe_ab "24 .gitleaksignore" main "Regel pokecollect-geheimnis-variable" "$S_SCHWACH" -- origin main
git reset -q --hard HEAD~2

fall
# 25 .gitattributes erklärt die Datei als binär (Blind- und Gegenprüfer #115)
printf '*.env binary\n' > .gitattributes
git add .gitattributes && git commit -q -m attr
commit_mit config.env "deploy_token = \"$S_EIGEN\""
pruefe_ab "25 .gitattributes binary" main "Regel generic-api-key" "$S_EIGEN" -- origin main
git reset -q --hard HEAD~2

fall
# 26 Geheimnis nur in der Commit-Nachricht
printf 'x\n' >> datei.txt && git add datei.txt && git commit -q -m "Zugang: deploy_token = \"$S_EIGEN\""
pruefe_ab "26 Commit-Nachricht" main "Regel generic-api-key · Commit [0-9a-f]+ · Datei \\(Commit-Nachricht\\)" "$S_EIGEN" -- origin main
git reset -q --hard HEAD~1

fall
# 27 Geheimnis nur in der Nachricht eines annotierten Tags
git tag -a probe-tag2 -m "Zugang: deploy_token = \"$S_EIGEN\"" HEAD
pruefe_ab "27 Tag-Nachricht" refs/tags/probe-tag2 "Datei \\(Tag-Nachricht\\)" "$S_EIGEN" -- origin probe-tag2
git tag -d probe-tag2 > /dev/null

fall
# 28 Tag auf einen Blob: git log kann ihn nicht zeigen → ablehnen
printf 'deploy_token = "%s"\n' "$S_EIGEN" > "$W/blob.txt"
BLOB=$(git hash-object -w "$W/blob.txt")
git tag -a blobtag -m blob "$BLOB"
pruefe_ab "28 Tag auf Blob" refs/tags/blobtag "Werkzeugfehler" "$S_EIGEN" -- origin blobtag
git tag -d blobtag > /dev/null

fall
# 29 gitleaks bricht ab (kaputte Konfiguration, Standardregeln-Zeile noch da)
commit_mit datei.txt "Konfiguration kaputt"
cp .gitleaks.toml "$W/konf.bak"
printf '[[rules]\nid = \n' >> .gitleaks.toml
pruefe_ab "29 gitleaks bricht ab" main "Werkzeugfehler — gitleaks endete mit" "" -- origin main
cp "$W/konf.bak" .gitleaks.toml

fall
# 30 Konfiguration ohne Standardregeln (nur ein Titel)
printf 'title = "x"\n' > .gitleaks.toml
pruefe_ab "30 ohne Standardregeln" main "Werkzeugfehler.*useDefault" "" -- origin main
cp "$W/konf.bak" .gitleaks.toml
git reset -q --hard HEAD~1

# Historie: eigene Wegwerf-Repos. historie_pruefe <name> <repo> <exit> <muster>
historie_pruefe() {
  cp .gitleaks.toml "$2/.gitleaks.toml"
  sh scripts/geheimnis-scan.sh historie "$2" > "$W/aus.txt" 2>&1
  rc=$?
  [ "$rc" -eq "$3" ] && ok || { rot "$1: Exit $rc statt $3"; sed 's/^/    | /' "$W/aus.txt"; }
  grep -qE -- "$4" "$W/aus.txt" && ok || rot "$1: Meldung /$4/ fehlt"
  grep -qF -- "$S_EIGEN" "$W/aus.txt" && rot "$1: geheimer Wert steht in der Ausgabe" || ok
  grep -qF -- "$S_SCHWACH" "$W/aus.txt" && rot "$1: geheimer Wert steht in der Ausgabe" || ok
}
neues_repo() { rm -rf "$1"; git init -q -b main "$1" && git -C "$1" config user.email h@example.invalid && git -C "$1" config user.name H; }

fall
# 31 git scheitert (leeres .git): kein „Historie ohne Fund“
rm -rf "$W/h31" && mkdir -p "$W/h31/.git"
historie_pruefe "31 Historie, git scheitert" "$W/h31" 2 "Werkzeugfehler"

fall
# 31b ein Blob-Objekt fehlt (Gegenprüfer #115, B2: gitleaks endete mit 0 und
#     „no leaks found“, solange gitleaks die Historie selbst las) — git log
#     auf dem Host scheitert, der Scan endet mit 2.
neues_repo "$W/h31b"
( cd "$W/h31b" && printf 'deploy_token = "%s"\n' "$S_EIGEN" > c.env && git add c.env && git commit -q -m a ) \
  || rot "31b: Vorbereitung scheiterte"
B31=$(git -C "$W/h31b" rev-parse HEAD:c.env)
rm -f "$W/h31b/.git/objects/$(echo "$B31" | cut -c1-2)/$(echo "$B31" | cut -c3-)"
historie_pruefe "31b Historie, Objekt fehlt" "$W/h31b" 2 "Werkzeugfehler"

fall
# 32 Merge-Auflösung in der Historie
neues_repo "$W/h32"
( cd "$W/h32" && printf 'Zeile\n' > m.txt && git add m.txt && git commit -q -m basis &&
  git checkout -q -b seite && printf 'Seite\n' > m.txt && git commit -q -am s &&
  git checkout -q main && printf 'Haupt\n' > m.txt && git commit -q -am h &&
  { git merge -q seite > /dev/null 2>&1; printf '      %s: %s\n' "$VAR_PG" "$S_SCHWACH" > m.txt; } &&
  git add m.txt && git commit -q --no-edit ) || rot "32: Vorbereitung scheiterte"
historie_pruefe "32 Historie, Merge-Auflösung" "$W/h32" 1 "Regel pokecollect-geheimnis-variable"

fall
# 33 Commit-Nachricht in der Historie
neues_repo "$W/h33"
git -C "$W/h33" commit -q --allow-empty -m "Zugang: deploy_token = \"$S_EIGEN\"" || rot "33: Vorbereitung scheiterte"
historie_pruefe "33 Historie, Commit-Nachricht" "$W/h33" 1 "Datei \\(Commit-Nachricht\\)"

fall
# 34 Tag auf einen Blob in der Historie
neues_repo "$W/h34"
git -C "$W/h34" commit -q --allow-empty -m leer
B34=$(git -C "$W/h34" hash-object -w "$W/blob.txt")
git -C "$W/h34" tag blobtag "$B34"
historie_pruefe "34 Historie, Tag auf Blob" "$W/h34" 2 "Werkzeugfehler.*blobtag zeigt auf ein blob"

fall
# 35 .gitattributes und gitleaks:allow in der Historie
neues_repo "$W/h35"
( cd "$W/h35" && printf '*.env binary\n' > .gitattributes && printf 'deploy_token = "%s"\n' "$S_EIGEN" > c.env &&
  printf '      %s: %s # gitleaks:allow\n' "$VAR_PG" "$S_SCHWACH" > d.yml && git add -A && git commit -q -m a ) \
  || rot "35: Vorbereitung scheiterte"
historie_pruefe "35a Historie, binary + allow" "$W/h35" 1 "Regel generic-api-key"
grep -q "Regel pokecollect-geheimnis-variable" "$W/aus.txt" && ok || rot "35a: gitleaks:allow stellte frei"
fall
# 35b eine .gitleaksignore mit den Fingerprints beider Funde im Repo: Sie
#     stellt nichts frei — beide Funde bleiben
H35=$(git -C "$W/h35" rev-parse HEAD)
printf '%s:c.env:generic-api-key:1\n%s:d.yml:pokecollect-geheimnis-variable:1\n' "$H35" "$H35" > "$W/h35/.gitleaksignore"
printf '*:c.env:generic-api-key:*\n*:d.yml:pokecollect-geheimnis-variable:*\n' >> "$W/h35/.gitleaksignore"
historie_pruefe "35b Historie, .gitleaksignore" "$W/h35" 1 "Regel generic-api-key"
grep -q "Regel pokecollect-geheimnis-variable" "$W/aus.txt" && ok || rot "35b: .gitleaksignore stellte frei"

fall
# 36 pushurl: Fetch- und Push-Remote verschieden. Fragte der Hook das
#    Fetch-Remote, verdeckte ein Commit, den nur dieses kennt, den Push an das
#    andere (Blindprüfer #115, Nacharbeit 1, Probe A)
git init -q --bare "$W/hol.git" && git init -q --bare "$W/ziel.git" || rot "36: Vorbereitung scheiterte"
git checkout -q -b privat
commit_mit privat.env "deploy_token = \"$S_EIGEN\""
git push -q --no-verify "$W/hol.git" privat || rot "36: Vorbereitung scheiterte"
git remote add zwei "$W/hol.git" && git remote set-url --push zwei "$W/ziel.git" || rot "36: Vorbereitung scheiterte"
git push zwei privat > "$W/aus.txt" 2>&1
rc=$?
[ "$rc" -ne 0 ] && ok || rot "36 pushurl: Push gelang (erwartet: abgelehnt)"
git --git-dir="$W/ziel.git" rev-parse -q --verify refs/heads/privat > /dev/null && rot "36 pushurl: Zweig kam am Push-Remote an" || ok
grep -q "Regel generic-api-key" "$W/aus.txt" && ok || { rot "36 pushurl: Meldung fehlt"; sed 's/^/    | /' "$W/aus.txt"; }
grep -qF -- "$S_EIGEN" "$W/aus.txt" && rot "36 pushurl: geheimer Wert steht in der Ausgabe" || ok
git checkout -q main && git branch -q -D privat && git remote remove zwei

fall
# 37 verschachtelter Tag: nur die Nachricht des INNEREN Tags trägt das
#    Geheimnis (Blindprüfer #115, Nacharbeit 1, Probe B)
git tag -a innen37 -m "Zugang: deploy_token = \"$S_EIGEN\"" HEAD
git tag -a aussen37 -m "aussen" innen37 2> /dev/null
[ "$(git cat-file -t "$(git cat-file tag aussen37 | sed -n '1s/^object //p')")" = tag ] && ok || rot "37: aussen37 zeigt nicht auf einen Tag (Probe prüft nichts)"
pruefe_ab "37 verschachtelter Tag" refs/tags/aussen37 "Datei \\(Tag-Nachricht\\)" "$S_EIGEN" -- origin aussen37
git tag -d innen37 aussen37 > /dev/null

fall
# 38 lokaler refs/replace verdeckt den Commit, der hinausgeht (Blindprüfer
#    #115, Nacharbeit 1, Probe E)
commit_mit config.env "deploy_token = \"$S_EIGEN\""
GEHEIM38=$(git rev-parse HEAD)
git reset -q --hard HEAD~1
commit_mit datei.txt "harmlos 38"
HARMLOS38=$(git rev-parse HEAD)
git reset -q --hard HEAD~1
git replace "$GEHEIM38" "$HARMLOS38" || rot "38: Vorbereitung scheiterte"
pruefe_ab "38 refs/replace" ersatz38 "Regel generic-api-key" "$S_EIGEN" -- origin "$GEHEIM38:refs/heads/ersatz38"
git replace -d "$GEHEIM38" > /dev/null

fall
# 39 die Platzhalter-Ausnahme ist eng: spitze Klammern um einen echten Wert
#    stellen nicht frei (Blindprüfer #115, Nacharbeit 1, Sabotage e)
W39="<Zufall-$(zufall | cut -c1-12)X>"
commit_mit deploy.env "JWT_""SECRET=$W39"
pruefe_ab "39 Platzhalter eng" main "Regel pokecollect-geheimnis-variable" "$W39" -- origin main
git reset -q --hard HEAD~1

fall
# 40 viele Refs auf dem Remote: Die Ausschlüsse sprengten als Argumente ab etwa
#    750 Refs die Befehlszeile, jeder Push scheiterte (Blindprüfer #115,
#    Nacharbeit 1, Probe D)
commit_mit datei.txt "viele Refs"
awk -v s="$(git rev-parse HEAD~1)" 'BEGIN { for (i = 1; i <= 900; i++) printf "create refs/heads/viel/%04d %s\n", i, s }' > "$W/viel.txt"
git --git-dir="$W/remote.git" update-ref --stdin < "$W/viel.txt" || rot "40: Vorbereitung scheiterte"
pruefe_an "40 900 Refs" main "$(git rev-parse HEAD)" -- origin main

fall
# 41 Historie: Nachricht eines inneren Tags, der nur über den äußeren erreichbar
#    ist (Blindprüfer #115, Nacharbeit 1, Probe B und Sabotage c)
neues_repo "$W/h41"
( cd "$W/h41" && git commit -q --allow-empty -m leer &&
  git tag -a innen -m "Zugang: deploy_token = \"$S_EIGEN\"" HEAD &&
  git tag -a aussen -m aussen innen 2> /dev/null && git tag -d innen > /dev/null ) || rot "41: Vorbereitung scheiterte"
historie_pruefe "41 Historie, innere Tag-Nachricht" "$W/h41" 1 "Datei \\(Tag-Nachricht\\)"

fall
# 42 Historie: Commit-Nachricht nur auf einem Nebenzweig, nicht unter HEAD
#    (Blindprüfer #115, Nacharbeit 1, Sabotage d)
neues_repo "$W/h42"
( cd "$W/h42" && git commit -q --allow-empty -m leer && git checkout -q -b neben &&
  git commit -q --allow-empty -m "Zugang: deploy_token = \"$S_EIGEN\"" && git checkout -q main ) || rot "42: Vorbereitung scheiterte"
historie_pruefe "42 Historie, Nachricht auf Nebenzweig" "$W/h42" 1 "Datei \\(Commit-Nachricht\\)"

fall
# 43 Historie: Dateinamen, die die Standardkonfiguration von gitleaks ausnimmt
#    (Bilder, PDF, Sperrdateien, *gitleaks.toml) — über die Standardeingabe hat
#    keine Zeile einen Pfad (Blindprüfer #115, Nacharbeit 1, Probe H1)
neues_repo "$W/h43"
for f in bild.svg doku.pdf web/package-lock.json notiz-gitleaks.toml; do
  ( cd "$W/h43" && mkdir -p "$(dirname "$f")" && printf 'deploy_token = "%s"\n' "$S_EIGEN" > "$f" &&
    git add "$f" && git commit -q -m "$f" ) || rot "43: Vorbereitung scheiterte ($f)"
done
historie_pruefe "43 Historie, ausgenommene Dateinamen" "$W/h43" 1 "Regel generic-api-key"
for f in bild.svg doku.pdf web/package-lock.json notiz-gitleaks.toml; do
  grep -q "Datei $f\$" "$W/aus.txt" && ok || rot "43: kein Fund in $f"
done

# Pfade in git-Konfigurationswerten in der Form, die git selbst sieht: Unter Git
# Bash schreibt die Shell /tmp/… nur in Argumenten um, nicht im Schlüssel
# `url.<…>.insteadOf` — ohne cygpath passten Schlüssel und Wert nicht
# zusammen. Unter Linux (CI) gibt es kein cygpath; dort ist $W schon richtig.
WM=$(cygpath -m "$W" 2>/dev/null) || WM=$W

fall
# 44 pushInsteadOf und insteadOf verkettet: git pusht an ziel44, ls-remote auf
#    dieselbe URL fragte über die insteadOf-Regel spiegel44, das den Commit
#    kennt — er wäre ausgeschlossen worden (Blindprüfer #115, Nacharbeit 2,
#    Fund A; #148)
for r in hol44 ziel44 spiegel44; do git init -q --bare "$WM/$r.git" || rot "44: Vorbereitung scheiterte ($r)"; done
git checkout -q -b privat44
commit_mit privat44.env "deploy_token = \"$S_EIGEN\""
git push -q --no-verify "$WM/spiegel44.git" privat44 || rot "44: Vorbereitung scheiterte (spiegel44)"
git remote add drei "$WM/hol44.git" || rot "44: Vorbereitung scheiterte (remote)"
git config "url.$WM/ziel44.git.pushInsteadOf" "$WM/hol44.git"
git config "url.$WM/spiegel44.git.insteadOf" "$WM/ziel44.git"
[ "$(git ls-remote --get-url "$WM/ziel44.git")" = "$WM/spiegel44.git" ] && ok || rot "44: insteadOf-Regel greift nicht (Probe prüft nichts)"
git push drei privat44 > "$W/aus.txt" 2>&1
rc=$?
[ "$rc" -ne 0 ] && ok || rot "44 Umlenkung: Push gelang (erwartet: abgelehnt)"
git --git-dir="$WM/ziel44.git" rev-parse -q --verify refs/heads/privat44 > /dev/null && rot "44 Umlenkung: Zweig kam am Ziel an" || ok
grep -q "Regel generic-api-key" "$W/aus.txt" && ok || { rot "44 Umlenkung: Meldung fehlt"; sed 's/^/    | /' "$W/aus.txt"; }
grep -q "lenkt die Abfrage des Ziels um" "$W/aus.txt" && ok || rot "44 Umlenkung: Hinweis auf die Umlenkung fehlt"
grep -qF -- "$S_EIGEN" "$W/aus.txt" && rot "44 Umlenkung: geheimer Wert steht in der Ausgabe" || ok
git config --unset "url.$WM/ziel44.git.pushInsteadOf"
git config --unset "url.$WM/spiegel44.git.insteadOf"
git remote remove drei
git checkout -q main && git branch -q -D privat44
# ohne Umlenkung: der gewöhnliche Weg über ls-remote, kein Hinweis
commit_mit datei.txt "sauber 44"
pruefe_an "44 ohne Umlenkung" main "$(git rev-parse HEAD)" -- origin main
grep -q "lenkt die Abfrage" "$W/aus.txt" && rot "44 ohne Umlenkung: Hinweis erscheint grundlos" || ok

fall
# 45 Die Konfiguration des Nutzers ändert den Patch nicht: log.showRoot=false
#    unterdrückte den Diff des Wurzel-Commits eines verwaisten Zweigs,
#    diff.noprefix verschob den Dateinamen in der Meldung (Blindprüfer #115,
#    Nacharbeit 2, Fund B; #148)
git config log.showRoot false
git config diff.noprefix true
git config diff.mnemonicPrefix true
git config diff.relative true
git checkout -q --orphan wurzel45
printf 'deploy_token = "%s"\n' "$S_EIGEN" > geheim45.env
git add -A && git commit -q -m "Wurzel 45" || rot "45: Vorbereitung scheiterte"
pruefe_ab "45 Wurzel-Commit, Nutzer-Konfiguration" wurzel45 "Datei geheim45\\.env\$" "$S_EIGEN" -- origin wurzel45
for k in log.showRoot diff.noprefix diff.mnemonicPrefix diff.relative; do git config --unset "$k"; done
git checkout -q -f main && git branch -q -D wurzel45 && rm -f geheim45.env

fall
# 46 Historie: Refs außerhalb von refs/heads und refs/tags (die CI holt refs/*;
#    #148) — ein annotierter Tag unter einem anderen Namen bringt seine
#    Nachricht mit, eine Notiz wird gescannt (das galt schon vor #148 über
#    --all; der Fall hält es fest), ein Ref auf einen Blob wird
#    abgelehnt
neues_repo "$W/h46a"
( cd "$W/h46a" && git commit -q --allow-empty -m leer &&
  git tag -a tmp46 -m "Zugang: deploy_token = \"$S_EIGEN\"" &&
  git update-ref refs/probe/t46 "$(git rev-parse tmp46)" && git tag -d tmp46 > /dev/null ) || rot "46a: Vorbereitung scheiterte"
historie_pruefe "46a Historie, Tag unter refs/probe" "$W/h46a" 1 "Datei \\(Tag-Nachricht\\)"
neues_repo "$W/h46b"
( cd "$W/h46b" && git commit -q --allow-empty -m leer &&
  git notes add -m "Zugang: deploy_token = \"$S_EIGEN\"" HEAD ) || rot "46b: Vorbereitung scheiterte"
historie_pruefe "46b Historie, Notiz" "$W/h46b" 1 "Regel generic-api-key"
neues_repo "$W/h46c"
( cd "$W/h46c" && git commit -q --allow-empty -m leer &&
  git update-ref refs/probe/b46 "$(git hash-object -w "$W/blob.txt")" ) || rot "46c: Vorbereitung scheiterte"
historie_pruefe "46c Historie, Ref auf Blob" "$W/h46c" 2 "Werkzeugfehler.*refs/probe/b46 zeigt auf ein blob"

fall
# 47 i18n.logOutputEncoding=UTF-16: git kodierte die Marken um, alle
#    Commit-Nachrichten fielen aus dem Patch, und ein Geheimnis nur in der
#    Nachricht ging hinaus (Blind- und Gegenprüfer #148, gemessen)
git config i18n.logOutputEncoding UTF-16
git commit -q --allow-empty -m "Zugang: deploy_token = \"$S_EIGEN\""
pruefe_ab "47 Kodierung UTF-16" main "Datei \\(Commit-Nachricht\\)" "$S_EIGEN" -- origin main
git config --unset i18n.logOutputEncoding
git reset -q --hard HEAD~1

fall
# 48 diff.relative und Aufruf aus einem Unterordner: ohne --no-relative zeigte
#    git log nur Änderungen unter dem Unterordner (Blind- und Gegenprüfer #148:
#    Fall 45 läuft in der Wurzel und sah das nicht)
git config diff.relative true
mkdir -p unter48
commit_mit geheim48.env "deploy_token = \"$S_EIGEN\""
( cd unter48 && sh ../scripts/geheimnis-scan.sh bereich -1 HEAD ) > "$W/aus.txt" 2>&1
rc=$?
[ "$rc" -eq 1 ] && ok || { rot "48 Unterordner: Exit $rc statt 1"; sed 's/^/    | /' "$W/aus.txt"; }
grep -q "Datei geheim48\\.env\$" "$W/aus.txt" && ok || rot "48 Unterordner: Fund in geheim48.env fehlt"
grep -qF -- "$S_EIGEN" "$W/aus.txt" && rot "48 Unterordner: geheimer Wert steht in der Ausgabe" || ok
git config --unset diff.relative
git reset -q --hard HEAD~1 && rm -rf unter48

fall
# 49 Push an eine file://-URL gelingt (Gegenprüfer #148: MSYS_NO_PATHCONV vor
#    `git ls-remote` brach unter Git Bash jeden Push an file:///C:/…)
#    — ein sauberer Commit auf einem Stand, den das Ziel schon hat (die
#    Historie von main trägt absichtlich das Geheimnis aus Fall 8)
git init -q --bare "$WM/datei49.git" || rot "49: Vorbereitung scheiterte"
case $WM in /*) U49="file://$WM/datei49.git" ;; *) U49="file:///$WM/datei49.git" ;; esac
git push -q --no-verify "$U49" main || rot "49: Vorbereitung scheiterte (Stand ablegen)"
commit_mit datei.txt "sauber 49"
git push "$U49" main > "$W/aus.txt" 2>&1
rc=$?
[ "$rc" -eq 0 ] && ok || { rot "49 file-URL: Push abgelehnt (Exit $rc)"; sed 's/^/    | /' "$W/aus.txt"; }
[ "$(git --git-dir="$WM/datei49.git" rev-parse -q --verify refs/heads/main)" = "$(git rev-parse HEAD)" ] && ok || rot "49 file-URL: main kam nicht an"

fall
# 50 Historie: Ein innerer Tag, der auch selbst unter einem Ref steht, wird
#    einmal gelesen und einmal gemeldet (Gegenprüfer #148: zweimal)
neues_repo "$W/h50"
( cd "$W/h50" && git commit -q --allow-empty -m leer &&
  git tag -a innen50 -m "Zugang: deploy_token = \"$S_EIGEN\"" &&
  git tag -a aussen50 -m aussen innen50 2> /dev/null ) || rot "50: Vorbereitung scheiterte"
historie_pruefe "50 Historie, innerer Tag doppelt erreichbar" "$W/h50" 1 "Datei \\(Tag-Nachricht\\)"
[ "$(grep -c "Datei (Tag-Nachricht)" "$W/aus.txt")" -eq 1 ] && ok || rot "50: Tag-Nachricht nicht genau einmal gemeldet ($(grep -c "Datei (Tag-Nachricht)" "$W/aus.txt"))"

# roh_commit <kodierung|-> <nachrichtsdatei>: ein Commit auf HEAD des aktuellen
# Repos mit `encoding`-Kopf (bei "-" ohne) und den Rohbytes der Datei als
# Nachricht (git commit würde sie umkodieren oder ablehnen); schreibt die SHA
# nach stdout. --literally: git lehnt sonst NUL in der Nachricht ab.
roh_commit() {
  {
    printf 'tree %s\nparent %s\n' "$(git rev-parse 'HEAD^{tree}')" "$(git rev-parse HEAD)"
    printf 'author Probe <probe@example.invalid> 1700000000 +0000\n'
    printf 'committer Probe <probe@example.invalid> 1700000000 +0000\n'
    [ "$1" = - ] || printf 'encoding %s\n' "$1"
    printf '\n'
    cat "$2"
  } | git hash-object -t commit -w --literally --stdin
}
# repo_mit <verzeichnis> <kodierung|-> <nachrichtsdatei>: frisches Repo mit einem
# Anfangs-Commit und darüber dem Roh-Commit
repo_mit() {
  neues_repo "$1"
  ( cd "$1" && git commit -q --allow-empty -m leer && X=$(roh_commit "$2" "$3") && git reset -q --hard "$X" ) \
    || rot "Vorbereitung scheiterte ($1)"
}
# commit_roh <nachrichtsdatei>: Commit mit CRLF/verbatim-Nachricht im aktuellen Repo
commit_roh() { git commit -q --allow-empty --cleanup=verbatim -F "$1"; }

fall
# 51 Falsch beschriftete Nachricht (#149): ASCII-Bytes mit `encoding UTF-16LE`
#    im Kopf. GEMESSEN (git 2.55.0.windows.3): `%B` ist bei GERADER Länge leer
#    (git wandelt Bytepaare in Zeichen, die es nicht ausgeben kann), bei
#    ungerader gab es die Rohbytes — je nach git-Version kann das kippen. Der
#    Scan liest roh: GERADE Länge → Fund (die Rohfassung trägt das Geheimnis);
#    UNGERADE Länge → iconv scheitert („unvollständig“), Exit 2, nie grün.
for par in gerade ungerade; do
  printf 'Zugang: deploy_token = "%s"\n' "$S_EIGEN" > "$W/n51.txt"
  if [ "$par" = gerade ]; then soll=0; else soll=1; fi
  [ $(( $(wc -c < "$W/n51.txt") % 2 )) -eq "$soll" ] || printf ' ' >> "$W/n51.txt"
  [ $(( $(wc -c < "$W/n51.txt") % 2 )) -eq "$soll" ] && ok || rot "51 $par: Länge der Nachricht stimmt nicht (Probe prüft nichts)"
  OHNE51=$(git rev-parse HEAD)
  X51=$(roh_commit UTF-16LE "$W/n51.txt") || rot "51 $par: Vorbereitung scheiterte"
  if [ "$par" = gerade ]; then
    [ -z "$(git log -1 --format=%B --encoding=UTF-8 "$X51")" ] && ok || rot "51 gerade: %B ist nicht leer (Probe prüft nichts)"
    muster='Datei \(Commit-Nachricht\)'; hrc=1
  else
    muster='Commit [0-9a-f]+: Nachricht nicht prüfbar'; hrc=2
  fi
  git reset -q --hard "$X51"
  pruefe_ab "51 UTF-16LE $par, Push" main "$muster" "$S_EIGEN" -- origin main
  git reset -q --hard "$OHNE51"
  repo_mit "$W/h51$par" UTF-16LE "$W/n51.txt"
  historie_pruefe "51 UTF-16LE $par, Historie" "$W/h51$par" "$hrc" "$muster"
done

fall
# 52 ISO-8859-1 mit Umlaut (#149, Gegenprobe): wird gelesen, kein Abbruch, kein
#    Fehlalarm; mit Geheimnis in derselben Nachricht wird der Push abgelehnt.
printf 'Pr\344fung der Sch\366nheit\n' > "$W/n52a.txt"
X52=$(roh_commit ISO-8859-1 "$W/n52a.txt") || rot "52: Vorbereitung scheiterte"
git reset -q --hard "$X52"
pruefe_an "52a ISO-8859-1 sauber" main "$X52" -- origin main
grep -q "Werkzeugfehler" "$W/aus.txt" && rot "52a: Werkzeugfehler in der Ausgabe" || ok
printf 'Pr\344fung: deploy_token = "%s"\n' "$S_EIGEN" > "$W/n52b.txt"
X52B=$(roh_commit ISO-8859-1 "$W/n52b.txt") || rot "52b: Vorbereitung scheiterte"
git reset -q --hard "$X52B"
pruefe_ab "52b ISO-8859-1 mit Geheimnis" main "Datei \\(Commit-Nachricht" "$S_EIGEN" -- origin main
git reset -q --hard "$X52"

fall
# 53 Echte Kodierungen (#149, NA1): Nachricht mit Geheimnis wirklich in UTF-16LE,
#    UTF-16BE, UTF-32LE, IBM037 (EBCDIC) — im Rohtext steht der Wert nirgends
#    lesbar (NUL dazwischen bzw. EBCDIC), `%B` liefert bei NUL nur bis dorthin.
#    Der Scan wandelt per iconv nach UTF-8 um und scannt diese Fassung („…,
#    umgewandelt“): Fund. Voraussetzung der Probe: iconv kann die Kodierung.
for enc in UTF-16LE UTF-16BE UTF-32LE IBM037; do
  printf 'Zugang: deploy_token = "%s"\n' "$S_EIGEN" | iconv -f UTF-8 -t "$enc" > "$W/n53.bin" 2> /dev/null \
    && ok || rot "53 $enc: iconv kann die Kodierung nicht (Probe prüft nichts)"
  grep -qF -- "$S_EIGEN" "$W/n53.bin" && rot "53 $enc: Wert steht lesbar in den Rohbytes (Probe prüft nichts)" || ok
  repo_mit "$W/h53$enc" "$enc" "$W/n53.bin"
  historie_pruefe "53 $enc, Historie" "$W/h53$enc" 1 "Datei \\(Commit-Nachricht, umgewandelt\\)"
done
printf 'Zugang: deploy_token = "%s"\n' "$S_EIGEN" | iconv -f UTF-8 -t UTF-16LE > "$W/n53p.bin"
OHNE53=$(git rev-parse HEAD)
X53=$(roh_commit UTF-16LE "$W/n53p.bin") || rot "53: Vorbereitung scheiterte (Push)"
git reset -q --hard "$X53"
pruefe_ab "53 UTF-16LE, Push" main "Datei \\(Commit-Nachricht, umgewandelt\\)" "$S_EIGEN" -- origin main
git reset -q --hard "$OHNE53"

fall
# 54 Nicht prüfbar → Exit 2, nie grün (#149, NA1): unbekannte Kodierung mit
#    UTF-16-Bytes (X-UNKNOWN), NUL ohne Kodierungs-Kopf, ungültiges UTF-8 ohne
#    Kopf, ein Tag mit ungültigem UTF-8 in der Nachricht.
printf 'Zugang: deploy_token = "%s"\n' "$S_EIGEN" | iconv -f UTF-8 -t UTF-16LE > "$W/n54a.bin"
repo_mit "$W/h54a" X-UNKNOWN "$W/n54a.bin"
historie_pruefe "54a unbekannte Kodierung, Historie" "$W/h54a" 2 "Commit [0-9a-f]+: Nachricht nicht prüfbar"
printf 'ab\000cd Zugang: deploy_token = "%s"\n' "$S_EIGEN" > "$W/n54b.bin"
repo_mit "$W/h54b" - "$W/n54b.bin"
historie_pruefe "54b NUL ohne Kopf, Historie" "$W/h54b" 2 "Commit [0-9a-f]+: Nachricht nicht prüfbar"
printf 'Pr\344fung\n' > "$W/n54c.bin"
repo_mit "$W/h54c" - "$W/n54c.bin"
historie_pruefe "54c ungültiges UTF-8 ohne Kopf, Historie" "$W/h54c" 2 "Commit [0-9a-f]+: Nachricht nicht prüfbar"
neues_repo "$W/h54d"
( cd "$W/h54d" && git commit -q --allow-empty -m leer && printf 'object %s\ntype commit\ntag t54\ntagger P <p@e.invalid> 1700000000 +0000\n\nPr\344fung\n' "$(git rev-parse HEAD)" \
    | git hash-object -t tag -w --literally --stdin > "$W/t54.sha" && git update-ref refs/tags/t54 "$(cat "$W/t54.sha")" ) \
  || rot "54d: Vorbereitung scheiterte"
historie_pruefe "54d Tag mit ungültigem UTF-8, Historie" "$W/h54d" 2 "Tag [0-9a-f]+: Nachricht nicht prüfbar"
OHNE54=$(git rev-parse HEAD)
X54=$(roh_commit - "$W/n54b.bin") || rot "54: Vorbereitung scheiterte (Push)"
git reset -q --hard "$X54"
pruefe_ab "54 NUL ohne Kopf, Push" main "Commit [0-9a-f]+: Nachricht nicht prüfbar" "$S_EIGEN" -- origin main
git reset -q --hard "$OHNE54"

fall
# 55 CRLF-Nachrichten (#149, NA1): gawk unter Git Bash las im Textmodus und
#    entfernte \r vor \n — die Byte-Zählung des Rohlesens rutschte je CRLF um
#    eins, `historie` endete mit „Objekt … lässt sich nicht lesen“ oder las
#    den falschen Commit. Echte CRLF-Nachrichten (git commit --cleanup=verbatim)
#    als neuester, mittlerer und ältester Commit, das Geheimnis in einem
#    anderen Commit der Historie → Fund, kein Abbruch.
printf 'Zugang: deploy_token = "%s"\n' "$S_EIGEN" > "$W/geheim55.txt"
printf 'eins\r\nzwei\r\ndrei\r\nvier\r\nfuenf\r\n' > "$W/crlf55.txt"
neues_repo "$W/h55a"   # CRLF neuester, Geheimnis älter
( cd "$W/h55a" && commit_roh "$W/geheim55.txt" && commit_roh "$W/crlf55.txt" ) || rot "55a: Vorbereitung scheiterte"
historie_pruefe "55a CRLF neuester Commit, Historie" "$W/h55a" 1 "Datei \\(Commit-Nachricht\\)"
neues_repo "$W/h55b"   # CRLF mittlerer, Geheimnis älter, neuester sauber
( cd "$W/h55b" && commit_roh "$W/geheim55.txt" && commit_roh "$W/crlf55.txt" && git commit -q --allow-empty -m neu ) || rot "55b: Vorbereitung scheiterte"
historie_pruefe "55b CRLF mittlerer Commit, Historie" "$W/h55b" 1 "Datei \\(Commit-Nachricht\\)"
neues_repo "$W/h55c"   # CRLF ältester, Geheimnis neuer
( cd "$W/h55c" && commit_roh "$W/crlf55.txt" && commit_roh "$W/geheim55.txt" ) || rot "55c: Vorbereitung scheiterte"
historie_pruefe "55c CRLF ältester Commit, Historie" "$W/h55c" 1 "Datei \\(Commit-Nachricht\\)"
# Blindprüfer-Probe: neuerer Commit mit k=5 CRLF, älterer mit gefälschter
# Kopfzeile `<x> commit <n>` — nichts darf sich verschieben
printf 'xxxxx\n%s commit 1\nyyyyy\nZugang: deploy_token = "%s"\n' "$(printf '%040d' 7)" "$S_EIGEN" > "$W/fake55.txt"
neues_repo "$W/h55d"
( cd "$W/h55d" && commit_roh "$W/fake55.txt" && commit_roh "$W/crlf55.txt" ) || rot "55d: Vorbereitung scheiterte"
historie_pruefe "55d gefälschte Kopfzeile, Historie" "$W/h55d" 1 "Datei \\(Commit-Nachricht\\)"
# einzelnes \r ohne \n
printf 'a\rb\rc\rd\re\r\n' > "$W/cr55.txt"
neues_repo "$W/h55e"
( cd "$W/h55e" && commit_roh "$W/geheim55.txt" && commit_roh "$W/cr55.txt" ) || rot "55e: Vorbereitung scheiterte"
historie_pruefe "55e einzelnes CR, Historie" "$W/h55e" 1 "Datei \\(Commit-Nachricht\\)"
# Push-Bereich (Hook-Weg) mit CRLF-Commit über dem Geheimnis
OHNE55=$(git rev-parse HEAD)
commit_roh "$W/geheim55.txt" && commit_roh "$W/crlf55.txt" || rot "55f: Vorbereitung scheiterte"
pruefe_ab "55f CRLF im Push-Bereich" main "Datei \\(Commit-Nachricht\\)" "$S_EIGEN" -- origin main
git reset -q --hard "$OHNE55"

fall
# 56 scripts/fremd-pruefen.sh schottet git ab (#154, NA1/NA2). Ohne Docker und
#    ohne fremden PR; die Blöcke des Skripts (zwischen den Marken
#    GIT-ABSCHOTTUNG, GIT-SAUBER, EXIT-LOGIK) werden isoliert ausgeführt.
#    a) GIT-ABSCHOTTUNG: alle GIT_*-Variablen weg, NOSYSTEM/GLOBAL gesetzt.
#    b) GIT-SAUBER: git_sauber (env -i, Positivliste) — Ein fremdes
#       GIT_CONFIG_GLOBAL, $XDG_CONFIG_HOME/git/config, $HOME/.gitconfig, die
#       Kleinbuchstaben-Fassungen (Git für Windows liest die Umgebung ohne
#       Rücksicht auf Groß-/Kleinschreibung: git_dir, git_config_count/key/value,
#       Git_Dir), GIT_CONFIG_PARAMETERS und die globale Attributdatei
#       ($XDG_CONFIG_HOME/git/attributes, $HOME/.config/git/attributes mit
#       export-ignore) dürfen weder einen Filter auf dem Host laufen lassen noch
#       ein anderes Repo lesen noch eine Datei aus dem Auszug nehmen. Je Weg
#       zuerst die Voraussetzung „mit nacktem git wirkt es“ (sonst ist die Probe
#       blind; bei den Kleinbuchstaben nur dort, wo die Umgebung Groß/klein
#       nicht trennt — Windows), dann „über git_sauber wirkt es nicht“.
#    c) EXIT-LOGIK: Exit 5 wird zu 1, sobald fremder Code gelaufen ist (S5).
FP="$QUELLE/scripts/fremd-pruefen.sh"
sed -n '/^# GIT-ABSCHOTTUNG-ANFANG/,/^# GIT-ABSCHOTTUNG-ENDE/p' "$FP" > "$W/block56.sh" 2> /dev/null
sed -n '/^# GIT-SAUBER-ANFANG/,/^# GIT-SAUBER-ENDE/p' "$FP" > "$W/sauber56.sh" 2> /dev/null
sed -n '/^# EXIT-LOGIK-ANFANG/,/^# EXIT-LOGIK-ENDE/p' "$FP" > "$W/exit56.sh" 2> /dev/null
for b in block56 sauber56 exit56; do [ -s "$W/$b.sh" ] && ok || rot "56: Block $b in $FP nicht gefunden"; done
mp56() { if command -v cygpath > /dev/null 2>&1; then cygpath -m "$1"; else printf '%s' "$1"; fi; }
neues_repo "$W/r56"
( cd "$W/r56" && printf 'hallo\n' > a.txt && git add a.txt && git commit -q -m x ) || rot "56: Vorbereitung scheiterte"
neues_repo "$W/f56"
( cd "$W/f56" && printf 'fremd\n' > b.txt && git add b.txt && git commit -q -m FREMD ) || rot "56: Vorbereitung scheiterte (fremdes Repo)"
W56=$(mp56 "$W")
printf '*.txt filter=sonde\n' > "$W/attr56"
printf '#!/bin/sh\necho gelaufen >> "%s/marker56"\ncat\n' "$W56" > "$W/sm56.sh"
printf '[core]\n\tattributesFile = %s/attr56\n[filter "sonde"]\n\tsmudge = sh %s/sm56.sh\n\tclean = cat\n' "$W56" "$W56" > "$W/cfg56"
mkdir -p "$W/xdg56/git" "$W/home56" "$W/xdgA56/git" "$W/homeA56/.config/git" "$W/leer56"
cp "$W/cfg56" "$W/xdg56/git/config" && cp "$W/cfg56" "$W/home56/.gitconfig"
printf 'a.txt export-ignore\n' > "$W/xdgA56/git/attributes"
printf 'a.txt export-ignore\n' > "$W/homeA56/.config/git/attributes"
LEER_GIT="$W/leer56"
# eff56 <art> <git|sauber> <VAR=wert …>: 0 = die Wirkung trat ein
#   filter: der Filter lief (Marker); log: git las ein ANDERES Repo; fehlt: a.txt fehlt im Auszug
eff56() {
  art=$1 wie=$2; shift 2
  rm -f "$W/marker56"
  (
    cd "$W/r56" || exit 2
    # XDG_CONFIG_HOME weg: Auf den GitHub-Runnern ist sie gesetzt, dann liest
    # git die Attributdatei dort und nicht unter $HOME/.config (#158 Gate P rot).
    unset GIT_CONFIG_GLOBAL GIT_CONFIG_NOSYSTEM XDG_CONFIG_HOME
    export "$@"
    if [ "$wie" = sauber ]; then . "$W/sauber56.sh"; G=git_sauber; else G=git; fi
    case $art in
      filter) $G archive HEAD > /dev/null 2>&1; [ -e "$W/marker56" ] ;;
      log)    [ "$($G -C "$W56/r56" log -1 --format=%s 2> /dev/null)" != x ] ;;
      fehlt)  ! $G archive --format=tar HEAD 2> /dev/null | tar -t 2> /dev/null | grep -qx 'a.txt' ;;
    esac
  )
}
# pr56 <name> <Voraussetzung Pflicht 1/0> <art> <VAR=wert …>
pr56() {
  nm=$1 pflicht=$2 art=$3; shift 3
  if eff56 "$art" git "$@"; then ok
  elif [ "$pflicht" = 1 ]; then rot "56 $nm mit nacktem git: keine Wirkung (Probe prüft nichts)"
  else ok; fi
  if eff56 "$art" sauber "$@"; then rot "56 $nm: wirkt trotz git_sauber"; else ok; fi
}
pr56 "GIT_CONFIG_GLOBAL" 1 filter "GIT_CONFIG_GLOBAL=$W56/cfg56"
pr56 "XDG-Konfiguration" 1 filter "XDG_CONFIG_HOME=$(mp56 "$W/xdg56")"
pr56 "HOME/.gitconfig" 1 filter "HOME=$(mp56 "$W/home56")"
pr56 "git_config_* klein" 0 filter git_config_count=2 git_config_key_0=core.attributesfile "git_config_value_0=$W56/attr56" git_config_key_1=filter.sonde.smudge "git_config_value_1=sh $W56/sm56.sh"
pr56 "git_dir klein" 0 log "git_dir=$W56/f56/.git"
pr56 "Git_Dir gemischt" 0 log "Git_Dir=$W56/f56/.git"
pr56 "GIT_DIR groß" 1 log "GIT_DIR=$W56/f56/.git"
pr56 "GIT_CONFIG_PARAMETERS" 1 filter "GIT_CONFIG_PARAMETERS='core.attributesfile'='$W56/attr56' 'filter.sonde.smudge'='sh $W56/sm56.sh'"
pr56 "XDG-Attributdatei export-ignore" 1 fehlt "XDG_CONFIG_HOME=$(mp56 "$W/xdgA56")"
pr56 "HOME-Attributdatei export-ignore" 1 fehlt "HOME=$(mp56 "$W/homeA56")"
# a) alle GIT_*-Variablen weg (nicht nur eine feste Liste)
( cd "$W/r56" && export GIT_QUATSCH_1=a GIT_QUATSCH_2=b GIT_CONFIG_KEY_0=x && . "$W/block56.sh" && env | grep '^GIT_' | sort > "$W/gitvars56.txt"; true )
grep -vx -e 'GIT_CONFIG_NOSYSTEM=1' -e 'GIT_CONFIG_GLOBAL=/dev/null' "$W/gitvars56.txt" > "$W/gitrest56.txt"
[ ! -s "$W/gitrest56.txt" ] && ok || rot "56: GIT_*-Variablen übrig: $(cat "$W/gitrest56.txt" | tr '\n' ' ')"
grep -qx 'GIT_CONFIG_NOSYSTEM=1' "$W/gitvars56.txt" && grep -qx 'GIT_CONFIG_GLOBAL=/dev/null' "$W/gitvars56.txt" && ok || rot "56: GIT_CONFIG_NOSYSTEM/GLOBAL nicht gesetzt"
# kein nacktes git im Skript außer in git_sauber (Zeilen, die mit git beginnen oder nach Leerraum/Klammer/$( stehen)
grep -nE '(^|[;&|(`]|\$\(|\s)git ' "$FP" | grep -vE '^[0-9]+:\s*#' | grep -vE 'git -c core\.attributesFile=/dev/null' | grep -vE '(fehler|echo|printf) .*git ' > "$W/nackt56.txt"
[ ! -s "$W/nackt56.txt" ] && ok || rot "56: nacktes git im Skript: $(head -3 "$W/nackt56.txt" | tr '\n' ' ')"
# c) Exit 5 → 1 nach dem Start fremden Codes
exit_rc() { ( . "$W/exit56.sh"; eval "$1"; fehler x "$2" ) > /dev/null 2>&1; echo $?; }
[ "$(exit_rc 'true' 5)" = 5 ] && ok || rot "56: Exit 5 vor dem Start fremden Codes ist nicht 5"
[ "$(exit_rc 'FREMD_GESTARTET=1' 5)" = 1 ] && ok || rot "56: Exit 5 nach dem Start fremden Codes ist nicht 1"
[ "$(exit_rc 'FREMD_GESTARTET=1' 2)" = 2 ] && ok || rot "56: Exit 2 nach dem Start fremden Codes ist nicht 2"
[ "$(exit_rc 'FREMD_GESTARTET=1' 4)" = 4 ] && ok || rot "56: Exit 4 nach dem Start fremden Codes ist nicht 4"

fall
# 57 EINE Entscheidung je Commit (#149, NA2): Der Kodierungs-Kopf wird einmal
#    gelesen und normalisiert (Leerraum außen weg, Groß/klein und Bindestrich
#    egal). Zwei Parser entschieden „UTF-8 “ mit Leerraum verschieden — awk
#    „anders kodiert“, `read` „UTF-8“ — UTF-16LE und IBM037 mit Geheimnis liefen
#    grün. Erwartung je Fall: Fund oder „nicht prüfbar“, nie grün.
#    Dazu (S2) die Fassung OHNE NUL: UTF-16LE-Bytes mit Kopf UTF-16BE oder
#    UTF-16 ohne BOM wandeln fehlerfrei in Kauderwelsch — der Wert steht nur
#    ohne NUL lesbar da. Und (S3) ein CR im Kopf verschiebt den Rumpf nicht.
hist57() {  # <name> <Kopfwert> <Zielkodierung der Bytes> <erwarteter Exit>
  printf 'Zugang: deploy_token = "%s"\n' "$S_EIGEN" | iconv -f UTF-8 -t "$3" > "$W/n57.bin" 2> /dev/null && ok \
    || rot "57 $1: iconv kann $3 nicht (Probe prüft nichts)"
  repo_mit "$W/h57$1" "$2" "$W/n57.bin"
  if [ "$4" = 1 ]; then pat='Datei \(Commit-Nachricht, (umgewandelt|ohne NUL)\)'; else pat='Commit [0-9a-f]+: Nachricht nicht prüfbar'; fi
  historie_pruefe "57 $1, Historie" "$W/h57$1" "$4" "$pat"
}
hist57 a "UTF-8 " UTF-16LE 2
hist57 b " UTF-16LE" UTF-16LE 1
hist57 c "IBM037 " IBM037 1
hist57 d "$(printf 'UTF-16LE\t')" UTF-16LE 1
hist57 e "UTF 16LE" UTF-16LE 2
hist57 f "$(printf 'UTF-16LE\r')" UTF-16LE 1
hist57 g "UTF-16BE" UTF-16LE 1
hist57 h "UTF-16" UTF-16LE 1
hist57 i "utf8  " IBM037 2
hist57 j "UTF-8" UTF-16LE 2
# Push-Bereich (Hook-Weg): UTF-16LE-Bytes unter „UTF-8 “
printf 'Zugang: deploy_token = "%s"\n' "$S_EIGEN" | iconv -f UTF-8 -t UTF-16LE > "$W/n57p.bin"
OHNE57=$(git rev-parse HEAD)
X57=$(roh_commit "UTF-8 " "$W/n57p.bin") || rot "57: Vorbereitung scheiterte (Push)"
git reset -q --hard "$X57"
pruefe_ab "57 UTF-8 mit Leerraum, Push" main "Commit [0-9a-f]+: Nachricht nicht prüfbar" "$S_EIGEN" -- origin main
git reset -q --hard "$OHNE57"

if [ "$PRUEF" -lt "$MINDEST" ]; then
  echo "ROT: nur $PRUEF Prüfungen ausgeführt, mindestens $MINDEST verlangt"
  FEHL=$((FEHL + 1))
fi
if [ "$FAELLE" -lt "$MINDEST_FAELLE" ]; then
  echo "ROT: nur $FAELLE Fälle begonnen, mindestens $MINDEST_FAELLE verlangt"
  FEHL=$((FEHL + 1))
fi
if [ "$FEHL" -ne 0 ]; then
  echo "Geheimnis-Scan-Selbstprobe: $FEHL rot von $PRUEF Prüfungen"
  exit 1
fi
echo "Geheimnis-Scan-Selbstprobe grün: $PRUEF Prüfungen in $FAELLE Fällen"
