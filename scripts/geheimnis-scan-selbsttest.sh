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

MINDEST=235
MINDEST_FAELLE=52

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
