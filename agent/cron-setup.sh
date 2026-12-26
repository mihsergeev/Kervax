#!/usr/bin/env bash
# Kervax: cron jobs on the host and inside containers. A job started by cron is invisible to
# systemd and to Docker. When it hangs, cron starts the next one on schedule next to it and they
# pile up: a minute job stuck on a network call makes sixty copies an hour, each holding memory,
# connections and locks. A job behind flock hangs alone, and the work it does silently stops.
# Nobody sees it until the server runs out of something. Cron also throws away whatever a job
# prints when there is no mail transport on the server: the job's errors go nowhere.
#
# A root helper finds every cron daemon on the node by its process (Debian cron and cronie,
# busybox crond, supercronic; on the host, in docker containers and Kubernetes pods), reads its
# crontabs inside its root and every minute looks at the jobs it runs right now: how many copies
# of each, since when, how much CPU a copy and its children used. A copy that ends is remembered
# with the time it ran (the last ten per job), so "much longer than usual" can be judged. On the
# host the journal gives each job's last start and its starts in a day, read by cursor. Whether a
# job's output reaches cron is read from its command line: redirections in order (2>&1 >> log
# sends stderr to cron, not to the log), pipes, lists of commands.
# Writes /var/lib/kervax/report.d/cron.json; the agent hands report.d to the panel as is.
#
# Passwords in command lines (password=, token=, mysql -p..., user:pass@ in URLs, curl -u, Bearer)
# are masked before anything is written. Read only: nothing is run inside containers.
#
# 0.2: ps of procps-ng 4.0.4 (Ubuntu 26.04) prints etimes 4123168608 for a process born while
# it reads /proc: the CRON fork of a minute job that just started looked 130 years old, the
# panel said the job hangs, and that age stayed in the cache as the job's usual duration. An
# etimes past the uptime is a copy that just started; such durations are dropped from the cache.
#
# 0.4: bash 4.2 (CentOS 7) stopped at the empty argument list of the read after the cursor under
# set -u, and exit status 0 with a line on stderr (journalctl skips a journal file truncated by an
# unclean shutdown and says so) counted as a failed read: the cursor stood still and the report
# said journal=false. A staging directory left by a killed run is removed after an hour.
#
# 0.5: systemd before 231 (CentOS 7) has no -o short-unix and failed every journal read: the
# journal is read there as short-iso, its time turned into epoch seconds before parsing.
#
# 0.7: every journalctl call opened every journal file: on a 2 GB VPN node with a 2.7 GB journal
# and an 8 MB disk read-ahead one call read 0.5 GB from disk and a run took 40 s and 0.6 GB of page
# cache. The read by cursor now opens only the files written since the last read (jfiles), and
# the service runs at the lowest best-effort I/O priority with a soft memory limit.
#
# 0.8: a crontab of a container was read by root as it was: a symlink there led out of the
# container's root to a file of the node, a symlink to /proc/kcore or a fifo kept the run busy
# until the unit's timeout, and a backslash sequence in a crontab file name (awk -v) made a row of
# its own in the report. A symlink of a container is skipped, a read is cut at 256 KB and 10 s, a
# name with a control character is not read, and names reach awk through its environment. A path
# in a container is resolved inside its root component by component: a symlink halfway
# (/var/spool -> a directory of the node) no longer led to the node. And:
# the lock file in /run was 0644: anyone on the node could open it and hold the lock, and
# every run stopped at flock. It is root's own now, 0600.
#
# 0.9: the mask of a command line let most secrets through to the panel, where every viewer of
# the server and every alert in the chat saw them: the token after "Authorization: Bearer" (the
# name was masked, the token stayed), a query token= or sig=, DB_PASSWORD_MAIN= and API_KEY=,
# redis-cli -a, sshpass -p, curl -u in quotes, AWS keys, private keys, tokens of GitHub, GitLab,
# Slack, OpenAI and Telegram, JWTs. One mask hides them now, the same block in cron-, logerr-,
# queues- and workers-setup (and on the panel for older helpers). A job whose command had a secret
# gets a new key in the cache here: its durations start over. The panel masked the keys of its
# mutes already (migration 0158) and compares keys in one form of the mask, so the mutes, known
# issues and snoozes of such a job hold across this update. The cache is root's own, 0600: it
# keeps the commands.
#
# 0.10: the mask also hides the token of "vault login <token>", the password in "echo <password> |
# sudo -S" (and printf ... | sudo -S, sudo -S ... <<< <password>), response= of an Authorization: Digest header (a response= elsewhere stays) and the
# value of "auth:" when it looks like a token (auth: failed, auth: none stay). A job whose command has one of them
# gets a new key in the cache: its durations start over. Two commands the mask makes the same
# (a password or a DSN apart) were one job: their copies counted together (a false overlap), one
# mute on the panel held both. The second is a job of its own now, " #2" after its command.
#
# 0.11: the mask also hides the password of a MySQL address of Go programs (user:password@tcp(db:3306)/app)
# and secretKey:, accessKey:, privateKey: written in one word. A message about a cookie
# ("invalid cookie: name is empty") stays: only name=value after "Cookie:" and the header given to a command are hidden. A job whose command
# changes with it gets a new key in the cache: its durations start over; its mutes on the panel hold.
set -euo pipefail

KERVAX_SETUP_VERSION=0.11  # MAJOR.MINOR; compared component-wise
KERVAX_SETUP_ALWAYS=1     # safe on any node: without a cron daemon it runs one ps and exits

HELPER_DIR=/lib65/kervax
HELPER="$HELPER_DIR/kervax-cron"
STATE_DIR=/var/lib/kervax
OUT="$STATE_DIR/report.d/cron.json"

if [ "$(id -u)" != 0 ]; then echo "Root required." >&2; exit 1; fi

# The parent /var/lib/kervax is set to 0755 EXPLICITLY (under umask 077 the unprivileged agent could not enter).
install -d -m 0755 "$HELPER_DIR" "$STATE_DIR" "$STATE_DIR/versions" "$STATE_DIR/report.d"

# Written next to the old one and swapped in with mv: bash reads a running script as it goes,
# and rewriting it in place would make a run in progress continue from the same byte offset.
cat > "$HELPER.new" <<'HELPER_EOF'
#!/usr/bin/env bash
# Cron jobs on the host and in containers -> /var/lib/kervax/report.d/cron.json. Read only:
# one ps, the crontab files of each cron daemon, the CRON lines of the journal.
set -u
export LC_ALL=C
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
OUT=${KERVAX_CRON_OUT:-/var/lib/kervax/report.d/cron.json}
CACHE=${KERVAX_CRON_CACHE:-/var/lib/kervax/cron.cache}
MAX_JOBS=300   # jobs in the report
MAX_RUN=5      # running copies of one job listed; all of them are counted
FIRST_S=86400  # the first journal read looks a day back

# root's own lock, 0600: a lock file others can open is a lock they can hold, and every run stops
umask 077; exec 9>/run/kervax-cron.lock; umask 022; chmod 0600 /run/kervax-cron.lock
flock -n 9 || exit 0
NOW=$(date +%s)
# A run killed by SIGKILL leaves its staging directory behind: the EXIT trap never ran.
find -H "$(dirname -- "$CACHE")" -mindepth 1 -maxdepth 1 -type d -name '.cron.??????' -mmin +60 \
  -exec rm -rf -- {} + 2>/dev/null || true
# Keep the staged cache on the same filesystem so publishing it is a rename.
TMPD=$(mktemp -d -- "$(dirname -- "$CACHE")/.cron.XXXXXX") || exit 0
trap 'rm -rf "$TMPD"' EXIT

# -- cron daemons and the jobs they run now: one ps. A daemon is a cron process whose parent is
# not one (Debian cron forks "CRON" per job, cronie "crond", busybox and supercronic start the
# shell directly); a job is the shell under it with all its children --
ps -e -o pid= -o ppid= -o etimes= -o time= -o args= > "$TMPD/ps" 2>/dev/null
# read after ps: no process it listed can be older than this
UP=$(cut -d. -f1 /proc/uptime 2>/dev/null || echo 0)
awk -v OFS='\t' -v up="${UP:-0}" '
  function cl(a) { return a ~ /^([^ ]*\/)?(cron|crond|CRON|CROND|supercronic)( |$)/ || a ~ /^([^ ]*\/)?busybox crond( |$)/ }
  function walk(p,   n, k, i) { sum += cpu[p]; cnt++; n = split(kids[p], k, " "); for (i = 1; i <= n; i++) walk(k[i]) }
  function job(m, j, age,   c) {
    c = args[j]
    if (c ~ /^([^ ]*\/)?(sendmail|exim4?|postdrop|ssmtp|msmtp)( |$)/) return  # cron mailing the output
    sub(/^([^ ]*\/)?(ba|da|a)?sh -c /, "", c)
    sum = 0; cnt = 0; walk(j)
    print "J", m, j, age, sum, cnt, c }
  { p = $1; pp[p] = $2; et[p] = (up > 0 && $3 + 0 > up + 5) ? 0 : $3; t = $4; a = $0; sub(/^ *[0-9]+ +[0-9]+ +[0-9]+ +[^ ]+ +/, "", a); args[p] = a
    d = 0; i = index(t, "-"); if (i) { d = substr(t, 1, i - 1); t = substr(t, i + 1) }
    n = split(t, tt, ":"); s = 0; for (i = 1; i <= n; i++) s = s * 60 + tt[i]; cpu[p] = s + d * 86400
    kids[$2] = kids[$2] " " p; iscl[p] = cl(a); ord[++np] = p }
  END {
    for (i = 1; i <= np; i++) {
      p = ord[i]
      if (!iscl[p] || iscl[pp[p]]) continue
      kind = args[p] ~ /supercronic/ ? "supercronic" : args[p] ~ /busybox/ ? "busybox" : "cron"
      print "M", p, kind, args[p]
      nk = split(kids[p], ks, " ")
      for (j = 1; j <= nk; j++) {
        c = ks[j]
        if (iscl[c]) { n2 = split(kids[c], k2, " "); for (m = 1; m <= n2; m++) job(p, k2[m], et[c]) }
        else job(p, c, et[c])
      }
    }
  }' "$TMPD/ps" > "$TMPD/tree"

if ! grep -q '^M' "$TMPD/tree"; then
  # no cron at all: an empty report, so the panel knows the helper works
  mkdir -p "${OUT%/*}"
  printf '{"v":1,"ts":%s,"journal":false,"disc24":0,"daemons":[],"jobs":[]}\n' "$NOW" > "$OUT.tmp.$$" \
    && chmod 0644 "$OUT.tmp.$$" && mv -f "$OUT.tmp.$$" "$OUT"
  exit 0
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
  [ -n "$id" ] || { echo host; return; }
  # docker ps once, into a file: where_of runs in $(...), a variable set here would not survive
  if [ ! -f "$TMPD/dps" ]; then
    : > "$TMPD/dps"
    command -v docker >/dev/null 2>&1 && timeout 10 docker ps --no-trunc --format '{{.ID}} {{.Names}}' > "$TMPD/dps" 2>/dev/null
  fi
  name=$(awk -v i="$id" '$1 == i { print $2; exit }' "$TMPD/dps")
  [ -n "$name" ] && { echo "container $name"; return; }
  spec=$(spec_of "$id")
  if [ -n "$spec" ]; then
    name=$(grep -o '"io.kubernetes.cri.sandbox-name":"[^"]*"' "$spec" | head -1 | cut -d'"' -f4)
    ns=$(grep -o '"io.kubernetes.cri.sandbox-namespace":"[^"]*"' "$spec" | head -1 | cut -d'"' -f4)
    [ -n "$name" ] && { echo "pod ${ns:+$ns/}$name"; return; }
  fi
  echo "container ${id:0:12}"
}
# a path inside the root of process $1: an absolute symlink there points into ITS root, while the
# kernel would follow it from ours (Alpine links /var/spool/cron/crontabs to /etc/crontabs). Every
# component is resolved here, inside that root ("/var/spool" -> "/srv" of the container, never of
# the node; ".." stops at its root): what is printed has no symlink left to follow. A loop or a
# component that cannot be read gives a path that does not exist
in_root() {
  local p=$1 rest=${2#/} out="" c t n=0
  while [ -n "$rest" ]; do
    c=${rest%%/*}
    if [ "$c" = "$rest" ]; then rest=""; else rest=${rest#*/}; fi
    case "$c" in
      ''|.) continue ;;
      ..) out=${out%/*}; continue ;;
    esac
    if [ -L "/proc/$p/root$out/$c" ]; then
      n=$((n + 1))
      t=$(readlink "/proc/$p/root$out/$c" 2>/dev/null) || t=""
      if [ "$n" -gt 40 ] || [ -z "$t" ]; then printf '/nonexistent/kervax-cron'; return 0; fi
      case "$t" in /*) out="" ;; esac
      rest=${t#/}${rest:+/$rest}
    else
      out=$out/$c
    fi
  done
  printf '/proc/%s/root%s' "$p" "${out:-/}"
}

# one crontab file -> "T master file user schedule mailto command" rows; $4 = 1 for a system
# crontab (a user field before the command); mailto: "none" after MAILTO="", "set", or empty.
# A crontab of a container is a file of the container: a symlink there may lead out of its root
# (the kernel follows an absolute one from ours), a fifo hangs the read, /proc/kcore never ends -
# a symlink of a container is skipped, a read stops at 256 KB and 10 s. The name and the user go
# to awk through the environment: -v turned "\n" in a file name into a row of its own
cron_file() {
  case "$2$4" in *[[:cntrl:]]*) return 0 ;; esac
  [ -L "$5" ] && [ "${W:-}" != host ] && return 0
  [ -f "$5" ] || return 0
  timeout 10 head -c 262144 -- "$5" 2>/dev/null |
  KV_MP="$1" KV_SRC="$2" KV_USER="$4" awk -v OFS='\t' -v sys="$3" '
    BEGIN { mp = ENVIRON["KV_MP"]; src = ENVIRON["KV_SRC"]; user = ENVIRON["KV_USER"] }
    { l = $0; gsub(/\t/, " ", l); sub(/\r$/, "", l); sub(/^ +/, "", l)
      if (l == "" || l ~ /^#/) next
      if (l ~ /^[A-Za-z_][A-Za-z0-9_]*[ ]*=/) {
        if (l ~ /^MAILTO[ ]*=/) { v = l; sub(/^MAILTO[ ]*=[ ]*/, "", v); gsub(/["\047 ]/, "", v); mt = (v == "" ? "none" : "set") }
        next }
      if (l ~ /^@[a-z]+ /) {
        sched = l; sub(/ .*/, "", sched); c = l; sub(/^@[a-z]+ +/, "", c)
        if (sched !~ /^@(reboot|yearly|annually|monthly|weekly|daily|midnight|hourly)$/) next
      } else if (match(l, /^[^ ]+ +[^ ]+ +[^ ]+ +[^ ]+ +[^ ]+ +/)) {
        sched = substr(l, 1, RLENGTH); c = substr(l, RLENGTH + 1); gsub(/ +/, " ", sched); sub(/ $/, "", sched)
        if (sched !~ /^[0-9*\/,A-Za-z?LW#-]+ [0-9*\/,A-Za-z?LW#-]+ [0-9*\/,A-Za-z?LW#-]+ [0-9*\/,A-Za-z?LW#-]+ [0-9*\/,A-Za-z?LW#-]+$/) next
      } else next
      u = user
      if (sys) { u = c; sub(/ .*/, "", u); sub(/^[^ ]+ */, "", c) }
      if (c != "") print "T", mp, src, u, sched, mt, c }' 2>/dev/null | head -200 >> "$TMPD/rows" || true
}

: > "$TMPD/rows"
HOSTCRON=0
while IFS=$'\t' read -r tag P KIND ARGS; do
  [ "$tag" = M ] && [ -d "/proc/$P/root/" ] || continue
  W=$(where_of "$P")
  mta=0
  for f in /usr/sbin/sendmail /usr/lib/sendmail; do [ -e "$(in_root "$P" "$f")" ] && mta=1; done
  printf 'M\t%s\t%s\t%s\t%s\n' "$P" "$KIND" "$W" "$mta" >> "$TMPD/rows"
  case "$KIND" in
    cron)
      [ "$W" = host ] && HOSTCRON=1
      f=$(in_root "$P" /etc/crontab); [ -f "$f" ] && cron_file "$P" /etc/crontab 1 "" "$f"
      d=$(in_root "$P" /etc/cron.d)
      for f in "$d"/*; do
        [ -f "$f" ] || continue
        # Debian cron skips names with dots (*.dpkg-old, backups), as run-parts does
        case "${f##*/}" in *[!A-Za-z0-9_-]*) continue ;; esac
        cron_file "$P" "/etc/cron.d/${f##*/}" 1 "" "$f"
      done
      for d in /var/spool/cron/crontabs /var/spool/cron; do
        dd=$(in_root "$P" "$d")
        for f in "$dd"/*; do [ -f "$f" ] && cron_file "$P" "$d/${f##*/}" 0 "${f##*/}" "$f"; done
      done ;;
    busybox)
      d=$(printf '%s' "$ARGS" | awk '{ for (i = 1; i < NF; i++) if ($i == "-c") { print $(i + 1); exit } }')
      d=${d:-/var/spool/cron/crontabs}
      dd=$(in_root "$P" "$d")
      for f in "$dd"/*; do [ -f "$f" ] && cron_file "$P" "$d/${f##*/}" 0 "${f##*/}" "$f"; done ;;
    supercronic)
      c=$(printf '%s' "$ARGS" | awk '{ for (i = NF; i > 1; i--) if ($i !~ /^-/) { print $i; exit } }')
      case "$c" in /*) ;; ?*) c="$(readlink "/proc/$P/cwd" 2>/dev/null)/$c" ;; esac
      [ -n "$c" ] && f=$(in_root "$P" "$c") && [ -f "$f" ] && cron_file "$P" "$c" 0 "" "$f" ;;
  esac
done < "$TMPD/tree"

# -- the journal of the host cron: starts of each job and outputs thrown away, by cursor --
# -- the journal files one read opens --
# journalctl without --file opens every file of the journal, and opening one maps its header, hash
# tables and the entry arrays it seeks in. With the 8 MB read-ahead of some virtual disks that is
# most of the file: on a 2 GB VPN node with a 2.7 GB journal every call read 0.5 GB from disk and
# took 12-16 s, whatever it asked for. jfiles SINCE [UNTIL] [KIND] [AT] puts into JF a --file= for
# each active file and for each archived one that can hold entries from SINCE to UNTIL: an archived
# file is written last when it is closed, so its mtime is its last entry, and its name carries the
# time of its first one. An hour of slack on both sides. KIND "all" adds the users' journals (a
# service with User= logs there). AT, the time of the entry of a cursor, adds the files around it:
# journalctl before 255 skips the first entry after a cursor whose own entry is in no file it was
# given. No journal directory of this machine: JF stays empty, journalctl opens all.
jfiles() {
  local since=${1:-0} until=${2:-} kind=${3:-system} at=${4:-} lo dirs d f n h hs mid
  JF=(); JACT=
  case $since in ''|*[!0-9]*) since=0 ;; esac
  case $until in *[!0-9]*) until= ;; esac
  case $at in *[!0-9]*|0) at= ;; esac
  since=$((since - 3600)); [ "$since" -gt 0 ] || since=0
  lo=$since
  if [ -n "$at" ] && [ $((at - 3600)) -lt "$lo" ]; then lo=$((at - 3600)); [ "$lo" -gt 0 ] || lo=0; fi
  if [ -n "${KERVAX_JOURNAL_DIRS+x}" ]; then dirs=$KERVAX_JOURNAL_DIRS
  else
    mid=$(cat /etc/machine-id 2>/dev/null) || mid=
    case $mid in ''|*[!0-9a-f]*) return 0 ;; esac
    dirs="/run/log/journal/$mid /var/log/journal/$mid"
  fi
  for d in $dirs; do
    [ -d "$d" ] || continue
    while IFS= read -r f; do
      n=${f##*/}
      case $n in
        system.journal|system@*) ;;
        user-[0-9]*) [ "$kind" = all ] || continue ;;
        *) continue ;;
      esac
      case $n in
        *@*)
          # name@<seqnum id>-<first seqnum>-<first time, us>.journal; a .journal~ has no time
          h=${n%.journal}; h=${h##*-}; hs=
          if [ "${#h}" = 16 ]; then case $h in *[!0-9a-f]*) ;; *) hs=$((16#$h / 1000000)) ;; esac; fi
          if [ -n "$hs" ]; then
            [ -z "$until" ] || [ "$hs" -le $((until + 3600)) ] || continue
            # closed before SINCE: only a file that began by AT holds the entry of the cursor
            [ "$lo" = "$since" ] || [ "$hs" -le $((at + 3600)) ] \
              || [ "$(stat -L -c %Y -- "$f" 2>/dev/null || echo 0)" -ge "$since" ] || continue
          fi ;;
        *) JACT="$JACT $f|$(stat -L -c %i -- "$f" 2>/dev/null)" ;;
      esac
      JF+=("--file=$f")
    done < <(find -H "$d" -maxdepth 1 -type f \( -name '*.journal' -o -name '*.journal~' \) \
               \( ! -name '*@*' -o -newermt "@$lo" \) 2>/dev/null | sort)
  done
  return 0
}
# jctl SECONDS ARGS: journalctl with the files in JF, under timeout. Given files, journalctl stops
# at the first one it cannot open (cut short by a crash, removed by a vacuum since jfiles), where a
# read of the directories skips it with a note: then the files that open are read, and the
# directories, as before, when none does.
jctl() {
  local t=$1 e rc f ok=()
  shift
  [ ${#JF[@]} -gt 0 ] || { timeout "$t" journalctl "$@"; return; }
  e=$(mktemp 2>/dev/null) || { timeout "$t" journalctl ${JF[@]+"${JF[@]}"} "$@"; return; }
  timeout "$t" journalctl ${JF[@]+"${JF[@]}"} "$@" 2> "$e"; rc=$?
  if [ "$rc" = 1 ] && grep -q '^Failed to open files' "$e"; then
    for f in ${JF[@]+"${JF[@]}"}; do timeout 10 journalctl "$f" -n 0 -q > /dev/null 2>&1 && ok+=("$f"); done
    JF=(${ok[@]+"${ok[@]}"})
    timeout "$t" journalctl ${JF[@]+"${JF[@]}"} "$@" 2> "$e"; rc=$?
  fi
  cat "$e" >&2; rm -f "$e"
  return "$rc"
}
# The active files are still the ones jfiles listed: a rotation in between leaves the tail of the
# file just closed out of a read by cursor, and the cursor would move past it.
jsame() {
  local p
  for p in $JACT; do
    [ "$(stat -L -c %i -- "${p%|*}" 2>/dev/null)" = "${p##*|}" ] || return 1
  done
  return 0
}
# the time of a journal cursor (t=, hex microseconds) in seconds, 0 without one
jcur_ts() {
  local t
  case $1 in *';t='*) t=${1#*;t=}; t=${t%%;*} ;; *) echo 0; return 0 ;; esac
  case $t in ''|*[!0-9a-f]*) echo 0 ;; *) echo $((16#$t / 1000000)) ;; esac
}

# short-iso (2026-12-01T14:45:05+0300, +03:00 or Z) -> the epoch seconds.microseconds of short-unix
# at the start of a line; other lines as they are. Plain arithmetic, no mktime: mawk and busybox
# awk have none or their own (days from civil, proleptic Gregorian).
JISO_AWK='
function civil(y, m, d,   era, yoe, doy) {
  y -= (m <= 2); era = int((y >= 0 ? y : y - 399) / 400); yoe = y - era * 400
  doy = int((153 * (m > 2 ? m - 3 : m + 9) + 2) / 5) + d - 1
  return era * 146097 + yoe * 365 + int(yoe / 4) - int(yoe / 100) + doy - 719468 }
match($0, /^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9](\.[0-9]+)?(Z|[+-][0-9][0-9]:?[0-9][0-9]) /) {
  t = substr($0, 1, RLENGTH - 1); z = substr(t, 20); us = "000000"
  if (substr(z, 1, 1) == ".") { f = z; sub(/[Z+-].*$/, "", f); z = substr(z, length(f) + 1); us = substr(substr(f, 2) "000000", 1, 6) }
  s = civil(substr(t, 1, 4) + 0, substr(t, 6, 2) + 0, substr(t, 9, 2) + 0) * 86400
  s += substr(t, 12, 2) * 3600 + substr(t, 15, 2) * 60 + substr(t, 18, 2)
  if (z != "Z") { gsub(/:/, "", z); o = substr(z, 2, 2) * 3600 + substr(z, 4, 2) * 60; s += (substr(z, 1, 1) == "-") ? o : -o }
  $0 = sprintf("%.0f.%s", s, us) substr($0, RLENGTH) }
{ print }'
# systemd before 231 (CentOS 7 has 219) knows no short-unix: it says so and exits 1 on every read.
# Asked once per run, of the files in JF; any other answer (a timeout, an unreadable journal) keeps
# short-unix.
# Its answer is kept, not piped: under pipefail the exit 1 would fail a "journalctl | grep" test.
jfmt() {
  local e
  e=$(jctl 10 -n 0 -o short-unix --no-pager 2>&1 >/dev/null) || true
  case $e in
    *'Unknown output format'*) echo short-iso ;;
    *) echo short-unix ;;
  esac
}
JFMT=short-unix
# The files are the ones jfiles put in JF; a rotation during the read is a failed read (75): the
# next run reads after the same cursor again, with the file just closed.
cron_journal() {
  local limit=$1 rc=0
  shift
  jctl "$limit" -t CRON -t CROND "$@" -o "$JFMT" --no-pager --show-cursor \
    > "$TMPD/j" 2> "$TMPD/j.err" || rc=$?
  if [ "$JFMT" = short-iso ]; then awk "$JISO_AWK" "$TMPD/j" > "$TMPD/j.u" && mv -f "$TMPD/j.u" "$TMPD/j"; fi
  # Exit status 0 is a read even with lines on stderr: after an unclean shutdown journalctl skips
  # a truncated or corrupted journal file, says so there and reads the rest.
  if [ "$rc" = 0 ]; then jsame || return 75; return 0; fi
  # Older systemd versions can exit 1 with only the journal header or an empty-selection marker,
  # next to the same notes about skipped files. Anything else on either stream is an error.
  if [ "$rc" = 1 ] && awk '
    /^-- (Logs begin at .*, end at|Journal begins at .*, ends at) .*[.] --$/ || $0 == "-- No entries --" { empty = 1; next }
    !/, ignoring file[.]?$/ { bad = 1 }
    END { exit (bad || !empty) }' "$TMPD/j" "$TMPD/j.err"; then jsame || return 75; return 0; fi
  return "$rc"
}

[ -f "$CACHE" ] || ( umask 077; : > "$CACHE" )
: > "$TMPD/j"
JRAN=0
JRESET=0
JCAP=0
JFAST=0
JMAX=1000
if [ "$HOSTCRON" = 1 ] && command -v journalctl >/dev/null 2>&1; then
  jfiles "$NOW"
  JFMT=$(jfmt)
  cts=$(awk -F'	' '$1 == "C" { print $2; exit }' "$CACHE")
  cur=$(awk -F'	' '$1 == "C" { print $3; exit }' "$CACHE")
  cts=${cts:-0}
  # If the journal rejects the saved cursor, resume from the last successful read.
  since=$((NOW - FIRST_S)); [ "$cts" -gt "$since" ] && since=$cts
  if [ -n "$cur" ] && [ "$cts" -gt $((NOW - FIRST_S)) ]; then
    JCAP=$(awk -F'\t' -v max="$JMAX" '$1 == "B" && $2 ~ /^[1-9][0-9]*$/ && $2 <= max { print $2; exit }' "$CACHE")
    JCAP=${JCAP:-0}
    args=(); limit=60
    # entries after the cursor are newer than the last read that went to the end (cts)
    jfiles "$cts" "" system "$(jcur_ts "$cur")"
    # With --after-cursor, --lines reads the first N matches after the cursor.
    if [ "$JCAP" -gt 0 ]; then args+=(--lines="$JCAP"); limit=20; fi
    began=$SECONDS; rc=0
    # bash before 4.4 calls an empty array unbound under set -u (CentOS 7 has 4.2)
    cron_journal "$limit" --after-cursor="$cur" ${args[@]+"${args[@]}"} || rc=$?
    if [ "$rc" = 0 ]; then
      JRAN=1
      if [ "$((SECONDS - began))" -lt 10 ]; then JFAST=1; fi
    elif [ "$rc" = 124 ] || [ "$rc" = 137 ]; then
      if [ "$JCAP" = 0 ]; then JCAP=$JMAX
      elif [ "$JCAP" -gt 1 ]; then JCAP=$((JCAP / 2)); fi
    elif grep -q '^Failed to seek to cursor:' "$TMPD/j.err" && jfiles "$since" && cron_journal 60 --since "@$since"; then
      JRAN=1; JRESET=1; JCAP=0
    fi
  elif jfiles "$since" && cron_journal 60 --since "@$since"; then
    JRAN=1; JRESET=1
  fi
fi
# A bounded successful read with entries must have an advancing cursor before it can be counted.
if [ "$JRAN" = 1 ] && [ "$JCAP" -gt 0 ] && grep -Eq '^[0-9]+\.[0-9]+ ' "$TMPD/j"; then
  next_cursor=$(sed -n 's/^-- cursor: //p' "$TMPD/j" | tail -1)
  if [ -z "$next_cursor" ] || [ "$next_cursor" = "$cur" ]; then JRAN=0; fi
fi
# A timeout or read error can leave valid-looking entries in stdout.
[ "$JRAN" = 1 ] || : > "$TMPD/j"

AWKFN='
function e(s,   _jp, _jn, _ji) { gsub(/[[:cntrl:]]/, "", s); _jn = split(s, _jp, "\\"); s = _jp[1]; for (_ji = 2; _ji <= _jn; _ji++) s = s "\\\\" _jp[_ji]; gsub(/"/, "\\\"", s); return s }
function norm(c) { gsub(/[ \t]+/, " ", c); sub(/^ /, "", c); sub(/ $/, "", c); return c }
function unquote(c) { gsub(/["\047]/, "", c); return c }
# the part after an unescaped % is the job stdin (cron does not run or log it), \% is %
function pct(c,   i, ch, o, n) { if (!index(c, "%")) return c; o = ""; n = length(c)
  for (i = 1; i <= n; i++) { ch = substr(c, i, 1)
    if (ch == "\\" && substr(c, i + 1, 1) == "%") { o = o "%"; i++; continue }
    if (ch == "%") break
    o = o ch }
  sub(/ +$/, "", o); return o }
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
# the same command comes again and again (every start in the journal): masked once
function mcache(c) { if (!(c in MC)) MC[c] = mask(c); return MC[c] }
# where the output of a command line goes: "out", "err", "both" reach cron, "" - all of it is
# redirected. Quotes, subshells and groups are left out; each command of a list (; && ||) and
# each part of a pipe is followed through its redirections in order. ordbug: stderr was sent to
# cron by 2>&1 written before the redirection of stdout to a file
function reach(c,   s, n, i, cmds, w, nseg, segs, j, out, err, f1, f2, r, k, pre, post, fd, t, tg, ordp) {
  ordbug = 0; s = c
  gsub(/\\./, "_", s); gsub(/\047[^\047]*\047/, "Q", s); gsub(/"[^"]*"/, "Q", s)
  while (s ~ /\([^()]*\)/) gsub(/\([^()]*\)/, "G", s)
  while (s ~ /\{[^{}]*\}/) gsub(/\{[^{}]*\}/, "G", s)
  gsub(/&&|\|\||;/, "\n", s)
  n = split(s, cmds, "\n"); out = 0; err = 0
  for (i = 1; i <= n; i++) {
    w = cmds[i]; sub(/^ +/, "", w); sub(/ +$/, "", w)
    if (w == "") continue
    if (w !~ /[|>]/ && w ~ /^(cd|test|\[|export|sleep|true|false|:|umask|ulimit|set|unset|exit|source|\.)( |$)/) continue
    nseg = split(w, segs, "|")
    for (j = 1; j <= nseg; j++) {
      r = segs[j]; sub(/^&/, "", r); f1 = (j < nseg ? "p" : "c"); f2 = "c"; ordp = 0
      if (j < nseg && substr(segs[j + 1], 1, 1) == "&") f2 = "p"
      if (j == nseg && r ~ /^ *([^ ]*\/)?(logger|systemd-cat)( |$)/) f1 = "f"
      while ((k = index(r, ">")) > 0) {
        pre = substr(r, 1, k - 1); post = substr(r, k + 1)
        if (match(pre, /[0-9]+$/)) fd = substr(pre, RSTART) + 0; else if (pre ~ /&$/) fd = 3; else fd = 1
        if (substr(post, 1, 1) == ">") post = substr(post, 2)
        if (substr(post, 1, 1) == "&") {
          t = substr(post, 2)
          if (t ~ /^[0-9-]/) {
            tg = substr(t, 1, 1); r = substr(t, 2)
            if (fd == 2) { if (tg == "1") { if (f1 == "c") ordp = 1; f2 = f1 } else if (tg == "-") f2 = "f" }
            else if (fd == 1) { if (tg == "2") f1 = f2; else if (tg == "-") f1 = "f" }
            continue
          }
          fd = 3; post = t
        }
        sub(/^ +/, "", post); sub(/^[^ ]+/, "", post); r = post
        if (fd == 3) { f1 = "f"; f2 = "f" } else if (fd == 1) { f1 = "f"; if (ordp && f2 == "c") ordbug = 1 } else if (fd == 2) f2 = "f"
      }
      if (f2 == "c") err = 1
      if (f1 == "c") out = 1
    }
  }
  if (!err) ordbug = 0
  return out && err ? "both" : err ? "err" : out ? "out" : "" }
# "h:n,h:n" counts per hour: the last 25 hours of $1 plus the counts of hour keys in arr for k
function addh(old, k,   a, n, i, p, h, cn, res, nowh) { nowh = int(now / 3600); res = ""
  n = split(old, a, ","); for (i = 1; i <= n; i++) { p = index(a[i], ":"); if (!p) continue; h = substr(a[i], 1, p - 1) + 0
    if (h > nowh - 25) cn[h] += substr(a[i], p + 1) }
  for (h = nowh - 24; h <= nowh; h++) { if ((k SUBSEP h) in hb) cn[h] += hb[k SUBSEP h]; if (cn[h] > 0) res = res (res == "" ? "" : ",") h ":" cn[h] }
  return res }
function sumh(b,   a, n, i, p, s, nowh) { nowh = int(now / 3600); s = 0
  n = split(b, a, ","); for (i = 1; i <= n; i++) { p = index(a[i], ":"); if (p && substr(a[i], 1, p - 1) + 0 > nowh - 24) s += substr(a[i], p + 1) }
  return s }
'

# -- everything together: jobs from the crontabs, copies running now, starts from the journal,
# durations from the cache. Cache rows: C ts cursor | B read cap | L key last per-hour | X per-hour (outputs
# thrown away) | D key seen durations | R key pid start age (copies seen running) --
awk -F'\t' -v OFS='\t' -v now="$NOW" -v jran="$JRAN" -v jreset="$JRESET" -v jcap="$JCAP" -v jfast="$JFAST" \
    -v jmax="$JMAX" -v maxrun="$MAX_RUN" -v nc="$TMPD/cache" -v jout="$TMPD/jobs" "$AWKFN"'
  t == "cache" {
    if ($1 == "C") { cts = $2; ccur = $3 }
    else if ($1 == "L") { last[$2] = $3; bk[$2] = $4; lk[$2] = 1 }
    else if ($1 == "X") xb = $2
    else if ($1 == "D") {
      # a duration past 400 days is the etimes of procps 4.0.4 for a process just born (0.1 kept it)
      n = split($4, da, ","); d = ""; for (m = 1; m <= n; m++) if (da[m] + 0 <= 34560000) d = d (d == "" ? "" : ",") da[m]
      if (d != "") { dur[$2] = d; dseen[$2] = $3 } }
    else if ($1 == "R") { pr[$2 SUBSEP $3] = $4 SUBSEP $5; npr++; prk[npr] = $2 SUBSEP $3 }
    next }
  t == "rows" && $1 == "M" { mk[$2] = $3; mw[$2] = $4; mmta[$2] = $5; nm++; mo[nm] = $2; next }
  t == "rows" && $1 == "T" {
    mp = $2; if (!(mp in mw)) next
    c = pct(norm($7)); cm = mcache(c); k = mw[mp] "|" cm
    # the run-parts lines every Debian and Alpine image carries: in a container they are noise,
    # shown only while one of them runs
    if (mw[mp] != "host" && c ~ /run-parts (--report )?\/etc\/(cron\.(hourly|daily|weekly|monthly)|periodic\/)/) stock[k] = 1
    else mj[mp]++
    # the same line twice is one job; another command the mask made the same (a password or a
    # DSN apart) is a job of its own: " #2" after the command keeps their keys apart on the panel
    if ((k in job) && jraw[k] != c) {
      for (q = 2; ((k " #" q) in job) && jraw[k " #" q] != c; q++);
      cm = cm " #" q; k = k " #" q }
    if (k in job) next
    job[k] = 1; jn++; jk[jn] = k; jw[k] = mw[mp]; jkd[k] = mk[mp]; ju[k] = $4; jsc[k] = $5; jsrc[k] = $3; jc[k] = cm
    jraw[k] = c; bycmd[mp SUBSEP c] = k; byunq[mp SUBSEP unquote(c)] = k
    if (mw[mp] == "host") hraw[c] = k
    r = reach(c)
    if (r != "" && mk[mp] != "supercronic" && ($6 == "none" || !mmta[mp])) { jlost[k] = r; jord[k] = ordbug }
    next }
  t == "tree" && $1 == "J" {
    mp = $2; if (!(mp in mw)) next
    c = norm($7)
    if ((mp SUBSEP c) in bycmd) k = bycmd[mp SUBSEP c]
    else if ((mp SUBSEP unquote(c)) in byunq) k = byunq[mp SUBSEP unquote(c)]
    else {
      cm = mcache(c); k = mw[mp] "|" cm
      if (!(k in job)) { job[k] = 1; jn++; jk[jn] = k; jw[k] = mw[mp]; jkd[k] = mk[mp]; ju[k] = ""; jsc[k] = ""; jsrc[k] = ""; jc[k] = cm }
    }
    st = now - $4
    rn[k]++; ri = rn[k]; ra[k, ri] = $4 + 0; rc[k, ri] = $5 + 0; rp[k, ri] = $6 + 0; rpid[k, ri] = $3
    ik = k SUBSEP $3; newi = 1
    if (ik in pr) { split(pr[ik], pv, SUBSEP); if (pv[1] - st <= 3 && st - pv[1] <= 3) newi = 0 }
    if (newi && st > obs[k]) obs[k] = st
    cur[ik] = st SUBSEP $4
    next }
  t == "j" {
    if (index($0, "-- cursor: ") == 1) { ncur = substr($0, 12); next }
    if (!match($0, /^[0-9]+\.[0-9]+ /)) next
    jread++
    ts = int(substr($0, 1, RLENGTH))
    if (ts > jlast) jlast = ts
    if (index($0, "No MTA installed, discarding output")) { hb["X" SUBSEP int(ts / 3600)]++; next }
    p = index($0, "]: ("); if (!p) next
    rest = substr($0, p + 4); q = index(rest, ") CMD ("); if (!q) next
    c = substr(rest, q + 7); sub(/\)[ \t]*$/, "", c); c = norm(c); k = (c in hraw) ? hraw[c] : "host|" mcache(c)
    if (ts > last[k]) last[k] = ts
    hb[k SUBSEP int(ts / 3600)]++; lk[k] = 1
    next }
  END {
    # the journal counts only once cron has written to it: a cursor appears with the first entry
    cursor = (ncur != "" || jreset) ? ncur : ccur
    if (jran && jcap) {
      if (jread < jcap) jcap = 0
      else if (jfast) jcap = (2 * jcap < jmax) ? 2 * jcap : jmax
    }
    jok = jran && cursor != "" && !jcap
    # copies seen last time and gone now ended: how long they ran (at least what was seen)
    for (i = 1; i <= npr; i++) {
      ik = prk[i]; if (ik in cur) continue
      split(ik, kp, SUBSEP); split(pr[ik], pv, SUBSEP)
      k = kp[1]; d = dur[k] (dur[k] == "" ? "" : ",") (pv[2] + 0)
      n = split(d, da, ","); d = ""; for (m = (n > 10 ? n - 9 : 1); m <= n; m++) d = d (d == "" ? "" : ",") da[m]
      dur[k] = d; dseen[k] = now
    }
    # If the cursor later becomes unusable during catch-up, keep the date fallback near the last entry read.
    if (jran && !jcap) cts = now
    if (jran && jcap && jlast > cts) cts = jlast
    printf "C\t%s\t%s\n", cts + 0, cursor > nc
    if (jcap) printf "B\t%d\n", jcap > nc
    for (k in lk) {
      if (k in obs && obs[k] > last[k]) last[k] = obs[k]
      b = addh(bk[k], k); bk[k] = b
      if (last[k] + 0 < now - 2 * 86400 && !(k in job)) continue
      printf "L\t%s\t%d\t%s\n", k, last[k], b > nc
    }
    for (k in obs) if (!(k in lk)) { last[k] = obs[k]; printf "L\t%s\t%d\t\n", k, obs[k] > nc }
    xb = addh(xb, "X"); printf "X\t%s\n", xb > nc
    for (k in dur) if (dseen[k] + 0 > now - 30 * 86400) printf "D\t%s\t%d\t%s\n", k, dseen[k], dur[k] > nc
    for (ik in cur) { split(ik, kp, SUBSEP); split(cur[ik], pv, SUBSEP); printf "R\t%s\t%s\t%d\t%d\n", kp[1], kp[2], pv[1], pv[2] > nc }
    # the jobs: running ones first, the host first
    for (i = 1; i <= jn; i++) {
      k = jk[i]
      if ((k in stock) && !rn[k]) continue
      mx = 0; n = split(dur[k], da, ","); for (m = 1; m <= n; m++) if (da[m] + 0 > mx) mx = da[m] + 0
      runs = (jw[k] == "host" && jkd[k] == "cron" && jok) ? sumh(bk[k]) : -1
      rs = ""; nr = rn[k] + 0
      # oldest first, MAX_RUN of them
      for (m = 1; m <= nr; m++) used[m] = 0
      for (q = 1; q <= nr && q <= maxrun; q++) {
        b = 0; for (m = 1; m <= nr; m++) if (!used[m] && (b == 0 || ra[k, m] > ra[k, b])) b = m
        used[b] = 1
        rs = rs (rs == "" ? "" : ",") sprintf("{\"pid\":%d,\"age\":%d,\"cpu\":%d,\"procs\":%d}", rpid[k, b], ra[k, b], rc[k, b], rp[k, b])
      }
      js = sprintf("{\"where\":\"%s\",\"kind\":\"%s\",\"user\":\"%s\",\"sched\":\"%s\",\"src\":\"%s\",\"cmd\":\"%s\",\"last\":%d,\"runs\":%d,\"max\":%d,\"done\":%d,\"n\":%d",
                   e(jw[k]), jkd[k], e(ju[k]), e(jsc[k]), e(jsrc[k]), e(jc[k]), last[k] + 0, runs, mx, n, nr)
      if (k in jlost) js = js sprintf(",\"lost\":\"%s\"%s", jlost[k], jord[k] ? ",\"order\":1" : "")
      js = js ",\"run\":[" rs "]}"
      printf "%d%s\t%d\t%s\t%s\t%s\n", (jw[k] == "host" ? 0 : 1), jw[k], (nr > 0 ? 0 : 1), jsrc[k], jc[k], SUBSEP js > jout
    }
    # the daemons
    ds = ""
    for (i = 1; i <= nm; i++) { p = mo[i]
      ds = ds (ds == "" ? "" : ",") sprintf("{\"where\":\"%s\",\"kind\":\"%s\",\"mta\":%s,\"jobs\":%d}", e(mw[p]), mk[p], (mmta[p] ? "true" : "false"), mj[p] + 0) }
    printf "%s\t%s\t%d\n", (jok ? "true" : "false"), ds, sumh(xb)
  }' t=cache "$CACHE" t=rows "$TMPD/rows" t=tree "$TMPD/tree" t=j "$TMPD/j" > "$TMPD/head" || exit 0
chmod 0600 "$TMPD/cache" 2>/dev/null && mv -f "$TMPD/cache" "$CACHE" 2>/dev/null || exit 0

IFS=$'\t' read -r JRN DS DISC < "$TMPD/head"
JOBS=$( { [ -f "$TMPD/jobs" ] && sort -t "$(printf '\t')" -k1,1 -k2,2n -k3,3 -k4,4 "$TMPD/jobs"; } | head -$MAX_JOBS \
  | awk -F "$(printf '\034')" '{ printf "%s%s", (NR > 1 ? "," : ""), $NF }')
mkdir -p "${OUT%/*}"
printf '{"v":1,"ts":%s,"journal":%s,"disc24":%s,"daemons":[%s],"jobs":[%s]}\n' "$NOW" "${JRN:-false}" "${DISC:-0}" "$DS" "$JOBS" > "$OUT.tmp.$$"
chmod 0644 "$OUT.tmp.$$"
mv -f "$OUT.tmp.$$" "$OUT"
HELPER_EOF
chmod 0755 "$HELPER.new" && mv -f "$HELPER.new" "$HELPER"
chown root:root "$HELPER"

cat > /etc/systemd/system/kervax-cron.service <<EOF
[Unit]
Description=Kervax: cron jobs on the host and in containers (read only)
[Service]
Type=oneshot
ExecStart=$HELPER
Nice=10
# a read helper waits behind the node's own disk work; MemoryHigh only slows it down (the page
# cache of its journal reads is reclaimed first), systemd before 231 ignores it with a warning
IOSchedulingClass=best-effort
IOSchedulingPriority=7
MemoryHigh=256M
TimeoutStartSec=5min
EOF
cat > /etc/systemd/system/kervax-cron.timer <<'EOF'
[Unit]
Description=Kervax: look at the cron jobs every minute
[Timer]
OnBootSec=2min
OnUnitActiveSec=1min
[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now kervax-cron.timer >/dev/null 2>&1 || true
systemctl start --no-block kervax-cron.service >/dev/null 2>&1 || true

echo "$KERVAX_SETUP_VERSION" > "$STATE_DIR/versions/cron-setup.ver"
chmod 0644 "$STATE_DIR/versions/cron-setup.ver"
echo "✓ cron-setup: cron jobs on the host and in containers -> $OUT (every minute)."
