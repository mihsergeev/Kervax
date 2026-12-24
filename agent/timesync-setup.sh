#!/usr/bin/env bash
# Kervax: enable one-click clock synchronisation from the panel.
#
# Running as the unprivileged `kervax` with NoNewPrivileges, the agent cannot step the
# clock — that requires root. So the agent drops a request into the spool
# /var/lib/kervax/tsync-req, a root path unit runs a narrow helper (NTP sync with an HTTP
# fallback) and writes the answer to /var/lib/kervax/tsync-res. The agent stays isolated.
# There is exactly one action (sync), and the panel URL used for the fallback is
# validated. Run as root on the node. Without this helper the panel only shows a
# copy-paste command.
#
# 0.3: the answer directory was the agent's to write (0770) while root wrote the answer there by a
# fixed name and made it 0644 after the move: a symlink planted by the agent led root to overwrite
# any file and open it to everybody (/etc/shadow). The directory is root's now (0750, the agent
# reads), answers are written through mktemp and moved in already 0644, and root removes the ones
# the agent did not take within 10 minutes. A request that is a symlink or not a regular file is
# dropped unread, and only its first 4 KB are read. The panel URL for the HTTP fallback came from
# the request and any https:// passed: the agent could set the node's clock to any date from a
# server of its own. It is taken only if it is the url of an agent config of this node
# (/etc/kervax-agent*.conf), with its proxy, and a step of more than 6 hours is refused.
#
# 0.4: the 6-hour limit held for one request, and the requests could follow one another: the
# panel stepped the clock back 6 hours at a time as far as it liked, and the agent's check that
# a signed release is fresh (it uses the node's clock) let through an old release again. The
# helper keeps the latest time it has seen in $FLOOR (root's file) and the HTTP fallback does
# not move the clock more than 6 hours behind it. A sync confirmed by the time daemon resets the
# mark to its time.
#
# 0.5: forward it was the same: each request could step the clock up to 6 hours ahead, and the
# mark went ahead with it, so requests one after another moved it into the future as far as the
# panel liked (certificates and signed releases not valid yet, expired tokens and leases). The
# HTTP fallback now keeps how far it has stepped the clock forward during this boot in $FORWARD
# (root's file, the boot id and the seconds): all its forward steps of one boot together stay
# within 6 hours. A step back does not give any of it back. A sync confirmed by the time daemon
# starts the count over; a reboot does too, and a reboot is not the panel's to make.
# 0.9: a spool request is read once, without following a symlink and without waiting on a FIFO:
# swapped in between the check and the read, either one held the helper.
# 0.8: no change in behaviour, one check written as if-then (shellcheck SC2015).
# 0.7: 0.6 gave 6 hours more for every day of uptime, so a node up for a month could be walked
# ahead by a week in a series of requests. The budget is 6 hours once, and 30 minutes more for
# every 24 hours of uptime: enough for the drift of a clock without NTP, not for a jump.
# 0.6: the 6 hours of one boot grow with its uptime, 6 hours more for every 24 hours the node has
# run (the uptime, not the clock: a step does not change it), so a node up for weeks can still be
# set right by its panel now and then, and a quick series of requests stays within 6 hours.
# The lookup of the panel URL in the agent configs no longer ends the helper silently: grep
# exits 2 on the missing /etc/kervax-agent-*.conf of a node with one agent, and with pipefail the
# fallback was never reached there.
# 0.10: the version marker is written after the installation: an interrupted one looked finished.
# Requests of one batch run by command number: by the text of the name 100 came before 99.
set -euo pipefail

HELPER_DIR=/lib65/kervax
HELPER="$HELPER_DIR/kervax-timesync-helper"
STATE_DIR=/var/lib/kervax
REQ_DIR="$STATE_DIR/tsync-req"
RES_DIR="$STATE_DIR/tsync-res"
AGENT_USER=kervax

KERVAX_SETUP_VERSION=0.10  # MAJOR.MINOR; compared component-wise
KERVAX_SETUP_ALWAYS=1     # safe on any node, so it is installed on the first pass too
if ! getent group "$AGENT_USER" >/dev/null 2>&1; then
  echo "No Kervax agent on this node (group '$AGENT_USER' is missing). Add the node in the panel first." >&2
  exit 2
fi
install -d -m 0755 "$HELPER_DIR" "$STATE_DIR" /var/lib/kervax/versions
# spool: the agent (kervax) drops requests (-wx) and reads answers (r-x); answers are root's
install -d -o root -g "$AGENT_USER" -m 0730 "$REQ_DIR"
install -d -o root -g "$AGENT_USER" -m 0750 "$RES_DIR"
# whatever the agent could leave there while the directory was its to write (0.2): only answers stay
find "$RES_DIR" -mindepth 1 \( ! -type f -o ! -name '*.res' \) -exec rm -rf {} + 2>/dev/null || true
# the agent runs under ProtectSystem=strict — allow it to write the spool in /var/lib/kervax
if systemctl cat kervax-agent >/dev/null 2>&1; then
  install -d -m 0755 /etc/systemd/system/kervax-agent.service.d
  cat > /etc/systemd/system/kervax-agent.service.d/kervax-spool.conf <<'DROPIN'
[Service]
ReadWritePaths=/var/lib/kervax
DROPIN
  systemctl daemon-reload 2>/dev/null || true
  systemctl try-restart kervax-agent 2>/dev/null || true
fi

# Written next to the old one and swapped in with mv: bash reads a running script as it goes,
# and rewriting it in place (cat >) made a run that was in progress continue from the same
# byte offset in the new text - a syntax error in the middle of a line and a failed unit.
cat > "$HELPER.new" <<'HELPER_EOF'
#!/usr/bin/env bash
# Kervax timesync helper (root): start or force clock synchronisation; when outbound NTP
# is blocked, fall back roughly to the panel's clock over HTTP. One action only: sync.
set -euo pipefail
REQ_DIR=/var/lib/kervax/tsync-req
RES_DIR=/var/lib/kervax/tsync-res
MAX_STEP=21600  # the HTTP fallback does not move the clock further than 6 hours
# the latest time this helper has seen (epoch seconds): the HTTP fallback does not step the clock
# more than MAX_STEP behind it, so repeated requests cannot walk it back step by step
FLOOR=/var/lib/kervax/tsync-floor
# how far the HTTP fallback has stepped the clock forward during this boot: "<boot id> <seconds>".
# All its forward steps of one boot together stay within MAX_STEP
FORWARD=/var/lib/kervax/tsync-forward
BOOT_ID=/proc/sys/kernel/random/boot_id
UPTIME=/proc/uptime

# _floor: the mark, or 0 when there is none (a symlink or anything but a number is ignored)
_floor() {
  local f=""
  [ -f "$FLOOR" ] && [ ! -L "$FLOOR" ] && f=$(head -c 12 "$FLOOR" 2>/dev/null | tr -cd '0-9')
  echo "${f:-0}"
}
_set_floor() {
  local t
  t=$(mktemp "$FLOOR.XXXXXX") || return 0
  echo "$1" > "$t" && chmod 0644 "$t" && mv -fT "$t" "$FLOOR" || rm -f "$t"
}

# _forward: seconds stepped forward during this boot (0 for a mark of another boot or none)
_boot() { tr -cd '0-9a-f-' < "$BOOT_ID" 2>/dev/null | head -c 64; }
_forward() {
  local b s
  if [ ! -f "$FORWARD" ] || [ -L "$FORWARD" ]; then echo 0; return; fi
  read -r b s < <(head -c 128 "$FORWARD" 2>/dev/null) || true
  s=$(printf '%s' "${s:-}" | tr -cd '0-9' | head -c 12)
  if [ -n "${b:-}" ] && [ "$b" = "$(_boot)" ]; then echo "${s:-0}"; else echo 0; fi
}
# _budget: how far this boot's forward steps may go in all: MAX_STEP once, and DRIFT_STEP more for
# every 24 hours of uptime (seconds since the boot, which no step of the clock changes)
DRIFT_STEP=1800
_budget() {
  local up
  up=$(cut -d. -f1 "$UPTIME" 2>/dev/null | tr -cd '0-9' | head -c 12)
  echo $((MAX_STEP + ${up:-0} * DRIFT_STEP / 86400))
}
_set_forward() {
  local t
  t=$(mktemp "$FORWARD.XXXXXX") || return 0
  { echo "$(_boot) $1" > "$t" && chmod 0644 "$t" && mv -fT "$t" "$FORWARD"; } || rm -f "$t"
}

# the active time daemon ('' = none is running)
_active_timed() {
  local s
  for s in systemd-timesyncd chronyd chrony ntpd ntpsec openntpd; do
    [ "$(systemctl is-active "$s" 2>/dev/null)" = active ] && { echo "$s"; return; }
  done
}

cmd_sync() {
  local panel="$1" svc method note synced=no i httpdate now when proxy="" c floor ahead spent budget
  # the fallback panel URL: only https:// and only the url of an agent config of this node (the
  # request comes from the agent, the configs are written by the install), with its proxy
  case "$panel" in https://*) ;; *) panel="" ;; esac
  if [ -n "$panel" ]; then
    c=$(grep -lxF "url=$panel" /etc/kervax-agent.conf /etc/kervax-agent-*.conf 2>/dev/null | head -1 || true)
    if [ -n "$c" ]; then proxy=$(sed -n 's/^proxy=//p' "$c" | head -1); else panel=""; fi
  fi
  # 1) is a daemon present? if not, start systemd-timesyncd (usually preinstalled)
  svc="$(_active_timed || true)"
  if [ -z "$svc" ]; then
    timedatectl set-ntp true >/dev/null 2>&1 || true
    systemctl start systemd-timesyncd >/dev/null 2>&1 || true
    svc="$(_active_timed || true)"
  fi
  # 2) force a sync (step the clock at once instead of a slow slew)
  case "$svc" in
    chrony*)          chronyc -a makestep >/dev/null 2>&1 || chronyc makestep >/dev/null 2>&1 || true; method="chrony makestep" ;;
    systemd-timesyncd*) timedatectl set-ntp true >/dev/null 2>&1 || true; systemctl restart systemd-timesyncd >/dev/null 2>&1 || true; method="timesyncd" ;;
    *)                method="" ;;
  esac
  # 3) confirm the sync USING THE DAEMON'S OWN CHECK. On chrony nodes timedatectl often
  #    reports NTPSynchronized=no while chrony is already in sync, so ask chrony itself
  #    (waitsync: up to 15 attempts, 1s apart, until the correction is below 0.5s; rc 0 = ok).
  case "$svc" in
    chrony*) chronyc waitsync 15 0.5 0 1 >/dev/null 2>&1 && synced=yes ;;
  esac
  if [ "$synced" != yes ]; then
    for i in $(seq 1 20); do
      [ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null)" = yes ] && { synced=yes; break; }
      # systemd older than 239 (CentOS 7) has no "timedatectl show": read the status text
      LC_ALL=C timedatectl status 2>/dev/null | grep -iE '^ *(NTP|System clock) synchronized: yes' >/dev/null && { synced=yes; break; }
      sleep 1
    done
  fi
  now="$(date '+%F %T %Z' 2>/dev/null || date)"
  if [ "$synced" = yes ]; then
    _set_floor "$(date +%s)"
    rm -f "$FORWARD"
    echo "OK clock synchronised (${method:-ntp}) - NTPSynchronized=yes, now $now"
    return 0
  fi
  # 4) NTP unreachable (outbound UDP 123 blocked?) -> HTTP fallback to the panel's clock
  if [ -n "$panel" ]; then
    # the mark moves only with a step that is made: a refused one leaves it as it was
    floor=$(_floor); [ "$(date +%s)" -gt "$floor" ] && floor=$(date +%s)
    httpdate="$(curl -q -sI --max-time 10 ${proxy:+-x "$proxy"} "$panel/" 2>/dev/null | grep -i '^date:' | head -1 | cut -d' ' -f2- | tr -d '\r')"
    when=""; [ -n "$httpdate" ] && when=$(date -d "$httpdate" +%s 2>/dev/null || echo "")
    if [ -n "$when" ] && [ $((when - $(date +%s))) -gt $MAX_STEP -o $(($(date +%s) - when)) -gt $MAX_STEP ]; then
      echo "the panel's clock differs from this node's by more than 6 hours ($httpdate) - not stepped; set the time by hand (date -s) or open outbound UDP 123" >&2
      return 2
    fi
    if [ -n "$when" ] && [ $((floor - when)) -gt $MAX_STEP ]; then
      echo "the panel's time ($httpdate) is more than 6 hours behind the latest time this helper has seen ($(date -d "@$floor" '+%F %T %Z' 2>/dev/null), kept in $FLOOR) - not stepped; set the time by hand (date -s, then remove $FLOOR if it is wrong) or open outbound UDP 123" >&2
      return 2
    fi
    # forward: all steps of this boot together within MAX_STEP, so requests one after another
    # cannot walk the clock ahead either
    ahead=$((${when:-0} - $(date +%s))); spent=$(_forward)
    budget=$(_budget)
    if [ -n "$when" ] && [ "$ahead" -gt 0 ] && [ $((spent + ahead)) -gt "$budget" ]; then
      echo "the panel's time ($httpdate) would step the clock ahead by ${ahead}s, and this helper has already stepped it ahead by ${spent}s since the boot: more than ${budget}s in all (6 hours, and 30 minutes more for every day of uptime) - not stepped; set the time by hand (date -s) or open outbound UDP 123" >&2
      return 2
    fi
    if [ -n "$when" ] && date -s "@$when" >/dev/null 2>&1; then
      _set_floor "$floor"
      [ "$ahead" -gt 0 ] && _set_forward $((spent + ahead))
      echo "OK NTP unreachable - the clock was set from the panel (coarse, to the second): $(date '+%F %T %Z'). For accurate sync open outbound UDP 123 (e.g. ufw allow out 123/udp)"
      return 0
    fi
  fi
  echo "could not synchronise: daemon='${svc:-none}', NTPSynchronized=no. Outbound NTP (UDP 123) appears blocked and the HTTP fallback did not work - open the port or check access to the panel" >&2
  return 2
}

cmd_process_spool() {
  local req id panel line k v out ok t
  # answers the agent did not take (it timed out): the directory is root's, the agent cannot remove them
  find "$RES_DIR" -maxdepth 1 -type f -mmin +10 -delete 2>/dev/null || true
  # by command number; the glob then takes what is named otherwise, and what is done is gone by then
  for req in $(ls "$REQ_DIR" | sort -t- -k1,1n -k2,2n | sed -n "s|^[0-9][0-9]*-[0-9][0-9]*\.req\$|$REQ_DIR/&|p") "$REQ_DIR"/*.req; do
    [ -e "$req" ] || [ -L "$req" ] || continue
    id="$(basename "$req" .req)"
    # a symlink or a fifo the agent left would make root read whatever it points at
    if [ -L "$req" ] || [ ! -f "$req" ]; then rm -f "$req"; continue; fi
    case "$id" in ''|*[!0-9-]*) rm -f "$req"; continue ;; esac
    panel=""
    while IFS= read -r line; do
      k="${line%%=*}"; v="${line#*=}"
      case "$k" in panel_url) panel="$v" ;; esac
    done < <(timeout 5 dd if="$req" iflag=nofollow,nonblock bs=4096 count=1 status=none 2>/dev/null)
    rm -f "$req"
    out=""; ok=false
    if out="$(cmd_sync "$panel" 2>&1)"; then ok=true; fi
    t=$(mktemp "$RES_DIR/.res.XXXXXX") || continue
    printf 'ok=%s\noutput=%s\n' "$ok" "$(printf '%s' "$out" | tr '\n' ' ')" > "$t"
    chmod 0644 "$t"; mv -fT "$t" "$RES_DIR/$id.res"
  done
}

case "${1:-}" in
  sync)          shift; cmd_sync "${1:-}" ;;
  process-spool) cmd_process_spool ;;
  *) echo "usage: $0 {sync [https://panel]|process-spool}" >&2; exit 2 ;;
esac
HELPER_EOF
chmod 0755 "$HELPER.new" && mv -f "$HELPER.new" "$HELPER"
chmod 0755 "$HELPER"; chown root:root "$HELPER"

# path unit: as soon as the agent drops a request, root executes it immediately
cat > /etc/systemd/system/kervax-tsync-req.service <<UNIT_EOF
[Unit]
Description=Kervax timesync request processor
[Service]
Type=oneshot
ExecStart=$HELPER process-spool
UNIT_EOF
cat > /etc/systemd/system/kervax-tsync-req.path <<UNIT_EOF
[Unit]
Description=Kervax timesync request spool watch
[Path]
DirectoryNotEmpty=$REQ_DIR
Unit=kervax-tsync-req.service
[Install]
WantedBy=multi-user.target
UNIT_EOF
systemctl daemon-reload
systemctl enable --now kervax-tsync-req.path >/dev/null 2>&1 || true
echo "$KERVAX_SETUP_VERSION" > /var/lib/kervax/versions/timesync-setup.ver
chmod 0644 /var/lib/kervax/versions/timesync-setup.ver
"$HELPER" process-spool >/dev/null 2>&1 || true

echo "timesync-setup: done -> $HELPER; one-click sync through the spool $REQ_DIR."
