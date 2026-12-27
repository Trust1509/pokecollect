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
# zusätzlich auf Link-Einträge. Nach dem Auspacken vergleicht es die DATEILISTE des
# Commits (`git ls-tree`) mit den ausgepackten Dateien (#158): fehlt eine, ist eine
# zu viel, oder liegt etwas anderes als Datei und Ordner da (MSYS-tar ersetzt bei
# `Kollision` + `kollision/` die Datei still durch den Ordner), ist das Exit 2.
# Verglichen werden NUR Pfade — nicht Inhalt, nicht Modus und nicht die
# Dateiart eines Ordners; ein Tar, das Inhalte verändert, fällt hier nicht auf.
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
# NETZPROBE VOR JEDEM LAUF (scripts/fremd-netzprobe.py, Exit 4 bei Abweichung —
# Exit 1, sobald fremder Code den gemessenen Namensraum berühren kann
# (FREMD_IM_NETZ: im Stapel ab `up`, im Modus gates ab dem pytest-Lauf), siehe
# die Tabelle unten):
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
# Exit — vollständige Tabelle; jeder Ausgang des Skripts steht hier:
#   0   grün (zählt erst nach dem Lesen des ganzen Diffs, siehe oben)
#   1   der FREMDE Code ist rot: sein Bau, seine Tests, Lint, Was-ist-neu, sein
#       Stapel startet nicht — und JEDE Abweichung einer Netz-Messung, nachdem
#       fremder Code im gemessenen Namensraum läuft (Stapel: ab `up`; gates: ab
#       dem pytest-Lauf; #158: der Namensraum der db gehört ihm — er kann einen
#       Port schließen oder in /etc/hosts schreiben und die Messung selbst
#       kippen) — nur grün/rot, nie aus dem Exit-Code des fremden
#       Codes abgeleitet (er kann mit `os._exit(125)` beliebige Codes liefern)
#   2   Aufruf oder Auszug (Links, Filter, fremde .gitattributes, Sonderzeichen,
#       fehlender FREMD_PROBE_LAN; `tar -x` scheitert oder der ausgepackte Baum
#       weicht von der Dateiliste des Commits ab — Dateiname zu lang, Datei und
#       Ordner in Groß-/Kleinschreibung, #158); auch: das Compose-Projekt <projekt> gibt es
#       schon (der bestehende Stapel bleibt unberührt); eine vertraute Datei
#       lässt sich nicht an der Installationszeile teilen (Dockerfile geändert)
#   3   Bau-/Abhängigkeitsdatei weicht von der vertrauten Kopie ab
#   4   Netzprobe, bevor fremder Code im gemessenen Namensraum läuft: die MESSUNG
#       weicht ab (etwas ist erreichbar, das gesperrt sein muss). Danach wird aus
#       jeder Abweichung eine 1 (siehe dort) — Läuft die Probe gar nicht, ist das 5
#   5   Infrastruktur, aus EIGENEN Schritten und NUR VOR dem ersten Start fremden
#       Codes: Docker nicht erreichbar, vertrauter Bau scheitert, Postgres kommt
#       nicht hoch, Docker-Fehler bei der Probe, und jeder unerwartete Abbruch
#       unter `set -e` (git/mktemp …, per trap, ab dem Neustart — davor Grenzen im
#       Abschnitt UMGEBUNG; ein scheiterndes
#       `tar -x` ist 2, kein 5) — kein Urteil über den fremden Code. Nach dem Start fremden Codes (Gate 0 bzw. Bau der
#       Stapel-Abbilder) wird aus jedem 5 eine 1: Der fremde Code läuft im
#       Namensraum der DB und kann sie beenden; ein danach scheiternder eigener
#       Schritt ist nicht als Infrastruktur belegbar
#   130 Abbruch (INT/TERM)
# Kein Ausgang endet mit 0, ohne dass alles gelaufen ist (fail-closed).
set -eu
# UMGEBUNG-ANFANG
# Die Umgebung des Aufrufers erreicht kein Host-Werkzeug (#158, NA1): Das Skript
# startet sich einmal neu, über `env -i` mit einer POSITIVLISTE. Eine Negativliste
# (nur TAR_OPTIONS, nur GIT_*) ließ jede andere Variable durch, die ein Werkzeug
# als Befehl oder Konfiguration liest — gemessen: GREP_OPTIONS=-m0 schaltete alle
# grep-Prüfungen des Auszugs still ab, TAR_OPTIONS=--checkpoint-action=exec=…
# führte einen Befehl aus, DOCKER_CONFIG=<Ordner mit cli-plugins/docker-compose.exe>
# ließ docker eine fremde Datei starten. Übernommen wird nur, was die Werkzeuge
# wirklich brauchen (jede Variable gemessen: docker, git, tar, sh laufen damit):
#   PATH                       die Werkzeuge werden darüber gefunden; der Aufrufer
#                              kontrolliert PATH ohnehin (er könnte `sh` selbst
#                              ersetzen) — Grenze, keine Abwehr
#   HOME, USERPROFILE, APPDATA, LOCALAPPDATA, ALLUSERSPROFILE
#   SYSTEMROOT, SYSTEMDRIVE, WINDIR, COMSPEC, TEMP, TMP     (Windows)
#   PROGRAMFILES, ProgramW6432, ProgramData  der Ordner `Docker\cli-plugins` unter
#                              Programme: dort liegt `docker compose` (im
#                              Benutzerordner nicht mehr — siehe DOCKER_CONFIG)
#   FREMD_PROBE_LAN            Eingabe des Aufrufers, erscheint maskiert
# NICHT übernommen: DOCKER_HOST, DOCKER_CONTEXT, DOCKER_CONFIG und alles andere.
# DOCKER_CONFIG setzt der neu gestartete Lauf auf einen frischen, leeren Ordner
# (nach dem Lauf gelöscht): docker findet `compose` und `buildx` dann nur in den
# Systemordnern. Folge: der Standard-Kontext `default` (Docker Desktop erreicht
# ihn unter Windows über docker_engine); wer einen anderen Kontext braucht, muss
# das Skript anpassen — hier ist nichts davon aus der Umgebung steuerbar.
# Der Neustart trägt als erstes Argument `--sauber`. Der Marker entscheidet aber
# NICHTS allein (#158, NA2): Wer das Skript direkt mit `--sauber` aufruft, würde
# sonst den Neustart überspringen und GREP_OPTIONS, DOCKER_HOST usw. behalten. Darum
# prüft der Lauf seine EIGENE Umgebung (`umgebung_fremd`): steht eine Variable
# außerhalb der Liste da, bricht er mit Exit 5 ab (Infrastruktur/Aufruf: nichts
# wurde angefasst). Abbrechen statt erneut starten, weil ein Neustart, der die
# Umgebung nicht säubert, endlos liefe; wer die Umgebung säubern will, ruft ohne
# `--sauber` auf. GRENZEN: PATH kommt vom Aufrufer und bleibt eine Grenze (wer
# PATH setzt, ersetzt `sh`, `env` und `docker` selbst); die Prüfung sieht nur
# Namen, nicht Werte (ein vergifteter Wert in HOME oder TEMP bleibt); ein
# Variablenname mit ungültigen Zeichen zählt als fremd.
# Geerbte Shell-Funktionen (Git Bash übernimmt exportierte Funktionen als
# BASH_FUNC_<name>%%; Codex #158 NA2 und Arbiter-Runde: eine Funktion `env`
# bzw. `[` ersetzte den Neustart, Exit 0 ohne Prüfung) erreichen die Weiche
# nicht: Sie besteht nur aus `case` (reserviertes Wort) und `exec` (spezieller
# Eingebauter); beide kann keine Funktion verdecken, und `exec` sucht `env` über
# PATH, nie unter den Funktionen. Eine Namensliste mit `unset -f` bleibt immer
# unvollständig und ist deshalb entfallen. Der Neustart läuft über `env -i`, das
# die BASH_FUNC_-Variablen nicht weitergibt; der neu gestartete Lauf kennt also
# keine geerbte Funktion. `exec` ersetzt den Prozess: Signale an die PID wirken
# wie vor #158 auf den laufenden Prüflauf (dessen Trap: Exit 130).
# GRENZEN (wie PATH, vom Aufrufer gesteuert, nicht vom fremden Code): Fehlen
# `env` oder `sh`, oder ersetzt PATH sie, kommt ihr roher Exit-Code durch (z. B.
# 126/127 statt 5). Wer das Skript DIREKT mit `--sauber` und exportierten
# Funktionen aufruft, kann `umgebung_fremd` täuschen — der Marker ist nur für
# den Neustart gedacht. Was die Shell schon beim Start liest (SHELLOPTS, PS4 mit
# xtrace), wirkt im ersten Durchlauf vor jeder Zeile dieses Skripts.
umgebung_fremd() {  # Namen aller Variablen der Umgebung, die nicht auf der Liste stehen
  env | sed -n 's/^\([^=]*\)=.*/\1/p' | while read -r _n; do
    case " PATH HOME USERPROFILE APPDATA LOCALAPPDATA ALLUSERSPROFILE SYSTEMROOT SYSTEMDRIVE WINDIR COMSPEC TEMP TMP PROGRAMFILES ProgramW6432 ProgramData FREMD_PROBE_LAN PWD OLDPWD SHLVL _ MSYSTEM " in
      *" $_n "*) ;;
      *) printf '%s ' "$_n" ;;
    esac
  done
}
case ${1:-} in
  --sauber) shift ;;
  *)
    exec env -i "PATH=$PATH" ${HOME+"HOME=$HOME"} ${USERPROFILE+"USERPROFILE=$USERPROFILE"} \
      ${APPDATA+"APPDATA=$APPDATA"} ${LOCALAPPDATA+"LOCALAPPDATA=$LOCALAPPDATA"} \
      ${ALLUSERSPROFILE+"ALLUSERSPROFILE=$ALLUSERSPROFILE"} ${SYSTEMROOT+"SYSTEMROOT=$SYSTEMROOT"} \
      ${SYSTEMDRIVE+"SYSTEMDRIVE=$SYSTEMDRIVE"} ${WINDIR+"WINDIR=$WINDIR"} ${COMSPEC+"COMSPEC=$COMSPEC"} \
      ${TEMP+"TEMP=$TEMP"} ${TMP+"TMP=$TMP"} ${PROGRAMFILES+"PROGRAMFILES=$PROGRAMFILES"} \
      ${ProgramW6432+"ProgramW6432=$ProgramW6432"} ${ProgramData+"ProgramData=$ProgramData"} \
      ${FREMD_PROBE_LAN+"FREMD_PROBE_LAN=$FREMD_PROBE_LAN"} \
      sh "$0" --sauber "$@" ;;
esac
_fremd="$(umgebung_fremd)" || { echo "FEHLER: Umgebung nicht lesbar — Infrastruktur" >&2; exit 5; }
if [ -n "$_fremd" ]; then
  echo "FEHLER: Umgebung nicht sauber (z. B. $(printf '%s\n' $_fremd | head -3 | tr '\n' ' ')… — $(printf '%s\n' $_fremd | wc -l | tr -d ' ') Variablen außerhalb der Liste) — ohne --sauber aufrufen, dann säubert das Skript sie selbst" >&2
  exit 5
fi
DOCKER_CONFIG_ORT="$(mktemp -d)" || { echo "FEHLER: mktemp scheiterte — Infrastruktur" >&2; exit 5; }
# Ab hier liegt etwas an, das aufgeräumt werden muss; der volle Trap kommt weiter
# unten und räumt es ebenfalls ab.
trap 'rm -rf "$DOCKER_CONFIG_ORT"' EXIT
if command -v cygpath >/dev/null 2>&1; then
  DOCKER_CONFIG="$(cygpath -w "$DOCKER_CONFIG_ORT")" || { echo "FEHLER: cygpath scheiterte — Infrastruktur" >&2; exit 5; }
else
  DOCKER_CONFIG="$DOCKER_CONFIG_ORT"
fi
export DOCKER_CONFIG
# UMGEBUNG-ENDE
export MSYS_NO_PATHCONV=1
# Jeder GEPLANTE Ausgang geht über ende()/fehler(); alles andere unter `set -e`
# (ein git, tar oder mktemp, das scheitert) trifft der EXIT-Trap und wird
# Exit 5 — nie ein Code, der wie ein Urteil über den fremden Code aussieht. Trap
# und Aufräumen stehen so früh wie möglich (NA2): direkt nach dem Abschnitt
# UMGEBUNG, dessen eigene Ausgänge und Grenzen dort beschrieben sind.
# EXIT-LOGIK-ANFANG
GEPLANT=""
ARBEIT=""; BAUM=""; ABBILDER=""; STAPEL_OFFEN=""; PROBE_N=0; PROJEKT=""; K=""; LAUF=""; LEER_GIT=""
# Ab dem ersten Start fremden Codes ist ein Scheitern eines eigenen Schritts
# nicht mehr als Infrastruktur belegbar: Der fremde Code läuft im Namensraum der
# Datenbank, mit Superuser-Rechten dort, und kann sie beenden (`COPY … TO
# PROGRAM 'kill -TERM 1'`), womit der nächste eigene docker run scheitert (NA2).
# Dann gilt rot (1), nicht 5.
FREMD_GESTARTET=""
# Fremder Code kann den GEMESSENEN Namensraum berühren (Netz-Messung danach = 1, siehe
# ende()): im Stapel ab `up`, im Modus gates ab dem pytest-Lauf im Namensraum der
# Test-DB. Gate 0 und die Bauten laufen in eigenen Containern (--network none) und
# berühren ihn nicht — eine Lücke, die die Messung davor findet, ist ein Netzbefund (4).
FREMD_IM_NETZ=""
ende() {
  _code=$1
  if [ "$_code" = 5 ] && [ -n "$FREMD_GESTARTET" ]; then
    echo "   (Exit 5 → 1: ein eigener Schritt scheiterte, nachdem fremder Code gelaufen war — nicht als Infrastruktur belegbar)" >&2
    _code=1
  fi
  # Auch eine abweichende Netz-MESSUNG ist ein Befund über den fremden Code, sobald
  # er den gemessenen Namensraum berühren kann (#158, NA1/NA2): Der Namensraum der db
  # gehört ihm dann (geteiltes /etc/hosts, root in der api) — er kann die Messung
  # selbst kippen. Davor ist eine Abweichung ein Netzbefund: Exit 4.
  if [ "$_code" = 4 ] && [ -n "$FREMD_IM_NETZ" ]; then
    echo "   (Exit 4 → 1: die Messung wich ab, nachdem fremder Code im gemessenen Namensraum gelaufen war — ein Befund über den fremden Code)" >&2
    _code=1
  fi
  GEPLANT=1; exit "$_code"
}
fehler() { echo "FEHLER: $1" >&2; ende "${2:-2}"; }
# Docker selbst nicht erreichbar? Dann ist ein gescheiterter Schritt Infrastruktur.
docker_da() { docker info >/dev/null 2>&1; }
# Ein Schritt am FREMDEN Code ist gescheitert: rot (1). Der Exit-Code des fremden
# Codes geht nie ein. (Läuft schon fremder Code, gibt es keine Infrastruktur-
# Unterscheidung mehr, siehe ende().)
rot_oder_infra() {  # $1 = Text
  echo "✗ $1"; ende 1
}
# EXIT-LOGIK-ENDE
# Jeder Container dieses Laufs heißt "$K-…" UND trägt das Label (Probe,
# Datenbank, Gate 0, pytest, Lint, Was-ist-neu): Aufräumen entfernt sie PER
# LABEL, auch einen, den ein Abbruch (INT/TERM) hinter dem schon beendeten
# docker-Client zurückließ. -v: auch die anonymen Volumes des Postgres-Abbilds.
aufraeumen() {
  rc=$?
  # Ein Stapel, der nicht bis zur bestandenen Messung kam, läuft nicht weiter.
  if [ -n "$STAPEL_OFFEN" ]; then
    echo "── Stapel $PROJEKT nicht bestätigt — wird abgebaut" >&2
    compose "$PROJEKT" down -v --remove-orphans >/dev/null 2>&1 || true
    docker rmi "$PROJEKT-api" "$PROJEKT-web" >/dev/null 2>&1 || true
  fi
  if [ -n "$LAUF" ]; then
    _ids="$(docker ps -aq --filter "label=pokecollect-fremd-lauf=$LAUF" 2>/dev/null || true)"
    # shellcheck disable=SC2086
    [ -z "$_ids" ] || docker rm -fv $_ids >/dev/null 2>&1 || true
  fi
  # shellcheck disable=SC2086
  [ -z "$ABBILDER" ] || docker rmi $ABBILDER >/dev/null 2>&1 || true
  [ -z "$ARBEIT" ] || rm -rf "$ARBEIT"
  [ -z "$LEER_GIT" ] || rm -rf "$LEER_GIT"
  [ -z "${DOCKER_CONFIG_ORT:-}" ] || rm -rf "$DOCKER_CONFIG_ORT"
  # Ungeplanter Abbruch unter `set -e`: Infrastruktur (5), nie der rohe Code.
  if [ "$rc" -ne 0 ] && [ -z "$GEPLANT" ]; then
    echo "FEHLER: unerwarteter Abbruch (Exit $rc) — Infrastruktur, kein Urteil über den fremden Code" >&2
    ende 5
  fi
}
trap aufraeumen EXIT
trap 'GEPLANT=1; exit 130' INT TERM
# GIT-ABSCHOTTUNG-ANFANG
# Geerbte GIT_*-Umgebung abschotten (wie scripts/gates.sh, Panel #116): Mit
# einem geerbten GIT_DIR läsen ls-tree, archive und der .gitattributes-
# Vergleich ein ANDERES Repo — gemessen: „keine Filter" gemeldet, der Filter
# lief 215-mal auf dem Host (Blindprüfer #152 NA1). ALLE GIT_*-Variablen der
# Umgebung fallen weg, nicht eine feste Liste (#154): GIT_CONFIG_GLOBAL auf eine
# fremde Datei mit core.attributesFile und einem Filter ließ `git archive` den
# Filter auf dem Host ausführen (gemessen); ebenso GIT_CONFIG_SYSTEM,
# GIT_CONFIG_NOSYSTEM, GIT_CONFIG_KEY_<n>, GIT_EXEC_PATH …
for _v in $(env | sed -n 's/^\(GIT_[A-Za-z0-9_]*\)=.*/\1/p'); do
  unset "$_v"
done
unset _v
# Danach lädt git trotzdem $XDG_CONFIG_HOME/git/config bzw. $HOME/.gitconfig und
# die Systemdatei (NA1, gemessen: core.attributesFile + filter.*.smudge dort
# lief beim `git archive` auf dem Host). Beide ausschalten. Das Skript braucht
# aus der globalen Konfiguration nichts: git liest nur das eigene Repo
# (Besitzer = der Aufrufer), Zeilenenden regelt die eigene .gitattributes.
GIT_CONFIG_NOSYSTEM=1
GIT_CONFIG_GLOBAL=/dev/null
export GIT_CONFIG_NOSYSTEM GIT_CONFIG_GLOBAL
# GIT-ABSCHOTTUNG-ENDE

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
MODUS="${1:-}"
LEER_GIT="$(mktemp -d)"

# GIT-SAUBER-ANFANG
# Jeder git-Aufruf dieses Skripts läuft über git_sauber, mit einer Umgebung aus
# einer POSITIVLISTE (NA2), nicht mit einer gefilterten: Git für Windows liest
# Umgebungsvariablen ohne Rücksicht auf Groß-/Kleinschreibung (`git_dir=…`,
# `git_config_count`/`_key_`/`_value_` wirkten wie ihre Großschreibung und ließen
# einen Filter auf dem Host laufen — die GIT_*-Schleife oben sah sie nicht). Also
# env -i und nur das, was nötig ist (jede Variable gemessen):
#   PATH            git findet seine Hilfsprogramme und tar/sh über PATH
#   HOME, XDG_CONFIG_HOME  auf einen leeren Wegwerf-Ordner: sonst läse git
#                   $XDG_CONFIG_HOME/git/{config,attributes} und
#                   $HOME/.gitconfig, $HOME/.config/git/attributes
#   GIT_CONFIG_NOSYSTEM=1, GIT_CONFIG_GLOBAL=/dev/null  keine System-/Globalkonfiguration
#   GIT_ATTR_NOSYSTEM=1  keine systemweite Attributdatei (#158): GIT_CONFIG_NOSYSTEM
#                   schaltet sie NICHT ab (gemessen: die Datei unter Git für Windows,
#                   etc/gitattributes, wirkte trotzdem); sie könnte export-ignore oder
#                   filter= auf dem Host setzen. Die Datei selbst legt dieses Skript nie an.
# Weder SYSTEMROOT noch TEMP/TMP sind nötig (gemessen: ls-tree, archive, diff,
# merge-base, rev-parse unter Git for Windows 2.55 laufen mit nur PATH+HOME).
# Dazu core.attributesFile=/dev/null: die globale Attributdatei (export-ignore,
# filter=) wirkt nicht.
git_sauber() {
  env -i PATH="$PATH" HOME="$LEER_GIT" XDG_CONFIG_HOME="$LEER_GIT" \
    GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_ATTR_NOSYSTEM=1 \
    git -c core.attributesFile=/dev/null "$@"
}
# GIT-SAUBER-ENDE
# TAR-SAUBER-ANFANG
# Auch tar läuft mit leerer Umgebung (#158): GNU tar liest TAR_OPTIONS und TAPE
# aus der Umgebung des Aufrufers; `TAR_OPTIONS=--checkpoint=1
# --checkpoint-action=exec=…` führte dann einen Befehl auf dem Host aus
# (gemessen). Nur PATH, wie bei git. docker erbt die Umgebung des neu gestarteten
# Skripts (Abschnitt UMGEBUNG): nur die Positivliste und ein frisches DOCKER_CONFIG,
# kein DOCKER_HOST/DOCKER_CONTEXT des Aufrufers.
tar_sauber() { env -i PATH="$PATH" tar "$@"; }
# TAR-SAUBER-ENDE
hp() { if command -v cygpath >/dev/null 2>&1; then cygpath -w "$1"; else printf '%s' "$1"; fi; }
# git.exe bekommt wegen MSYS_NO_PATHCONV keine umgewandelten Pfade — darum
# der Windows-Pfad (gemessen 08.12.2026: `git -C /c/…` fand das Repo nicht).
g() { git_sauber -C "$(hp "$ROOT")" "$@"; }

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
  gates|stapel) docker_da || fehler "Docker nicht erreichbar" 5 ;;
  abbau)
    PROJEKT="${2:-}"; projekt_pruefen "$PROJEKT"
    docker_da || fehler "Docker nicht erreichbar" 5
    compose "$PROJEKT" down -v --remove-orphans || fehler "Abbau von $PROJEKT scheiterte" 5
    docker rmi "$PROJEKT-api" "$PROJEKT-web" >/dev/null 2>&1 || true
    ende 0 ;;
  *) fehler "Aufruf: sh scripts/fremd-pruefen.sh gates <sha> | stapel <sha> <projekt> | abbau <projekt>" ;;
esac

SHA_ARG="${2:-}"
case "$SHA_ARG" in ""|-*) fehler "<sha> fehlt oder beginnt mit '-'" ;; esac
SHA="$(g rev-parse --verify --quiet "$SHA_ARG^{commit}")" \
  || fehler "<sha> '$SHA_ARG' ist hier kein Commit — vorher holen (git fetch …)"
PROJEKT=""
if [ "$MODUS" = stapel ]; then
  PROJEKT="${3:-}"; projekt_pruefen "$PROJEKT"
  # Gibt es das Compose-Projekt schon (Container, Volumes oder Netze mit seinem
  # Label), bricht der Lauf ab, BEVOR er etwas anfasst: `up` und der Abbau bei
  # einer verfehlten Messung träfen sonst den bestehenden Stapel (#154).
  _etikett="label=com.docker.compose.project=$PROJEKT"
  _da="$(docker ps -aq --filter "$_etikett" 2>/dev/null)" \
    && _da="$_da$(docker volume ls -q --filter "$_etikett" 2>/dev/null)" \
    && _da="$_da$(docker network ls -q --filter "$_etikett" 2>/dev/null)" \
    || fehler "docker scheiterte — Stapel-Kollision nicht prüfbar" 5
  [ -z "$_da" ] || fehler "Das Compose-Projekt $PROJEKT gibt es schon — anderer Name, oder erst: sh scripts/fremd-pruefen.sh abbau $PROJEKT (nichts angefasst)" 2
fi

# ── Aufräumen: alles mit Lauf-Kennung, auch bei Abbruch ─────────────────────
ID="$(date +%s)-$$"
K="pokecollect-fremd-$ID"           # Präfix für Container und Zwischen-Abbilder
# Je Lauf ein zufälliger Wert als Label an JEDEM Container: Aufräumen entfernt
# nur Container mit DIESEM Wert, nicht alles, was zufällig das Namenspräfix
# trägt (NA1).
LAUF="$(head -c 12 /dev/urandom | od -An -tx1 | tr -d ' \n')"
[ -n "$LAUF" ] || fehler "Zufallswert für die Lauf-Kennung fehlt" 5
ARBEIT="$(mktemp -d)"
BAUM="$ARBEIT/baum"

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
  ende 2
fi
g archive --format=tar -o "$(hp "$ARBEIT/auszug.tar")" "$SHA" \
  || fehler "git archive scheiterte (z. B. ein unter Windows ungültiger Pfad wie 'a:b.py' oder 'nul')"
tar_sauber -tvf "$ARBEIT/auszug.tar" > "$ARBEIT/tar-liste.txt"
if grep -qv '^[-d]' "$ARBEIT/tar-liste.txt"; then
  grep -v '^[-d]' "$ARBEIT/tar-liste.txt" >&2
  fehler "Tar-Auszug enthält Einträge, die keine Datei und kein Ordner sind"
fi
mkdir "$BAUM"
# Scheitert tar -x (Dateiname zu lang, Kollision durch Groß-/Kleinschreibung),
# ist das ein Auszugsfehler (2), keine Infrastruktur (5): Der Trap hätte das
# als 5 beschriftet (#158).
tar_sauber -xf "$ARBEIT/auszug.tar" -C "$BAUM" \
  || fehler "Auszug des fremden Baums scheiterte (tar -x, z. B. Dateiname zu lang oder Groß-/Kleinschreibung) — der Baum wird nicht geprüft" 2
# AUSZUG-PRUEFEN-ANFANG
# Der Auszug muss dem Commit gleichen (#158): MSYS-tar ersetzt bei `Kollision` +
# `kollision/` die Datei still durch den Ordner und endet mit 0 — der geprüfte
# Baum wäre ein anderer als der Commit. Soll = alle Dateipfade des Commits
# (git ls-tree), Ist = die ausgepackten Dateien; dazu nichts, was weder Datei
# noch Ordner ist.
cut -f2- "$LISTE" | LC_ALL=C sort > "$ARBEIT/soll.txt"
( cd "$BAUM" && find . -type f | sed 's#^\./##' ) | LC_ALL=C sort > "$ARBEIT/ist.txt"
( cd "$BAUM" && find . ! -type f ! -type d ) > "$ARBEIT/fremdart.txt"
if ! cmp -s "$ARBEIT/soll.txt" "$ARBEIT/ist.txt" || [ -s "$ARBEIT/fremdart.txt" ]; then
  echo "FEHLER: Der Auszug weicht vom Commit ab (links nur im Commit, rechts nur ausgepackt):" >&2
  LC_ALL=C comm -3 "$ARBEIT/soll.txt" "$ARBEIT/ist.txt" | head -20 | sed 's/^/  /' >&2
  sed 's/^/  Weder Datei noch Ordner: /' "$ARBEIT/fremdart.txt" | head -5 >&2
  fehler "Der ausgepackte Baum ist nicht der Baum des Commits (z. B. Groß-/Kleinschreibung: Datei und Ordner gleichen Namens) — er wird nicht geprüft" 2
fi
# AUSZUG-PRUEFEN-ENDE
[ -d "$BAUM/backend/app" ] && [ -d "$BAUM/backend/tests" ] && [ -d "$BAUM/web" ] \
  || fehler "Der Commit ist kein Stand dieses Repos (backend/app, backend/tests, web fehlen)"
echo "✓ Auszug $SHA geprüft (keine Links, keine Filter) und ausgepackt"

# ── 1. Bau- und Abhängigkeitsdateien gleich der vertrauten Kopie ─────────────
VERTRAUT="backend/Dockerfile backend/requirements.txt backend/requirements-dev.txt
backend/requirements.in backend/requirements-dev.in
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
  ende 3
fi
echo "✓ Bau- und Abhängigkeitsdateien gleich der vertrauten Kopie"

# Jede geänderte Datei kann das Ergebnis fälschen (Kopfkommentar „Was grün
# heißt") — darum alle, nicht nur die Prüf-Konfiguration.
BASIS="$(g merge-base HEAD "$SHA")" || fehler "kein gemeinsamer Vorfahre mit HEAD"
GEAENDERT="$(g diff --name-only --no-renames "$BASIS" "$SHA")"   # Umbenennung: alter UND neuer Pfad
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
# PROBE-ANFANG
probe() {  # $1 = Bezeichnung, Rest = docker-run-Optionen vor dem Abbild; Ziele in $ZIELE
  bez="$1"; shift
  echo "── Netzprobe: $bez"
  pst=0
  # shellcheck disable=SC2086
  PROBE_N=$((PROBE_N + 1))
  docker run --rm --name "$K-probe-$PROBE_N" --label "pokecollect-fremd-lauf=$LAUF" "$@" -v "$PROBE:/probe.py:ro" "$PY" python3 -I -S /probe.py $ZIELE \
    > "$ARBEIT/probe.txt" 2>&1 || pst=$?
  maskiert "$ARBEIT/probe.txt"
  [ "$pst" -eq 0 ] && return 0
  # Läuft die Probe selbst nicht (Docker weg, docker run 125-127), ist das
  # Infrastruktur (5); nur eine MESSUNG, die abweicht, ist 4.
  if ! docker_da || [ "$pst" -ge 125 ]; then
    maskiert "$ARBEIT/probe.txt" >&2
    fehler "Netzprobe '$bez' lief nicht (Exit $pst) — Infrastruktur" 5
  fi
  echo "FEHLER: Netzprobe '$bez' weicht ab — Lauf abgebrochen" >&2; ende 4
}
# PROBE-ENDE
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
if [ "$st" -ne 0 ]; then
  maskiert "$ARBEIT/probe-bau.txt" >&2
  # Nur eine Messung, die abweicht (die Probe druckt FALSCH), ist 4; ein Bau, der
  # an Docker scheitert (Daemon, Abbild nicht ladbar), ist Infrastruktur (5).
  if docker_da && grep -q '^FALSCH' "$ARBEIT/probe-bau.txt" < /dev/null; then
    echo "FEHLER: Netzprobe im Bau weicht ab — Lauf abgebrochen" >&2; ende 4
  fi
  fehler "Docker-Bau der Netzprobe scheiterte (Exit $st) — Infrastruktur" 5
fi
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
    | docker build -q -t "$K-deps-$3" -f - "$(hp "$ROOT/$1")" >/dev/null \
    || fehler "Bau der vertrauten Abhängigkeiten ($3) scheiterte — Infrastruktur, kein Urteil über den fremden Code" 5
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
  FREMD_GESTARTET=1   # der Bau führt fremden Code aus (npm run build …)
  STAPEL_OFFEN=1
  fremd_bauen backend '^RUN pip install' api "$PROJEKT-api" || rot_oder_infra "API-Bau rot"
  fremd_bauen web '^RUN npm ci' web "$PROJEKT-web" --build-arg NEXT_PUBLIC_API_URL=http://localhost:8000 \
    || rot_oder_infra "Web-Bau rot"
  # Projektordner = die VERTRAUTE Kopie: Compose liest dort `.env` (Variablen,
  # COMPOSE_*); eine `.env` aus dem fremden Stand darf den Stapel nicht
  # steuern. Aus dem Auszug braucht der Stapel keine Datei mehr.
  FREMD_IM_NETZ=1   # ab `up` teilt fremder Code den Namensraum der db
  compose "$PROJEKT" up -d --no-build --wait db api web || rot_oder_infra "Stapel startet nicht"
  STAPEL_DB="$(compose "$PROJEKT" ps -q db)"
  [ -n "$STAPEL_DB" ] || fehler "db-Container des Stapels nicht gefunden" 5
  # Der fremde Code läuft hier schon (FREMD_IM_NETZ): Weicht die Messung ab,
  # ist das Exit 1 (ende() macht aus 4 danach eine 1) — ein Port, der nach
  # `up --wait` schließt, oder ein Eintrag in /etc/hosts, den api (root) im
  # geteilten Namensraum der db schreibt, sind Befunde über den fremden Code.
  ZIELE="$GESPERRT erreichbar=127.0.0.1:5432 erreichbar=127.0.0.1:8000 erreichbar=127.0.0.1:3000"
  probe "im Namensraum des Stapels" --network "container:$STAPEL_DB"
  STAPEL_OFFEN=""
  melde_geaendert
  echo "✓ Stapel $PROJEKT steht (kein Docker-Netz, nur lo — gemessen). Proben im Stapel mit"
  echo "  --network container:$STAPEL_DB  (db 127.0.0.1:5432, api :8000, web :3000)"
  echo "  Abbau:"
  echo "  sh scripts/fremd-pruefen.sh abbau $PROJEKT"
  ende 0
fi

# ── 4. Was-ist-neu (Gate 0) ohne Netz ───────────────────────────────────────
echo "── Gate 0: Was-ist-neu-Notizen stammen aus den Quellen (ohne Netz)"
FREMD_GESTARTET=1   # ab hier läuft fremder Code
docker run --rm --name "$K-c-gate0" --label "pokecollect-fremd-lauf=$LAUF" --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
  -v "$(hp "$BAUM"):/w:ro" -w /w node:22-alpine node web/scripts/generate-whatsnew.mjs --check \
  || rot_oder_infra "Gate 0 rot"

# ── 5. Backend-Tests im Netz-Namensraum der DB (kein Docker-Netz) ───────────
DB="$K-db"
docker run -d --name "$DB" --label "pokecollect-fremd-lauf=$LAUF" --network none \
  -e POSTGRES_USER=pokecollect -e POSTGRES_PASSWORD=pokecollect \
  -e POSTGRES_DB=pokecollect_test postgres:16-alpine >/dev/null \
  || fehler "Wegwerf-Postgres startet nicht — Infrastruktur" 5
i=0
# Über TCP warten: Der Init-Server des Entrypoints lauscht nur am Socket —
# ein Socket-pg_isready meldete bereit, bevor 127.0.0.1:5432 offen war.
until docker exec "$DB" pg_isready -h 127.0.0.1 -U pokecollect >/dev/null 2>&1; do
  i=$((i + 1)); [ "$i" -gt 60 ] && fehler "Postgres kam nicht hoch" 5; sleep 1
done
ZIELE="$GESPERRT erreichbar=127.0.0.1:5432"
probe "im Netz-Namensraum der Test-DB" --network "container:$DB"

echo "── Backend: vertrautes Abbild + Prüf-Abhängigkeiten, fremder Code schreibgeschützt"
ABBILDER="$ABBILDER $K-api $K-test"
docker build -q -t "$K-api" "$(hp "$ROOT/backend")" >/dev/null \
  || fehler "Bau des vertrauten Backend-Abbilds scheiterte — Infrastruktur" 5
printf 'FROM %s-api\nCOPY requirements-dev.txt requirements.txt /app/\nRUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r /app/requirements-dev.txt\n' "$K" \
  | docker build -q -t "$K-test" -f - "$(hp "$ROOT/backend")" >/dev/null \
  || fehler "Bau des vertrauten Test-Abbilds scheiterte — Infrastruktur" 5
status=0
FREMD_IM_NETZ=1   # ab hier läuft fremder Code im Namensraum der Test-DB
docker run --rm --name "$K-c-pytest" --label "pokecollect-fremd-lauf=$LAUF" --network "container:$DB" --read-only --tmpfs /tmp \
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
# Nur grün/rot: Der Exit-Code kommt aus dem Prozess des fremden Codes (os._exit(125)
# wäre sonst ein „Infrastrukturfehler“).
[ "$status" -eq 0 ] || rot_oder_infra "Backend-Tests rot (Exit $status)"

# ── 6. Web ohne Netz ────────────────────────────────────────────────────────
echo "── Web: next build ohne Netz (auf dem vertrauten Abhängigkeits-Abbild)"
ABBILDER="$ABBILDER $K-web $K-lint"
fremd_bauen web '^RUN npm ci' web "$K-web" || rot_oder_infra "Web-Bau rot"
fremd_bauen web '^RUN npm ci' web "$K-lint" --target builder \
  || rot_oder_infra "Web-Bau (builder) rot"
docker run --rm --name "$K-c-lint" --label "pokecollect-fremd-lauf=$LAUF" --network none "$K-lint" npm run lint || rot_oder_infra "Lint rot"
docker run --rm --name "$K-c-wasistneu" --label "pokecollect-fremd-lauf=$LAUF" --network none "$K-lint" npm run check:whatsnew || rot_oder_infra "Was-ist-neu rot"

melde_geaendert
echo "✓ Fremd-Gates grün (Netz gemessen gesperrt) — zählt erst nach dem Lesen des ganzen Diffs"
