#!/bin/sh
# Lokale Gates — alles läuft in Docker, kein Node/Python lokal nötig; Gate P
# braucht dazu git und awk auf dem Host (Selbstprobe des commit-msg-Hooks).
#   Backend: Image bauen + pytest gegen Wegwerf-Postgres (echter Migrationspfad)
#   Web:     Image bauen = npm ci + tsc + next build (wie Prod) + Lint (Builder-Stage)
# Aufruf:  sh scripts/gates.sh [backend|web|prozess|all]     (Default: all)
set -eu

# Git-Bash/MSYS: Pfad-Mangling aus, wir konvertieren selbst via cygpath
export MSYS_NO_PATHCONV=1

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TARGET="${1:-all}"

host_path() {
  if command -v cygpath >/dev/null 2>&1; then cygpath -w "$1"; else printf '%s' "$1"; fi
}

backend_gate() {
  # #160: Sperrdateien neu erzeugen und vergleichen (Netz nur im Wegwerf-
  # Container; Exit 1 = Abweichung, 2 = Infrastruktur — beides bricht ab). Im
  # Backend-Gate statt in der CI allein, weil der Test (test_146) nur offline
  # prüft; die CI fährt dieselbe Probe als eigenen Schritt im Backend-Job.
  # Dauer gemessen rund 20-40 s.
  echo "── Sperrdateien: Neuerzeugung byte-gleich (scripts/sperrdateien-pruefen.sh) ──"
  sh "$ROOT/scripts/sperrdateien-pruefen.sh"
  echo "── Gate 1/2: Backend (Docker-Build + pytest gegen Wegwerf-Postgres) ──"
  docker build -t pokecollect-api-gate "$(host_path "$ROOT/backend")"
  docker network inspect pokecollect-gate >/dev/null 2>&1 || docker network create pokecollect-gate >/dev/null
  docker rm -f pokecollect-gate-db >/dev/null 2>&1 || true
  docker run -d --name pokecollect-gate-db --network pokecollect-gate \
    -e POSTGRES_USER=pokecollect -e POSTGRES_PASSWORD=pokecollect \
    -e POSTGRES_DB=pokecollect_test postgres:16-alpine >/dev/null

  i=0
  until docker exec pokecollect-gate-db pg_isready -U pokecollect >/dev/null 2>&1; do
    i=$((i + 1))
    [ "$i" -gt 60 ] && { echo "FEHLER: Postgres kam nicht hoch"; docker rm -f pokecollect-gate-db >/dev/null; exit 1; }
    sleep 1
  done

  status=0
  # APP_PASSWORD_HASH: bcrypt("teststand") — Start-Guard verlangt ein Passwort
  # (Issue #1). conftest.py überschreibt den Wert ohnehin deterministisch.
  # #160: Die .in-Dateien und .github/werkzeuge gehören in den Testlauf, damit
  # test_146 jedes Sperrdatei-Paar (.in gegen .txt) prüft; SPERRDATEIEN_PFLICHT=1
  # macht eine fehlende Datei rot statt zum Überspringen (wie CI=true in der CI).
  docker run --rm --network pokecollect-gate \
    -v "$(host_path "$ROOT/backend/tests"):/app/tests" \
    -v "$(host_path "$ROOT/backend/requirements-dev.txt"):/app/requirements-dev.txt" \
    -v "$(host_path "$ROOT/backend/requirements.txt"):/app/requirements.txt" \
    -v "$(host_path "$ROOT/backend/requirements-dev.in"):/app/requirements-dev.in:ro" \
    -v "$(host_path "$ROOT/backend/requirements.in"):/app/requirements.in:ro" \
    -v "$(host_path "$ROOT/.github/werkzeuge"):/.github/werkzeuge:ro" \
    -e SPERRDATEIEN_PFLICHT=1 \
    -e DATABASE_URL=postgresql://pokecollect:pokecollect@pokecollect-gate-db:5432/pokecollect_test \
    -e JWT_SECRET=gate-secret \
    -e APP_PASSWORD_HASH='$2b$12$DeEohIVnaJLbl/RfAGZYjONLbnSdt4h0PByR61DSe87ZU3tmaJb9G' \
    -e IMAGES_DIR=/tmp/test-images \
    pokecollect-api-gate \
    sh -c "mkdir -p /tmp/test-images && pip install --quiet --only-binary=:all: --require-hashes -r requirements-dev.txt && python -m pytest tests -q" \
    || status=$?

  docker rm -f pokecollect-gate-db >/dev/null
  return "$status"
}

# Panel-Nacharbeit #99 (BLOCKER der Zweitstimme): `npm run check:whatsnew` läuft
# IM Web-Build-Image — dort gibt es CHANGELOG.md gar nicht, der Wächter kann die
# generierte Datei also nur gegen sich selbst prüfen. Eine von Hand hineinge-
# schriebene oder nach einer CHANGELOG-Änderung veraltete Datei bliebe grün —
# genau die "zweite Wahrheit", die Issue #99 vermeiden wollte. Deshalb hier, auf
# REPO-Ebene mit CHANGELOG.md in Reichweite: neu erzeugen und vergleichen.
whatsnew_paritaet_gate() {
  echo "── Gate 0/2: Was-ist-neu-Notizen stammen wirklich aus den Quellen ──"
  MSYS_NO_PATHCONV=1 docker run --rm -v "$(host_path "$ROOT")":/w -w //w node:22-alpine     node web/scripts/generate-whatsnew.mjs --check
}

# Abgleich v1.17.2: die Prozess-Werkzeuge der Vorlage — Brief-Prüfskript samt
# Selbstprobe, Wächter-Gate-Probe-Selbstprobe und der Lehren-Verweis-Wächter;
# seit Abgleich v1.18.13 dazu die Selbstprobe von ast-gleich.py (sein Urteil
# entscheidet über die Größe eines Panels; ohne Gate-Zeile liefe die Probe nur,
# wenn jemand daran denkt).
# Sie laufen im Linux-Container, nicht auf dem Host, aus zwei gemessenen Gründen
# (28.09.2026):
#   1. Nacktes `python` hing damals auf diesem Rechner für immer
#      (Windows-Store-Stub). Seit dem Python Install Manager läuft es (gemessen
#      19.10.2026) — ein Alias, der still wechselt, ist trotzdem keine
#      Gate-Umgebung; das Gate nimmt einen absoluten Interpreter.
#   2. Die Brief-Selbstprobe braucht unter Git Bash 166 s, unter dash im
#      Container 9 s (201 Läufe des Prüfskripts; fork ist unter Linux billig).
# Ein dritter Grund ist entfallen: Bis Vorlage v1.18.10 war die
# Wächter-Selbstprobe über den Symlink /usr/local/bin/python3 rot (Fall
# "Hardlink des Interpreters"); gemessen 19.10.2026 ist sie auch darüber grün.
# Wir rufen weiter python3.12 direkt auf. -I -S ist Pflicht (Vorlage
# abgleich.md 2h); seit Vorlage v1.18.0 verweigern die Werkzeuge den Lauf ohne.
# Alle vier Python-Aufrufe laufen mit -I -S, nicht nur der Wächter: Ohne -I
# steht das Skriptverzeichnis docs/vorlagen/ vorn auf sys.path, und eine
# gleichnamige Datei dort (tempfile.py, re.py) überschattet die
# Standardbibliothek — das Verweis-Werkzeug endete dann mit Exit 0, ohne zu
# prüfen, und das Gate meldete grün (Gegenprüfer, Abgleich v1.17.2; nachgestellt).
# Keine gepinnte Erwartungszahl: Die Summe der Wächter-Selbstprobe hängt an der
# Python-Version, nicht an der Plattform (gemessen 28.09.2026: 3.14 → 518,
# 3.12 → 521, bei 490 festen; 19.10.2026 hier 628 = 597 feste + 30
# umgebungsbedingte + die Schlusszeile). Die feste Zahl prüft die Selbstprobe selbst als
# Untergrenze (Vorlage v1.18.0). Die Werkzeuge melden ihr Ergebnis selbst über
# den Exit-Code; `sh -eu` bricht beim ersten roten ab und reicht ihn durch.
# Beleg eines Laufs sind die Erfolgszeilen der Werkzeuge selbst (Brief-Läufe,
# Wächter-Erwartungen, ast-gleich, Verweise) — nicht Exit 0 allein und nicht
# die Zeile "✓ Gates grün (...)": Die druckt gates.sh nach jedem Ziel, auch
# wenn prozess_gate nichts mehr prüft. GRENZE, gemessen im Abgleich v1.18.13:
# Eine gestrichene Werkzeug-Zeile, ein `sh -u -c` statt `sh -eu -c` (dann zählt
# nur der Exit der letzten Zeile) oder ein Ziel `all` ohne prozess_gate macht
# lokal nichts rot. Die CI fährt deshalb `gates.sh prozess` selbst (Job
# „Prozess (Gate P)" in ci.yml, #106) und zählt danach die Erfolgszeilen mit
# scripts/gate-p-erfolgszeilen.sh — kommt hier ein Werkzeug dazu, gehört seine
# Erfolgszeile dorthin. Die Vorlagen-CI fährt diese Prüfungen nicht (0 Treffer
# in docs/vorlagen/ci.yml); die Abweichung ist gewollt.
# Die Selbstprobe des commit-msg-Hooks (#112) läuft auf dem HOST, nicht im
# Container: Sie braucht echte `git commit`-Aufrufe, und python:3.12-slim hat
# kein git (gemessen 24.10.2026: `command -v git` → 127). Unter Git Bash rund
# eine halbe bis eine Minute, je nach Last.
prozess_gate() {
  echo "── Gate P: Prozess-Werkzeuge (commit-msg-Hook, Geheimnis-Scan, Action-Pins, Brief-Prüfskript, Zähl-Selbstprobe, Wächter-Selbstprobe, ast-gleich, Lehren-Verweise) ──"
  sh "$ROOT/scripts/commit-msg-selbsttest.sh"
  # #115: Hook vor dem Push, Scan-Skript und .gitleaks.toml mit echten
  # git-push-Aufrufen und dem echten gitleaks-Abbild. Auf dem HOST wie die
  # commit-msg-Probe (braucht git UND Docker).
  sh "$ROOT/scripts/geheimnis-scan-selbsttest.sh"
  # #115: Ohne den Job prüft niemand die Historie, und der Hook lässt sich mit
  # --no-verify umgehen. Die Selbstprobe des Scanners sähe das nicht; was
  # geprüft wird und die Grenzen stehen im Kopf des Prüfskripts.
  sh "$ROOT/scripts/ci-geheimnisse-pruefen.sh" --selbstprobe "$ROOT/.github/workflows/ci.yml"
  sh "$ROOT/scripts/ci-geheimnisse-pruefen.sh" "$ROOT/.github/workflows/ci.yml"
  # #131: Jede `uses:`-Zeile in JEDEM Workflow auf einen 40-stelligen Commit
  # gepinnt, mit Kommentar `# vX.Y.Z`. Die Prüfung oben deckt nur
  # actions/checkout in ci.yml ab.
  sh "$ROOT/scripts/ci-action-pins-pruefen.sh" --selbstprobe "$ROOT/.github/workflows"
  sh "$ROOT/scripts/ci-action-pins-pruefen.sh" "$ROOT/.github/workflows"
  # #116: Ausführbit des Hooks im Git-Index. Unter Windows bemerkt die
  # Selbstprobe einen Rückfall auf 100644 nicht (git führt den Hook dort
  # trotzdem aus); auf Linux und Mac ignoriert git ihn dann still. Nur in einer
  # Arbeitskopie prüfbar — in einem git-archive-Auszug (kein .git) mit Meldung
  # übersprungen. Gibt es ein .git und git scheitert, ist das ROT, kein
  # Überspringen. Geprüft werden Index UND HEAD (Index allein ließ ein
  # `update-index --chmod=+x` ohne Commit grün; Gegenprüfer #116), nicht das
  # Dateirecht in der Arbeitskopie. git per cd statt `git -C "$ROOT"`: Wegen
  # MSYS_NO_PATHCONV (oben) bekäme das native git den Pfad /c/... wörtlich und
  # fände kein Repo. Die GIT_*-Umgebung wird abgeschottet wie in der
  # Selbstprobe: Mit geerbtem GIT_DIR/GIT_INDEX_FILE las die Prüfung ein fremdes
  # Repo und meldete grün (gemessen, Panel #116).
  # Seit #115 für beide Hooks.
  for hook in commit-msg pre-push; do
    if [ -e "$ROOT/.git" ]; then
      hook_modi=$(cd "$ROOT" && unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY \
                    GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_COMMON_DIR GIT_CEILING_DIRECTORIES &&
                  printf '%s %s' "$(git ls-files -s ".githooks/$hook" | cut -c1-6)" \
                                 "$(git ls-tree HEAD ".githooks/$hook" | cut -c1-6)")
      if [ "$hook_modi" != "100755 100755" ]; then
        echo "FEHLER: .githooks/$hook hat Modus '$hook_modi' (Index HEAD) statt 100755 — auf Linux/Mac ignoriert git den Hook."
        exit 1
      fi
      echo "$hook-Hook in Index und HEAD ausführbar (100755)"
    else
      echo "Modus des $hook-Hooks NICHT geprüft: kein Git-Arbeitsbaum"
    fi
  done
  # #106: Ohne Job, Lauf und Zählung in ci.yml prüft die CI nichts mehr; die Zählung
  # sähe das nicht, sie läuft dann ja nicht.
  sh "$ROOT/scripts/ci-gate-p-pruefen.sh" "$ROOT/.github/workflows/ci.yml" || exit 1
  MSYS_NO_PATHCONV=1 docker run --rm -v "$(host_path "$ROOT")":/w -w //w python:3.12-slim sh -eu -c '
    sh scripts/bau-brief-pruefen-selbsttest.sh
    sh scripts/gate-p-erfolgszeilen-selbsttest.sh
    /usr/local/bin/python3.12 -I -S docs/vorlagen/waechter-gate-probe-selbsttest.py
    /usr/local/bin/python3.12 -I -S docs/vorlagen/ast-gleich.py --selbstprobe
    /usr/local/bin/python3.12 -I -S docs/vorlagen/lehren-verweise-pruefen.py --selbstprobe
    /usr/local/bin/python3.12 -I -S docs/vorlagen/lehren-verweise-pruefen.py --lehren docs/agents/lehren.md docs/agents/*.md CLAUDE.md
  '
}

web_gate() {
  echo "── Gate 2/2: Web (Docker-Build: npm ci + tsc + next build; danach Lint) ──"
  # Paritäts-Wächter (lehren.md §5, Panel #72): Gate und CI müssen denselben
  # Lint-Schritt tragen — fehlt er in ci.yml, ist das Gate rot, nicht nur die Doku.
  grep -q "npm run lint" "$ROOT/.github/workflows/ci.yml" || { echo "FEHLER: ci.yml Web-Job ohne 'npm run lint' — Parität Gate <-> CI verletzt"; exit 1; }
  # Derselbe Paritäts-Wächter für den neuen "Was ist neu"-Wächter (Issue #99):
  # ohne diese Zeile könnte der CI-Schritt unbemerkt verschwinden, während das
  # lokale Gate weiter grün bliebe (lehren.md §13: Wächter-Code selbst
  # prüfen, nicht nur "läuft durch").
  grep -q "npm run check:whatsnew" "$ROOT/.github/workflows/ci.yml" || { echo "FEHLER: ci.yml Web-Job ohne 'npm run check:whatsnew' — Parität Gate <-> CI verletzt"; exit 1; }
  docker build -t pokecollect-web-gate "$(host_path "$ROOT/web")"
  # Lint separat gegen die Builder-Stage (Prod-Image lintet nicht — next.config.js
  # eslint.ignoreDuringBuilds, Panel-Nacharbeit #72):
  # Cache trifft, da dieselbe Stage gerade eben Teil des Builds oben war.
  # Kein `&&`-Verkettung nötig — set -eu oben lässt jede Zeile einzeln reißen.
  echo "── Lint (Builder-Stage: npm run lint --max-warnings 0) ──"
  docker build --target builder -t pokecollect-web-lint "$(host_path "$ROOT/web")"
  docker run --rm pokecollect-web-lint npm run lint
  # "Was ist neu"-Wächter (Issue #99): der Generierungsschritt darf nicht
  # lautlos ausfallen — prüft die COMMITTETE whatsnew.generated.ts gegen die
  # aktuelle APP_VERSION, DE/EN nicht leer. Läuft gegen dieselbe Builder-Stage
  # (Cache trifft, kostet praktisch nichts extra).
  echo "── Was-ist-neu-Notizen prüfen (npm run check:whatsnew) ──"
  docker run --rm pokecollect-web-lint npm run check:whatsnew
}

# Wichtig: KEIN `backend_gate && web_gate` — links von && greift set -e nicht,
# ein roter Backend-Gate liefe sonst still in das Erfolgs-Echo durch.
case "$TARGET" in
  backend) backend_gate ;;
  web)
    whatsnew_paritaet_gate
    web_gate
    ;;
  prozess) prozess_gate ;;
  all)
    whatsnew_paritaet_gate
    prozess_gate
    backend_gate
    web_gate
    ;;
  *) echo "Nutzung: sh scripts/gates.sh [backend|web|prozess|all]"; exit 2 ;;
esac

echo "✓ Gates grün ($TARGET)"
