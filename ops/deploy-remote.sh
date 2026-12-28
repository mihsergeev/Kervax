#!/bin/sh
# Server-side half of ops/deploy.sh. Not run by hand: deploy.sh puts it into a run directory
# on production together with everything the run needs and starts it there.
#
#   sh run.sh start [run|rollback]    start the work detached from the ssh session, return at once
#   sh run.sh follow [run|rollback] [N]   print its log (from line N+1) until it is over, exit with its result
#   sh run.sh run | rollback          the work itself (what start launches)
#
# Why a separate process. 24.10.2026 a deploy started in the background died together with the
# shell that started it, and the panel was left in an unclear state: the build and the container
# recreation ran inside the ssh session, and a SIGHUP between "stop the old container" and
# "start the new one" leaves no container at all. Here the work runs as its own systemd unit
# (or setsid nohup where there is no systemd): a dropped connection only stops the log from
# reaching the screen, `ops/deploy.sh <host> --attach` picks it up again.
#
# What a run does:
#   lock          one deploy per panel at a time (flock on .deploy/lock)
#   snapshot      the images of the running containers are tagged :prev, the files of the
#                 previous delivery go into prev-src.tar, the container logs into logs/ -
#                 recreating a container used to take its whole log with it
#   unpack        the new sources, removal of stale files, the manifest
#   build         `compose build` separately from the start: a failed build rolls the sources
#                 back and leaves the running containers alone
#   up            `compose up -d --no-build`, seconds instead of minutes
#   verify        the live version from health, the scheduler version, code errors in the logs
#   on failure    the :prev images and the previous sources go back, unless the migration
#                 number changed (old code on a new schema is worse than a failed check)
#   on success    the previous :prev images and build cache older than 48 hours are removed,
#                 the last 10 run directories are kept
#
# Result: run.status in the run directory (ok, rolled-back, failed, snapshot-failed, build-failed,
# busy), the log
# is run.log. A rollback by hand (`ops/deploy.sh <host> --rollback`) uses the directory of the
# last run that changed the panel, with its own rollback.log and rollback.status. A run that changed
# nothing or put everything back does not count: its :prev tags return to the images they were on, and
# a run that failed while unpacking and restored the sources leaves the file `undone`. After a run that
# went back by itself (rolled-back) ops/deploy.sh goes lower only with --rollback-further.
set -u

RD=$(cd "$(dirname "$0")" && pwd)       # the run directory: <panel>/.deploy/<run>
DEPLOY_DIR=$(dirname "$RD")             # <panel>/.deploy
DIR=$(dirname "$DEPLOY_DIR")            # the panel directory
MODE="${1:-}"
case "$MODE" in start|follow) KIND="${2:-run}" ;; *) KIND="$MODE" ;; esac
case "$KIND" in run|rollback) ;; *) echo "usage: run.sh start|follow [run|rollback] | run | rollback" >&2; exit 2 ;; esac
LOG="$RD/$KIND.log"
STATUS="$RD/$KIND.status"

# shellcheck disable=SC1091
. "$RD/params"    # FILES SERVICES EPOCH VERSION PREV_VERSION REV SRC_SHA256

# Секунды от начала прогона у каждого шага: по ним видно, что занимает время выкладки
# (сборка, остановка старого планировщика, приемка агентов), а не гадать по общему итогу.
T0=$(date -u +%s)  # date -u: отдельно от date +%s в отсчете паузы планировщика (тесты подменяют его часами с шагом)
step() { printf '\n→ %s  [+%ss]\n' "$*" "$(( $(date -u +%s) - T0 ))"; }
note() { printf '  %s\n' "$*"; }

# The :prev tags as this run found them. The containers did not change or came back, so what :prev kept
# before is still the way back of the last deploy: without the tag `docker image prune` would take it.
return_prev() {
    while read -r name id; do
        [ -z "$id" ] || docker tag "$id" "$name:prev" || note "could not return $name:prev to $id"
    done < "$RD/prev-tags"
}

finish() {
    if [ "$MODE" = run ] && [ -f "$RD/prev-tags" ]; then
        # `failed` after the start of the containers: which release runs is not known, :prev stays
        case "$1" in
            ok) ;;
            failed) [ -f "$RD/run-up.log" ] || return_prev ;;
            *) return_prev ;;
        esac
    fi
    # status is written last and atomically: follow treats its appearance as "the run is over"
    printf '%s\n' "$1" > "$STATUS.tmp" && mv "$STATUS.tmp" "$STATUS"
    note "result: $1 in $(( $(date -u +%s) - T0 )) s"
    exit "${2:-1}"
}

dc() { env KERVAX_DEPS_EPOCH="$EPOCH" docker compose $FILES "$@"; }

agent_source_guard_enabled() {
    [ "${AGENT_SOURCE_GUARD:-0}" = 1 ]
}

effective_agent_source_guard() {
    resolver="$DIR/ops/agent-source-guard-enabled.py"
    [ -f "$resolver" ] || resolver=/lib65/kervax/agent-source-guard-enabled.py
    if [ -f "$resolver" ]; then
        python3 "$resolver" --dir "$DIR" $FILES
    elif grep -Eq '^[[:space:]]*(export[[:space:]]+)?KERVAX_AGENT_SOURCE_GUARD[[:space:]]*=' "$DIR/.env" || [ "${KERVAX_AGENT_SOURCE_GUARD+x}" = x ]; then
        note "guard configuration resolver missing" >&2
        return 1
    else
        printf '0\n'
    fi
}

refresh_proxy_peers() {
    agent_source_guard_enabled || return 0
    if [ -f "$DIR/ops/agent-proxy-peers-setup.sh" ]; then
        sh "$DIR/ops/agent-proxy-peers-setup.sh" "$DIR" $FILES
    else
        # A rollback can restore sources older than the optional host helper.
        systemctl restart kervax-agent-proxy-peers.service
    fi
}

health() {
    docker exec kervax-backend-1 python -c 'import urllib.request;print(urllib.request.urlopen("http://localhost:8000/api/health", timeout=5).read().decode())' 2>/dev/null
}

migration() {
    pw=$(grep '^KERVAX_DB_PASSWORD=' "$DIR/.env" 2>/dev/null | cut -d= -f2-)
    result=$(PGPASSWORD="$pw" docker exec -e PGPASSWORD kervax-db-1 psql -U kervax -d kervax -tAc 'select version_num from alembic_version' 2>/dev/null) || return 1
    # An unavailable database or multiple heads is not evidence that rollback is safe.
    case "$result" in ''|*[!A-Za-z0-9_]*) return 1 ;; esac
    printf '%s\n' "$result"
}

# `up` of the services also recreates db when its definition changed (stop_grace_period,
# command, image): compose recreates diverged dependencies. Postgres then restarted under the
# old backend and scheduler still running: an alert POSTed just before the restart could not
# record its outcome, became uncertain and was sent again 15 minutes later, ingest and stages
# failed for the restart. So with a changed db the services stop first (each within its own
# stop_grace_period, the scheduler finishes its stage), then db and the release start.
# Without `config --hash` (old compose) nothing changes.
db_changed() {
    want=$(dc config --hash db 2>/dev/null | awk '$1 == "db" { print $2 }')
    have=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.config-hash"}}' kervax-db-1 2>/dev/null)
    [ -n "$want" ] && [ -n "$have" ] && [ "$want" != "$have" ]
}

# The services stop only once the db image is here: a pull that fails (a wrong digest, no
# registry) must not leave the panel without backend and scheduler, and the download must not
# add to the downtime. A deploy without registry access has the image locally already.
# `image inspect` of a missing image exits 0 with empty output on some docker versions.
db_image_ready() {
    img=$(dc config --images db 2>/dev/null | head -n 1)
    [ -n "$img" ] && [ -n "$(docker image inspect -f '{{.Id}}' "$img" 2>/dev/null)" ] && return 0
    dc pull db > "$RD/$KIND-pull.log" 2>&1
}

# Compose waits for a healthy backend as long as its start_period allows (10 minutes in scale mode, for
# long migrations), and it waited all of it for a release whose code does not import: uvicorn starts dead
# workers again and again, the container itself keeps running, and the panel was down for 12 minutes
# before the rollback began. So the backend is watched meanwhile. A fall is a restart of the container or
# 3 dead workers. The third fall or a later one, 30 s or more after the first and not healthy, is a loop:
# compose is stopped and the start has failed. Only a new fall is judged: a long migration has none and
# is waited for as before, also when it began after a few falls. The container that ran before
# (the same id) does not count: it may be the broken one this start replaces.
# setsid: the docker CLI runs compose as a process of its own. The whole group is stopped, and is gone
# before the rollback starts the next compose.
start_services() {
    old=$(docker inspect -f '{{.Id}}' kervax-backend-1 2>/dev/null)
    setsid env KERVAX_DEPS_EPOCH="$EPOCH" docker compose $FILES up -d --no-build $SERVICES > "$RD/$KIND-up.log" 2>&1 &
    up_pid=$!; polls=0; last=0; loop=0
    while kill -0 "$up_pid" 2>/dev/null; do
        sleep 1
        # id, restarts, health (nothing without a healthcheck)
        set -- $(docker inspect -f '{{.Id}} {{.RestartCount}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' kervax-backend-1 2>/dev/null)
        [ "${1:-$old}" != "$old" ] && [ "${3:-}" != healthy ] || continue
        dead=$(docker logs "$1" 2>&1 | grep -c 'Child process \[[0-9]*\] died')
        falls=$((${2:-0} + dead / 3))
        [ "$last" = 0 ] || polls=$((polls + 1))
        # against the most seen so far: a log that could not be read once is not a new fall the next time
        [ "$falls" -gt "$last" ] || continue
        last=$falls
        [ "$falls" -ge 3 ] && [ "$polls" -ge 30 ] || continue
        # on a slow docker the state above is old by now: the backend may have come up while the log was read
        [ "$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$1" 2>/dev/null)" != healthy ] || continue
        note "the new backend falls over after every start (restarts: $2, dead workers: $dead), not waiting for it any longer"
        loop=1; i=0
        kill -TERM "-$up_pid" 2>/dev/null
        while [ "$i" -lt 30 ] && kill -0 "-$up_pid" 2>/dev/null; do sleep 1; i=$((i + 1)); done
        kill -KILL "-$up_pid" 2>/dev/null
        break
    done
    wait "$up_pid"
    rc=$?
    [ "$loop" = 0 ] || [ "$rc" != 0 ] || rc=1
    return "$rc"
}

# A pipe to tail hides compose's exit status on POSIX sh. Keep the useful last lines,
# but an old healthy backend must not turn a failed frontend recreation into success.
up() {
    refresh_proxy_peers || return 1
    if db_changed; then
        if ! db_image_ready; then
            tail -3 "$RD/$KIND-pull.log" 2>/dev/null
            note "the db image is neither local nor pulled (see $KIND-pull.log) - the services were not stopped"
            return 1
        fi
        note "the db definition changed, compose recreates it: stopping $SERVICES first"
        dc stop $SERVICES > "$RD/$KIND-stop.log" 2>&1 || note "stop failed (see $KIND-stop.log), compose recreates them anyway"
    fi
    start_services
    rc=$?
    tail -6 "$RD/$KIND-up.log"
    [ "$rc" = 0 ] || return "$rc"
    if agent_source_guard_enabled; then
        UP_FINISHED_AT=$(python3 -c 'import time; print(time.time())') || return 1
    fi
    refresh_proxy_peers
}

# wait until health answers with the wanted version and a reachable database
wait_version() {
    want="$1"; i=0
    while [ "$i" -lt 60 ]; do
        h=$(health)
        case "$h" in *"\"version\":\"$want\""*'"db":"ok"'*|*'"db":"ok"'*"\"version\":\"$want\""*) return 0 ;; esac
        sleep 3; i=$((i + 1))
    done
    note "health: ${h:-no answer}"
    return 1
}

image_ref() { docker inspect -f '{{.Config.Image}}' "kervax-$1-1" 2>/dev/null; }
image_name() { printf '%s' "$1" | sed 's/:[^:/]*$//'; }

# The files of the previous delivery back in place, the new ones it did not have removed.
restore_sources() {
    [ -f "$RD/prev-src.tar" ] || { note "no previous sources saved - the files stay new"; return 1; }
    cd "$DIR" || return 1
    # prev-list also exists on the first managed deploy: it lists every pre-existing
    # file that this delivery can overwrite, even if there was no old manifest.
    old_list="$RD/prev-list"
    [ -f "$old_list" ] || old_list="$RD/prev-manifest"
    [ -f "$old_list" ] || return 1
    LC_ALL=C sort "$old_list" > "$RD/.old" || return 1
    { cat "$RD/manifest.txt" && printf '%s\n' agent-dist/manifest.json agent-dist/manifest.sig; } > "$RD/.new-unsorted" || return 1
    LC_ALL=C sort -u "$RD/.new-unsorted" > "$RD/.new" || return 1
    LC_ALL=C comm -13 "$RD/.old" "$RD/.new" > "$RD/.added" || return 1
    while IFS= read -r f; do
        [ -z "$f" ] || rm -f -- "$f" || return 1
    done < "$RD/.added"
    # Free space occupied by newly added files before restoring the old archive.
    # This also makes recovery from a full filesystem during unpack possible.
    tar xf "$RD/prev-src.tar" || return 1
    rm -f "$RD/.old" "$RD/.new" "$RD/.new-unsorted" "$RD/.added"
    if [ -f "$RD/prev-manifest" ]; then
        cp "$RD/prev-manifest" .kervax-deployed || return 1
    else
        rm -f .kervax-deployed || return 1
    fi
    note "sources are back at the previous delivery"
}

# All or nothing: with one image gone the tags of the other services stay on what runs now
restore_images() {
    for pass in check tag; do
        ok=1
        for svc in $SERVICES; do
            row=$(grep "^$svc " "$RD/images" 2>/dev/null)
            ref=$(printf '%s\n' "$row" | cut -d' ' -f2)
            saved=$(printf '%s\n' "$row" | cut -d' ' -f3)
            [ -n "$ref" ] || { note "$svc: no previous image recorded"; ok=0; continue; }
            # New snapshots pin immutable ids; older run directories used only :prev tags.
            [ -n "$saved" ] || saved="$(image_name "$ref"):prev"
            if [ "$pass" = tag ]; then
                docker tag "$saved" "$ref" || ok=0
            elif ! docker image inspect "$saved" > /dev/null; then
                note "$svc: the image of $PREV_VERSION is no longer on this host, the containers stay as they are"
                ok=0
            fi
        done
        [ "$ok" = 1 ] || return 1
    done
}

unpack_failed() {
    note "could not publish the sources - restoring the previous delivery"
    if restore_sources; then : > "$RD/undone"; else note "could not restore the previous sources"; fi
    finish failed 1
}

# The containers of this release that write to the database and run now, one a line
running_writers() {
    names=$(docker ps --format '{{.Names}}') || return 1
    for svc in $SERVICES; do
        case "$svc" in backend|scheduler) printf '%s\n' "$names" | grep -x "kervax-$svc-1" ;; esac
    done
    return 0
}

# A backend that does not answer may be in the middle of its migrations, or be restarted by docker into them:
# they could be committed after the migration number was read, and the old code came up on the new
# schema. So it is stopped first (docker does not restart what was stopped). One that answers has its
# migrations behind it and goes on working: a rollback that is refused must not take it down, nor must
# one answer that was late.
hold_writers() {
    for pause in 2 2 0; do
        [ -z "$(health)" ] || return 0
        [ "$pause" = 0 ] || sleep "$pause"
    done
    held=$(running_writers) || { note "cannot list the containers - rollback is unsafe"; return 1; }
    [ -n "$held" ] || return 0
    note "the backend does not answer, stopping before the migration is read:" $held
    docker stop $held > /dev/null
    left=$(running_writers) && [ -z "$left" ] && return 0
    note "could not stop:" $left
    note "the backend may still change the schema - rollback is unsafe. By hand, as root on $(hostname):"
    note "  cd $DIR && docker compose $FILES stop $writers &&"
    note "  sh $RD/run.sh start rollback && sh $RD/run.sh follow rollback"
    return 1
}

rollback() {
    step "Rolling back to $PREV_VERSION"
    held=""; recreated=0
    case " $SERVICES " in *" scheduler "*) writers="backend scheduler" ;; *) writers=backend ;; esac
    if ! hold_writers || ! recreate_previous; then
        # no rollback: what was stopped for it runs again, as it would have without the stop. After compose
        # tried the previous release the scheduler container may be a new one, and it waits for a healthy backend
        [ "$recreated" = 0 ] || held=$(printf '%s\n' "$held" | grep -x kervax-backend-1)
        if [ -n "$held" ]; then
            note "starting again what was stopped:" $held
            docker start $held > /dev/null || note "could not start it"
        fi
        # compose creates the scheduler but does not start it until the backend is healthy
        if [ "$writers" != backend ] && now=$(running_writers) && ! printf '%s\n' "$now" | grep -qx kervax-scheduler-1; then
            note "✗ the scheduler is not running, no alerts are sent. Once the backend is healthy:"
            note "  cd $DIR && docker compose $FILES up -d --no-build scheduler"
        fi
        return 1
    fi
    if wait_version "$PREV_VERSION"; then
        note "the panel is back on $PREV_VERSION"
        for id in $failed; do docker rmi "$id" > /dev/null 2>&1; done
    else
        note "the panel did not come back on $PREV_VERSION - look at: docker compose $FILES logs --tail=50"
        return 1
    fi
    return 0
}

recreate_previous() {
    mig_now=$(migration) || { note "cannot read the current migration - rollback is unsafe"; return 1; }
    mig_before=$(cat "$RD/mig-before" 2>/dev/null)
    [ -n "$mig_before" ] || { note "no known previous migration - rollback is unsafe"; return 1; }
    if [ "$mig_now" != "$mig_before" ]; then
        note "the migration changed: $mig_before -> $mig_now. The old code does not know the new schema,"
        note "so no automatic rollback. By hand, once it is clear what the migration did, as root on $(hostname)"
        note "(one command, cut short it can be repeated from the start):"
        # The services stop first: a backend that falls over after its migrations is restarted by docker, and its
        # `alembic upgrade head` would take the database up again between the downgrade and the old containers.
        # The downgrade runs in a container of its own. && and </dev/null: pasted as a whole, nothing of it
        # goes to the stdin of that container or runs after a step that failed.
        note "  cd $DIR &&"
        note "  docker compose $FILES stop $writers &&"
        note "  docker compose $FILES run --rm --no-deps -T backend alembic downgrade $mig_before </dev/null &&"
        note "  sh $RD/run.sh start rollback && sh $RD/run.sh follow rollback"
        return 1
    fi
    failed=""
    for svc in $SERVICES; do
        ref=$(grep "^$svc " "$RD/images" 2>/dev/null | cut -d' ' -f2)
        [ -n "$ref" ] || continue
        # the image that did not pass goes away after the rollback, it has no tag left
        failed="$failed $(docker image inspect -f '{{.Id}}' "$ref" 2>/dev/null)"
    done
    # Do not recreate any container unless both parts of the rollback are usable.
    restore_images || return 1
    restore_sources || return 1
    recreated=1
    up || { note "compose could not recreate the previous release"; return 1; }
}

case "$MODE" in
start)
    if ! flock -n "$DEPLOY_DIR/lock" true; then
        echo "another deploy is running on this panel: $(readlink "$DEPLOY_DIR/current" 2>/dev/null)" >&2
        exit 75
    fi
    rm -f "$STATUS" "$RD/$KIND.pid"
    : > "$LOG"
    if command -v systemd-run >/dev/null 2>&1; then
        # its own unit: not tied to the ssh session, its output does not go anywhere but the log
        systemd-run --quiet --collect --unit="kervax-deploy-$(basename "$RD")-$KIND" \
            --property=StandardOutput=append:"$LOG" --property=StandardError=append:"$LOG" \
            sh "$RD/run.sh" "$KIND" || exit 1
    else
        setsid nohup sh "$RD/run.sh" "$KIND" >> "$LOG" 2>&1 < /dev/null &
    fi
    exit 0
    ;;
follow)
    # tail until status appears; a dead runner without a status is a crash, not a hang
    # the third argument: lines already shown (a reconnect continues where the screen stopped)
    n=0; seen="${3:-0}"
    while :; do
        lines=$(wc -l < "$LOG" 2>/dev/null || echo 0)
        if [ "$lines" -gt "$seen" ]; then
            sed -n "$((seen + 1)),${lines}p" "$LOG"
            seen=$lines
        fi
        if [ -f "$STATUS" ]; then
            sed -n "$((seen + 1)),\$p" "$LOG"
            case "$KIND:$(cat "$STATUS")" in run:ok|rollback:rolled-back) exit 0 ;; *) exit 1 ;; esac
        fi
        pid=$(cat "$RD/$KIND.pid" 2>/dev/null)
        if [ -n "$pid" ] && ! kill -0 "$pid" 2>/dev/null; then
            sleep 1
            [ -f "$STATUS" ] && continue
            echo "the deploy process is gone without a result (killed or the host rebooted): see $LOG"
            exit 1
        fi
        n=$((n + 1))
        [ -z "$pid" ] && [ "$n" -gt 30 ] && { echo "the deploy did not start: see $LOG"; exit 1; }
        sleep 1
    done
    ;;
esac

# --- the work itself, under the lock ----------------------------------------------------
echo $$ > "$RD/$KIND.pid"
exec 9>"$DEPLOY_DIR/lock"
flock -n 9 || finish busy 75
ln -sfn "$RD" "$DEPLOY_DIR/current"
cd "$DIR" || finish failed 1
printf '%s  %s %s -> %s on %s\n' "$(date '+%F %T')" "$MODE" "$PREV_VERSION" "$VERSION" "$(hostname)"

if [ "$MODE" = rollback ]; then
    AGENT_SOURCE_GUARD=$(effective_agent_source_guard) || finish failed 1
    rollback && finish rolled-back 0
    finish failed 1
fi

step "Snapshot of what is running now"
# exactly what deploy.sh packed, or nothing on the panel is touched
src_sha=$(sha256sum "$RD/src.tar" 2>/dev/null | cut -d' ' -f1)
if [ -z "${SRC_SHA256:-}" ] || [ "$src_sha" != "$SRC_SHA256" ]; then
    note "the delivered sources differ from what was sent (sha256) - nothing was changed"
    finish failed 1
fi
tar tf "$RD/src.tar" > /dev/null 2>&1 || finish failed 1
# compose.yml passes the panel's secrets as files made from .env (secrets: environment), and compose
# refuses to start a service whose secret variable is missing from it, even an empty one is enough.
# Without these three the panel cannot run anyway: said here, before anything changes.
env_has() { grep -Eq "^[[:space:]]*(export[[:space:]]+)?$1[[:space:]]*=" "$DIR/.env"; }
for k in KERVAX_JWT_SECRET KERVAX_ADMIN_PASSWORD KERVAX_DB_PASSWORD; do
    env_has "$k" || { note "$DIR/.env has no $k line, compose cannot start the panel - nothing was changed"; finish failed 1; }
done
# KERVAX_BACKUP_KEY may be empty, but installs older than 1.8.27 have no line of it at all. Appended
# in place: the rest of .env, its owner, mode and inode stay as they are.
if ! env_has KERVAX_BACKUP_KEY; then
    { [ -z "$(tail -c 1 "$DIR/.env")" ] || echo; echo 'KERVAX_BACKUP_KEY='; } >> "$DIR/.env" || finish failed 1
    note "an empty KERVAX_BACKUP_KEY= added to .env (compose needs the line)"
fi
# caddy loads one configuration for all its sites and refuses it whole over a wrong domain or address on the
# panel's labels, and after a restart it serves no site at all. .env is edited by hand, so the running caddy is
# asked about the labels compose makes of it, before anything changes. A deployment without these labels or a
# caddy that cannot be asked goes on as before.
caddy_refuses() {   # $1 - container, $2 - site, $3 - list
    # the last line of a refusal is "Error: ..." or, from newer versions, a line of the json log
    printf '%s {\n@denied not remote_ip 127.0.0.1/32 %s\nabort @denied\n}\n' "$2" "$3" |
        docker exec -i "$1" caddy validate --adapter caddyfile --config - 2>&1 |
        tail -n 1 | sed -n -e 's/^{"level":"error","ts":[^,]*,"msg":"\(.*\)"}$/Error: \1/' -e 's/\\"/"/g' \
        -e 's/^Error: \(.*remote_ip: \)\{0,1\}//p'
}
# an image of your own build has any name, the command of caddy-docker-proxy tells it
caddy=$(docker inspect -f '{{slice .Name 1}}|{{.Config.Image}}|"{{.Path}}" {{json .Args}}' $(docker ps -q) 2>/dev/null |
    awk -F'|' '$2 ~ /caddy-docker-proxy/ { if (img == "") img = $1; next }
        /\|.*caddy(" \["|","| )docker-proxy[" \\]/ { if (cmd == "") cmd = $1 }
        END { r = img != "" ? img : cmd; if (r != "") print r }')
if [ -n "$caddy" ] && [ -z "$(caddy_refuses "$caddy" kervax.example.com "")" ]; then
    labels=$(dc config --format json 2>/dev/null) || labels=""
    label() { printf '%s\n' "$labels" | sed -n "s/^ *\"$1\": \"\(.*\)\",\{0,1\}\$/\1/p" | head -n 1; }
    site=$(label caddy); why=""
    [ -z "$site" ] || why=$(caddy_refuses "$caddy" "$site" "$(label 'caddy\.handle_1\.@denied\.not\.remote_ip')")
    labels=""
    if [ -n "$why" ]; then
        note "caddy does not take the panel's labels and may stop serving every site: $why"
        note "check KERVAX_DOMAIN and KERVAX_ALLOW_IPS in $DIR/.env - nothing was changed"
        finish failed 1
    fi
fi
migration > "$RD/mig-before" || { note "cannot read the migration - nothing was changed"; finish snapshot-failed 1; }
note "migration: $(cat "$RD/mig-before")"
: > "$RD/images" || finish snapshot-failed 1
: > "$RD/old-prev" || finish snapshot-failed 1
: > "$RD/prev-tags" || finish snapshot-failed 1
mkdir -p "$RD/logs" || finish snapshot-failed 1
for svc in $SERVICES; do
    ref=$(image_ref "$svc")
    if [ -z "$ref" ]; then
        # no container (a run that died halfway before this one): keep whatever :prev there is
        note "$svc: no container, :prev stays as it was"
        continue
    fi
    name=$(image_name "$ref")
    case "${ref##*/}" in *:*) ;; *) ref="$ref:latest" ;; esac
    old=$(docker image inspect -f '{{.Id}}' "$name:prev" 2>/dev/null)
    cur=$(docker inspect -f '{{.Image}}' "kervax-$svc-1")
    [ -n "$cur" ] || finish snapshot-failed 1
    echo "$svc $ref $cur" >> "$RD/images" || finish snapshot-failed 1
    [ -n "$old" ] && [ "$old" != "$cur" ] && echo "$old" >> "$RD/old-prev"
    [ -z "$old" ] || echo "$name $old" >> "$RD/prev-tags" || finish snapshot-failed 1
    docker tag "$cur" "$name:prev" || finish snapshot-failed 1
    note "$svc: $name:prev"
    # the log of the container about to be recreated, with timestamps - otherwise it is gone
    { docker logs --timestamps "kervax-$svc-1" 2>&1; printf '%s\n' "$?" > "$RD/logs/$svc.rc"; } \
        | gzip -1 > "$RD/logs/$svc.log.gz" || finish snapshot-failed 1
    [ "$(cat "$RD/logs/$svc.rc" 2>/dev/null)" = 0 ] || finish snapshot-failed 1
    rm -f "$RD/logs/$svc.rc"
done
note "container logs saved: $(du -sh "$RD/logs" | cut -f1)"
if [ -f .kervax-deployed ]; then
    cp .kervax-deployed "$RD/prev-manifest" || finish snapshot-failed 1
fi
# Include stale files too: orphan removal must be reversible. A first delivery has no
# manifest, but still has existing configuration and sources worth preserving.
cat "$RD/manifest.txt" "$RD/stale.txt" > "$RD/.snapshot-candidates" || finish snapshot-failed 1
[ ! -f "$RD/prev-manifest" ] || cat "$RD/prev-manifest" >> "$RD/.snapshot-candidates" || finish snapshot-failed 1
printf '%s\n' agent-dist/manifest.json agent-dist/manifest.sig >> "$RD/.snapshot-candidates" || finish snapshot-failed 1
LC_ALL=C sort -u "$RD/.snapshot-candidates" > "$RD/.snapshot-list" || finish snapshot-failed 1
while IFS= read -r f; do
    if [ -f "$f" ] || [ -L "$f" ]; then printf '%s\n' "$f" || exit 1; fi
done < "$RD/.snapshot-list" > "$RD/prev-list" || finish snapshot-failed 1
tar cf "$RD/prev-src.tar" -T "$RD/prev-list" || finish snapshot-failed 1
tar tf "$RD/prev-src.tar" > /dev/null || finish snapshot-failed 1
note "previous sources saved: $(wc -l < "$RD/prev-list") files"

step "Unpacking $REV"
tar xf "$RD/src.tar" -C "$DIR" || unpack_failed
if [ -s "$RD/stale.txt" ]; then
    while IFS= read -r f; do [ -z "$f" ] || rm -f -- "$f" || unpack_failed; done < "$RD/stale.txt"
    find . -type d -empty -not -path './data/*' -not -path './.git/*' -not -path './.deploy/*' -delete 2>/dev/null || true
    note "stale files removed: $(wc -l < "$RD/stale.txt")"
fi
if [ -f "$RD/agent.tar" ]; then
    tar xf "$RD/agent.tar" -C "$DIR/agent-dist" || unpack_failed
    note "signed agent release delivered"
fi
cp "$RD/manifest.txt" .kervax-deployed || unpack_failed

# compose.yml passes the panel's secrets as files made from the .env values (secrets: environment),
# which compose knows since 2.23.1. An older one could not start this release: it fails like a
# build, and the previous sources come back. A version it does not print plainly is let through.
compose_too_old() {
    cv=$(docker compose version --short 2>/dev/null | sed 's/^v//; s/[^0-9.].*//')
    case "$cv" in [0-9]*.[0-9]*.[0-9]*) ;; *) return 1 ;; esac
    [ "$(printf '%s\n2.23.1\n' "$cv" | sort -t . -k 1,1n -k 2,2n -k 3,3n | head -n 1)" = 2.23.1 ] && return 1
    echo "docker compose $cv is older than 2.23.1, which compose.yml needs" > "$RD/build.log"
}

step "Building: $SERVICES"
if compose_too_old || ! dc build $SERVICES > "$RD/build.log" 2>&1; then
    tail -20 "$RD/build.log"
    note "the build failed - the containers were not touched"
    restored=1
    restore_images || restored=0
    restore_sources || restored=0
    [ "$restored" = 1 ] || { note "could not restore the previous delivery"; finish failed 1; }
    finish build-failed 1
fi
tail -3 "$RD/build.log"

step "Starting: $SERVICES"
AGENT_SOURCE_GUARD=0
AGENT_SOURCE_GUARD=$(effective_agent_source_guard) || {
        note "cannot resolve the effective agent guard setting - containers were not touched"
        restore_images && restore_sources || { finish failed 1; }
        finish snapshot-failed 1
}
if agent_source_guard_enabled; then
    if ! python3 "$DIR/ops/agent-source-live-check.py" --capture "$RD/agent-source-baseline.json"; then
        note "agent acceptance baseline unavailable - containers were not touched"
        restore_images && restore_sources || { finish failed 1; }
        finish snapshot-failed 1
    fi
fi
UP_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)
if ! up; then
    note "compose failed to start the release"
    rollback && finish rolled-back 1
    finish failed 1
fi
UP_DONE=$(date +%s)
# Without scale mode the backend runs the scheduler itself. A scheduler container left from that mode
# is in no compose file: compose passes it by, and it stays on the old code holding the scheduler lock,
# so the release just started would never send an alert. Only that container goes, not every orphan of
# the project (--remove-orphans): those may be someone's own.
case " $SERVICES " in
*" scheduler "*) ;;
*)
    if docker inspect -f '{{json .Config.Cmd}}' kervax-scheduler-1 2>/dev/null | grep -qF app.scheduler_run; then
        note "removing the scheduler container left from scale mode: the backend does its work now"
        docker stop -t 60 kervax-scheduler-1 >/dev/null 2>&1
        docker rm -f kervax-scheduler-1 >/dev/null 2>&1 || note "could not remove it: docker rm -f kervax-scheduler-1"
    fi
    ;;
esac

step "Verifying"
BAD=0
if wait_version "$VERSION"; then
    note "health: $VERSION, db ok"
else
    note "✗ health does not answer with $VERSION"; BAD=1
fi
if [ "$BAD" = 0 ] && agent_source_guard_enabled; then
    python3 "$DIR/ops/agent-source-live-check.py" --verify "$RD/agent-source-baseline.json" --since "$UP_FINISHED_AT" || BAD=1
fi
case " $SERVICES " in
*" scheduler "*)
    # the scheduler is the one sending alerts: a forgotten one leaves them on the old code.
    # Its first tick goes right after the start - give it time to fall over if it is going to:
    # 30 s since the start (compose starts it once the backend is healthy, before `up` returns).
    # The health and agent checks above already took part of that, wait only for the rest.
    left=$((30 - ($(date +%s) - UP_DONE)))
    [ "$left" -le 0 ] || sleep "$left"
    sch=$(docker exec kervax-scheduler-1 sed -n 's/^\s*version: str = "\([0-9.]*\)".*/\1/p' /srv/app/config.py 2>/dev/null | head -1)
    note "scheduler: ${sch:-not running}"
    [ "$sch" = "$VERSION" ] || { note "✗ the scheduler is not on $VERSION"; BAD=1; }
    ;;
esac
err=$(docker logs --since "$UP_AT" kervax-backend-1 2>&1 | grep -ciE 'traceback|critical')
note "tracebacks in the backend log: $err"
[ "$err" = 0 ] || BAD=1
if docker inspect kervax-scheduler-1 >/dev/null 2>&1; then
    # in the scheduler a traceback can be a network error of one stage (Telegram is down), that
    # is no reason to roll back; an error in the code itself is
    code=$(docker logs --since "$UP_AT" kervax-scheduler-1 2>&1 \
        | grep -E '^[A-Za-z_.]*(NameError|AttributeError|ImportError|ModuleNotFoundError|TypeError|SyntaxError|UnboundLocalError|KeyError|IndentationError)\b' | sort | uniq -c)
    tb=$(docker logs --since "$UP_AT" kervax-scheduler-1 2>&1 | grep -ci traceback)
    note "tracebacks in the scheduler log: $tb"
    [ -n "$code" ] && { note "✗ code errors in the scheduler:"; printf '%s\n' "$code" | sed 's/^/      /'; BAD=1; }
fi

if [ "$BAD" != 0 ]; then
    rollback && finish rolled-back 1
    finish failed 1
fi

step "Cleanup"
# the :prev of the previous deploy is replaced by this one - the old image goes, otherwise every
# deploy leaves three images behind (a panel had 1201 of them, 57 GB)
while IFS= read -r id; do
    [ -n "$id" ] && docker rmi "$id" > /dev/null 2>&1 && note "old :prev removed: $(printf '%s' "${id#sha256:}" | cut -c1-12)"
done < "$RD/old-prev"
freed=$(docker builder prune -f --filter until=48h 2>/dev/null | sed -n 's/^Total reclaimed space:[[:space:]]*//p; s/^Total:[[:space:]]*//p' | tail -1)
note "build cache older than 48 hours freed: ${freed:-0B}"
# the last 10 runs with their logs, the rest go
ls -1d "$DEPLOY_DIR"/*/ 2>/dev/null | sort | head -n -10 | while IFS= read -r d; do rm -rf -- "$d"; done
finish ok 0
