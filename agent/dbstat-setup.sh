#!/usr/bin/env bash
# Kervax: database inventory (databases, their sizes, logins, engine version) for the
# Services section. The unprivileged agent (kervax) cannot reach into containers (docker
# exec is blocked by its own proxy), so a root helper queries the engines on a timer and
# writes /var/lib/kervax/db-stats.json. The agent ONLY READS that file.
#
# NO PASSWORDS ARE STORED OR PASSED AROUND: containers are entered with `docker exec` as a
# service user, and the password (when needed) is taken from THE CONTAINER'S OWN
# environment — exactly as the backup-setup dump helper already does. Only database and
# login names, sizes and the version leave this script.
#
# Since 0.5 it also checks database health and writes /var/lib/kervax/report.d/db-health.json
# (the agent passes report.d files through as they are): replication state and lag, the oldest
# open transaction, lock waits, and for PostgreSQL the transaction ID age (wraparound) and
# tables full of dead rows that have not been vacuumed for long. Query texts never leave: only
# database, table and application names and numbers (until 0.8, see below).
#
# Since 0.6 the oldest idle transaction that holds a snapshot (backend_xmin) is reported on its
# own: only such a transaction keeps VACUUM from removing dead rows. One holding just an advisory
# lock was reported as "blocks VACUUM" while the real culprit sat next to it.
#
# Since 0.7 a container without the postgres role is queried as its POSTGRES_USER in an explicit
# database (POSTGRES_DB, else postgres). psql -U <user> picks a database named after the user, and
# a container created with POSTGRES_USER=app POSTGRES_DB=appdb has no such database: every query
# failed and the inventory stayed empty on a live PostgreSQL.
#
# Since 0.8 PostgreSQL also reports what loads it, over about the last hour: temporary files, disk
# reads, WAL and its full page images, checkpoints by time and by WAL volume, WAL buffer overflows
# and, with pg_stat_statements, the statements that took the most time. Their texts are the
# normalized ones PostgreSQL itself keeps (constants replaced by $1, $2...), cut to 300 characters;
# a text that mentions a password, a secret or a token is not sent at all.
#
# Since 0.9 PostgreSQL also reports the settings that decide how it uses memory, WAL and the disk,
# with what the panel cannot see from inside the database: memory of the machine or the container
# limit, huge pages reserved by the kernel, page tables, how long docker waits before killing the
# container on stop. The panel compares them with the load and gives advice; nothing is changed here.
#
# Since 0.11 MySQL and MariaDB get the same: what loads them over about the last hour (status counters
# and, with performance_schema, the statements that took the most time), the settings against the
# machine, the purge backlog and whose transaction is the oldest. They are also reached where the
# helper did not get before: in Kubernetes pods (containerd, k0s, k3s, cri-o) and on a host where root
# needs a password (through /etc/mysql/debian.cnf or /root/.my.cnf). Replica status was read with \G,
# which newer clients print without field names: a replica would have read as stopped.
#
# 0.12: a backslash in a name or a line (App\Jobs\Mail, a regex in a query) made the report invalid
# JSON on Debian and Ubuntu, whose awk is mawk: there gsub(/\\/, "\\\\") puts back one backslash,
# not two, and the agent drops a block that is not valid JSON - silently, the whole of it. Backslashes
# are doubled by splitting the string now, the same in every awk.
#
# 0.13: in a PostgreSQL container whose superuser is named by POSTGRES_USER there is no role
# "postgres", and every query was tried as it first: each run left a score of
# "FATAL: role "postgres" does not exist" lines in the database log, every 15 minutes, on every
# such container. The POSTGRES_USER role is tried first now, and the other way only when the first
# could not connect at all, not after a query that failed.
#
# 0.14: what the panel needs to give ready commands for switching pg_stat_statements on: the current
# shared_preload_libraries and where it is set (a -c in the container command is not overridden by
# ALTER SYSTEM), the role the helper got in as, the compose project of the container, the systemd unit
# of a host instance. And whether the hour-old snapshot already had statements: for an hour after
# pg_stat_statements was switched on the top stayed empty, and that read as "the database is idle".
#
# 0.15: how much there is to back up, for the Coverage section: once a day the index size of every
# PostgreSQL and MySQL instance (a dump holds no indexes) and the size of the data directories of
# the other engines (MinIO, Prometheus, Redis...), at idle priority and with a time limit, into
# /var/lib/kervax/report.d/db-sizes.json.
#
# 0.16: pg_stat_statements does not normalize utility statements (CREATE SUBSCRIPTION ... CONNECTION,
# COMMENT, DDL): their string literals went to the panel as they were. Every string literal of a
# PostgreSQL text is '?' now, and a text that names credentials, an access, API or private key is
# dropped like one with a password. The list of containers is kept in a mktemp file, not /tmp by pid.
#
# 0.17: PostgreSQL, ClickHouse and Redis in Kubernetes pods (and in containers docker did not match by
# image) are reached the way MySQL is since 0.11: the client of the container's own image runs inside
# its namespaces (nsenter) under the uid of the server process, with the container's own environment, as
# docker exec or kubectl exec would. No access to the cluster is needed, the kubeconfig of the node is not
# used. Only pods of this node are visible here: a pod on another node is the job of that node's helper.
# When a database in a pod does not answer, the reason goes to the panel ("fails" in db-health.json): no
# nsenter, no client in the image, the login was refused, no answer in time.
# 0.18: estimate Qdrant snapshot space from its storage directory, before any snapshot exists.
# 0.21: the shell in a pod got the helper's PATH, and under systemd on a merged-/usr host it has no /bin:
# in an alpine image cat lives only in /bin, the container's environment did not load, and PostgreSQL
# was asked as postgres (FATAL: role "postgres" does not exist every run). The shell starts with a full
# PATH; the container's own PATH from its environment replaces it.
# 0.29: a database is named to psql in a connection string: a name with "=" in it was taken for one and
# led psql, with the password of the container, to another server. The numbers of connections are
# checked: an answer that was no number made the report invalid JSON.
# 0.28: the socket inodes of a server were one argument of awk, and Linux limits one to 128 KB: with
# some 15000 connections its unix socket was not found. They go on stdin.
# 0.27: whether an image has sh was kept per container name for the run: a container created again
# under that name from another image meanwhile got the answer of the old one, and a command meant for
# one container could go to the other. dxe asks for the container id first, keys the answer by it
# and runs the question and the command in the container of that id.
# 0.26: the room a container must have left under its memory limit before anything runs in it was a flat
# 64 MiB: a container limited to 64-128 MiB (a socket proxy, nginx, redis) was never asked. It is a
# quarter of the limit now, 8 MiB at least and 64 MiB at most, on every level; where the OOM killer takes
# the whole cgroup (memory.oom.group, pods) half of it, 16 MiB at least.
# psql, printenv, clickhouse-client, redis-cli without a password and the cat of a Redis config went
# in by docker exec as they were, with the oom_score_adj of the container (cgroup v1 and v2 alike):
# they run under the container's sh now, which asks the OOM killer to take them first (dxe; an image
# without sh gets the command as is: whether it has sh is asked once per container and
# run by docker exec sh -c :, and the command itself runs exactly once. Reading docker's message about
# a missing sh did not work: docker puts it on stdout, and the bare command never ran). In a
# pod the client connects to the unix socket the server
# listens on, read from its own descriptors: omnibus GitLab keeps PostgreSQL in /var/opt/gitlab/postgresql
# and Redis on /var/opt/gitlab/redis/redis.socket, and psql tried /tmp/.s.PGSQL.5432, redis-cli
# 127.0.0.1:6379 (why=conn every run). There psql logs in as the OS user of the server (gitlab-psql):
# omnibus has no postgres role. A run stopped by SIGTERM (the unit's stop) left its
# /tmp/kervax-dbstat.* directory behind: the EXIT trap runs on TERM too now.
# 0.25: the client error file and its .rc and .dx (0.24) were named after a mktemp file in /tmp, and
# a local user could make the .dx one first and keep a container from being asked; they are in
# a mktemp -d directory of root now.
# 0.24: page cache counted as used: a container with a big cache but little else under its limit was
# skipped (122). What the kernel can drop - file pages but shmem/tmpfs - counts as free now. docker exec into
# a container at its memory limit or a frozen one is skipped the same way, the database comes as
# not asked with that reason (a pod too); the scripts it runs ask the OOM killer to take them first.
# 0.23: the client could go into the memory cgroup of a container at its limit and get the
# container's own process OOM-killed. It goes in only with 64 MiB left under every memory.max
# above it (cgroup v2; v1: never into memory), asks the OOM killer to take it first, and does not
# enter a frozen (paused) cgroup or one /proc/PID/cgroup names twice or with a control character. A config.json
# without a valid init no longer ends the lookup: the next runtime path is tried. podman's pidfile
# under /run counts only for podman's config.json under /var/lib.
# 0.22: the client in a pod ran in the pod's namespaces but in the helper's cgroup, outside the
# pod's device cgroup and limits: it runs in the cgroup of the server process now, or not at all.
# A pod's config.json (its environment with the passwords) was taken by the container id in the
# cgroup name, and a local user names his own cgroup (systemd-run --user --scope
# --unit=docker-<id>): it is taken now only for a process in the mount namespace of that
# container's init (init.pid, pidfile of CRI-O and podman).
set -euo pipefail

KERVAX_SETUP_VERSION=0.29  # MAJOR.MINOR; compared component-wise
KERVAX_SETUP_ALWAYS=1     # safe on any node: without a database it collects an empty file

HELPER_DIR=/lib65/kervax
HELPER="$HELPER_DIR/kervax-db-stats"
STATE_DIR=/var/lib/kervax
OUT="$STATE_DIR/db-stats.json"

if [ "$(id -u)" != 0 ]; then echo "Root required." >&2; exit 1; fi

# The parent /var/lib/kervax is set to 0755 EXPLICITLY (under umask 077 the unprivileged agent could not enter).
install -d -m 0755 "$HELPER_DIR" "$STATE_DIR" "$STATE_DIR/versions" "$STATE_DIR/report.d"

# Written next to the old one and swapped in with mv: bash reads a running script as it goes,
# and rewriting it in place (cat >) made a run that was in progress continue from the same
# byte offset in the new text - a syntax error in the middle of a line and a failed unit.
cat > "$HELPER.new" <<'HELPER_EOF'
#!/usr/bin/env bash
# Collects the database inventory -> /var/lib/kervax/db-stats.json. Read only, no passwords leave.
set -u
OUT=/var/lib/kervax/db-stats.json
TMP="$OUT.tmp.$$"
HOUT=/var/lib/kervax/report.d/db-health.json
HEALTH=""
TO=10   # per-query timeout: a hung database must not hang the whole collection

have() { command -v "$1" >/dev/null 2>&1; }
esc() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g' | tr -d '\000-\037'; }

# "name|size" per line -> a JSON array [{"name":...,"size":...}]. There is an upper bound:
# a node can hold close to a hundred instances (104 seen), and a full list would bloat the
# report.
MAXDB=20
MAXUSR=50
# IMPORTANT: the size is printed as a STRING (%s), not a number. In mawk (the default on
# Debian/Ubuntu) printf "%d" is 32-bit: anything above 2 GiB collapsed to exactly
# 2147483648, so a 2.6 GB database was shown as "2048.0 MB", and so was every large one.
# The value already arrives from the database as an integer; there is nothing to convert.
dbs_json() {
  awk -F'|' -v max="$MAXDB" 'BEGIN{printf "["; n=0}
    n>=max{next}
    { name=$1; size=$2;
      gsub(/^[ \t]+|[ \t]+$/,"",name); gsub(/^[ \t]+|[ \t]+$/,"",size);
      if (name=="") next;
      if (size !~ /^[0-9]+$/) size="0";
      gsub(/\\/,"\\\\",name); gsub(/"/,"\\\"",name);
      printf "%s{\"name\":\"%s\",\"size\":%s}", (n++?",":""), name, size }
    END{printf "]"}'
}
# a line-by-line list -> a JSON array of strings
list_json() {
  awk -v max="$MAXUSR" 'BEGIN{printf "["; n=0}
    n>=max{next}
    { s=$0; gsub(/^[ \t]+|[ \t]+$/,"",s); if (s=="") next;
      gsub(/\\/,"\\\\",s); gsub(/"/,"\\\"",s);
      printf "%s\"%s\"", (n++?",":""), s }
    END{printf "]"}'
}

# an integer or 0: whatever the engine printed, the JSON stays valid
num() { case "${1:-}" in ''|*[!0-9-]*|-) echo 0 ;; *) echo "$1" ;; esac; }

ENTRIES=""
add_entry() { # engine container version dbs_json users_json conn_used conn_max
  local e="$1" c="$2" v="$3" d="$4" u="$5" cu cm
  cu=$(num "${6:-0}"); cm=$(num "${7:-0}")
  [ "$d" = "[]" ] && [ "$u" = "[]" ] && [ -z "$v" ] && return 0  # nothing at all - stay quiet
  # conn_used/conn_max: connection slots in use and the configured limit. Running out of
  # them takes an application down as hard as a dead database, and the failure looks like
  # "FATAL: sorry, too many clients already" in the app log rather than anything on the
  # database dashboard. 0/0 means the engine did not report them - the panel then simply
  # shows nothing instead of a fake 0%.
  ENTRIES="$ENTRIES${ENTRIES:+,}{\"engine\":\"$(esc "$e")\",\"container\":\"$(esc "$c")\",\"version\":\"$(esc "$v")\",\"dbs\":$d,\"users\":$u,\"conn_used\":${cu:-0},\"conn_max\":${cm:-0}}"
}

# ── Containers of other runtimes: Kubernetes pods (0.17) ──────────────────────
# An instance "pid:<pid>" is a container docker does not know (a pod under containerd, k0s, k3s, cri-o)
# or did not match by image. Its client runs inside its mount, network and PID namespaces under the uid
# of the server process (no capabilities: it reaches only what the database itself does), with the
# environment of the container: what docker exec and kubectl exec give, so POSTGRES_USER, PGHOST,
# CLICKHOUSE_PASSWORD and the like work the same. The environment goes in through a pipe, not as
# arguments (`ps` would show them), and only into the container: the host's timeout and nsenter run with
# the helper's own environment, a container's LD_PRELOAD never reaches a root process.
# the client's error and its exit (PERR, PERR.rc), the docker exec answers (PERR.dx, DXSH): in a directory of
# root's own, a name next to a mktemp file in /tmp is anybody's to make first
PDIR=$(mktemp -d /tmp/kervax-dbstat.XXXXXX) || exit 0
PERR="$PDIR/err"
DXSH="$PDIR/sh"  # which containers have sh (dxe)
: > "$PERR"
trap 'rm -rf "$PDIR"' EXIT
trap 'exit 143' TERM
POD_ADD=""  # extra "export NAME='value'" lines after the container's environment (a Redis password)
FAILS=""
# a value in single quotes for sh
sq() { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"; }
# the container's settings kept by the runtime (config.json), by the container id in the cgroup.
# Only for a process in the mount namespace of that container's init (init.pid of containerd,
# pidfile of CRI-O and podman): a cgroup is named by whoever makes it (systemd-run --user --scope
# --unit=docker-<id>), and the container's passwords would go to a local user's process
pod_cfg() { # pid
  local id f i m
  id=$(grep -o '[0-9a-f]\{64\}' "/proc/$1/cgroup" 2>/dev/null | tail -1)
  [ -n "$id" ] || return 0
  for f in /run/containerd/io.containerd.runtime.v2.task/*/"$id"/config.json \
           /run/*/containerd/io.containerd.runtime.v2.task/*/"$id"/config.json \
           /run/docker/containerd/daemon/io.containerd.runtime.v2.task/*/"$id"/config.json \
           /run/containers/storage/overlay-containers/"$id"/userdata/config.json \
           /var/lib/containers/storage/overlay-containers/"$id"/userdata/config.json; do
    [ -r "$f" ] || continue
    # podman keeps config.json under /var/lib and its pidfile under /run; any other config.json
    # counts only with the init pid kept next to it
    case "$f" in
      /var/lib/*) i=$(cat /run/containers/storage/overlay-containers/"$id"/userdata/pidfile 2>/dev/null) ;;
      *) i=$(cat "${f%/*}/init.pid" 2>/dev/null || cat "${f%/*}/pidfile" 2>/dev/null) ;;
    esac
    i=$(printf '%s' "$i" | head -c 16 | tr -cd '0-9')
    m=$(readlink "/proc/${i:-0}/ns/mnt" 2>/dev/null) || continue
    [ -n "$i" ] && [ "$m" = "$(readlink "/proc/$1/ns/mnt" 2>/dev/null)" ] || continue
    printf '%s' "$f"
    return 0
  done
}
# the container's environment as "export NAME='value'" lines: from config.json (the official images
# remove passwords from the server process), else from the process itself
pod_env() { # pid
  local f kv k
  f=$(pod_cfg "$1")
  if [ -n "$f" ] && have python3 && python3 -c 'import json, re, shlex, sys
for x in (json.load(open(sys.argv[1])).get("process") or {}).get("env") or []:
    k, _, v = x.partition("=")
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
        print("export %s=%s" % (k, shlex.quote(v)))' "$f" 2>/dev/null; then
    return 0
  fi
  while IFS= read -r -d '' kv; do
    k=${kv%%=*}
    case "$k" in ''|[0-9]*|*[!A-Za-z0-9_]*) continue ;; esac
    printf 'export %s=%s\n' "$k" "$(sq "${kv#*=}")"
  done < "/proc/$1/environ" 2>/dev/null
}
# the arguments the container was started with, one per line: redis-server rewrites its own command line
pod_args() { # pid
  local f
  f=$(pod_cfg "$1")
  if [ -n "$f" ] && have python3; then
    python3 -c 'import json, sys
for a in (json.load(open(sys.argv[1])).get("process") or {}).get("args") or []:
    print(str(a).replace("\n", " "))' "$f" 2>/dev/null && return 0
  fi
  tr '\0' '\n' < "/proc/$1/cmdline" 2>/dev/null
}
# nsenter enters namespaces only: what runs from a container's mount namespace stays in the helper's
# cgroup, outside the container's device cgroup (a device node made by the container's root opens
# there) and its pids limit. nsx moves the child into the cgroup of the process first (cgroup v2: its
# one cgroup; v1: devices, and pids where it is mounted, never memory) and runs nothing when it
# cannot: 125, and a line in the journal. Nor when it may cost the container its memory: on v2 with
# too little left under a memory.max of its cgroup or any above it (cg_of: a quarter of that limit,
# 8 to 64 MiB; half of it, 16 to 64 MiB, under memory.oom.group), page cache the kernel
# can drop counted as free (122; the child counts
# against that limit, and with memory.oom.group the whole container would be killed for it), and the
# child asks the OOM killer to take it first (oom_score_adj 1000). Nor in a frozen (paused) cgroup:
# 123 at once instead of the timeout. timeout stays in the helper's own cgroup.
cg_of() { # pid -> the cgroup.procs files of its cgroups, one per line; 1 - none, 2 - memory, 3 - frozen
  local c d x m u n g
  # one line per hierarchy, one 0:: line, no control characters: a cgroup name with a newline in it
  # would add a line of its own
  LC_ALL=C grep -q '[[:cntrl:]]' "/proc/$1/cgroup" 2>/dev/null && return 1
  awk -F: '$0 !~ /^[0-9]+:[^:]*:\// { bad = 1 }
    seen[$1]++ { bad = 1 }
    { n = split($2, a, ","); for (i = 1; i <= n; i++) if (a[i] != "" && ctl[a[i]]++) bad = 1 }
    $1 == "0" && $2 == "" && v2++ { bad = 1 }
    END { exit bad || !NR }' "/proc/$1/cgroup" 2>/dev/null || return 1
  if [ -f /sys/fs/cgroup/cgroup.controllers ]; then
    d=$(sed -n 's/^0:://p' "/proc/$1/cgroup" 2>/dev/null)
    case "$d" in /*) ;; *) return 1 ;; esac
    d=${d%/}
    [ -f "/sys/fs/cgroup$d/cgroup.procs" ] || return 1
    x=$d
    while :; do
      [ "$(cat "/sys/fs/cgroup$x/cgroup.freeze" 2>/dev/null)" = 1 ] && return 3
      m=$(cat "/sys/fs/cgroup$x/memory.max" 2>/dev/null); u=$(cat "/sys/fs/cgroup$x/memory.current" 2>/dev/null)
      # page cache the kernel can drop is not in use: file pages but shmem/tmpfs (they stay), on a
      # kernel without shmem in memory.stat inactive_file; no memory.stat - all of current is in use
      case "$m:$u" in
        *[!0-9:]*|:*|*:) ;;
        *) c=$(awk '$1 == "file" { f = $2 } $1 == "shmem" { s = $2; h = 1 } $1 == "inactive_file" { i = $2 }
             END { r = h ? f - s : i; printf "%.0f\n", (r > 0 ? r : 0) }' "/sys/fs/cgroup$x/memory.stat" 2>/dev/null)
           case "$c" in ''|*[!0-9]*) c=0 ;; esac
           # the room left must be a quarter of the limit, 8 MiB at least and 64 MiB at most: a flat
           # 64 MiB never let anything into a container limited to 64-128 MiB. Where the OOM killer
           # takes the whole cgroup (memory.oom.group, pods) the stake is the container, not the
           # child: half of the limit, 16 MiB at least
           g=1; [ "$(cat "/sys/fs/cgroup$x/memory.oom.group" 2>/dev/null)" = 1 ] && g=2
           n=$((m / (4 / g))); [ "$n" -ge $((8388608 * g)) ] || n=$((8388608 * g)); [ "$n" -le 67108864 ] || n=67108864
           [ $((m - u + c)) -ge "$n" ] || return 2 ;;
      esac
      [ -n "$x" ] || break
      x=${x%/*}
    done
    printf '%s\n' "/sys/fs/cgroup$d/cgroup.procs"
  else
    d=$(awk -F: '{ n = split($2, a, ","); for (i = 1; i <= n; i++) if (a[i] == "freezer") { sub(/^[^:]*:[^:]*:/, ""); print; exit } }' \
        "/proc/$1/cgroup" 2>/dev/null)
    x=${d%/}
    while [ -n "$d" ]; do
      case "$(cat "/sys/fs/cgroup/freezer$x/freezer.state" 2>/dev/null)" in FROZEN|FREEZING) return 3 ;; esac
      [ -n "$x" ] || break
      x=${x%/*}
    done
    for c in devices pids; do
      d=$(awk -F: -v c="$c" '{ n = split($2, a, ","); for (i = 1; i <= n; i++) if (a[i] == c) { sub(/^[^:]*:[^:]*:/, ""); print; exit } }' \
          "/proc/$1/cgroup" 2>/dev/null)
      case "$d" in /*) ;; *) d="" ;; esac
      if [ -n "$d" ] && [ -f "/sys/fs/cgroup/$c${d%/}/cgroup.procs" ]; then
        printf '%s\n' "/sys/fs/cgroup/$c${d%/}/cgroup.procs"
      elif [ "$c" = devices ]; then
        return 1
      fi
    done
  fi
}
nsx() { # pid seconds "nsenter options" command... -> the command in those namespaces of pid, with -m in its cgroup too
  local p=$1 t=$2 o=$3 l r=0 f=()
  shift 3
  case " $o " in
    *" -m "*)
      l=$(cg_of "$p") || r=$?
      [ "$r" != 0 ] || [ -n "$l" ] || r=1
      case "$r" in
        0) mapfile -t f <<< "$l" ;;
        2) echo "pid $p: too little memory left under the memory limit of its cgroup, nothing run in its namespaces" >&"${NSX_ERR:-2}"
           return 122 ;;
        3) echo "pid $p: its cgroup is frozen (paused), nothing run in its namespaces" >&"${NSX_ERR:-2}"
           return 123 ;;
        *) echo "pid $p: cannot join its cgroup, nothing run in its namespaces" >&"${NSX_ERR:-2}"
           return 125 ;;
      esac ;;
  esac
  # shellcheck disable=SC2016,SC2086
  timeout -k 2 "$t" /bin/sh -c 'echo 1000 > /proc/self/oom_score_adj || exit 125
while [ "$1" != -- ]; do echo $$ > "$1" || exit 125; shift; done; shift; exec "$@"' \
    sh ${f[@]+"${f[@]}"} -- nsenter -t "$p" $o -- "$@"
}
# docker exec runs in the container's cgroup too, so the same limits as for nsx: nothing is exec'd
# into a container with too little memory left under its limit (cg_of) or a frozen one. A cgroup
# cg_of cannot join is no reason here: docker exec confines the command itself
dx_why() { # container [its pid] -> "memory" or "frozen" when docker exec there is to be skipped
  local p=${2:-} r=0
  [ -n "$p" ] || p=$(docker inspect -f '{{.State.Pid}}' "$1" 2>/dev/null)
  case "$p" in ''|0|*[!0-9]*) return 1 ;; esac
  cg_of "$p" > /dev/null || r=$?
  case $r in
    2) echo memory ;;
    3) echo frozen ;;
    *) return 1 ;;
  esac
}
# docker exec keeps the container's own oom_score_adj, and the command counts against the memory
# limit of the container (cgroup v1 and v2 alike): with nothing to spare it, the OOM killer could
# take the database or nginx instead of it. The command runs under the container's sh, which asks
# to be taken first; a read-only /proc only loses that. Whether the image has sh at all is asked
# once per container and run (sh -c :, the answer kept in DXSH): an image without it (126/127 -
# docker could not start sh) gets the command as is. Either way the command runs exactly once.
# The message about a missing sh is not read: docker puts it on stdout, podman on stderr, and its
# wording differs between runtimes and versions. A container that did not answer (stopped,
# no answer in time) gets nothing: docker's error goes to stderr and its exit is returned.
# seconds (0 - none), then docker exec options (-u, -w, -e NAME, --env-file FILE, -i), the container and the command
dxe() { # seconds [options] container command...
  local t=$1 o=() s e r=0 c
  shift
  while :; do
    case "$1" in
      -u|-w|-e|--env-file) o+=("$1" "$2"); shift 2 ;;
      -i) o+=("$1"); shift ;;
      *) break ;;
    esac
  done
  # The container by its id: the answer about sh is of that container, and the command goes to it,
  # not to one created under the same name meanwhile from another image. No id (an old runtime) -
  # by the name, as it was given
  c=$(timeout 10 docker inspect --type container -f '{{.Id}}' "$1" < /dev/null 2>/dev/null) || c=""
  case $c in *[!0-9a-f]*|'') c=$1 ;; *) [ "${#c}" = 64 ] || c=$1 ;; esac
  s=$(awk -F'\t' -v c="$c" '$1 == c { print $2; exit }' "${DXSH:-/dev/null}" 2>/dev/null)
  if [ -z "$s" ]; then
    # the question has its own time limit even when the command has none, and never reads stdin
    e=$(timeout "$([ "$t" -gt 0 ] && [ "$t" -le 30 ] && echo "$t" || echo 30)" docker exec "$c" sh -c : < /dev/null 2>&1) || r=$?
    case $r in
      0) s="sh" ;;
      126|127) s=bare ;;
      *) [ -z "$e" ] || printf '%s\n' "$e" >&2
         return "$r" ;;
    esac
    [ -z "${DXSH:-}" ] || printf '%s\t%s\n' "$c" "$s" >> "$DXSH"
  fi
  if [ "$s" = sh ]; then
    # shellcheck disable=SC2016
    timeout "$t" docker exec ${o[@]+"${o[@]}"} "$c" sh -c '{ echo 1000 > /proc/self/oom_score_adj; } 2>/dev/null; exec "$@"' sh "${@:2}"
  else
    timeout "$t" docker exec ${o[@]+"${o[@]}"} "$c" "${@:2}"
  fi
}
# docker exec into a container only when dx_why lets it; once per container and run, the answer
# stays in PERR.dx (pod_fail tells why such a database was not asked)
dx_ok() { # container
  local w
  w=$(awk -F'\t' -v c="$1" '$1 == c { print $2; exit }' "$PERR.dx" 2>/dev/null)
  if [ -z "$w" ]; then
    w=$(dx_why "$1") || w=ok
    printf '%s\t%s\n' "$1" "$w" >> "$PERR.dx"
  fi
  [ "$w" = ok ]
}
# runs `sh -c script` inside the container, in its cgroup too (nsx); stderr of the last call stays in
# PERR and its exit in PERR.rc (124 - no answer in time, 127 - no client in the image, 125 - its
# cgroup could not be joined): the calls run in $(...) subshells
pod_run() { # pid script args...
  local p="$1" s="$2" u g t
  shift 2
  u=$(awk '/^Uid:/ {print $2}' "/proc/$p/status" 2>/dev/null); g=$(awk '/^Gid:/ {print $2}' "/proc/$p/status" 2>/dev/null)
  case "$u" in ''|0) u=65534; g=65534 ;; esac
  t=$(pod_target "$p" "$s")
  { pod_env "$p"; [ -z "$POD_ADD" ] || printf '%s\n' "$POD_ADD"; [ -z "$t" ] || printf '%s\n' "$t"; } \
    | nsx "$p" "$TO" "-m -n -p -S $u -G ${g:-$u}" /bin/sh -c 'PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin; eval "$(cat)"; '"$s" sh "$@" 2>"$PERR"
  set -- $?
  echo "$1" > "$PERR.rc"
  return "$1"
}
# The unix socket the server listens on, from its own descriptors and /proc/PID/net/unix: a path
# inside its mount namespace whose name matches (an awk regexp), never one with a character sh or
# the JSON would have to escape. Not the client's compiled-in default: omnibus GitLab keeps the
# PostgreSQL socket in /var/opt/gitlab/postgresql and Redis on /var/opt/gitlab/redis/redis.socket
# with no TCP port, and psql went to /tmp/.s.PGSQL.5432, redis-cli to 127.0.0.1:6379 (why=conn)
unix_of() { # pid regexp
  local ino
  ino=" $(find "/proc/$1/fd" -mindepth 1 -maxdepth 1 -lname 'socket:*' -printf '%l\n' 2>/dev/null |
         sed -n 's/^socket:\[\([0-9]*\)\]$/\1/p' | sort -u | tr '\n' ' ')"
  [ "$ino" = " " ] && return 0
  # on stdin: a server with 15000 connections has more than the 128 KB one argument may hold
  printf '%s\n' "$ino" | awk -v re="$2" 'NR == 1 { ino = $0; next }
    $6 == "01" && $8 ~ re && $8 !~ /[^A-Za-z0-9._\/@:+-]/ && index(ino, " " $7 " ") { print $8; exit }' \
    - "/proc/$1/net/unix" 2>/dev/null
}
# where the client in a pod is to connect: "export" lines for its script (PG_POD, RD_POD)
pod_target() { # pid script
  local s
  case "$2" in
    "$PG_POD") s=$(unix_of "$1" '^/.*/[.]s[.]PGSQL[.][0-9]+$')
               [ -z "$s" ] || printf 'export PGHOST=%s PGPORT=%s\n' "$(sq "${s%/*}")" "${s##*.}" ;;
    "$RD_POD") s=$(unix_of "$1" '^/')
               [ -z "$s" ] || printf 'export KERVAX_RDSOCK=%s\n' "$(sq "$s")" ;;
  esac
}
# a readable name: namespace/pod from the runtime's annotations, a docker container by its name, else
# the HOSTNAME of the container
pod_name() { # pid
  local id f ns="" pod=""
  id=$(grep -o '[0-9a-f]\{64\}' "/proc/$1/cgroup" 2>/dev/null | tail -1)
  if [ -n "$id" ] && have docker; then
    pod=$(docker inspect -f '{{.Name}}' "$id" 2>/dev/null | sed 's#^/##')
    [ -n "$pod" ] && { printf '%s' "$pod"; return 0; }
  fi
  f=$(pod_cfg "$1")
  if [ -n "$f" ]; then
    ns=$(grep -o '"io.kubernetes.\(cri.sandbox-namespace\|pod.namespace\)":"[^"]*"' "$f" | head -1 | sed 's/.*:"//; s/"$//')
    pod=$(grep -o '"io.kubernetes.\(cri.sandbox-name\|pod.name\)":"[^"]*"' "$f" | head -1 | sed 's/.*:"//; s/"$//')
  fi
  [ -n "$pod" ] || pod=$(tr '\0' '\n' < "/proc/$1/environ" 2>/dev/null | sed -n 's/^HOSTNAME=//p' | head -1)
  if [ -n "$pod" ]; then printf '%s%s' "${ns:+$ns/}" "$pod"; else printf 'pid %s' "$1"; fi
}
# the name an instance is shown under: a pod by its name, the rest by the container
inst_name() { case "$1" in pid:*) pod_name "${1#pid:}" ;; *) printf '%s' "$1" ;; esac; }
# why a database in a pod did not answer: the panel says it instead of "the helper cannot reach it".
# The first lines of the client's error go along (no password is ever in them)
pod_fail() { # engine instance [client output]
  local e="" why
  case "$2" in
    pid:*) ;;
    *) # a docker container: only when docker exec was not run there (dx_ok)
       why=$(awk -F'\t' -v c="$2" '$1 == c { print $2; exit }' "$PERR.dx" 2>/dev/null)
       case "$why" in memory|frozen) ;; *) return 0 ;; esac
       FAILS="$FAILS${FAILS:+,}{\"engine\":\"$1\",\"container\":\"$(esc "$2")\",\"why\":\"$why\",\"err\":\"\"}"
       return 0 ;;
  esac
  e=$({ cat "$PERR"; printf '%s\n' "${3:-}"; } 2>/dev/null | tr -d '\r' | grep -v '^[[:space:]]*$' | head -3 | tr '\n' ' ' | cut -c1-200)
  if ! have nsenter; then why=nsenter
  else
    case "$(cat "$PERR.rc" 2>/dev/null)" in
      122) why=memory ;;
      123) why=frozen ;;
      124) why=timeout ;;
      127) why=client ;;
      *) case "$(printf '%s' "$e" | tr 'A-Z' 'a-z')" in
           *password*|*authenticat*|*noauth*|*wrongpass*|*"access denied"*|*"does not exist"*|*"auth failed"*|*"not authorized"*) why=auth ;;
           *) why=conn ;;
         esac ;;
    esac
  fi
  FAILS="$FAILS${FAILS:+,}{\"engine\":\"$1\",\"container\":\"$(esc "$(inst_name "$2")")\",\"why\":\"$why\",\"err\":\"$(esc "$e")\"}"
}

# ── PostgreSQL ─────────────────────────────────────────────────────────────────
# psql runs as the postgres service user (peer authentication over the socket), so no
# password is needed; falls back to the container's POSTGRES_USER for non-standard images.
#
# In a pod (0.17) the same order: the role from POSTGRES_USER (POSTGRESQL_USERNAME in bitnami images)
# in its database, then postgres, the second only when the first could not connect. Over the socket the
# images trust local logins or check the OS user (the server's uid is "postgres" there); a password, where
# the image asks for one, is the container's own (POSTGRES_PASSWORD, bitnami POSTGRESQL_PASSWORD and
# POSTGRESQL_POSTGRES_PASSWORD, or their *_FILE read inside the container).
PG_POD='command -v psql >/dev/null 2>&1 || exit 127
pw() { [ -n "$1" ] && { printf "%s" "$1"; return; }; [ -n "$2" ] && cat "$2" 2>/dev/null; }
U=${POSTGRES_USER:-${POSTGRESQL_USERNAME:-}}
# omnibus GitLab has no postgres role: its superuser is the OS user of the server (gitlab-psql), the
# one peer authentication sees. Only there: elsewhere a role named after the OS user may not exist,
# and each try would add a FATAL line to the database log
[ -n "$U" ] || [ ! -d /opt/gitlab/embedded ] || U=$(id -un 2>/dev/null) || U=""
if [ -n "$U" ] && [ "$U" != postgres ]; then
  P=$(pw "${POSTGRES_PASSWORD:-${POSTGRESQL_PASSWORD:-}}" "${POSTGRES_PASSWORD_FILE:-${POSTGRESQL_PASSWORD_FILE:-}}")
  if [ -n "$P" ]; then PGPASSWORD=$P; export PGPASSWORD; fi
  psql -X -d "${2:-${POSTGRES_DB:-${POSTGRESQL_DATABASE:-postgres}}}" -U "$U" -Atqc "$1"; r=$?
  [ "$r" = 2 ] || exit "$r"
  P=$(pw "${POSTGRESQL_POSTGRES_PASSWORD:-}" "${POSTGRESQL_POSTGRES_PASSWORD_FILE:-}")
else
  P=$(pw "${POSTGRESQL_POSTGRES_PASSWORD:-${POSTGRES_PASSWORD:-${POSTGRESQL_PASSWORD:-}}}" "${POSTGRESQL_POSTGRES_PASSWORD_FILE:-${POSTGRES_PASSWORD_FILE:-${POSTGRESQL_PASSWORD_FILE:-}}}")
fi
if [ -n "$P" ]; then PGPASSWORD=$P; export PGPASSWORD; fi
exec psql -X -d "${2:-postgres}" -U postgres -Atqc "$1"'
pg_q() { # container query
  local c="$1" q="$2" u d
  if [ "${c#pid:}" != "$c" ]; then
    pod_run "${c#pid:}" "$PG_POD" "$q" ""
  elif [ -n "$c" ]; then
    dx_ok "$c" || return 0
    u=$(dxe "$TO" "$c" printenv POSTGRES_USER 2>/dev/null || true)
    d=$(dxe "$TO" "$c" printenv POSTGRES_DB 2>/dev/null || true)
    # the superuser named by POSTGRES_USER first: such an image has no role "postgres", and asking
    # as it left "FATAL: role "postgres" does not exist" in the database log, a score of lines
    # every 15 minutes (0.13). The other way only when the first could not connect (psql exits 2,
    # docker exec 125-127): a query that failed, asked again as another role, adds that line too
    if [ -n "$u" ] && [ "$u" != postgres ]; then
      dxe "$TO" "$c" psql -d "${d:-postgres}" -U "$u" -Atqc "$q" 2>/dev/null
      case $? in 2|12[5-7]) dxe "$TO" -u postgres "$c" psql -Atqc "$q" 2>/dev/null ;; esac
    else
      dxe "$TO" -u postgres "$c" psql -Atqc "$q" 2>/dev/null
      case $? in 2|12[5-7]) dxe "$TO" "$c" psql -d "${d:-postgres}" -Atqc "$q" ${u:+-U "$u"} 2>/dev/null ;; esac
    fi
  else
    timeout $TO su -s /bin/sh postgres -c "psql -Atqc \"$q\"" 2>/dev/null
  fi
}
collect_pg() {
  local c="$1" n v d u cu cm
  v=$(pg_q "$c" "show server_version" | head -1 | awk '{print $1}')
  # a version starts with a digit; anything else is docker's own error printed to stdout (a
  # postgres-exporter matches the image pattern but has no psql: "OCI runtime exec failed")
  case "$v" in [0-9]*) ;; *) pod_fail pg "$c"; return 0 ;; esac
  n=$(inst_name "$c")
  d=$(pg_q "$c" "select datname||'|'||pg_database_size(datname) from pg_database where not datistemplate order by pg_database_size(datname) desc" | dbs_json)
  u=$(pg_q "$c" "select rolname from pg_roles where rolcanlogin order by 1" | list_json)
  # Connection slots. Only client backends are counted: pg_stat_activity also lists the
  # server's own processes (checkpointer, walwriter, io workers, autovacuum launcher), and
  # they do not consume the client limit - counting them showed 26 of 20 on a live database.
  # The limit reported is the full max_connections. Subtracting superuser_reserved_connections
  # looked more precise but produced "18 of 17" on a live database - a superuser may occupy the
  # reserve, and a figure above 100% reads as a broken metric. An ordinary application does hit
  # the wall a few slots earlier, and the threshold covers exactly that gap.
  cu=$(pg_q "$c" "select count(*) from pg_stat_activity where backend_type = 'client backend'" | head -1)
  cm=$(pg_q "$c" "select current_setting('max_connections')::int" | head -1)
  add_entry pg "$n" "$v" "$d" "$u" "$cu" "$cm"
  [ "$d" = "[]" ] || INV="$INV|postgres:$n|"
  idx_pg "$c" "$n"
  health_pg "$c" "$n"
}

# A database as a connection string: psql and pg_dump take a name with "=" in it (or postgresql://) for
# one, and a database called "host=..." would send them, with the password, to a server of its owner
pg_conn() { local q="'" b='\' s; s=${1//"$b"/"$b$b"}; s=${s//"$q"/"$b$q"}; printf "dbname='%s'" "$s"; }
# the same as pg_q, in a given database (table statistics live per database)
pg_q_db() { # container db query
  local c="$1" db q="$3" u
  db=$(pg_conn "$2")
  if [ "${c#pid:}" != "$c" ]; then
    pod_run "${c#pid:}" "$PG_POD" "$q" "$db"
  elif [ -n "$c" ]; then
    dx_ok "$c" || return 0
    u=$(dxe "$TO" "$c" printenv POSTGRES_USER 2>/dev/null || true)
    if [ -n "$u" ] && [ "$u" != postgres ]; then
      dxe "$TO" "$c" psql -d "$db" -U "$u" -Atqc "$q" 2>/dev/null
      case $? in 2|12[5-7]) dxe "$TO" -u postgres "$c" psql -d "$db" -Atqc "$q" 2>/dev/null ;; esac
    else
      dxe "$TO" -u postgres "$c" psql -d "$db" -Atqc "$q" 2>/dev/null
      case $? in 2|12[5-7]) dxe "$TO" "$c" psql -d "$db" -Atqc "$q" ${u:+-U "$u"} 2>/dev/null ;; esac
    fi
  elif have runuser; then
    timeout $TO runuser -u postgres -- psql -d "$db" -Atqc "$q" 2>/dev/null
  fi
}

# "age|db|app" of the oldest client transaction in the given state (active / idle in transaction)
pg_oldest() { # container state-condition
  pg_q "$1" "select extract(epoch from now()-xact_start)::int||'|'||coalesce(datname,'')||'|'||coalesce(application_name,'') from pg_stat_activity where backend_type='client backend' and pid <> pg_backend_pid() and $2 and xact_start is not null order by xact_start limit 1" | head -1
}

health_pg() { # container name
  local c="$1" nm="${2-$1}" rec r role n lag st xa xi lw xid dead db t dn ln va ld cf
  rec=$(pg_q "$c" "select pg_is_in_recovery()" | head -1)
  case "$rec" in t|f) ;; *) return 0 ;; esac
  if [ "$rec" = t ]; then
    # a replica: is the WAL receiver streaming, and how far behind is the replay. Equal LSNs mean
    # it has replayed everything it got - an idle primary is not lag
    role=replica; n=0
    r=$(pg_q "$c" "select coalesce((select status from pg_stat_wal_receiver limit 1),'none')||'|'||case when pg_last_wal_receive_lsn() = pg_last_wal_replay_lsn() then 0 else coalesce(extract(epoch from now() - pg_last_xact_replay_timestamp()),0)::int end" | head -1)
    st=${r%%|*}; lag=$(num "${r#*|}")
  else
    role=primary; st=""
    # BASE_BACKUP is not a standby. Its separate WAL stream uses a temporary physical slot
    # named pg_basebackup_<sender PID> and never reports a replay position. PostgreSQL can still
    # report replay_lag for that stream. Keep other senders, including standbys still catching up.
    r=$(pg_q "$c" "select count(*)||'|'||coalesce(max(extract(epoch from r.replay_lag)),0)::int
      from pg_stat_replication r
      where r.state is distinct from 'backup'
        and not (r.replay_lsn is null and exists (
          select 1 from pg_replication_slots s
          where s.active_pid = r.pid and s.temporary and s.slot_type = 'physical'
            and s.slot_name::text = 'pg_basebackup_' || r.pid
        ))" | head -1)
    n=$(num "${r%%|*}"); lag=$(num "${r#*|}")
  fi
  xa=$(pg_oldest "$c" "state='active'")
  xi=$(pg_oldest "$c" "state like 'idle in transaction%'")
  xm=$(pg_oldest "$c" "state like 'idle in transaction%' and backend_xmin is not null")
  lw=$(pg_q "$c" "select count(*)||'|'||coalesce(max(extract(epoch from now()-query_start)),0)::int from pg_stat_activity where wait_event_type='Lock'" | head -1)
  xid=$(pg_q "$c" "select age(datfrozenxid)||'|'||datname from pg_database order by age(datfrozenxid) desc limit 1" | head -1)
  # tables with more than a million dead rows (and over 20% of the live ones) in the three biggest
  # databases, with seconds since the last vacuum (-1: never)
  dead=""
  while IFS= read -r db; do
    [ -n "$db" ] || continue
    while IFS='|' read -r t dn ln va; do
      [ -n "$t" ] || continue
      dead="$dead${dead:+,}{\"db\":\"$(esc "$db")\",\"table\":\"$(esc "$t")\",\"dead\":$(num "$dn"),\"live\":$(num "$ln"),\"vac\":$(num "$va")}"
    done < <(pg_q_db "$c" "$db" "select relname||'|'||n_dead_tup||'|'||n_live_tup||'|'||coalesce(extract(epoch from now()-greatest(last_vacuum,last_autovacuum))::bigint,-1) from pg_stat_user_tables where n_dead_tup > 1000000 and n_dead_tup > n_live_tup * 0.2 order by n_dead_tup desc limit 3")
  done < <(pg_q "$c" "select datname from pg_database where not datistemplate and datallowconn order by pg_database_size(datname) desc limit 3")
  ld=$(load_pg "$c" "$nm")
  # the agent drops a report.d file over 256 KB whole, health and all: past LOAD_BUDGET the
  # statements are left out (a node can hold dozens of instances)
  case "$ld" in *',"top":['*) [ $((LOAD_BYTES + ${#ld})) -gt "$LOAD_BUDGET" ] && ld="${ld%%,\"top\":*},\"top\":[],\"cut\":1}" ;; esac
  LOAD_BYTES=$((LOAD_BYTES + ${#ld}))
  cf=$(cfg_pg "$c")
  HEALTH="$HEALTH${HEALTH:+,}{\"engine\":\"pg\",\"container\":\"$(esc "$nm")\",\"role\":\"$role\",\"replicas\":$n,\"lag\":$lag,\"receiver\":\"$(esc "$st")\",\"xact\":$(num "${xa%%|*}"),\"xact_db\":\"$(esc "$(printf '%s' "$xa" | cut -d'|' -f2)")\",\"xact_app\":\"$(esc "$(printf '%s' "$xa" | cut -d'|' -f3)")\",\"idle_xact\":$(num "${xi%%|*}"),\"idle_db\":\"$(esc "$(printf '%s' "$xi" | cut -d'|' -f2)")\",\"idle_app\":\"$(esc "$(printf '%s' "$xi" | cut -d'|' -f3)")\",\"idle_xmin\":$(num "${xm%%|*}"),\"idle_xmin_db\":\"$(esc "$(printf '%s' "$xm" | cut -d'|' -f2)")\",\"idle_xmin_app\":\"$(esc "$(printf '%s' "$xm" | cut -d'|' -f3)")\",\"lock_waits\":$(num "${lw%%|*}"),\"lock_wait\":$(num "${lw#*|}"),\"xid\":$(num "${xid%%|*}"),\"xid_db\":\"$(esc "${xid#*|}")\",\"dead\":[$dead]${ld:+,\"load\":$ld}${cf:+,\"cfg\":$cf}}"
}

# ── What loads PostgreSQL (0.8) ────────────────────────────────────────────────
# The engine counts temporary files, disk reads, WAL and checkpoints since its start, and
# pg_stat_statements counts time per statement since its last reset (on one node - seven months).
# Such totals say nothing about now, so every run keeps a snapshot and reports the difference with
# the newest one at least LOAD_BASE seconds old: about an hour of load, not 15 minutes of noise.
# Snapshots live in LOAD_DIR, a directory per instance; without texts a statement takes ~50 bytes
# (half a megabyte at the default 10 000 statements).
#
# Texts are read only for the few top statements and cached here. pg_stat_statements reads its
# WHOLE texts file into memory on every read with texts: on one node that file was 3.9 GB
# (multi-row INSERTs with a varying number of rows, each variant an entry with an 8 MB text) and a
# single read took 21 seconds. Above QTEXT_BIG new texts are read at most every QTEXT_EVERY seconds.
LOAD_DIR=/var/lib/kervax/db-load
LOAD_BASE=3000
LOAD_KEEP=4800
QTEXT_MAX=300
QTEXT_BIG=1073741824
QTEXT_EVERY=21600
TOP_TIME=5
TOP_TEMP=2
LOAD_BUDGET=131072
LOAD_BYTES=0

# numbers separated by "|" (a negative one means "this version does not count it")
nums() { printf '%s' "$1" | grep -Eq '^-?[0-9]+(\|-?[0-9]+)*$'; }

load_pg() { # container name -> a JSON object on stdout, nothing when the engine does not answer
  local c="$1" nm="${2-$1}" dir now vn bs cnt wal ck pre pss=off db="" at tcol topq="" snap ts age base="" fb="" win=0
  local qtext miss line reset pb tb tf xa rd wr fp wb wf kt kr msall top
  dir="$LOAD_DIR/$(printf '%s' "${nm:-host}" | tr -c 'A-Za-z0-9_.-' '_')"
  install -d -m 0700 "$LOAD_DIR" "$dir" 2>/dev/null || return 0
  now=$(date +%s)
  vn=$(num "$(pg_q "$c" "show server_version_num" | head -1)")
  [ "$vn" -ge 100000 ] || return 0
  bs=$(num "$(pg_q "$c" "show block_size" | head -1)"); [ "$bs" -gt 0 ] || bs=8192
  cnt=$(pg_q "$c" "select coalesce(sum(temp_bytes),0)||'|'||coalesce(sum(temp_files),0)||'|'||coalesce(sum(xact_commit),0)||'|'||coalesce(sum(blks_read),0) from pg_stat_database" | head -1)
  nums "$cnt" || return 0
  wal="-1|-1|-1|-1"
  [ "$vn" -ge 140000 ] && wal=$(pg_q "$c" "select wal_records||'|'||wal_fpi||'|'||wal_bytes||'|'||wal_buffers_full from pg_stat_wal" | head -1)
  nums "$wal" || wal="-1|-1|-1|-1"
  if [ "$vn" -ge 170000 ]; then ck=$(pg_q "$c" "select num_timed||'|'||num_requested from pg_stat_checkpointer" | head -1)
  else ck=$(pg_q "$c" "select checkpoints_timed||'|'||checkpoints_req from pg_stat_bgwriter" | head -1); fi
  nums "$ck" || ck="-1|-1"

  # pg_stat_statements: loaded at start (shared_preload_libraries) and its view created by CREATE
  # EXTENSION in at least one database - the view exists only there. The database found last time
  # is checked first; "not created anywhere" is rechecked every LOAD_BASE seconds, a node can hold
  # dozens of instances
  pre=$(pg_q "$c" "show shared_preload_libraries" | head -1 | tr -d " '\"")
  case ",$pre," in
    *,pg_stat_statements,*)
      pss=noext
      at=$(num "$(cat "$dir/pssno" 2>/dev/null)")
      if [ -s "$dir/pssdb" ] || [ $((now - at)) -ge "$LOAD_BASE" ]; then
        while IFS= read -r db; do
          [ -n "$db" ] || continue
          if [ "$(pg_q_db "$c" "$db" "select 1 from pg_extension where extname = 'pg_stat_statements'" | head -1)" = 1 ]; then
            pss=on; break
          fi
        done < <(cat "$dir/pssdb" 2>/dev/null; pg_q "$c" "select datname from pg_database where not datistemplate and datallowconn order by datname = 'postgres' desc, pg_database_size(datname) desc limit 20")
      fi
      if [ "$pss" = on ]; then printf '%s\n' "$db" > "$dir/pssdb"; rm -f "$dir/pssno"
      else rm -f "$dir/pssdb"; [ $((now - at)) -ge "$LOAD_BASE" ] && echo "$now" > "$dir/pssno"; fi
      ;;
  esac

  # the snapshot: instance counters, then statements without texts ("P" - statements were read, a
  # snapshot without them must not turn seven months of totals into one hour)
  snap="$dir/$now.snap"
  {
    echo "C|$cnt|$wal|$ck"
    if [ "$pss" = on ]; then
      tcol=total_exec_time; [ "$vn" -ge 130000 ] || tcol=total_time
      [ "$vn" -ge 140000 ] && topq=" and toplevel"
      echo "P|1"
      pg_q_db "$c" "$db" "select 'Q|'||queryid||'|'||dbid||'|'||userid||'|'||calls||'|'||round($tcol)::bigint||'|'||temp_blks_written||'|'||shared_blks_read from pg_stat_statements(false) where queryid is not null$topq"
    fi
  } > "$snap.tmp" && mv -f "$snap.tmp" "$snap"

  # the base: the newest snapshot at least LOAD_BASE old, else the oldest there is
  for ts in $(ls "$dir" | sed -n 's/^\([0-9][0-9]*\)\.snap$/\1/p' | sort -n); do
    age=$((now - ts))
    [ "$age" -gt 0 ] || continue
    [ -n "$fb" ] || fb=$ts
    [ "$age" -ge "$LOAD_BASE" ] && base=$ts
  done
  [ -n "$base" ] || base=$fb
  for ts in $(ls "$dir" | sed -n 's/^\([0-9][0-9]*\)\.snap$/\1/p'); do
    [ $((now - ts)) -gt "$LOAD_KEEP" ] && [ "$ts" != "$base" ] && rm -f "$dir/$ts.snap"
  done

  qtext=0
  [ "$pss" = on ] && qtext=$(num "$(pg_q_db "$c" "$db" "select coalesce((pg_stat_file('pg_stat_tmp/pgss_query_texts.stat', true)).size, 0)" | head -1)")
  if [ -z "$base" ]; then
    printf '{"win":0,"pss":"%s","qtext":%s}' "$pss" "$qtext"
    return 0
  fi
  win=$((now - base))

  # differences. A counter below its base means a reset (pg_stat_reset, a crash) - no window this
  # time. A statement missing from the base is new or came back after eviction: its counters
  # started from zero inside the window. Block counts become bytes
  awk -F'|' -v bs="$bs" '
    FILENAME == ARGV[1] { if ($1 == "C") for (i = 2; i <= NF; i++) b[i] = $i
                else if ($1 == "P") havep = 1
                else if ($1 == "Q") { k = $2 FS $3 FS $4; pc[k] = $5; pm[k] = $6; pt[k] = $7; pr[k] = $8 }
                next }
    $1 == "C" { s = "D"
                for (i = 2; i <= NF; i++) {
                  if ($i < 0 || b[i] == "" || b[i] < 0) d = -1
                  else { d = $i - b[i]; if (d < 0) { reset = 1; d = -1 } }
                  if (i == 5 && d > 0) d = d * bs
                  s = s "|" sprintf("%.0f", d) }
                print s; next }
    $1 == "Q" && havep { k = $2 FS $3 FS $4
                if ((k in pc) && $5 >= pc[k]) { dc = $5 - pc[k]; dm = $6 - pm[k]; dt = $7 - pt[k]; dr = $8 - pr[k] }
                else { dc = $5; dm = $6; dt = $7; dr = $8 }
                if (dc <= 0) next
                all += dm
                if (dm > 0) printf "Q|%s|%.0f|%.0f|%.0f|%.0f\n", k, dc, dm, dt * bs, dr * bs }
    END { printf "S|%.0f|%d|%d\n", all, reset, havep }' "$dir/$base.snap" "$snap" > "$dir/delta"
  line=$(sed -n 's/^D|//p' "$dir/delta")
  reset=$(sed -n 's/^S|[0-9]*|\([0-9]*\)|.*/\1/p' "$dir/delta")
  # the base had statements: right after pg_stat_statements was switched on it has none (0.14)
  pb=$(num "$(sed -n 's/^S|[0-9]*|[0-9]*|\([0-9]*\)$/\1/p' "$dir/delta")")
  msall=$(num "$(sed -n 's/^S|\([0-9]*\)|.*/\1/p' "$dir/delta")")
  if [ "$reset" = 1 ] || [ -z "$line" ]; then
    rm -f "$dir/delta"
    printf '{"win":0,"pss":"%s","qtext":%s}' "$pss" "$qtext"
    return 0
  fi
  IFS='|' read -r tb tf xa rd wr fp wb wf kt kr <<< "$line"

  top=""
  if [ "$pss" = on ]; then
    # the top: TOP_TIME by time, plus up to TOP_TEMP more by temporary files
    { grep '^Q|' "$dir/delta" | sort -t'|' -k6,6nr | head -n "$TOP_TIME"
      grep '^Q|' "$dir/delta" | awk -F'|' '$7 > 0' | sort -t'|' -k7,7nr | head -n $((TOP_TIME + TOP_TEMP))
    } | awk -F'|' '!seen[$2 FS $3 FS $4]++' | head -n $((TOP_TIME + TOP_TEMP)) > "$dir/top"
    touch "$dir/texts"
    miss=$(awk -F'|' 'FILENAME == ARGV[1] { have[$1 FS $2 FS $3] = 1; next } !(($2 FS $3 FS $4) in have) { print $2 }' "$dir/texts" "$dir/top" | sort -u | paste -sd, -)
    at=$(num "$(cat "$dir/texts.at" 2>/dev/null)")
    if [ -n "$miss" ] && { [ "$qtext" -le "$QTEXT_BIG" ] || [ $((now - at)) -ge "$QTEXT_EVERY" ]; }; then
      echo "$now" > "$dir/texts.at"
      # whitespace is collapsed on the first 2000 characters only: regexp_replace over thousands of
      # 8 MB texts hung for minutes. The secret check runs on the whole text
      ( TO=120; pg_q_db "$c" "$db" "select s.queryid||'|'||s.dbid||'|'||s.userid||'|'||coalesce(d.datname,'')||'|'||case when s.query ~* '(passw|secret|token|identified|pgp_sym|encrypt|credential|access.?key|api.?key|private.?key)' then '' else left(regexp_replace(regexp_replace(left(s.query, 2000), '''(''''|[^''])*''', '''?''', 'g'), '\s+', ' ', 'g'), $QTEXT_MAX) end from pg_stat_statements(true) s left join pg_database d on d.oid = s.dbid where s.queryid in ($miss)$topq" ) > "$dir/texts.new"
      cat "$dir/texts.new" "$dir/texts" | awk -F'|' 'NF >= 5 && !seen[$1 FS $2 FS $3]++' | head -n 200 > "$dir/texts.tmp" && mv -f "$dir/texts.tmp" "$dir/texts"
      rm -f "$dir/texts.new"
    fi
    top=$(awk -F'|' 'function j(s,   _jp, _jn, _ji) { _jn = split(s, _jp, "\\"); s = _jp[1]; for (_ji = 2; _ji <= _jn; _ji++) s = s "\\\\" _jp[_ji]; gsub(/"/, "\\\"", s); return s }
      FILENAME == ARGV[1] { k = $1 FS $2 FS $3; db[k] = $4; q = $0; for (i = 0; i < 4; i++) q = substr(q, index(q, "|") + 1); tx[k] = q; next }
      { k = $2 FS $3 FS $4
        printf "%s{\"id\":\"%s\",\"db\":\"%s\",\"q\":\"%s\",\"calls\":%.0f,\"ms\":%.0f,\"temp\":%.0f,\"rd\":%.0f}", (n++ ? "," : ""), j($2), j(db[k]), j(tx[k]), $5, $6, $7, $8 }' "$dir/texts" "$dir/top" | tr -d '\000-\037')
  fi
  rm -f "$dir/delta" "$dir/top"
  printf '{"win":%s,"pss":"%s","qtext":%s,"temp_b":%s,"temp_f":%s,"xact":%s,"rd":%s,"wal_rec":%s,"fpi":%s,"wal_b":%s,"wbf":%s,"ck_t":%s,"ck_r":%s,"ms_all":%s,"pbase":%s,"top":[%s]}' \
    "$win" "$pss" "$qtext" "$(num "$tb")" "$(num "$tf")" "$(num "$xa")" "$(num "$rd")" "$(num "$wr")" "$(num "$fp")" \
    "$(num "$wb")" "$(num "$wf")" "$(num "$kt")" "$(num "$kr")" "$msall" "$pb" "$top"
}

# ── PostgreSQL settings against the machine (0.9) ──────────────────────────────
# Sizes come as bytes (pg_size_bytes), so the panel does not parse units. Huge pages: what the
# engine needs (shared_memory_size_in_huge_pages, PG15+), whether it got them (huge_pages_status,
# PG17+) and what the kernel holds. A container stop timeout of -1 means docker's default, 10 seconds.
flt() { case "${1:-}" in ''|*[!0-9.]*|.) echo 0 ;; *) echo "$1" ;; esac; }

cfg_pg() { # container -> a JSON object, nothing when the engine does not answer
  local c="$1" r sb wb mws wm mwm ecs ckt mc walc hp hps hpn rpc cct vn mem hpt hpsz pt lim="0" sto="-1" sig=""
  local role="" su="" src="" spl="" cp="" cs="" cfs="" cdir="" unit="" pid rt=docker kc=""
  r=$(pg_q "$c" "select concat_ws('|', pg_size_bytes(current_setting('shared_buffers')), pg_size_bytes(current_setting('wal_buffers')), pg_size_bytes(current_setting('max_wal_size')), pg_size_bytes(current_setting('work_mem')), pg_size_bytes(current_setting('maintenance_work_mem')), pg_size_bytes(current_setting('effective_cache_size')), extract(epoch from current_setting('checkpoint_timeout')::interval)::int, current_setting('max_connections'), current_setting('wal_compression'), current_setting('huge_pages'), coalesce(current_setting('huge_pages_status', true), ''), coalesce(current_setting('shared_memory_size_in_huge_pages', true), ''), current_setting('random_page_cost'), current_setting('checkpoint_completion_target'), current_setting('server_version_num'))" | head -1)
  IFS='|' read -r sb wb mws wm mwm ecs ckt mc walc hp hps hpn rpc cct vn <<< "$r"
  [ "$(num "${sb:-}")" -gt 0 ] || return 0
  IFS='|' read -r mem hpt hpsz pt < <(awk '/^MemTotal:/ {m = $2} /^HugePages_Total:/ {h = $2} /^Hugepagesize:/ {s = $2}
    /^PageTables:/ {p = $2} END {printf "%.0f|%.0f|%.0f|%.0f\n", m * 1024, h, s * 1024, p * 1024}' /proc/meminfo)
  # 0.14: for the commands that switch pg_stat_statements on. The current list and where it is set: a
  # "command line" value (-c in the container command) is not overridden by ALTER SYSTEM. A query of
  # its own: shared_preload_libraries is readable by superusers only, and an error must not cost the
  # settings above. pg_settings hides the row from others, then the source is empty (= unknown)
  IFS='|' read -r role su src spl < <(pg_q "$c" "select concat_ws('|', current_user, current_setting('is_superuser'), coalesce((select source from pg_settings where name = 'shared_preload_libraries'), ''), coalesce((select setting from pg_settings where name = 'shared_preload_libraries'), ''))" | head -1)
  if [ "${c#pid:}" != "$c" ]; then
    # a pod: the memory limit of its cgroup. "rt" and the container name in the pod ("kc") let the panel
    # give kubectl commands instead of docker ones; no "kc" - a docker container of another image name
    rt=pod; lim=$(my_cg_limit "${c#pid:}")
    kc=$(grep -o '"io.kubernetes.\(cri.container-name\|container.name\)":"[^"]*"' "$(pod_cfg "${c#pid:}")" 2>/dev/null | head -1 | sed 's/.*:"//; s/"$//')
  elif [ -n "$c" ]; then
    IFS='|' read -r sto sig lim cp cs cfs cdir < <(docker inspect -f '{{if .Config.StopTimeout}}{{.Config.StopTimeout}}{{else}}-1{{end}}|{{.Config.StopSignal}}|{{.HostConfig.Memory}}|{{index .Config.Labels "com.docker.compose.project"}}|{{index .Config.Labels "com.docker.compose.service"}}|{{index .Config.Labels "com.docker.compose.project.config_files"}}|{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$c" 2>/dev/null)
  else
    rt=host
    # the systemd unit of a host instance (postgresql@16-main on Debian and Ubuntu): the postmaster's cgroup
    pid=$(num "$(head -1 "$(pg_q "" "show data_directory" | head -1)/postmaster.pid" 2>/dev/null)")
    [ "$pid" -gt 0 ] && unit=$(sed -n 's#.*/\([^/]*\.service\)$#\1#p' "/proc/$pid/cgroup" 2>/dev/null | head -1)
  fi
  [ "$(num "${lim:-0}")" -gt 0 ] && mem=$lim
  printf '{"v":%s,"sb":%s,"wb":%s,"mws":%s,"wm":%s,"mwm":%s,"ecs":%s,"ckt":%s,"cct":%s,"mc":%s,"walc":"%s","hp":"%s","hps":"%s","hpn":%s,"rpc":%s,"mem":%s,"mem_lim":%s,"hpt":%s,"hpsz":%s,"pt":%s,"stop_to":%s,"stop_sig":"%s","role":"%s","su":"%s","spl_src":"%s","spl":"%s","cproj":"%s","csvc":"%s","cfiles":"%s","cdir":"%s","unit":"%s","rt":"%s","kc":"%s"}' \
    "$(num "${vn:-}")" "$(num "$sb")" "$(num "${wb:-}")" "$(num "${mws:-}")" "$(num "${wm:-}")" "$(num "${mwm:-}")" "$(num "${ecs:-}")" \
    "$(num "${ckt:-}")" "$(flt "${cct:-}")" "$(num "${mc:-}")" "$(esc "${walc:-}")" "$(esc "${hp:-}")" "$(esc "${hps:-}")" "$(num "${hpn:-}")" \
    "$(flt "${rpc:-}")" "$(num "${mem:-}")" "$( [ "$(num "${lim:-0}")" -gt 0 ] && echo true || echo false)" "$(num "${hpt:-}")" "$(num "${hpsz:-}")" "$(num "${pt:-}")" \
    "$(num "${sto:--1}")" "$(esc "${sig:-}")" "$(esc "${role:-}")" "$(esc "${su:-}")" "$(esc "${src:-}")" "$(esc "${spl:-}")" \
    "$(esc "${cp:-}")" "$(esc "${cs:-}")" "$(esc "${cfs:-}")" "$(esc "${cdir:-}")" "$(esc "${unit:-}")" "$rt" "$(esc "$kc")"
}

# ── MySQL / MariaDB ────────────────────────────────────────────────────────────
# Where an instance lives decides how it is queried:
#   ""        - on the host: the client as root over the socket, else with the options file
#               /etc/mysql/debian.cnf (Debian/Ubuntu maintenance user) or /root/.my.cnf
#   a name    - a docker container: docker exec, the password from the container's own environment
#   pid:<pid> - a container of another runtime (Kubernetes pods under containerd, k0s, k3s, cri-o):
#               docker does not see it, the host has no client. The client from the container's own
#               image runs inside its mount, network and PID namespaces (nsenter) under the uid of the
#               server process, so it has no capabilities and cannot reach anything the database
#               itself cannot. The password comes from the container's settings kept by the runtime
#               (config.json): the official images remove it from the server process environment.
# The password is never an argument (it would show up in `ps`): MYSQL_PWD in the environment.
MYAUTH_SET=""
MYAUTH=""
my_host() { # flags query
  local b=mysql
  have mysql || b=mariadb
  timeout $TO "$b" ${MYAUTH:+"--defaults-file=$MYAUTH"} $1 -e "$2" 2>/dev/null
}
# once per run: the options files first, then socket authentication as root (MariaDB packages). A
# MySQL 8 package from Ubuntu has root with a password and no socket login: there the inventory stayed
# empty while debian.cnf would have let it in. A refused login counts in Aborted_connects, so the one
# that works comes first and the helper does not add to the counter it reports
my_host_auth() {
  [ -n "$MYAUTH_SET" ] && return 0
  MYAUTH_SET=1
  local f v
  for f in /etc/mysql/debian.cnf /root/.my.cnf ""; do
    [ -z "$f" ] || [ -r "$f" ] || continue
    MYAUTH="$f"
    v=$(my_host "-N -B" "select version()" | head -1)
    case "$v" in [0-9]*) return 0 ;; esac
  done
  MYAUTH=""
}
# the client by what exists, the root password from the container's environment, a *_FILE read inside it.
# mariadb:11 no longer ships a `mysql` command, only `mariadb`, and the query failed silently into
# /dev/null: the engine appeared in the report while not a single database, size or login did. MYSQL_PWD
# is a command PREFIX: a separate assignment without export would never reach the client
MY_SH='{ echo 1000 > /proc/self/oom_score_adj; } 2>/dev/null
  if command -v mysql >/dev/null 2>&1; then CLI=mysql; else CLI=mariadb; fi
  PW="${MYSQL_ROOT_PASSWORD:-${MARIADB_ROOT_PASSWORD:-}}"
  F="${MARIADB_ROOT_PASSWORD_FILE:-${MYSQL_ROOT_PASSWORD_FILE:-}}"
  [ -z "$PW" ] && [ -n "$F" ] && PW=$(cat "$F" 2>/dev/null)
  MYSQL_PWD="$PW" exec "$CLI" -u root "$@"'
my_run() { # container flags query; flags "-N -B" (values only) or "-B" (with the header line)
  local c="$1" fl="$2" q="$3"
  case "$c" in
    pid:*)
      # since 0.17 with the container's whole environment, as docker exec does. Until then the password
      # was taken on the host, and a *_FILE was read through /proc/<pid>/root
      pod_run "${c#pid:}" "$MY_SH" $fl -e "$q"
      ;;
    "")
      my_host_auth
      my_host "$fl" "$q"
      ;;
    *)
      dx_ok "$c" || return 0
      timeout $TO docker exec "$c" sh -c "$MY_SH" sh $fl -e "$q" 2>/dev/null
      ;;
  esac
}
my_q() { my_run "$1" "-N -B" "$2"; }

collect_mysql() {
  local c="$1" n v d u cu cm
  v=$(my_q "$c" "select version()" | head -1)
  # a version starts with a digit; anything else is docker's own error printed to stdout (a
  # postgres-exporter matches the image pattern but has no psql: "OCI runtime exec failed")
  case "$v" in [0-9]*) ;; *) pod_fail mysql "$c"; return 0 ;; esac
  n=$(inst_name "$c")
  d=$(my_q "$c" "select table_schema, ifnull(sum(data_length+index_length),0) from information_schema.tables where table_schema not in ('information_schema','performance_schema','sys') group by table_schema order by 2 desc" \
      | awk -F'\t' '{print $1"|"$2}' | dbs_json)
  u=$(my_q "$c" "select distinct user from mysql.user order by user" | list_json)
  # the same ceiling on the MySQL/MariaDB side: threads currently connected vs max_connections.
  # SHOW STATUS works with performance_schema off (MariaDB's default), its tables are empty then
  cu=$(my_q "$c" "show global status like 'Threads_connected'" | awk '{print $2}' | head -1)
  cm=$(my_q "$c" "select @@max_connections" | head -1)
  add_entry mysql "$n" "$v" "$d" "$u" "$cu" "$cm"
  [ "$d" = "[]" ] || INV="$INV|mysql:$n|"
  idx_mysql "$c" "$n"
  health_mysql "$c" "$n"
}

# a column of a one-row result with a header, by a name pattern: Seconds_Behind_Source -> 12.
# Vertical output (\G) is no good here: with -N newer clients drop the field names there too, and
# until 0.11 a replica would have read as "IO and SQL threads stopped"
mcol() { printf '%s\n' "$1" | awk -F'\t' -v k="$2" 'NR == 1 { for (i = 1; i <= NF; i++) if ($i ~ k) c = i; next }
  NR == 2 && c { print $c; exit }'; }
# a value from "name<TAB>value" lines by its lower-case name
mval() { printf '%s\n' "$1" | awk -F'\t' -v k="$2" 'tolower($1) == k { print $2; exit }'; }

health_mysql() {
  local c="$1" n="$2" rs role io sq lag err nt xa xi lw st im hist ld cf
  rs=$(my_run "$c" -B "SHOW REPLICA STATUS")
  [ -z "$rs" ] && rs=$(my_run "$c" -B "SHOW SLAVE STATUS")
  if [ -n "$rs" ]; then
    role=replica
    io=$(mcol "$rs" '^(Replica|Slave)_IO_Running$'); sq=$(mcol "$rs" '^(Replica|Slave)_SQL_Running$')
    lag=$(mcol "$rs" '^Seconds_Behind_(Source|Master)$'); [ "$lag" = NULL ] && lag=-1
    err=$(mcol "$rs" '^Last_IO_Error$'); [ -n "$err" ] || err=$(mcol "$rs" '^Last_SQL_Error$')
  else
    role=primary; io=""; sq=""; lag=0; err=""
  fi
  nt=$(my_q "$c" "select count(*) from information_schema.innodb_trx" | head -1)
  # the oldest transaction and whose it is. A dump with --single-transaction holds one for its whole
  # run: its statements carry SQL_NO_CACHE, and the panel then waits 12 hours instead of one
  xa=$(my_q "$c" "select timestampdiff(second, t.trx_started, now()), ifnull(p.db, ''), if(p.info like '%SQL_NO_CACHE%', 'mysqldump', ifnull(p.user, '')) from information_schema.innodb_trx t left join information_schema.processlist p on p.id = t.trx_mysql_thread_id order by t.trx_started limit 1" | head -1)
  # an open transaction whose connection does nothing (Sleep): it holds its row locks and keeps
  # InnoDB from purging old row versions in the whole server, the MySQL side of "idle in transaction"
  xi=$(my_q "$c" "select timestampdiff(second, t.trx_started, now()), p.time, ifnull(p.db, ''), ifnull(p.user, '') from information_schema.innodb_trx t join information_schema.processlist p on p.id = t.trx_mysql_thread_id where p.command = 'Sleep' order by t.trx_started limit 1" | head -1)
  lw=$(my_q "$c" "select count(*), coalesce(max(timestampdiff(second, trx_wait_started, now())),0) from information_schema.innodb_trx where trx_state='LOCK WAIT'" | head -1)
  # the purge backlog (history list length): MariaDB has it as a status variable, MySQL in innodb_metrics
  st=$(my_q "$c" "SHOW GLOBAL STATUS")
  im=$(my_q "$c" "select name, count from information_schema.innodb_metrics where name in ('trx_rseg_history_len', 'lock_deadlocks') and status = 'enabled'")
  hist=$(mval "$st" innodb_history_list_length); [ -n "$hist" ] || hist=$(mval "$im" trx_rseg_history_len)
  ld=$(load_my "$c" "$n" "$st" "$im")
  case "$ld" in *',"top":['*) [ $((LOAD_BYTES + ${#ld})) -gt "$LOAD_BUDGET" ] && ld="${ld%%,\"top\":*},\"top\":[],\"cut\":1}" ;; esac
  LOAD_BYTES=$((LOAD_BYTES + ${#ld}))
  cf=$(cfg_my "$c")
  HEALTH="$HEALTH${HEALTH:+,}{\"engine\":\"mysql\",\"container\":\"$(esc "$n")\",\"role\":\"$role\",\"io\":\"$(esc "$io")\",\"sql\":\"$(esc "$sq")\",\"lag\":$(num "$lag"),\"err\":\"$(esc "$(printf '%s' "$err" | cut -c1-200)")\",\"trx\":$(num "$nt"),\"xact\":$(num "$(printf '%s' "$xa" | cut -f1)"),\"xact_db\":\"$(esc "$(printf '%s' "$xa" | cut -f2)")\",\"xact_app\":\"$(esc "$(printf '%s' "$xa" | cut -f3)")\",\"idle_xact\":$(num "$(printf '%s' "$xi" | cut -f1)"),\"idle_sleep\":$(num "$(printf '%s' "$xi" | cut -f2)"),\"idle_db\":\"$(esc "$(printf '%s' "$xi" | cut -f3)")\",\"idle_app\":\"$(esc "$(printf '%s' "$xi" | cut -f4)")\",\"lock_waits\":$(num "$(printf '%s' "$lw" | cut -f1)"),\"lock_wait\":$(num "$(printf '%s' "$lw" | cut -f2)"),\"hist\":$(num "${hist:--1}")${ld:+,\"load\":$ld}${cf:+,\"cfg\":$cf}}"
}

# ── What loads MySQL / MariaDB (0.11) ──────────────────────────────────────────
# The same approach as for PostgreSQL: a snapshot of the status counters every run, the difference
# with the newest one at least LOAD_BASE old. Statements come from performance_schema digests (texts
# normalized by the server: constants are "?"), when performance_schema is on - MySQL's default,
# MariaDB keeps it off. This helper's own statements (SHOW, information_schema, performance_schema,
# version()) are left out: on an idle server they would top the list
MY_CTR="uptime questions com_select com_insert com_update com_delete com_replace slow_queries created_tmp_tables created_tmp_disk_tables innodb_buffer_pool_reads innodb_buffer_pool_read_requests innodb_data_written innodb_os_log_written innodb_log_waits innodb_row_lock_waits innodb_row_lock_time innodb_deadlocks aborted_connects connection_errors_max_connections select_full_join sort_merge_passes bytes_sent bytes_received"
load_my() { # container name status innodb_metrics -> a JSON object on stdout
  local c="$1" n="$2" st="$3" im="$4" dir now ps snap ts age base="" fb="" win=0 reset line top msall pg miss
  dir="$LOAD_DIR/my-$(printf '%s' "${n:-host}" | tr -c 'A-Za-z0-9_.-' '_')"
  install -d -m 0700 "$LOAD_DIR" "$dir" 2>/dev/null || return 0
  [ -n "$(mval "$st" uptime)" ] || return 0
  now=$(date +%s)
  ps=off; [ "$(my_q "$c" "select @@performance_schema" | head -1)" = 1 ] && ps=on
  pg=$(num "$(mval "$st" innodb_page_size)"); [ "$pg" -gt 0 ] || pg=16384
  snap="$dir/$now.snap"
  {
    printf '%s\n' "$st" | awk -F'\t' -v keep="$MY_CTR" 'BEGIN { n = split(keep, a, " "); for (i = 1; i <= n; i++) w[a[i]] = 1 }
      { k = tolower($1) } (k in w) && $2 ~ /^[0-9]+$/ { print "C|" k "|" $2 }'
    printf '%s\n' "$im" | awk -F'\t' '$1 == "lock_deadlocks" && $2 ~ /^[0-9]+$/ { print "C|im_deadlocks|" $2 }'
    if [ "$ps" = on ]; then
      echo "P|1"
      my_q "$c" "select concat_ws('|', 'Q', ifnull(schema_name, ''), digest, count_star, round(sum_timer_wait / 1000000000), sum_rows_examined, sum_created_tmp_disk_tables, sum_no_index_used + sum_no_good_index_used) from performance_schema.events_statements_summary_by_digest where digest is not null and count_star > 0 and digest_text not like 'SHOW %' and digest_text not like '%information_schema%' and digest_text not like '%performance_schema%' and digest_text not like 'SELECT @@%' and digest_text not like concat('SELECT ', char(96), 'version', char(96), '%') and digest_text not like concat('%', char(96), 'mysql', char(96), ' . ', char(96), 'user', char(96), '%')"
    fi
  } > "$snap.tmp" && mv -f "$snap.tmp" "$snap"
  for ts in $(ls "$dir" | sed -n 's/^\([0-9][0-9]*\)\.snap$/\1/p' | sort -n); do
    age=$((now - ts))
    [ "$age" -gt 0 ] || continue
    [ -n "$fb" ] || fb=$ts
    [ "$age" -ge "$LOAD_BASE" ] && base=$ts
  done
  [ -n "$base" ] || base=$fb
  for ts in $(ls "$dir" | sed -n 's/^\([0-9][0-9]*\)\.snap$/\1/p'); do
    [ $((now - ts)) -gt "$LOAD_KEEP" ] && [ "$ts" != "$base" ] && rm -f "$dir/$ts.snap"
  done
  if [ -z "$base" ]; then
    printf '{"win":0,"ps":"%s"}' "$ps"
    return 0
  fi
  win=$((now - base))
  # differences. A counter below its base (a restart, FLUSH STATUS) - no window this time. A digest
  # missing from the base, or with fewer calls (the table was truncated or the row evicted), counts
  # from zero inside the window
  awk -F'|' '
    FILENAME == ARGV[1] { if ($1 == "C") b[$2] = $3
                else if ($1 == "P") havep = 1
                else if ($1 == "Q") { k = $2 FS $3; pc[k] = $4; pm[k] = $5; pr[k] = $6; pt[k] = $7; pn[k] = $8 }
                next }
    $1 == "C" { if (!($2 in b)) next
                d = $3 - b[$2]; if (d < 0) reset = 1
                printf "D|%s|%.0f\n", $2, d; next }
    $1 == "Q" && havep { k = $2 FS $3
                if ((k in pc) && $4 >= pc[k]) { dc = $4 - pc[k]; dm = $5 - pm[k]; dr = $6 - pr[k]; dt = $7 - pt[k]; dn = $8 - pn[k] }
                else { dc = $4; dm = $5; dr = $6; dt = $7; dn = $8 }
                if (dc <= 0) next
                all += dm
                if (dm > 0) printf "Q|%s|%.0f|%.0f|%.0f|%.0f|%.0f\n", k, dc, dm, dr, dt, dn }
    END { printf "S|%.0f|%d\n", all, reset }' "$dir/$base.snap" "$snap" > "$dir/delta"
  reset=$(sed -n 's/^S|[0-9]*|//p' "$dir/delta")
  msall=$(num "$(sed -n 's/^S|\([0-9]*\)|.*/\1/p' "$dir/delta")")
  if [ "$reset" = 1 ]; then
    rm -f "$dir/delta"
    printf '{"win":0,"ps":"%s"}' "$ps"
    return 0
  fi
  # "D|name|diff" -> "name":diff; a counter this version does not have stays out (the panel: unknown)
  line=$(awk -F'|' '$1 == "D" { printf ",\"%s\":%.0f", $2, $3 }' "$dir/delta")
  top=""
  if [ "$ps" = on ]; then
    # the top: TOP_TIME by time, plus up to TOP_TEMP more by temporary tables on disk
    { grep '^Q|' "$dir/delta" | sort -t'|' -k5,5nr | head -n "$TOP_TIME"
      grep '^Q|' "$dir/delta" | awk -F'|' '$7 > 0' | sort -t'|' -k7,7nr | head -n $((TOP_TIME + TOP_TEMP))
    } | awk -F'|' '!seen[$2 FS $3]++' | head -n $((TOP_TIME + TOP_TEMP)) > "$dir/top"
    miss=$(awk -F'|' '{ printf "%s'\''%s'\''", (n++ ? "," : ""), $3 }' "$dir/top" | tr -cd "0-9a-f,'")
    if [ -n "$miss" ]; then
      # texts of the top only; one that mentions a password or a secret is not sent at all
      my_q "$c" "select concat_ws('|', digest, case when lower(digest_text) regexp 'passw|secret|token|identified|aes_encrypt|des_encrypt|credential|access.?key|api.?key|private.?key' then '' else left(digest_text, $QTEXT_MAX) end) from performance_schema.events_statements_summary_by_digest where digest in ($miss)" > "$dir/texts"
    fi
    top=$(awk -F'|' 'function j(s,   _jp, _jn, _ji) { _jn = split(s, _jp, "\\"); s = _jp[1]; for (_ji = 2; _ji <= _jn; _ji++) s = s "\\\\" _jp[_ji]; gsub(/"/, "\\\"", s); return s }
      FILENAME == ARGV[1] { d = $1; q = substr($0, length($1) + 2); if (!(d in tx)) tx[d] = q; next }
      { printf "%s{\"id\":\"%s\",\"db\":\"%s\",\"q\":\"%s\",\"calls\":%.0f,\"ms\":%.0f,\"rows\":%.0f,\"tmp\":%.0f,\"noidx\":%.0f}", (n++ ? "," : ""), j($3), j($2), j(tx[$3]), $4, $5, $6, $7, $8 }' "$dir/texts" "$dir/top" 2>/dev/null | tr -d '\000-\037')
  fi
  rm -f "$dir/delta" "$dir/top" "$dir/texts"
  printf '{"win":%s,"ps":"%s"%s,"page":%s,"run":%s,"max_used":%s,"ms_all":%s,"top":[%s]}' "$win" "$ps" "$line" "$pg" \
    "$(num "$(mval "$st" threads_running)")" "$(num "$(mval "$st" max_used_connections)")" "$msall" "$top"
}

# ── MySQL / MariaDB settings against the machine (0.11) ────────────────────────
# SHOW VARIABLES WHERE ... IN returns only what this version has (innodb_redo_log_capacity is MySQL
# 8.0.30+, innodb_log_files_in_group is gone there): a select of a missing variable would fail whole.
# Memory: the container limit when there is one (docker, or the cgroup of a pod), else the machine.
# Binary logs: their total size, they fill the disk when nothing expires them
my_cg_limit() { # pid -> the memory limit of its cgroup or its parent (a pod), 0 - none
  local p="$1" cg v best=0 d
  cg=$(sed -n 's/^0:://p' "/proc/$p/cgroup" 2>/dev/null | head -1)
  if [ -n "$cg" ] && [ -d "/sys/fs/cgroup$cg" ]; then
    for d in "/sys/fs/cgroup$cg" "/sys/fs/cgroup${cg%/*}"; do
      v=$(cat "$d/memory.max" 2>/dev/null)
      case "$v" in ''|max|*[!0-9]*) continue ;; esac
      { [ "$best" = 0 ] || [ "$v" -lt "$best" ]; } && best=$v
    done
  else
    cg=$(awk -F: '$2 ~ /(^|,)memory(,|$)/ {print $3; exit}' "/proc/$p/cgroup" 2>/dev/null)
    v=$(cat "/sys/fs/cgroup/memory$cg/memory.limit_in_bytes" 2>/dev/null)
    case "$v" in ''|*[!0-9]*) ;; *) [ "$v" -lt 4611686018427387904 ] && best=$v ;; esac
  fi
  echo "$best"
}
cfg_my() { # container -> a JSON object, nothing when the engine does not answer
  local c="$1" vars mem lim=0 sto="-1" bl p rt=docker
  vars=$(my_q "$c" "SHOW GLOBAL VARIABLES WHERE Variable_name IN ('version', 'innodb_buffer_pool_size', 'innodb_log_file_size', 'innodb_log_files_in_group', 'innodb_redo_log_capacity', 'innodb_log_buffer_size', 'innodb_flush_log_at_trx_commit', 'sync_binlog', 'log_bin', 'max_connections', 'tmp_table_size', 'max_heap_table_size', 'performance_schema', 'slow_query_log', 'binlog_expire_logs_seconds', 'expire_logs_days', 'innodb_flush_method')")
  [ -n "$(mval "$vars" innodb_buffer_pool_size)" ] || return 0
  mem=$(awk '/^MemTotal:/ {printf "%.0f", $2 * 1024}' /proc/meminfo)
  case "$c" in
    pid:*) rt=pod; lim=$(my_cg_limit "${c#pid:}") ;;
    "") rt=host ;;
    *)
      IFS='|' read -r sto lim p < <(docker inspect -f '{{if .Config.StopTimeout}}{{.Config.StopTimeout}}{{else}}-1{{end}}|{{.HostConfig.Memory}}|{{.State.Pid}}' "$c" 2>/dev/null)
      [ "$(num "${lim:-0}")" -gt 0 ] || lim=$(my_cg_limit "${p:-0}")
      ;;
  esac
  [ "$(num "${lim:-0}")" -gt 0 ] && mem=$lim
  bl=0
  [ "$(mval "$vars" log_bin)" = ON ] && bl=$(my_q "$c" "SHOW BINARY LOGS" | awk -F'\t' '$2 ~ /^[0-9]+$/ { s += $2 } END { printf "%.0f", s }')
  printf '%s\n' "$vars" | awk -F'\t' -v mem="$(num "$mem")" -v lim="$( [ "$(num "${lim:-0}")" -gt 0 ] && echo true || echo false)" \
      -v sto="$(num "${sto:--1}")" -v bl="$(num "$bl")" -v rt="$rt" '
    function j(s,   _jp, _jn, _ji) { _jn = split(s, _jp, "\\"); s = _jp[1]; for (_ji = 2; _ji <= _jn; _ji++) s = s "\\\\" _jp[_ji]; gsub(/"/, "\\\"", s); return s }
    NF >= 2 { printf "%s\"%s\":\"%s\"", (n++ ? "," : "{"), j(tolower($1)), j($2) }
    END { printf "%s\"mem\":%s,\"mem_lim\":%s,\"stop_to\":%s,\"binlog_b\":%s,\"rt\":\"%s\"}", (n ? "," : "{"), mem, lim, sto, bl, rt }'
}

# ── ClickHouse ─────────────────────────────────────────────────────────────────
# in a pod the client of its image with the container's environment: CLICKHOUSE_USER and
# CLICKHOUSE_PASSWORD there are read by the client itself, as with docker exec
CH_POD='command -v clickhouse-client >/dev/null 2>&1 || exit 127
exec clickhouse-client "$@"'
ch_q() { local c="$1" q="$2"
  case "$c" in pid:*) pod_run "${c#pid:}" "$CH_POD" --query "$q"; return ;; esac
  [ -z "$c" ] || dx_ok "$c" || return 0
  [ -n "$c" ] \
  && dxe "$TO" "$c" clickhouse-client --query "$q" 2>/dev/null \
  || timeout $TO clickhouse-client --query "$q" 2>/dev/null; }
collect_ch() {
  local c="$1" n v d u
  v=$(ch_q "$c" "select version()" | head -1)
  # a version starts with a digit; anything else is docker's own error printed to stdout (a
  # postgres-exporter matches the image pattern but has no psql: "OCI runtime exec failed")
  case "$v" in [0-9]*) ;; *) pod_fail clickhouse "$c"; return 0 ;; esac
  n=$(inst_name "$c")
  d=$(ch_q "$c" "select database, sum(bytes_on_disk) from system.parts where active group by database order by 2 desc format TabSeparated" \
      | awk -F'\t' '{print $1"|"$2}' | dbs_json)
  u=$(ch_q "$c" "select name from system.users order by name format TabSeparated" | list_json)
  add_entry clickhouse "$n" "$v" "$d" "$u"
  [ "$d" = "[]" ] || INV="$INV|clickhouse:$n|"
  health_ch "$c" "$n"
}

# ── ClickHouse health (0.10) ───────────────────────────────────────────────────
# What breaks ClickHouse writes: too many parts in one partition (from parts_to_delay_insert inserts
# slow down, from parts_to_throw_insert they fail with TOO_MANY_PARTS), inserts already rejected or
# delayed since the last run, a replica gone read-only or lagging, a replication queue that stopped,
# mutations that fail or hang. Plus what loads it over the last hour, from system.query_log where
# query logging is on: normalized texts (normalizeQuery, literals become ?), the ones that look like
# a secret are not sent. Insert counters since the last run come from a small state file per
# instance in LOAD_DIR (the engine counts them since its start)
TOP_CH=5
# several queries in one docker exec: on one node there are dozens of ClickHouse instances, and an
# exec per query took longer than the queries. Every query returns exactly one row, so the answer
# is read by line number
ch_mq() { # container queries
  case "$1" in pid:*) pod_run "${1#pid:}" "$CH_POD" -n --format TSV --query "$2"; return ;; esac
  [ -z "$1" ] || dx_ok "$1" || return 0
  if [ -n "$1" ]; then dxe "$TO" "$1" clickhouse-client -n --format TSV --query "$2" 2>/dev/null
  else timeout $TO clickhouse-client -n --format TSV --query "$2" 2>/dev/null; fi
}
ch_f() { printf '%s' "$1" | cut -f"$2"; }
health_ch() { # container name
  local c="$1" nm="${2-$1}" f now out up pm lim mu rp rq det mg ev ci cf cr cd pt pu pi pf pr pd
  local win=0 ins=0 fail=0 rej=0 del=0 ql=false qe=0 top="" cut=0 entry
  f="$LOAD_DIR/ch-$(printf '%s' "${nm:-host}" | tr -c 'A-Za-z0-9_.-' '_')"
  install -d -m 0700 "$LOAD_DIR" 2>/dev/null || return 0
  now=$(date +%s)
  out=$(ch_mq "$c" "select uptime();
select max(c), argMax(t, c), argMax(p, c) from (select database || '.' || table as t, partition_id as p, count() as c from system.parts where active group by t, p);
select anyIf(value, name = 'parts_to_delay_insert'), anyIf(value, name = 'parts_to_throw_insert') from system.merge_tree_settings;
select count(), if(count() = 0, 0, toUInt32(now()) - toUInt32(min(create_time))), any(database || '.' || table), replaceRegexpAll(substring(anyIf(latest_fail_reason, latest_fail_reason != ''), 1, 200), '[\t\n\r]+', ' ') from system.mutations where not is_done;
select count(), countIf(is_readonly), max(absolute_delay), max(queue_size), anyIf(database || '.' || table, is_readonly) from system.replicas;
select count(), if(count() = 0, 0, toUInt32(now()) - toUInt32(min(create_time))), replaceRegexpAll(substring(anyIf(last_exception, last_exception != ''), 1, 200), '[\t\n\r]+', ' ') from system.replication_queue;
select count() from system.detached_parts;
select count(), toUInt32(max(elapsed)) from system.merges;
select sumIf(value, event = 'InsertQuery'), sumIf(value, event = 'FailedInsertQuery'), sumIf(value, event = 'RejectedInserts'), sumIf(value, event = 'DelayedInserts') from system.events;
select count() from system.tables where database = 'system' and name = 'query_log'")
  # a query that failed stops the rest: without all ten lines nothing here can be trusted
  [ "$(printf '%s\n' "$out" | grep -c .)" = 10 ] || return 0
  up=$(num "$(printf '%s\n' "$out" | sed -n 1p)")
  [ "$up" -gt 0 ] || return 0
  pm=$(printf '%s\n' "$out" | sed -n 2p); lim=$(printf '%s\n' "$out" | sed -n 3p)
  mu=$(printf '%s\n' "$out" | sed -n 4p); rp=$(printf '%s\n' "$out" | sed -n 5p)
  rq=$(printf '%s\n' "$out" | sed -n 6p); det=$(printf '%s\n' "$out" | sed -n 7p)
  mg=$(printf '%s\n' "$out" | sed -n 8p); ev=$(printf '%s\n' "$out" | sed -n 9p)
  ci=$(num "$(ch_f "$ev" 1)"); cf=$(num "$(ch_f "$ev" 2)"); cr=$(num "$(ch_f "$ev" 3)"); cd=$(num "$(ch_f "$ev" 4)")
  if [ -s "$f" ]; then
    IFS='|' read -r pt pu pi pf pr pd < "$f"
    pt=$(num "$pt"); pu=$(num "$pu")
    # a smaller uptime - the engine restarted and counts from zero: no difference this time
    if [ "$up" -ge "$pu" ] && [ "$now" -gt "$pt" ] && [ $((now - pt)) -le 7200 ]; then
      win=$((now - pt)); ins=$((ci - $(num "$pi"))); fail=$((cf - $(num "$pf")))
      rej=$((cr - $(num "$pr"))); del=$((cd - $(num "$pd")))
    fi
  fi
  printf '%s|%s|%s|%s|%s|%s\n' "$now" "$up" "$ci" "$cf" "$cr" "$cd" > "$f"
  if [ "$(printf '%s\n' "$out" | sed -n 10p)" = 1 ]; then
    ql=true
    out=$(ch_mq "$c" "select count() from system.query_log where event_time > now() - 3600 and type in ('ExceptionBeforeStart', 'ExceptionWhileProcessing');
select count(), sum(query_duration_ms), sum(read_bytes), max(memory_usage), replaceRegexpAll(substring(normalizeQuery(any(query)), 1, $QTEXT_MAX), '[\t\n\r]+', ' ') from system.query_log where event_time > now() - 3600 and type = 'QueryFinish' group by normalized_query_hash order by 2 desc limit $TOP_CH")
    qe=$(num "$(printf '%s\n' "$out" | sed -n 1p)")
    top=$(printf '%s\n' "$out" | sed 1d | awk -F'\t' 'BEGIN { n = 0 }
      NF >= 5 && $1 ~ /^[0-9]+$/ && $2 ~ /^[0-9]+$/ && $3 ~ /^[0-9]+$/ && $4 ~ /^[0-9]+$/ {
        q = $5; if (tolower(q) ~ /passw|secret|token|identified|encrypt|credential|access.?key|api.?key|private.?key/) q = ""
        gsub(/\\/, " ", q); gsub(/"/, "'"'"'", q); gsub(/[\001-\037]/, " ", q)
        printf "%s{\"n\":%s,\"ms\":%s,\"rd\":%s,\"mem\":%s,\"q\":\"%s\"}", (n++ ? "," : ""), $1, $2, $3, $4, q }')
    # the agent drops a report.d file over 256 KB whole: the texts share the budget with PostgreSQL
    if [ $((LOAD_BYTES + ${#top})) -gt "$LOAD_BUDGET" ]; then top=""; cut=1; fi
    LOAD_BYTES=$((LOAD_BYTES + ${#top}))
  fi
  entry="{\"engine\":\"clickhouse\",\"container\":\"$(esc "$nm")\",\"role\":\"\",\"replicas\":0,\"lag\":0"
  entry="$entry,\"parts\":{\"max\":$(num "$(ch_f "$pm" 1)"),\"tbl\":\"$(esc "$(ch_f "$pm" 2)")\",\"part\":\"$(esc "$(ch_f "$pm" 3)")\",\"delay\":$(num "$(ch_f "$lim" 1)"),\"throw\":$(num "$(ch_f "$lim" 2)")}"
  entry="$entry,\"mut\":{\"n\":$(num "$(ch_f "$mu" 1)"),\"age\":$(num "$(ch_f "$mu" 2)"),\"tbl\":\"$(esc "$(ch_f "$mu" 3)")\",\"err\":\"$(esc "$(ch_f "$mu" 4)")\"}"
  entry="$entry,\"rep\":{\"n\":$(num "$(ch_f "$rp" 1)"),\"ro\":$(num "$(ch_f "$rp" 2)"),\"delay\":$(num "$(ch_f "$rp" 3)"),\"queue\":$(num "$(ch_f "$rp" 4)"),\"ro_tbl\":\"$(esc "$(ch_f "$rp" 5)")\",\"q_n\":$(num "$(ch_f "$rq" 1)"),\"q_age\":$(num "$(ch_f "$rq" 2)"),\"q_err\":\"$(esc "$(ch_f "$rq" 3)")\"}"
  entry="$entry,\"detached\":$(num "$det"),\"merges\":$(num "$(ch_f "$mg" 1)"),\"merge_max\":$(num "$(ch_f "$mg" 2)")"
  entry="$entry,\"ins\":{\"win\":$win,\"n\":$ins,\"fail\":$fail,\"rej\":$rej,\"del\":$del},\"qlog\":$ql,\"qerr\":$qe,\"top\":[$top],\"cut\":$cut}"
  HEALTH="$HEALTH${HEALTH:+,}$entry"
}

# ── Redis ──────────────────────────────────────────────────────────────────────
# Redis "databases" are db0..dbN; instead of a size we show the key count (only a total
# size exists, via used_memory, and it is not broken down per database).
#
# A Redis with a password (0.10): compose usually puts --requirepass into the container command,
# sometimes it is REDIS_PASSWORD in the environment or requirepass in the config file the server
# starts with. It is read here and handed to redis-cli on stdin (REDISCLI_AUTH), so it never shows
# up in the process list, and it does not leave the node
RDPW=""
rd_pw() { # container -> the password or nothing
  local c="$1" cmd pw conf
  if [ -z "$c" ]; then
    [ -r /etc/redis/redis.conf ] && awk '$1 == "requirepass" {print $2; exit}' /etc/redis/redis.conf | tr -d "\"'"
    return 0
  fi
  cmd=$(docker inspect -f '{{range .Config.Cmd}}{{println .}}{{end}}' "$c" 2>/dev/null | tr ' \t' '\n\n')
  pw=$(printf '%s\n' "$cmd" | awk 'p { print; exit } $0 == "--requirepass" { p = 1; next } /^--requirepass=/ { sub(/^--requirepass=/, ""); print; exit }' | tr -d "\"'")
  [ -z "$pw" ] && pw=$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$c" 2>/dev/null | sed -n 's/^REDIS_PASSWORD=//p' | head -1)
  if [ -z "$pw" ]; then
    conf=$(printf '%s\n' "$cmd" | grep -m1 '\.conf$')
    [ -n "$conf" ] && dx_ok "$c" && pw=$(dxe "$TO" "$c" cat "$conf" 2>/dev/null | awk '$1 == "requirepass" {print $2; exit}' | tr -d "\"'")
  fi
  printf '%s' "$pw"
}
# in a pod (0.17) the password is found inside it: the value of --requirepass among the arguments the
# container was started with (KERVAX_RDPW; "$VAR" there is taken from its environment), REDIS_PASSWORD or
# its *_FILE, requirepass in the config file it starts with (KERVAX_RDCONF). It reaches redis-cli as
# REDISCLI_AUTH in the environment
RD_POD='CLI=redis-cli; command -v redis-cli >/dev/null 2>&1 || CLI=valkey-cli
command -v "$CLI" >/dev/null 2>&1 || exit 127
P=${KERVAX_RDPW:-}
case "$P" in
  \$*) V=${P#?}; V=${V#\{}; V=${V%\}}
       case "$V" in ""|[0-9]*|*[!A-Za-z0-9_]*) P="" ;; *) eval "P=\${$V:-}" ;; esac ;;
esac
[ -n "$P" ] || P=${REDIS_PASSWORD:-}
[ -n "$P" ] || [ -z "${REDIS_PASSWORD_FILE:-}" ] || P=$(cat "$REDIS_PASSWORD_FILE" 2>/dev/null)
[ -n "$P" ] || [ -z "${KERVAX_RDCONF:-}" ] || P=$(awk "\$1 == \"requirepass\" {print \$2; exit}" "$KERVAX_RDCONF" 2>/dev/null | tr -d "\042\047")
unset KERVAX_RDPW
if [ -n "$P" ]; then REDISCLI_AUTH=$P; export REDISCLI_AUTH; fi
exec "$CLI" ${KERVAX_RDSOCK:+-s "$KERVAX_RDSOCK"} "$@"'
rd_pod_add() { # pid -> POD_ADD with what the container was started with
  local a pw conf
  a=$(pod_args "$1")
  pw=$(printf '%s\n' "$a" | awk 'p { print; exit } $0 == "--requirepass" { p = 1; next } /^--requirepass=/ { sub(/^--requirepass=/, ""); print; exit }' | tr -d "\"'")
  conf=$(printf '%s\n' "$a" | grep -m1 '\.conf$')
  POD_ADD="export KERVAX_RDPW=$(sq "$pw")
export KERVAX_RDCONF=$(sq "$conf")"
}
rd_cli() { # container args... -> redis-cli output; the password (RDPW) goes on stdin
  local c="$1"; shift
  case "$c" in pid:*) pod_run "${c#pid:}" "$RD_POD" "$@"; return ;; esac
  [ -z "$c" ] || dx_ok "$c" || return 0
  if [ -z "$RDPW" ]; then
    if [ -n "$c" ]; then dxe "$TO" "$c" redis-cli "$@" 2>/dev/null
    else timeout $TO redis-cli "$@" 2>/dev/null; fi
  elif [ -n "$c" ]; then
    printf '%s\n' "$RDPW" | timeout $TO docker exec -i "$c" sh -c '{ echo 1000 > /proc/self/oom_score_adj; } 2>/dev/null; read -r REDISCLI_AUTH; export REDISCLI_AUTH; exec redis-cli "$@"' sh "$@" 2>/dev/null
  else
    printf '%s\n' "$RDPW" | timeout $TO sh -c 'read -r REDISCLI_AUTH; export REDISCLI_AUTH; exec redis-cli "$@"' sh "$@" 2>/dev/null
  fi
}
rd_q() { rd_cli "$1" info "$2"; }
collect_redis() {
  local c="$1" n v d cl out
  case "$c" in pid:*) rd_pod_add "${c#pid:}" ;; *) RDPW=$(rd_pw "$c") ;; esac
  out=$(rd_q "$c" server)
  v=$(printf '%s\n' "$out" | awk -F: '/^redis_version:/{print $2}' | tr -d '\r' | head -1)
  # a version starts with a digit; anything else is docker's own error printed to stdout (a
  # postgres-exporter matches the image pattern but has no psql: "OCI runtime exec failed").
  # redis-cli prints a refused login (NOAUTH, WRONGPASS) to stdout
  case "$v" in [0-9]*) ;; *) pod_fail redis "$c" "$out"; RDPW=""; POD_ADD=""; return 0 ;; esac
  n=$(inst_name "$c")
  d=$(rd_q "$c" keyspace | tr -d '\r' | awk -F'[:,=]' '/^db[0-9]+:/{print $1"|"$3}' | dbs_json)
  cl=$(rd_q "$c" clients | tr -d '\r')
  add_entry redis "$n" "$v" "$d" "[]" "$(num "$(printf '%s\n' "$cl" | awk -F: '$1 == "connected_clients" {print $2}')")" \
    "$(num "$(printf '%s\n' "$cl" | awk -F: '$1 == "maxclients" {print $2}')")"
  health_redis "$c" "$n"
  RDPW=""
  POD_ADD=""
}

# ── Redis health (0.10) ────────────────────────────────────────────────────────
# What makes Redis refuse writes or lose data: a snapshot or AOF that cannot be written (with
# stop-writes-on-bgsave-error, the default, every write then fails with MISCONF), memory at
# maxmemory under noeviction (OOM on every write), a replica that lost its primary, connections
# refused at maxclients. Plus the heaviest commands since the last run, from INFO commandstats: only
# command names and time, no keys or values
TOP_RD=5
health_redis() { # container name
  local c="$1" nm="${2-$1}" f now inf up role link down rep mem maxm pol rdb chg last aof aofs evk rjc sw cs
  local pt pu pe pr win=0 ev=0 rj=0 cmds="" age=-1
  f="$LOAD_DIR/rd-$(printf '%s' "${nm:-host}" | tr -c 'A-Za-z0-9_.-' '_')"
  install -d -m 0700 "$LOAD_DIR" 2>/dev/null || return 0
  now=$(date +%s)
  inf=$(rd_cli "$c" info all | tr -d '\r')
  up=$(num "$(printf '%s\n' "$inf" | awk -F: '$1 == "uptime_in_seconds" {print $2; exit}')")
  [ "$up" -gt 0 ] || return 0
  rg() { printf '%s\n' "$inf" | awk -F: -v k="$1" '$1 == k {print $2; exit}'; }
  role=$(rg role); link=$(rg master_link_status); down=$(num "$(rg master_link_down_since_seconds)")
  rep=$(num "$(rg connected_slaves)"); mem=$(num "$(rg used_memory)"); maxm=$(num "$(rg maxmemory)")
  pol=$(rg maxmemory_policy); rdb=$(rg rdb_last_bgsave_status); chg=$(num "$(rg rdb_changes_since_last_save)")
  last=$(num "$(rg rdb_last_save_time)"); aof=$(num "$(rg aof_enabled)"); aofs=$(rg aof_last_write_status)
  evk=$(num "$(rg evicted_keys)"); rjc=$(num "$(rg rejected_connections)")
  [ "$last" -gt 0 ] && age=$((now - last))
  # CONFIG may be renamed or disabled - then the flag stays unknown
  sw=$(rd_cli "$c" config get stop-writes-on-bgsave-error | tr -d '\r' | sed -n 2p)
  case "$sw" in yes|no) ;; *) sw="" ;; esac
  # cmdstat_get:calls=10,usec=20,usec_per_call=2.00,... -> "get 10 20". INFO and CONFIG are this
  # helper's own: on an idle Redis they would top the list
  cs=$(printf '%s\n' "$inf" | awk -F'[:,=]' '/^cmdstat_/ { sub(/^cmdstat_/, "", $1); gsub(/[^A-Za-z0-9_|-]/, "", $1); if ($1 ~ /^(info|config)($|[|])/) next; if ($3 ~ /^[0-9]+$/ && $5 ~ /^[0-9]+$/) print $1, $3, $5 }')
  if [ -s "$f" ]; then
    read -r pt pu pe pr < "$f"
    pt=$(num "$pt"); pu=$(num "$pu")
    if [ "$up" -ge "$pu" ] && [ "$now" -gt "$pt" ] && [ $((now - pt)) -le 7200 ]; then
      win=$((now - pt)); ev=$((evk - $(num "$pe"))); rj=$((rjc - $(num "$pr")))
      cmds=$(printf '%s\n' "$cs" | awk 'FILENAME == ARGV[1] { if (FNR > 1) { pc[$1] = $2; pu[$1] = $3 } next }
          NF == 3 { dc = $2 - pc[$1]; du = $3 - pu[$1]; if (dc > 0 && du > 0) print du, dc, $1 }' "$f" - \
        | sort -rn | head -"$TOP_RD" | awk 'BEGIN { n = 0 } { printf "%s{\"c\":\"%s\",\"n\":%s,\"us\":%s}", (n++ ? "," : ""), $3, $2, $1 }')
    fi
  fi
  { printf '%s %s %s %s\n' "$now" "$up" "$evk" "$rjc"; printf '%s\n' "$cs"; } > "$f"
  case "$role" in master) role=primary ;; slave) role=replica ;; esac
  HEALTH="$HEALTH${HEALTH:+,}{\"engine\":\"redis\",\"container\":\"$(esc "$nm")\",\"role\":\"$(esc "$role")\",\"replicas\":$rep,\"lag\":0,\"link\":\"$(esc "$link")\",\"down\":$down,\"mem\":$mem,\"maxmem\":$maxm,\"policy\":\"$(esc "$pol")\",\"rdb\":\"$(esc "$rdb")\",\"rdb_changes\":$chg,\"rdb_age\":$age,\"aof\":$aof,\"aof_status\":\"$(esc "$aofs")\",\"stop_writes\":\"$sw\",\"win\":$win,\"evicted\":$ev,\"rejected\":$rj,\"cmds\":[$cmds]}"
}

# ── How much there is to back up (0.15) ────────────────────────────────────────
# The Coverage section shows next to every database roughly how big its dump or copy will be:
# backing up 100 MB and 2 TB are different jobs. Measured once a day and cached in SIZE_DIR, so
# the 15-minute runs only read the cache:
#   - PostgreSQL and MySQL: the index size per instance. A dump holds no indexes, so the panel
#     takes the inventory size minus this. Catalog sizes only, no table is read.
#   - other engines (MinIO, Prometheus, Redis, MongoDB...): du of the container's writable mounts
#     or of a host engine's data directory, at idle CPU and IO priority and with a time limit. A
#     directory that is a filesystem of its own is taken from df at once.
# A measurement that did not finish is remembered as such for a day and the panel shows nothing.
SIZE_DIR=/var/lib/kervax/db-size
SIZE_OUT=/var/lib/kervax/report.d/db-sizes.json
SIZE_EVERY=86400  # a size is measured again after a day
SIZE_TO=600       # one du at most this long
SIZE_BUDGET=900   # seconds of new du per run; the rest waits for the next run
INV=""            # |engine:instance| of SQL engines whose inventory has sizes: they need no du
install -d -m 0700 "$SIZE_DIR"
IONICE=""
have ionice && IONICE="ionice -c 3"
skey() { printf '%s.%s' "$1" "$2" | tr -c 'A-Za-z0-9._-' '_'; }
stale() { [ ! -s "$1" ] || [ $(( $(date +%s) - $(stat -c %Y -- "$1" 2>/dev/null || echo 0) )) -ge "$SIZE_EVERY" ]; }
put() { printf '%s\n%s\n' "$2" "${3-}" > "$1.tmp" && mv -f "$1.tmp" "$1"; }  # file value [instance]

idx_pg() { # container name
  local c="$1" nm="${2-$1}" f db s t=0
  f="$SIZE_DIR/idx.$(skey pg "$nm")"
  stale "$f" || return 0
  while IFS= read -r db; do
    [ -n "$db" ] || continue
    s=$(pg_q_db "$c" "$db" "select coalesce(sum(pg_relation_size(indexrelid)),0) from pg_index" | head -1)
    t=$((t + $(num "$s")))
  done < <(pg_q "$c" "select datname from pg_database where not datistemplate and datallowconn order by pg_database_size(datname) desc limit $MAXDB")
  put "$f" "$t" "$nm"
}
idx_mysql() { # container name
  local f s
  f="$SIZE_DIR/idx.$(skey mysql "$2")"
  stale "$f" || return 0
  s=$(my_q "$1" "select ifnull(sum(index_length),0) from information_schema.tables where table_schema not in ('information_schema','performance_schema','sys')" | head -1)
  put "$f" "$(num "$s")" "$2"
}

# directories that are data: not the system ones, not files (configs, sockets), none nested in another
data_dirs() {
  local d
  while IFS= read -r d; do
    d=${d%/}
    case "$d" in ''|/proc|/proc/*|/sys|/sys/*|/dev|/dev/*|/run|/run/*|/var/run|/var/run/*|/etc|/etc/*|/tmp|/usr|/usr/*|/boot|/boot/*|/bin|/sbin|/lib|/lib64|/opt|/srv|/root|/home|/mnt|/media|/var|/var/lib|/var/lib/docker) continue ;; esac
    [ -d "$d" ] && printf '%s\n' "$d"
  done | sort -u | awk '{ if (k != "" && index($0, k "/") == 1) next; k = $0; print }'
}
# bytes in the given directories, or nothing when a du ran out of time
dir_bytes() {
  local d s t=0
  for d in "$@"; do
    if [ "$(stat -c %m -- "$d" 2>/dev/null)" = "$d" ]; then
      s=$(df -P -B1 -- "$d" 2>/dev/null | awk 'NR == 2 {print $3}')
    else
      s=$(timeout "$SIZE_TO" nice -n 19 $IONICE du -sxB1 -- "$d" 2>/dev/null | awk '{print $1}')
    fi
    case "$s" in ''|*[!0-9]*) return 1 ;; esac
    t=$((t + s))
  done
  printf '%s' "$t"
}
SIZE_ITEMS=""
SIZE_START=$SECONDS
measure() { # key container dirs (one per line)
  local f b dirs
  f="$SIZE_DIR/du.$(skey "$1" "$2")"
  if [ "$1" != qdrant ]; then
    mapfile -t dirs < <(printf '%s\n' "$3" | data_dirs)
    [ "${#dirs[@]}" -gt 0 ] || return 0
  fi
  if stale "$f" && [ $((SECONDS - SIZE_START)) -lt "$SIZE_BUDGET" ]; then
    if [ "$1" = qdrant ]; then
      # Same apparent storage size as the Qdrant snapshot space check. Bound the scan
      # inside the container too: timing out the Docker client alone may leave du running.
      b=-
      ! dx_ok "$2" || b=$(timeout "$((SIZE_TO + 5))" docker exec -w /qdrant "$2" sh -c '
        { echo 1000 > /proc/self/oom_score_adj; } 2>/dev/null
        exec timeout "$1" nice -n 19 du -s --apparent-size -B1 -- "${QDRANT__STORAGE__STORAGE_PATH:-./storage}"
      ' sh "$SIZE_TO" 2>/dev/null) || b=-
      b=${b%%$'\t'*}
    else
      b=$(dir_bytes "${dirs[@]}") || b=-
    fi
    put "$f" "${b:--}"
  fi
  b=$(head -1 "$f" 2>/dev/null)
  case "$b" in ''|*[!0-9]*) return 0 ;; esac
  SIZE_ITEMS="$SIZE_ITEMS${SIZE_ITEMS:+,}{\"key\":\"$(esc "$1")\",\"container\":\"$(esc "$2")\",\"bytes\":$b,\"ts\":$(stat -c %Y -- "$f")}"
}
# the engine key the panel knows (its list of database images) from an image; "" = not a database.
# Exporters, operators and postgrest carry an engine in the name but hold no data. RabbitMQ is left
# out: what to back up there are the definitions, a few kilobytes whatever lies in the queues
size_key() {
  local i image
  i=$(printf '%s' "$1" | tr 'A-Z' 'a-z')
  image=${i%%@*}
  image=${image##*/}
  if [ "${image%%:*}" = qdrant ]; then
    printf '%s' qdrant
    return 0
  fi
  case "$i" in *exporter*|*postgrest*|*operator*) return 0 ;; esac
  for k in postgres postgis timescale pgvector mysql mariadb percona mongo clickhouse elasticsearch opensearch \
           redis valkey influxdb victoriametrics etcd cockroach cassandra zookeeper kafka neo4j couchdb \
           mssql sqlserver prometheus minio vault consul grafana; do
    case "$i" in *"$k"*) printf '%s' "$k"; return 0 ;; esac
  done
}
# argument of a host process option, "--opt=X" or "--opt X"
proc_opt() {
  tr '\0' '\n' < "/proc/$1/cmdline" 2>/dev/null | awk -v o="$2" '
    f { print; exit } $0 == o { f = 1 } index($0, o "=") == 1 { print substr($0, length(o) + 2); exit }'
}
# data directories of a host engine: where its process says, else its working directory (PostgreSQL,
# MySQL and Redis change into theirs). A process in a container's namespaces is not a host engine
native_dirs() { # key pid
  local p="$2" cwd d
  cwd=$(readlink "/proc/$p/cwd" 2>/dev/null)
  case "$1" in
    prometheus) d=$(proc_opt "$p" --storage.tsdb.path); d=${d:-data/} ;;
    mongo)      d=$(proc_opt "$p" --dbpath); d=${d:-/var/lib/mongodb} ;;
    minio)      tr '\0' '\n' < "/proc/$p/cmdline" 2>/dev/null | awk 'f && /^\// && !/[{]/ { print } $0 == "server" { f = 1 }'
                tr '\0' '\n' < "/proc/$p/environ" 2>/dev/null | sed -n 's/^MINIO_VOLUMES=//p' | tr ' ' '\n' | grep '^/' | grep -v '[{]'
                return 0 ;;
    clickhouse) d=/var/lib/clickhouse ;;
    *)          d=$cwd ;;
  esac
  case "$d" in /*) ;; *) d="$cwd/$d" ;; esac
  printf '%s\n' "$d"
}
sizes_native() {
  local key comm p dirs
  for key in postgres mysql redis prometheus minio mongo clickhouse influxdb; do
    case "$INV" in *"|$key:|"*) continue ;; esac
    dirs=""
    for comm in $(case $key in postgres) echo postgres ;; mysql) echo mysqld mariadbd ;; redis) echo redis-server ;;
                    mongo) echo mongod ;; clickhouse) echo clickhouse-serv ;; influxdb) echo influxd ;; *) echo "$key" ;; esac); do
      for p in $(pgrep -x "$comm"); do
        [ "$(readlink "/proc/$p/ns/mnt" 2>/dev/null)" = "$HOSTMNT" ] || continue
        dirs="$dirs$(native_dirs "$key" "$p")
"
      done
    done
    [ -n "$dirs" ] && measure "$key" "" "$dirs"
  done
}

# -- sweep: containers by image plus host processes --------------------------------
DONE_IDS=""  # full ids of the containers docker already went through
if have docker && DBS=$(mktemp); then
  docker ps --no-trunc --format '{{.ID}}|{{.Names}}|{{.Image}}' 2>/dev/null > "$DBS" || : > "$DBS"
  while IFS='|' read -r id name img; do
    [ -n "$name" ] || continue
    case "$(printf '%s' "$img" | tr 'A-Z' 'a-z')" in
      *postgres*|*timescale*|*pgvector*) collect_pg "$name" ;;
      *mariadb*|*mysql*|*percona*)       collect_mysql "$name" ;;
      *clickhouse*)                      collect_ch "$name" ;;
      *redis*|*valkey*)                  collect_redis "$name" ;;
      *) continue ;;
    esac
    DONE_IDS="$DONE_IDS $id"
  done < "$DBS"
  rm -f "$DBS"
fi
# Then by the server process. One outside containers (no container id in its cgroup; a systemd unit
# with PrivateTmp has a mount namespace of its own, but it is the host's engine) is queried on the host.
# One in a container docker did not go through (a Kubernetes pod, an image named otherwise) is reached
# inside its namespaces, once per container (0.17; MySQL since 0.11). Pods on other nodes are not
# visible from here: they are the job of the helper on their node
HOSTMNT=$(readlink /proc/1/ns/mnt)
HOSTENG=""
SEEN=""
PROCS=$(ps -e -o pid= -o ppid= -o comm= 2>/dev/null)
# pids of the given process names whose parent has another name: a postmaster, not its hundreds of backends
roots() { # name...
  printf '%s\n' "$PROCS" | awk -v names=" $* " '{ c[$1] = $3; p[$1] = $2; n[NR] = $1 }
    END { for (i = 1; i <= NR; i++) { x = n[i]; if (index(names, " " c[x] " ") && c[p[x]] != c[x]) print x } }'
}
sweep() { # collector engine process-name...
  local f="$1" e="$2" p pns id
  shift 2
  for p in $(roots "$@"); do
    pns=$(readlink "/proc/$p/ns/mnt" 2>/dev/null) || continue
    id=$(grep -o '[0-9a-f]\{64\}' "/proc/$p/cgroup" 2>/dev/null | tail -1)
    if [ "$pns" = "$HOSTMNT" ] || [ -z "$id" ]; then HOSTENG="$HOSTENG $e"; continue; fi
    case " $DONE_IDS $SEEN " in *" $id "*|*" $e:$pns "*) continue ;; esac
    SEEN="$SEEN $e:$pns"
    if have nsenter; then "collect_$f" "pid:$p"; else pod_fail "$e" "pid:$p"; fi
  done
}
sweep pg pg postgres
sweep mysql mysql mysqld mariadbd
sweep ch clickhouse clickhouse-serv
sweep redis redis redis-server valkey-server
case " $HOSTENG " in *" pg "*) have psql && collect_pg "" ;; esac
case " $HOSTENG " in *" mysql "*) { have mysql || have mariadb; } && collect_mysql "" ;; esac
case " $HOSTENG " in *" redis "*) have redis-cli && collect_redis "" ;; esac
case " $HOSTENG " in *" clickhouse "*) have clickhouse-client && collect_ch "" ;; esac

# snapshots of instances that are gone (a pod got a new name, a container was removed)
find "$LOAD_DIR" -mindepth 1 -maxdepth 1 -mtime +2 -exec rm -rf {} + 2>/dev/null

printf '{"ts":%s,"items":[%s]}\n' "$(date +%s)" "$ENTRIES" > "$TMP"
mv -f "$TMP" "$OUT"
chmod 0644 "$OUT"
mkdir -p "${HOUT%/*}"
printf '{"v":1,"ts":%s,"items":[%s],"fails":[%s]}\n' "$(date +%s)" "$HEALTH" "$FAILS" > "$HOUT.tmp.$$"
chmod 0644 "$HOUT.tmp.$$"
mv -f "$HOUT.tmp.$$" "$HOUT"

# sizes last: a du that takes minutes must not hold back the inventory and health written above
if have docker; then
  docker ps --format '{{.Names}}|{{.Image}}' 2>/dev/null > "$SIZE_DIR/ps.$$" || : > "$SIZE_DIR/ps.$$"
  while IFS='|' read -r name img; do
    key=$(size_key "$img")
    [ -n "$name" ] && [ -n "$key" ] || continue
    case "$key" in postgres|postgis|timescale|pgvector) fam=postgres ;; mysql|mariadb|percona) fam=mysql ;; *) fam=$key ;; esac
    case "$INV" in *"|$fam:$name|"*) continue ;; esac
    if [ "$key" = qdrant ]; then
      measure "$key" "$name"
    else
      measure "$key" "$name" "$(docker inspect -f '{{range .Mounts}}{{if .RW}}{{.Source}}{{"\n"}}{{end}}{{end}}' "$name" 2>/dev/null)"
    fi
  done < "$SIZE_DIR/ps.$$"
  rm -f "$SIZE_DIR/ps.$$"
fi
sizes_native
for f in "$SIZE_DIR"/idx.*; do
  [ -s "$f" ] || continue
  b=$(head -1 "$f"); n=${f##*/idx.}
  case "$b" in ''|0|*[!0-9]*) continue ;; esac
  SIZE_ITEMS="$SIZE_ITEMS${SIZE_ITEMS:+,}{\"key\":\"$(esc "${n%%.*}")\",\"container\":\"$(esc "$(sed -n 2p "$f")")\",\"idx\":$b,\"ts\":$(stat -c %Y -- "$f")}"
done
find "$SIZE_DIR" -maxdepth 1 -type f -mtime +3 -delete 2>/dev/null
printf '{"v":1,"ts":%s,"items":[%s]}\n' "$(date +%s)" "$SIZE_ITEMS" > "$SIZE_OUT.tmp.$$"
chmod 0644 "$SIZE_OUT.tmp.$$"
mv -f "$SIZE_OUT.tmp.$$" "$SIZE_OUT"
HELPER_EOF
chmod 0755 "$HELPER.new" && mv -f "$HELPER.new" "$HELPER"
chmod 0755 "$HELPER"

cat > /etc/systemd/system/kervax-db-stats.service <<EOF
[Unit]
Description=Kervax: database inventory (databases, sizes, logins)
[Service]
Type=oneshot
ExecStart=$HELPER
EOF
cat > /etc/systemd/system/kervax-db-stats.timer <<'EOF'
[Unit]
Description=Kervax: refresh the database inventory periodically
[Timer]
OnBootSec=3min
OnUnitActiveSec=15min
Persistent=true
[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now kervax-db-stats.timer >/dev/null 2>&1 || true
# the first collection right away, in the background: on a node with dozens of containers it
# takes minutes, and the installer (ansible waits 120 seconds) must not wait for it
systemctl start --no-block kervax-db-stats.service >/dev/null 2>&1 || true

echo "$KERVAX_SETUP_VERSION" > "$STATE_DIR/versions/dbstat-setup.ver"
chmod 0644 "$STATE_DIR/versions/dbstat-setup.ver"
echo "dbstat-setup: database inventory -> $OUT, health -> $STATE_DIR/report.d/db-health.json (refreshed at boot and every 15 minutes)."
