#!/bin/sh
# Kervax: sync agent IPs into the host firewall (outside docker).
#
# The panel maintains <data>/agent_allow_ips - the addresses from which the agents of added
# servers reach INTO the panel (the "server IP" field in the form). If the panel host is
# firewalled with ufw or firewalld, this script allows those addresses on 80/443.
# With neither ufw nor firewalld present it exits quietly (a panel behind a Caddy allow-list
# does not need it: /api/agent/* is open there and protected by agent tokens).
#
# Installation (example; scripts live in /lib65 because it is backed up, /usr is not):
#   install -D -m755 ops/agent-firewall-sync.sh /lib65/kervax/agent-firewall-sync.sh
#   echo '*/2 * * * * root KERVAX_AGENT_IPS=/app/kervax/data/agent_allow_ips /lib65/kervax/agent-firewall-sync.sh' \
#     > /etc/cron.d/kervax-agent-fw
#   chmod 644 /etc/cron.d/kervax-agent-fw
#
# Cron alone opens a new server's address up to 2 minutes late, and the install command waits
# that long. The path unit next to this script runs it the moment the panel rewrites the list
# (cron stays as a safety net):
#   install -m644 ops/kervax-agent-fw.service ops/kervax-agent-fw.path /etc/systemd/system/
#   systemctl daemon-reload && systemctl enable --now kervax-agent-fw.path
# (both units assume /app/kervax/data and /lib65/kervax - edit them if yours differ)
#
# What is actually open goes back to the panel in <data>/agent_allow_ips.applied: the install
# window shows "address open" or "opening" from it, and its age tells the panel whether this
# script runs at all.
#
# SYNC BOTH WAYS: adding a server opens access, removing it closes access again.
# To make automatic removal safe, the script touches ONLY the addresses it opened itself: it
# keeps that list in its own state file (STATE). Rules created by hand or by anything else are
# invisible to it and never removed, even if the address matches.
# To disable removal (previous behaviour, additions only): KERVAX_FW_PRUNE=0.

set -eu

# cron provides a trimmed PATH (/usr/bin:/bin) while ufw and firewall-cmd live in sbin;
# without this the script silently concluded "no firewall" and opened nothing.
# Appended, not prepended: a PATH that already has ufw first (tests with a stub) keeps it
PATH=$PATH:/usr/local/sbin:/usr/sbin:/sbin

IPS_FILE="${KERVAX_AGENT_IPS:-/app/kervax/data/agent_allow_ips}"
APPLIED="${KERVAX_FW_APPLIED:-$IPS_FILE.applied}"
STATE="${KERVAX_FW_STATE:-/var/lib/kervax/agent-fw-opened}"
PRUNE="${KERVAX_FW_PRUNE:-1}"
LOCK="${KERVAX_FW_LOCK:-/run/kervax-agent-fw.lock}"
[ -r "$IPS_FILE" ] || exit 0
# cron and the path unit may fire together: one run at a time
if command -v flock >/dev/null 2>&1; then
  exec 9>"$LOCK" && flock -w 60 9 || exit 0
fi

# The data directory is writable by the panel's container while this script runs as root: any
# name there may be a symlink to a host file, a FIFO or a device node, swapped in at any moment.
# snapshot: a regular file only (a symlink counts as missing), read once and bounded; nofollow
# refuses a symlink swapped in after the check right at open, nonblock keeps a FIFO from hanging
# root, timeout bounds a device. A failed read (a symlink swapped in, a dd or timeout without
# these options) is not an empty list: it fails, and the run leaves rules, state and the report
# alone instead of acting on "no addresses".
snapshot() {
  if [ -f "$1" ] && [ ! -L "$1" ]; then
    _snap=$({ timeout 5 dd if="$1" iflag=nofollow,nonblock bs=65536 count=64 status=none 2>/dev/null \
      || echo __kvx_fail__; } | tr -d '\000\r')
    case "$_snap" in *__kvx_fail__) ;; *) printf '%s\n' "$_snap"; return 0 ;; esac
  fi
  logger -t kervax-agent-fw "could not read $1 as a regular file - leaving the rules alone" 2>/dev/null || true
  return 1
}
# publish: stdin to $1. A fixed "$1.tmp" could be a planted symlink, and root would overwrite and
# chmod the file it points to. The guard is the name: mktemp -u gives one the container cannot
# predict, so nothing sits there when noclobber creates it with O_EXCL (set -C opens an EXISTING
# non-regular file without O_EXCL). umask 022 makes it 0644 with no chmod by name, and mv -T
# renames over whatever sits at $1 (a symlink, also one to a directory) instead of following it.
publish() {
  _tmp=$(mktemp -u "$1.XXXXXXXXXX") || return 1
  if (umask 022 && set -C && cat > "$_tmp") 2>/dev/null && mv -fT "$_tmp" "$1" 2>/dev/null; then return 0; fi
  rm -f "$_tmp" 2>/dev/null
  return 1
}
IPS=$(snapshot "$IPS_FILE") || exit 0

CHANGED=0
REFUSED=""    # addresses firewalld would not take: not reported as open

have_ufw() { command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "^Status: active"; }
have_fwd() { command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1; }

add_ufw() {
  ip="$1"
  # INPUT - when the panel listens on a host port directly
  ufw status | grep -q "ALLOW IN[[:space:]]*$ip\b.*kervax-agent" || \
    ufw allow proto tcp from "$ip" to any port 80,443 comment kervax-agent >/dev/null 2>&1 || true
  # FORWARD - when the panel is behind docker-publish (ufw-docker): traffic to the container
  # goes through FORWARD, where a plain "ufw allow" does not apply - a route allow is needed
  ufw status | grep -q "ALLOW FWD[[:space:]]*$ip\b.*kervax-agent" || \
    ufw route allow proto tcp from "$ip" to any port 80,443 comment kervax-agent >/dev/null 2>&1 || true
}

del_ufw() {
  ip="$1"
  ufw delete allow proto tcp from "$ip" to any port 80,443 >/dev/null 2>&1 || true
  ufw route delete allow proto tcp from "$ip" to any port 80,443 >/dev/null 2>&1 || true
}

# the family of address $1 in a rich rule. It was ipv4 for everything: firewalld refuses such a rule for
# an IPv6 address, and the script reported the address as open and reloaded the firewall every run
fwd_family() { case "$1" in *:*) echo ipv6 ;; *) echo ipv4 ;; esac; }

add_firewalld() {
  ip="$1"
  for port in 80 443; do
    rule="rule family=$(fwd_family "$ip") source address=$ip port port=$port protocol=tcp accept"
    firewall-cmd --query-rich-rule="$rule" >/dev/null 2>&1 && continue
    if firewall-cmd --permanent --add-rich-rule="$rule" >/dev/null 2>&1; then
      CHANGED=1
    else
      logger -t kervax-agent-fw "firewalld refused to open port $port for $ip" 2>/dev/null || true
      case " $REFUSED " in *" $ip "*) ;; *) REFUSED="$REFUSED $ip" ;; esac
    fi
  done
}

del_firewalld() {
  ip="$1"
  for port in 80 443; do
    rule="rule family=$(fwd_family "$ip") source address=$ip port port=$port protocol=tcp accept"
    firewall-cmd --permanent --remove-rich-rule="$rule" >/dev/null 2>&1 || true
    CHANGED=1
  done
}

# The list of addresses opened BY THIS script. On the first run after an update it does not
# exist yet, so it is reconstructed from ufw by the kervax-agent comment; otherwise previously
# opened rules would become ownerless and never be removed.
mkdir -p "$(dirname "$STATE")" 2>/dev/null || true
if [ ! -f "$STATE" ]; then
  : > "$STATE" 2>/dev/null || true
  if have_ufw; then
    # the address is the THIRD field of "80,443/tcp  ALLOW  <ip>  # kervax-agent".
    # $(NF-1) cannot be used: it lands on "#", and the seeding silently produced nothing
    ufw status 2>/dev/null | grep "kervax-agent" | awk '{print $3}' \
      | grep -E '^[0-9a-fA-F.:/]+$' | sort -u > "$STATE" 2>/dev/null || : > "$STATE"
  fi
fi

# normalise: valid addresses only, no shell surprises coming from the file. Single addresses,
# never subnets: "0.0.0.0/0" in the list opened 80/443 of the panel host to everyone. The
# opened list below still accepts "/", so such a rule left from before is closed by step 2
DESIRED=$(printf '%s\n' "$IPS" | tr -s '[:space:]' '\n' \
          | grep -E '^([0-9]{1,3}\.){3}[0-9]{1,3}$|^[0-9a-fA-F]*:[0-9a-fA-F:.]*$' | sort -u || true)
OPENED=$(tr -d '\r' < "$STATE" | tr -s '[:space:]' '\n' \
         | grep -E '^[0-9a-fA-F.:/]+$' | sort -u || true)

# 1) open what is not open yet
for ip in $DESIRED; do
  if have_ufw; then add_ufw "$ip"
  elif have_fwd; then add_firewalld "$ip"
  fi
done

# 2) close what the panel no longer asks for (and only if we opened it ourselves).
#
# SAFETY CATCHES - learned the hard way: a run against the WRONG list file wiped every real
# rule at once and left the panel closed to the entire fleet. Hence:
#  * an empty list means "wrong file / the panel returned nothing", not "there are no servers"
#    - nothing is closed on that basis, it only goes into the log;
#  * at most MAXPRUNE addresses are removed per run: deleting a server is one or two entries,
#    while "minus ten" is almost always an accident - better noticed than locked out.
DESIRED_N=$(printf '%s\n' $DESIRED | grep -c . || true)
OPENED_N=$(printf '%s\n' $OPENED | grep -c . || true)
MAXPRUNE="${KERVAX_FW_MAXPRUNE:-3}"
if [ "$PRUNE" = "1" ] && [ "$DESIRED_N" = "0" ] && [ "$OPENED_N" != "0" ]; then
  logger -t kervax-agent-fw "the agent IP list is empty ($IPS_FILE) - leaving the rules alone" 2>/dev/null || true
  PRUNE=0
fi
CLOSED=""
if [ "$PRUNE" = "1" ]; then
  pruned=0
  for ip in $OPENED; do
    printf '%s\n' $DESIRED | grep -qx "$ip" && continue
    if [ "$pruned" -ge "$MAXPRUNE" ]; then
      logger -t kervax-agent-fw "more than $MAXPRUNE stale addresses - kept the rest, check the list" 2>/dev/null || true
      break
    fi
    if have_ufw; then del_ufw "$ip"
    elif have_fwd; then del_firewalld "$ip"
    fi
    pruned=$((pruned + 1))
    CLOSED="$CLOSED $ip"
    logger -t kervax-agent-fw "closed access for $ip (the server is gone from the panel)" 2>/dev/null || true
  done
fi

# State = what is ACTUALLY open (for ufw the firewall itself is queried), not what we
# intended: addresses kept by the safety catches would otherwise become ownerless forever.
if have_ufw; then
  ufw status 2>/dev/null | grep "kervax-agent" | awk '{print $3}' \
    | grep -E '^[0-9a-fA-F.:/]+$' | sort -u > "$STATE.tmp" 2>/dev/null \
    || printf '%s\n' $DESIRED > "$STATE.tmp"
else
  # firewalld is not queried: what is wanted plus what was opened and not closed in this run, so
  # an empty list or the prune cap does not drop the addresses still open from the state
  for ip in $DESIRED $OPENED; do
    case " $CLOSED $REFUSED " in *" $ip "*) ;; *) printf '%s\n' "$ip" ;; esac
  done | sort -u > "$STATE.tmp" 2>/dev/null || true
fi
mv -f "$STATE.tmp" "$STATE" 2>/dev/null || true

# firewalld applies permanent rules only after a reload
[ "$CHANGED" = "1" ] && have_fwd && firewall-cmd --reload >/dev/null 2>&1 || true

# Report back to the panel: which firewall and which addresses are open now. Written every run,
# so a stale file means the script stopped running. With no firewall nothing blocks the agents.
if have_ufw; then FW=ufw; elif have_fwd; then FW=firewalld; else FW=none; fi
{
  echo "# kervax-agent-fw fw=$FW ts=$(date +%s)"
  [ "$FW" = none ] || tr -d '\r' < "$STATE" | grep -E '^[0-9a-fA-F.:/]+$' || true
} | publish "$APPLIED" || true
exit 0
