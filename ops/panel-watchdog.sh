#!/bin/bash
# Kervax host watchdog (a dead man's switch, outside docker).
#
# A panel cannot report its own death through its own channel, so an observer OUTSIDE its
# process is required. This script is that observer, running on the panel host: it reads the
# heartbeat the scheduler writes every minute into <data>/heartbeat
# (backend/app/heartbeat.py) and sends to Telegram/webhook INDEPENDENTLY when:
#   * the heartbeat is stale (>MAX_AGE) - the container, scheduler or database is dead or hung;
#   * alerts_ok=0 - the panel's own alert-channel self-test failed (expired token, Telegram
#     blocked);
#   * the scheduler loop is stuck: the heartbeat is fresh (it is written by its own task), but
#     the last tick started longer than tick_max ago (an await without a timeout, a lock wait);
#   * a scheduler stage has been failing for STAGE_STRIKES ticks in a row (stage_fail), e.g.
#     the server alerts stage crashing on one node - the details are in "Panel errors".
# Credentials (token, chat, mirror) come from the heartbeat itself, so it gets through even
# when the panel and the database no longer answer. It alerts only on a state change. A message
# that no channel confirmed is repeated: see say_state below.
#
# INSTALLATION (on the panel host, as root):
#   install -D -m755 ops/panel-watchdog.sh /lib65/scripts/kervax-panel-watchdog.sh
#   mkdir -p /lib65/kervax   # not install -d -m...: the directory may be shared with agent helpers
#   # the heartbeat is found by itself (see HB below); KERVAX_HEARTBEAT=<path> sets it outright
# The state directory (STATE below) must exist: without it the state is never saved, every run
# starts from zero strikes, so with STRIKES=2 an alarm (and the recovery) is never sent.
#   echo '*/5 * * * * root /lib65/scripts/kervax-panel-watchdog.sh' > /etc/cron.d/kervax-watchdog
#   chmod 644 /etc/cron.d/kervax-watchdog
# (the script lives in /lib65 because /usr is excluded from backups; the cron config is in /etc.)

set -u
# The heartbeat file on the host, when KERVAX_HEARTBEAT is not given: data/heartbeat in the compose
# working directory of the database container (quickstart installs into /opt/kervax, ops/deploy.sh
# into /app/kervax), else in the first of the usual places that has one - also when docker itself
# does not answer, which is exactly when the alarm is needed.
hb_path() {
  local d
  d=$(timeout 10 docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' \
      "${KERVAX_DB_CONTAINER:-kervax-db-1}" 2>/dev/null) || d=""
  case "$d" in /*) [ -f "$d/data/heartbeat" ] && { echo "$d/data/heartbeat"; return; } ;; esac
  for d in /app/kervax /opt/kervax /root/kervax; do
    [ -f "$d/data/heartbeat" ] && { echo "$d/data/heartbeat"; return; }
  done
  echo /root/kervax/data/heartbeat
}
HB="${KERVAX_HEARTBEAT:-$(hb_path)}"
STATE="${KERVAX_WD_STATE:-/lib65/kervax/watchdog.state}"
MAX_AGE="${KERVAX_HB_MAX_AGE:-600}"                       # seconds: an older heartbeat raises an alarm
STRIKES="${KERVAX_WD_STRIKES:-2}"                        # consecutive failing checks before alarming
STAGE_STRIKES="${KERVAX_WD_STAGE_STRIKES:-5}"            # ticks in a row a stage may fail before alarming
NOW=$(date +%s)

# The heartbeat is read once: a regular file only (a symlink counts as missing), as a bounded
# snapshot with a timeout. nofollow refuses a symlink swapped in after the check right at open,
# nonblock keeps a FIFO from hanging root, and all values come from the same read (one read of up
# to 64 KB returns the whole regular file)
hb_ok=0; hb=""
if [ -f "$HB" ] && [ ! -L "$HB" ]; then
  hb_ok=1; hb=$(timeout 5 dd if="$HB" iflag=nofollow,nonblock bs=65536 count=1 status=none 2>/dev/null | tr -d '\000')
fi
val() { printf '%s\n' "$hb" | grep -m1 "^$1=" | cut -d= -f2-; }
# A number from the heartbeat or the state file: digits only (anything else is 0, so it never
# reaches arithmetic: "NOW[$(cmd)]" would run cmd), base 10 ("08" is not octal), at most 18 digits
num() { case "$1" in ''|*[!0-9]*) echo 0;; *) [ "${#1}" -gt 18 ] && echo 0 || echo $(( 10#$1 ));; esac; }

# One request; $1 the address, then the arguments of curl. 0 - accepted (HTTP 2xx, a redirect is not one:
# nobody follows it), 1 - refused or no answer in time: the other side may have taken the message all the
# same, 2 - the request did not leave (no DNS, no connection, no TLS): nobody has it
post() {
  local url="$1" out; shift
  out=$(printf 'url = "%s"\n' "$url" | curl -q -g -s --max-time 15 --proto =http,https -K - \
    -o /dev/null -w '%{http_code} %{size_request}' "$@" 2>/dev/null)
  case "$out" in 2??" "*) return 0;; ""|*" 0") return 2;; esac
  return 1
}

# 0 - a channel accepted the message, or there is none at all; otherwise the best guess of post: 1 or 2
send() {
  local msg="$1" token chat api hook tried=0 sent=0 maybe=0
  token=$(val tg_token); chat=$(val tg_chat); api=$(val tg_api); hook=$(val webhook)
  # The heartbeat is written by the container, while this curl runs as root: values go only as
  # the address and data. A non-http(s) address ("-K file", file://) is dropped; addresses,
  # token and chat must have no spaces or control characters. A chat may be a negative id
  # (-100...): it sits inside chat_id=, so it never becomes an option.
  # The address carries the bot token (and a webhook its own secret), so it goes to curl in its
  # config on stdin, not in argv: /proc/<pid>/cmdline is open to every user of the host. A quote or
  # a backslash would end or change the quoted value there: such an address is not used either
  case "$api" in *[[:space:][:cntrl:]\"\\]*) api="https://api.telegram.org";; http://*|https://*) ;;
    *) api="https://api.telegram.org";; esac
  case "$hook" in *[[:space:][:cntrl:]\"\\]*) hook="";; http://*|https://*) ;; *) hook="";; esac
  case "$token" in -*|*[[:space:][:cntrl:]\"\\]*) token="";; esac
  case "$chat" in -|-*[!0-9]*|*[[:space:][:cntrl:]]*) chat="";; esac
  if [ -n "$token" ] && [ -n "$chat" ]; then
    tried=1
    post "$api/bot$token/sendMessage" --data-urlencode "chat_id=$chat" --data-urlencode "text=$msg" \
      --data-urlencode "disable_web_page_preview=true"
    case $? in 0) sent=1;; 1) maybe=1;; esac
  fi
  if [ -n "$hook" ]; then
    tried=1
    post "$hook" -H 'Content-Type: application/json' --data "$(json_text "$msg")"
    case $? in 0) sent=1;; 1) maybe=1;; esac
  fi
  [ "$tried" = 1 ] && [ "$sent" = 0 ] || return 0
  [ "$maybe" = 1 ] && return 1
  return 2
}

# {"text": <msg>} for the webhook. The panel name comes from the heartbeat and may carry control
# characters: escaping only \ and " left them raw and broke the JSON. python3 escapes everything,
# without it control characters are dropped.
json_text() {
  local body=""
  if command -v python3 >/dev/null 2>&1; then
    body=$(printf '%s' "$1" | python3 -I -c 'import json, sys
sys.stdout.write(json.dumps({"text": sys.stdin.buffer.read().decode("utf-8", "replace")}))' 2>/dev/null)
  fi
  [ -n "$body" ] || body="{\"text\": \"$(printf '%s' "$1" | tr -d '[:cntrl:]' | sed 's/\\/\\\\/g; s/"/\\"/g')\"}"
  printf '%s' "$body"
}

problem=""
if [ "$hb_ok" -eq 0 ]; then
  problem="heartbeat missing; check the scheduler"
else
  ts=$(num "$(val ts)"); ok=$(val alerts_ok); age=$(( NOW - 10#$ts ))
  if [ "$ts" -eq 0 ] || [ "$age" -gt "$MAX_AGE" ]; then
    problem="no heartbeat for ${age}s; check the panel"
  elif [ "$ts" -gt $(( NOW + 300 )) ]; then
    # a negative age would pass as fresh forever: a heartbeat from the future is not one
    problem="heartbeat is $(( 10#$ts - NOW ))s in the future; check the panel and host clocks"
  elif [ "$ok" = "0" ]; then
    problem="alert delivery failed; check Telegram and the token"
  else
    # older panels do not write these lines: empty values mean "nothing to check"
    tick=$(num "$(val tick)"); tick_max=$(num "$(val tick_max)"); sf=$(val stage_fail)
    sf_n=$(num "${sf%% *}")
    if [ "$tick" -gt 0 ] && [ "$tick_max" -gt 0 ] && [ $(( NOW - 10#$tick )) -gt "$tick_max" ]; then
      problem="tick stuck for $(( NOW - 10#$tick ))s; see Panel errors"
    elif [ "$sf_n" -ge "$STAGE_STRIKES" ]; then
      problem="stage failed ${sf_n} ticks; see Panel errors"
    fi
  fi
fi

# which panel exactly (from the heartbeat), so the alert says what went down
panel=$(val panel)
[ -z "$panel" ] && panel="$(hostname)"
[ "${#panel}" -gt 64 ] && panel="$(hostname)"
tag="🚑 Kervax watchdog [$panel]"

# Debounce: an alarm is sent only after STRIKES consecutive failing checks, so short-lived
# events (a panel restart during a deploy, a single channel blip) do not wake the watchdog.
# State, one value per line: what was said last (ok|problem, with "?" when it was sent and nobody confirmed
# it), the streak, how many times in a row that message was sent unconfirmed, the time of the last one.
# Two lines only, as before 1.8.225, read as confirmed.
alerted=$(sed -n 1p "$STATE" 2>/dev/null)
case "$alerted" in ok|problem|ok\?|problem\?) ;; *) alerted=ok;; esac
strikes=$(num "$(sed -n 2p "$STATE" 2>/dev/null)")
tries=$(num "$(sed -n 3p "$STATE" 2>/dev/null)"); last=$(num "$(sed -n 4p "$STATE" 2>/dev/null)")

# Tell the state $1 (ok|problem) with the text $2. A webhook that takes the message and answers with an
# error would get it on every run: three times in a row, then once an hour. That the message was sent is
# remembered, so the recovery follows an alarm nobody confirmed. A request that did not leave the host
# reached nobody: it is not counted, and the next run sends it at once. The recovery is given up after a day
say_state() {
  [ "$alerted" = "$1?" ] || tries=0
  [ "$tries" -lt 3 ] || [ $(( NOW - last )) -ge 3600 ] || [ "$last" -gt "$NOW" ] || return 0
  send "$2"
  case $? in
    0) alerted=$1; tries=0;;
    1) alerted="$1?"; tries=$(( tries + 1 )); last=$NOW
       [ "$1" = ok ] && [ "$tries" -ge 27 ] && { alerted=ok; tries=0; };;
  esac
}

if [ -n "$problem" ]; then
  strikes=$(( 10#$strikes + 1 ))
  [ "$alerted" = problem ] || [ "$strikes" -lt "$STRIKES" ] || say_state problem "$tag: $problem"
else
  strikes=0
  [ "$alerted" = ok ] || say_state ok "✅ Kervax watchdog [$panel]: the panel is back to normal."
fi
printf '%s\n%s\n%s\n%s\n' "$alerted" "$strikes" "$tries" "$last" > "$STATE"

# No heartbeat - no channel either (token, chat and webhook come from it): such a watchdog alarms
# nobody, and a wrong path kept it silent for good. Say it where root will see it.
if [ "$hb_ok" -eq 0 ]; then
  echo "no heartbeat at $HB: nothing to watch and no channel to alert (KERVAX_HEARTBEAT=<path>)" >&2
  logger -t kervax-watchdog -p daemon.err "no heartbeat at $HB: nothing to watch and no channel to alert" 2>/dev/null || true
  exit 1
fi
