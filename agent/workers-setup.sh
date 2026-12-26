#!/usr/bin/env bash
# Kervax: background workers kept alive by supervisor or pm2. A queue worker, a listener or a
# daemon under supervisord or pm2 is invisible to systemd and to Docker: supervisor restarts it,
# gives up after a few failed starts (FATAL) and nobody notices until its work piles up. A root
# helper finds every supervisord and pm2 daemon on the node by its process (docker, Kubernetes
# pods and the host alike), asks it for its programs every minute and writes
# /var/lib/kervax/report.d/workers.json; the agent hands report.d to the panel as is.
#
# supervisord is asked over its own XML-RPC socket by curl of the host: the socket path and the
# credentials come from its config ([supervisorctl], else [unix_http_server] or [inet_http_server]),
# they never leave the node. pm2 is asked over its rpc.sock with the axon client shipped inside pm2 itself
# (getMonitorData, what "pm2 jlist" calls), by the daemon's own node. Not "pm2 jlist": the pm2
# command starts a new daemon when it does not find one, and a wrong PM2_HOME would do just that.
#
# For each program: its state, since when, its uptime, the exit code, and how many times it was
# restarted in the last 15 minutes and hour - counted here between runs by its start time. For
# a program that is down or was started within 15 minutes, the last line of its log (stderr,
# else stdout), with passwords, tokens and keys in it masked. Read only.
#
# 0.2: a backslash in a name or a line (App\Jobs\Mail, a regex in a query) made the report invalid
# JSON on Debian and Ubuntu, whose awk is mawk: there gsub(/\\/, "\\\\") puts back one backslash,
# not two, and the agent drops a block that is not valid JSON - silently, the whole of it. Backslashes
# are doubled by splitting the string now, the same in every awk.
#
# 0.3: a restart after a clean exit (code 0) of a run that lasted a minute or more is a planned
# one and is counted apart (p60): a queue listener that handles a batch and exits, a max-jobs or
# memory limit. Fifteen such listeners recycling every few minutes were reported as "goes down
# and up" every few minutes. A restart after any other exit, or after a run shorter than a
# minute, is still counted as a crash (r15, r60). Restart times kept by 0.2 counted both and are
# dropped on the first run.
#
# 0.4: the helper ran, as root with every capability, the python or node a process pointed at: a
# user's process with "supervisord" in its arguments got its own file run as root, and an image's
# interpreter ran as root of the host outside the container's confinement. supervisord is asked
# by the host's curl now, over its XML-RPC socket (a unix one through /proc/PID/root, an inet one
# inside its network namespace only), and nothing of the daemon's runs. pm2's node runs as the
# daemon's own user; root of a docker container by docker exec, confined like the container, root
# of another container as nobody; root on the host only when the node is root's and nobody else
# can change it or a directory above it. A host without curl 7.40 asks supervisord the old way,
# under the same rule.
#
# 0.5: all numeric fields returned by supervisord or pm2 are normalized before bash arithmetic.
# A daemon controlled by an unprivileged user could otherwise put a command substitution in
# "now" or "start", and the root helper would execute it while evaluating $((...)).
#
# 0.6: on bash 4.2 (CentOS 7) a supervisord config without [include] gave no address to ask:
# the empty list of include patterns is unbound there under set -u.
#
# 0.17: the mask also hides the password of a MySQL address of Go programs (user:password@tcp(db:3306)/app)
# and secretKey:, accessKey:, privateKey: written in one word. A message about a cookie
# ("invalid cookie: name is empty") stays: only name=value after "Cookie:" and the header given to a command are hidden.
# 0.16: a control character or a backslash in the path of a config (PM2_HOME) of a user's own process
# broke the fields of the row, and the report was dropped as invalid JSON.
# 0.15: the mask also hides the token of "vault login <token>", the password in "echo <password> |
# sudo -S" (and printf ... | sudo -S, sudo -S ... <<< <password>), response= of an Authorization: Digest header (a response= elsewhere stays) and the
# value of "auth:" when it looks like a token (auth: failed, auth: none stay).
# 0.14: the last log line hid only the value after password=, token= and the like, and the error
# of a start (spawnerr) nothing: a URL with user:pass@, a Bearer token, a query token=, AWS and
# private keys, tokens of GitHub, GitLab, Slack, OpenAI and Telegram, JWTs went to the panel and
# to the alert in the chat. One mask hides them in the report now, whichever way the line came
# (curl of the host, the daemon's python or node), the same block in cron-, logerr-, queues- and
# workers-setup (and on the panel for older helpers). Python and node pass the line as it is
# (their own mask left "Authorization: *** <token>"), the error of a start is masked before it
# is cut to 200.
# 0.13: the room a container must have left under its memory limit before anything runs in it was a flat
# 64 MiB: a container limited to 64-128 MiB (a socket proxy, nginx, redis) was never asked. It is a
# quarter of the limit now, 8 MiB at least and 64 MiB at most, on every level; where the OOM killer takes
# the whole cgroup (memory.oom.group, pods) half of it, 16 MiB at least.
# 0.12: page cache counted as used: a container with a big cache but little else under its limit was
# skipped (122). What the kernel can drop - file pages but shmem/tmpfs - counts as free now. docker exec into
# a container at its memory limit or a frozen one is skipped the same way ("memory", "frozen"), and
# the python or node it runs asks the OOM killer to take it first.
# 0.11: the client could go into the memory cgroup of a container at its limit and get the
# container's own process OOM-killed. It goes in only with 64 MiB left under every memory.max
# above it (cgroup v2; v1: never into memory), asks the OOM killer to take it first, and does not
# enter a frozen (paused) cgroup or one /proc/PID/cgroup names twice or with a control character. Such a daemon comes as
# "memory" or "frozen".
# 0.10: nsenter enters namespaces only, and what ran from a container's
# mount namespace stayed in the helper's cgroup: outside the container's device cgroup (a device node
# its root made opened there) and its limits. It runs in the cgroup of the process now (cgroup v2, or
# devices, pids and memory of v1), and nothing runs when that cannot be joined.
# Without python3 on the host a root's supervisord of a docker container is asked by its own
# python through docker exec (0.9 asked it as nobody, and it came as "down"); one of a pod comes
# as "nopython" then, and one whose cgroup could not be joined as "cgroup".
# 0.9: without python3 on the host a supervisord in a container came as "noconf": its config and
# socket are not read from the host then, its own python asks it inside the container as before.
# rootio no longer opens a device node or a fifo under a config's name (it checks the type on an
# O_PATH descriptor first), and expands a pattern in any component of an [include] path again.
# 0.8: the config of a supervisord and the files it includes were read, and its control socket
# reached, through /proc/PID/root by the host's path walk: an absolute symlink or ".." in a
# container led root to a file or a socket of the host (another supervisord's, with the
# container's credentials sent to it). They are opened inside the process' own root now, by
# kervax-workers-rootio.py: one component at a time with O_NOFOLLOW, a symlink resolved against
# that root (RESOLVE_IN_ROOT). Without python3 only daemons of the host are read. A daemon counts
# as one of the host only in the mount namespace of PID 1 (a user's own namespace has the host's
# root too, with his files mounted over it), is entered without -m, and root never runs in a mount
# namespace of somebody else.
set -euo pipefail

KERVAX_SETUP_VERSION=0.17  # MAJOR.MINOR; compared component-wise
KERVAX_SETUP_ALWAYS=1     # safe on any node: without supervisord or pm2 it runs one ps and exits

HELPER_DIR=/lib65/kervax
HELPER="$HELPER_DIR/kervax-workers"
STATE_DIR=/var/lib/kervax
OUT="$STATE_DIR/report.d/workers.json"

if [ "$(id -u)" != 0 ]; then echo "Root required." >&2; exit 1; fi

# The parent /var/lib/kervax is set to 0755 EXPLICITLY (under umask 077 the unprivileged agent could not enter).
install -d -m 0755 "$HELPER_DIR" "$STATE_DIR" "$STATE_DIR/versions" "$STATE_DIR/report.d"

# Files and sockets of a process as the process itself sees them (0.8), for the helper below
cat > "$HELPER_DIR/kervax-workers-rootio.py.new" <<'ROOTIO_EOF'
"""Files and sockets of a process as the process itself sees them, read by root of the host.

Through /proc/PID/root an absolute symlink and ".." in a container are resolved by the kernel from
the root of the host: a container's /etc/nginx/conf.d/x.conf -> /etc/shadow led root to the host's
file. Here every component is opened relative to an already opened directory with O_NOFOLLOW, a
symlink is read and resolved against the process' own root, and ".." never goes above it: what
openat2(RESOLVE_IN_ROOT) does. Nothing of the process is run. Usage:
  cat PID CAP PATH...       each regular file (any component may be a pattern), CAP bytes of it
  sock PID PATH CMD...      runs CMD with @SOCK@ replaced by /proc/self/fd/N of the socket
"""
import fcntl
import fnmatch
import os
import stat
import sys

PROC = os.environ.get("KERVAX_ROOTIO_PROC", "/proc")
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
DIRECTORY = getattr(os, "O_DIRECTORY", 0)
CLOEXEC = getattr(os, "O_CLOEXEC", 0)
OPATH = getattr(os, "O_PATH", 0)
WILD = set("*?[")
if not NOFOLLOW or not DIRECTORY or not OPATH:
    raise SystemExit(1)


def root_fd(pid):
    if not pid.isdigit():
        raise ValueError("bad pid")
    procfd = os.open(PROC, os.O_RDONLY | DIRECTORY | CLOEXEC)
    try:
        pidfd = os.open(pid, os.O_RDONLY | DIRECTORY | NOFOLLOW | CLOEXEC, dir_fd=procfd)
    finally:
        os.close(procfd)
    try:
        # the magic link of the pinned PID directory: a process that is gone makes this fail
        return os.open("root", os.O_RDONLY | DIRECTORY | CLOEXEC, dir_fd=pidfd)
    finally:
        os.close(pidfd)


def parts(path):
    return [x for x in path.split("/") if x]


def resolve(root, path, kind):
    """An fd of path inside root: kind "dir", "file" (a regular one) or "sock" (O_PATH)."""
    stack = [os.dup(root)]
    todo = parts(path)[::-1]
    links = 0
    try:
        while todo:
            name = todo.pop()
            if name == ".":
                continue
            if name == "..":
                if len(stack) > 1:
                    os.close(stack.pop())
                continue
            st = os.stat(name, dir_fd=stack[-1], follow_symlinks=False)
            if stat.S_ISLNK(st.st_mode):
                links += 1
                if links > 40:
                    raise ValueError("too many symlinks")
                target = os.readlink(name, dir_fd=stack[-1])
                if target.startswith("/"):
                    while len(stack) > 1:
                        os.close(stack.pop())
                todo.extend(parts(target)[::-1])
                continue
            if todo or kind == "dir":
                stack.append(os.open(name, os.O_RDONLY | DIRECTORY | NOFOLLOW | CLOEXEC, dir_fd=stack[-1]))
                continue
            # O_PATH first: opening a device node or a fifo is an action of its own, done by
            # root of the host; only a regular file is opened for reading, through its O_PATH fd
            fd = os.open(name, OPATH | NOFOLLOW | CLOEXEC, dir_fd=stack[-1])
            fst = os.fstat(fd)
            ok = (stat.S_ISSOCK(fst.st_mode) if kind == "sock" else stat.S_ISREG(fst.st_mode)) \
                and (fst.st_dev, fst.st_ino) == (st.st_dev, st.st_ino)
            if not ok:
                os.close(fd)
                raise ValueError("not a " + kind)
            if kind == "sock":
                return fd
            try:
                return os.open("/proc/self/fd/%d" % fd, os.O_RDONLY | CLOEXEC)
            finally:
                os.close(fd)
        if kind != "dir":
            raise ValueError("not a " + kind)
        return os.dup(stack[-1])
    finally:
        for fd in stack:
            os.close(fd)


def expand(root, path):
    """Patterns in any component, like the shell: no dot files unless asked for, 256 paths at most."""
    ps = parts(path)
    if not any(WILD & set(x) for x in ps):
        return [path]
    found = [[]]
    for comp in ps:
        if not WILD & set(comp):
            found = [f + [comp] for f in found]
            continue
        more = []
        for f in found:
            try:
                dfd = resolve(root, "/" + "/".join(f), "dir")
            except (OSError, ValueError):
                continue
            try:
                names = sorted(n for n in os.listdir(dfd)
                               if fnmatch.fnmatchcase(n, comp) and (comp.startswith(".") or not n.startswith(".")))
            finally:
                os.close(dfd)
            more.extend(f + [n] for n in names)
            if len(more) >= 256:
                break
        found = more[:256]
    return ["/" + "/".join(f) for f in found]


def cat(pid, cap, paths):
    root = root_fd(pid)
    done = 0
    try:
        for path in paths:
            for one in expand(root, path):
                try:
                    fd = resolve(root, one, "file")
                except (OSError, ValueError):
                    continue
                try:
                    left = cap
                    while left > 0:
                        chunk = os.read(fd, min(65536, left))
                        if not chunk:
                            break
                        os.write(1, chunk)
                        left -= len(chunk)
                    os.write(1, b"\n")
                    done += 1
                finally:
                    os.close(fd)
    finally:
        os.close(root)
    return 0 if done else 1


def sock(pid, path, argv):
    root = root_fd(pid)
    try:
        fd = resolve(root, path, "sock")
    finally:
        os.close(root)
    # inherited by the command; fcntl, not os.set_inheritable: older Pythons fail it on O_PATH
    fcntl.fcntl(fd, fcntl.F_SETFD, 0)
    argv = ["/proc/self/fd/%d" % fd if a == "@SOCK@" else a for a in argv]
    os.execvp(argv[0], argv)


try:
    if sys.argv[1] == "cat":
        sys.exit(cat(sys.argv[2], int(sys.argv[3]), sys.argv[4:]))
    elif sys.argv[1] == "sock" and len(sys.argv) > 4:
        sock(sys.argv[2], sys.argv[3], sys.argv[4:])
    raise ValueError("usage")
except (OSError, ValueError, IndexError):
    sys.exit(1)
ROOTIO_EOF
chmod 0644 "$HELPER_DIR/kervax-workers-rootio.py.new" && mv -f "$HELPER_DIR/kervax-workers-rootio.py.new" "$HELPER_DIR/kervax-workers-rootio.py"
chown root:root "$HELPER_DIR/kervax-workers-rootio.py"

# Written next to the old one and swapped in with mv: bash reads a running script as it goes,
# and rewriting it in place would make a run in progress continue from the same byte offset.
cat > "$HELPER.new" <<'HELPER_EOF'
#!/usr/bin/env bash
# Workers under supervisord and pm2 -> /var/lib/kervax/report.d/workers.json. Read only:
# supervisor.getAllProcessInfo and tail*Log, pm2 getMonitorData and the tail of its log files.
set -u
export LC_ALL=C
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
OUT=${KERVAX_WORKERS_OUT:-/var/lib/kervax/report.d/workers.json}
CACHE=${KERVAX_WORKERS_CACHE:-/var/lib/kervax/workers.cache}
TO=15         # seconds for one daemon
MAX_PROGS=200 # programs per daemon in the report

exec 9>/run/kervax-workers.lock
flock -n 9 || exit 0
# the journal, whatever a call redirects: why nothing ran in a container (nsx)
exec {NSX_ERR}>&2
NOW=$(date +%s)

# -- daemons: one ps; supervisord (also "python -m supervisor.supervisord"), the pm2 God daemon
# and pm2-runtime, which runs the God daemon inside itself (docker images) --
DAEMONS=$(ps -e -o pid= -o args= 2>/dev/null | awk '
  { a = $0; sub(/^ *[0-9]+ /, "", a) }
  a ~ /(^|[ \/])supervisord( |$)|supervisor\.supervisord/ && a !~ /supervisorctl/ { print $1 "\tsupervisor"; next }
  a ~ /^PM2 v[0-9.]+: God Daemon/ || a ~ /(^|[ \/])pm2-runtime( |$)/ { print $1 "\tpm2" }')
if [ -z "$DAEMONS" ]; then
  # nothing to watch: an empty report, so the panel knows the helper works
  mkdir -p "${OUT%/*}"
  printf '{"v":1,"ts":%s,"daemons":[],"skipped":[]}\n' "$NOW" > "$OUT.tmp.$$" && chmod 0644 "$OUT.tmp.$$" && mv -f "$OUT.tmp.$$" "$OUT"
  rm -f "$CACHE"
  exit 0
fi
TMPD=$(mktemp -d /tmp/kervax-workers.XXXXXX) || exit 0
trap 'rm -rf "$TMPD"' EXIT
ROOTIO=/lib65/kervax/kervax-workers-rootio.py
ROOTIO_PY=$(command -v python3 2>/dev/null || true)
[ -n "$ROOTIO_PY" ] || [ ! -x /usr/libexec/platform-python ] || ROOTIO_PY=/usr/libexec/platform-python
[ -f "$ROOTIO" ] || ROOTIO_PY=""

declare -A DNAME
if command -v docker >/dev/null 2>&1; then
  while read -r id name; do [ -n "$id" ] && DNAME[$id]=$name; done \
    < <(timeout 10 docker ps --no-trunc --format '{{.ID}} {{.Names}}' 2>/dev/null)
fi
cid_of() { # pid -> container id from its cgroup
  sed 's#.*/##' "/proc/$1/cgroup" 2>/dev/null | sed 's/^docker-//; s/^cri-containerd-//; s/^crio-//; s/\.scope$//' \
    | grep -m1 -E '^[0-9a-f]{64}$'
}
spec_of() { # container id -> its OCI config.json
  ls -d /run/containerd/io.containerd.runtime.v2.task/*/"$1"/config.json \
        /run/k0s/containerd/io.containerd.runtime.v2.task/*/"$1"/config.json \
        /run/k3s/containerd/io.containerd.runtime.v2.task/*/"$1"/config.json \
        /var/snap/microk8s/common/run/containerd/io.containerd.runtime.v2.task/*/"$1"/config.json \
        /run/docker/containerd/daemon/io.containerd.runtime.v2.task/*/"$1"/config.json 2>/dev/null | head -1
}
where_of() { # pid -> "container X" | "pod ns/name" | "host"
  local p=$1 id spec ns name
  id=$(cid_of "$p")
  [ -n "$id" ] && [ -n "${DNAME[$id]:-}" ] && { echo "container ${DNAME[$id]}"; return; }
  [ -n "$id" ] && spec=$(spec_of "$id") || spec=""
  if [ -n "$spec" ]; then
    name=$(grep -o '"io.kubernetes.cri.sandbox-name":"[^"]*"' "$spec" | head -1 | cut -d'"' -f4)
    ns=$(grep -o '"io.kubernetes.cri.sandbox-namespace":"[^"]*"' "$spec" | head -1 | cut -d'"' -f4)
    [ -n "$name" ] && { echo "pod ${ns:+$ns/}$name"; return; }
  fi
  [ -n "$id" ] && { echo "container ${id:0:12}"; return; }
  echo host
}
in_root() { [ -e "/proc/$1/root$2" ]; }  # pid path

# -- who runs what inside a daemon's namespaces --
# A container's files are its image's, and a host process' command line is whatever its user typed:
# nothing found through a process runs as root unless the process is root's on the host itself and
# the file is root's too (it and every directory above it, none writable by anybody else). Anything
# else runs as the process' own user, root of a container as nobody, and a container is entered
# with its PID namespace as well.
# On the host means in the mount namespace of PID 1 with its root: the same root alone is what a
# user's own namespace (unshare -Urm) has too, with his files mounted over the host's. A daemon of
# the host is entered without -m, and root never runs in a mount namespace that is not the host's.
HOSTMNT=$(readlink /proc/1/ns/mnt 2>/dev/null) || HOSTMNT=""
on_host() {
  [ -n "$HOSTMNT" ] && [ "$(readlink "/proc/$1/ns/mnt" 2>/dev/null)" = "$HOSTMNT" ] \
    && [ "$(stat -L -c %d:%i "/proc/$1/root" 2>/dev/null)" = "$(stat -L -c %d:%i /)" ]
}
roots() { # path -> 0 if root's and nobody else can change it
  local f m
  f=$(readlink -f "$1" 2>/dev/null) && [ -e "$f" ] || return 1
  while :; do
    m=$(stat -c '%u %a' "$f" 2>/dev/null) || return 1
    [ "${m%% *}" = 0 ] && [ $((0${m#* } & 022)) = 0 ] || return 1
    [ "$f" = / ] && return 0
    f=${f%/*}; f=${f:-/}
  done
}
ids_of() { awk '/^Uid:/ { u = $2 } /^Gid:/ { g = $2 } END { if (u != "") print u, g }' "/proc/$1/status" 2>/dev/null; }
ns_as() { # pid binary (as seen inside) -> nsenter options
  local u g
  read -r u g < <(ids_of "$1") && [ -n "$u" ] || return 1
  if on_host "$1"; then
    [ "$u" = 0 ] && ! roots "$2" && { u=65534; g=65534; }
    printf -- '-n -S %s -G %s' "$u" "$g"
  else
    [ "$u" = 0 ] && { u=65534; g=65534; }
    printf -- '-m -n -p -S %s -G %s' "$u" "$g"
  fi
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

nsx_why() { case "$1" in 122) echo memory ;; 123) echo frozen ;; 125) echo cgroup ;; *) return 1 ;; esac; }

# supervisord is asked by the host's own curl over its XML-RPC socket: a unix socket opened inside
# the daemon's root (by the rootio sock), an inet one inside its network namespace only. Nothing of the
# daemon's runs. The credentials go to curl on stdin, not on its command line.
curl -q --help all 2>/dev/null | grep -q -- --unix-socket && CURL_UNIX=1 || CURL_UNIX=0
# Files of a daemon as it sees them: inside its own root, never by the host's path walk through
# /proc/PID/root (an absolute symlink or ".." there leads to the host). The first 256 KB of each
# regular file, a pattern in the last component expanded. Without python3 only a daemon of the host
root_cat() { # pid path-or-pattern...
  local p=$1 g f
  shift
  if [ -n "$ROOTIO_PY" ]; then "$ROOTIO_PY" -I "$ROOTIO" cat "$p" 262144 "$@" 2>/dev/null; return; fi
  on_host "$p" || return 1
  for g in "$@"; do
    for f in $g; do [ -f "$f" ] && { head -c 262144 "$f" 2>/dev/null; echo; }; done
  done
}
sup_ini() { # pid conf -> "url user password" (tab separated) to try, and "norpc" if it has no socket at all
  local p=$1 conf=$2 here pat pats=()
  here=${conf%/*}; here=${here:-/}
  # not read (not there, not a regular file, or a container's without python3): said so
  root_cat "$p" "$conf" > "$TMPD/main" || { echo noconf; return 0; }
  # [include] files: a socket may be set in an included file
  read -r -a pats < <(awk '/^[ \t]*\[/ { s = $0; next } s ~ /^[ \t]*\[include\]/ && /^[ \t]*files[ \t]*[=:]/ { sub(/^[^=:]*[=:]/, ""); sub(/[ \t]+;.*$/, ""); print; exit }' \
                      "$TMPD/main" 2>/dev/null)
  {
    cat "$TMPD/main"
    for pat in ${pats[@]+"${pats[@]:0:5}"}; do
      case "$pat" in /*) ;; *) pat="$here/$pat" ;; esac
      root_cat "$p" "$pat"
    done
  } > "$TMPD/conf"
  tr '\0' '\n' < "/proc/$p/environ" > "$TMPD/env" 2>/dev/null
  awk -v here="$here" -v envf="$TMPD/env" '
    BEGIN { while ((getline l < envf) > 0) { i = index(l, "="); if (i) env["ENV_" substr(l, 1, i - 1)] = substr(l, i + 1) } }
    function val(s,   k) { sub(/^[ \t]+/, "", s); sub(/[ \t]+;.*$/, "", s); sub(/[ \t\r]+$/, "", s); gsub(/%\(here\)s/, here, s)
      while (match(s, /%\(ENV_[A-Za-z0-9_]+\)s/)) { k = substr(s, RSTART + 2, RLENGTH - 4); s = substr(s, 1, RSTART - 1) env[k] substr(s, RSTART + RLENGTH) }
      return s }
    /^[ \t]*[;#]/ { next }
    /^[ \t]*\[/ { sec = $0; gsub(/^[ \t]*\[|\][ \t\r]*$/, "", sec); has[sec] = 1; next }
    { i = index($0, "="); j = index($0, ":"); if (!i || (j && j < i)) i = j; if (!i) next
      k = tolower(substr($0, 1, i - 1)); gsub(/[ \t]/, "", k); v[sec "|" k] = val(substr($0, i + 1)) }
    END {
      if (v["supervisorctl|serverurl"] != "") print v["supervisorctl|serverurl"] "\t" v["supervisorctl|username"] "\t" v["supervisorctl|password"]
      if (v["unix_http_server|file"] != "") print "unix://" v["unix_http_server|file"] "\t" v["unix_http_server|username"] "\t" v["unix_http_server|password"]
      if (v["inet_http_server|port"] != "") { p = v["inet_http_server|port"]; sub(/.*:/, "", p)
        print "http://127.0.0.1:" p "\t" v["inet_http_server|username"] "\t" v["inet_http_server|password"] }
      # without [unix_http_server] and [inet_http_server] supervisord has no control socket at all
      # (docker-mailserver): nobody, supervisorctl included, can ask it
      if (!has["unix_http_server"] && !has["inet_http_server"] && !has["include"]) print "norpc" }' "$TMPD/conf"
}
sup_call() { # pid url user password body -> the reply in $TMPD/x; 0 - answered, 1 - refused (auth), 2 - no answer
  local p=$1 url=$2 user=$3 pw=$4 body=$5 auth="" code
  cq() { printf '%s' "$1" | sed 's/[\\"]/\\&/g'; }
  [ -n "$user" ] && auth="user = \"$(cq "$user"):$(cq "$pw")\""
  : > "$TMPD/x"
  case "$url" in
    unix://*)
      # the socket opened inside the daemon's root: through /proc/PID/root a symlink to an absolute
      # path reached a socket of the host, and the container's credentials went there
      [ "$CURL_UNIX" = 1 ] || return 2
      if [ -n "$ROOTIO_PY" ]; then
        set -- "$ROOTIO_PY" -I "$ROOTIO" sock "$p" "${url#unix://}" curl -q --unix-socket @SOCK@
      else
        on_host "$p" && [ -S "${url#unix://}" ] || return 2
        set -- curl -q --unix-socket "${url#unix://}"
      fi
      code=$(printf '%s\n' "$auth" | "$@" -s -m 5 -K - --noproxy '*' -o "$TMPD/x" -w '%{http_code}' \
             -H 'Content-Type: text/xml' --data-binary "$body" http://localhost/RPC2 2>/dev/null) ;;
    http://*)
      code=$(printf '%s\n' "$auth" | nsenter -t "$p" -n -- curl -q -s -m 5 -K - --noproxy '*' -o "$TMPD/x" -w '%{http_code}' \
             -H 'Content-Type: text/xml' --data-binary "$body" "${url%/}/RPC2" 2>/dev/null) ;;
    *) return 2 ;;
  esac
  [ "$code" = 401 ] && return 1
  [ "$code" = 200 ] || return 2
}
sup_here() { # pid conf -> 0 when the host itself asks this supervisord (sup_ask)
  # without python3 on the host a container's files and socket are not reached from the host
  # (root_cat, sup_call): its supervisord's own python asks it inside then (SUP_PY)
  { [ -n "$ROOTIO_PY" ] || on_host "$1"; } && { [ "$CURL_UNIX" = 1 ] || sup_ini "$1" "$2" | grep -q '^http://'; }
}
xq() { printf '%s' "$1" | sed 's/&/\&amp;/g; s/</\&lt;/g; s/>/\&gt;/g'; }
# a log line and an error of a program with its secrets hidden (mask), here and in the report
MASK_AWK='
# >>> secret mask: the same text in cron-, logerr-, queues- and workers-setup; the panel applies
# the same rules (app/secret_masks.py) to what older helpers sent. mask(s) is the line with the
# value of every secret replaced by ***, the name of its key or flag kept: user:pass@ of a URL,
# user:pass@tcp(host) of the MySQL driver for Go,
# token=, key=, sig= and the like in a query, Bearer and Basic, NAME_PASSWORD= NAME_SECRET=
# NAME_TOKEN= NAME_KEY= NAME_PASSPHRASE= (an env prefix, export, a config line, JSON), a password
# flag with its value apart, -p of the mysql and mongo clients and docker login, -a of redis-cli
# and its kin, -u user:pass of curl and wget, -b of curl, Cookie:, sshpass -p, zip -P, 7z -p,
# openssl pass:, smbclient -U u%pass, lftp -u u,pass, ldapsearch -w, htpasswd -b, vault login
# <token>, echo or printf <password> | sudo -S, sudo -S <<< <password>, response= of
# Authorization: Digest, Slack and Discord webhooks, AWS access keys, private keys, tokens of
# GitHub, GitLab, Slack, OpenAI, Stripe, Telegram and JWTs, and what the mask of older helpers
# left: "Authorization: *** <token>" and the rest of a quoted value. Matched on a lower-case
# copy (the same length under LC_ALL=C), without {n} and without ^ inside a group: mawk 1.3.3
# has neither. A line over 2000 bytes loses the word it was cut in (one word without a space -
# up to its last sign, no sign - all of it becomes ***); at most 300 bytes come out.
function mrep(c, mln,   r) { r = ""; while (mln-- > 0) r = r c; return r }
function minit(   q, w) { MI = 1; q = "\"[^\"]*\"?|\047[^\047]*\047?"
  MV = "(" q "|[^ \"\047]+)"; MVD = "(" q "|[^ \"\047-][^ \"\047]*)"; MB = "[ /\"\047=(;|&]"
  MCS = "(\"[^\"\\\\]*\"|\"[^\"\\\\]*([\\\\].[^\"\\\\]*)+(\"|[\\\\]?$)|\047[^\047]*\047|[^;|&\"\047])*([\"\047][^;|&]*)?"
  NT = 0; w = "[a-z0-9]"
  TR[++NT] = "[^a-z0-9_]gh[pousr]_" mrep(w, 20) w "*"; TK[NT] = "^[^a-z0-9_]gh[pousr]_"
  TR[++NT] = "[^a-z0-9_]github_pat_" mrep("[a-z0-9_]", 20) "[a-z0-9_]*"; TK[NT] = "^[^a-z0-9_]github_pat_"
  TR[++NT] = "[^a-z0-9_-]glpat-" mrep("[a-z0-9_-]", 20) "[a-z0-9_-]*"; TK[NT] = "^[^a-z0-9_-]glpat-"
  TR[++NT] = "[^a-z0-9_-]xox[abposr]-" mrep("[a-z0-9-]", 10) "[a-z0-9-]*"; TK[NT] = "^[^a-z0-9_-]xox[abposr]-"
  TR[++NT] = "[^a-z0-9_-]sk-" mrep("[a-z0-9_-]", 20) "[a-z0-9_-]*"; TK[NT] = "^[^a-z0-9_-]sk-"
  TR[++NT] = "[^a-z0-9_][rs]k_(live|test)_" mrep(w, 16) w "*"; TK[NT] = "^[^a-z0-9_][rs]k_(live|test)_"
  TR[++NT] = "kvx_" mrep("[a-z0-9_-]", 16) "[a-z0-9_-]*"; TK[NT] = "^kvx_"
  TR[++NT] = "[^0-9]" mrep("[0-9]", 6) "[0-9]*:" mrep("[a-z0-9_-]", 30) "[a-z0-9_-]*"; TK[NT] = "^[^0-9][0-9]*:"
  TR[++NT] = "[^a-z0-9_-]eyj[a-z0-9_-]+[.]eyj[a-z0-9_-]+[.][a-z0-9_-]+"; TK[NT] = "^[^a-z0-9_-]eyj"
  MAK = "(AKIA|ASIA)" mrep("[0-9A-Z]", 16)
  MPK = "-----begin [a-z ]*private key-----[^*-]+(-----end [a-z ]*private key-----)?"
  w = "(token|key|secret|password|passwd|pass|passphrase|pwd|auth|signature|sig|credential|credentials)"
  MQ = "[?&][a-z0-9_.%-]*" w "=[^&# \"\047]+"; MQK = "^[?&][a-z0-9_.%-]*" w "="
  w = "(pass|passwd|password|passphrase|pwd|secret|token|apikey|api-key|access-key|secret-key|private-key|auth|credential|credentials)"
  MF = " --?[a-z0-9-]*" w " +" MVD; MFK = "^ --?[a-z0-9-]*" w " +"
  MFX = "^ --?no-|^ --?(ask|skip)-|^ --?[a-z0-9-]*bypass |key +[\"\047]?[~.]| +[\"\047]?(/|(env|file|fd):|pass:[*])"
  # key = value: the word ends the key or is followed by its parts (DB_PASSWORD, password_hash,
  # "secret_key"); key alone or NAME_KEY and auth only with =
  MKE = "[\\\\]?[\"\047]?[a-z0-9_.-]+[\\\\]?[\"\047]?[ ]*$"
  MKWD = "(pass|passwd|password|passwords|passphrase|pwd|secret|secrets|token|apikey|api[_-]key|key|credential|credentials|authorization|auth|dsn)[0-9]*([_.-][a-z0-9_.-]*)?$"
  MKP = "^[ ]*((bearer|basic|token|digest) +)?"
  MKV = "^([\\\\]?\"[^\"]*\"?|[\\\\]?\047[^\047]*\047?|[^ \"\047,;&]+)"
  MKW = "(pass|passwd|password|passwords|passphrase|pwd|secret|secrets|token|apikey|api[_-]key|secret[_-]?key|access[_-]?key|private[_-]?key|credential|credentials|authorization|dsn)[0-9]*([_.-][a-z0-9_.-]*)?$"
  MKX = "^(file|path|dir|type|name|count|len|length|min|max|ttl|timeout|expires|expiry|expiration|url|uri|endpoint|header|stdin|env|mode|policy|limit|size|hint|prompt|reset|required|enabled|changed|version|format|id|ids|field|column|pattern|rotation|age)$"
  MQT = "^[\\\\]?[\"\047]"; MQS = "[\\\\\"\047)}]"; MKN = "^(yes|no|on|off|true|false|null|none|nil|loaded)$" }
# every match of r in s (in the lower-case copy when lc): its start that k matches stays, the
# rest becomes *** followed by t; a match that x matches stays as it is
function msub(s, r, k, t, lc, x,   o, st, ln, m, l) { o = ""
  while (match(lc ? tolower(s) : s, r)) { st = RSTART; ln = RLENGTH; m = substr(s, st, ln); l = lc ? tolower(m) : m
    o = o substr(s, 1, st - 1); s = substr(s, st + ln)
    if (x != "" && l ~ x) { o = o m; continue }
    o = o (match(l, k) ? substr(m, 1, RLENGTH) : "") "***" t }
  return o s }
# msub inside each command of program p (up to ; | &), case as written
function mseg(s, p, r, k, x, t,   o, st, ln) { o = ""
  while (match(tolower(s), p)) { st = RSTART; ln = RLENGTH
    o = o substr(s, 1, st - 1) msub(substr(s, st, ln), r, k, t, 0, x); s = substr(s, st + ln) }
  return o s }
# Bearer and Basic: a token of eight characters or more with a digit, + / = or two capitals, not
# followed by a letter or a digit ("Bearer expires_in=3600" is a key); "basic authentication" stays
function mbear(s,   o, st, ln, m, v, c, h) { o = ""
  while (match(tolower(s), "(bearer|basic) +[a-z0-9._~+/-]+=*")) { st = RSTART; ln = RLENGTH; m = substr(s, st, ln)
    o = o substr(s, 1, st - 1); s = substr(s, st + ln)
    match(m, / +/); h = RSTART + RLENGTH - 1; v = substr(m, h + 1); c = v
    o = o ((length(v) >= 8 && substr(s, 1, 1) !~ /[A-Za-z0-9]/ && (v ~ /[0-9+\/=]/ || gsub(/[A-Z]/, "", c) >= 2)) ? substr(m, 1, h) "***" : m) }
  return o s }
# what may be left of a secret after the one word taken for its value (the mask of older helpers
# took one word too): the rest of a quoted value when the quotes of the line do not pair
# (password: *** two" -> password: ***"), or the next word after an Authorization header (all of
# it is the credential: "Bearer" went for the value), after "token:" and after other auth keys a
# word that looks like a token (after other keys the next word is the command, pg_dump after the
# password), and after "key =***" the quoted value that followed "=>" (the old mask took ">" for
# it). The new text for after ***, MTL - how much of r it replaces (0 - nothing to do)
function mtail(o, r, h, k, sp,   a, c, w, mln, q, t) { a = substr(r, h + 4); MTL = 0
  if (sp == "=" && !h && substr(o, length(o) - 1, 1) == " " && match(a, /^ +("[^"]*"|\047[^\047]*\047)/)) {
    MTL = RLENGTH; return "" }
  for (q = 1; q <= 2; q++) { c = q == 1 ? "\"" : "\047"
    if (match(a, "^ [^" c "]+" c) && RLENGTH <= 200) { mln = RLENGTH; w = o r
      if (gsub(c, "", w) % 2) { MTL = mln; return c } } }
  t = sp == ":" && k ~ /token$/
  if ((k !~ /auth/ && !t) || !match(a, /^ +[A-Za-z0-9][A-Za-z0-9_.~+\/-]*=*/)) return ""
  mln = RLENGTH; w = substr(a, 1, mln); sub(/^ +/, "", w); c = substr(a, mln + 1, 1)
  if (c != "" && c !~ /[ "\047,;]/) return ""
  q = w; sub(/=+$/, "", q); c = w
  # a path (bin/x-2024.sh) is not a token: with / only base64 that has + or = at its end
  if (k !~ /authorization$/ && (length(q) < 8 || (!t && w ~ /\// && w !~ /[+]|=$/) ||
      !(length(q) >= 20 || w ~ /[0-9+=]/ || gsub(/[A-Z]/, "", c) >= 2))) return ""
  MTL = mln; return substr(a, 1, mln - length(w)) "***" }
# key = value: a separator, the word right before it (a quote and spaces between allowed, the last
# 70 characters looked at) and the value after it. One regex over the whole line took mawk seconds
# on a long word: it backtracks
function mkv(s,   o, p, sp, b, mln, k, g, r, lr, h, v, q, t, w, c) { o = ""
  while (match(s, /=>|[=:]/)) { p = RSTART; sp = substr(s, p, RLENGTH)
    b = substr(s, 1, p - 1); mln = length(b); b = substr(b, mln > 70 ? mln - 69 : 1)
    o = o substr(s, 1, p - 1) sp; r = substr(s, p + length(sp)); s = r
    if (!match(tolower(b), MKE)) continue
    k = tolower(substr(b, RSTART)); gsub(/[^a-z0-9_.-]/, "", k); sub(/^-+/, "", k); mln = split(k, g, /[_.-]/)
    # "auth: x" - only a value that looks like a token (auth: failed, auth: none stay)
    w = sp == ":" && k ~ /auth$/ && k !~ MKW
    if (k !~ MKWD || g[mln] ~ MKX || k == "pwd" || (k == "pass" && sp == ":") ||
        (!w && k !~ MKW && (sp == ":" || (k != "key" && k !~ /[_.-]key$/ && k !~ /auth$/)))) continue
    lr = tolower(r); match(lr, MKP); h = RLENGTH
    if (!match(substr(lr, h + 1), MKV)) { match(lr, /^ */); h = RLENGTH; if (!match(substr(lr, h + 1), MKV)) continue }
    v = substr(r, h + 1, RLENGTH)
    # Digest: the value is its parameters (username=, realm=), mdig() hid response=
    if (substr(lr, 1, h) ~ /^ *digest/ && v ~ /=/) continue
    if (w && v != "***") { q = v; sub(/=+$/, "", q); c = v
      if (length(q) < 8 || v ~ /[*]/ || (v ~ /\// && v !~ /[+]|=$/) || !(length(q) >= 20 || v ~ /[0-9+=]/ || gsub(/[A-Z]/, "", c) >= 2)) continue }
    if (v != "***") {
      # "using password: NO" of MySQL says no password was given; ***... is masked already
      q = tolower(v); gsub(MQS, "", q); if (q ~ MKN || substr(q, 1, 3) == "***") continue
      q = match(v, MQT) ? substr(v, 1, RLENGTH) : ""
      if (q != "") { o = o substr(r, 1, h) q "***" ((length(v) > length(q) && substr(v, length(v) - length(q) + 1) == q) ? q : "")
        s = substr(r, h + length(v) + 1); continue }
      r = substr(r, 1, h) "***" substr(r, h + length(v) + 1) }
    # a word for the value, masked now or before: what may be left of the secret after it
    MTL = 0; t = substr(r, 1, h) ~ /^ *$/ ? mtail(o, r, h, k, sp) : ""
    o = o substr(r, 1, h) "***" t; s = substr(r, h + 4 + MTL) }
  return o s }
# vault login <token>: the first word after the flags that is not key=value
function mvault(s,   o, m, sp, i) { o = ""
  while (match(s, "(^|" MB ")vault +login( +-[^ ]+)* +[^- =\"\047][^ =\"\047]*( |$)")) {
    m = substr(s, RSTART, RLENGTH); o = o substr(s, 1, RSTART - 1); s = substr(s, RSTART + RLENGTH)
    sp = sub(/ $/, "", m); for (i = length(m); substr(m, i, 1) != " "; i--);
    o = o substr(m, 1, i) "***" (sp ? " " : "") }
  return o s }
# echo <...> | sudo -S and printf <...> | sudo -S: all echo or printf prints (after the flags of
# echo), a | inside quotes too (a line without sudo -S is let be, one without quotes is looked at
# by the same regex without quotes: faster in mawk); sudo -S ... <<< <password>: the here-string,
# mhere (the rest of the line is looked at again)
function msudo(s,   o, m, h, v, f, q) { o = ""; f = "sudo +(-[A-Za-z]+ +([a-z_][a-z0-9_-]* +)?)*(-[A-Za-z]*[S][A-Za-z]*|--stdin)"
  q = "(\"[^\"]*\"|\047[^\047]*\047|[^|;&\"\047])*(\"[^\"]*\"|\047[^\047]*\047|[^|;&\"\047 ])"
  if (s !~ f) return mhere(s); if (s !~ /["\047]/) q = "[^|;&]*[^|;& ]"
  while (match(s, "(^|" MB ")(echo +(-[neE]+ +)*|printf +)" q " *[|] *" f "( |$)")) {
    m = substr(s, RSTART, RLENGTH); o = o substr(s, 1, RSTART - 1); s = substr(s, RSTART + RLENGTH)
    match(m, "(echo +(-[neE]+ +)*|printf +)"); h = RSTART + RLENGTH - 1
    if (!match(substr(m, h + 1), "^" q)) { v = substr(m, 1, h); sub(/-[neE]+ +$/, "", v); h = length(v); match(substr(m, h + 1), "^" q) }
    o = o substr(m, 1, h) "***"; s = substr(m, h + RLENGTH + 1) s }
  return mhere(o s) }
# the here-string after <<< in a command of sudo with -S or --stdin (in the same command: after the
# last | ; &), all of it up to ; | & or the end (a | inside quotes too); looked at piece by piece: a
# regex over the whole of it is slow in mawk
function mhere(s,   o, p, b, a, g, h, sp, v, w) { o = ""
  while ((p = index(s, "<<<")) > 0) {
    b = substr(s, 1, p - 1); a = substr(s, p + 3); g = " " b; h = 0
    if (match(g, /[|;&][^|;&]*$/)) g = " " substr(g, RSTART + 1)
    if (match(g, MB "sudo ")) h = match(substr(g, RSTART + RLENGTH - 1) " ", / (-[A-Za-z]*[S][A-Za-z]*|--stdin) /)
    sp = match(a, /^ +/) ? RLENGTH : 0; v = substr(a, sp + 1); w = ""
    if (h && match(v, "^(\"[^\"]*\"|\047[^\047]*\047|[^|;&\"\047])*(\"[^\"]*|\047[^\047]*)?")) { w = substr(v, 1, RLENGTH); sub(/ +$/, "", w) }
    if (w != "") { o = o b "<<<" substr(a, 1, sp) "***"; s = substr(v, length(w) + 1) }
    else { o = o b "<<<"; s = a } }
  return o s }
# response= of an Authorization: Digest header: the hash that checks a password; a response=
# elsewhere in a log is not it
function mdig(s,   o) { o = ""
  while (match(tolower(s), "authorization[\"\047]? *[:=] *[\"\047]?digest ")) {
    o = o substr(s, 1, RSTART + RLENGTH - 1); s = substr(s, RSTART + RLENGTH)
    if (!match(tolower(s), "^[^|;&]*[ ,]response *= *")) continue
    o = o substr(s, 1, RLENGTH); s = substr(s, RLENGTH + 1)
    if (match(s, "^\"[^\"]*\"")) { o = o "\"***\""; s = substr(s, RLENGTH + 1) }
    else if (substr(s, 1, 1) == "\"") { o = o "\"***"; s = "" }
    else if (match(s, "^[^ ,\"\047]+")) { o = o "***"; s = substr(s, RLENGTH + 1) } }
  return o s }
# user:password@tcp(db:3306)/app, the address of the MySQL driver for Go, has no ://. The password goes
# from the first : of the word up to "@tcp(": it may have an @, a : and a / of its own
function mdsn(s,   o, b, m, w, i, c) { o = ""
  while (match(tolower(s), /@(tcp|udp|unix)[46]?[(]/)) { b = substr(s, 1, RSTART - 1); m = substr(s, RSTART, RLENGTH); s = substr(s, RSTART + RLENGTH)
    for (i = length(b); i > 0 && substr(b, i, 1) !~ /[ "\047]/; i--);
    w = substr(b, i + 1); c = index(w, ":")
    if (c && c < length(w) && w !~ /:[*][*][*]$/) b = substr(b, 1, i + c) "***"
    o = o b m }
  return o s }
# what the mask of older helpers left of a quoted value after a flag: the rest of the word up to
# the quote when the quotes of the line do not pair (mysql -p*** 2x" db -> mysql -p***" db)
function mqt(s,   q, c, w, mln) {
  for (q = 1; q <= 2; q++) { c = q == 1 ? "\"" : "\047"; w = s
    if (gsub(c, "", w) % 2 && match(s, "[*][*][*] [^ " c "]+" c "([ ,;)]|$)")) {
      mln = RLENGTH - (substr(s, RSTART + RLENGTH - 1, 1) != c)
      s = substr(s, 1, RSTART + 2) c substr(s, RSTART + mln) } }
  return s }
function mask(s,   i, mln) { if (!MI) minit()
  mln = length(s) > 2000; s = substr(s, 1, 2001); gsub(/[[:cntrl:]]/, " ", s)
  if (mln) { for (i = 2001; i > 0 && substr(s, i, 1) != " "; i--);
    if (!i) for (i = 2001; i > 0 && substr(s, i, 1) ~ /[A-Za-z0-9]/; i--);
    s = i ? substr(s, 1, i) : "***" }
  s = " " s
  s = msub(s, MPK, "^-----begin [a-z ]*private key-----", "", 1, "")
  s = msub(s, "://[^/ :@\"\047]*:[^/ ,]+@", "^://[^/ :@\"\047]*:", "@", 1, "")
  s = mdsn(s)
  s = msub(s, MQ, MQK, "", 1, "")
  s = msub(s, "hooks[.]slack[.]com/(services|workflows|triggers)/[^ \"\047?#]+", "^hooks[.]slack[.]com/[a-z]+/", "", 1, "")
  s = msub(s, "discord(app)?[.]com/api/webhooks/[^ \"\047?#]+", "^discord(app)?[.]com/api/webhooks/", "", 1, "")
  s = msub(s, "[^a-z0-9_-](set-)?cookie *: *[^ \"\047=;]+=[^\"\047]*", "^[^a-z0-9_-](set-)?cookie *: *", "", 1, "")
  s = msub(s, " (-h|--header)( +|=)?[\\\\]?[\"\047]?(set-)?cookie *: *[^ \"\047][^\"\047]*", "^ (-h|--header)( +|=)?[\\\\]?[\"\047]?(set-)?cookie *: *", "", 1, "")
  s = msub(s, " (-b|--cookie)( +|=)[*][*][*](; *[^ ;=\"\047]+=[^ ;\"\047]*)*; *[^ ;=\"\047]+=[^ ;\"\047]+;? *[\"\047]", "^ (-b|--cookie)( +|=)", "", 0, "")
  s = mbear(s)
  for (i = 1; i <= NT; i++) s = msub(s, TR[i], TK[i], "", 1, "")
  s = msub(s, MAK, "^(AKIA|ASIA)", "", 0, "")
  s = mseg(s, MB "(mysql[a-z_-]*|mariadb[a-z_-]*|mydumper|myloader) [^;|&]*", " -p" MV, "^ -p", "^ -port")
  s = mseg(s, MB "(redis|valkey|keydb)-cli [^;|&]*", " -a +" MVD, "^ -a +", "")
  s = mseg(s, MB "(curl|wget) " MCS, " (-u|-U|--user|--proxy-user)( +|=)?[\"\047]?[^ :\"\047]*:[^ \"\047]+", "^ (-u|-U|--user|--proxy-user)( +|=)?[\"\047]?[^ :\"\047]*:", "")
  s = mseg(s, MB "curl " MCS, " (-b|--cookie)( +|=)" MVD, "^ (-b|--cookie)( +|=)", "^ (-b|--cookie)( +|=)[^=]*$")
  s = mseg(s, MB "(mongo[a-z]*|(docker|podman|nerdctl|buildah) +login) [^;|&]*", " -p +" MVD, "^ -p +", "")
  s = mseg(s, MB "(zip|unzip|zipcloak) [^;|&]*", " -P +" MVD, "^ -P +", "")
  s = mseg(s, MB "7z[ar]? [^;|&]*", " -p" MV, "^ -p", "")
  s = mseg(s, MB "openssl [^;|&]*", " -pass(in|out)? +\"pass:[^\"]*\"", "^ -pass(in|out)? +\"pass:", "", "\"")
  s = mseg(s, MB "openssl [^;|&]*", " -pass(in|out)? +\047pass:[^\047]*\047", "^ -pass(in|out)? +\047pass:", "", "\047")
  s = mseg(s, MB "openssl [^;|&]*", " -pass(in|out)? +[\"\047]?pass:" MV, "^ -pass(in|out)? +[\"\047]?pass:", "")
  s = mseg(s, MB "openssl [^;|&]*", " -[kK] +" MVD, "^ -[kK] +", "^ -[kK] +[\"\047]?(env|file|fd):")
  s = mseg(s, MB "(smbclient|rpcclient|smbcacls|smbget) [^;|&]*", " (-U|--user)( +|=)[\"\047]?[^ %\"\047]*%[^ \"\047]+", "^ (-U|--user)( +|=)[\"\047]?[^ %\"\047]*%", "")
  s = mseg(s, MB "lftp [^;|&]*", " -u +[\"\047]?[^ ,\"\047]*,[^ \"\047]+", "^ -u +[\"\047]?[^ ,\"\047]*,", "")
  s = mseg(s, MB "ldap[a-z]* [^;|&]*", " -w *" MVD, "^ -w *", "")
  s = mseg(s, MB "htpasswd [^;|&]*", " -[a-mo-zA-Z]*b[a-mo-zA-Z]* +[^ ]+ +[^ ]+ +" MV, "^ -[a-mo-zA-Z]*b[a-mo-zA-Z]* +[^ ]+ +[^ ]+ +", "")
  s = mseg(s, MB "htpasswd [^;|&]*", " -[a-zA-Z]*(n[a-zA-Z]*b|b[a-zA-Z]*n)[a-zA-Z]* +[^ ]+ +" MV, "^ -[a-zA-Z]*(n[a-zA-Z]*b|b[a-zA-Z]*n)[a-zA-Z]* +[^ ]+ +", "")
  s = msub(s, MB "sshpass +-p *" MV, "^" MB "sshpass +-p *", "", 0, "")
  s = msudo(mvault(s))
  s = msub(s, MF, MFK, "", 1, MFX)
  s = mqt(mkv(mdig(s)))
  gsub(/^ +| +$/, "", s); return substr(s, 1, 300) }
# <<< secret mask
'
# XML-RPC replies, read tag by tag; values unescaped, a log line with secrets hidden
SUP_AWK=$MASK_AWK'
function un(s) { gsub(/&lt;/, "<", s); gsub(/&gt;/, ">", s); gsub(/&quot;/, "\"", s); gsub(/&apos;/, "\047", s); gsub(/&amp;/, "\\&", s); return s }
function cl(s) { gsub(/[\t\r\n]+/, " ", s); return s }
BEGIN { RS = "<" }
{ i = index($0, ">"); t = substr($0, 1, i - 1); x = substr($0, i + 1) }
t == "fault" { fault = 1 }
'
# getAllProcessInfo -> "P name state start now pid exit desc" and OK
SUP_ROWS=$SUP_AWK'
t == "struct" { split("", m) }
t == "name" { k = x }
t == "value" { vv = x }
t ~ /^(string|int|i4|i8|boolean|double)$/ { vv = x }
t == "/member" { m[k] = un(vv) }
t == "/struct" && ("statename" in m) { n++
  print "P\t" cl(m["group"] == m["name"] ? m["name"] : m["group"] ":" m["name"]) "\t" cl(m["statename"]) "\t" cl(m["start"]) "\t" cl(m["now"]) \
    "\t" cl(m["pid"]) "\t" cl(m["exitstatus"]) "\t" cl(substr(m["spawnerr"], 1, 2000)) }
END { if (!fault) print "OK" }'
# tailProcess*Log -> its last line that is not empty
SUP_TAIL=$SUP_AWK'
t == "string" && !got { s = x; got = 1 }
END { if (fault || !got) exit; s = un(s); gsub(sprintf("%c", 27) "\\[[0-9;?]*[A-Za-z]", "", s)
  n = split(s, L, "\n"); for (j = n; j >= 1; j--) { y = L[j]; gsub(/^[ \t\r]+|[ \t\r]+$/, "", y); if (y != "") break }
  if (y != "") print mask(y) }'
SUP_ALL='<?xml version="1.0"?><methodCall><methodName>supervisor.getAllProcessInfo</methodName><params></params></methodCall>'
uint() { # untrusted XML-RPC integer -> canonical decimal that is safe in bash arithmetic
  local v=${1:-}
  case "$v" in ''|*[!0-9]*|???????????????????*) printf 0 ;; *) printf '%s' "$((10#$v))" ;; esac
}
uint_or_empty() { [ -n "${1:-}" ] && uint "$1"; }
sup_ask() { # pid conf -> rows like SUP_PY prints, from the host
  local p=$1 conf=$2 url user pw r why=down norpc="" ok="" tag full st start now pid ex desc line m t0=$SECONDS nlog=0
  while IFS=$'\t' read -r url user pw; do
    [ "$url" = noconf ] && { why=noconf; continue; }
    [ "$url" = norpc ] && { norpc=1; continue; }
    sup_call "$p" "$url" "$user" "$pw" "$SUP_ALL"; r=$?
    [ $r = 1 ] && why=auth
    [ $r = 0 ] && awk "$SUP_ROWS" "$TMPD/x" > "$TMPD/sup" 2>/dev/null && grep -qx OK "$TMPD/sup" && { ok=1; break; }
  done < <(sup_ini "$p" "$conf")
  if [ -z "$ok" ]; then
    [ -n "$norpc" ] && [ "$why" = down ] && why=norpc
    printf 'E\t%s\n' "$why"; return
  fi
  while IFS=$'\t' read -r tag full st start now pid ex desc; do
    [ "$tag" = P ] || continue
    start=$(uint "$start"); now=$(uint "$now"); pid=$(uint "$pid"); ex=$(uint_or_empty "$ex")
    line=""
    case "$st" in FATAL|BACKOFF|EXITED|UNKNOWN) m=1 ;; *) m=$(( ${now:-0} - ${start:-0} < 900 )) ;; esac
    # the last line of its log, the time of one daemon and 30 programs at most
    if [ "$m" = 1 ] && [ $nlog -lt 30 ] && [ $((SECONDS - t0)) -lt "$TO" ]; then
      nlog=$((nlog + 1))
      for t in tailProcessStderrLog tailProcessStdoutLog; do
        sup_call "$p" "$url" "$user" "$pw" "<?xml version=\"1.0\"?><methodCall><methodName>supervisor.$t</methodName><params><param><value><string>$(xq "$full")</string></value></param><param><value><int>0</int></value></param><param><value><int>4000</int></value></param></params></methodCall>" || continue
        line=$(awk "$SUP_TAIL" "$TMPD/x" 2>/dev/null)
        [ -n "$line" ] && break
      done
    fi
    printf 'P\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$full" "$st" "$start" "$now" "$pid" "$ex" "$desc" "$line"
  done < "$TMPD/sup"
  echo OK
}

# supervisord: its python, its config; prints "P name state start now pid exit desc log" or "E why".
# Only where the curl of the host cannot reach a unix socket (curl before 7.40), or a container's
# where the host has no python3 for rootio; run as ns_as says
SUP_PY='
import sys, re, os
try:
    with open("/proc/self/oom_score_adj", "w") as f:
        f.write("1000")
except Exception:
    pass
try:
    import xmlrpc.client as xc
except ImportError:
    import xmlrpclib as xc
try:
    from configparser import RawConfigParser
except ImportError:
    from ConfigParser import RawConfigParser
from supervisor.xmlrpc import SupervisorTransport
conf = sys.argv[1]
here = os.path.dirname(os.path.abspath(conf))
cands = []
try:
    from supervisor.options import ClientOptions
    o = ClientOptions()
    o.realize(args=["-c", conf], doc="")
    cands.append((o.serverurl, o.username, o.password))
except BaseException:
    pass
norpc = False
try:
    c = RawConfigParser()
    c.read(conf)
    # without [unix_http_server] and [inet_http_server] supervisord has no control socket at all
    # (docker-mailserver): nobody, supervisorctl included, can ask it
    norpc = not (c.has_section("unix_http_server") or c.has_section("inet_http_server") or c.has_section("include"))
    def g(sec, k):
        return c.get(sec, k).replace("%(here)s", here) if c.has_option(sec, k) else None
    if g("unix_http_server", "file"):
        cands.append(("unix://" + g("unix_http_server", "file"), g("unix_http_server", "username"), g("unix_http_server", "password")))
    if g("inet_http_server", "port"):
        cands.append(("http://127.0.0.1:" + g("inet_http_server", "port").split(":")[-1], g("inet_http_server", "username"), g("inet_http_server", "password")))
except BaseException:
    pass
info, srv, why = None, None, "down"
for url, user, pw in cands:
    if not url:
        continue
    try:
        srv = xc.ServerProxy("http://127.0.0.1", transport=SupervisorTransport(user, pw, url))
        info = srv.supervisor.getAllProcessInfo()
        break
    except xc.ProtocolError as e:
        why = "auth" if e.errcode == 401 else why
    except BaseException:
        pass
if info is None:
    print("E\t" + ("norpc" if norpc and why == "down" else why))
    sys.exit(0)
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
def clean(v):
    return re.sub(r"[\t\r\n]+", " ", str(v if v is not None else ""))
for p in info:
    full = p["name"] if p["group"] == p["name"] else p["group"] + ":" + p["name"]
    st = p["statename"]
    line = ""
    if st in ("FATAL", "BACKOFF", "EXITED", "UNKNOWN") or p["now"] - p["start"] < 900:
        for fn in (srv.supervisor.tailProcessStderrLog, srv.supervisor.tailProcessStdoutLog):
            try:
                data = fn(full, 0, 4000)[0]
            except BaseException:
                continue
            ls = [x.strip() for x in ANSI.sub("", data).splitlines() if x.strip()]
            if ls:
                line = ls[-1][:2000]
                break
    print("\t".join(clean(x) for x in ("P", full, st, p["start"], p["now"], p["pid"], p["exitstatus"],
                                        (p.get("spawnerr") or "")[:2000], line)))
print("OK")
'
sup_conf() { # pid -> its config file as seen inside its root
  local p=$1 c cwd
  c=$(tr '\0' '\n' < "/proc/$p/cmdline" 2>/dev/null | awk 'n { print; exit } $0 == "-c" || $0 == "--configuration" { n = 1; next }
       /^--configuration=/ { sub(/^--configuration=/, ""); print; exit } /^-c./ { print substr($0, 3); exit }')
  if [ -n "$c" ]; then
    case "$c" in /*) ;; *) cwd=$(readlink "/proc/$p/cwd" 2>/dev/null); c="${cwd%/}/$c" ;; esac
    printf '%s' "$c"; return
  fi
  for c in /etc/supervisor/supervisord.conf /etc/supervisord.conf /usr/local/etc/supervisord.conf /etc/supervisor.conf; do
    in_root "$p" "$c" && { printf '%s' "$c"; return; }
  done
}

# pm2: the axon client inside pm2 itself, by the daemon's node; prints the same rows or "E why"
PM2_JS='
const fs = require("fs"), path = require("path");
try { fs.writeFileSync("/proc/self/oom_score_adj", "1000") } catch (e) {}
const home = process.argv[1], dirs = process.argv.slice(2);
let axon, rpc;
// pm2 7 keeps its axon client inside the package (modules/), pm2 5 among its dependencies
for (const d of dirs) {
  for (const [a, r] of [[d + "/modules/pm2-axon", d + "/modules/pm2-axon-rpc"], ["pm2-axon", "pm2-axon-rpc"]]) {
    try {
      axon = require(a[0] === "/" ? a : require.resolve(a, { paths: [d] }));
      rpc = require(r[0] === "/" ? r : require.resolve(r, { paths: [d] }));
      break;
    } catch (e) { axon = rpc = undefined }
  }
  if (axon) break;
}
if (!axon) { console.log("E\tnolib"); process.exit(0) }
const clean = (v) => String(v === undefined || v === null ? "" : v).replace(/[\t\r\n]+/g, " ");
const tail = (f) => {
  try {
    const st = fs.statSync(f), n = Math.min(st.size, 4000), b = Buffer.alloc(n), fd = fs.openSync(f, "r");
    fs.readSync(fd, b, 0, n, st.size - n); fs.closeSync(fd);
    const ls = b.toString().replace(/\x1b\[[0-9;?]*[A-Za-z]/g, "").split("\n").map((x) => x.trim()).filter(Boolean);
    return ls.length ? ls[ls.length - 1].slice(0, 2000) : "";
  } catch (e) { return "" }
};
const down = () => { console.log("E\tdown"); process.exit(0) };
setTimeout(down, 8000);
process.on("uncaughtException", down);
const req = axon.socket("req"), cl = new rpc.Client(req);
req.on("error", () => {});
req.connect(path.join(home, "rpc.sock"));
cl.call("getMonitorData", {}, (err, list) => {
  if (err || !Array.isArray(list)) { console.log("E\tdown"); process.exit(0) }
  const now = Math.floor(Date.now() / 1000), many = {};
  for (const p of list) { const n = (p.pm2_env || {}).name || p.name; many[n] = (many[n] || 0) + 1 }
  for (const p of list) {
    const e = p.pm2_env || {}, name = e.name || p.name, start = Math.floor((e.pm_uptime || 0) / 1000);
    let line = "";
    if (e.status !== "online" || now - start < 900) line = tail(e.pm_err_log_path || "") || tail(e.pm_out_log_path || "");
    console.log(["P", many[name] > 1 ? name + ":" + p.pm_id : name, e.status, start, now, p.pid || 0,
      e.exit_code === undefined ? "" : e.exit_code, "", line].map(clean).join("\t"));
  }
  console.log("OK");
  process.exit(0);
});
'
pm2_home() { # pid -> PM2_HOME
  local p=$1 h
  h=$(tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null | sed -n 's/^PM2 v[0-9.]*: God Daemon (\(.*\)).*/\1/p')
  [ -n "$h" ] && { printf '%s' "$h"; return; }
  h=$(tr '\0' '\n' < "/proc/$p/environ" 2>/dev/null | sed -n 's/^PM2_HOME=//p' | head -1)
  [ -n "$h" ] && { printf '%s' "$h"; return; }
  h=$(tr '\0' '\n' < "/proc/$p/environ" 2>/dev/null | sed -n 's/^HOME=//p' | head -1)
  printf '%s/.pm2' "${h:-/root}"
}
pm2_dirs() { # pid home -> directories where the pm2 package may be, as seen inside its root
  local p=$1 home=$2 exe d a
  exe=$(readlink "/proc/$p/exe" 2>/dev/null)
  for a in $(tr '\0' '\n' < "/proc/$p/cmdline" 2>/dev/null | grep pm2 | grep '^/'); do
    d=$(readlink -f "/proc/$p/root$a" 2>/dev/null) && d=${d#/proc/$p/root} && printf '%s\n' "${d%/pm2/*}/pm2"
  done
  for d in "${exe%/bin/*}/lib/node_modules/pm2" /usr/lib/node_modules/pm2 /usr/local/lib/node_modules/pm2 \
           "${home%/.pm2}/.npm-global/lib/node_modules/pm2" /app/node_modules/pm2 /opt/app/node_modules/pm2 \
           /usr/src/app/node_modules/pm2; do
    in_root "$p" "$d" && printf '%s\n' "$d"
  done
  for d in "/proc/$p/root${home%/.pm2}"/.nvm/versions/node/*/lib/node_modules/pm2; do
    [ -d "$d" ] && printf '%s\n' "${d#/proc/$p/root}"
  done
}

: > "$TMPD/rows"
: > "$TMPD/skip"
while IFS=$'\t' read -r P KIND; do
  [ -r "/proc/$P/cmdline" ] || continue
  W=$(where_of "$P")
  exe=$(readlink "/proc/$P/exe" 2>/dev/null) || continue
  if [ "$KIND" = supervisor ]; then
    conf=$(sup_conf "$P")
    [ -n "$conf" ] || { printf '%s\t%s\tnoconf\n' "$W" "$KIND" >> "$TMPD/skip"; continue; }
    ID="$W|supervisor|${conf//[[:cntrl:]\\]/_}"
    : > "$TMPD/out"
    if sup_here "$P" "$conf"; then
      sup_ask "$P" "$conf" > "$TMPD/out" 2>/dev/null
    else
      # the interpreter from the command line: a supervisor installed in a virtualenv imports only
      # there, and /proc/PID/exe points past the venv to the system python
      py=$(tr '\0' '\n' < "/proc/$P/cmdline" 2>/dev/null | head -1)
      case "${py##*/}" in python*) ;; *) py=$exe ;; esac
      id=$(cid_of "$P")
      # a docker container's own python by docker exec, confined like the container itself and as
      # the daemon's user (its socket is often its root's only), as for pm2; elsewhere as ns_as
      # says, and in its cgroup (nsx)
      if [ -n "$id" ] && [ -n "${DNAME[$id]:-}" ] && ! on_host "$P" && r=$(dx_why "$id" "$P"); then
        printf 'E\t%s\n' "$r" > "$TMPD/out"
      elif [ -n "$id" ] && [ -n "${DNAME[$id]:-}" ] && ! on_host "$P"; then
        timeout -k 5 "$TO" docker exec -u "$(ids_of "$P" | tr ' ' :)" "$id" "$py" -E -s -c "$SUP_PY" "$conf" \
          < /dev/null > "$TMPD/out" 2>/dev/null
      elif o=$(ns_as "$P" "$py"); then
        rc=0
        nsx "$P" "$TO" "$o" "$py" -E -s -c "$SUP_PY" "$conf" < /dev/null > "$TMPD/out" 2>/dev/null || rc=$?
        if [ -n "$(nsx_why $rc)" ]; then
          printf 'E\t%s\n' "$(nsx_why $rc)" > "$TMPD/out"
        elif [ -z "$ROOTIO_PY" ] && ! on_host "$P" && [ "$(ids_of "$P" | cut -d' ' -f1)" = 0 ] \
             && ! grep -q -v -x -e '' -e "$(printf 'E\tdown')" "$TMPD/out"; then
          # root's supervisord of a pod, asked as nobody and not let in (or no answer at all):
          # without python3 on the host neither its files nor its socket are reached by root,
          # it is not "down"
          printf 'E\tnopython\n' > "$TMPD/out"
        fi
      fi
    fi
  else
    home=$(pm2_home "$P")
    ID="$W|pm2|${home//[[:cntrl:]\\]/_}"
    id=$(cid_of "$P")
    : > "$TMPD/out"
    # a docker container's own node runs there by docker exec, confined like the container itself
    # (as its root too: pm2 keeps rpc.sock to its own user); elsewhere as ns_as says, in its cgroup
    if [ -n "$id" ] && [ -n "${DNAME[$id]:-}" ] && ! on_host "$P" && r=$(dx_why "$id" "$P"); then
      printf 'E\t%s\n' "$r" > "$TMPD/out"
    elif [ -n "$id" ] && [ -n "${DNAME[$id]:-}" ] && ! on_host "$P"; then
      # shellcheck disable=SC2046
      timeout -k 5 "$TO" docker exec -u "$(ids_of "$P" | tr ' ' :)" "$id" "$exe" -e "$PM2_JS" "$home" \
        $(pm2_dirs "$P" "$home" | sort -u) < /dev/null > "$TMPD/out" 2>/dev/null
    elif o=$(ns_as "$P" "$exe"); then
      # shellcheck disable=SC2046
      nsx "$P" "$TO" "$o" "$exe" -e "$PM2_JS" "$home" \
        $(pm2_dirs "$P" "$home" | sort -u) < /dev/null > "$TMPD/out" 2>/dev/null \
        || { r=$(nsx_why $?) && printf 'E\t%s\n' "$r" > "$TMPD/out"; }
    fi
  fi
  e=$(awk -F'\t' '$1 == "E" { print $2; exit }' "$TMPD/out")
  if [ -n "$e" ] || ! grep -qx OK "$TMPD/out"; then
    printf '%s\t%s\t%s\n' "$W" "$KIND" "${e:-down}" >> "$TMPD/skip"
    continue
  fi
  awk -F'\t' -v OFS='\t' -v id="$ID" -v w="$W" -v k="$KIND" '$1 == "P" { $1 = id "\t" w "\t" k; print }' "$TMPD/out" \
    | head -$MAX_PROGS >> "$TMPD/rows"
done <<< "$DAEMONS"

# -- restarts and since when: the previous run's start time and state of each program (cache) --
# rows: id where kind name state start now pid exit desc log
# cache: V 3 | S id|name start state since crash-restart-times(comma) planned-restart-times(comma)
awk -F'\t' -v OFS='\t' -v now="$NOW" -v cf="$CACHE" -v nc="$TMPD/cache" '
  function hour(list,   m, x, i, r) { r = ""; m = split(list, x, ",")
    for (i = 1; i <= m; i++) if (x[i] != "" && now - x[i] <= 3600) r = r (r == "" ? "" : ",") x[i]
    return r }
  BEGIN { while ((getline l < cf) > 0) { split(l, c, "\t"); if (c[1] == "V") cv = c[2] + 0
            else if (c[1] == "S") { cs[c[2]] = c[3]; cst[c[2]] = c[4]; csi[c[2]] = c[5]; crt[c[2]] = c[6]; cpt[c[2]] = c[7] } }
          print "V", 3 > nc }
  { k = $1 "|" $4; n15 = 0; n60 = 0
    # times kept before 0.3 counted planned restarts as crashes too: dropped
    rt = cv >= 3 ? hour(crt[k]) : ""; pt = cv >= 3 ? hour(cpt[k]) : ""
    if ((k in cs) && cs[k] != $6 && $6 > 0) {
      # exited with code 0 after a minute or more of work: a planned recycle, not a crash
      if ($9 == "0" && $6 - cs[k] >= 60) pt = pt (pt == "" ? "" : ",") now
      else rt = rt (rt == "" ? "" : ",") now }
    m = split(rt, t, ","); for (i = 1; i <= m; i++) { n60++; if (now - t[i] <= 900) n15++ }
    p60 = split(pt, t, ",")
    since = ((k in cst) && cst[k] == $5) ? csi[k] : now
    print "S", k, $6, $5, since, rt, pt > nc
    print $0, since, n15, n60, p60 }' "$TMPD/rows" > "$TMPD/rows2"
mv -f "$TMPD/cache" "$CACHE" 2>/dev/null || : > "$CACHE"

# -- the report: a daemon per id, its programs in the order it gave them --
json=$(awk -F'\t' "$MASK_AWK"'
  function e(s,   _jp, _jn, _ji) { gsub(/[[:cntrl:]]/, "", s); _jn = split(s, _jp, "\\"); s = _jp[1]; for (_ji = 2; _ji <= _jn; _ji++) s = s "\\\\" _jp[_ji]; gsub(/"/, "\\\"", s); return s }
  function n(v) { return (v ~ /^-?[0-9]+$/) ? v + 0 : "null" }
  function flush() { if (g == "") return
    b = b (nb++ ? "," : "") sprintf("{\"kind\":\"%s\",\"where\":\"%s\",\"progs\":[%s]}", gk, e(gw), ps) }
  { if ($1 != g) { flush(); g = $1; gw = $2; gk = $3; ps = ""; np = 0 }
    up = ($5 == "RUNNING" || $5 == "online") && $6 > 0 ? $7 - $6 : 0
    ps = ps (np++ ? "," : "") sprintf("{\"name\":\"%s\",\"state\":\"%s\",\"since\":%d,\"up\":%d,\"pid\":%s,\"exit\":%s,\"r15\":%d,\"r60\":%d,\"p60\":%d%s%s}",
      e($4), e($5), $12, up, n($8), n($9), $13, $14, $15, $10 != "" ? ",\"desc\":\"" e(substr(mask($10), 1, 200)) "\"" : "", $11 != "" ? ",\"log\":\"" e(mask($11)) "\"" : "") }
  END { flush(); printf "%s", b }' "$TMPD/rows2")
skip=$(sort -u "$TMPD/skip" | head -50 | awk -F'\t' '
  function e(s,   _jp, _jn, _ji) { gsub(/[[:cntrl:]]/, "", s); _jn = split(s, _jp, "\\"); s = _jp[1]; for (_ji = 2; _ji <= _jn; _ji++) s = s "\\\\" _jp[_ji]; gsub(/"/, "\\\"", s); return s }
  { printf "%s{\"where\":\"%s\",\"kind\":\"%s\",\"why\":\"%s\"}", (NR > 1 ? "," : ""), e($1), $2, e($3) }')
mkdir -p "${OUT%/*}"
printf '{"v":1,"ts":%s,"daemons":[%s],"skipped":[%s]}\n' "$NOW" "$json" "$skip" > "$OUT.tmp.$$"
chmod 0644 "$OUT.tmp.$$"
mv -f "$OUT.tmp.$$" "$OUT"
HELPER_EOF
chmod 0755 "$HELPER.new" && mv -f "$HELPER.new" "$HELPER"
chown root:root "$HELPER"

cat > /etc/systemd/system/kervax-workers.service <<EOF
[Unit]
Description=Kervax: workers under supervisor and pm2 (read only)
[Service]
Type=oneshot
ExecStart=$HELPER
Nice=10
TimeoutStartSec=5min
EOF
cat > /etc/systemd/system/kervax-workers.timer <<'EOF'
[Unit]
Description=Kervax: read the workers under supervisor and pm2 every minute
[Timer]
OnBootSec=2min
OnUnitActiveSec=1min
[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now kervax-workers.timer >/dev/null 2>&1 || true
systemctl start --no-block kervax-workers.service >/dev/null 2>&1 || true

echo "$KERVAX_SETUP_VERSION" > "$STATE_DIR/versions/workers-setup.ver"
chmod 0644 "$STATE_DIR/versions/workers-setup.ver"
echo "✓ workers-setup: workers under supervisor and pm2 -> $OUT (every minute)."
