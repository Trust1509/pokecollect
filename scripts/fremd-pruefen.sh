#!/bin/sh
# Fremden Code prüfen, ohne ihn ans Netz zu lassen (#152; Vorlage #125, Teil 2).
#
#   sh scripts/fremd-pruefen.sh gates  <sha>             Backend-Tests, Was-ist-neu, Web-Build/Lint
#   sh scripts/fremd-pruefen.sh stapel <sha> <projekt>   db+api+web für die Tür-Probe
#   sh scripts/fremd-pruefen.sh abbau  <projekt>         Stapel samt Abbildern weg
#
# <sha> ist ein Commit des fremden Stands, VORHER in dieses Repo geholt, z. B.
#   git fetch origin pull/<n>/head:refs/fremd/<n>
# Holen führt nichts aus. NICHT auschecken: Ein Checkout legt fremde Dateien
# in die Arbeitskopie, aus der dieses Skript selbst läuft.
#
# WARUM EIN EIGENES SKRIPT: `scripts/gates.sh` stammt aus dem geprüften Baum.
# Wer es auf einem fremden Stand startet, führt fremden Code auf dem HOST aus
# (Gate P ruft Skripte direkt auf). Dieses Skript läuft aus der EIGENEN,
# vertrauten Arbeitskopie und führt aus dem fremden Stand nichts auf dem Host
# aus — kein Skript, keinen Hook, keine Compose-Datei.
#
# AUSZUG (Abschnitt 0): Das Skript liest den Baum des Commits mit
# `git ls-tree`, BEVOR es etwas auspackt, und bricht ab bei
#   - Symlinks und Submodulen: MSYS-tar legt einen Symlink-Eintrag als KOPIE
#     des Ziels an (gemessen 08.12.2026) — so landeten Host-Dateien im
#     Bau-Kontext oder im Test-Container;
#   - einer `.gitattributes` außer der Wurzel-Datei, und einer Wurzel-Datei,
#     die von HEAD abweicht: Attribute wählen Filter (`filter=lfs`), und
#     `git archive` führt Filter auf dem Host aus;
#   - `node_modules/` und `web/.next/` im Baum: Sie lägen per `COPY . .` über
#     den vertraut installierten Abhängigkeiten.
# Dann packt es selbst in einen Wegwerf-Ordner aus und prüft die Tar-Liste
# zusätzlich auf Link-Einträge.
#
# Fremder Code läuft nur in Containern ohne Weg nach draußen:
#   - Backend-Tests: KEIN Docker-Netz. Das Wegwerf-Postgres läuft mit
#     `--network none`, der Test-Container teilt dessen Netz-Namensraum
#     (`--network container:<db>`): nur `lo`, Postgres auf 127.0.0.1, kein
#     Gateway. Ein `--internal`-Netz reichte nicht: Sein Gateway erreicht
#     Dienste, die in der Docker-VM lauschen (gemessen 08.12.2026 mit einem
#     Lauscher im Host-Netz der VM). App und Tests schreibgeschützt
#     eingehängt, Wurzel-Dateisystem schreibgeschützt, keine Capabilities.
#   - Was-ist-neu (Gate 0) und Web: `--network none` bzw.
#     `docker build --network none` (tsc + next build), danach Lint.
#   - Stapel: api und web baut das Skript ohne Netz; gestartet werden sie über
#     die VERTRAUTEN Compose-Dateien (`docker-compose.smoke.yml` +
#     `docker-compose.fremd.yml`: kein Docker-Netz — db mit `network_mode:
#     none`, api und web in dessen Namensraum; Compose baut und zieht api/web
#     nicht).
# Kein `--internal`-Netz, nirgends: Dessen Gateway erreicht Dienste der
# Docker-VM (gemessen 08.12.2026: Port 111 und ein hoher Port antworteten
# ohne eigenes Zutun, ein Lauscher im Host-Netz der VM ebenso).
# Installiert wird nur aus der vertrauten Kopie: Weicht eine Bau- oder
# Abhängigkeitsdatei ab (Liste VERTRAUT), bricht das Skript ab (Exit 3) — dann
# den Diff LESEN und den Owner fragen. Gebaut wird aus dem VERTRAUTEN
# Dockerfile, geteilt an der Installationszeile (Abschnitt 3).
#
# WAS „GRÜN" HEISST — wenig: Dieses Skript ist eine ABSCHOTTUNG, kein Urteil.
# Jede Prüfung läuft im Prozess des fremden Codes, und der kann ihr Ergebnis
# fälschen: `backend/tests/conftest.py` per `pytest_sessionfinish`, ebenso
# App-Code per `atexit.register(os._exit, 0)` — gemessen: 2 failed, Exit 0
# (Blindprüfer #152 NA1). Ein Ergebnisbericht aus demselben Prozess wäre
# genauso fälschbar. Darum listet das Skript JEDE geänderte Datei; ein Grün
# zählt erst, wenn der GANZE Diff gelesen ist. Rot dagegen ist belastbar.
# Gate P (Prozess-Skripte) läuft hier nicht; deren Änderungen werden gelesen.
#
# NETZPROBE VOR JEDEM LAUF (scripts/fremd-netzprobe.py, Exit 4 bei Abweichung):
#   Selbstprobe im normalen Netz: Internet, Namensauflösung (auch
#     host.docker.internal) und das Heimnetz-Ziel MÜSSEN erreichbar sein —
#     sonst ist die Probe blind.
#   In `--network none`, in `docker build --network none`, im Namensraum der
#     Test-DB und im Namensraum des Stapels: Internet, Namensauflösung, das
#     Heimnetz-Ziel und die Docker-Desktop-Adressen MÜSSEN gesperrt sein;
#     Postgres (bzw. db/api/web im Stapel) auf 127.0.0.1 erreichbar.
# Das Heimnetz-Ziel steht NICHT im Repo (öffentlich): FREMD_PROBE_LAN=host:port
# (ein Dienst im Heimnetz, der im normalen Netz antwortet). Ohne ihn: Exit 2.
#
# Namen: Container und Zwischen-Abbilder tragen eine Lauf-Kennung und
# verschwinden am Ende (auch bei Abbruch). Bleiben dürfen nur die beiden
# Stapel-Abbilder `<projekt>-api`/`-web` samt Stapel bis zum `abbau` — und nur,
# wenn die Messung im Namensraum des Stapels bestand; sonst baut das Skript
# den Stapel selbst ab.
#
# Rechner-Sperre: nimmt der Aufrufer (schwerer Lauf, Schwellen-Inventar).
# Exit: 0 grün · 1 Tests/Bau rot · 2 Aufruf/Auszug · 3 Bau-/Abhängigkeitsdatei weicht ab · 4 Netzprobe
set -eu
export MSYS_NO_PATHCONV=1
# Geerbte GIT_*-Umgebung abschotten (wie scripts/gates.sh, Panel #116): Mit
# einem geerbten GIT_DIR läsen ls-tree, archive und der .gitattributes-
# Vergleich ein ANDERES Repo — gemessen: „keine Filter" gemeldet, der Filter
# lief 215-mal auf dem Host (Blindprüfer #152 NA1).
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY \
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_COMMON_DIR GIT_CEILING_DIRECTORIES \
  GIT_NAMESPACE GIT_CONFIG GIT_CONFIG_PARAMETERS GIT_CONFIG_COUNT 2>/dev/null || true

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
MODUS="${1:-}"

hp() { if command -v cygpath >/dev/null 2>&1; then cygpath -w "$1"; else printf '%s' "$1"; fi; }
fehler() { echo "FEHLER: $1" >&2; exit "${2:-2}"; }
# git.exe bekommt wegen MSYS_NO_PATHCONV keine umgewandelten Pfade — darum
# der Windows-Pfad (gemessen 08.12.2026: `git -C /c/…` fand das Repo nicht).
g() { git -C "$(hp "$ROOT")" "$@"; }

projekt_pruefen() {
  case "$1" in pokecollect-fremd-*) ;; *)
    fehler "<projekt> muss mit pokecollect-fremd- beginnen (nie der Teststand)" ;;
  esac
  case "$1" in *[!a-z0-9-]*) fehler "<projekt> nur aus a-z, 0-9 und '-'" ;; esac
}
compose() {  # $1 = Projekt, Rest = Compose-Befehl; immer die VERTRAUTEN Dateien
  p="$1"; shift
  FREMD_ABBILD_API="$p-api" FREMD_ABBILD_WEB="$p-web" \
    docker compose -p "$p" --project-directory "$(hp "$ROOT")" \
    -f "$(hp "$ROOT/docker-compose.smoke.yml")" -f "$(hp "$ROOT/docker-compose.fremd.yml")" "$@"
}

case "$MODUS" in
  gates|stapel) ;;
  abbau)
    PROJEKT="${2:-}"; projekt_pruefen "$PROJEKT"
    compose "$PROJEKT" down -v --remove-orphans
    docker rmi "$PROJEKT-api" "$PROJEKT-web" >/dev/null 2>&1 || true
    exit 0 ;;
  *) fehler "Aufruf: sh scripts/fremd-pruefen.sh gates <sha> | stapel <sha> <projekt> | abbau <projekt>" ;;
esac

SHA_ARG="${2:-}"
case "$SHA_ARG" in ""|-*) fehler "<sha> fehlt oder beginnt mit '-'" ;; esac
SHA="$(g rev-parse --verify --quiet "$SHA_ARG^{commit}")" \
  || fehler "<sha> '$SHA_ARG' ist hier kein Commit — vorher holen (git fetch …)"
PROJEKT=""
if [ "$MODUS" = stapel ]; then PROJEKT="${3:-}"; projekt_pruefen "$PROJEKT"; fi

# ── Aufräumen: alles mit Lauf-Kennung, auch bei Abbruch ─────────────────────
ID="$(date +%s)-$$"
K="pokecollect-fremd-$ID"           # Präfix für Container und Zwischen-Abbilder
ARBEIT="$(mktemp -d)"
BAUM="$ARBEIT/baum"
DB=""; ABBILDER=""; STAPEL_OFFEN=""
aufraeumen() {
  # Ein Stapel, der nicht bis zur bestandenen Messung kam, läuft nicht weiter.
  if [ -n "$STAPEL_OFFEN" ]; then
    echo "── Stapel $PROJEKT nicht bestätigt — wird abgebaut" >&2
    compose "$PROJEKT" down -v --remove-orphans >/dev/null 2>&1 || true
    docker rmi "$PROJEKT-api" "$PROJEKT-web" >/dev/null 2>&1 || true
  fi
  [ -z "$DB" ] || docker rm -f "$DB" >/dev/null 2>&1 || true
  # shellcheck disable=SC2086
  [ -z "$ABBILDER" ] || docker rmi $ABBILDER >/dev/null 2>&1 || true
  rm -rf "${ARBEIT:?}"
}
trap aufraeumen EXIT
trap 'exit 130' INT TERM

# ── 0. Auszug: erst den Baum lesen, dann selbst auspacken ───────────────────
LISTE="$ARBEIT/ls-tree.txt"
g ls-tree -r --full-tree "$SHA" > "$LISTE"
SCHLECHT="$ARBEIT/schlecht.txt"
awk -F'\t' '{ split($1, k, " ") } k[1]=="120000" || k[1]=="160000" { print "  Link/Submodul: " $2 }' \
  "$LISTE" > "$SCHLECHT"
# Pfade mit ungewöhnlichen Zeichen gibt ls-tree in Anführungszeichen aus — ablehnen.
cut -f2- "$LISTE" | grep -E '^"' | sed 's/^/  Sonderzeichen im Pfad: /' >> "$SCHLECHT" || true
cut -f2- "$LISTE" | grep -E '(^|/)node_modules/|^web/\.next/' \
  | sed 's/^/  Abhängigkeits-\/Bau-Ordner im Baum: /' >> "$SCHLECHT" || true
cut -f2- "$LISTE" | grep -E '/\.gitattributes$' \
  | sed 's/^/  .gitattributes unterhalb der Wurzel: /' >> "$SCHLECHT" || true
wurzel_attr="$(g rev-parse --verify --quiet "$SHA:.gitattributes" || true)"
eigene_attr="$(g rev-parse --verify --quiet "HEAD:.gitattributes" || true)"
[ "$wurzel_attr" = "$eigene_attr" ] || echo "  .gitattributes der Wurzel weicht von HEAD ab" >> "$SCHLECHT"
if [ -s "$SCHLECHT" ]; then
  echo "FEHLER: Der fremde Baum wird nicht ausgepackt:" >&2
  cat "$SCHLECHT" >&2
  echo "        Erst lesen und den Owner fragen." >&2
  exit 2
fi
g archive --format=tar -o "$(hp "$ARBEIT/auszug.tar")" "$SHA" \
  || fehler "git archive scheiterte (z. B. ein unter Windows ungültiger Pfad wie 'a:b.py' oder 'nul')"
tar -tvf "$ARBEIT/auszug.tar" > "$ARBEIT/tar-liste.txt"
if grep -qv '^[-d]' "$ARBEIT/tar-liste.txt"; then
  grep -v '^[-d]' "$ARBEIT/tar-liste.txt" >&2
  fehler "Tar-Auszug enthält Einträge, die keine Datei und kein Ordner sind"
fi
mkdir "$BAUM"
tar -xf "$ARBEIT/auszug.tar" -C "$BAUM"
[ -d "$BAUM/backend/app" ] && [ -d "$BAUM/backend/tests" ] && [ -d "$BAUM/web" ] \
  || fehler "Der Commit ist kein Stand dieses Repos (backend/app, backend/tests, web fehlen)"
echo "✓ Auszug $SHA geprüft (keine Links, keine Filter) und ausgepackt"

# ── 1. Bau- und Abhängigkeitsdateien gleich der vertrauten Kopie ─────────────
VERTRAUT="backend/Dockerfile backend/requirements.txt backend/requirements-dev.txt
backend/.dockerignore web/Dockerfile web/package.json web/package-lock.json
web/.dockerignore web/.npmrc .npmrc docker-compose.smoke.yml docker-compose.fremd.yml"
abweichend=""
for f in $VERTRAUT; do
  if [ -e "$ROOT/$f" ] || [ -e "$BAUM/$f" ]; then
    cmp -s "$ROOT/$f" "$BAUM/$f" 2>/dev/null || abweichend="$abweichend $f"
  fi
done
if [ -n "$abweichend" ]; then
  echo "FEHLER: Bau-/Abhängigkeitsdateien weichen von der vertrauten Kopie ab:$abweichend" >&2
  echo "        Erst den Diff lesen und den Owner fragen — dieser Lauf baut sie nicht." >&2
  exit 3
fi
echo "✓ Bau- und Abhängigkeitsdateien gleich der vertrauten Kopie"

# Jede geänderte Datei kann das Ergebnis fälschen (Kopfkommentar „Was grün
# heißt") — darum alle, nicht nur die Prüf-Konfiguration.
BASIS="$(g merge-base HEAD "$SHA")" || fehler "kein gemeinsamer Vorfahre mit HEAD"
GEAENDERT="$(g diff --name-only "$BASIS" "$SHA")"
melde_geaendert() {
  echo "!! Grün zählt erst nach dem Lesen des GANZEN Diffs ($BASIS..$SHA) —"
  echo "   fremder Code kann jedes Prüfergebnis fälschen. Geänderte Dateien:"
  if [ -n "$GEAENDERT" ]; then printf '%s\n' "$GEAENDERT" | sed 's/^/     /'; else echo "     (keine)"; fi
}
melde_geaendert

# ── 2. Netzprobe ────────────────────────────────────────────────────────────
LAN="${FREMD_PROBE_LAN:-}"
case "$LAN" in *:*) ;; *)
  fehler "FREMD_PROBE_LAN=host:port fehlt (ein Dienst im Heimnetz; steht bewusst nicht im Repo)" ;;
esac
PROBE="$(hp "$ROOT/scripts/fremd-netzprobe.py")"
PY=python:3.12-slim
GESPERRT="schnittstellen=nur-lo gesperrt=1.1.1.1:443 gesperrt=8.8.8.8:53 aufloesung-gesperrt=github.com
aufloesung-gesperrt=host.docker.internal aufloesung-gesperrt=gateway.docker.internal
gesperrt=192.168.65.254:80 gesperrt=192.168.65.254:2375 gesperrt=172.17.0.1:2375
gesperrt=$LAN"
# Das Heimnetz-Ziel erscheint in keiner Ausgabe (Protokolle landen gern in
# öffentlichen Issues): Probe-Ausgaben gehen erst in eine Datei, dann maskiert
# auf den Schirm. Fester Text statt Muster: awk index() kennt keine Regex.
maskiert() { awk -v z="$LAN" '{ while ((i = index($0, z)) > 0) $0 = substr($0, 1, i-1) "<heimnetz>" substr($0, i+length(z)); print }' "$1"; }
probe() {  # $1 = Bezeichnung, Rest = docker-run-Optionen vor dem Abbild; Ziele in $ZIELE
  bez="$1"; shift
  echo "── Netzprobe: $bez"
  pst=0
  # shellcheck disable=SC2086
  docker run --rm "$@" -v "$PROBE:/probe.py:ro" "$PY" python3 -I -S /probe.py $ZIELE \
    > "$ARBEIT/probe.txt" 2>&1 || pst=$?
  maskiert "$ARBEIT/probe.txt"
  [ "$pst" -eq 0 ] || { echo "FEHLER: Netzprobe '$bez' weicht ab — Lauf abgebrochen" >&2; exit 4; }
}
ZIELE="schnittstellen=mehr-als-lo erreichbar=1.1.1.1:443 aufloesung-erreichbar=github.com
aufloesung-erreichbar=host.docker.internal erreichbar=$LAN"
probe "Selbstprobe im normalen Netz (muss erreichbar melden)"
ZIELE="$GESPERRT"
probe "--network none" --network none
echo "── Netzprobe: docker build --network none"
mkdir "$ARBEIT/probe-bau"
cp "$ROOT/scripts/fremd-netzprobe.py" "$ARBEIT/probe-bau/probe.py"
# shellcheck disable=SC2086
printf 'FROM %s\nCOPY probe.py /probe.py\nRUN python3 -I -S /probe.py %s\n' "$PY" "$(echo $GESPERRT)" \
  > "$ARBEIT/probe-bau/Dockerfile"
ABBILDER="$ABBILDER $K-probe"
st=0
docker build -q --no-cache --network none -t "$K-probe" "$(hp "$ARBEIT/probe-bau")" \
  > "$ARBEIT/probe-bau.txt" 2>&1 || st=$?
[ "$st" -eq 0 ] || { maskiert "$ARBEIT/probe-bau.txt" >&2
  echo "FEHLER: Netzprobe im Bau weicht ab — Lauf abgebrochen" >&2; exit 4; }
echo "ok   alle Ziele im Bau gesperrt"

# ── 3. Abhängigkeiten aus der VERTRAUTEN Kopie (mit Netz) ───────────────────
# Das vertraute Dockerfile wird an der Installationszeile geteilt: Der Kopf
# (bis einschließlich Installation) baut aus der vertrauten Kopie ein eigenes
# Abbild, mit Netz. Der Rest läuft auf dem fremden Baum OHNE Netz, mit
# `FROM <dieses Abbild>` statt der ersten Zeile. Ein Cache-Treffer reicht
# nicht: Bei BuildKit gehört `--network none` zum Schlüssel eines RUN-Schritts,
# der vorgebaute Schritt träfe nie (gemessen 08.12.2026: npm ci und apt-get
# liefen im Bau ohne Netz erneut und scheiterten).
teilung_pruefen() {  # $1 = Unterordner, $2 = Muster: genau EINE Installationszeile, Zeile 1 = FROM
  n="$(grep -c "$2" "$ROOT/$1/Dockerfile" || true)"
  [ "$n" = 1 ] || fehler "$1/Dockerfile: Muster '$2' trifft $n Zeilen statt einer — Teilung unklar"
  sed -n '1p' "$ROOT/$1/Dockerfile" | grep -q '^FROM ' || fehler "$1/Dockerfile: Zeile 1 ist kein FROM"
}
vorbauen() {  # $1 = Unterordner, $2 = Muster der Installationszeile, $3 = Kurzname
  teilung_pruefen "$1" "$2"
  ABBILDER="$ABBILDER $K-deps-$3"
  sed "/$2/q" "$ROOT/$1/Dockerfile" \
    | docker build -q -t "$K-deps-$3" -f - "$(hp "$ROOT/$1")" >/dev/null
}
fremd_bauen() {  # $1 Unterordner, $2 Muster, $3 Kurzname, $4 Abbild, Rest: docker-build-Optionen
  sub="$1"; muster="$2"; kurz="$3"; tag="$4"; shift 4
  erste="$(sed -n '1p' "$ROOT/$sub/Dockerfile")"
  stufe=""
  case "$erste" in *" AS "*) stufe=" AS ${erste##* AS }" ;; esac
  { printf 'FROM %s-deps-%s%s\n' "$K" "$kurz" "$stufe"
    sed "1,/$muster/d" "$ROOT/$sub/Dockerfile"; } \
    | docker build -q --network none -t "$tag" "$@" -f - "$(hp "$BAUM/$sub")" >/dev/null
}
echo "── Abhängigkeiten aus der vertrauten Kopie vorbauen"
vorbauen backend '^RUN pip install' api
vorbauen web '^RUN npm ci' web

if [ "$MODUS" = stapel ]; then
  echo "── Stapel-Abbilder aus dem fremden Stand ohne Netz bauen"
  STAPEL_OFFEN=1
  fremd_bauen backend '^RUN pip install' api "$PROJEKT-api" || { echo "✗ API-Bau rot"; exit 1; }
  fremd_bauen web '^RUN npm ci' web "$PROJEKT-web" --build-arg NEXT_PUBLIC_API_URL=http://localhost:8000 \
    || { echo "✗ Web-Bau rot"; exit 1; }
  # Projektordner = die VERTRAUTE Kopie: Compose liest dort `.env` (Variablen,
  # COMPOSE_*); eine `.env` aus dem fremden Stand darf den Stapel nicht
  # steuern. Aus dem Auszug braucht der Stapel keine Datei mehr.
  compose "$PROJEKT" up -d --no-build --wait db api web
  STAPEL_DB="$(compose "$PROJEKT" ps -q db)"
  [ -n "$STAPEL_DB" ] || fehler "db-Container des Stapels nicht gefunden" 1
  ZIELE="$GESPERRT erreichbar=127.0.0.1:5432 erreichbar=127.0.0.1:8000 erreichbar=127.0.0.1:3000"
  probe "im Namensraum des Stapels" --network "container:$STAPEL_DB"
  STAPEL_OFFEN=""
  melde_geaendert
  echo "✓ Stapel $PROJEKT steht (kein Docker-Netz, nur lo — gemessen). Proben im Stapel mit"
  echo "  --network container:$STAPEL_DB  (db 127.0.0.1:5432, api :8000, web :3000)"
  echo "  Abbau:"
  echo "  sh scripts/fremd-pruefen.sh abbau $PROJEKT"
  exit 0
fi

# ── 4. Was-ist-neu (Gate 0) ohne Netz ───────────────────────────────────────
echo "── Gate 0: Was-ist-neu-Notizen stammen aus den Quellen (ohne Netz)"
docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
  -v "$(hp "$BAUM"):/w:ro" -w /w node:22-alpine node web/scripts/generate-whatsnew.mjs --check \
  || { echo "✗ Gate 0 rot"; exit 1; }

# ── 5. Backend-Tests im Netz-Namensraum der DB (kein Docker-Netz) ───────────
DB="$K-db"
docker run -d --name "$DB" --network none \
  -e POSTGRES_USER=pokecollect -e POSTGRES_PASSWORD=pokecollect \
  -e POSTGRES_DB=pokecollect_test postgres:16-alpine >/dev/null
i=0
# Über TCP warten: Der Init-Server des Entrypoints lauscht nur am Socket —
# ein Socket-pg_isready meldete bereit, bevor 127.0.0.1:5432 offen war.
until docker exec "$DB" pg_isready -h 127.0.0.1 -U pokecollect >/dev/null 2>&1; do
  i=$((i + 1)); [ "$i" -gt 60 ] && fehler "Postgres kam nicht hoch" 1; sleep 1
done
ZIELE="$GESPERRT erreichbar=127.0.0.1:5432"
probe "im Netz-Namensraum der Test-DB" --network "container:$DB"

echo "── Backend: vertrautes Abbild + Prüf-Abhängigkeiten, fremder Code schreibgeschützt"
ABBILDER="$ABBILDER $K-api $K-test"
docker build -q -t "$K-api" "$(hp "$ROOT/backend")" >/dev/null
printf 'FROM %s-api\nCOPY requirements-dev.txt requirements.txt /app/\nRUN pip install --no-cache-dir -r /app/requirements-dev.txt\n' "$K" \
  | docker build -q -t "$K-test" -f - "$(hp "$ROOT/backend")" >/dev/null
status=0
docker run --rm --network "container:$DB" --read-only --tmpfs /tmp \
  --cap-drop ALL --security-opt no-new-privileges --pids-limit 512 \
  -v "$(hp "$BAUM/backend/app"):/app/app:ro" \
  -v "$(hp "$BAUM/backend/tests"):/app/tests:ro" \
  -e PYTHONDONTWRITEBYTECODE=1 \
  -e DATABASE_URL="postgresql://pokecollect:pokecollect@127.0.0.1:5432/pokecollect_test" \
  -e JWT_SECRET=gate-secret \
  -e APP_PASSWORD_HASH='$2b$12$DeEohIVnaJLbl/RfAGZYjONLbnSdt4h0PByR61DSe87ZU3tmaJb9G' \
  -e IMAGES_DIR=/tmp/test-images \
  "$K-test" \
  sh -c "mkdir -p /tmp/test-images && python -m pytest tests -q -p no:cacheprovider" || status=$?
[ "$status" -eq 0 ] || { echo "✗ Backend-Tests rot (Exit $status)"; exit 1; }

# ── 6. Web ohne Netz ────────────────────────────────────────────────────────
echo "── Web: next build ohne Netz (auf dem vertrauten Abhängigkeits-Abbild)"
ABBILDER="$ABBILDER $K-web $K-lint"
fremd_bauen web '^RUN npm ci' web "$K-web" || { echo "✗ Web-Bau rot"; exit 1; }
fremd_bauen web '^RUN npm ci' web "$K-lint" --target builder \
  || { echo "✗ Web-Bau (builder) rot"; exit 1; }
docker run --rm --network none "$K-lint" npm run lint || { echo "✗ Lint rot"; exit 1; }
docker run --rm --network none "$K-lint" npm run check:whatsnew || { echo "✗ Was-ist-neu rot"; exit 1; }

melde_geaendert
echo "✓ Fremd-Gates grün (Netz gemessen gesperrt) — zählt erst nach dem Lesen des ganzen Diffs"
