#!/usr/bin/env bash
# Kervax: failed systemd units. A root helper lists the units in the "failed" state every
# minute - why they failed and the last lines of their log - and the restart counters of the
# services systemd restarts by itself (0.2: a crash loop never shows as failed), and writes
# /var/lib/kervax/report.d/units.json. The agent hands report.d to the panel as is.
#
# Since 0.3 it also lists running services that will not start after a reboot: started with
# "systemctl start" but never enabled, and nothing else (a socket, timer, path, D-Bus or another
# unit) pulls them in. Everything looks fine until the next reboot, then the service is gone.
#
# The panel can restart a failed unit or clear its failed mark through a spool, the same
# scheme as the other helpers. Only a unit that is failed right now: the panel cannot touch
# a working service.
#
# Since 0.4 the panel can also read the journal through the same spool: of one unit, of the
# whole system or of the kernel, for a period, up to 1000 lines, at a minimum priority. Read
# only: journalctl with fixed arguments, the unit name checked like for restart.
#
# Since 0.5 it also reads the OOM killer from the journal: what the kernel killed for memory
# (whole server or a cgroup limit), who held the memory (the task table the kernel prints before
# every kill), which units lost a process, and what systemd-oomd killed. The agent runs as an
# unprivileged user and cannot read the kernel journal. Read by cursor, written to
# /var/lib/kervax/report.d/oom.json (the last 7 days).
#
# 0.6: the answer directory of the spool is root's (0750, the agent reads): it was the agent's to
# write while root wrote the answer there by a fixed name and made it 0644 after the move, and a
# symlink planted by the agent led root to overwrite any file and open it to everybody. Answers go
# through mktemp and are moved in already 0644; root removes the ones the agent did not take within
# 10 minutes. A request that is a symlink or not a regular file is dropped unread, and only its
# first 4 KB are read. The journal of the whole system (sudo commands, every application's lines)
# is read only where /etc/kervax/fix.conf says journal_all=yes, and values after password=,
# token=, Bearer and the like and passwords in URLs are hidden in every journal sent.
#
# 0.8: exit status 0 of journalctl with a line on stderr (it skips a journal file truncated by an
# unclean shutdown and says so) counted as a failed read: the OOM cursor stood still and the
# report went stale. A scan directory left by a killed run is removed after an hour.
#
# 0.9: systemd before 231 (CentOS 7) has no -o short-unix and failed every OOM read, so oom.json
# was never written: the journal is read there as short-iso, its time turned into epoch seconds.
#
# 0.10: every journalctl call opened every journal file. On a 2 GB VPN node with a 2.7 GB journal
# and an 8 MB disk read-ahead one call read 0.5 GB from disk whatever it asked for, a run took a
# minute and 0.9 GB of page cache, and the node starved for I/O. Each read now names the files that
# can hold what it asks for (jfiles): a read by cursor opens the active file. The log of a failed
# unit is read once per failure and kept. The service runs at the lowest best-effort I/O priority
# with a soft memory limit.
#
# 0.11: a read after the cursor that ran out of time was replayed by dates from the start of the
# retained week, a window a run: oom.json stayed as it was for 14 runs and more, and fresh OOM kills
# came late. The replay starts at the time of the entry of the cursor now.
#
# 0.12: the journal sent to the panel showed the secret of "password": "x" (JSON: the value opens
# with a quote) and of --password x / --token x (a flag and its value apart). Both are hidden now.
# A spool request is read once, without following a symlink and without waiting on a FIFO:
# swapped in between the check and the read, either one held the helper.
#
# 0.13: requests of one batch run by command number: by the text of the name 100 came before 99.
set -euo pipefail

KERVAX_SETUP_VERSION=0.13  # MAJOR.MINOR; compared component-wise
KERVAX_SETUP_ALWAYS=1     # safe on any node: it only reads systemctl and the journal

HELPER_DIR=/lib65/kervax
HELPER="$HELPER_DIR/kervax-units"
STATE_DIR=/var/lib/kervax
OUT="$STATE_DIR/report.d/units.json"
AGENT_USER=kervax
REQ_DIR="$STATE_DIR/units-req"
RES_DIR="$STATE_DIR/units-res"

if [ "$(id -u)" != 0 ]; then echo "Root required." >&2; exit 1; fi

# The parent /var/lib/kervax is set to 0755 EXPLICITLY (under umask 077 the unprivileged agent could not enter).
install -d -m 0755 "$HELPER_DIR" "$STATE_DIR" "$STATE_DIR/versions" "$STATE_DIR/report.d"

# Written next to the old one and swapped in with mv: bash reads a running script as it goes,
# and rewriting it in place (cat >) made a run that was in progress continue from the same
# byte offset in the new text - a syntax error in the middle of a line and a failed unit.
cat > "$HELPER.new" <<'HELPER_EOF'
#!/usr/bin/env bash
# Failed systemd units -> /var/lib/kervax/report.d/units.json, and the panel's restart/reset
# requests from the spool. Reads systemctl and the journal; changes a unit only on request
# and only while that unit is failed.
set -u
export LC_ALL=C
OUT=/var/lib/kervax/report.d/units.json
REQ_DIR=/var/lib/kervax/units-req
RES_DIR=/var/lib/kervax/units-res
MAX_UNITS=30
MAX_RESTARTING=50

# JSON string body: control characters dropped, backslash and quote escaped. One raw control
# character makes the agent drop the whole file.
esc() { printf '%s' "$1" | tr -d '\000-\037' | sed 's/\\/\\\\/g; s/"/\\"/g'; }
num() { case "$1" in ''|*[!0-9]*) echo null ;; *) echo "$1" ;; esac; }

# A unit name systemd accepts (escaped names carry \x2d and the like) of a type worth
# watching. Transient units of systemd-run come and go by themselves and are left out.
unit_ok() {
  case "$1" in ''|-*|*[!A-Za-z0-9@._:\\-]*) return 1 ;; esac
  case "$1" in *.service|*.socket|*.timer|*.mount|*.automount|*.swap|*.path) ;; *) return 1 ;; esac
  case "$1" in run-u[0-9]*|run-r[0-9a-f]*|run-p[0-9]*) return 1 ;; esac
  return 0
}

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

# The last lines of the unit's log that say something: systemd's own "Main process exited",
# "Failed with result" and the like repeat what the panel already knows. $3 and $4: the time span
# the lines are in (jfiles).
unit_log() {
  local raw
  jfiles "${3:-0}" "${4:-}" all
  raw=$(jctl 30 -u "$1" -n 40 --no-pager -o cat 2>/dev/null | tail -40)
  printf '%s\n' "$raw" \
    | grep -v -E '^[^ ]+\.(service|socket|timer|mount|automount|swap|path): (Main process exited|Failed with result|Consumed |Scheduled restart job|Deactivated successfully|Start request repeated|Control process exited|Killing process|Found left-over process|Unit process|Succeeded|Unit entered failed state|Triggering OnFailure)|^(Started|Stopped|Starting|Stopping|Failed to start|Finished|Dependency failed) ' \
    | grep -v '^$' | uniq | tail -5 > "$2"
  # nothing but systemd's lines - show those then, better than nothing
  [ -s "$2" ] || printf '%s\n' "$raw" | grep -v '^$' | uniq | tail -5 > "$2"
}

# The log of a failed unit does not change while it stays failed: it is read once per failure
# (the monotonic time of its state change is the key) from the files of the hours around the
# failure and kept in $LOG_DIR, read again after an hour at most. unit out failed-at mono
LOG_DIR=/var/lib/kervax/units-log
failed_log() {
  local c="$LOG_DIR/$1"
  if [ -f "$c" ] && [ "$(head -n 1 "$c")" = "$4" ] && [ -n "$(find "$c" -mmin -60 2>/dev/null)" ]; then
    tail -n +2 "$c" > "$2"
    return 0
  fi
  # a time ahead of the clock (the uptime of a container next to the monotonic time of its host)
  # bounds nothing
  if [ "$3" -gt 0 ] && [ "$3" -le "$(date +%s)" ]; then unit_log "$1" "$2" "$3" $(($3 + 3600))
  else unit_log "$1" "$2"; fi
  { printf '%s\n' "$4"; cat "$2"; } > "$c.tmp" 2>/dev/null && mv -f "$c.tmp" "$c"
  return 0
}

json_lines() {
  local out="" line
  while IFS= read -r line; do
    [ -n "$line" ] && out="$out${out:+,}\"$(esc "$(printf '%s' "$line" | cut -c1-200)")\""
  done < "$1"
  printf '%s' "$out"
}

scan() {
  local now up units="" n=0 unit props desc type result status mono restarts since tmp
  now=$(date +%s)
  up=$(awk '{printf "%.0f", $1 * 1000000}' /proc/uptime)
  tmp=$(mktemp)
  install -d -m 0700 "$LOG_DIR" 2>/dev/null || true
  find "$LOG_DIR" -maxdepth 1 -type f -mmin +120 -delete 2>/dev/null || true
  while read -r unit; do
    unit_ok "$unit" || continue
    [ "$n" -lt "$MAX_UNITS" ] || break
    n=$((n + 1))
    props=$(systemctl show "$unit" --no-pager -p Description -p Type -p Result -p ExecMainStatus \
      -p StateChangeTimestampMonotonic -p NRestarts 2>/dev/null)
    get() { printf '%s\n' "$props" | sed -n "s/^$1=//p" | head -1; }
    desc=$(get Description); type=$(get Type); result=$(get Result); status=$(get ExecMainStatus)
    mono=$(get StateChangeTimestampMonotonic); restarts=$(get NRestarts)
    # when it failed: the monotonic stamp is the same on every systemd, the wall-clock one
    # is printed in the local format and time zone
    since=0
    case "$mono" in ''|0|*[!0-9]*) ;; *) since=$(( now - (up - mono) / 1000000 )) ;; esac
    failed_log "$unit" "$tmp" "$since" "${mono:-0}"
    units="$units${units:+,}{\"unit\":\"$(esc "$unit")\",\"desc\":\"$(esc "$desc")\",\"type\":\"$(esc "$type")\",\"result\":\"$(esc "$result")\",\"status\":$(num "$status"),\"since\":$since,\"restarts\":$(num "$restarts"),\"log\":[$(json_lines "$tmp")]}"
  done <<EOF_U
$(systemctl list-units --state=failed --all --no-legend --plain --no-pager 2>/dev/null | awk '{print $1}')
EOF_U
  # Services systemd restarts by itself (Restart=): one that crashes every few seconds and
  # comes back never shows as failed, only its restart counter grows. The panel counts the
  # growth between reports. Log lines only for a unit started in the last 15 minutes.
  local restarting="" m=0 svcs id nr act sub res st started
  svcs=$(systemctl list-units --type=service --all --no-legend --plain --no-pager 2>/dev/null | awk '{print $1}')
  if [ -n "$svcs" ]; then
    while IFS=$'\t' read -r id nr act sub res st mono; do
      unit_ok "$id" || continue
      [ "$m" -lt "$MAX_RESTARTING" ] || break
      m=$((m + 1))
      started=0
      case "$mono" in ''|0|*[!0-9]*) ;; *) started=$(( now - (up - mono) / 1000000 )) ;; esac
      : > "$tmp"
      [ "$started" -gt 0 ] && [ $(( now - started )) -lt 900 ] && unit_log "$id" "$tmp" $((started - 900))
      restarting="$restarting${restarting:+,}{\"unit\":\"$(esc "$id")\",\"n\":$(num "$nr"),\"active\":\"$(esc "$act")\",\"sub\":\"$(esc "$sub")\",\"result\":\"$(esc "$res")\",\"status\":$(num "$st"),\"started\":$started,\"log\":[$(json_lines "$tmp")]}"
    done <<EOF_R
$(systemctl show --no-pager -p Id -p NRestarts -p ActiveState -p SubState -p Result -p ExecMainStatus \
    -p ActiveEnterTimestampMonotonic -- $svcs 2>/dev/null | awk -F= '
  function emit() { if (id != "" && nr + 0 > 0) print id "\t" nr "\t" act "\t" sb "\t" res "\t" st "\t" mono }
  NF == 0 { emit(); id = nr = act = sb = res = st = mono = ""; next }
  $1 == "Id" { id = $2 } $1 == "NRestarts" { nr = $2 } $1 == "ActiveState" { act = $2 }
  $1 == "SubState" { sb = $2 } $1 == "Result" { res = $2 } $1 == "ExecMainStatus" { st = $2 }
  $1 == "ActiveEnterTimestampMonotonic" { mono = $2 }
  END { emit() }')
EOF_R
  fi
  # Running services that will not come back after a reboot. enabled-runtime is left out: netplan
  # and other generators recreate it at every boot; so are units under /run (generated).
  local noboot="" k=0 running
  running=$(systemctl list-units --type=service --state=running --no-legend --plain --no-pager 2>/dev/null | awk '{print $1}')
  if [ -n "$running" ]; then
    while IFS=$'\t' read -r id mono; do
      unit_ok "$id" || continue
      [ "$k" -lt 50 ] || break
      k=$((k + 1))
      started=0
      case "$mono" in ''|0|*[!0-9]*) ;; *) started=$(( now - (up - mono) / 1000000 )) ;; esac
      noboot="$noboot${noboot:+,}{\"unit\":\"$(esc "$id")\",\"started\":$started}"
    done <<EOF_N
$(systemctl show --no-pager -p Id -p UnitFileState -p TriggeredBy -p WantedBy -p RequiredBy -p BoundBy \
    -p PartOf -p Transient -p BusName -p FragmentPath -p ActiveEnterTimestampMonotonic -- $running 2>/dev/null | awk -F= '
  function emit() {
    if (id != "" && st == "disabled" && trig == "" && wb == "" && rb == "" && bb == "" && po == "" \
        && tr != "yes" && bus == "" && frag !~ /^\/run\//) print id "\t" mono
  }
  NF == 0 { emit(); id = st = trig = wb = rb = bb = po = tr = bus = frag = mono = ""; next }
  $1 == "Id" { id = $2 } $1 == "UnitFileState" { st = $2 } $1 == "TriggeredBy" { trig = $2 }
  $1 == "WantedBy" { wb = $2 } $1 == "RequiredBy" { rb = $2 } $1 == "BoundBy" { bb = $2 }
  $1 == "PartOf" { po = $2 } $1 == "Transient" { tr = $2 } $1 == "BusName" { bus = $2 }
  $1 == "FragmentPath" { frag = $2 } $1 == "ActiveEnterTimestampMonotonic" { mono = $2 }
  END { emit() }')
EOF_N
  fi
  rm -f "$tmp"
  local fix=false
  [ -d "$REQ_DIR" ] && fix=true
  printf '{"v":1,"ts":%s,"units":[%s],"restarting":[%s],"noboot":[%s],"fix":%s}\n' "$now" "$units" "$restarting" "$noboot" "$fix" > "$OUT.tmp.$$"
  mv -f "$OUT.tmp.$$" "$OUT"
  chmod 0644 "$OUT"
}

# The journal for the panel: of a unit, of the whole system (_all) or of the kernel (_kernel),
# for the last N minutes, at most N lines, at a minimum priority. The text goes back gzipped
# and in base64 on one line: the result file is "key=value" lines.
journal_out() {
  local unit=$1 since=$2 lines=$3 prio=$4 tmp
  local -a sel
  case "$unit" in
    _all)
      # the whole journal only where the node allows it: the panel cannot change fix.conf
      if [ "$(sed -n 's/^journal_all=//p' /etc/kervax/fix.conf 2>/dev/null | tail -1)" != yes ]; then
        echo "the whole journal is not allowed on this node (journal_all=yes in /etc/kervax/fix.conf)"
        return 2
      fi
      sel=() ;;
    _kernel) sel=(-k) ;;
    *) unit_ok "$unit" || return 1; sel=(-u "$unit") ;;
  esac
  case "$since" in ''|*[!0-9]*) since=60 ;; esac
  [ "$since" -ge 1 ] || since=1
  [ "$since" -le 10080 ] || since=10080
  case "$lines" in ''|*[!0-9]*) lines=300 ;; esac
  [ "$lines" -ge 10 ] || lines=10
  [ "$lines" -le 1000 ] || lines=1000
  case "$prio" in err|warning|info) ;; *) prio=info ;; esac
  tmp=$(mktemp)
  if [ "$unit" = _kernel ]; then jfiles $(($(date +%s) - since * 60)); else jfiles $(($(date +%s) - since * 60)) "" all; fi
  jctl 30 ${sel[@]+"${sel[@]}"} --since "-${since}min" -n "$lines" -p "$prio" \
    -o short-iso --no-pager > "$tmp" 2>&1
  # secrets in the lines: values after password=, token= and the like, a quoted one to its quote
  # (JSON "password": "x y", also escaped once or more: \"token\":\"x\" in a command line systemd
  # logs), after --password, --db-token and the like with a space, Bearer and Basic, user:password@
  head -c 300000 "$tmp" | sed -E \
    -e 's/("[^"]*(pass(word|wd)?|secret|token|api[_-]?key|authorization)[^"]*"[[:space:]]*:[[:space:]]*")([^"\\]|\\.)*"/\1***"/Ig' \
    -e 's/((pass(word|wd)?|secret|token|api[_-]?key|authorization)(\\*["'"'"'])?[[:space:]]*[=:][[:space:]]*\\*["'"'"'])[^"'"'"'\\]+/\1***/Ig' \
    -e 's/((pass(word|wd)?|secret|token|api[_-]?key|authorization)(\\*["'"'"'])?[[:space:]]*[=:][[:space:]]*)(bearer[[:space:]]+|basic[[:space:]]+)?[^[:space:]"'"'"',;&\\]+/\1\5***/Ig' \
    -e 's/((^|[[:space:]])--?[A-Za-z0-9_.-]*(pass(word|wd)?|secret|token|api[_-]?key)[A-Za-z0-9_.-]*[[:space:]]+)("[^"]*"|'"'"'[^'"'"']*'"'"'|[^[:space:]"'"'"'-][^[:space:]]*)/\1***/Ig' \
    -e 's/(bearer|basic)[[:space:]]+[A-Za-z0-9._~+\/=-]{8,}/\1 ***/Ig' \
    -e 's#(://[^/:@[:space:]]+:)[^/@[:space:]]+@#\1***@#g' \
    | gzip -c | base64 | tr -d '\n'
  rm -f "$tmp"
}

# the answer, through mktemp in the root-only directory and moved in already readable
put_res() { # id ok output
  local t
  t=$(mktemp "$RES_DIR/.res.XXXXXX") || return 0
  printf 'ok=%s\noutput=%s\n' "$2" "$3" > "$t"
  chmod 0644 "$t"; mv -fT "$t" "$RES_DIR/$1.res"
}

process_spool() {
  local req id line k v op unit ok out rc state result tmp since lines prio changed=0
  # answers the agent did not take (it timed out): the directory is root's, the agent cannot remove them
  find "$RES_DIR" -maxdepth 1 -type f -mmin +10 -delete 2>/dev/null || true
  # by command number; the glob then takes what is named otherwise, and what is done is gone by then
  for req in $(ls "$REQ_DIR" | sort -t- -k1,1n -k2,2n | sed -n "s|^[0-9][0-9]*-[0-9][0-9]*\.req\$|$REQ_DIR/&|p") "$REQ_DIR"/*.req; do
    [ -e "$req" ] || [ -L "$req" ] || continue
    id=$(basename "$req" .req)
    # a symlink or a fifo the agent left would make root read whatever it points at
    if [ -L "$req" ] || [ ! -f "$req" ]; then rm -f "$req"; continue; fi
    case "$id" in ''|*[!0-9-]*) rm -f "$req"; continue ;; esac
    op=""; unit=""; since=""; lines=""; prio=""
    while IFS= read -r line; do
      k=${line%%=*}; v=${line#*=}
      case "$k" in op) op=$v ;; unit) unit=$v ;; since) since=$v ;; lines) lines=$v ;; prio) prio=$v ;; esac
    # read once: nofollow refuses a symlink swapped in after the check, nonblock a FIFO
    done < <(timeout 5 dd if="$req" iflag=nofollow,nonblock bs=4096 count=1 status=none 2>/dev/null)
    rm -f "$req"
    ok=false
    if [ "$op" = journal ]; then
      out=$(journal_out "$unit" "$since" "$lines" "$prio"); rc=$?
      if [ $rc = 0 ]; then ok=true; elif [ $rc != 2 ]; then out="bad request"; fi
      put_res "$id" "$ok" "$out"
      continue
    fi
    changed=1
    if ! unit_ok "$unit" || { [ "$op" != restart ] && [ "$op" != reset ]; }; then
      out="bad request"
    elif ! systemctl is-failed --quiet -- "$unit"; then
      out="$(esc "$unit") is not failed now: the panel restarts and resets only failed units"
    else
      tmp=$(mktemp)
      if [ "$op" = restart ]; then
        # a oneshot unit runs to the end inside restart: certbot and the like take minutes
        timeout 300 systemctl restart -- "$unit" > "$tmp" 2>&1; rc=$?
      else
        systemctl reset-failed -- "$unit" > "$tmp" 2>&1; rc=$?
      fi
      state=$(systemctl is-active -- "$unit" 2>/dev/null)
      # not the value-only flag: systemd older than 230 (CentOS 7) rejects it
      result=$(systemctl show -p Result -- "$unit" 2>/dev/null | sed -n 's/^Result=//p')
      [ "$rc" -eq 0 ] && [ "$state" != failed ] && ok=true
      unit_log "$unit" "$tmp" $(($(date +%s) - 3600))
      out="{\"op\":\"$op\",\"unit\":\"$(esc "$unit")\",\"state\":\"$(esc "$state")\",\"result\":\"$(esc "$result")\",\"rc\":$rc,\"log\":[$(json_lines "$tmp")]}"
      rm -f "$tmp"
    fi
    put_res "$id" "$ok" "$out"
  done
  # the panel should see the new state at once, not in a minute (reading the journal changes nothing)
  [ "$changed" = 1 ] && scan
  return 0
}

# -- OOM killer (0.5) --
# Kernel lines and systemd's notes about them, by journal cursor. The kernel prints a block per
# kill: "X invoked oom-killer", Mem-Info, the task table, "oom-kill:..." with the cgroup of the
# victim and "Out of memory: Killed process ...". Each kill becomes one line of $OOM_DIR/kills.tsv,
# the panel groups kills into episodes. "invoked" names the task that did not get a page, not the
# one that ate the memory: who held it is the task table, summed by name and uid (rss_anon, the
# shared memory of postgres would count once per process otherwise).
OOM_DIR=/var/lib/kervax/oom
OOM_OUT=/var/lib/kervax/report.d/oom.json
OOM_KEEP=$((7 * 86400))
OOM_MAX=60
# "A process of this unit has been killed by the OOM killer" (systemd SD_MESSAGE_UNIT_OUT_OF_MEMORY)
OOM_MSGID=fe6faa94e7774663a0da52717891d8ef

OOM_AWK=$(cat <<'OOM_AWK_EOF'
# input: journalctl -o short-unix; pg = page size in kB
function san(s) { gsub(/[^ -~]/, "?", s); gsub(/["\\|;]/, " ", s); return s }
function num(s) { return (s ~ /^-?[0-9]+$/) ? s : "" }
function after(s, key,   v) {
  if (!match(s, key "-?[0-9]+")) return ""
  return substr(s, RSTART + length(key), RLENGTH - length(key))
}
function block() { tb = 0; mi = 0; tn = 0; split("", tk); split("", tp); split("", tc); split("", M); split("", KV)
  swf = ""; swt = ""; ram = ""; lim = ""; cu = 0; ca = 0; cn = 0 }
function addrow(name, uid, pages,   k) {
  k = name SUBSEP uid
  if (!(k in tp)) tk[++tn] = k
  tp[k] += pages; tc[k]++
}
function top(   out, i, j, best, bk, used, k, parts) {
  out = ""; split("", used)
  for (j = 1; j <= 6; j++) {
    best = 0; bk = ""
    for (i = 1; i <= tn; i++) { k = tk[i]; if (!(k in used) && tp[k] > best) { best = tp[k]; bk = k } }
    if (bk == "") break
    used[bk] = 1; split(bk, parts, SUBSEP)
    out = out (out == "" ? "" : ";") parts[1] "|" parts[2] "|" tc[bk] "|" sprintf("%.0f", best * pg)
  }
  return out
}
function pgkb(x) { return (x == "") ? "" : sprintf("%.0f", x * pg) }
function emit(ts, pid, name, uid, anon, file, shm, adj, kind, cons, memcg, omemcg, line,   a, f) {
  a = (("active_anon" in M) || ("inactive_anon" in M)) ? pgkb(M["active_anon"] + M["inactive_anon"]) : ""
  f = (("active_file" in M) || ("inactive_file" in M)) ? pgkb(M["active_file"] + M["inactive_file"]) : ""
  print "K\t" ts "\t" num(pid) "\t" san(name) "\t" num(uid) "\t" num(anon) "\t" num(file) "\t" num(shm) "\t" num(adj) \
    "\t" kind "\t" san(cons) "\t" san(memcg) "\t" san(omemcg) "\t" san(inv) "\t" a "\t" f "\t" pgkb(M["shmem"]) \
    "\t" num(swf) "\t" num(swt) "\t" pgkb(ram) "\t" num(lim) "\t" top() "\t" san(substr(line, 1, 220))
}
BEGIN { block(); inv = "" }
/^-- cursor: / { print "C\t" substr($0, 12); next }
{
  if ($0 ~ /^[ \t]/) { msg = $0; sub(/^[ \t]+/, "", msg) }
  else {
    if ($1 !~ /^[0-9]+(\.[0-9]+)?$/ || NF < 3) next
    ts = $1; id = $3; p = index($0, " " id " ")
    msg = (p > 0) ? substr($0, p + length(id) + 2) : ""
  }
}
id == "kernel:" && msg ~ / invoked oom-killer: / { block(); inv = substr(msg, 1, index(msg, " invoked oom-killer") - 1); next }
id == "kernel:" && msg == "Mem-Info:" { mi = 1; next }
id == "kernel:" && mi == 1 {
  if (msg ~ /^Node /) { mi = 2; next }
  n = split(msg, W, " ")
  for (i = 1; i <= n; i++) if (W[i] ~ /^[a-z_]+:[0-9]+$/) { q = index(W[i], ":"); M[substr(W[i], 1, q - 1)] = substr(W[i], q + 1) }
  next
}
id == "kernel:" && msg ~ /^Free swap *= *[0-9]+/ { swf = msg; sub(/^[^=]*= */, "", swf); sub(/[^0-9].*$/, "", swf); next }
id == "kernel:" && msg ~ /^Total swap *= *[0-9]+/ { swt = msg; sub(/^[^=]*= */, "", swt); sub(/[^0-9].*$/, "", swt); next }
id == "kernel:" && msg ~ /^[0-9]+ pages RAM$/ { ram = msg; sub(/ .*/, "", ram); next }
id == "kernel:" && msg ~ /^memory: usage [0-9]+kB, limit [0-9]+kB/ { lim = after(msg, "limit "); next }
id == "kernel:" && msg ~ /^Tasks state / { tb = 1; next }
id == "kernel:" && tb && msg ~ /^\[ *pid *\]/ {
  h = msg; sub(/^\[ *pid *\] */, "", h); n = split(h, H, " "); cu = 0; ca = 0; cr = 0; cn = 0
  for (i = 1; i <= n; i++) { if (H[i] == "uid") cu = i; if (H[i] == "rss_anon") ca = i; if (H[i] == "rss") cr = i; if (H[i] == "name") cn = i }
  if (!ca) ca = cr
  next
}
id == "kernel:" && tb && msg ~ /^\[ *[0-9]+\] / {
  r = msg; sub(/^\[ *[0-9]+\] +/, "", r); n = split(r, F, " ")
  if (cu && ca && cn && n >= cn && F[ca] ~ /^[0-9]+$/) {
    nm = F[cn]; for (i = cn + 1; i <= n; i++) nm = nm " " F[i]
    addrow(san(nm), F[cu], F[ca] + 0)
  }
  next
}
id == "kernel:" && msg ~ /^oom-kill:/ {
  tb = 0; split("", KV); n = split(substr(msg, 10), P, ",")
  for (i = 1; i <= n; i++) { q = index(P[i], "="); if (q) KV[substr(P[i], 1, q - 1)] = substr(P[i], q + 1); else KV[P[i]] = 1 }
  next
}
id == "kernel:" && match(msg, /Killed process [0-9]+ \(/) {
  pre = substr(msg, 1, RSTART - 1); t = substr(msg, RSTART + 15)
  pid = t; sub(/ .*/, "", pid); t = substr(t, length(pid) + 3)
  e = index(t, ") total-vm:")
  if (!e) { e = length(t); while (e > 0 && substr(t, e, 1) != ")") e-- }
  nm = (e > 1) ? substr(t, 1, e - 1) : ""
  kind = (pre ~ /cgroup/ || KV["constraint"] == "CONSTRAINT_MEMCG") ? "memcg" : "global"
  mine = (KV["pid"] == pid)
  emit(ts, pid, nm, after(msg, "UID:"), after(msg, "anon-rss:"), after(msg, "file-rss:"), after(msg, "shmem-rss:"),
       after(msg, "oom_score_adj:"), kind, mine ? KV["constraint"] : "", mine ? KV["task_memcg"] : "",
       mine ? KV["oom_memcg"] : "", msg)
  block(); inv = ""
  next
}
id ~ /^systemd-oomd(\[[0-9]+\])?:$/ && msg ~ /^Killed \// {
  cg = substr(msg, 8); sub(/ .*/, "", cg); inv = ""; block()
  emit(ts, "", "", "", "", "", "", "", "oomd", (msg ~ /swap/) ? "swap" : "pressure", cg, "", msg)
  next
}
id ~ /^systemd(\[[0-9]+\])?:$/ && (msg ~ /: A process of this unit has been killed by the OOM killer/ || msg ~ /: Failed with result 'oom-kill'/) {
  u = substr(msg, 1, index(msg, ": ") - 1)
  if (u ~ /\.(service|scope)$/) print "U\t" ts "\t" san(u) "\t" ((msg ~ /Failed with/) ? "failed" : "oom")
  next
}
OOM_AWK_EOF
)

# oom.json for the panel: kills and unit notes of the last 7 days, uid with the user name
OOM_JSON=$(cat <<'OOM_JSON_EOF'
function n(x) { return (x ~ /^-?[0-9]+(\.[0-9]+)?$/) ? x : "null" }
function q(x) { return "\"" x "\"" }
function usr(u) { return (u in un) ? ",\"user\":" q(un[u]) : "" }
FNR == NR { if (split($0, pw, ":") >= 3 && pw[1] !~ /["\\]/) un[pw[3]] = pw[1]; next }
$1 == "K" && $2 + 0 >= cut { k[++nk] = $0; next }
$1 == "U" && $2 + 0 >= cut { u[++nu] = $0; next }
END {
  printf "{\"v\":1,\"ts\":%s,\"from\":%s,\"kills\":[", now, n(from)
  for (i = (nk > max ? nk - max + 1 : 1); i <= nk; i++) {
    split(k[i], f, "\t")
    tops = ""; nt = split(f[22], tt, ";")
    for (j = 1; j <= nt; j++) {
      if (split(tt[j], e, "|") != 4) continue
      tops = tops (tops == "" ? "" : ",") "{\"name\":" q(e[1]) ",\"uid\":" n(e[2]) usr(e[2]) ",\"n\":" n(e[3]) ",\"anon\":" n(e[4]) "}"
    }
    printf "%s{\"ts\":%s,\"pid\":%s,\"name\":%s,\"uid\":%s%s,\"anon\":%s,\"file\":%s,\"shmem\":%s,\"adj\":%s,\"kind\":%s,\"constraint\":%s,\"memcg\":%s,\"oom_memcg\":%s,\"by\":%s,\"mem\":{\"anon\":%s,\"file\":%s,\"shmem\":%s,\"swap_free\":%s,\"swap_total\":%s,\"ram\":%s,\"limit\":%s},\"top\":[%s],\"line\":%s}", \
      (i > (nk > max ? nk - max + 1 : 1) ? "," : ""), n(f[2]), n(f[3]), q(f[4]), n(f[5]), usr(f[5]), n(f[6]), n(f[7]), n(f[8]), n(f[9]), \
      q(f[10]), q(f[11]), q(f[12]), q(f[13]), q(f[14]), n(f[15]), n(f[16]), n(f[17]), n(f[18]), n(f[19]), n(f[20]), n(f[21]), tops, q(f[23])
  }
  printf "],\"units\":["
  for (i = (nu > 100 ? nu - 99 : 1); i <= nu; i++) {
    split(u[i], f, "\t")
    printf "%s{\"ts\":%s,\"unit\":%s,\"what\":%s}", (i > (nu > 100 ? nu - 99 : 1) ? "," : ""), n(f[2]), q(f[3]), q(f[4])
  }
  printf "]}\n"
}
OOM_JSON_EOF
)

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
oom_journal() {
  local limit=$1 rc=0
  shift
  jctl "$limit" "$@" -o "$JFMT" --no-pager \
    > "$tmp/j" 2> "$tmp/j.err" || rc=$?
  if [ "$JFMT" = short-iso ]; then awk "$JISO_AWK" "$tmp/j" > "$tmp/j.u" && mv -f "$tmp/j.u" "$tmp/j"; fi
  # Exit status 0 is a read even with lines on stderr: after an unclean shutdown journalctl skips
  # a truncated or corrupted journal file, says so there and reads the rest.
  if [ "$rc" = 0 ]; then jsame || return 75; return 0; fi
  # Older systemd versions can exit 1 with only the journal header or an empty-selection marker,
  # next to the same notes about skipped files. Anything else on either stream is an error.
  if [ "$rc" = 1 ] && awk '
    /^-- (Logs begin at .*, end at|Journal begins at .*, ends at) .*[.] --$/ || $0 == "-- No entries --" { empty = 1; next }
    !/, ignoring file[.]?$/ { bad = 1 }
    END { exit (bad || !empty) }' "$tmp/j" "$tmp/j.err"; then jsame || return 75; return 0; fi
  return "$rc"
}

oom_checkpoint() {
  printf '%s\n' "$2" > "$tmp/$1" && mv -f "$tmp/$1" "$OOM_DIR/$1"
}

oom_scan() (
  command -v journalctl >/dev/null 2>&1 || return 0
  local now cur from cut tmp pg prev next_cursor floor read_at at
  local watermark saved_span since until start rc span max_span=86400 min_span=60 date_args=()
  now=$(date +%s)
  install -d -m 0700 "$OOM_DIR" || return 0
  # A run killed by SIGKILL leaves its scan directory behind: the EXIT trap never ran.
  find -H "$OOM_DIR" -mindepth 1 -maxdepth 1 -type d -name '.scan.??????' -mmin +60 \
    -exec rm -rf -- {} + 2>/dev/null || true
  tmp=$(mktemp -d "$OOM_DIR/.scan.XXXXXX") || return 0
  trap 'rm -rf -- "$tmp"' EXIT
  cur=$(cat "$OOM_DIR/cursor" 2>/dev/null || true)
  from=$(cat "$OOM_DIR/from" 2>/dev/null || true)
  watermark=$(cat "$OOM_DIR/backfill_until" 2>/dev/null || true)
  saved_span=$(cat "$OOM_DIR/backfill_span" 2>/dev/null || true)
  case "$watermark" in *[!0-9]*) watermark= ;; esac
  case "$saved_span" in *[!0-9]*) saved_span= ;; esac
  cut=$((now - OOM_KEEP))
  pg=$(( $(getconf PAGESIZE 2>/dev/null || echo 4096) / 1024 ))
  [ "$pg" -ge 1 ] || pg=4
  jfiles "$now"
  JFMT=$(jfmt)
  set -- _TRANSPORT=kernel + MESSAGE_ID=$OOM_MSGID + UNIT_RESULT=oom-kill + SYSLOG_IDENTIFIER=systemd-oomd

  until=
  if [ -n "$cur" ] && [ -z "$watermark$saved_span" ]; then
    # Entries after the cursor are newer than the cursor and than the last read that went to the
    # end (read_at): the files closed before both are left out. The users' journals too: the
    # systemd of a user notes there which of its units lost a process to the OOM killer.
    floor=$(jcur_ts "$cur")
    read_at=$(cat "$OOM_DIR/read_at" 2>/dev/null || true)
    case "$read_at" in ''|*[!0-9]*) ;; *) [ "$read_at" -le "$floor" ] || floor=$read_at ;; esac
    jfiles "$floor" "" all "$(jcur_ts "$cur")"
    rc=0
    oom_journal 60 "$@" --after-cursor="$cur" --show-cursor || rc=$?
    if [ "$rc" = 124 ] || [ "$rc" = 137 ]; then
      # A large unread tail can time out indefinitely. Replay retained history in overlapping
      # date windows on the next run, keeping the old cursor and report until replay catches up.
      # What is not read is after the cursor: the replay starts at the time of its entry (the
      # 30 seconds before it are read again anyway), not a week back
      at=$(jcur_ts "$cur")
      if [ "$at" -gt "$cut" ] && [ "$at" -le "$now" ]; then oom_checkpoint backfill_until "$at"; fi
      oom_checkpoint backfill_span "$((max_span / 2))"
      return 0
    elif [ "$rc" != 0 ]; then
      grep -q '^Failed to seek to cursor:' "$tmp/j.err" || return 0
      cur=
    fi
  fi
  if [ -z "$cur" ] || [ -n "$watermark$saved_span" ]; then
    # Work through the retained week in time windows, even when a window has no entries.
    # Reread 30 seconds at the boundary for OOM detail that precedes a kill line.
    since=$cut
    if [ "${watermark:-0}" -gt "$cut" ] && [ "$watermark" -le "$now" ]; then
      since=$watermark
    fi
    start=$((since - 30)); [ "$start" -ge "$cut" ] || start=$cut
    span=${saved_span:-$max_span}
    until=$((since + span))
    date_args=(--since "@$start")
    if [ "$until" -lt "$now" ]; then
      # Some versions show a cursor beyond --until. Only take one from an open-ended read.
      date_args+=(--until "@$until")
      jfiles "$start" "$until" all
    else
      until=$now
      date_args+=(--show-cursor)
      jfiles "$start" "" all
    fi
    local began=$SECONDS
    rc=0
    # bash before 4.4 calls an empty array unbound under set -u (CentOS 7 has 4.2)
    oom_journal 20 "$@" ${date_args[@]+"${date_args[@]}"} || rc=$?
    if [ "$rc" != 0 ]; then
      if [ "$rc" = 124 ] || [ "$rc" = 137 ]; then
        span=$(((until - since) / 2)); [ "$span" -ge "$min_span" ] || span=$min_span
        oom_checkpoint backfill_span "$span"
      fi
      return 0
    fi
  fi

  awk -v pg="$pg" "$OOM_AWK" "$tmp/j" > "$tmp/parsed" || return 0
  next_cursor=$(awk -F'\t' '$1 == "C" { cursor = $2 } END { print cursor }' "$tmp/parsed") || return 0
  prev=/dev/null
  [ ! -f "$OOM_DIR/kills.tsv" ] || prev="$OOM_DIR/kills.tsv"
  # A date-based replay can overlap stored kills and unit notes. Keep their original detail.
  # Bound the retained history to eight days and 400 lines, including a day of slack.
  (
    set -o pipefail
    awk -F'\t' -v cut=$((cut - 86400)) '
      ($1 == "K" || $1 == "U") && $2 + 0 >= cut {
        # Kernel records have a PID even when a window missed their cgroup detail.
        detail = ($1 == "U") ? $4 : ($3 == "" ? $12 : "")
        key = $1 SUBSEP $2 SUBSEP $3 SUBSEP detail
        if (!seen[key]++) print
      }' "$prev" "$tmp/parsed" | sort -s -t $'\t' -k2,2n | tail -400
  ) > "$tmp/kills.tsv" || return 0
  mv -f "$tmp/kills.tsv" "$OOM_DIR/kills.tsv" || return 0
  if [ -z "$from" ]; then
    from=$cut
    oom_checkpoint from "$from" || return 0
  fi
  if [ -n "$until" ]; then
    if [ "$until" = "$now" ] && [ -n "$next_cursor" ]; then
      oom_checkpoint cursor "$next_cursor" || return 0
      oom_checkpoint read_at "$now" || return 0
      rm -f "$OOM_DIR/backfill_until" "$OOM_DIR/backfill_span" || return 0
    else
      oom_checkpoint backfill_until "$until" || return 0
      if [ -n "$saved_span" ] && [ "$((SECONDS - began))" -lt 10 ]; then
        span=$((span * 2)); [ "$span" -le "$max_span" ] || span=$max_span
        oom_checkpoint backfill_span "$span" || return 0
      fi
    fi
    [ "$until" = "$now" ] || return 0
  else
    if [ -n "$next_cursor" ] && [ "$next_cursor" != "$cur" ]; then
      oom_checkpoint cursor "$next_cursor" || return 0
    fi
    oom_checkpoint read_at "$now" || return 0
  fi

  awk -F'\t' -v now="$now" -v from="$from" -v cut="$cut" -v max="$OOM_MAX" "$OOM_JSON" \
    /etc/passwd "$OOM_DIR/kills.tsv" > "$OOM_OUT.tmp.$$" 2>/dev/null && mv -f "$OOM_OUT.tmp.$$" "$OOM_OUT"
  rm -f "$OOM_OUT.tmp.$$"
  chmod 0644 "$OOM_OUT" 2>/dev/null || true
)

case "${1:-scan}" in
  scan) scan; oom_scan ;;
  process-spool) process_spool ;;
  *) echo "usage: $0 [scan|process-spool]" >&2; exit 2 ;;
esac
HELPER_EOF
chmod 0755 "$HELPER.new" && mv -f "$HELPER.new" "$HELPER"
chmod 0755 "$HELPER"
chown root:root "$HELPER"

cat > /etc/systemd/system/kervax-units.service <<EOF
[Unit]
Description=Kervax: failed systemd units (read only)
[Service]
Type=oneshot
ExecStart=$HELPER scan
Nice=10
# a read helper waits behind the node's own disk work; MemoryHigh only slows it down (the page
# cache of its journal reads is reclaimed first), systemd before 231 ignores it with a warning
IOSchedulingClass=best-effort
IOSchedulingPriority=7
MemoryHigh=256M
TimeoutStartSec=3min
EOF
cat > /etc/systemd/system/kervax-units.timer <<'EOF'
[Unit]
Description=Kervax: check for failed systemd units every minute
[Timer]
OnBootSec=1min
OnUnitActiveSec=1min
[Install]
WantedBy=timers.target
EOF

# -- restart/reset requests from the panel through the spool --
if getent group "$AGENT_USER" >/dev/null 2>&1; then
  install -d -o root -g "$AGENT_USER" -m 0730 "$REQ_DIR"
  install -d -o root -g "$AGENT_USER" -m 0750 "$RES_DIR"
  # whatever the agent could leave there while the directory was its to write (0.5): only answers stay
  find "$RES_DIR" -mindepth 1 \( ! -type f -o ! -name '*.res' \) -exec rm -rf {} + 2>/dev/null || true
  # the agent runs under ProtectSystem=strict: let it write the spool in /var/lib/kervax
  if systemctl cat kervax-agent >/dev/null 2>&1 \
     && [ ! -f /etc/systemd/system/kervax-agent.service.d/kervax-spool.conf ]; then
    install -d -m 0755 /etc/systemd/system/kervax-agent.service.d
    printf '[Service]\nReadWritePaths=/var/lib/kervax\n' \
      > /etc/systemd/system/kervax-agent.service.d/kervax-spool.conf
    systemctl daemon-reload 2>/dev/null || true
    systemctl try-restart kervax-agent 2>/dev/null || true
  fi
  cat > /etc/systemd/system/kervax-units-req.service <<EOF
[Unit]
Description=Kervax: restart/reset requests for failed units from the panel
[Service]
Type=oneshot
ExecStart=$HELPER process-spool
TimeoutStartSec=10min
EOF
  cat > /etc/systemd/system/kervax-units-req.path <<EOF
[Unit]
Description=Kervax: watch the failed units request spool
[Path]
DirectoryNotEmpty=$REQ_DIR
Unit=kervax-units-req.service
[Install]
WantedBy=multi-user.target
EOF
else
  echo "· no Kervax agent group on this node: restart from the panel is not installed." >&2
fi

systemctl daemon-reload
systemctl enable --now kervax-units.timer >/dev/null 2>&1 || true
[ -d "$REQ_DIR" ] && systemctl enable --now kervax-units-req.path >/dev/null 2>&1 || true
systemctl start --no-block kervax-units.service >/dev/null 2>&1 || true

echo "$KERVAX_SETUP_VERSION" > "$STATE_DIR/versions/units-setup.ver"
chmod 0644 "$STATE_DIR/versions/units-setup.ver"
echo "✓ units-setup: failed systemd units -> $OUT (every minute); restart/reset through $REQ_DIR."
