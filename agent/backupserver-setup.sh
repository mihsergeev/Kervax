#!/usr/bin/env bash
# Kervax: enable statistics AND PROVISIONING of a backup server (rest-server) for the panel.
#
# Running as the unprivileged `kervax` with NoNewPrivileges, the agent cannot use sudo and
# cannot see the restic repositories in /app/rest-server/data/<client> (root 0700). So:
#  * a root cron job runs a read-only helper and writes statistics into
#    /var/lib/kervax/backupserver.json (world-readable) - the agent simply reads the file;
#  * PROVISIONING (htpasswd/init/ufw/prune/tls-front) goes THROUGH A SPOOL: the agent drops a
#    request into /var/lib/kervax/bsrv-req (0600, with hpass/repopass secrets inside), a root
#    path unit runs a narrow helper and writes the answer to /var/lib/kervax/bsrv-res.
# The agent stays fully isolated. Actions come from a strict allowlist, names and IPs are
# validated, and secrets in a request live only until it is processed and are then removed.
# Run as root.
set -euo pipefail

HELPER_DIR=/lib65/kervax
HELPER="$HELPER_DIR/kervax-backupserver-helper"
STATE_DIR=/var/lib/kervax
STATS="$STATE_DIR/backupserver.json"
REQ_DIR="$STATE_DIR/bsrv-req"
RES_DIR="$STATE_DIR/bsrv-res"
CRON=/etc/cron.d/kervax-backupserver
AGENT_USER=kervax
# the helper serves the agent (the spool belongs to the kervax group), so without an agent it
# is pointless. Without this check it failed with an opaque "install: invalid group: kervax".
if ! getent group "$AGENT_USER" >/dev/null 2>&1; then
  echo "No Kervax agent on this node (group '$AGENT_USER' is missing)." >&2
  echo "Add the node in the panel first (Servers -> Add), then run this script." >&2
  exit 2
fi

# v2: provision-client connects to an ALREADY EXISTING repository (reusing its password)
#     instead of breaking it with a new one - otherwise the client, prune and restore all got
#     the wrong password
# v3: deploy-server - bring up a rest-server from scratch on a clean node (docker/htpasswd/
#     restic from the distribution repositories, plus a compose file with --append-only
#     --private-repos baked in)
# v4: stats also reads retention from the legacy monolith /etc/systemd-rest.conf (read only)
# v5: stats reports lock_ts - the panel tells a lock held by a RUNNING backup from a stale one
#     (the alert used to be false)
# v6 (0.14): TLS without a caddy layer - deploy_tls_front brings up a SECOND rest-server with
#           native --tls on :64101 (same data and htpasswd) and removes the old caddy front
#           (migration)
# v7 (0.15): the TLS project moved into its own directory /app/rest-server-tls (it used to be
#           buried in system/, next to scripts and metrics); deploy_tls_front migrates the old
#           layout
# v8 (0.16): FIX: prune-env was written WITHOUT `set -a`, so the variables were not exported,
#           restic inside the prune script never saw RESTIC_REPOSITORY/PASSWORD and the
#           cleanup silently did nothing ("repo not accessible", success=0) for EVERY
#           repository created by the panel. The env is exported now, and the installer
#           repairs already created envs (migration below).
# 0.23: who cleans each repository (its own prune script, the legacy monolith from cron, nobody)
#       and when snapshots were last removed from it, in report.d/backup-server.json; lock_ts
#       is the OLDEST stale lock when there is one; oldest_snapshot from the snapshot files
# 0.24: the monolith's blocks for repositories that no longer exist (it errors on them daily)
# 0.25: adopt-legacy moves repositories off the monolith onto their own prune scripts; prune
#       scripts run a weekly restic check (the monolith checked daily), stats report it
# 0.26: the cleanup runs 12 hours away from the client's backup (prune locks the repository
#       exclusively, a backup starting meanwhile failed)
# 0.27: restic-update brings the server's own restic to 0.19.1 (the installer runs it), stats
#       report the version the server runs
# 0.28: stats report the newest snapshot times (the panel learns how often each client backs
#       up) and the snapshot groups the prune script finds; the weekly check reads a slice
#       of the data too; forget-group removes an old group by hand
# 0.29: root crontab lines that run our prune scripts a second time (left by the ansible role)
#       or start a prune script that is gone are commented out; the prune minute comes from the
#       repository name, so updates no longer move it
# 0.30: the cleanup log keeps the reason restic gives when it cannot open the repository, stats
#       report the error of the last failed cleanup run
# 0.31: a cleanup that meets a running backup says BUSY and counts as done instead of failing
#       (a backup of a big repository runs for a day or two)
# 0.32: a new client got 401 on its first backup through the TLS rest-server. Each rest-server
#       re-reads htpasswd by itself at most every 30 seconds, the first time 30 seconds after
#       its start, and provisioning waited only for the HTTP one. Now every rest-server over
#       this data gets SIGHUP (re-read now) and provisioning waits until both ports accept the user
# 0.33: merge-group hands an old group over to the new name of a renamed server (restic rewrite
#       --new-host --forget), after that the usual policy rotates its history
# 0.34: a cleanup turned off by hand stays off. regen-prune wrote an active cron.d entry for every
#       prune script, also where the root crontab line had been commented out to freeze the
#       repository, and the next night removed snapshots from it. Now the state is kept as it is
#       (no cron.d and no active cron line = off), an off cleanup has its cron.d line commented
#       out under "# kervax-prune-off", prune-off / prune-on switch it explicitly, adopt-legacy
#       leaves the cleanup off when the shared script did not run, and stats report the state
# 0.35: allow-tls opens the TLS port for a client moving from http to https (the ufw rules of
#       provision-client, without touching htpasswd, the repository or its cleanup)
# 0.36: the root side keeps its boundary:
#       * the answer directory is 0750 and answers are written through mktemp (a symlink the agent
#         planted there turned the write and the chmod 0644 onto any root file); a request that is
#         a symlink or larger than 64 KiB is dropped;
#       * repopass and hpass are checked before they reach the prune env (root sources it every
#         night) and htpasswd; the repository name cannot be . or .. or start with a dot or a dash;
#         a bad DNS name for the certificate is left out instead of passed to openssl;
#       * the weekly check state moved from /var/tmp (anyone could create it for a new client, and
#         the prune ran its contents through bash arithmetic as root) to /var/lib/kervax/bsrv-check,
#         and every field is checked to be a number;
#       * the prune metrics are written through mktemp: on a server that backs itself up the
#         node_exporter directory used to belong to bx231;
#       * hpass goes to htpasswd and curl on stdin, not in argv; temporary files through mktemp;
#       * restic is installed only as RESTIC_TARGET_VER with the baked sha256;
#       * a rest-server port published by docker past ufw is reported (docker opens it to the
#         whole internet when ufw-docker is not set up), and ufw opens the actual port
# 0.38: a mirror server may pull copies of chosen repositories (mirror-allow): a read-only user
#       kervax-mread whose key line pins the mirror's address and forces kervax-mirror-serve, which
#       only lists an allowed repository or sends its files as a tar; stats report the SSH port and
#       host key the mirror pins, and which mirror may read what and when it last did
# 0.39: new servers can keep repositories on a selected mounted filesystem
# 0.40: an empty server deployed by the panel can move to a selected filesystem
# 0.41: the mirror reader rejects symlinks and uses descriptor-relative reads
# 0.42: exact tag groups and explicit snapshot IDs for manual cleanup
# 0.43: create-only provisioning cannot rotate an existing repository's credentials
# 0.44: Restic 0.20.0 and a dry-run estimate for the configured retention policy.
# 0.45: empty argument lists (restic without --retry-lock, an all-zero legacy policy) expand
#       safely under set -u on bash 4.2 (CentOS 7)
# 0.46: rest-server --version runs in the container only with room under its memory limit and not
#       paused (cg_of/dx_why), under its sh that asks the OOM killer to take it first; else the
#       compose tag stands in for the version.
# 0.47: rest-server 0.15.0 (a failed htpasswd reload is retried: a removed user or an old password
#       could stay valid until the next change of the file). update-image also updates the TLS
#       rest-server, which is a compose project of its own and used to stay on the old image.
# 0.48: before a cleanup the snapshots are compared with the ones seen by the previous one: a new one
#       dated in the future or from before that cleanup puts it on hold until prune-suspects and
#       prune-accept (a client can add snapshots with any time to an append-only repository).
#       Requests from the panel run with HOME set: restic 0.20 does not start without it, and
#       connecting an existing client again was refused as "the password does not open it"; any
#       other reason restic gives is passed on now.
#       A prune script whose retention was changed by hand to something the new script would lose
#       (--keep-yearly, a second KEEP=, a variable) is left as it is and named by regen-prune.
#       The prune scripts are changed by one run at a time and replaced in one move: a cleanup that is
#       running finishes with the text it began with.
#       A restic check running next to the cleanup makes it busy, not failed; prune-suspects shows
#       the host of every snapshot.
#       Requests of one batch run by command number: by the text of the name 100 came before 99.
#       update-image pulls first and changes the files after, goes back to the image before when a
#       rest-server does not start or does not answer (a dead one passed as updated), and reports the
#       older of the HTTP and the TLS one: after a TLS that failed the panel no longer offered the
#       update. The TLS one of the 0.14 layout is updated too. A storage is moved
#       with the image it has, also when that is the one of an earlier helper.
# 0.49: a file is put in place only when all of it is on the disk. An update on a full disk left empty
#       prune scripts, and the next one wrote them anew with a retention of zeros: nothing was cleaned
#       any more. A script cut short, or one with those zeros, gets the retention of the last whole copy
#       (.bak-<date>) back; a cleanup that was off stays off, a retention set by hand stays as it is.
#       Without a whole copy nothing is guessed: regen-prune names the repository, and the stats say
#       prune_broken. htpasswd works on a copy: on a full disk it took the logins of all the clients with
#       it. A client that is being set up again gets its old login back when a later step fails.
#       What is not known for certain is not cleaned by: a retention from a copy older than a cut one, and
#       a cron.d file that was cut short (it passed for a cleanup turned off), wait for prune-on or
#       prune-off (prune_broken 2 and 3 in the stats). Only copies made by the helper are looked at.
KERVAX_SETUP_VERSION=0.49  # MAJOR.MINOR; compared component-wise (0.13 > 0.2!)
# Which nodes need this helper at all. Read by the ansible playbook on the
# CONTROL machine and evaluated as a shell condition ON THE NODE, so a new
# helper lands where it belongs without anyone editing the playbook.
# Only on a backup server. Elsewhere there are no restic repositories to report on.
KERVAX_SETUP_WHEN="[ -d /app/rest-server ] || [ -d /app/rest-server-tls ] || [ -d /srv/rest-server ] || (command -v docker >/dev/null 2>&1 && docker ps 2>/dev/null | grep -qi rest-server)"
install -d -m 0755 "$HELPER_DIR" "$STATE_DIR" /var/lib/kervax/versions
# the file and spool scheme needs no sudo - drop the old sudoers rule (if any)
rm -f /etc/sudoers.d/kervax-backupserver 2>/dev/null || true
# spool: the agent (kervax) drops requests (needs -wx on the directory) and reads answers (r-x)
install -d -o root -g "$AGENT_USER" -m 0730 "$REQ_DIR"
# 0750: the agent only reads answers. With write access it could plant a symlink under the name
# root writes the answer to and turn that write (and the chmod after it) onto any file. Root
# removes old answers itself; the agent's attempt to delete one simply fails.
install -d -o root -g "$AGENT_USER" -m 0750 "$RES_DIR"
# the state of the weekly repository check (it used to live in /var/tmp, open to everyone)
install -d -o root -g root -m 0700 /var/lib/kervax/bsrv-check
# On a full disk "cat >" leaves an empty file where a good one was, and an empty cron file or drop-in
# stops the helper without a word. So a file gets its name only when all of it is on the disk.
put() {  # $1 file, 0644, the text comes on stdin
  local tmp="${1%/*}/.${1##*/}.new"
  { cat > "$tmp" && chmod 0644 "$tmp" && mv -f "$tmp" "$1"; } || { rm -f "$tmp"; return 1; }
}
# under ProtectSystem=strict the agent may write only to its own bin directory, so the spool
# is allowed explicitly; otherwise /var/lib/kervax is read-only and the spool does not work.
# A drop-in plus an agent restart.
if systemctl cat kervax-agent >/dev/null 2>&1; then
  install -d -m 0755 /etc/systemd/system/kervax-agent.service.d
  put /etc/systemd/system/kervax-agent.service.d/kervax-spool.conf <<'DROPIN'
[Service]
ReadWritePaths=/var/lib/kervax
DROPIN
fi

# Written next to the old one and swapped in with mv: bash reads a running script as it goes,
# and rewriting it in place (cat >) made a run that was in progress continue from the same
# byte offset in the new text - a syntax error in the middle of a line and a failed unit.
cat > "$HELPER.new" <<'HELPER_EOF'
#!/usr/bin/env bash
# Kervax backup-server helper (root): read-only stats plus narrow client provisioning.
set -euo pipefail
# a systemd service has no HOME, and restic without it ends with "unable to locate cache directory"
export HOME="${HOME:-/root}"

DATA=/app/rest-server/data
HTPASSWD="$DATA/.htpasswd"
COMPOSE=/app/rest-server/docker-compose.yml
STORAGE_FILE=/app/rest-server/.kervax-storage-mount
DEPLOYED_FILE=/app/rest-server/.kervax-deployed
MOVE_DIR=/app/rest-server/.kervax-storage-move
STORAGE_MOUNT=""
STORAGE_MARKER=""

storage_mount_ok() {
  [ "${#1}" -le 512 ] && [[ "$1" =~ ^(/[A-Za-z0-9._-]+)+$ ]] && [[ "$1/" != */./* && "$1/" != */../* ]]
}

# Spool input is unprivileged. All components must stay under root control, including
# the mount root, so a local user cannot swap in a symlink before a privileged write.
secure_storage_path() {
  local dir="$1" owner mode
  while [ "$dir" != / ] && [ -n "$dir" ]; do
    [ -d "$dir" ] && [ ! -L "$dir" ] || return 1
    read -r owner mode < <(stat -c '%u %a' -- "$dir") || return 1
    [ "$owner" = 0 ] && (( (8#$mode & 8#22) == 0 )) || return 1
    dir="${dir%/*}"
  done
}

check_storage_mount() {
  local mount="$1"
  storage_mount_ok "$mount" && secure_storage_path "$mount" || {
    echo "unsafe storage mount: $mount (use a root-owned path without symlinks or group/other write access)" >&2; return 2;
  }
  if ! mountpoint -q -- "$mount" || [ "$(stat -c %d -- "$mount")" = "$(stat -c %d /)" ]; then
    echo "storage is not mounted on a separate filesystem: $mount" >&2; return 2
  fi
}

set_storage_path() {
  STORAGE_MOUNT="$1"
  DATA="$STORAGE_MOUNT/kervax-rest-server/data"
  HTPASSWD="$DATA/.htpasswd"
}

read_storage() {
  local file="${1:-$STORAGE_FILE}" mount
  if ! secure_storage_path "${file%/*}" || [ -L "$file" ] || [ ! -f "$file" ] || ! {
      IFS= read -r mount && IFS= read -r STORAGE_MARKER
    } < "$file" || ! storage_mount_ok "$mount" || ! [[ "$STORAGE_MARKER" =~ ^[a-zA-Z0-9]{16}$ ]]; then
    echo "invalid storage configuration: $file" >&2; return 2
  fi
  set_storage_path "$mount"
}

load_storage() {
  [ -e "$STORAGE_FILE" ] || [ -L "$STORAGE_FILE" ] || return 0
  read_storage || return 2
  check_storage_mount "$STORAGE_MOUNT" && secure_storage_path "$DATA" \
      && [ -f "$DATA/.kervax-volume-$STORAGE_MARKER" ] && [ ! -L "$DATA/.kervax-volume-$STORAGE_MARKER" ] || {
    echo "backup storage is unavailable: $DATA" >&2; return 2;
  }
}

data_volume() {
  if [ -n "$STORAGE_MOUNT" ]; then
    # Both bind sources must exist. The unique file is created on the selected filesystem
    # only, so even a directory with the same name on the underlying root FS cannot be used.
    printf '      - type: bind\n        source: "%s"\n        target: /data\n        bind:\n          create_host_path: false\n' "$DATA"
    printf '      - type: bind\n        source: "%s/.kervax-volume-%s"\n        target: /kervax-storage-ready\n        read_only: true\n        bind:\n          create_host_path: false\n' "$DATA" "$STORAGE_MARKER"
  else
    printf '      - "%s:/data"\n' "$DATA"
  fi
}

# The actual rest-server port. The panel allows deploying it on a custom port (the form has a
# field), while client provisioning used to use the CONSTANT 64100 - a server on a different
# port deployed successfully and the next step failed with an opaque "init failed". The port is
# taken from where it is actually recorded.
rest_port() {
  local p=""
  [ -f "$COMPOSE" ] && p="$(grep -oE '"[0-9]+:8000"' "$COMPOSE" | head -1 | grep -oE '^"[0-9]+' | tr -d '"')"
  printf '%s' "${p:-$REST_PORT}"
}
PRUNE_DIR=/app/rest-server/system/scripts
ENV_DIR=/app/rest-server/system/envs
LOG_DIR=/app/rest-server/system/logs
# Rotation metrics are written WHERE THEY ARE READ: the standard textfile_collector, parsed by
# both the agent and node-exporter. The own directory remains a second location (older builds
# expect them there), but nothing reads it - which is how a dead rotation looked green for 17
# days.
NE_METRICS_DIR=/var/lib/node_exporter/textfile_collector
METRICS_DIR=/app/rest-server/system/metrics
# The TLS rest-server lives in its OWN compose project next to the main one (not in system/
# among the scripts, and not as a second service in /app/rest-server/docker-compose.yml - that
# file is ansible-managed).
TLS_DIR=/app/rest-server-tls
TLS_DIR_OLD=/app/rest-server/system/kervax-tls  # the 0.14 layout (migrated in deploy_tls_front)
REST_PORT=64100
TLS_PORT=64101
HELPER_VER=1  # backupserver-helper version; the panel flags nodes with an old helper
REQ_DIR=/var/lib/kervax/bsrv-req
RES_DIR=/var/lib/kervax/bsrv-res
# the rest-server image is BAKED into the helper (the panel does not choose it - that would be an image substitution vector)
REST_IMAGE="restic/rest-server:0.15.0"
# restic for the server (init/cat config/prune). The system one, otherwise our own in /lib65
# (NOT /usr: /usr is excluded from backups). Order matters: live servers already have the
# system binary.
KERVAX_RESTIC=/lib65/kervax/restic
RESTIC_BIN="$(command -v restic || true)"
[ -n "$RESTIC_BIN" ] || RESTIC_BIN="$KERVAX_RESTIC"
# The restic the server runs itself is brought to this version (restic-update, the installer
# runs it too). The one from the distribution is old: Debian 12 ships 0.14, and before 0.16
# restic cannot wait for a lock by itself. The sha256 of the .bz2 from github is BAKED in here,
# the same version and sums as in backup-setup.sh.
RESTIC_TARGET_VER="0.20.0"
RESTIC_SHA_amd64="0ccd9fa7885074a24603b051e01bf9bd8b5e45d6a1791e9d9887e9e9372107f7"
RESTIC_SHA_arm64="1188daded239bccb5952a01d2ad33e77a0d3dc34f9d9fc1e7fdda618d44938ef"
restic_ver() { "$1" version 2>/dev/null | grep -oE '^restic [0-9]+\.[0-9]+\.[0-9]+' | awk '{ print $2 }' || true; }
ver_lt() { [ "$1" != "$2" ] && [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | head -n1)" = "$1" ]; }
# every restic the server runs: the one new prune scripts get plus whatever the existing scripts
# were generated with (their BIN= line), each path once
server_restic_bins() {
  { [ -x "$RESTIC_BIN" ] && echo "$RESTIC_BIN"; sed -n 's/^BIN=//p' "$PRUNE_DIR"/restic-prune-*.sh 2>/dev/null; } \
    | grep -E '^/[A-Za-z0-9._/+-]+$' | awk '!seen[$0]++' || true
}
# the oldest of them: that is the version the panel compares with the target
server_restic_min() {
  local b v min=""
  while IFS= read -r b; do
    [ -x "$b" ] || continue
    v="$(restic_ver "$b")"; [ -n "$v" ] || continue
    if [ -z "$min" ] || ver_lt "$v" "$min"; then min="$v"; fi
  done < <(server_restic_bins)
  printf '%s' "$min"
}

# where the certificate actually is: the new layout, otherwise the old one (a node may not
# have gone through the migration - stats/get-cert/ufw must see HTTPS either way)
# Every rest-server over this data (HTTP and the TLS one) re-reads htpasswd by itself at most
# every 30 seconds, and the first time only 30 seconds after its start: the TLS container came
# up 24 seconds before a new client's first backup and answered it 401. SIGHUP makes rest-server
# re-read the file at once. Only rest-server containers: a stranger on the port is left alone.
rest_reload_htpasswd() {
  command -v docker >/dev/null 2>&1 || return 0
  local id
  for id in $( { docker ps -q --filter "publish=$(rest_port)"; docker ps -q --filter "publish=$TLS_PORT"; } 2>/dev/null | sort -u); do
    case "$(docker inspect -f '{{.Config.Image}}' "$id" 2>/dev/null)" in
      *rest-server*) docker kill -s HUP "$id" >/dev/null 2>&1 || true ;;
    esac
  done
}

tls_dir() {
  if [ -f "$TLS_DIR/cert.pem" ]; then echo "$TLS_DIR"
  elif [ -f "$TLS_DIR_OLD/cert.pem" ]; then echo "$TLS_DIR_OLD"
  else echo "$TLS_DIR"; fi
}

# the compose file of the TLS rest-server, in the 0.14 layout too; fails when there is none
tls_compose() {
  local f
  for f in "$TLS_DIR/docker-compose.yml" "$TLS_DIR_OLD/docker-compose.yml"; do
    if [ -f "$f" ]; then echo "$f"; return 0; fi
  done
  return 1
}
compose_image() { sed -n 's#^[[:space:]]*image:[[:space:]]*\(restic/rest-server:[A-Za-z0-9._-]*\)[[:space:]]*$#\1#p' "$1" | head -n 1; }

json_escape() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'; }
# Puts a text in the place of a file, or leaves the file as it was. A text cut short by a full disk is
# often still a valid script that does nothing and ends with 0, so what was written is compared.
put_file() {  # $1 file, $2 mode, $3 owner:group, $4 the text
  local tmp
  tmp="$(mktemp "${1%/*}/.kervax-new.XXXXXX")" || return 1
  if printf '%s\n' "$4" > "$tmp" && [ "$(cat "$tmp")" = "$4" ] && chown "$3" "$tmp" && chmod "$2" "$tmp" \
     && mv -fT "$tmp" "$1"; then return 0; fi
  rm -f "${tmp:?}"; return 1
}
# extract the keep-<x> number from a prune script (--keep-last 3 ...). 0 if absent (pipefail-safe).
keep_of() {
  [ -f "$2" ] || { echo 0; return 0; }
  local v; v=$(grep -oE -- "--$1[= ]+[0-9]+" "$2" 2>/dev/null | grep -oE '[0-9]+' | head -1 || true)
  echo "${v:-0}"
}
# The whole policy of a prune script (or of a block of the monolith) on stdin: "<last> <daily> <weekly>
# <monthly>". Fails when something of it would be lost on the way into a new script: another kind of
# --keep-*, a count that is not a number, two different counts of one kind, more than one KEEP=. Lost,
# it would make the next cleanup remove snapshots the owner keeps.
prune_policy() {
  grep -vE '^[[:space:]]*#' | awk '
    /^[[:space:]]*(export[[:space:]]+|declare[^=]*[[:space:]]|local[^=]*[[:space:]])?KEEP(\[[^]]*\])?\+?=/ { sets++ }
    /KEEP|forget/ && / -[lHdwmy][ =]*[0-9]/ { bad = 1; exit }  # the short names of the same flags
    { gsub(/["\047()]/, " ")
      while ((i = index($0, "--keep-")) > 0) {
        $0 = substr($0, i + 7); k = $0; sub(/[^a-z-].*$/, "", k)
        v = substr($0, length(k) + 1); sub(/^[ \t]*=?[ \t]*/, "", v); sub(/[ \t;|&>\\].*$/, "", v)
        if (v ~ /^\]/) continue  # [ "$x" = "--keep-last" ] of the scripts of 0.2x
        if (k !~ /^(last|daily|weekly|monthly)$/ || v !~ /^[0-9]+$/ || (k in n && n[k] != v)) { bad = 1; exit }
        n[k] = v
      } }
    END { if (bad || sets > 1) exit 1; print n["last"] + 0, n["daily"] + 0, n["weekly"] + 0, n["monthly"] + 0 }'
}
# A generated prune script that ends before its last line, or an empty file: up to 0.48 a full disk could
# leave one. It runs, ends with 0 and cleans nothing.
prune_cut() {
  [ -s "$1" ] || return 0
  sed -n 2p "$1" | grep '^# generated by kervax' >/dev/null \
    && ! grep -qE '^(rm -f "\$MTMP"|  mv -f "\$[{]METRICS_FILE[}]\.partial" "\$[{]METRICS_FILE[}]")$' "$1"
}
# The retention to write into a new script: "<last> <daily> <weekly> <monthly> [the copy it is from]".
# Fails with 1 when the script holds rules of the owner, with 2 when it was cut short and no whole copy
# is left: what to keep is nothing to guess then. With 3 it prints the retention of a whole copy which
# has a cut one after it: that one was of a script made since, maybe with another retention, so the
# cleanup waits until somebody says it is right (see "ask" in write_prune_cron).
# A script cut before its KEEP= line was regenerated by 0.48 with a retention of zeros, and the
# next update kept them. So zeros count as set by hand only when the copy before them is whole.
prune_policy_saved() {  # $1 script
  local f copies=() last="" cut="" gap="" pol a b c d
  for f in "$1".bak-*; do  # the newest first, and only the ones made here: a copy of the owner has no known place among them
    [[ "${f##*.bak-}" =~ ^[0-9]{8}-[0-9]{6}$ ]] && [ -f "$f" ] && copies=("$f" ${copies[@]+"${copies[@]}"})
  done
  for f in "$1" ${copies[@]+"${copies[@]}"}; do
    if prune_cut "$f"; then
      last="cut"; cut=1
      grep -q '^KEEP=(.*)$' "$f" 2>/dev/null || { [ "$f" = "$1" ] || gap=1; continue; }
    fi
    if ! pol="$(prune_policy < "$f")"; then [ "$f" = "$1" ] && return 1; return 2; fi
    # not <<<: bash before 5.1 keeps that in a file in /tmp, and with /tmp full it would read zeros
    read -r a b c d < <(printf '%s\n' "$pol")
    if [ $(( a + b + c + d )) -eq 0 ]; then
      if [ -s "$f" ] && ! sed -n 2p "$f" | grep '^# generated by kervax' >/dev/null; then
        if grep -qe '--keep-' "$f"; then echo "0 0 0 0"; return 0; fi  # written by hand
        [ "$f" != "$1" ] || return 1  # not a script of ours and not a word about what it keeps
      fi
      last=zero; continue
    fi
    if [ "$last" = zero ]; then echo "0 0 0 0"
    elif [ "$f" = "$1" ]; then echo "$pol"
    else echo "$pol ${f##*/}"; [ -z "$gap" ] || return 3; fi
    return 0
  done
  [ -z "$cut" ] || return 2
  echo "0 0 0 0"
}
# LEGACY (read only, for display): on servers brought up by hand or by ansible the cleanup is
# sometimes a single monolith - repositories appear as blocks "RESTIC_REPOSITORY=<data>/<name>"
# ... "restic forget --keep-*". Without this the panel showed an empty policy for repositories
# that were in fact being cleaned. The panel changes NOTHING here: new backups always get their
# own per-repo script (install_prune).
LEGACY_PRUNE=/etc/systemd-rest.conf
keep_of_legacy() {
  local flag="$1" name="$2" v
  [ -f "$LEGACY_PRUNE" ] || { echo 0; return 0; }
  # a block runs from the line of THIS repository to the next RESTIC_REPOSITORY=. The match is
  # exact: a substring `backup-01` would also catch `backup-01-dev` and the policy would be
  # taken from a neighbour.
  v=$(awk -v repo="RESTIC_REPOSITORY=$DATA/$name" '
        $0 == repo { inblk = 1; next }
        inblk && /^[[:space:]]*RESTIC_REPOSITORY=/ { exit }
        inblk { print }
      ' "$LEGACY_PRUNE" 2>/dev/null \
      | grep -oE -- "--$flag[= ]+[0-9]+" | grep -oE '[0-9]+' | head -1 || true)
  echo "${v:-0}"
}
# Whether the monolith actually RUNS, and when. The policy in the file said nothing about it: on
# backup-a the monolith cleaned a dozen repositories from the root crontab, the panel
# labelled them "the server does not clean", and when a stale lock stopped the cleanup of one of
# them for 23 days nothing pointed at the right place.
# Sets L_WHERE (where it is scheduled), L_SCHED (the schedule) and L_LOG (where its output goes:
# the file's mtime is the end of the last run).
LEGACY_RE='/etc/systemd-rest\.conf'
legacy_schedule() {
  L_WHERE=""; L_SCHED=""; L_LOG=""
  local f line
  for f in /var/spool/cron/crontabs/root /var/spool/cron/root /etc/crontab /etc/cron.d/*; do
    [ -f "$f" ] || continue
    # the exact path: a substring would also catch systemd-rest.conf.bak
    line="$(grep -vE '^[[:space:]]*#' "$f" 2>/dev/null | grep -E "(^|[[:space:]])${LEGACY_RE}([[:space:];|&<>]|\$)" | head -1 || true)"
    [ -n "$line" ] || continue
    case "$f" in /var/spool/*) L_WHERE="crontab root" ;; *) L_WHERE="$f" ;; esac
    L_SCHED="$(printf '%s\n' "$line" | awk '{ if ($1 ~ /^@/) print $1; else print $1" "$2" "$3" "$4" "$5 }')"
    L_LOG="$(printf '%s\n' "$line" | grep -oE '(tee([[:space:]]+-a)?|>>?)[[:space:]]*/[^[:space:];|&<>]+' | tail -1 | grep -oE '/[^[:space:];|&<>]+$' || true)"
    case "$L_LOG" in /dev/*) L_LOG="" ;; esac
    return 0
  done
  # or a systemd service, with the schedule in the timer next to it
  for f in /etc/systemd/system/*.service; do
    [ -f "$f" ] || continue
    grep -qE "^ExecStart=.*${LEGACY_RE}" "$f" 2>/dev/null || continue
    L_WHERE="${f##*/}"
    L_SCHED="$(grep -m1 -E '^OnCalendar=' "${f%.service}.timer" 2>/dev/null | cut -d= -f2- || true)"
    return 0
  done
  return 0
}
# The agent forwards report.d blocks to the panel as they are, so new fields need no agent release
REPORT_EXTRA=/var/lib/kervax/report.d/backup-server.json
# Snapshot ids seen on the previous run, per repository. An id that is gone means somebody
# removed a snapshot: the server prune, the monolith or the client itself. Prune metrics exist
# only for our own scripts, so for everything else this is the only sign that rotation is alive.
SNAP_STATE=/var/lib/kervax/bsrv-snaps
# Snapshot groups of a repository (host and tags), written by its prune script once a night:
# stats have no repository password and must not run restic every minute anyway.
GROUPS_DIR=/var/lib/kervax/bsrv-groups
# snapshots seen by the last cleanup of a repository, kept by its prune script (<name>.snaps)
SNAP_SEEN_DIR=/var/lib/kervax/bsrv-check
# The error of the last cleanup run of a repository, when it failed or skipped the cleanup: what
# the panel shows next to "cleanup is not working". The run's own ERROR or SAFETY line first
# (repo not accessible, with the restic reason since 0.30), otherwise the last restic Fatal or
# lock line of that run. Only the log tail is read; nothing for a run that went fine.
prune_last_error() {
  tail -n 400 "$1" 2>/dev/null | awk '
    /=== .* start forget\/prune ===/ { err = ""; fat = ""; ok = ""; next }
    (/^ERROR:/ || /^SAFETY:/) && err == "" { err = $0 }
    /^(Fatal|error):/ || /^unable to / { fat = $0 }
    /: done \(success=/ { ok = ($0 ~ /success=1/) ? "1" : "0" }
    END {
      if (err ~ /^SAFETY:/) print err
      else if (ok == "0") print (err != "" ? err : fat)
    }' | tr -cd '[:print:]' | cut -c1-200 || true
}
# ------- is the cleanup of a repository on or off -------
# The cleanup runs from /etc/cron.d/kervax-prune-<name>. Turned off, the file stays with its line
# commented out under a "# kervax-prune-off" header, so everything that rewrites the script
# (regen-prune, an update, re-provisioning, adopt-legacy) sees the decision and keeps it. A line
# commented out by hand in that file counts the same. A repository whose script has no cron.d file
# yet (made by the ansible role or by hand) is on only if some active cron line runs its script:
# a line commented out in the root crontab ("#DISABLED 0 3 * * * .../restic-prune-<name>.sh")
# is a cleanup somebody turned off, and the panel must not turn it back on.
# Not every cleanup that does not run was turned off. A cron.d file cut short by a full disk says nothing
# about it, and a retention that is not known for certain is nothing to clean with: such a cleanup waits
# under a "# kervax-prune-ask: <retention|cron> <why>" header for prune-on or prune-off.
CRON_D=/etc/cron.d
prune_cron() { printf '%s/kervax-prune-%s' "$CRON_D" "$1"; }
# Every cron line outside our own cron.d file: the root crontab, /etc/crontab, other cron.d files
other_cron_lines() {
  # stats read them once per run for every repository (OTHER_CRON_CACHE)
  if [ -n "${OTHER_CRON_CACHE+x}" ]; then printf '%s\n' "$OTHER_CRON_CACHE"; return 0; fi
  { crontab -l -u root 2>/dev/null || true; cat /etc/crontab 2>/dev/null || true
    local f; for f in "$CRON_D"/*; do
      [ -f "$f" ] || continue
      case "${f##*/}" in kervax-prune-*) continue ;; esac
      cat "$f" 2>/dev/null || true
    done; } 2>/dev/null
}
# The lines that start this exact script (a substring would catch restic-prune-<name>-dev.sh too)
runs_script() { grep -E "(^|[[:space:]])$(printf '%s' "$1" | sed 's/[.[\*^$]/\\&/g')([[:space:];|&<>]|\$)" || true; }
# on | off for the repository, as cron would run it now
prune_state() {
  local ps="$PRUNE_DIR/restic-prune-$1.sh" cf; cf="$(prune_cron "$1")"
  if [ -f "$cf" ] && ! prune_cron_cut "$1"; then
    [ -n "$(grep -vE '^[[:space:]]*(#|$)' "$cf" 2>/dev/null | runs_script "$ps")" ] && echo on || echo off
    return 0
  fi
  [ -n "$(other_cron_lines | grep -vE '^[[:space:]]*(#|$)' | runs_script "$ps")" ] && echo on || echo off
}
# A line commented out by hand that ran the script (not one we commented out, "# kervax-..."):
# the sign somebody turned this cleanup off, also where an older helper turned it back on.
prune_hand_off() {
  local ps="$PRUNE_DIR/restic-prune-$1.sh"
  [ -n "$(other_cron_lines | grep -E '^[[:space:]]*#' | grep -vE '^[[:space:]]*# kervax-' | runs_script "$ps")" ]
}
# The cron.d file is there without a word about the cleanup in it, neither its line nor a header: a full
# disk emptied or cut it
prune_cron_cut() {
  local cf; cf="$(prune_cron "$1")"
  [ -f "$cf" ] && ! grep -qE '^# kervax-prune-(off|ask): ' "$cf" 2>/dev/null \
    && [ -z "$(sed 's/^[[:space:]]*#*//' "$cf" 2>/dev/null | runs_script "$PRUNE_DIR/restic-prune-$1.sh")" ]
}
# What the cleanup waits for, from the header: "<retention|cron> <why>"
prune_ask() {
  sed -n 's/^# kervax-prune-ask: //p' "$(prune_cron "$1")" 2>/dev/null | head -n1 | cut -c1-300 || true
}
# Why the cleanup is off, from the header of its cron.d file
prune_off_reason() {
  sed -n 's/^# kervax-prune-off: //p' "$(prune_cron "$1")" 2>/dev/null | head -n1 | cut -c1-200 || true
}
# docker exec runs in the container's cgroup and counts against its memory limit: nothing is exec'd
# into a container with too little left under it (a quarter of the limit, 8 to 64 MiB; under
# memory.oom.group half of it, 16 to 64 MiB) or a frozen (paused) one, and what is exec'd runs under
# the container's sh, which asks the OOM killer to take it first. cg_of and dx_why are the same as in
# the collector helpers (queues, workers, webserver, dbstat).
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
DX_SH='{ echo 1000 > /proc/self/oom_score_adj; } 2>/dev/null; exec "$@"'
# rest-server --version inside the container, only when dx_why lets it (else nothing: the compose tag stands in)
rest_ver() { # container id
  dx_why "$1" > /dev/null && return 0
  timeout 30 docker exec "$1" sh -c "$DX_SH" sh rest-server --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1
  return 0
}

# The version of the TLS rest-server: of the running one, else the tag it starts with. Nothing without it
tls_rest_ver() {
  local f state="" image="" ver=""
  f="$(tls_compose)" || return 0
  IFS='|' read -r state image <<<"$(docker inspect -f '{{.State.Running}}|{{.Config.Image}}' kervax-rest-tls 2>/dev/null || true)"
  if [ "$state" = true ]; then
    ver="$(rest_ver kervax-rest-tls)"
    [ -n "$ver" ] || case "$image" in *:*) ver="${image##*:}" ;; esac
  fi
  [ -n "$ver" ] || { ver="$(compose_image "$f")"; ver="${ver##*:}"; }
  printf '%s' "$ver"
}
older_ver() {  # $1, or $2 when both are versions and it is the older one
  local re='^[0-9]+([.][0-9]+)+$'
  if [[ "$1" =~ $re && "$2" =~ $re ]]; then printf '%s\n%s\n' "$1" "$2" | sort -t. -k1,1n -k2,2n -k3,3n | head -n 1
  else printf '%s' "$1"; fi
}

# client name validation (it is also the repository and htpasswd user name): hostname-safe characters only
# (not . or .., and no leading dot or dash: .htpasswd lives next to the repositories)
valid_name() {
  case "$1" in ''|.*|-*|*[!A-Za-z0-9._-]*) return 1 ;; esac
  [ "${#1}" -le 128 ]
}
# The repository password goes into the prune env, which root sources every night, and back to
# the client's env (read by systemd and by bash). Only characters neither of them interprets.
# the length apart: musl allows no repeat above 255, and in Alpine every password was refused
secret_ok() { [ "${#1}" -le 256 ] && [[ "$1" =~ ^[A-Za-z0-9+/=_.,:@%-]{8,}$ ]]; }
# the htpasswd password is also the password in the client's rest: URL - URL-safe characters only
hpass_ok() { [[ "$1" =~ ^[A-Za-z0-9._~-]{8,128}$ ]]; }
# a DNS name for the certificate SAN
valid_dns() {
  [ "${#1}" -le 253 ] && [[ "$1" =~ ^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$ ]]
}
valid_ip()   { [[ "$1" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || [[ "$1" =~ ^[0-9A-Fa-f:]+$ ]]; }
valid_num()  { [[ "$1" =~ ^[0-9]+$ ]]; }

cmd_stats() {
  local running=false
  if command -v docker >/dev/null 2>&1; then
    [ "$(docker inspect -f '{{.State.Running}}' rest-server 2>/dev/null)" = "true" ] && running=true
  fi
  if [ ! -d "$MOVE_DIR" ] && [ ! -f "$DEPLOYED_FILE" ] && [ "$running" = false ] \
      && { generated_compose || [ -f "$STORAGE_FILE" ]; }; then
    echo '{"present":false}'; return
  fi
  if ! load_storage; then
    printf '{"present":true,"running":false,"storage_unavailable":true,"helper_version":%s,"port":%s,"data_dir":"%s","repos":[]}\n' \
      "$HELPER_VER" "$(rest_port)" "$(json_escape "$DATA")"
    return
  fi
  if [ ! -d "$DATA" ]; then echo '{"present":false}'; return; fi
  # the REAL version from the binary rather than the compose tag: a "latest" tag lied - an old
  # image (0.11) could be stuck on disk, docker does not re-pull it and the panel believed it
  # was current.
  local ver="" cid
  cid="$(docker ps -qf 'name=rest-server' 2>/dev/null | head -1 || true)"
  [ -n "$cid" ] && ver="$(rest_ver "$cid")"
  # fall back to the compose tag if the container is missing or did not answer
  [ -n "$ver" ] || { [ -f "$COMPOSE" ] && ver="$(grep -oE 'rest-server:[A-Za-z0-9._-]+' "$COMPOSE" | head -1 | cut -d: -f2)"; }
  # Two rest-servers over the same data: the older one is reported, the panel offers the update by it
  ver="$(older_ver "$ver" "$(tls_rest_ver)")"
  local repos_json="" extra_json="" repo name snaps last locked lock_ts valid size prune kl kd kw km
  local oldest cleaner ids sf removed_ts seen_since chk_ts chk_ok chk_part chk_parts recent grp perr pmt now_ts legacy_list="" lcount=0
  local poff poff_ts poff_why ask phand OTHER_CRON_CACHE
  now_ts="$(date +%s)"
  OTHER_CRON_CACHE="$(other_cron_lines)"
  install -d -m 0700 "$SNAP_STATE" 2>/dev/null || true
  # repositories the monolith has a block for (the same exact line keep_of_legacy looks for)
  if [ -f "$LEGACY_PRUNE" ]; then
    legacy_list="$(awk -v p="RESTIC_REPOSITORY=$DATA/" 'index($0, p) == 1 { print substr($0, length(p) + 1) }' "$LEGACY_PRUNE" 2>/dev/null || true)"
    [ -n "$legacy_list" ] && lcount="$(grep -c . <<<"$legacy_list" || true)"
  fi
  for repo in "$DATA"/*/; do
    [ -d "$repo" ] || continue
    name="$(basename "$repo")"
    valid=false; [ -f "${repo}config" ] && valid=true
    [ "$valid" = true ] || [ -d "${repo}data" ] || [ -d "${repo}snapshots" ] || continue
    snaps=0
    [ -d "${repo}snapshots" ] && snaps=$(find "${repo}snapshots" -maxdepth 1 -type f 2>/dev/null | wc -l)
    last=0; oldest=0
    if [ -d "${repo}snapshots" ]; then
      last=$(find "${repo}snapshots" -maxdepth 1 -type f -printf '%T@\n' 2>/dev/null | sort -rn | head -1 | cut -d. -f1)
      # the oldest snapshot file: without prune metrics this is the only way to see that old
      # snapshots stopped going away (the panel compares it with the retention policy)
      oldest=$(find "${repo}snapshots" -maxdepth 1 -type f -printf '%T@\n' 2>/dev/null | sort -n | head -1 | cut -d. -f1 || true)
      [ -n "$oldest" ] || oldest=0
    fi
    [ -z "$last" ] || [ "$last" = 0 ] && last="$(stat -c %Y "$repo" 2>/dev/null || echo 0)"
    # A lock by itself is not a problem: restic holds one for the whole backup and refreshes it
    # every 5 minutes. A lock that has not been refreshed for 30+ minutes is stale, and it
    # blocks prune, forget and check whatever else is running. When there is one, lock_ts is
    # the OLDEST stale lock, so its age says how long the repository has been blocked: with the
    # newest lock a running backup hid a stale one, and a crash every night looked like a fresh
    # lock every morning. Without stale locks it is the newest lock, as before.
    locked=false; lock_ts=0
    if [ -d "${repo}locks" ]; then
      lock_ts=$(find "${repo}locks" -maxdepth 1 -type f -mmin +30 -printf '%T@\n' 2>/dev/null | sort -n | head -1 | cut -d. -f1 || true)
      [ -n "$lock_ts" ] || lock_ts=$(find "${repo}locks" -maxdepth 1 -type f -printf '%T@\n' 2>/dev/null | sort -rn | head -1 | cut -d. -f1 || true)
      [ -z "$lock_ts" ] && lock_ts=0
      [ "$lock_ts" != 0 ] && locked=true
    fi
    size="$(du -sb "$repo" 2>/dev/null | cut -f1 || true)"; [ -z "$size" ] && size=0
    prune="$PRUNE_DIR/restic-prune-$name.sh"
    cleaner=""; poff=0; poff_ts=0; poff_why=""; phand=0; pbroken=0
    if [ -f "$prune" ]; then
      cleaner=script
      # turned off (0.34): since when and why, from the cron.d file. A cleanup that is on while a
      # hand-commented crontab line says it was turned off (an older helper turned it back on)
      # is reported too, unless prune-on confirmed it
      if [ "$(prune_state "$name")" = off ]; then
        poff=1; poff_why="$(prune_off_reason "$name")"
        poff_ts="$(stat -c %Y "$(prune_cron "$name")" 2>/dev/null || echo 0)"
        # not turned off by anybody: 2 - the retention has to be confirmed, 3 - the cron.d file was cut
        # short. prune_off stays 1 for a panel that does not know these
        ask="$(prune_ask "$name")"
        case "$ask" in
          retention\ *) pbroken=2; poff_why="${ask#* }" ;;
          cron\ *) pbroken=3; poff_why="${ask#* }" ;;
          *) if prune_cron_cut "$name"; then pbroken=3; poff_why="$CRON_CUT_WHY"; fi ;;
        esac
      elif ! grep -q '^# kervax-prune-on' "$(prune_cron "$name")" 2>/dev/null && prune_hand_off "$name"; then
        phand=1
      fi
      [[ "$poff_ts" =~ ^[0-9]+$ ]] || poff_ts=0
      kl=$(keep_of keep-last "$prune"); kd=$(keep_of keep-daily "$prune")
      kw=$(keep_of keep-weekly "$prune"); km=$(keep_of keep-monthly "$prune")
      # 1 - a full disk cut the script short: nothing is cleaned, whatever cron says. A cron.d file cut
      # with it is not a cleanup turned off, a panel would hide it
      if prune_cut "$prune"; then
        [ "$pbroken" -eq 0 ] || { poff=0; poff_ts=0; poff_why=""; }
        pbroken=1
      elif [ $(( kl + kd + kw + km )) -eq 0 ]; then
        prc=0; pol="$(prune_policy_saved "$prune")" || prc=$?
        case "$prc:$pol" in [23]:* | "0:"*[1-9]*) pbroken=1 ;; esac  # the zeros are not of the owner
      fi
    else
      # no dedicated script - the repository may be cleaned by the legacy monolith (see keep_of_legacy)
      [ -n "$legacy_list" ] && grep -qxF -- "$name" <<<"$legacy_list" && cleaner=legacy
      kl=$(keep_of_legacy keep-last "$name"); kd=$(keep_of_legacy keep-daily "$name")
      kw=$(keep_of_legacy keep-weekly "$name"); km=$(keep_of_legacy keep-monthly "$name")
    fi
    # removals: ids that were here on the previous run and are gone now
    ids="$(find "${repo}snapshots" -maxdepth 1 -type f -printf '%f\n' 2>/dev/null | LC_ALL=C sort || true)"
    sf="$SNAP_STATE/$name"
    if [ -f "$sf.ids" ]; then
      if [ -n "$(LC_ALL=C comm -13 <(printf '%s\n' "$ids") "$sf.ids" 2>/dev/null | head -1 || true)" ]; then
        echo "$now_ts" > "$sf.removed" 2>/dev/null || true
      fi
    else
      echo "$now_ts" > "$sf.since" 2>/dev/null || true  # watching starts now
    fi
    if [ "$ids" != "$(cat "$sf.ids" 2>/dev/null || true)" ]; then
      printf '%s\n' "$ids" > "$sf.ids.tmp" 2>/dev/null && mv -f "$sf.ids.tmp" "$sf.ids" 2>/dev/null || true
    fi
    removed_ts="$(cat "$sf.removed" 2>/dev/null || true)"; [[ "$removed_ts" =~ ^[0-9]+$ ]] || removed_ts=0
    seen_since="$(cat "$sf.since" 2>/dev/null || true)"; [[ "$seen_since" =~ ^[0-9]+$ ]] || seen_since=0
    # the weekly integrity check of our prune script (its metrics file; the agent does not read these)
    chk_ts=0; chk_ok=-1
    if [ -f "$NE_METRICS_DIR/restic_server_$name.prom" ]; then
      chk_ts="$(awk '$1 ~ /^restic_server_check_timestamp/ { v = $2 } END { print v + 0 }' "$NE_METRICS_DIR/restic_server_$name.prom" 2>/dev/null || true)"
      chk_ok="$(awk '$1 ~ /^restic_server_check_success/ { v = $2 } END { print (v == "" ? -1 : v) }' "$NE_METRICS_DIR/restic_server_$name.prom" 2>/dev/null || true)"
    fi
    [[ "$chk_ts" =~ ^[0-9]+$ ]] || chk_ts=0
    [[ "$chk_ok" =~ ^-?[01]$ ]] || chk_ok=-1
    chk_part=0; chk_parts=0
    if [ -f "$NE_METRICS_DIR/restic_server_$name.prom" ]; then
      chk_part="$(awk '$1 ~ /^restic_server_check_read_part\{/ { v = $2 } END { print v + 0 }' "$NE_METRICS_DIR/restic_server_$name.prom" 2>/dev/null || true)"
      chk_parts="$(awk '$1 ~ /^restic_server_check_read_parts\{/ { v = $2 } END { print v + 0 }' "$NE_METRICS_DIR/restic_server_$name.prom" 2>/dev/null || true)"
    fi
    [[ "$chk_part" =~ ^[0-9]+$ ]] || chk_part=0
    [[ "$chk_parts" =~ ^[0-9]+$ ]] || chk_parts=0
    # The newest snapshot times: the panel learns from them how often the client backs up and
    # notices a backup that did not come within hours instead of the fixed 3 days. Older ones
    # are thinned by the retention policy and say nothing about the rhythm.
    recent="$(find "${repo}snapshots" -maxdepth 1 -type f -printf '%T@\n' 2>/dev/null | cut -d. -f1 | sort -rn | head -8 | paste -sd, - || true)"
    [[ "$recent" =~ ^[0-9,]*$ ]] || recent=""
    perr=""
    [ -f "$LOG_DIR/restic-prune-$name.log" ] && perr="$(prune_last_error "$LOG_DIR/restic-prune-$name.log")"
    # when the prune script was (re)generated: a script that never ran within days of that is
    # stuck, while a repository just moved onto its own script simply waits for the night
    pmt=0; [ -f "$prune" ] && pmt="$(stat -c %Y "$prune" 2>/dev/null || echo 0)"
    [[ "$pmt" =~ ^[0-9]+$ ]] || pmt=0
    # groups from the prune script, when there is more than one (see GROUPS_PY); a damaged
    # file must not break the whole block, so only something that looks like one JSON object
    grp=null
    if [ -f "$GROUPS_DIR/$name.json" ] && [ "$(stat -c %s "$GROUPS_DIR/$name.json" 2>/dev/null || echo 99999)" -le 16384 ]; then
      grp="$(tr -d '\n' < "$GROUPS_DIR/$name.json" 2>/dev/null || true)"
      case "$grp" in '{"ts": '*'}') ;; *) grp=null ;; esac
    fi
    repos_json="${repos_json:+$repos_json,}{\"name\":\"$(json_escape "$name")\",\"valid\":$valid,\"snapshots\":$snaps,\"last_activity\":$last,\"oldest_snapshot\":$oldest,\"locked\":$locked,\"lock_ts\":$lock_ts,\"size_bytes\":$size,\"keep_last\":${kl:-0},\"keep_daily\":${kd:-0},\"keep_weekly\":${kw:-0},\"keep_monthly\":${km:-0}}"
    extra_json="${extra_json:+$extra_json,}\"$(json_escape "$name")\":{\"cleaner\":\"$cleaner\",\"removed_ts\":$removed_ts,\"seen_since\":$seen_since,\"check_ts\":$chk_ts,\"check_ok\":$chk_ok,\"check_part\":$chk_part,\"check_parts\":$chk_parts,\"recent\":[$recent],\"groups\":$grp,\"prune_err\":\"$(json_escape "$perr")\",\"prune_mtime\":$pmt,\"prune_off\":$poff,\"prune_off_ts\":$poff_ts,\"prune_off_why\":\"$(json_escape "$poff_why")\",\"prune_hand_off\":$phand,\"prune_broken\":$pbroken}"
  done
  # watch state of repositories that are gone
  for sf in "$SNAP_STATE"/*.ids; do
    [ -f "$sf" ] || continue
    name="${sf##*/}"; name="${name%.ids}"
    [ -d "$DATA/$name" ] || rm -f "$SNAP_STATE/$name.ids" "$SNAP_STATE/$name.since" "$SNAP_STATE/$name.removed" 2>/dev/null || true
  done
  for sf in "$GROUPS_DIR"/*.json; do
    [ -f "$sf" ] || continue
    name="${sf##*/}"; name="${name%.json}"
    [ -d "$DATA/$name" ] || rm -f "$sf" 2>/dev/null || true
  done
  local legacy_json=null log_ts=0 missing="" ln
  if [ -n "$legacy_list" ]; then
    legacy_schedule
    [ -n "$L_LOG" ] && [ -f "$L_LOG" ] && log_ts="$(stat -c %Y "$L_LOG" 2>/dev/null || echo 0)"
    # Blocks for repositories that are gone. The monolith still checks them every run and sends
    # an error to Telegram for each one, every day: on backup-a 8 of its 15 blocks, and the
    # real error of app-a drowned in that noise.
    while IFS= read -r ln; do
      [ -n "$ln" ] || continue
      [ -d "$DATA/$ln" ] || missing="${missing:+$missing,}\"$(json_escape "$ln")\""
    done <<<"$legacy_list"
    legacy_json="{\"script\":\"$LEGACY_PRUNE\",\"repos\":${lcount:-0},\"where\":\"$(json_escape "$L_WHERE")\",\"schedule\":\"$(json_escape "$L_SCHED")\",\"log\":\"$(json_escape "$L_LOG")\",\"log_ts\":${log_ts:-0},\"missing\":[$missing]}"
  fi
  install -d -m 0755 "${REPORT_EXTRA%/*}" 2>/dev/null || true
  if printf '{"v":1,"ts":%s,"restic":"%s","restic_target":"%s","legacy":%s,"repos":{%s},"ssh":%s,"mirrors":%s}\n' \
      "$now_ts" "$(server_restic_min)" "$RESTIC_TARGET_VER" "$legacy_json" "$extra_json" \
      "$(mirror_ssh_json)" "$(mirrors_json)" > "$REPORT_EXTRA.tmp.$$" 2>/dev/null; then
    chmod 0644 "$REPORT_EXTRA.tmp.$$" 2>/dev/null && mv -f "$REPORT_EXTRA.tmp.$$" "$REPORT_EXTRA" 2>/dev/null || true
  fi
  # Space on the volume WITH THE REPOSITORIES rather than on /: they often sit on a separate
  # disk, and the node's overall disk metric says nothing about backup storage filling up.
  # df -P: POSIX output, one line per filesystem (without -P long device names wrap).
  local dfl d_total=0 d_used=0 d_free=0
  dfl="$(df -PB1 "$DATA" 2>/dev/null | awk 'NR==2{printf "%s %s %s", $2, $3, $4}' || true)"
  case "$dfl" in
    [0-9]*)
      d_total="${dfl%% *}"; dfl="${dfl#* }"
      d_used="${dfl%% *}"; d_free="${dfl##* }" ;;
  esac
  # whether our TLS front exists (tells the panel which transport it may offer)
  local tls=false
  if [ -f "$(tls_dir)/cert.pem" ]; then
    if ! grep -q '^# generated by kervax backupserver-setup$' "$TLS_DIR/docker-compose.yml" 2>/dev/null \
        || { [ -f "$TLS_DIR/.kervax-deployed" ] && [ "$(docker inspect -f '{{.State.Running}}' kervax-rest-tls 2>/dev/null)" = true ]; }; then
      tls=true
    fi
  fi
  # port is the ACTUAL rest-server port: the panel builds the client's repository address from
  # it. It used to substitute a constant and missed a server deployed on a different port.
  printf '{"present":true,"version":"%s","helper_version":%s,"running":%s,"port":%s,"tls_front":%s,"tls_port":%s,"data_dir":"%s","disk_total":%s,"disk_used":%s,"disk_free":%s,"repos":[%s]}\n' \
    "$ver" "$HELPER_VER" "$running" "$(rest_port)" "$tls" "$TLS_PORT" "$(json_escape "$DATA")" "$d_total" "$d_used" "$d_free" "$repos_json"
}
refresh_stats() {
  local tmp
  tmp="$(mktemp "$STATE_DIR/.backupserver.XXXXXX")" || return 2
  if ! cmd_stats > "$tmp" 2>/dev/null || ! chmod 0644 "$tmp" || ! mv -fT "$tmp" "$STATE_DIR/backupserver.json"; then
    rm -f "$tmp"; return 2
  fi
}

# The rest-server port is published by docker on 0.0.0.0, and docker puts its own iptables rules
# ahead of ufw. Without ufw-docker (DOCKER-USER jumping to ufw-user-forward) the per-client ufw
# rules do not apply to it and the port is open to the whole internet, guarded by the htpasswd
# alone. Printed as a warning: the helper does not rewrite the server's firewall.
ufw_docker_note() {
  command -v docker >/dev/null 2>&1 || return 1
  if ! command -v ufw >/dev/null 2>&1 || ! ufw status 2>/dev/null | grep -q '^Status: active'; then
    echo "WARNING: ufw is not active - the rest-server ports are open to everyone, the client IP rules do nothing"
    return 0
  fi
  command -v iptables >/dev/null 2>&1 || return 1
  iptables -S DOCKER-USER 2>/dev/null | grep -q -- '-j ufw-user-forward' && return 1
  echo "WARNING: docker publishes the rest-server ports past ufw (ufw-docker is not set up: no DOCKER-USER -> ufw-user-forward), the ports are open to everyone"
}

# ------- client provisioning: htpasswd + init + ufw + prune (transport agnostic) -------
install_prune() {
  local name="$1" kl="$2" kd="$3" kw="$4" km="$5" repopass="$6" state="${7:-on}" why="${8:-}"
  install -d -m 0755 "$PRUNE_DIR" "$ENV_DIR" "$LOG_DIR" "$METRICS_DIR"
  # not chmod'ed when it exists: on a server that backs itself up backup-setup makes it
  # root:bx231 1775 for the backup run's own metrics, and 0755 here would make that run fail
  [ -d "$NE_METRICS_DIR" ] || install -d -m 0755 "$NE_METRICS_DIR"
  # per-client env (repo is a local path; the password is needed for forget/prune on the server)
  # `set -a` is mandatory: the prune script only sources the env, while restic is a CHILD
  # process and sees only EXPORTED variables. Without it the result was "repo not accessible"
  # and the cleanup did nothing.
  # The password of the repository is kept only here: the file is replaced whole or stays as it was.
  put_file "$ENV_DIR/$name.env" 0600 root:root "# generated by kervax for $name
set -a
RESTIC_REPOSITORY=\"$DATA/$name\"
RESTIC_PASSWORD=\"$repopass\"
set +a" || return 1
  [ "$state" = asis ] || write_prune_script "$name" "$kl" "$kd" "$kw" "$km" "$state" "$why"
}

# The hour of the repository's cleanup: 12 hours away from when its client backs up. prune holds
# an exclusive lock, and a client backup that starts meanwhile fails ("repository is already
# locked exclusively"): neither our client script nor the ansible one waits for the lock. The
# typical backup hour is the most frequent hour of the snapshot files (a snapshot is written when
# the backup ends). The legacy shared script ran at 16:30, away from the night backups, and never
# met them; moving its repositories into the night window put some prunes right on top of a
# backup. A repository without snapshots yet keeps the old night window (02:00-07:59).
prune_hour() {
  local h
  h="$(find "$DATA/$1/snapshots" -maxdepth 1 -type f -printf '%TH\n' 2>/dev/null | sort | uniq -c | sort -rn | awk 'NR == 1 { print $2 + 0 }' || true)"
  if [[ "$h" =~ ^[0-9]+$ ]]; then
    echo $(( (h + 12) % 24 ))
  else
    echo $(( ( $(printf '%s' "$1" | cksum | cut -d' ' -f1) % 6 ) + 2 ))
  fi
}

# per-client prune script: retention lives in the KEEP=(...) line, which the panel reads via keep_of.
prune_script_text() {
  local name="$1" kl="$2" kd="$3" kw="$4" km="$5"
  printf '#!/usr/bin/env bash\n'
  printf '# generated by kervax — forget/prune %s\nset -uo pipefail\nexport HOME="${HOME:-/root}"\n' "$name"
  printf 'CLIENT=%q\n' "$name"
  printf 'BIN=%q\n' "$RESTIC_BIN"
  printf 'ENV_FILE=%q\n' "$ENV_DIR/$name.env"
  printf 'LOG=%q\n' "$LOG_DIR/restic-prune-$name.log"
  printf 'METRICS_FILE=%q\n' "$NE_METRICS_DIR/restic_server_$name.prom"
  printf 'METRICS_FILE_ALT=%q\n' "$METRICS_DIR/restic_server_$name.prom"
  printf 'GROUPS_FILE=%q\n' "$GROUPS_DIR/$name.json"
  printf 'HELPER=%q\n' "$HELPER_PATH"
  printf 'KEEP=(--keep-last %q --keep-daily %q --keep-weekly %q --keep-monthly %q)\n' "$kl" "$kd" "$kw" "$km"
  if [ -n "$STORAGE_MOUNT" ]; then
    printf '"%s" storage-dir >/dev/null || exit 2\n' "$HELPER_PATH"
  fi
  cat <<'PRUNE_BODY' || return 1
set -a; . "$ENV_FILE"; set +a  # restic is a child process: without export it will not see the repository
mkdir -p "$(dirname "$LOG")" "$(dirname "$METRICS_FILE")" "$(dirname "$METRICS_FILE_ALT")"
ts_start=$(date +%s); success=0
snap_before=-1; snap_after=-1; removed=-1; busy=0
bytes_before=-1; bytes_after=-1; oldest_ts=0
# "<time> <1|0|-1> <part> <parts>" of the last weekly integrity check, see below. In a root-only
# directory: in /var/tmp anyone could create the file for a new client before its first prune,
# and the fields went into bash arithmetic, which runs $(...) inside an array index.
CHECK_STATE="/var/lib/kervax/bsrv-check/${CLIENT}.state"
check_ts=0; check_ok=-1; check_part=0; check_parts=0
mkdir -p "$(dirname "$CHECK_STATE")"; chmod 0700 "$(dirname "$CHECK_STATE")"
# the state of a client checked before 0.36: taken over once, only when root wrote it
OLD_STATE="/var/tmp/restic-check-${CLIENT}.state"
if [ ! -e "$CHECK_STATE" ] && [ -f "$OLD_STATE" ] && [ ! -L "$OLD_STATE" ] && [ "$(stat -c %u "$OLD_STATE")" = 0 ]; then
  head -c 200 "$OLD_STATE" > "$CHECK_STATE"
fi
# every field is a number or the state is ignored (as if no check had run yet)
check_state_read() {
  local a="" b="" c="" d=""
  check_ts=0; check_ok=-1; check_part=0; check_parts=0
  [ -s "$CHECK_STATE" ] || return 0
  read -r a b c d _ < "$CHECK_STATE" || true
  [[ "$a" =~ ^[0-9]{1,12}$ ]] || return 0
  check_ts="$a"
  [[ "$b" =~ ^-?[01]$ ]] && check_ok="$b"
  [[ "$c" =~ ^[0-9]{1,6}$ ]] && check_part="$c"
  [[ "$d" =~ ^[0-9]{1,6}$ ]] && check_parts="$d"
  return 0
}
CHECK_SLICE=$(( 50 * 1024 * 1024 * 1024 ))  # at most this much data is read per weekly check
# restic snapshots --json on stdin -> the groups file (argv[1]): host, tags, a few paths,
# count, first and last snapshot. More than one group only, otherwise the file is removed.
GROUPS_PY='
import json, os, re, sys, time
from datetime import datetime
out = sys.argv[1]
def unix(t):
    t = re.sub(r"\.\d+", "", t or "").replace("Z", "+00:00")
    try:
        return int(datetime.fromisoformat(t).timestamp())
    except ValueError:
        return 0
groups = {}
for s in json.load(sys.stdin) or []:
    host = s.get("hostname") or ""
    tags = sorted(s.get("tags") or [])
    g = groups.setdefault((host, tuple(tags)),
                          {"host": host, "tags": tags, "paths": [], "n": 0, "first": 0, "last": 0})
    g["n"] += 1
    for p in s.get("paths") or []:
        if p not in g["paths"] and len(g["paths"]) < 3:
            g["paths"].append(p[:120])
    ts = unix(s.get("time"))
    if ts:
        g["first"] = min(g["first"] or ts, ts)
        g["last"] = max(g["last"], ts)
if len(groups) < 2:
    if os.path.exists(out):
        os.remove(out)
    sys.exit(0)
with open(out + ".tmp", "w") as f:
    json.dump({"ts": int(time.time()), "exact_tags": True,
               "groups": sorted(groups.values(), key=lambda g: -g["last"])[:20]}, f)
os.chmod(out + ".tmp", 0o644)
os.replace(out + ".tmp", out)
'
check_state_read

# Clients cannot remove anything from their repository, but they can add a snapshot with any time
# in it, and the policy keeps the newest ones: a node that was broken into must not be able to make
# this cleanup remove the real history. So before every cleanup the snapshots are compared with
# the ones seen by the previous one. A new snapshot dated in the future, or from before that
# cleanup, stops it until somebody has looked: --suspects lists them, --accept takes them. The
# cleanup needs the repository to itself, so an ordinary backup is never older than the last one,
# however long it runs; two days are left for a clock that is off. The first run after the update
# has nothing to compare with and only looks for the future ones, and so does a repository none of
# the seen snapshots is in: another one was put in its place.
SEEN="$(dirname "$CHECK_STATE")/${CLIENT}.snaps"
snap_list() {  # "<id> <unix time>" of every snapshot; the quotes inside JSON strings are escaped
  local j rows
  j="$("$BIN" snapshots --json --no-lock 2>/dev/null)" || return 1
  rows="$(printf '%s' "$j" | grep -oE '[{]"time":"[^"]*"|"id":"[0-9a-f]{64}"' \
    | awk -F'"' '/"time":/ { t = $4; sub(/\.[0-9]+/, "", t); next } { print $4, t }')"
  [ -n "$rows" ] || { [[ "$j" =~ ^(\[\]|null)?[[:space:]]*$ ]]; return; }
  paste -d' ' <(cut -d' ' -f1 <<<"$rows") <(cut -d' ' -f2 <<<"$rows" | date -f - +%s 2>/dev/null)
}
snap_suspects() {  # $1 snap_list in a file -> the ones that do not fit
  local seen="$SEEN"; [ -f "$seen" ] || seen=/dev/null
  awk -v now="$(date +%s)" '
    FILENAME == ARGV[1] { if (FNR == 1) last = $1 + 0; else seen[$1] = 1; next }
    { n++; id[n] = $1; ts[n] = $2; if ($1 in seen) known = 1 }
    END {
      if (!known || last > now) last = 0
      for (i = 1; i <= n; i++)
        if (!(id[i] in seen) && (ts[i] == "" || ts[i] > now + 86400 || ts[i] < last - 172800)) print id[i], ts[i]
    }' "$seen" "$1"
}
snap_remember() {  # $1 snap_list in a file, $2 time of the cleanup
  { echo "$2"; cut -d' ' -f1 "$1"; } > "$SEEN.tmp" && mv -f "$SEEN.tmp" "$SEEN"
}
case "${1:-}" in
  --suspects|--accept)
    SNAPS="$(mktemp "$(dirname "$CHECK_STATE")/snaps.XXXXXX")" || exit 2
    snap_list > "$SNAPS" || { echo "the snapshots of $CLIENT could not be read" >&2; rm -f "$SNAPS"; exit 2; }
    n=0
    while read -r id ts; do
      n=$((n + 1)); host=""
      # the host is what the client wrote there
      [ "$n" -gt 50 ] || host="$("$BIN" snapshots --json --no-lock "$id" 2>/dev/null | grep -oE '"hostname":"[^"]*"' | head -n 1 | cut -d'"' -f4 | tr -cd 'A-Za-z0-9._-' | cut -c1-64)"
      echo "${id:0:8}  $(date -d "@${ts:-0}" '+%F %T')  ${host:-?}"
    done < <(snap_suspects "$SNAPS")
    echo "$CLIENT: $n new snapshot(s) that do not fit"
    if [ "$1" = --accept ]; then
      last="$(head -n 1 "$SEEN" 2>/dev/null)"; [[ "$last" =~ ^[0-9]{1,12}$ ]] || last="$ts_start"
      snap_remember "$SNAPS" "$last" && echo "$CLIENT: accepted, the next cleanup applies the policy to them"
    fi
    rm -f "$SNAPS"; exit 0 ;;
esac

# Snapshots are counted WITHOUT jq: backup servers do not have it, and the metric sat at -1
# for years. In the --json output there is exactly one "short_id" per snapshot.
# --no-lock: a restic check running next to this holds the repository, and reading failed then with
# "not accessible" or "could not be read" instead of waiting its turn at forget.
count_snaps() { "$BIN" snapshots --json --no-lock 2>/dev/null | grep -o '"short_id"' | wc -l | tr -d ' '; }
# The timestamp of the OLDEST snapshot (unix). It is the main sign of a living rotation: it
# does not depend on why the rotation stopped - broken grouping, a failed prune, a removed
# cron entry. Fractional seconds are trimmed: not every date accepts them.
oldest_snap_ts() {
  local iso
  iso="$("$BIN" snapshots --json --no-lock 2>/dev/null | grep -o '"time":"[^"]*"' | cut -d'"' -f4 | sort | head -1)"
  [ -n "$iso" ] || { echo 0; return; }
  date -d "$(printf '%s' "$iso" | sed 's/\.[0-9]*//')" +%s 2>/dev/null || echo 0
}
repo_size() { du -sb "$RESTIC_REPOSITORY" 2>/dev/null | awk '{print $1}'; }
{
  echo "=== $(date -Is) ${CLIENT}: start forget/prune ==="
  # the reason restic gives goes into the log too (wrong password, no config, no access): the
  # panel shows it next to "cleanup is not working" instead of a bare "not accessible"
  if ! cfg_err="$("$BIN" cat config --no-lock 2>&1 >/dev/null)"; then
    echo "ERROR: repo not accessible at $RESTIC_REPOSITORY: $(printf '%s\n' "$cfg_err" | grep -v '^[[:space:]]*$' | tail -n1)"
  else
    snap_before="$(count_snaps)"; [ -n "$snap_before" ] || snap_before=-1
    bytes_before="$(repo_size)"; [ -n "$bytes_before" ] || bytes_before=-1
    "$BIN" unlock >/dev/null 2>&1 || true
    # Клиентский бэкап и серверная очистка приходят к одному репозиторию, и restic
    # разводит их локом. Расписания рано или поздно встречаются (бэкап в 03:33,
    # очистка в 03:35), и prune просто падал: "repository is already locked" ->
    # success=0 -> алерт "prune упал" на ровном месте, хотя чистить было НЕЧЕГО
    # ровно две минуты. Это очередь, а не ошибка: ждём, пока освободится.
    #
    # --retry-lock умеет ждать внутри самой команды, но появился в restic 0.16;
    # на серверах встречается и 0.14, поэтому там ждём сами, глядя на список локов.
    RETRY_LOCK=""
    if "$BIN" forget --help 2>/dev/null | grep -q -- "--retry-lock"; then
      RETRY_LOCK="--retry-lock 20m"
    else
      waited=0
      while [ "$waited" -lt 1200 ] && [ "$("$BIN" list locks 2>/dev/null | grep -c .)" -gt 0 ]; do
        sleep 60; waited=$((waited+60))
      done
      [ "$waited" -gt 0 ] && echo "ждали освобождения репозитория: $((waited/60)) мин"
    fi
    # SAFETY: prune only when the policy keeps something. An EMPTY policy (every keep-* is 0)
    # would let forget wipe every snapshot. keep-last on its own saying 0 is normal: the
    # hand-written scripts this template replaced never passed --keep-last and rotated fine on
    # keep-daily/weekly/monthly. Reading that absence as "do not prune" once stopped the
    # rotation of an entire backup server for eight days.
    keep_sum=0; for _v in "${KEEP[@]}"; do case "$_v" in [0-9]*) keep_sum=$((keep_sum+_v));; esac; done
    if ! [ "${keep_sum:-0}" -ge 1 ] 2>/dev/null; then
      echo "SAFETY: every keep-* is 0 -> forget/prune SKIPPED (protection against wiping everything)"
      success=1
    else
      # --group-by host,tags: by default restic groups by host+paths and applies the policy to
      # each group separately. If a client backs up a file with a date in its name
      # (shared-20260812-030002.zip.enc), every snapshot forms a group of one, becomes the
      # "last snapshot" in it and is never removed.
      #
      # A running backup holds its lock for as long as it runs, and on a big repository that is
      # hours: app-d (5.4 TiB) backs up from Saturday evening to Monday, so a daily
      # cleanup is bound to meet it. That is not a failure. The run says BUSY, counts as done,
      # and the next run cleans up; the weekly check waits for a run that got the repository.
      #
      # A snapshot can also arrive between the comparison and forget. The snapshot files are a few
      # hundred bytes each: they are kept aside until the list after forget has been compared
      # too, and put back when something in it does not fit. The data goes only with prune.
      forget_rc=0; forget_out=""; held=""
      SNAPS="$(dirname "$CHECK_STATE")/${CLIENT}.list"; KEPT="$(dirname "$CHECK_STATE")/${CLIENT}.kept"
      rm -rf "${KEPT:?}"
      if ! snap_list > "$SNAPS"; then held="the list of snapshots could not be read"
      else
        held="$(snap_suspects "$SNAPS")"
        if [ -z "$held" ] && ! cp -a "$RESTIC_REPOSITORY/snapshots" "$KEPT"; then held="the snapshot files could not be copied aside"; fi
      fi
      if [ -z "$held" ]; then
        forget_out="$("$BIN" forget --group-by host,tags ${RETRY_LOCK} "${KEEP[@]}" 2>&1)" || forget_rc=$?
        printf '%s\n' "$forget_out"
        if ! snap_list > "$SNAPS.after"; then held="the list of snapshots could not be read"
        else
          cat "$SNAPS.after" >> "$SNAPS"; sort -u -o "$SNAPS" "$SNAPS"
          held="$(snap_suspects "$SNAPS")"
        fi
        [ -z "$held" ] || cp -an "$KEPT/." "$RESTIC_REPOSITORY/snapshots/"
      fi
      if [ -n "$held" ]; then
        if [[ "$held" =~ ^[0-9a-f]{64}\  ]]; then
          held="$(wc -l <<<"$held") new snapshot(s) with a time that does not fit (${held:0:8} ...), see: ${HELPER##*/} prune-suspects $CLIENT"
        fi
        # not SAFETY: the panel reads that word as an empty policy
        echo "ERROR: cleanup on hold, $held"
      elif [ "$forget_rc" -ne 0 ] && printf '%s' "$forget_out" | grep -qi "already locked"; then
        busy=1
      else
        prune_rc=0; prune_out="$("$BIN" prune ${RETRY_LOCK} 2>&1)" || prune_rc=$?
        printf '%s\n' "$prune_out"
        if [ "$forget_rc" -eq 0 ] && [ "$prune_rc" -eq 0 ]; then
          success=1
          snap_remember "$SNAPS" "$ts_start"
        elif [ "$forget_rc" -eq 0 ] && printf '%s' "$prune_out" | grep -qi "already locked"; then
          busy=1
        fi
      fi
      rm -rf "${KEPT:?}"; rm -f "${SNAPS:?}" "${SNAPS:?}.after"
      if [ "$busy" -eq 1 ]; then
        echo "BUSY: a running backup holds the repository, the cleanup is left for the next run"
        success=1
      fi
    fi
    # Integrity check once a week. The legacy shared script ran it every day, and moving a
    # repository onto this script must not lose it. The first check of each repository is
    # spread over the week by its name, so a helper update does not check everything in one
    # night. A repository busy with a backup is checked on the next run, not reported broken.
    # Structure and index alone do not see a damaged pack file: that shows up only on a
    # restore. So each check also reads a slice of the data, part N of T, the next part every
    # week: in T weeks every pack has been read once. T keeps a slice at about 50 GiB at most,
    # because restic check holds an exclusive lock and a backup starting meanwhile waits for it
    # (clients wait up to 2 hours since backup-setup 0.33). Repositories up to 400 GiB are read
    # whole in 8 weeks.
    check_state_read
    if [ "$check_ts" = 0 ]; then
      echo "$(( $(date +%s) - ( $(printf '%s' "$CLIENT" | cksum | cut -d' ' -f1) % 7 ) * 86400 )) -1" > "$CHECK_STATE"
    fi
    check_state_read
    if [ "$busy" -eq 0 ] && [ $(( $(date +%s) - ${check_ts:-0} )) -ge $(( 7 * 86400 )) ]; then
      parts=8
      if [ "${bytes_before:--1}" -gt 0 ] 2>/dev/null; then
        parts=$(( (bytes_before + CHECK_SLICE - 1) / CHECK_SLICE )); [ "$parts" -ge 8 ] || parts=8
      fi
      part=$(( ${check_part:-0} % parts + 1 ))
      chk_rc=0; chk_out="$("$BIN" check ${RETRY_LOCK} --read-data-subset="$part/$parts" 2>&1)" || chk_rc=$?
      printf '%s\n' "$chk_out"
      if [ "$chk_rc" -eq 0 ]; then
        echo "$(date +%s) 1 $part $parts" > "$CHECK_STATE"
      elif ! printf '%s' "$chk_out" | grep -qi "already locked"; then
        echo "$(date +%s) 0 $part $parts" > "$CHECK_STATE"
      fi
      check_state_read
    fi
    # Snapshot groups the way forget sees them (host and tags), for the panel. An old group,
    # left by a renamed host, a server that is gone or a one-off backup, is kept by the policy
    # forever: the panel shows it with the choice to archive it or remove it (forget-group).
    # Written only when the repository has more than one group.
    if command -v python3 >/dev/null 2>&1; then
      mkdir -p "$(dirname "$GROUPS_FILE")"
      if groups_json="$("$BIN" snapshots --json 2>/dev/null)"; then
        printf "%s" "$groups_json" | python3 -c "$GROUPS_PY" "$GROUPS_FILE" 2>/dev/null || true
      fi
    fi
  fi
  # Measured AFTER the prune: the size used to be taken before the cleanup, so a 1.5 GB
  # repository reported 4.6 GiB - the metric showed what was already gone.
  snap_after="$(count_snaps)"; [ -n "$snap_after" ] || snap_after=-1
  bytes_after="$(repo_size)"; [ -n "$bytes_after" ] || bytes_after=-1
  oldest_ts="$(oldest_snap_ts)"
  if [ "$snap_before" -ge 0 ] && [ "$snap_after" -ge 0 ] 2>/dev/null; then
    removed=$(( snap_before - snap_after ))
    [ "$removed" -lt 0 ] && removed=0
  fi
  echo "=== $(date -Is) ${CLIENT}: done (success=${success}, snapshots ${snap_before}->${snap_after}, removed ${removed}) ==="
} >> "$LOG" 2>&1
ts_end=$(date +%s)
# The file is put together in the root-only state directory and renamed into place. On a server
# that backs itself up the node_exporter directory used to belong to bx231, and a symlink it
# left under the fixed ".partial" name turned this write and its chmod onto any root file.
MTMP="$(mktemp "$(dirname "$CHECK_STATE")/metrics.XXXXXX")" || exit 0
{
  # prune_success reports whether the COMMANDS ran without error. It is NOT "the rotation
  # happened": a forget with nothing to remove also returns 0. Whether it happened is answered
  # by forget_removed and oldest_snapshot_timestamp below.
  echo "restic_server_prune_success{client=\"${CLIENT}\"} ${success}"
  echo "restic_server_prune_timestamp{client=\"${CLIENT}\"} ${ts_end}"
  echo "restic_server_prune_duration_seconds{client=\"${CLIENT}\"} $((ts_end-ts_start))"
  echo "restic_server_repo_bytes{client=\"${CLIENT}\"} ${bytes_after}"
  echo "restic_server_repo_bytes_before{client=\"${CLIENT}\"} ${bytes_before}"
  echo "restic_server_repo_snapshots{client=\"${CLIENT}\"} ${snap_after}"
  echo "restic_server_repo_snapshots_before{client=\"${CLIENT}\"} ${snap_before}"
  echo "restic_server_forget_removed{client=\"${CLIENT}\"} ${removed}"
  echo "restic_server_oldest_snapshot_timestamp{client=\"${CLIENT}\"} ${oldest_ts}"
  # the weekly integrity check: when and whether it passed (-1 = not checked yet)
  echo "restic_server_check_timestamp{client=\"${CLIENT}\"} ${check_ts:-0}"
  echo "restic_server_check_success{client=\"${CLIENT}\"} ${check_ok:--1}"
  # which slice of the data that check read: part N of T (0 - the check did not read data)
  echo "restic_server_check_read_part{client=\"${CLIENT}\"} ${check_part:-0}"
  echo "restic_server_check_read_parts{client=\"${CLIENT}\"} ${check_parts:-0}"
  # 1 - the last run met a running backup and left the cleanup for the next run
  echo "restic_server_prune_busy{client=\"${CLIENT}\"} ${busy}"
} > "$MTMP" && {
  chmod 0644 "$MTMP"
  # node-exporter reads the file as a whole: we publish by rename so it never catches it
  # mid-write
  cp -f "$MTMP" "${METRICS_FILE_ALT}.partial" 2>/dev/null &&
    mv -f "${METRICS_FILE_ALT}.partial" "${METRICS_FILE_ALT}"
  mv -fT "$MTMP" "${METRICS_FILE}"
}
rm -f "$MTMP"
PRUNE_BODY
}
# Generates ONLY the script and its cron entry, never the env: that holds the repository
# password, and on regeneration there is nowhere to take it from (nor any need).
write_prune_script() {
  local name="$1" kl="$2" kd="$3" kw="$4" km="$5" state="${6:-keep}" why="${7:-}" text
  install -d -m 0755 "$PRUNE_DIR" "$LOG_DIR" "$METRICS_DIR"
  # not chmod'ed when it exists: on a server that backs itself up backup-setup makes it
  # root:bx231 1775 for the backup run's own metrics, and 0755 here would make that run fail
  [ -d "$NE_METRICS_DIR" ] || install -d -m 0755 "$NE_METRICS_DIR"
  # in one move: bash reads a script as it goes, a cleanup running now must finish with the old text
  text="$(prune_script_text "$name" "$kl" "$kd" "$kw" "$km")" && printf '%s\n' "$text" | bash -n \
    && put_file "$PRUNE_DIR/restic-prune-$name.sh" 0755 root:root "$text" || return 1
  write_prune_cron "$name" "$state" "$why"
}

# The cron.d file of a repository's cleanup. state: on (the panel set it up or prune-on turned it
# on), auto (it ran before the panel took the script over), off (with the reason in the header), ask
# (nothing is cleaned until prune-on or prune-off says so; why begins with "retention " or "cron ").
# keep - whatever the file or the other cron lines say now: a rewrite never changes the decision.
CRON_CUT_WHY="its cron.d file was cut short by a full disk, so it is not known whether the cleanup was on"
write_prune_cron() {
  local name="$1" state="${2:-keep}" why="${3:-}" ps="$PRUNE_DIR/restic-prune-$1.sh" cf h m line text ask=""
  cf="$(prune_cron "$name")"
  if [ "$state" = keep ] || [ "$state" = ask ]; then
    if [ "$(prune_state "$name")" = off ] && { [ -n "$(prune_ask "$name")" ] || prune_cron_cut "$name"; }; then
      if [ "$state" = keep ]; then why="$(prune_ask "$name")"; why="${why:-cron $CRON_CUT_WHY}"
      elif prune_cron_cut "$name"; then why="$why; $CRON_CUT_WHY"; fi
      state=ask
    elif [ "$(prune_state "$name")" = off ]; then
      # turned off by the owner, it stays so; the doubt about the retention is told next to his reason
      [ "$state" = keep ] || { ask="; ${why#* }"; why=""; }
      state=off; [ -n "$why" ] || why="$(prune_off_reason "$name")"
      if [ -z "$why" ]; then
        if [ -f "$cf" ]; then why="its cron.d line was commented out by hand"
        elif prune_hand_off "$name"; then why="its cron line was commented out by hand"
        else why="nothing ran this script when the panel took it over"; fi
      fi
      why="$why$ask"
    elif [ "$state" = ask ]; then :
    elif grep -q '^# kervax-prune-on' "$cf" 2>/dev/null; then state=on
    else state=auto; fi
  fi
  # once a day, as far as possible from the client's backup (see prune_hour). The minute comes
  # from the name, not at random: a random one moved on every helper update, and an update in
  # the same hour could put it on a minute already gone, skipping that day.
  h="$(prune_hour "$name")"; m=$(( $(printf '%s' "$name" | cksum | cut -d' ' -f1) % 60 ))
  line="$m $h * * * root $ps >/dev/null 2>&1"
  case "$state" in
    off) text="$(printf '# kervax-prune-off: %s\n# to turn it on: %s prune-on %s\n# %s' "${why:-turned off}" "$HELPER_PATH" "$name" "$line")" ;;
    ask) text="$(printf '# kervax-prune-ask: %s\n# nothing is cleaned until this is run: %s prune-on %s (or prune-off)\n# %s' "$why" "$HELPER_PATH" "$name" "$line")" ;;
    on)  text="$(printf '# kervax-prune-on: to turn it off: %s prune-off %s\n%s' "$HELPER_PATH" "$name" "$line")" ;;
    *)   text="$line" ;;
  esac
  put_file "$cf" 0644 root:root "$text"
}
HELPER_PATH=/lib65/kervax/kervax-backupserver-helper

# prune-off / prune-on <name>: turn the nightly cleanup of a repository off or on. Off, the cron.d
# file keeps its line commented out under "# kervax-prune-off", and regen-prune, updates and
# re-provisioning leave it so. The script, env, log and snapshots are not touched.
cmd_prune_switch() {
  local to="$1" name="${2:-}" cf ask
  valid_name "$name" || { echo "bad repository name" >&2; return 2; }
  [ -f "$PRUNE_DIR/restic-prune-$name.sh" ] || { echo "$name has no prune script of its own ($PRUNE_DIR/restic-prune-$name.sh)" >&2; return 2; }
  cf="$(prune_cron "$name")"
  if [ "$to" = off ]; then
    write_prune_cron "$name" off "turned off by hand $(date +%F) with prune-off" \
      || { echo "$name: $cf could not be written (is the disk full?), the cleanup is as it was" >&2; return 2; }
    # an active root crontab line for the same script would keep running it
    cmd_dedup_cron >/dev/null || true
    echo "$name: cleanup is off, $cf has its line commented out; snapshots are no longer removed"
    if pgrep -f "restic-prune-$name.sh" >/dev/null 2>&1; then
      echo "$name: a cleanup started before is still running, it finishes by itself"
    fi
  else
    ! prune_cut "$PRUNE_DIR/restic-prune-$name.sh" || { echo "$name: its prune script was cut short by a full disk and cleans nothing. Run $HELPER_PATH regen-prune first" >&2; return 2; }
    ask="$(prune_ask "$name")"
    write_prune_cron "$name" on || { echo "$name: $cf could not be written (is the disk full?), the cleanup is as it was" >&2; return 2; }
    echo "$name: cleanup is on, $(grep -vE '^[[:space:]]*(#|$)' "$cf" | awk '{ printf "%02d:%02d", $2, $1 }') every night ($cf)"
    case "$ask" in retention\ *) echo "$name: the retention is taken as right: $(sed -n 's/^KEEP=(\(.*\))$/\1/p' "$PRUNE_DIR/restic-prune-$name.sh" | head -n1)" ;; esac
  fi
  refresh_stats || true
}

# prune-suspects / prune-accept <name>: the snapshots that put the cleanup of a repository on hold
# (see snap_suspects in its script), and the way to go on. Snapshots nobody can explain are
# removed by hand on this server: accepted, they would take the places of the real ones.
cmd_prune_snaps() {
  local what="$1" name="${2:-}" ps out
  valid_name "$name" || { echo "bad repository name" >&2; return 2; }
  ps="$PRUNE_DIR/restic-prune-$name.sh"
  [ -f "$ps" ] && grep -q '^snap_suspects()' "$ps" || { echo "$name has no prune script of this version ($ps)" >&2; return 2; }
  out="$(bash "$ps" "--$what")" || return
  printf '%s\n' "$out"
  case "$what:$out" in accept:*|*": 0 new snapshot(s)"*) return 0 ;; esac
  echo "a copied or moved repository: $HELPER_PATH prune-accept $name"
  echo "a node with a wrong clock: set the clock first, then the same; until then every backup of it puts the cleanup on hold again"
  echo "nobody made them: remove them first, then the cleanup goes on by itself:"
  echo "  (set -a; . $ENV_DIR/$name.env; $(sed -n 's/^BIN=//p' "$ps" | head -n1) forget <id> ...)"
}

# Use the repository's configured retention. Read the KEEP array without executing the cleanup script.
cmd_prune_preview() (
  local name="${1:-}" script env bin policy i flag count version
  local -a keep retention=() options=(forget --dry-run --no-lock --prune --group-by host,tags)
  local -A seen=()
  [ "$#" -eq 1 ] && valid_name "$name" || { echo "usage: $0 prune-preview <repo>" >&2; exit 2; }
  script="$PRUNE_DIR/restic-prune-$name.sh"
  env="$ENV_DIR/$name.env"
  [ -f "$script" ] && [ -f "$env" ] || { echo "repository cleanup script or environment is missing" >&2; exit 2; }
  bin="$(sed -n 's/^BIN=//p' "$script")"
  [ -x "$bin" ] || { echo "the cleanup script's restic binary is unavailable" >&2; exit 2; }
  policy="$(sed -n 's/^KEEP=(\(.*\))$/\1/p' "$script")"
  [[ "$policy" != *$'\n'* ]] || { echo "cannot read the cleanup policy" >&2; exit 2; }
  read -r -a keep <<< "${policy//=/ }"
  if [ "${#keep[@]}" -eq 0 ] || [ "$((${#keep[@]} % 2))" -ne 0 ]; then
    echo "cannot read the cleanup policy" >&2; exit 2
  fi
  for ((i=0; i<${#keep[@]}; i+=2)); do
    flag="${keep[i]}"; count="${keep[i+1]}"
    case "$flag" in
      --keep-last|--keep-daily|--keep-weekly|--keep-monthly) ;;
      *) echo "cannot read the cleanup policy" >&2; exit 2 ;;
    esac
    [[ "$count" =~ ^[0-9]+$ && ! ${seen[$flag]:-} ]] || { echo "cannot read the cleanup policy" >&2; exit 2; }
    seen[$flag]=1
    [[ "$count" =~ ^0+$ ]] || retention+=("$flag" "$count")
  done
  if [ "${#retention[@]}" -eq 0 ]; then
    echo "Cleanup is skipped because every retention count is zero."
    exit 0
  fi

  set -a; . "$env"; set +a
  version="$(restic_ver "$bin")"
  if [ -z "$version" ] || ver_lt "$version" 0.20.0 || ! command -v python3 >/dev/null 2>&1; then
    exec "$bin" "${options[@]}" "${retention[@]}"
  fi

  python3 -c '
import json
import subprocess
import sys

removed = []
sizes = None
seen_output = seen_groups = invalid = False
try:
    restic = subprocess.Popen(sys.argv[1:], stdout=subprocess.PIPE)
except OSError as exc:
    sys.exit(f"could not run Restic: {exc}")
with restic:
    try:
        for line in restic.stdout:
            seen_output = True
            message = json.loads(line)
            if isinstance(message, list):
                if seen_groups:
                    raise ValueError
                seen_groups = True
                for group in message:
                    removed.extend(snap["short_id"] for snap in (group["remove"] or []))
            elif message.get("message_type") == "summary":
                if sizes is not None:
                    raise ValueError
                sizes = message["bytes"]
                if not all(type(sizes[key]) is int and sizes[key] >= 0 for key in ("remove_total", "repack")):
                    raise ValueError
    except (AttributeError, KeyError, TypeError, ValueError):
        invalid = True
        for _ in restic.stdout:
            pass
    code = restic.wait()
if code:
    sys.exit(code if code > 0 else 128 - code)
# Restic emits no groups or summary for an empty repository.
if invalid or (seen_output and not seen_groups) or bool(removed) != (sizes is not None):
    sys.exit("could not read the Restic cleanup preview")

print(f"Dry run would remove {len(removed)} snapshot(s).")
for snap in removed:
    print(f"  {snap}")
if sizes is None:
    print("Restic estimates data cleanup when this policy removes snapshots.")
else:
    reclaim = sizes["remove_total"]
    repack = sizes["repack"]
    print(f"Estimated space to reclaim: {reclaim:,} bytes")
    print(f"Data to repack: {repack:,} bytes")
' "$bin" "${options[@]}" --json "${retention[@]}"
)

# The prune scripts, their retention and cron lines are read and written anew by an update, by the
# panel's provisioning and by the commands below: one at a time, under the lock of the provisioning.
# Without it an update could put back the retention the panel had just changed. Descriptor 9 is
# closed for the command and what it starts.
prune_locked() {
  local n=0
  { until flock -n 9; do
      [ "$n" -lt 300 ] || { echo "the prune scripts are being changed by another run for 5 minutes, nothing was changed - try again"; return 2; }
      n=$((n + 1)); sleep 1
    done
    "$@" 9>&-; } 9>> "$STATE_DIR/bsrv-provision.lock"
}
# Regenerates the scripts of already provisioned clients from the current template. Retention
# is read from the script itself (the KEEP=(...) line, the same source the panel reads) and the
# env is left alone. The previous script is kept next to it with a .bak-<date> suffix, so there
# is something to return to if the new template turns out worse.
cmd_regen_prune() {
  local n=0 off="" left="" failed="" lost="" ask="" f name pol kl kd kw km from bak rc state why anew=""
  [ -d "$PRUNE_DIR" ] || { echo "no prune scripts ($PRUNE_DIR)"; return 0; }
  for f in "$PRUNE_DIR"/restic-prune-*.sh; do
    [ -f "$f" ] || continue
    case "$f" in *.bak-*) continue;; esac
    name="${f##*/restic-prune-}"; name="${name%.sh}"
    [ -n "$name" ] || continue
    rc=0; pol="$(prune_policy_saved "$f")" || rc=$?
    case "$rc" in 0|3) ;; 2) lost="$lost $name"; continue ;; *) left="$left $name"; continue ;; esac
    read -r kl kd kw km from < <(printf '%s\n' "$pol")
    state=keep; why=""
    [ "$rc" -ne 3 ] || { state=ask; why="retention it was cut short by a full disk, and this retention is of $from: it may have been changed after that copy"; }
    # The retention is carried over as it stands, so regeneration never changes the policy
    # silently. keep-last is often 0 here - the scripts of an older generation did not pass the
    # flag at all - and that is fine: the script body prunes as long as ANY keep-* is set.
    # A broken script is no copy to return to, and half a copy is none either.
    if ! prune_cut "$f"; then
      bak="$f.bak-$(date +%Y%m%d-%H%M%S)"
      if ! cp -f "$f" "$bak" 2>/dev/null || ! cmp -s "$f" "$bak"; then rm -f "$bak"; failed="$failed $name"; continue; fi
    fi
    # the cron.d entry keeps its state: a cleanup turned off stays off (0.34)
    write_prune_script "$name" "$kl" "$kd" "$kw" "$km" "$state" "$why" || { failed="$failed $name"; continue; }
    if [ -n "$(prune_ask "$name")" ]; then ask="$ask $name"
    elif [ "$(prune_state "$name")" = off ]; then off="$off $name"; fi
    [ -z "$from" ] || anew="$anew
$name: the prune script had been cut short by a full disk, written anew with the retention of $from: last $kl, daily $kd, weekly $kw, monthly $km"
    n=$((n+1))
  done
  echo "prune scripts regenerated: $n${off:+, cleanup left off:$off}"
  [ -z "$anew" ] || printf '%s\n' "${anew#?}"
  [ -z "$ask" ] || echo "NOT cleaned until you confirm it, a full disk had cut the prune script or its cron file:$ask (look at KEEP= in $PRUNE_DIR/restic-prune-<name>.sh and at the head of $CRON_D/kervax-prune-<name>, then run $HELPER_PATH prune-on <name>, or prune-off <name>)"
  [ -z "$failed" ] || echo "NOT regenerated, the new script could not be written:$failed (the previous one stays)"
  [ -z "$lost" ] || echo "NOT regenerated, cut short by a full disk with no whole copy left, nothing is cleaned:$lost (put the line KEEP=(--keep-last N --keep-daily N --keep-weekly N --keep-monthly N) into $PRUNE_DIR/restic-prune-<name>.sh and run regen-prune again)"
  [ -z "$left" ] || echo "NOT regenerated, the retention in them was changed by hand and would be lost:$left (restic-prune-<name>.sh in $PRUNE_DIR stays as it is)"
}

# ------- moving repositories off the legacy shared script (/etc/systemd-rest.conf) -------
# The monolith checks, forgets and prunes every repository in one cron job, without restic
# unlock (a stale lock stopped the cleanup of app-a for 23 days), without metrics and
# with the default host+paths grouping (a group that no longer backs up is kept forever).
# adopt-legacy gives such a repository its own prune script, the same one the panel creates,
# with the same retention and the same password. The password is read here from the
# repository's block and is never printed. The block itself is commented out in the monolith
# (a copy of the file is kept next to it), and so are the blocks of repositories that are gone.
# Without --apply it is a dry run: what forget removes today and with the new grouping.

# "start end" line numbers of the repository's block: from its header ("####...name") to its
# "restic prune" (or to the line before the next header). Nothing if there is no block.
legacy_block_lines() {
  awk -v repo="RESTIC_REPOSITORY=$DATA/$1" '
    function header() { return substr($0, 1, 20) == "####################" && $0 ~ /[^#]/ }
    found && !done && header() { print start, NR - 1; done = 1 }
    header() { hdr = NR }
    $0 == repo && !found { found = 1; start = hdr ? hdr : NR }
    found && !done && NR > start && $0 ~ /^[[:space:]]*restic[[:space:]]+prune/ { print start, NR; done = 1 }
    END { if (found && !done) print start, NR }
  ' "$LEGACY_PRUNE"
}

# Puts the block's RESTIC_PASSWORD and RESTIC_REPOSITORY into the environment of the current
# (sub)shell, evaluated exactly as the monolith evaluates them. Fails if they are not there.
legacy_env() {  # name start end
  local pw_line repo_line
  pw_line="$(sed -n "${2},${3}p" "$LEGACY_PRUNE" | grep -m1 -E '^[[:space:]]*(export[[:space:]]+)?RESTIC_PASSWORD=' || true)"
  repo_line="$(sed -n "${2},${3}p" "$LEGACY_PRUNE" | grep -m1 -E '^[[:space:]]*(export[[:space:]]+)?RESTIC_REPOSITORY=' || true)"
  [ -n "$pw_line" ] && [ -n "$repo_line" ] || return 1
  eval "$pw_line"; eval "$repo_line"
  export RESTIC_PASSWORD RESTIC_REPOSITORY
  [ -n "$RESTIC_PASSWORD" ] && [ "$RESTIC_REPOSITORY" = "$DATA/$1" ]
}

# What forget removes today (the monolith groups by host+paths) and after the move (host+tags).
legacy_dry() {  # name start end kl kd kw km
  local name="$1" keep=() today after
  [ "$4" -gt 0 ] && keep+=(--keep-last "$4")
  [ "$5" -gt 0 ] && keep+=(--keep-daily "$5")
  [ "$6" -gt 0 ] && keep+=(--keep-weekly "$6")
  [ "$7" -gt 0 ] && keep+=(--keep-monthly "$7")
  today="$(mktemp)"; after="$(mktemp)"
  (
    legacy_env "$name" "$2" "$3" || exit 3
    "$RESTIC_BIN" --no-lock --no-cache forget --dry-run --json ${keep[@]+"${keep[@]}"} > "$today" 2>/dev/null
    "$RESTIC_BIN" --no-lock --no-cache forget --dry-run --json --group-by host,tags ${keep[@]+"${keep[@]}"} > "$after" 2>/dev/null
  )
  local rc=$?
  if [ "$rc" -eq 3 ]; then
    echo "$name: no password or repository in its block - left as is"
  else
    NAME="$name" POLICY="$4/$5/$6/$7" python3 - "$today" "$after" <<'PY'
import json, os, sys
def load(path):
    raw = open(path, encoding="utf-8", errors="replace").read()
    i = raw.find("[")
    try:
        return json.loads(raw[i:]) if i >= 0 else None
    except ValueError:
        return None
def removed(groups):
    out = []
    for g in groups or []:
        for s in g.get("remove") or []:
            out.append((s.get("time", "")[:10], s.get("hostname", ""), ",".join(s.get("paths") or [])))
    return sorted(out)
def kept(groups):
    return sum(len(g.get("keep") or []) for g in groups or [])
today, after = load(sys.argv[1]), load(sys.argv[2])
name = os.environ["NAME"]
if today is None or after is None:
    print(f"{name}: restic did not answer (wrong password or broken repository?) - left as is")
    sys.exit(0)
t, a = removed(today), removed(after)
print(f"{name}: policy {os.environ['POLICY']}, snapshots {kept(today) + len(t)}")
print(f"  today, groups by host+paths: forget removes {len(t)}")
line = f"  after the move, groups by host+tags: forget removes {len(a)}"
if a:
    hosts = sorted({h for _, h, _ in a})
    paths = sorted({p for _, _, p in a})
    line += f": {a[0][0]} .. {a[-1][0]}, host {', '.join(hosts)}, paths {'; '.join(paths)[:120]}"
print(line)
PY
  fi
  rm -f "$today" "$after"
  [ "$rc" -ne 3 ]
}

# The repository's own env (password from its block) and prune script with the same retention.
legacy_apply() {  # name start end kl kd kw km state [why]
  local pw
  pw="$( legacy_env "$1" "$2" "$3" && printf '%s' "$RESTIC_PASSWORD" )" || return 1
  install -d -m 0755 "$PRUNE_DIR" "$ENV_DIR"
  put_file "$ENV_DIR/$1.env" 0600 root:root "$(printf '# generated by kervax for %s (moved off %s)\nset -a\nRESTIC_REPOSITORY=%q\nRESTIC_PASSWORD=%q\nset +a' \
    "$1" "$LEGACY_PRUNE" "$DATA/$1" "$pw")" || return 1
  write_prune_script "$1" "$4" "$5" "$6" "$7" "$8" "${9:-}"
}

# Comments out line ranges of the monolith ("start:end:tag ..."). A copy of the file is kept,
# and the result must still parse, otherwise the monolith is left untouched.
legacy_comment_out() {
  local bak tmp="$LEGACY_PRUNE.kervax-tmp"
  bak="$LEGACY_PRUNE.kervax-bak-$(date +%Y%m%d-%H%M%S)"
  cp -p "$LEGACY_PRUNE" "$bak" || return 1
  if ! awk -v spec="$1" '
      BEGIN { n = split(spec, parts, " "); for (i = 1; i <= n; i++) { split(parts[i], f, ":"); s[i] = f[1] + 0; e[i] = f[2] + 0; t[i] = f[3] } }
      { tag = ""; for (i = 1; i <= n; i++) if (NR >= s[i] && NR <= e[i]) tag = t[i]
        if (tag != "" && $0 !~ /^# kervax-/) print "# kervax-" tag " " $0; else print }
    ' "$LEGACY_PRUNE" > "$tmp"; then
    rm -f "$tmp"; return 1
  fi
  if [ "$(wc -l < "$tmp")" -ne "$(awk 'END { print NR }' "$LEGACY_PRUNE")" ]; then
    echo "$LEGACY_PRUNE could not be rewritten (is the disk full?) - left as it was"; rm -f "$tmp"; return 1
  fi
  if ! sh -n "$tmp"; then
    echo "the edited $LEGACY_PRUNE does not parse - left as it was"; rm -f "$tmp"; return 1
  fi
  chmod --reference="$LEGACY_PRUNE" "$tmp"; chown --reference="$LEGACY_PRUNE" "$tmp"
  mv -f "$tmp" "$LEGACY_PRUNE"
  echo "$LEGACY_PRUNE: blocks commented out, the previous version is $bak"
}

cmd_adopt_legacy() {  # [--apply] [name...]   no names = every repository of the monolith
  local apply=0 names=() a n r start end pol kl kd kw km ranges="" moved=0 dropped=0 pstate=on pwhy=""
  for a in "$@"; do
    case "$a" in
      --apply) apply=1 ;;
      *) valid_name "$a" && names+=("$a") || { echo "bad name: $a"; return 2; } ;;
    esac
  done
  [ -f "$LEGACY_PRUNE" ] || { echo "no $LEGACY_PRUNE here"; return 0; }
  if [ ${#names[@]} -eq 0 ]; then
    mapfile -t names < <(awk -v p="RESTIC_REPOSITORY=$DATA/" 'index($0, p) == 1 { print substr($0, length(p) + 1) }' "$LEGACY_PRUNE")
  fi
  [ ${#names[@]} -gt 0 ] || { echo "$LEGACY_PRUNE has no repository blocks left"; return 0; }
  [ "$apply" = 1 ] || echo "dry run, nothing is changed (add --apply to move)"
  # The move carries the state over: when nothing runs the monolith (its cron line was commented
  # out by hand), the moved repositories keep their cleanup off, otherwise the move itself would
  # start removing snapshots that were frozen on purpose.
  legacy_schedule
  if [ -z "$L_WHERE" ]; then
    pstate=off; pwhy="moved off $LEGACY_PRUNE $(date +%F), which did not run (its cron line is commented out)"
    echo "$LEGACY_PRUNE does not run: the moved repositories keep their cleanup off (prune-on <name> turns it on)"
  fi
  for n in "${names[@]}"; do
    r="$(legacy_block_lines "$n")"
    [ -n "$r" ] || { echo "$n: no block in $LEGACY_PRUNE"; continue; }
    start="${r% *}"; end="${r#* }"
    if [ ! -d "$DATA/$n" ]; then
      echo "$n: the repository is gone, its block only sends a daily error - the block will be commented out"
      ranges="$ranges $start:$end:gone"; dropped=$((dropped + 1)); continue
    fi
    if [ -f "$PRUNE_DIR/restic-prune-$n.sh" ]; then
      echo "$n: already has its own prune script, the block cleans it a second time - the block will be commented out"
      ranges="$ranges $start:$end:dup"; dropped=$((dropped + 1)); continue
    fi
    pol="$(sed -n "${start},${end}p" "$LEGACY_PRUNE" | prune_policy)" || {
      echo "$n: its block keeps snapshots by rules the new script does not have - left as is"; continue; }
    read -r kl kd kw km <<<"$pol"
    if [ $(( kl + kd + kw + km )) -eq 0 ]; then
      echo "$n: its block has no keep-* policy - left as is"; continue
    fi
    legacy_dry "$n" "$start" "$end" "$kl" "$kd" "$kw" "$km" || continue
    if [ "$apply" = 1 ]; then
      if legacy_apply "$n" "$start" "$end" "$kl" "$kd" "$kw" "$km" "$pstate" "$pwhy"; then
        ranges="$ranges $start:$end:moved"; moved=$((moved + 1))
        if [ "$pstate" = off ]; then
          echo "  moved: $PRUNE_DIR/restic-prune-$n.sh, cleanup off as before ($(prune_cron "$n"))"
        else
          echo "  moved: $PRUNE_DIR/restic-prune-$n.sh, $(grep -vE '^[[:space:]]*(#|$)' "$(prune_cron "$n")" | awk '{ printf "%02d:%02d", $2, $1 }') every night"
        fi
      else
        echo "  $n: could not move - left as is"
      fi
    fi
  done
  if [ "$apply" = 1 ] && [ -n "$ranges" ]; then
    legacy_comment_out "$ranges" || return 1
    refresh_stats || true
    echo "moved: $moved, blocks removed for gone or doubly cleaned repositories: $dropped"
  fi
}

# ------- deploying a rest-server from scratch (clean node -> backup server) -------
# apt without questions and without needrestart: from a terminal its apt hook (debconf window
# "Pending kernel upgrade") waited for Enter until the timeout, and it would also restart services
# left over from earlier upgrades - not our business
apt_q() {
  DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 NEEDRESTART_MODE=l timeout -k 10 "${APT_TIMEOUT:-120}" \
    apt-get -q -y -o DPkg::Lock::Timeout=60 -o Dpkg::Options::=--force-confdef \
    -o Dpkg::Options::=--force-confold "$@" </dev/null >/dev/null 2>&1
}

# Installed only from the distribution's own repositories (no curl|sh from foreign domains).
ensure_pkgs() {
  local need=() p compose_version compose_package="" need_compose=0
  command -v docker    >/dev/null 2>&1 || need+=(docker.io)
  docker compose version >/dev/null 2>&1 || need_compose=1
  command -v htpasswd  >/dev/null 2>&1 || need+=(apache2-utils)
  command -v bunzip2   >/dev/null 2>&1 || need+=(bzip2)
  [ ${#need[@]} -eq 0 ] && [ "$need_compose" -eq 0 ] && return 0
  command -v apt-get >/dev/null 2>&1 || { echo "install Docker with Compose v2, htpasswd and bzip2 before deployment (apt-get is unavailable)" >&2; return 2; }
  apt_q update || true
  if [ "$need_compose" -eq 1 ]; then
    for p in docker-compose-v2 docker-compose-plugin docker-compose; do
      compose_version="$(LC_ALL=C apt-cache policy "$p" | awk '/Candidate:/ {print $2; exit}')"
      if [[ "${compose_version#*:}" =~ ^[0-9] ]] && dpkg --compare-versions "${compose_version#*:}" ge 2; then
        compose_package="$p"; break
      fi
    done
    if [ -z "$compose_package" ]; then
      echo "Docker Compose v2 is unavailable in the configured APT repositories; install the Docker Compose plugin and retry" >&2
      return 2
    fi
    need+=("$compose_package")
  fi
  APT_TIMEOUT=300 apt_q install "${need[@]}" || { echo "could not install ${need[*]}" >&2; return 2; }
  systemctl enable --now docker >/dev/null 2>&1 || true
  docker compose version >/dev/null 2>&1 || { echo "Docker Compose plugin is unavailable after package installation" >&2; return 2; }
}

# restic on the backup server: the system one, otherwise RESTIC_TARGET_VER checked against the
# baked sha256 (0.35 and older took 0.18.1 into fixed names in /tmp, the sum was optional)
ensure_restic_srv() {
  [ -x "$RESTIC_BIN" ] && return 0
  local tmp
  install -d -m 0755 "$(dirname "$KERVAX_RESTIC")"
  tmp="$(restic_fetch)" || return 2
  install -o root -g root -m 0755 "$tmp/restic" "$KERVAX_RESTIC"
  rm -rf "$tmp"
  RESTIC_BIN="$KERVAX_RESTIC"
}

# restic_fetch downloads RESTIC_TARGET_VER into a fresh mktemp -d, checks the .bz2 against the baked
# sha256 and prints the directory; the binary is <dir>/restic and reports the right version
restic_fetch() {
  local arch want f tmp got
  case "$(uname -m)" in
    x86_64) arch=amd64; want="$RESTIC_SHA_amd64" ;;
    aarch64|arm64) arch=arm64; want="$RESTIC_SHA_arm64" ;;
    *) echo "unknown architecture: $(uname -m)" >&2; return 2 ;;
  esac
  command -v bunzip2 >/dev/null 2>&1 || { apt_q update || true; apt_q install bzip2 || true; }
  f="restic_${RESTIC_TARGET_VER}_linux_${arch}.bz2"
  tmp="$(mktemp -d /tmp/kv-restic.XXXXXX)" || return 2
  if ! curl -fsSL --connect-timeout 20 --max-time 600 "https://github.com/restic/restic/releases/download/v$RESTIC_TARGET_VER/$f" -o "$tmp/$f"; then
    rm -rf "$tmp"; echo "could not download restic $RESTIC_TARGET_VER from github" >&2; return 2
  fi
  got="$(sha256sum "$tmp/$f" | awk '{ print $1 }')"
  if [ "$got" != "$want" ]; then
    rm -rf "$tmp"; echo "the sha256 did not match (expected $want, got $got), nothing was replaced" >&2; return 2
  fi
  bunzip2 -c "$tmp/$f" > "$tmp/restic" || { rm -rf "$tmp"; echo "bunzip2 failed" >&2; return 2; }
  chmod 0755 "$tmp/restic"
  [ "$(restic_ver "$tmp/restic")" = "$RESTIC_TARGET_VER" ] || { rm -rf "$tmp"; echo "the downloaded restic does not run" >&2; return 2; }
  printf '%s' "$tmp"
}

generated_compose() { grep -q '^# generated by kervax backupserver-setup$' "$COMPOSE" 2>/dev/null; }

# the last lines of a container for a message, without what may be a secret
rest_log() {
  docker logs --tail 5 "$1" 2>&1 | LC_ALL=C tr -c '[:print:]' ' ' | sed -E 's#//[^/@ ]*@#//***@#g; s#\$2[abxy]?\$[^ ]*#***#g
    s#(basic|bearer) +[^ ]+#\1 ***#Ig; s#([a-z_-]*(password|passwd|secret|token|key)"?[=:]) *[^ ]+#\1***#Ig; s/ +/ /g; s/^ | $//g' | tail -c 300
}
# Waits for the answer of a rest-server that was started just now: a slow one has up to 60 seconds, one
# that is not running or was started again by docker has failed at once. The answer is 401, or the one
# it gave before ($PROBE_WANT: 405 with --no-auth). 000 there: it does not listen on this address (a
# port on another one), and 10 seconds without a restart are all there is to see.
# $PROBE_BY - the end of the wait by $SECONDS. The answer stays in $PROBE_CODE
probe_rest_server() {  # $1 container, $2 address, curl options
  local container="$1" url="$2" want="${PROBE_WANT:-401}" from=$SECONDS run count base="" down=0 other=0 why="" log
  local by="${PROBE_BY:-$((SECONDS + 60))}"
  shift 2
  while :; do
    PROBE_CODE=000; run=""; count=""
    read -r run count <<<"$(docker inspect -f '{{.State.Running}} {{.RestartCount}}' "$container" 2>/dev/null)" || true
    if [ "$run" = true ]; then
      down=0; base="${base:-${count:-0}}"
      [ "${count:-0}" = "$base" ] || { why="does not stay up, docker starts it again and again"; break; }
      PROBE_CODE="$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "$@" "$url")" || true
      case "${PROBE_CODE:=000}" in
        000) other=0; [ "$want" != 000 ] || [ $((SECONDS - from)) -lt 10 ] || return 0 ;;
        401|"$want") return 0 ;;
        *) [ "$want" != 000 ] || return 0
           other=$((other + 1)); [ "$other" -lt 5 ] || break ;;
      esac
    else down=$((down + 1)); [ "$down" -lt 2 ] || { why="is not running"; break; }; fi
    [ "$SECONDS" -lt "$by" ] || break
    sleep 1
  done
  [ "$want" != 000 ] || want=401
  log="$(rest_log "$container")" || true
  echo "$container ${why:-did not return HTTP $want at $url in $((SECONDS - from)) s (last response: $PROBE_CODE)}${log:+; its log: $log}" >&2
  return 2
}
# what a rest-server answers now, 000 for nothing; no output when it is not running
rest_code() {  # as probe_rest_server
  local container="$1" url="$2" code="" i; shift 2
  [ "$(docker inspect -f '{{.State.Running}} {{.State.Restarting}}' "$container" 2>/dev/null)" = "true false" ] || return 0
  for i in 1 2 3; do code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "$@" "$url")" && break; sleep 1; done
  printf '%s' "${code:-000}"
}

prepare_storage() {
  local requested="$1" mount tmp
  if [ -e "$STORAGE_FILE" ] || [ -L "$STORAGE_FILE" ]; then
    read_storage || return 2
    mount="$STORAGE_MOUNT"
    if [ -n "$requested" ] && [ "$requested" != "$mount" ]; then
      echo "this backup server already uses storage $mount; moving repositories is a separate operation" >&2; return 2
    fi
    if [ -f "$DEPLOYED_FILE" ]; then load_storage; return; fi
  elif [ -z "$requested" ] || [ "$requested" = / ]; then
    install -d -m 0700 "$DATA"
    return
  else
    mount="$requested"
    check_storage_mount "$mount" || return 2
    if [ -e "$COMPOSE" ] || [ -L "$COMPOSE" ] || [ -e "$DATA" ] || [ -L "$DATA" ]; then
      echo "a backup server layout already exists; cannot change its storage to $mount" >&2; return 2
    fi
    if [ -e "$mount/kervax-rest-server" ] || [ -L "$mount/kervax-rest-server" ]; then
      echo "storage directory already exists: $mount/kervax-rest-server" >&2; return 2
    fi
    secure_storage_path "${STORAGE_FILE%/*}" || { echo "unsafe rest-server project directory" >&2; return 2; }
    tmp="$(mktemp "$STORAGE_FILE.XXXXXXXXXXXXXXXX")" || return 2
    STORAGE_MARKER="${tmp##*.}"
    if ! printf '%s\n%s\n' "$mount" "$STORAGE_MARKER" > "$tmp" || ! mv -fT "$tmp" "$STORAGE_FILE"; then rm -f "$tmp"; return 2; fi
  fi
  set_storage_path "$mount"
  create_mounted_storage || return 2
  load_storage
}

create_mounted_storage() {
  local mount="$STORAGE_MOUNT"
  check_storage_mount "$mount" || return 2
  # Keep the mount busy while creating its directories and use paths relative to it.
  if ! (cd -- "$mount" && [ "$(stat -c %d .)" != "$(stat -c %d /)" ] \
      && { [ ! -e kervax-rest-server ] && [ ! -L kervax-rest-server ] || secure_storage_path "$mount/kervax-rest-server"; } \
      && { [ ! -e kervax-rest-server/data ] && [ ! -L kervax-rest-server/data ] || secure_storage_path "$DATA"; } \
      && install -d -m 0700 kervax-rest-server kervax-rest-server/data \
      && { [ -f "kervax-rest-server/data/.kervax-volume-$STORAGE_MARKER" ] \
        || (umask 077; set -o noclobber; : > "kervax-rest-server/data/.kervax-volume-$STORAGE_MARKER"); }); then
    echo "could not create safe backup storage on $mount" >&2; return 2
  fi
}

write_http_compose() {
  local port="$1"
  cat <<COMPOSEEOF
# generated by kervax backupserver-setup
services:
  rest-server:
    hostname: rest-server
    container_name: rest-server
    image: $REST_IMAGE
    restart: always
    ports:
      - "$port:8000"
    volumes:
$(data_volume)
    environment:
      OPTIONS: "--append-only --path /data --private-repos"
COMPOSEEOF
}

move_compose() {
  local config="$1" output; shift
  if ! output="$(cd -- "${config%/*}" && timeout -k 5 60 docker compose -f "$config" "$@" 2>&1)"; then
    printf 'docker compose %s failed: %s\n' "$1" "$output" >&2; return 1
  fi
}

managed_move_compose() {
  local config="$1" container="$2" render="$3" REST_IMAGE; shift 3
  [ -f "$config" ] && [ ! -L "$config" ] && secure_storage_path "${config%/*}" || return 1
  # The image may be the one of an earlier helper: the template is compared with that
  REST_IMAGE="$(compose_image "$config")"
  [[ "$REST_IMAGE" =~ ^restic/rest-server:[0-9]+[.][0-9]+[.][0-9]+$ ]] || return 1
  # Version 0.38 wrote the same template without the comment.
  cmp -s "$config" <("$render" "$@") || cmp -s "$config" <("$render" "$@" | tail -n +2) || return 1
  local actual
  actual="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.config_files"}}|{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}' "$container")" || return 1
  [ "$actual" = "$config|$DATA" ]
}

empty_move_data() {
  local dir="$1" marker="${2:-}" entry
  secure_storage_path "$dir" || return 1
  [ ! -L "$dir/.htpasswd" ] || return 1
  if [ -e "$dir/.htpasswd" ]; then
    [ -f "$dir/.htpasswd" ] && [ "$(stat -c '%u %h' -- "$dir/.htpasswd")" = "0 1" ] || return 1
  fi
  entry="$(find "$dir" -mindepth 1 -maxdepth 1 ! -name .htpasswd ! -name "$marker" -print -quit)" || return 1
  [ -z "$entry" ]
}

move_stop() {
  [ ! -f "$MOVE_DIR/tls.yml" ] || move_compose "$TLS_DIR/docker-compose.yml" down || return 1
  move_compose "$COMPOSE" down
}

move_start() {
  local port="$1"
  move_compose "$COMPOSE" up -d --pull never || return 1
  if [ -f "$MOVE_DIR/tls.yml" ]; then
    move_compose "$TLS_DIR/docker-compose.yml" up -d --pull never || return 1
    probe_rest_server kervax-rest-tls "https://127.0.0.1:$TLS_PORT/" --insecure || return 1
  fi
  probe_rest_server rest-server "http://127.0.0.1:$port/"
}

replace_move_file() {
  local src="$1" dst="$2" tmp
  tmp="$(mktemp "$dst.XXXXXX")" || return 1
  if ! cp --preserve=mode,ownership -- "$src" "$tmp" || ! mv -fT -- "$tmp" "$dst"; then
    rm -f -- "$tmp"; return 1
  fi
}

rollback_move_storage() {
  local port="$1" marker=".kervax-volume-$STORAGE_MARKER"
  if [ ! -f "$MOVE_DIR/rollback" ]; then
    if [ -f "$MOVE_DIR/cutover" ]; then
      # A client can create a repository as soon as either new container is reachable.
      # If that happened (or the disk vanished), keep the new configuration and journal.
      check_storage_mount "$STORAGE_MOUNT" && move_stop || return 1
      if ! empty_move_data "$DATA" "$marker"; then
        if cmp -s "$MOVE_DIR/target-http.yml" "$COMPOSE" && cmp -s "$MOVE_DIR/storage" "$STORAGE_FILE" \
            && { [ ! -f "$MOVE_DIR/tls.yml" ] || cmp -s "$MOVE_DIR/target-tls.yml" "$TLS_DIR/docker-compose.yml"; }; then
          move_start "$port" || true
        fi
        echo "data appeared on the target disk; keeping it and the migration journal" >&2
        return 1
      fi
    fi
    touch "$MOVE_DIR/rollback" || return 1
  fi
  replace_move_file "$MOVE_DIR/http.yml" "$COMPOSE" || return 1
  if [ -f "$MOVE_DIR/tls.yml" ]; then
    replace_move_file "$MOVE_DIR/tls.yml" "$TLS_DIR/docker-compose.yml" || return 1
  fi
  if [ -e "$STORAGE_FILE" ]; then
    cmp -s "$MOVE_DIR/storage" "$STORAGE_FILE" && rm -f -- "$STORAGE_FILE" || return 1
  fi
  move_start "$port" && rm -f -- "$MOVE_DIR/cutover" "$MOVE_DIR/rollback" && touch "$MOVE_DIR/rolled-back"
}

apply_move_storage() {
  local source="$1" port="$2"
  if [ ! -f "$MOVE_DIR/cutover" ]; then
    create_mounted_storage || return 1
    empty_move_data "$DATA" ".kervax-volume-$STORAGE_MARKER" || { echo "target storage directory is not empty" >&2; return 1; }
    # Stop both existing writers and check again: the report and preflight can race a client.
    move_stop || return 1
    empty_move_data "$source" && [ -f "$source/.htpasswd" ] || { echo "source storage is not empty" >&2; return 1; }
    (cd -- "$DATA" && check_storage_mount "$STORAGE_MOUNT" && [ "$(stat -c %d .)" != "$(stat -c %d /)" ] \
      && install -m 0600 -- "$source/.htpasswd" .htpasswd) || return 1
    # the images stay as they are: the move pulls nothing, the update is a step of its own
    REST_IMAGE="$(compose_image "$MOVE_DIR/http.yml")" write_http_compose "$port" > "$MOVE_DIR/target-http.yml" || return 1
    if [ -f "$MOVE_DIR/tls.yml" ]; then
      REST_IMAGE="$(compose_image "$MOVE_DIR/tls.yml")" write_tls_compose > "$MOVE_DIR/target-tls.yml" || return 1
    fi
    touch "$MOVE_DIR/cutover" || return 1
  fi
  # The journal is committed before changing either Compose file. A repeat can finish the
  # switch without copying .htpasswd over any credentials subsequently added on the target.
  check_storage_mount "$STORAGE_MOUNT" || return 1
  replace_move_file "$MOVE_DIR/target-http.yml" "$COMPOSE" || return 1
  if [ -f "$MOVE_DIR/tls.yml" ]; then
    replace_move_file "$MOVE_DIR/target-tls.yml" "$TLS_DIR/docker-compose.yml" || return 1
  fi
  replace_move_file "$MOVE_DIR/storage" "$STORAGE_FILE" && load_storage && move_start "$port" || return 1
  touch "$DEPLOYED_FILE" || return 1
  [ ! -f "$MOVE_DIR/tls.yml" ] || touch "$TLS_DIR/.kervax-deployed" || return 1
}

cmd_move_storage() (
  local requested="$1" source="$DATA" port staging
  storage_mount_ok "$requested" || { echo "select the mount used for the storage move" >&2; return 2; }
  port="$(rest_port)"
  if [ ! -e "$MOVE_DIR" ]; then
    # A mount/symlink at the original data path or a custom Compose is managed elsewhere.
    if ! empty_move_data "$source" || [ ! -f "$HTPASSWD" ] || mountpoint -q -- "$source" \
        || compgen -G "$ENV_DIR/*.env" >/dev/null || compgen -G "$PRUNE_DIR/restic-prune-*.sh" >/dev/null; then
      echo "source storage is not an empty local Kervax storage directory" >&2; return 2
    fi
    if ! managed_move_compose "$COMPOSE" rest-server write_http_compose "$port" \
        || [ -e "$TLS_DIR_OLD" ] || docker inspect kervax-tls-front >/dev/null 2>&1; then
      echo "storage move requires a Kervax-managed rest-server Compose" >&2; return 2
    fi
    if [ -e "$TLS_DIR" ] || docker inspect kervax-rest-tls >/dev/null 2>&1; then
      if ! managed_move_compose "$TLS_DIR/docker-compose.yml" kervax-rest-tls write_tls_compose \
          || [ ! -f "$TLS_DIR/cert.pem" ] || [ ! -f "$TLS_DIR/key.pem" ]; then
        echo "storage move requires a Kervax-managed HTTPS Compose" >&2; return 2
      fi
    fi
    if [ -e "$requested/kervax-rest-server" ] || [ -L "$requested/kervax-rest-server" ]; then
      echo "storage directory already exists: $requested/kervax-rest-server" >&2; return 2
    fi
    staging="$(mktemp -d "$MOVE_DIR.XXXXXXXXXXXXXXXX")" || return 2
    printf '%s\n%s\n' "$requested" "${staging##*.}" > "$staging/storage" || return 2
    cp -p -- "$COMPOSE" "$staging/http.yml" || return 2
    [ ! -d "$TLS_DIR" ] || cp -p -- "$TLS_DIR/docker-compose.yml" "$staging/tls.yml" || return 2
    mv -T -- "$staging" "$MOVE_DIR" || return 2
  fi
  read_storage "$MOVE_DIR/storage" || return 2
  if [ "$STORAGE_MOUNT" != "$requested" ]; then
    echo "retry the storage move with the same mount: $STORAGE_MOUNT" >&2; return 2
  fi
  if [ -f "$MOVE_DIR/rollback" ]; then
    rollback_move_storage "$port" || { echo "could not restore the original rest-server; retry with the same mount" >&2; return 2; }
  fi
  if [ ! -f "$MOVE_DIR/cutover" ] && {
      ! cmp -s "$MOVE_DIR/http.yml" "$COMPOSE" || {
        [ -f "$MOVE_DIR/tls.yml" ] && ! cmp -s "$MOVE_DIR/tls.yml" "$TLS_DIR/docker-compose.yml";
      } || { [ ! -f "$MOVE_DIR/tls.yml" ] && [ -e "$TLS_DIR" ]; };
    }; then
    echo "rest-server Compose changed since the storage move started" >&2; return 2
  fi
  rm -f -- "$MOVE_DIR/rolled-back" || return 2
  if ! apply_move_storage "$source" "$port"; then
    if rollback_move_storage "$port"; then
      echo "storage move failed; restored the original rest-server and data" >&2
    else
      echo "storage move interrupted; original data kept, retry with the same mount" >&2
    fi
    return 2
  fi
  mv -T -- "$MOVE_DIR" "$MOVE_DIR.done.$STORAGE_MARKER" && refresh_stats || return 2
  echo "OK backup storage moved to $DATA"
)

cmd_deploy_server() {
  local port="${1:-$REST_PORT}" requested="${2:-}" fd
  valid_num "$port" || { echo "bad port" >&2; return 2; }
  [ "$port" -ge 1024 ] && [ "$port" -le 65535 ] || { echo "port outside the range 1024-65535" >&2; return 2; }
  if [ -n "$requested" ] && [ "$requested" != / ]; then check_storage_mount "$requested" || return 2; fi
  exec {fd}> "$STATE_DIR/bsrv-deploy.lock" && flock -n "$fd" || { echo "backup server deployment is already running" >&2; return 2; }
  if [ -e "$MOVE_DIR" ] || [ -L "$MOVE_DIR" ] \
      || { [ -n "$requested" ] && [ "$requested" != / ] && [ ! -e "$STORAGE_FILE" ] && [ ! -L "$STORAGE_FILE" ] \
      && [ -f "$COMPOSE" ] && { [ -f "$DEPLOYED_FILE" ] || ! generated_compose; }; }; then
    cmd_move_storage "$requested"
    return
  fi
  ensure_pkgs || return 2
  ensure_restic_srv || return 2
  # the upper directories are 0700 (as on existing servers): below them live prune-env files
  # with repository passwords - local unprivileged users may not even list them
  install -d -m 0700 /app/rest-server /app/rest-server/system || return 2
  install -d -m 0755 "$PRUNE_DIR" "$ENV_DIR" "$LOG_DIR" "$METRICS_DIR" || return 2
  # not chmod'ed when it exists: on a server that backs itself up backup-setup makes it
  # root:bx231 1775 for the backup run's own metrics, and 0755 here would make that run fail
  [ -d "$NE_METRICS_DIR" ] || install -d -m 0755 "$NE_METRICS_DIR" || return 2
  prepare_storage "$requested" || return 2
  # htpasswd must exist: with --private-repos an empty file means nobody gets in
  if [ -n "$STORAGE_MOUNT" ] && [ -L "$HTPASSWD" ]; then echo "unsafe htpasswd symlink" >&2; return 2; fi
  [ -f "$HTPASSWD" ] || (umask 077; : > "$HTPASSWD") || return 2
  # an EXISTING compose file is left alone: it may carry caddy labels, networks or tuning for a
  # particular server shared by several projects. Deploying onto a live server must not break
  # its configuration. A generated file from a failed first deploy can be retried.
  local existed=0 pending=0
  if [ -f "$COMPOSE" ] && { ! generated_compose || [ -f "$DEPLOYED_FILE" ]; }; then
    existed=1; port="$(rest_port)"
  else
    pending=1
    write_http_compose "$port" > "$COMPOSE" || return 2
    chmod 0644 "$COMPOSE" || return 2
  fi
  local rlog; rlog="$(mktemp /tmp/kv-rs.XXXXXX)" || { echo "mktemp failed" >&2; return 2; }
  if ! (cd /app/rest-server && timeout -k 10 240 docker compose up -d) >"$rlog" 2>&1; then
    echo "docker compose up failed: $(tr '\n' ' ' <"$rlog")" >&2
    rm -f "$rlog"
    [ "$pending" -eq 0 ] || (cd /app/rest-server && timeout 30 docker compose down >/dev/null 2>&1) || true
    return 2
  fi
  rm -f "$rlog"
  if ! probe_rest_server rest-server "http://127.0.0.1:$port/"; then
    [ "$pending" -eq 0 ] || (cd /app/rest-server && timeout 30 docker compose down >/dev/null 2>&1) || true
    refresh_stats || true
    return 2
  fi
  [ "$pending" -eq 0 ] || touch "$DEPLOYED_FILE" || return 2
  refresh_stats || return 2
  local ufw_state="inactive"
  command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -qi '^Status: active' && ufw_state="active"
  if [ "$existed" -eq 1 ]; then
    echo "OK rest-server was already deployed and is running (port $port, HTTP 401, ufw $ufw_state)"
  else
    echo "OK rest-server deployed: port $port, data $DATA, append-only plus private-repos, HTTP 401, ufw $ufw_state"
  fi
  ufw_docker_note || true
}

# cmd_update_image updates the rest-server image to the baked-in REST_IMAGE. The data (the
# repositories) lives in the bind-mounted /data and is NOT in the image, so updating the image
# does not touch it. The image is pulled, then the tag in the existing compose file is changed, up
# -d and wait for HTTP 401 or the answer it gave before (the server listens again); the same for the TLS one. The image is BAKED
# into the helper (the panel does not choose it - that would be a substitution vector).
rest_container() { local n; n="$(docker ps -f 'name=rest-server' --format '{{.Names}}' 2>/dev/null | head -n 1)" || true; printf '%s' "${n:-rest-server}"; }
# The rest-server of a compose file on REST_IMAGE: prints what it answers. One that does not start or
# does not answer goes back to the image it had, the reason on stdout
rest_to_image() {  # $1 compose file, $2 container ("" - the HTTP one), $3 the answer before, $4 its address, curl options
  local file="$1" name="$2" PROBE_WANT="$3" url="$4" dir="${1%/*}" was log why="" ref id="" image=""; shift 4
  was="$(mktemp "$file.XXXXXX")" && log="$(mktemp /tmp/kv-rsu.XXXXXX)" || { echo "mktemp failed"; return 1; }
  cp -p -- "$file" "$was" || { rm -f "$was" "$log"; return 1; }
  # The image it runs may have lost its name on this server: it gets it back while the container still
  # holds the image, or there is nothing to go back to when the registry does not answer
  ref="$(sed -n "s#^[[:space:]]*image:[[:space:]]*[\"']\{0,1\}\([^\"' ]*restic/rest-server:[A-Za-z0-9._-]*\).*#\1#p" "$file" | head -n 1)"
  if [ -n "$ref" ] && ! docker image inspect "$ref" >/dev/null 2>&1; then
    IFS='|' read -r id image <<<"$(docker inspect -f '{{.Image}}|{{.Config.Image}}' "${name:-$(rest_container)}" 2>/dev/null)" || true
    [ "$image" != "$ref" ] || docker tag "$id" "$ref" >/dev/null 2>&1 || true
  fi
  # ONLY the image line is edited, the rest of the compose file is left as is (--append-only and other flags)
  sed -i "s#image:.*restic/rest-server:[A-Za-z0-9._-]*#image: $REST_IMAGE#" "$file"
  if ! ( cd "$dir" && docker compose up -d ) >"$log" 2>&1; then why="$(tr '\n' ' ' <"$log" | tail -c 300)"
  elif probe_rest_server "${name:-$(rest_container)}" "$url" "$@" 2>"$log"; then rm -f "$was" "$log"; printf '%s' "$PROBE_CODE"; return 0
  else why="$(cat "$log")"; fi
  mv -f -- "$was" "$file"
  PROBE_BY="$BACK_BY"
  if ! ( cd "$dir" && docker compose up -d ) >"$log" 2>&1; then
    echo "$why. The previous image did not start again, the rest-server may be DOWN: $(tr '\n' ' ' <"$log" | tail -c 300)"
  elif ! probe_rest_server "${name:-$(rest_container)}" "$url" "$@" 2>"$log"; then
    echo "$why. The previous image is started again, but: $(cat "$log")"
  elif [ "$PROBE_CODE" = 000 ]; then echo "$why. The previous image is back and runs"
  else echo "$why. The previous image is back and answers"; fi
  rm -f "$log"
  return 1
}
cmd_update_image() {
  [ -f "$COMPOSE" ] || { echo "rest-server was not deployed by this panel (no $COMPOSE)" >&2; return 2; }
  local port cur why tls="" code was_code started=$SECONDS PROBE_BY BACK_BY
  port="$(rest_port)"
  cur="$(grep -oE 'restic/rest-server:[A-Za-z0-9._-]+' "$COMPOSE" | head -1)"
  # Both rest-servers use the same image. It is here before anything is changed
  docker image inspect "$REST_IMAGE" >/dev/null 2>&1 || why="$(docker pull "$REST_IMAGE" 2>&1)" \
    || { echo "the image update failed, nothing was changed: $(tr '\n' ' ' <<<"$why" | tail -c 300)" >&2; return 2; }
  # The agent waits 90 seconds for the answer: both servers share 60 of them (a pull that took long leaves
  # 30 at least), and the way back has the next 20
  PROBE_BY=$((started + 60)); [ "$PROBE_BY" -ge $((SECONDS + 30)) ] || PROBE_BY=$((SECONDS + 30))
  BACK_BY=$((PROBE_BY + 20))
  was_code="$(rest_code "$(rest_container)" "http://127.0.0.1:$port/")"
  code="$(rest_to_image "$COMPOSE" "" "$was_code" "http://127.0.0.1:$port/")" \
    || { echo "the image update failed: $code" >&2; refresh_stats || true; return 2; }
  # The TLS rest-server (deploy-tls-front) is a compose project of its own over the same data and
  # htpasswd. One stopped by hand stays stopped, with the new tag; one this update has left down
  # (the mark) is started by the next try.
  if tls="$(tls_compose)"; then
    local mark="${tls%/*}/.kervax-update-image"
    if [ -e "$mark" ] || [ "$(docker inspect -f '{{.State.Running}}' kervax-rest-tls 2>/dev/null)" = true ]; then
      if grep -qF "image: $REST_IMAGE" "$tls" || [ $((PROBE_BY - SECONDS)) -ge 20 ]; then :; else
        echo "the image update failed: the HTTP rest-server is updated, it took too long to start to go on with the TLS one, run the update again" >&2
        refresh_stats || true; return 2
      fi
      # what it answered before an update that has left it down is in the mark
      [ -s "$mark" ] || rest_code kervax-rest-tls "https://127.0.0.1:$TLS_PORT/" --insecure > "$mark"
      why="$(rest_to_image "$tls" kervax-rest-tls "$(cat "$mark")" "https://127.0.0.1:$TLS_PORT/" --insecure)" || {
        [ "$(docker inspect -f '{{.State.Running}}' kervax-rest-tls 2>/dev/null)" != true ] || rm -f "$mark"
        echo "the image update failed: TLS rest-server: $why (the HTTP one is updated, run the update again)" >&2; refresh_stats || true; return 2; }
      rm -f "$mark"
    else sed -i "s#image:.*restic/rest-server:[A-Za-z0-9._-]*#image: $REST_IMAGE#" "$tls"; fi
  fi
  local newver="" cid; cid="$(docker ps -qf 'name=rest-server' 2>/dev/null | head -1)"
  [ -z "$cid" ] || newver="$(rest_ver "$cid")"
  refresh_stats
  local answer="answering $code"
  [ "$code" != 000 ] || answer="running, without an answer on 127.0.0.1:$port as before the update"
  echo "OK rest-server updated -> ${REST_IMAGE#*:} (was ${cur#*:}, now ${newver:-?}), $answer"
}

# htpasswd rewrites its file in place, and a disk that fills up meanwhile takes the logins of all the clients
# with it. So it works on a copy, and the result is written over the file without emptying it first (not
# with mv: a container may have this very file mounted). The hashes only, as in the file itself. A last
# line without its newline (a file edited by hand) gets one, or htpasswd would add the new login to it.
htpasswd_put() {
  dd if="$1" of="$HTPASSWD" conv=notrunc bs=1M 2>/dev/null \
    && truncate -s "$(stat -c %s "$1")" "$HTPASSWD" && cmp -s "$1" "$HTPASSWD"
}
htpasswd_edit() {  # $1 name, $2 its line to put back, or "" for a new password on stdin
  local was new rc=1
  was="$(mktemp "$STATE_DIR/.htpasswd.XXXXXX")" || return 1
  new="$(mktemp "$STATE_DIR/.htpasswd.XXXXXX")" || { rm -f "${was:?}"; return 1; }
  if { [ ! -e "$HTPASSWD" ] || { cat "$HTPASSWD" > "$was" && cmp -s "$HTPASSWD" "$was"; }; } \
     && awk 1 "$was" > "$new" \
     && if [ -n "$2" ]; then L="$2" awk -F: -v n="$1" '$1 == n { print ENVIRON["L"]; next } { print }' "$was" > "$new"
        else htpasswd -iB -C 10 "$new" "$1" >/dev/null 2>&1; fi \
     && awk -F: -v n="$1" '$1 == n && $2 != "" { ok = 1 } END { exit !ok }' "$new" \
     && [ "$(awk -F: -v n="$1" '$1 != n' "$new")" = "$(awk -F: -v n="$1" '$1 != n' "$was")" ]; then
    if ( umask 077; htpasswd_put "$new" ); then rc=0; else htpasswd_put "$was" || true; fi
  fi
  rm -f "${was:?}" "${new:?}"
  return "$rc"
}
# A step after the new password failed: the client is never told it, so its login goes back to the old one
# and its backups go on. Always fails, with the code of a failed command.
provision_undo() {  # $1 name, $2 the line of the name in htpasswd before, "" for a new client
  if [ -n "$2" ]; then
    if htpasswd_edit "$1" "$2"; then rest_reload_htpasswd; echo "the login of '$1' is as it was before" >&2
    else echo "WARNING: the login of '$1' could not be put back, its backups fail until it is set up again" >&2; fi
  fi
  return 2
}
cmd_provision_client() {
  local name="$1" hpass="$2" repopass="$3" client_ip="$4" kl="${5:-3}" kd="${6:-7}" kw="${7:-4}" km="${8:-6}"
  local policy="${9:-reuse}" fd
  valid_name "$name" || { echo "bad name" >&2; return 2; }
  valid_ip "$client_ip" || { echo "bad ip" >&2; return 2; }
  hpass_ok "$hpass" || { echo "bad hpass: 8-128 letters, digits and . _ ~ -" >&2; return 2; }
  # checked for a new repository below; an existing one keeps the password stored on this server
  for n in "$kl" "$kd" "$kw" "$km"; do valid_num "$n" || { echo "bad retention" >&2; return 2; }; done
  # SAFETY: every keep is at least 1 (we always hold one last/daily/weekly/monthly snapshot,
  # otherwise forget/prune wipes those slices). The floor is enforced on the backup server
  # itself - the panel and backend cannot send a 0 and destroy the history.
  [ "$kl" -ge 1 ] 2>/dev/null || kl=1
  [ "$kd" -ge 1 ] 2>/dev/null || kd=1
  [ "$kw" -ge 1 ] 2>/dev/null || kw=1
  [ "$km" -ge 1 ] 2>/dev/null || km=1
  [ -d "$DATA" ] || { echo "no rest-server data dir" >&2; return 2; }
  # with_storage runs in a subshell and closes this lock when the provision call exits.
  # Serialize both modes so another provision cannot claim the name after this check.
  # regen-prune of an update holds it for some seconds: waited for
  local tries=0
  exec {fd}>> "$STATE_DIR/bsrv-provision.lock" || return 2
  until flock -n "$fd"; do
    [ "$tries" -lt 20 ] || { echo "repository provisioning is already running; retry later" >&2; return 2; }
    tries=$((tries + 1)); sleep 1
  done
  local existing=0 pstate=on pwhy="" envf="$ENV_DIR/$name.env"
  if [ "$policy" = new ]; then
    local existing_user=""
    if [ -e "$HTPASSWD" ] || [ -L "$HTPASSWD" ]; then
      existing_user="$(awk -F: -v name="$name" '$1 == name { print $1; exit }' "$HTPASSWD")" || return 2
    fi
    if [ -e "$DATA/$name" ] || [ -L "$DATA/$name" ] || [ -e "$envf" ] || [ -L "$envf" ] || [ -n "$existing_user" ]; then
      echo "repository '$name' already exists or is reserved; ask a panel administrator with access to all server groups" >&2
      return 2
    fi
  fi
  # 0) RE-PROVISIONING: the repository already exists.
  # `restic init` is idempotent, but a repository keeps its FIRST password FOREVER. Sending a
  # new one is impossible: the client would get "wrong password" and prune-env would start
  # lying, breaking both the rotation and the recovery password (get-client-creds would return
  # garbage). So we CONNECT to the existing repository (the snapshot history is preserved)
  # instead of recreating it: its password is taken from prune-env and verified to actually
  # open the repository. There is no deletion here and there will not be - removing a
  # repository stays a manual root operation on this server.
  if [ -f "$DATA/$name/config" ]; then
    [ "$policy" != new ] || { echo "repository '$name' already exists" >&2; return 2; }
    existing=1
    local old=""
    [ -f "$envf" ] && old="$(sed -n 's/^RESTIC_PASSWORD="\?\([^"]*\)"\?$/\1/p' "$envf" | head -1)"
    if [ -z "$old" ]; then
      echo "repository '$name' already exists but its password was not found on the server ($envf) - it was provisioned by a different panel. Take the password from the vault and configure the client manually, or remove the repository as root on the backup server: rm -rf $DATA/$name (THIS ERASES THE HISTORY)" >&2
      return 2
    fi
    local cfg_err
    if ! cfg_err="$(RESTIC_REPOSITORY="$DATA/$name" RESTIC_PASSWORD="$old" "$RESTIC_BIN" --no-cache cat config 2>&1 >/dev/null)"; then
      cfg_err="$(printf '%s\n' "$cfg_err" | grep -v '^[[:space:]]*$' | tail -n1 | cut -c1-300)"
      case "$cfg_err" in
        *"wrong password"*|*"no key found"*)
          echo "repository '$name' exists but the password stored on the server does NOT open it ($envf) - the correct password from the vault is required. This cannot be repaired automatically" >&2 ;;
        *) echo "repository '$name' exists but restic could not open it: ${cfg_err:-no reason given}" >&2 ;;
      esac
      return 2
    fi
    repopass="$old"
    # the retention of an existing repository is left alone - it is set at first provisioning
    local ps="$PRUNE_DIR/restic-prune-$name.sh"
    if [ -f "$ps" ]; then
      local pol okl okd okw okm
      # rules of the owner this script would lose: it stays as it is, only the env is renewed
      # (a script that was cut short with no whole copy left gets the retention asked for now, but the
      # form sends one in any case: the cleanup waits until it is confirmed)
      local prc=0
      pol="$(prune_policy_saved "$ps")" || prc=$?
      case "$prc" in
        1) pstate=asis ;;
        2) pstate=ask; pwhy="retention it was cut short by a full disk with no whole copy left, and this retention is the one of the last setup" ;;
        3) pstate=ask; pwhy="retention it was cut short by a full disk, and this retention is of ${pol##* }: it may have been changed after that copy" ;;
      esac
      read -r okl okd okw okm _ < <(printf '%s\n' "${pol:-0 0 0 0}")
      [ "${okl:-0}" -ge 1 ] 2>/dev/null && kl="$okl"
      [ "${okd:-0}" -ge 1 ] 2>/dev/null && kd="$okd"
      [ "${okw:-0}" -ge 1 ] 2>/dev/null && kw="$okw"
      [ "${okm:-0}" -ge 1 ] 2>/dev/null && km="$okm"
    fi
  fi
  # the password goes into the prune env, which root sources every night, as RESTIC_PASSWORD="..."
  if [ "$existing" -eq 0 ] && ! secret_ok "$repopass"; then
    echo "bad repopass: 8-256 characters without quotes, \$, \\, ;, spaces or ~" >&2; return 2
  fi
  # 1) htpasswd (bcrypt cost 10) - the client's access to the rest-server (this transport
  # password can be rotated freely: it is not about data encryption, and the panel hands the
  # client a new one)
  # on stdin (-i), not in argv: any user of the server sees the arguments in ps
  local hold=""
  [ ! -e "$HTPASSWD" ] || hold="$(awk -F: -v name="$name" '$1 == name { print; exit }' "$HTPASSWD")" || return 2
  printf '%s\n' "$hpass" | htpasswd_edit "$name" "" || { echo "htpasswd failed, the logins are as they were" >&2; return 2; }
  # 1a) WAIT until the rest-servers see the new user. Each re-reads htpasswd by itself only
  # every 30 seconds, so they get SIGHUP; an init or a client backup that comes before the
  # re-read gets a 401 (seen on live nodes: the HTTP one at init, the TLS one at the client's
  # first backup). Both ports are polled until the credentials work; 40 seconds cover the
  # 30-second self check if a signal did not get through.
  rest_reload_htpasswd
  if command -v curl >/dev/null 2>&1; then
    local i code tcode=200 tls="" own=""
    command -v docker >/dev/null 2>&1 && [ -n "$(docker ps -q --filter "publish=$TLS_PORT" 2>/dev/null)" ] && tls=1
    # something else on that port may refuse this address: only the TLS rest-server has to answer
    [ -n "$tls" ] && [ "$(docker inspect -f '{{.State.Running}}' kervax-rest-tls 2>/dev/null)" = true ] && own=1
    # the login goes to curl as a config on stdin (-K -), not in argv; hpass_ok leaves no quotes in it
    local cauth; cauth="$(printf 'user = "%s:%s"' "$name" "$hpass")"
    for i in $(seq 1 40); do
      code=$(printf '%s\n' "$cauth" | curl -K - -s -o /dev/null -w '%{http_code}' --max-time 5 \
             "http://127.0.0.1:$(rest_port)/$name/config" 2>/dev/null) || true
      [ -n "$tls" ] && tcode=$(printf '%s\n' "$cauth" | curl -K - -sk -o /dev/null -w '%{http_code}' --max-time 5 \
             "https://127.0.0.1:$TLS_PORT/$name/config" 2>/dev/null || true)
      [ "$tcode" != 000 ] || [ -n "$own" ] || tcode=200
      # 404/403/200 - the credentials are already accepted. curl prints 000 by itself for no answer
      case "${code:-000} ${tcode:-000}" in *401*|*000*) sleep 1 ;; *) break ;; esac
    done
    [ "$code" = "401" ] && { echo "the rest-server did not accept the new user within 40s (htpasswd written, authentication still fails)" >&2; provision_undo "$name" "$hold"; return; }
    [ "$tcode" = "401" ] && { echo "the TLS rest-server on :$TLS_PORT did not accept the new user within 40s (htpasswd written, authentication still fails)" >&2; provision_undo "$name" "$hold"; return; }
    [ "${code:-000}" != 000 ] || { echo "the rest-server on :$(rest_port) does not answer - check docker logs rest-server" >&2; provision_undo "$name" "$hold"; return; }
    [ "${tcode:-000}" != 000 ] || { echo "the TLS rest-server on :$TLS_PORT does not answer - check docker logs kervax-rest-tls" >&2; provision_undo "$name" "$hold"; return; }
  else
    sleep 2   # without curl there is nothing to check with - give the server time to re-read the file
  fi
  # 2) initialise the repository through the local rest-server (correct file permissions inside)
  if [ "$existing" -eq 0 ]; then
    local ilog rc=0; ilog="$(mktemp /tmp/kv-init.XXXXXX)" || { echo "mktemp failed" >&2; provision_undo "$name" "$hold"; return; }
    RESTIC_REPOSITORY="rest:http://$name:$hpass@127.0.0.1:$(rest_port)/$name" RESTIC_PASSWORD="$repopass" \
      "$RESTIC_BIN" init >"$ilog" 2>&1 || rc=$?
    if [ $rc -ne 0 ] && ! grep -q 'config file already exists\|already initialized' "$ilog"; then
      echo "init failed: $(tr '\n' ' ' <"$ilog")" >&2; rm -f "$ilog"; provision_undo "$name" "$hold"; return
    fi
    rm -f "$ilog"
  fi
  # 3) ufw allow for the client IP to the rest port and the TLS port (if a front exists) - best effort.
  # The port the rest-server actually listens on: a server deployed on a custom port used to get
  # the rule for the default one
  if command -v ufw >/dev/null 2>&1; then
    ufw allow proto tcp from "$client_ip" to any port "$(rest_port)" >/dev/null 2>&1 || true
    ufw route allow proto tcp from "$client_ip" to any port 8000 >/dev/null 2>&1 || true
    [ -f "$(tls_dir)/cert.pem" ] && ufw allow proto tcp from "$client_ip" to any port "$TLS_PORT" >/dev/null 2>&1 || true
  fi
  # 4) prune env, script and cron with retention (for an existing repository with the same,
  # CORRECT password: this also repairs an env that a previous re-provisioning corrupted). A new
  # repository gets its cleanup on; an existing one whose cleanup was turned off keeps it off.
  [ "$existing" -eq 1 ] && [ "$pstate" = on ] && [ -f "$PRUNE_DIR/restic-prune-$name.sh" ] && pstate=keep
  install_prune "$name" "$kl" "$kd" "$kw" "$km" "$repopass" "$pstate" "$pwhy" || {
    echo "the repository is there, but its password file or its cleanup could not be written (is the disk full?) - free some space and set it up again" >&2
    provision_undo "$name" "$hold"; return; }
  [ "$pstate" != asis ] || echo "the retention in restic-prune-$name.sh was changed by hand, the script stays as it is" >&2
  [ -z "$(prune_ask "$name")" ] || echo "the cleanup of '$name' waits for a confirmation: $HELPER_PATH prune-on $name" >&2
  refresh_stats
  ufw_docker_note >&2 || true
  if [ "$existing" -eq 1 ]; then
    # the panel does not know the password of an existing repository - return it, otherwise the client cannot be set up
    printf 'OK existing %s\nREPOPASS_B64=%s\n' "$name" "$(printf '%s' "$repopass" | base64 -w0)"
  else
    echo "OK provisioned $name"
  fi
}

# ------- native TLS rest-server on :64101 (WITHOUT an extra caddy layer) -------
# A second rest-server container with --tls over THE SAME data and htpasswd (append-only plus
# private-repos) and a self-signed certificate (openssl, 3650 days, no renewal). HTTP :64100 is
# left alone, so HTTP and HTTPS work at the same time. There used to be a caddy front here; it
# is now removed (migration).
write_tls_compose() {
  cat <<COMPOSEEOF
# generated by kervax backupserver-setup
services:
  rest-server-tls:
    image: $REST_IMAGE
    hostname: rest-server-tls
    container_name: kervax-rest-tls
    restart: always
    ports:
      - "$TLS_PORT:8000"
    environment:
      OPTIONS: "--append-only --path /data --private-repos --tls --tls-cert /certs/cert.pem --tls-key /certs/key.pem"
    volumes:
$(data_volume)
      - "$TLS_DIR/cert.pem:/certs/cert.pem:ro"
      - "$TLS_DIR/key.pem:/certs/key.pem:ro"
COMPOSEEOF
}

cmd_deploy_tls_front() {
  local san_ip="$1" san_dns="${2:-}" dns_note=""
  valid_ip "$san_ip" || { echo "bad san ip" >&2; return 2; }
  # the name goes into the openssl -addext line: anything but a plain DNS name (a comma adds SANs
  # of its own choice) is left out, the certificate is still valid for the IP
  if [ -n "$san_dns" ] && ! valid_dns "$san_dns"; then
    dns_note=" (the DNS name was not a valid host name and was left out of the certificate)"; san_dns=""
  fi
  command -v docker >/dev/null 2>&1 || { echo "no docker" >&2; return 2; }
  [ "$(rest_port)" != "$TLS_PORT" ] || { echo "rest-server HTTP already uses port $TLS_PORT" >&2; return 2; }
  install -d -m 0755 "$TLS_DIR"
  # MIGRATION of the 0.14 layout (system/kervax-tls -> its own directory). Strictly BEFORE
  # generating the certificate: the certificate is moved rather than reissued, otherwise
  # clients pinned with --cacert would break.
  if [ -f "$TLS_DIR_OLD/cert.pem" ] || [ -f "$TLS_DIR_OLD/docker-compose.yml" ]; then
    if [ -f "$TLS_DIR_OLD/docker-compose.yml" ]; then
      ( cd "$TLS_DIR_OLD" && docker compose down ) >/dev/null 2>&1 || true
    fi
    docker rm -f kervax-rest-tls >/dev/null 2>&1 || true  # the name is held by the old project
    for f in cert.pem key.pem; do
      if [ -f "$TLS_DIR_OLD/$f" ] && [ ! -f "$TLS_DIR/$f" ]; then mv -f "$TLS_DIR_OLD/$f" "$TLS_DIR/$f"; fi
    done
    rm -rf "$TLS_DIR_OLD"
  fi
  if [ ! -f "$TLS_DIR/cert.pem" ] || [ ! -f "$TLS_DIR/key.pem" ]; then
    local ext="subjectAltName=IP:$san_ip"; [ -n "$san_dns" ] && ext="$ext,DNS:$san_dns"
    openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
      -keyout "$TLS_DIR/key.pem" -out "$TLS_DIR/cert.pem" \
      -subj "/CN=${san_dns:-$san_ip}" -addext "$ext" >/dev/null 2>&1 || { echo "cert gen failed" >&2; return 2; }
    chmod 0600 "$TLS_DIR/key.pem"; chmod 0644 "$TLS_DIR/cert.pem"
  fi
  # remove the old caddy front, if any (migration to the native TLS rest-server)
  docker rm -f kervax-tls-front >/dev/null 2>&1 || true
  rm -f "$TLS_DIR/Caddyfile" 2>/dev/null || true
  # a second rest-server with native TLS over the same data; the image is BAKED in (like the
  # main one, not chosen by the panel). The entrypoint adds --path /data --htpasswd-file
  # /data/.htpasswd itself; OPTIONS carries the rest.
  write_tls_compose > "$TLS_DIR/docker-compose.yml" || return 2
  local tlog; tlog="$(mktemp /tmp/kv-tls.XXXXXX)" || { echo "mktemp failed" >&2; return 2; }
  ( cd "$TLS_DIR" && timeout -k 10 180 docker compose up -d ) >"$tlog" 2>&1 || { echo "rest-tls up failed: $(tr '\n' ' ' <"$tlog")" >&2; rm -f "$tlog"; return 2; }
  rm -f "$tlog"
  probe_rest_server kervax-rest-tls "https://127.0.0.1:$TLS_PORT/" --insecure || { refresh_stats || true; return 2; }
  touch "$TLS_DIR/.kervax-deployed" || return 2
  refresh_stats || return 2
  echo "OK native TLS rest-server on :$TLS_PORT$dns_note"
  ufw_docker_note || true
}

# allow-tls <client_ip> opens the TLS port for a client that moves from http to https: the same
# ufw rules provision-client writes (the port on the host and the route to the container port, for
# a published docker port). Idempotent; the TLS rest-server has to be running already.
cmd_allow_tls() {
  local client_ip="$1"
  valid_ip "$client_ip" || { echo "bad ip" >&2; return 2; }
  [ -f "$(tls_dir)/cert.pem" ] || { echo "no TLS rest-server on this backup server (enable HTTPS first)" >&2; return 2; }
  command -v docker >/dev/null 2>&1 && [ -n "$(docker ps -q --filter "publish=$TLS_PORT" 2>/dev/null)" ] \
    || { echo "the TLS rest-server on :$TLS_PORT is not running" >&2; return 2; }
  if ! command -v ufw >/dev/null 2>&1; then
    echo "OK :$TLS_PORT, ufw is not installed"; return 0
  fi
  ufw allow proto tcp from "$client_ip" to any port "$TLS_PORT" >/dev/null 2>&1 || { echo "ufw allow failed" >&2; return 2; }
  ufw route allow proto tcp from "$client_ip" to any port 8000 >/dev/null 2>&1 || true
  echo "OK :$TLS_PORT open for $client_ip"
}

# ------- mirrors (0.38): a mirror server pulls copies of chosen repositories -------
# The mirror logs in as kervax-mread with its own key. Its line in authorized_keys pins the mirror's
# address (from=) and forces kervax-mirror-serve, which runs as root through sudo and can do two
# things only: list a repository allowed to that mirror, or send files of it as a tar. Nothing here
# writes into a repository, and this server gets no key and no login to the mirror: whoever takes
# this server cannot reach the copies there.
MREAD_USER=kervax-mread
MREAD_HOME=/var/lib/kervax-mread
MIRROR_ALLOW_D=/etc/kervax/mirror-allow
MIRROR_SERVED_D=/var/lib/kervax/mirror-served
MIRROR_SERVE=/lib65/kervax/kervax-mirror-serve
MIRROR_SUDOERS=/etc/sudoers.d/kervax-mread
mirror_pubkey_ok() { [[ "$1" =~ ^ssh-ed25519\ [A-Za-z0-9+/]{68}$ ]]; }
# sshd and ufw live in sbin, which cron's PATH leaves out
sbin() { command -v "$1" 2>/dev/null || { [ -x "/usr/sbin/$1" ] && echo "/usr/sbin/$1"; } || true; }
ssh_port() {
  local b p=""; b="$(sbin sshd)"
  [ -n "$b" ] && p="$("$b" -T 2>/dev/null | awk '$1 == "port" { print $2; exit }')"
  [[ "$p" =~ ^[0-9]+$ ]] && echo "$p" || echo 22
}
# the host key the mirror pins: ed25519 when there is one
ssh_hostkey() {
  local f
  for f in /etc/ssh/ssh_host_ed25519_key.pub /etc/ssh/ssh_host_ecdsa_key.pub /etc/ssh/ssh_host_rsa_key.pub; do
    [ -f "$f" ] && { cut -d' ' -f1,2 "$f" | head -n1; return 0; }
  done
}
mirror_ssh_json() {
  local hk; hk="$(ssh_hostkey)"
  [ -n "$hk" ] || { echo null; return 0; }
  printf '{"port":%s,"hostkey":"%s"}' "$(ssh_port)" "$(json_escape "$hk")"
}
# which mirrors may read here, which repositories, and when each was last read
mirrors_json() {
  local f m out="" ip repos served r ts
  for f in "$MIRROR_ALLOW_D"/*.conf; do
    [ -f "$f" ] || continue
    m="${f##*/}"; m="${m%.conf}"
    valid_name "$m" || continue
    ip="$(sed -n 's/^ip=//p' "$f" | head -n1)"
    repos=""; served=""
    while IFS= read -r r; do
      valid_name "$r" || continue
      repos="${repos:+$repos,}\"$(json_escape "$r")\""
      ts="$(stat -c %Y "$MIRROR_SERVED_D/$m--$r" 2>/dev/null || echo 0)"
      served="${served:+$served,}\"$(json_escape "$r")\":${ts:-0}"
    done < <(cat "$MIRROR_ALLOW_D/$m" 2>/dev/null || true)
    out="${out:+$out,}\"$(json_escape "$m")\":{\"ip\":\"$(json_escape "$ip")\",\"repos\":[$repos],\"served\":{$served}}"
  done
  echo "{$out}"
}
ensure_mirror_python() {
  if [ ! -x /usr/bin/python3 ]; then
    command -v apt-get >/dev/null 2>&1 && APT_TIMEOUT=600 apt_q install python3 || true
    [ -x /usr/bin/python3 ] || { echo "python3 is required for mirror access" >&2; return 2; }
  fi
}
ensure_mread_user() {
  ensure_mirror_python || return 2
  if ! id "$MREAD_USER" >/dev/null 2>&1; then
    useradd --system --home-dir "$MREAD_HOME" --no-create-home --shell /bin/sh "$MREAD_USER" \
      || { echo "could not create the user $MREAD_USER" >&2; return 2; }
  fi
  # no password, but not a locked one either: sshd turns away a locked account
  usermod -p '*' "$MREAD_USER" >/dev/null 2>&1 || true
  install -d -o root -g root -m 0755 "$MREAD_HOME" "$MREAD_HOME/.ssh"
  if ! command -v sudo >/dev/null 2>&1; then
    command -v apt-get >/dev/null 2>&1 && APT_TIMEOUT=600 apt_q install sudo || true
    command -v sudo >/dev/null 2>&1 || { echo "sudo is required for the mirror access and is missing" >&2; return 2; }
  fi
  local tmp; tmp="$(mktemp)"
  # no pty (use_pty would bend the tar stream), the request goes through as SSH_ORIGINAL_COMMAND
  printf 'Defaults:%s !requiretty, !use_pty, env_keep += "SSH_ORIGINAL_COMMAND"\n%s ALL=(root) NOPASSWD: %s\n' \
    "$MREAD_USER" "$MREAD_USER" "$MIRROR_SERVE" > "$tmp"
  if ! visudo -cf "$tmp" >/dev/null 2>&1; then
    rm -f "$tmp"; echo "the sudoers rule for $MREAD_USER did not pass visudo" >&2; return 2
  fi
  install -m 0440 -o root -g root "$tmp" "$MIRROR_SUDOERS"; rm -f "$tmp"
}
rebuild_authorized_keys() {
  local f m ip pk text=""
  install -d -o root -g root -m 0755 "$MREAD_HOME" "$MREAD_HOME/.ssh"
  for f in "$MIRROR_ALLOW_D"/*.conf; do
    [ -f "$f" ] || continue
    m="${f##*/}"; m="${m%.conf}"
    valid_name "$m" || continue
    ip="$(sed -n 's/^ip=//p' "$f" | head -n1)"; pk="$(sed -n 's/^pubkey=//p' "$f" | head -n1)"
    valid_ip "$ip" && mirror_pubkey_ok "$pk" || continue
    text="${text:+$text$'\n'}$(printf 'restrict,from="%s",command="sudo -n %s %s" %s kervax-mirror:%s' "$ip" "$MIRROR_SERVE" "$m" "$pk" "$m")"
  done
  if [ -z "$text" ]; then : > "$MREAD_HOME/.ssh/authorized_keys"
  else put_file "$MREAD_HOME/.ssh/authorized_keys" 0644 root:root "$text" || { echo "the keys of the mirrors could not be written (is the disk full?), they are as they were" >&2; return 2; }; fi
}
# the mirror's address to the SSH port, in ufw (when ufw is on); "" removes this mirror's rules
mirror_ufw() {  # name ip
  local m="$1" ip="$2" ufw n port
  ufw="$(sbin ufw)"
  [ -n "$ufw" ] && "$ufw" status 2>/dev/null | grep -q '^Status: active' || return 0
  for n in $("$ufw" status numbered 2>/dev/null \
             | awk -v c="# kervax-mirror $m" '{ sub(/[ \t]+$/, "") } length($0) >= length(c) && substr($0, length($0) - length(c) + 1) == c' \
             | { if [ -n "$ip" ]; then grep -vF " $ip " || true; else cat; fi; } \
             | sed -n 's/^\[ *\([0-9][0-9]*\)\].*/\1/p' | sort -rn); do
    "$ufw" --force delete "$n" >/dev/null 2>&1 || true
  done
  [ -n "$ip" ] || return 0
  port="$(ssh_port)"
  "$ufw" allow proto tcp from "$ip" to any port "$port" comment "kervax-mirror $m" >/dev/null 2>&1 \
    || echo "NOTE: ufw did not take the rule for $ip to port $port"
}
# sshd settings that would turn the mirror away; told, not changed
sshd_notes() {  # ip
  local b t port; b="$(sbin sshd)"; [ -n "$b" ] || { echo "NOTE: sshd is not found on this server"; return 0; }
  port="$(ssh_port)"
  t="$("$b" -T -C "user=$MREAD_USER,host=$1,addr=$1,laddr=0.0.0.0,lport=$port" 2>/dev/null || true)"
  [ -n "$t" ] || return 0
  grep -qx 'pubkeyauthentication no' <<<"$t" && echo "NOTE: sshd has PubkeyAuthentication no for $MREAD_USER"
  if grep -q '^allowusers ' <<<"$t" && ! grep '^allowusers ' <<<"$t" | grep -qw -- "$MREAD_USER"; then
    echo "NOTE: sshd lets in only AllowUsers: add $MREAD_USER there, otherwise the mirror is turned away"
  fi
  if grep -q '^allowgroups ' <<<"$t" && ! grep '^allowgroups ' <<<"$t" | grep -qw -- "$MREAD_USER"; then
    echo "NOTE: sshd lets in only AllowGroups: add the group $MREAD_USER there, otherwise the mirror is turned away"
  fi
  if grep '^denyusers ' <<<"$t" | grep -qwE -- "$MREAD_USER|\\*"; then
    echo "NOTE: sshd DenyUsers turns $MREAD_USER away"
  fi
  return 0
}
# mirror-allow <mirror> <ip> <pubkey> [repo...]: what this mirror may read. No repositories takes
# its access away. The list replaces the previous one; the copies on the mirror are not touched
# either way (this server cannot reach them).
cmd_mirror_allow() {
  local m="${1:-}" ip="${2:-}" pk="${3:-}" r ok="" skipped=""
  [ $# -ge 3 ] && shift 3 || shift $#
  valid_name "$m" || { echo "bad mirror name" >&2; return 2; }
  if [ $# -eq 0 ]; then
    rm -f "$MIRROR_ALLOW_D/$m" "$MIRROR_ALLOW_D/$m.conf"
    [ -d "$MREAD_HOME/.ssh" ] && rebuild_authorized_keys
    mirror_ufw "$m" ""
    echo "OK mirror $m: no access any more"
    return 0
  fi
  valid_ip "$ip" || { echo "bad mirror ip" >&2; return 2; }
  mirror_pubkey_ok "$pk" || { echo "bad mirror key (ssh-ed25519 expected)" >&2; return 2; }
  for r in "$@"; do
    valid_name "$r" || continue
    if [ -d "$DATA/$r" ] && [ ! -L "$DATA/$r" ] && [ -f "$DATA/$r/config" ]; then ok="$ok$r"$'\n'; else skipped="$skipped $r"; fi
  done
  [ -n "$ok" ] || { echo "none of the repositories is here:$skipped" >&2; return 2; }
  ensure_mread_user || return 2
  install -d -o root -g root -m 0755 "$MIRROR_ALLOW_D"
  printf '%s' "$ok" > "$MIRROR_ALLOW_D/.$m.tmp" && chmod 0644 "$MIRROR_ALLOW_D/.$m.tmp" && mv -f "$MIRROR_ALLOW_D/.$m.tmp" "$MIRROR_ALLOW_D/$m"
  printf 'ip=%s\npubkey=%s\n' "$ip" "$pk" > "$MIRROR_ALLOW_D/.$m.conf.tmp" && chmod 0644 "$MIRROR_ALLOW_D/.$m.conf.tmp" \
    && mv -f "$MIRROR_ALLOW_D/.$m.conf.tmp" "$MIRROR_ALLOW_D/$m.conf"
  rebuild_authorized_keys
  mirror_ufw "$m" "$ip"
  echo "OK mirror $m ($ip) may read: $(printf '%s' "$ok" | paste -sd' ' -), ssh port $(ssh_port)"
  [ -z "$skipped" ] || echo "NOTE: not here, left out:$skipped"
  sshd_notes "$ip"
}

# the certificate is returned as a single base64 line (it survives the spool's tr '\n'; the client decodes it into cacert)
cmd_get_cert() { local d; d="$(tls_dir)"; [ -f "$d/cert.pem" ] && base64 -w0 "$d/cert.pem" || { echo "no cert" >&2; return 2; }; }

# DR: the client's repository password from prune-env (repopass is duplicated here next to the
# backups) for the case where the client is dead and nothing can be recovered from it. A single
# base64 line.
cmd_get_client_creds() {
  local name="$1"
  valid_name "$name" || { echo "bad name" >&2; return 2; }
  local env="$ENV_DIR/$name.env"
  [ -f "$env" ] || { echo "no prune-env for $name (was the repository provisioned by a different panel?)" >&2; return 2; }
  local pass repo
  pass="$(sed -n 's/^RESTIC_PASSWORD="\?\([^"]*\)"\?$/\1/p' "$env" | head -1)"
  repo="$(sed -n 's/^RESTIC_REPOSITORY="\?\([^"]*\)"\?$/\1/p' "$env" | head -1)"
  printf 'repopass=%s\nrepo_local=%s\n' "$pass" "$repo" | base64 -w0
}

# ------- spool: execute provisioning requests (secrets are 0600 and removed at once) -------
# cmd_restic_update brings every restic the server runs (server_restic_bins) up to
# RESTIC_TARGET_VER: only the ones that are older, a newer one is never touched. Downloaded from
# github, checked against the baked sha256, then swapped in atomically. A binary that came from a
# package gets the package put on hold, otherwise apt would bring the old one back on the next
# upgrade.
cmd_restic_update() {
  local b cur old=() tmp newbin nb out="" pkg held=""
  while IFS= read -r b; do
    [ -x "$b" ] || continue
    cur="$(restic_ver "$b")"
    if [ -z "$cur" ]; then echo "$b does not report a restic version, left alone" >&2; continue; fi
    if ver_lt "$cur" "$RESTIC_TARGET_VER"; then old+=("$b"); echo "$b: restic $cur"; fi
  done < <(server_restic_bins)
  if [ "${#old[@]}" -eq 0 ]; then echo "restic is $RESTIC_TARGET_VER or newer, nothing to update"; return 0; fi
  tmp="$(restic_fetch)" || return 2
  newbin="$tmp/restic"
  for b in "${old[@]}"; do
    # a copy next to it plus mv: same filesystem, so the swap is atomic and a running prune keeps the old file
    nb=""
    if nb="$(mktemp "$(dirname "$b")/.restic-new.XXXXXX")" && cp -f "$newbin" "$nb" \
       && chown root:root "$nb" && chmod 0755 "$nb" && mv -fT "$nb" "$b"; then
      out="$out $b"
      pkg="$(dpkg -S "$b" 2>/dev/null | head -n1 | cut -d: -f1 || true)"
      if [ -n "$pkg" ] && apt-mark hold "$pkg" >/dev/null 2>&1; then
        held=" (package $pkg is on hold now, apt will not bring the old version back)"
      fi
    else
      [ -n "$nb" ] && rm -f "$nb"; echo "could not replace $b" >&2
    fi
  done
  rm -rf "$tmp"
  [ -n "$out" ] || return 2
  echo "restic updated to $RESTIC_TARGET_VER:$out$held"
}

# Root crontab lines that run one of our prune scripts are left over from the ansible role that
# used to provision clients: it scheduled each cleanup at the backup hour + 21. The helper owns
# the schedule now (/etc/cron.d/kervax-prune-<name>, 12 hours away from the backup), so such a
# line runs the same script a second time a day, at a time that ignores the client's backup.
# These lines are commented out, and so are lines starting a prune script that no longer exists
# (the client is gone, cron kept starting a missing file every night). Only a line whose whole
# command is the script, with nothing but output redirection after it; everything else in the
# crontab stays as it is. The previous crontab is kept in $CRONTAB_BAK_DIR.
CRONTAB_BAK_DIR=/root
cmd_dedup_cron() {
  local cur new line cmd s n rest changed=0 bak
  cur="$(crontab -l -u root 2>/dev/null)" || { echo "root crontab: none"; return 0; }
  [ -n "$cur" ] || { echo "root crontab: empty"; return 0; }
  new=""
  while IFS= read -r line || [ -n "$line" ]; do
    s=""
    case "$line" in
      '#'*|''|'@'*) ;;
      *)
        cmd="$(printf '%s\n' "$line" | awk '{ $1 = $2 = $3 = $4 = $5 = ""; sub(/^ +/, ""); print }')"
        s="$(printf '%s\n' "$cmd" | grep -oE "^$PRUNE_DIR/restic-prune-[A-Za-z0-9._-]+\.sh" || true)"
        if [ -n "$s" ]; then
          rest="$(printf '%s' "${cmd#"$s"}" | sed -E 's#[[:space:]]*(2>&1|&>[^[:space:]]+|[12]?>>?[[:space:]]*[^[:space:]]+)##g')"
          [ -z "${rest//[[:space:]]/}" ] || s=""
        fi
        ;;
    esac
    if [ -n "$s" ]; then
      n="${s##*/restic-prune-}"; n="${n%.sh}"
      if [ ! -f "$s" ]; then
        line="# kervax-gone (no such script): $line"; changed=$((changed + 1))
      elif grep -qF "$s" "$(prune_cron "$n")" 2>/dev/null; then
        # the cron.d file owns the schedule now, also when it keeps the cleanup off
        if [ "$(prune_state "$n")" = off ]; then
          line="# kervax-prune-off, see $(prune_cron "$n"): $line"
        else
          line="# kervax-moved to $(prune_cron "$n"): $line"
        fi
        changed=$((changed + 1))
      fi
    fi
    new="$new$line"$'\n'
  done <<<"$cur"
  if [ "$changed" -eq 0 ]; then echo "root crontab: no duplicate prune lines"; return 0; fi
  bak="$CRONTAB_BAK_DIR/crontab.kervax-bak-$(date +%Y%m%d-%H%M%S)"
  printf '%s\n' "$cur" > "$bak" && chmod 0600 "$bak" || { echo "could not save $bak, crontab left as is" >&2; return 2; }
  if ! printf '%s' "$new" | crontab -u root -; then
    echo "could not install the new crontab, the old one stays (copy in $bak)" >&2; return 2
  fi
  echo "root crontab: $changed prune line(s) commented out, the previous crontab is in $bak"
}

# An upgraded helper can still read a group cache written by the previous prune script.
require_exact_groups() {
  python3 -c '
import json, sys, time
try:
    with open(sys.argv[1]) as cache:
        data = json.load(cache)
    if data.get("exact_tags") is True and 0 <= time.time() - data["ts"] <= 3 * 86400:
        sys.exit(0)
except (OSError, AttributeError, KeyError, TypeError, ValueError):
    pass
sys.exit("snapshot group cache is missing or outdated; wait for the next scheduled cleanup")
' "$GROUPS_DIR/$1.json"
}

# Select one host and exact tag set. Applying a dry run requires the same snapshot IDs.
cmd_forget_group() {
  local repo="${1:-}" host="${2:-}" group="${4:-}" expected="${6:-}" env bin
  valid_name "$repo" || { echo "bad repository name" >&2; return 2; }
  valid_name "$host" || { echo "bad host name" >&2; return 2; }
  if [[ "${3:-}" != "--group" || ! "$group" =~ ^[0-9a-f]{64}$ ]] ||
     { [ "$#" -ne 4 ] && [[ "$#" -ne 6 || "$5" != "--apply" || ! "$expected" =~ ^[0-9a-f]{64}$ ]]; }; then
    echo "usage: $0 forget-group <repo> <host> --group <selector> [--apply <plan>]" >&2
    return 2
  fi
  env="$ENV_DIR/$repo.env"
  [ -f "$env" ] || { echo "no $env: the repository has no prune script of its own, nothing to take the password from" >&2; return 2; }
  command -v python3 >/dev/null 2>&1 || { echo "python3 is needed" >&2; return 2; }
  bin="$(sed -n 's/^BIN=//p' "$PRUNE_DIR/restic-prune-$repo.sh" 2>/dev/null | head -n1 || true)"
  [ -x "$bin" ] || bin="$RESTIC_BIN"
  (
    set -a; . "$env"; set +a
    snaps="$("$bin" snapshots --json)" || { echo "restic snapshots failed" >&2; exit 2; }
    info="$(printf '%s' "$snaps" | python3 -c '
import hashlib, json, re, sys
from datetime import datetime

repo, host, group = sys.argv[1:]
def unix(t):
    t = re.sub(r"\.\d+", "", t or "").replace("Z", "+00:00")
    try:
        return int(datetime.fromisoformat(t).timestamp())
    except ValueError:
        return 0
snaps = json.load(sys.stdin) or []
rows = []
newest = 0
selected_tags = "[]"
for snap in snaps:
    ts = unix(snap.get("time"))
    if not ts:
        sys.exit("invalid snapshot timestamp")
    newest = max(newest, ts)
    if snap.get("hostname") != host:
        continue
    tags = json.dumps(sorted(snap.get("tags") or []), separators=(",", ":"))
    if hashlib.sha256(tags.encode()).hexdigest() != group:
        continue
    ident = snap.get("id") or ""
    if not re.fullmatch(r"[0-9a-f]{64}", ident):
        sys.exit("invalid snapshot metadata")
    selected_tags = tags
    rows.append((ts, ident))
rows.sort()
plan_data = [repo, host, group, sorted(ident for _, ident in rows)]
plan = hashlib.sha256(json.dumps(plan_data, separators=(",", ":")).encode()).hexdigest()
print(len(rows), rows[0][0] if rows else 0, rows[-1][0] if rows else 0, newest, plan)
print(selected_tags)
for t, i in rows:
    print(i)
' "$repo" "$host" "$group")" || { echo "could not read the snapshot list" >&2; exit 2; }
    read -r n first last newest plan <<<"${info%%$'\n'*}"
    if [ "${n:-0}" -eq 0 ]; then
      echo "no snapshots of the selected group in $repo"
      [ -z "$expected" ]
      exit $?
    fi
    if [ "$last" -ge "$newest" ] || [ $(( $(date +%s) - last )) -lt $(( 7 * 86400 )) ]; then
      echo "the group is active or is the newest in $repo, nothing removed" >&2
      exit 2
    fi
    require_exact_groups "$repo" || exit 2
    mapfile -t details <<<"${info#*$'\n'}"
    echo "group $host with tags ${details[0]} in $repo: $n snapshots, $(date -d "@$first" +%F) .. $(date -d "@$last" +%F)"
    if [ -z "$expected" ]; then
      echo "dry run, nothing removed. To remove:"
      printf 'sudo %q forget-group %q %q --group %q --apply %q\n' "$0" "$repo" "$host" "$group" "$plan"
      exit 0
    fi
    [ "$expected" = "$plan" ] || { echo "snapshot list changed, run the dry run again" >&2; exit 2; }
    ids=("${details[@]:1}")
    [ "${#ids[@]}" -eq "$n" ] || exit 2
    rl=()
    if "$bin" forget --help 2>/dev/null | grep -q -- "--retry-lock"; then rl=(--retry-lock 20m); fi
    "$bin" forget ${rl[@]+"${rl[@]}"} "${ids[@]}" || { echo "restic forget failed" >&2; exit 2; }
    rm -f "$GROUPS_DIR/$repo.json"  # the next prune writes it anew
    echo "removed $n snapshots of $host from $repo; the space comes back with the next nightly prune"
  )
}

# Merge the old host into a destination group with the same tags. Legacy calls without a
# selector still work when the source has exactly one tag set.
cmd_merge_group() {
  local repo="${1:-}" host="${2:-}" to="${3:-}" group="" apply="" env bin
  valid_name "$repo" || { echo "bad repository name" >&2; return 2; }
  valid_name "$host" || { echo "bad old host name" >&2; return 2; }
  valid_name "$to" || { echo "bad new host name" >&2; return 2; }
  [ "$host" != "$to" ] || { echo "the old and the new host are the same" >&2; return 2; }
  shift 3
  if [ "${1:-}" = "--group" ]; then
    group="${2:-}"
    [[ "$group" =~ ^[0-9a-f]{64}$ ]] || { echo "bad group selector" >&2; return 2; }
    shift 2
  fi
  if [ "$#" -ne 0 ]; then
    [ "$#" -eq 1 ] && [ "$1" = "--apply" ] || { echo "expected --apply" >&2; return 2; }
    apply="$1"
  fi
  env="$ENV_DIR/$repo.env"
  [ -f "$env" ] || { echo "no $env: the repository has no prune script of its own, nothing to take the password from" >&2; return 2; }
  command -v python3 >/dev/null 2>&1 || { echo "python3 is needed" >&2; return 2; }
  bin="$(sed -n 's/^BIN=//p' "$PRUNE_DIR/restic-prune-$repo.sh" 2>/dev/null | head -n1 || true)"
  [ -x "$bin" ] || bin="$RESTIC_BIN"
  (
    set -a; . "$env"; set +a
    rw="$("$bin" rewrite --help 2>&1 || true)"
    case "$rw" in
      *--new-host*) ;;
      *) echo "this restic cannot rename snapshots (rewrite --new-host is in 0.17+), run: $0 restic-update" >&2; exit 2 ;;
    esac
    snaps="$("$bin" snapshots --json)" || { echo "restic snapshots failed" >&2; exit 2; }
    info="$(printf '%s' "$snaps" | python3 -c '
import hashlib, json, re, sys
from datetime import datetime

host, to, group = sys.argv[1:]
def unix(t):
    return int(datetime.fromisoformat(re.sub(r"\.\d+", "", t).replace("Z", "+00:00")).timestamp())
def tags(snap):
    return tuple(sorted(snap.get("tags") or []))

snaps = json.load(sys.stdin) or []
old = [snap for snap in snaps if snap.get("hostname") == host]
if not old:
    print(0)
    sys.exit(0)
tag_sets = {tags(snap) for snap in old}
if len(tag_sets) != 1:
    sys.exit("the old host has multiple tag groups, nothing changed")
tag_set, = tag_sets
if group:
    selector = hashlib.sha256(json.dumps(tag_set, separators=(",", ":")).encode()).hexdigest()
    if selector != group:
        sys.exit("the old host tag group changed, nothing changed")
new = [snap for snap in snaps if snap.get("hostname") == to and tags(snap) == tag_set]
if not new:
    sys.exit("the new host has no snapshots with the same tags: nothing to merge into")
rows = sorted((unix(snap["time"]), snap["id"]) for snap in old)
if any(not re.fullmatch(r"[0-9a-f]{64}", ident) for _, ident in rows):
    sys.exit("invalid snapshot ID")
new_times = sorted(unix(snap["time"]) for snap in new)
print(len(rows), rows[0][0], rows[-1][0], len(new_times), new_times[0], new_times[-1])
for _, ident in rows:
    print(ident)
' "$host" "$to" "$group")" || exit 2
    read -r n first last n2 first2 last2 <<<"${info%%$'\n'*}"
    if [ "$n" -eq 0 ]; then echo "no snapshots of host $host in $repo"; exit 0; fi
    if [ $(( $(date +%s) - last )) -lt $(( 7 * 86400 )) ]; then
      echo "host $host backed up into $repo recently: the group is alive, nothing changed" >&2
      exit 2
    fi
    require_exact_groups "$repo" || exit 2
    echo "group $host in $repo: $n snapshots, $(date -d "@$first" +%F) .. $(date -d "@$last" +%F)"
    echo "joins $to: $n2 snapshots, $(date -d "@$first2" +%F) .. $(date -d "@$last2" +%F)"
    if [ "$apply" != "--apply" ]; then
      echo "dry run, nothing changed"
      exit 0
    fi
    mapfile -t ids <<<"${info#*$'\n'}"
    [ "${#ids[@]}" -eq "$n" ] || exit 2
    rl=()
    case "$rw" in *--retry-lock*) rl=(--retry-lock 20m) ;; esac
    "$bin" rewrite ${rl[@]+"${rl[@]}"} --new-host "$to" --forget "${ids[@]}" || { echo "restic rewrite failed" >&2; exit 2; }
    # the renamed snapshots have new ids and old dates: ours, not a client's (see snap_suspects)
    if [ -s "$SNAP_SEEN_DIR/$repo.snaps" ]; then
      python3 -c '
import json, sys
before, after = (json.load(open(path)) or [] for path in sys.argv[2:])
known = {snap["id"] for snap in before}
renamed = {i for snap in before if snap.get("hostname") == sys.argv[1] for i in (snap["id"], snap.get("original")) if i}
for snap in after:
    if snap["id"] not in known and snap.get("original") in renamed:
        print(snap["id"])
' "$host" <(printf '%s' "$snaps") <("$bin" snapshots --json 2>/dev/null) >> "$SNAP_SEEN_DIR/$repo.snaps" || true
    fi
    rm -f "$GROUPS_DIR/$repo.json"  # the next prune writes it anew
    echo "the $n snapshots of $host now belong to $to: the nightly cleanup applies the policy to them and gives the space back"
  )
}

# The answer goes into a 0750 directory the agent cannot write to, through a fresh mktemp name;
# answers nobody picked up are removed after 10 minutes (the agent cannot delete them any more).
res_write() {  # $1 id, $2 ok, $3 output
  local tmp
  tmp="$(mktemp "$RES_DIR/.res.XXXXXX")" || return 1
  printf 'ok=%s\noutput=%s\n' "$2" "$3" > "$tmp" && chmod 0644 "$tmp" && mv -fT "$tmp" "$RES_DIR/$1.res" || rm -f "$tmp"
}

with_storage() (
  local fd
  exec {fd}> "$STATE_DIR/bsrv-deploy.lock" && flock -sn "$fd" || { echo "backup server deployment is already running" >&2; return 2; }
  if [ -d "$MOVE_DIR" ] && [ ! -f "$MOVE_DIR/rolled-back" ]; then
    echo "backup storage move is in progress; retry the move before changing repositories" >&2; return 2
  fi
  load_storage && "$@"
)

cmd_process_spool() {
  local req id action name hpass repopass client_ip kl kd kw km san_ip san_dns port out ok k v line pubkey storage_mount
  local -a repos
  find "$RES_DIR" -maxdepth 1 -type f -name '*.res' -mmin +10 -delete 2>/dev/null || true
  # by command number; the glob then takes what is named otherwise, and what is done is gone by then
  for req in $(ls "$REQ_DIR" | sort -t- -k1,1n -k2,2n | sed -n "s|^[0-9][0-9]*-[0-9][0-9]*\.req\$|$REQ_DIR/&|p") "$REQ_DIR"/*.req; do
    [ -e "$req" ] || [ -L "$req" ] || continue
    id="$(basename "$req" .req)"
    # the agent names requests <command id>-<nanoseconds>; a symlink or anything else is not a request
    if [ -L "$req" ] || [ ! -f "$req" ] || [[ ! "$id" =~ ^[0-9A-Za-z_-]{1,64}$ ]]; then rm -f "$req"; continue; fi
    action=""; name=""; hpass=""; repopass=""; client_ip=""; kl=3; kd=7; kw=4; km=6; san_ip=""; san_dns=""; port="$REST_PORT"
    pubkey=""; storage_mount=""; repos=()
    # read the whole line and split on the first '=' (this keeps a trailing '=' inside values)
    while IFS= read -r line; do
      k="${line%%=*}"; v="${line#*=}"
      case "$k" in
        action) action="$v";; name) name="$v";; hpass) hpass="$v";; repopass) repopass="$v";;
        client_ip) client_ip="$v";; keep_last) kl="$v";; keep_daily) kd="$v";;
        keep_weekly) kw="$v";; keep_monthly) km="$v";; san_ip) san_ip="$v";; san_dns) san_dns="$v";;
        port) port="$v";; storage_mount) storage_mount="$v";;
        pubkey) pubkey="$v";; repo) repos+=("$v");;
      esac
    done < <(head -c 65536 "$req")
    # secrets do not linger on disk; and the path unit and a run by hand both go through the spool:
    # whoever removed the request carries it out
    rm "$req" 2>/dev/null || continue
    out=""; ok=false
    case "$action" in
      deploy_server)    if out="$(cmd_deploy_server "$port" "$storage_mount" 2>&1)"; then ok=true; fi ;;
      update_image)     if out="$(with_storage cmd_update_image 2>&1)"; then ok=true; fi ;;
      provision_client) if out="$(with_storage cmd_provision_client "$name" "$hpass" "$repopass" "$client_ip" "$kl" "$kd" "$kw" "$km" 2>&1)"; then ok=true; fi ;;
      provision_new)    if out="$(with_storage cmd_provision_client "$name" "$hpass" "$repopass" "$client_ip" "$kl" "$kd" "$kw" "$km" new 2>&1)"; then ok=true; fi ;;
      deploy_tls_front) if out="$(with_storage cmd_deploy_tls_front "$san_ip" "$san_dns" 2>&1)"; then ok=true; fi ;;
      get_cert)         if out="$(cmd_get_cert 2>&1)"; then ok=true; fi ;;
      allow_tls)        if out="$(cmd_allow_tls "$client_ip" 2>&1)"; then ok=true; fi ;;
      get_client_creds) if out="$(cmd_get_client_creds "$name" 2>&1)"; then ok=true; fi ;;
      mirror_allow)     if out="$(with_storage cmd_mirror_allow "$name" "$client_ip" "$pubkey" ${repos[@]+"${repos[@]}"} 2>&1)"; then ok=true; fi ;;
      *) out="unknown action" ;;
    esac
    res_write "$id" "$ok" "$(printf '%s' "$out" | tr '\n' '\r')" || true
  done
}

STATE_DIR=/var/lib/kervax
case "${1:-}" in
  stats)            cmd_stats ;;
  storage-dir)      load_storage && printf '%s\n' "$DATA" ;;
  regen-prune)      with_storage prune_locked cmd_regen_prune ;;
  adopt-legacy)     shift; with_storage prune_locked cmd_adopt_legacy "$@" ;;
  refresh)          refresh_stats ;;
  deploy-server)    shift; cmd_deploy_server "$@" ;;
  update-image)     with_storage cmd_update_image ;;
  restic-update)    cmd_restic_update ;;
  prune-preview)    shift; with_storage cmd_prune_preview "$@" ;;
  forget-group)     shift; with_storage cmd_forget_group "$@" ;;
  merge-group)      shift; with_storage cmd_merge_group "$@" ;;
  dedup-cron)       prune_locked cmd_dedup_cron ;;
  prune-suspects)   shift; with_storage cmd_prune_snaps suspects "$@" ;;
  prune-accept)     shift; with_storage cmd_prune_snaps accept "$@" ;;
  prune-off)        shift; with_storage prune_locked cmd_prune_switch off "$@" ;;
  prune-on)         shift; with_storage prune_locked cmd_prune_switch on "$@" ;;
  provision-client) shift; with_storage cmd_provision_client "$@" ;;
  deploy-tls-front) shift; with_storage cmd_deploy_tls_front "$@" ;;
  get-cert)         cmd_get_cert ;;
  allow-tls)        shift; cmd_allow_tls "$@" ;;
  get-client-creds) shift; cmd_get_client_creds "$@" ;;
  mirror-allow)     shift; with_storage cmd_mirror_allow "$@" ;;
  ensure-mirror-python) ensure_mirror_python ;;  # installer preflight for existing keys
  process-spool)    cmd_process_spool ;;
  *) echo "usage: $0 {stats|storage-dir|regen-prune|adopt-legacy [--apply] [name...]|deploy-server [port] [storage-mount]|update-image|restic-update|prune-preview <repo>|forget-group <repo> <host> --group <selector> [--apply <plan>]|merge-group <repo> <old-host> <new-host> [--group <selector>] [--apply]|dedup-cron|prune-suspects <repo>|prune-accept <repo>|prune-off <repo>|prune-on <repo>|provision-client <name> <hpass> <repopass> <ip> [kl kd kw km]|deploy-tls-front <ip> [dns]|get-cert|allow-tls <ip>|get-client-creds <name>|mirror-allow <mirror> <ip> <pubkey> [repo...]|process-spool}" >&2; exit 2 ;;
esac
HELPER_EOF
# Existing mirror keys must keep working through upgrades. Without keys, install
# Python only when the first mirror is authorized.
if [ -s /var/lib/kervax-mread/.ssh/authorized_keys ]; then
  bash "$HELPER.new" ensure-mirror-python
fi
chmod 0755 "$HELPER.new" && mv -f "$HELPER.new" "$HELPER"
chmod 0755 "$HELPER"; chown root:root "$HELPER"

# What a mirror server may read here (0.38): the forced command of kervax-mread, run as root through
# sudo. Harmless by itself: without mirror-allow there is no user, no key and no sudoers rule.
cat > /lib65/kervax/kervax-mirror-serve.new <<'SERVE_EOF'
#!/usr/bin/python3 -I
# Forced SSH command for kervax-mread. Reads allowed restic files and records the last read.
import contextlib
import errno
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import syslog
import tarfile

ALLOW_D = Path("/etc/kervax/mirror-allow")
SERVED_D = Path("/var/lib/kervax/mirror-served")
STORAGE_HELPER = "/lib65/kervax/kervax-backupserver-helper"
NAME = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
HEX = r"[0-9a-f]"
HASH = HEX + "{64}"
PREFIX = HEX + "{2}"
REL = re.compile(rf"config|(?:keys|snapshots|index)/{HASH}|data/{PREFIX}/{HASH}")
ABSENT = (errno.ENOENT, errno.ENOTDIR, errno.ELOOP)
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def deny(message):
    syslog.syslog(syslog.LOG_WARNING, f"refused: {message}")
    print(f"refused: {message}", file=sys.stderr)
    sys.exit(2)


@contextlib.contextmanager
def directory(name, parent=None, flags=DIR_FLAGS):
    fd = os.open(name, flags, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def regular(info):
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def files_at(fd, prefix, pattern):
    with os.scandir(fd) as entries:
        for entry in entries:
            if re.fullmatch(pattern, entry.name):
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if regular(info):
                    yield prefix + entry.name, info


def list_files(root):
    yield from files_at(root, "", "config")
    for name in ("keys", "snapshots", "index", "data"):
        try:
            with directory(name, root) as fd:
                if name != "data":
                    yield from files_at(fd, name + "/", HASH)
                    continue
                for prefix in os.listdir(fd):
                    if re.fullmatch(PREFIX, prefix):
                        try:
                            with directory(prefix, fd) as pack_dir:
                                yield from files_at(pack_dir, f"data/{prefix}/", HASH)
                        except OSError as exc:
                            if exc.errno not in ABSENT:
                                raise
        except OSError as exc:
            if exc.errno not in ABSENT:
                raise


def send_files(root):
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|", copybufsize=1024 * 1024) as archive:
        for _ in range(100000):
            line = sys.stdin.buffer.readline(256)
            if not line:
                return
            name = line.decode("ascii", errors="replace").rstrip("\n")
            if not REL.fullmatch(name):
                deny("invalid repository file name")
            with contextlib.ExitStack() as stack:
                fd = root
                *parts, filename = name.split("/")
                for part in parts:
                    fd = stack.enter_context(directory(part, fd))
                # Open the inode without invoking any device/FIFO operations, then pin it
                # across fstat and the read even if the source replaces the path in between.
                path_fd = os.open(filename, os.O_PATH | os.O_NOFOLLOW, dir_fd=fd)
                stack.callback(os.close, path_fd)
                info = os.fstat(path_fd)
                if not regular(info):
                    deny("repository file is not regular")
                member = tarfile.TarInfo(name)
                member.size = info.st_size
                member.mtime = int(info.st_mtime)
                member.mode = 0o600
                with open(f"/proc/self/fd/{path_fd}", "rb") as file:
                    archive.addfile(member, file)
        if sys.stdin.buffer.read(1):
            deny("too many repository files requested")


mirror = sys.argv[1] if len(sys.argv) > 1 else ""
if not re.fullmatch(NAME, mirror):
    deny("bad mirror name")
command = re.fullmatch(rf"(list|get) ({NAME})", os.environ.get("SSH_ORIGINAL_COMMAND", ""))
if not command:
    deny("unknown request")
operation, repo = command.groups()
try:
    allowed = (ALLOW_D / mirror).read_text(encoding="ascii").splitlines()
except (OSError, UnicodeError):
    allowed = []
if repo not in allowed:
    deny(f"{repo} is not allowed")
try:
    storage = subprocess.check_output([STORAGE_HELPER, "storage-dir"], universal_newlines=True).strip()
    with directory(storage, flags=os.O_RDONLY | os.O_DIRECTORY) as storage_fd, contextlib.ExitStack() as stack:
        try:
            root = stack.enter_context(directory(repo, storage_fd))
        except OSError as exc:
            if exc.errno in ABSENT:
                deny(f"no repository {repo}")
            raise
        if operation == "list":
            count = 0
            for name, info in list_files(root):
                print(f"{name} {info.st_size} {max(0, int(info.st_mtime))}")
                count += 1
            print(f"end {count}", flush=True)
        else:
            send_files(root)
except (OSError, subprocess.CalledProcessError):
    deny("cannot read the repository")
try:
    SERVED_D.mkdir(exist_ok=True)
    (SERVED_D / f"{mirror}--{repo}").touch()
except OSError:
    pass
SERVE_EOF
chmod 0755 /lib65/kervax/kervax-mirror-serve.new && chown root:root /lib65/kervax/kervax-mirror-serve.new \
  && mv -f /lib65/kervax/kervax-mirror-serve.new /lib65/kervax/kervax-mirror-serve

# MIGRATION (0.16): repair prune-env files already created by the panel without `set -a`.
# Reinstalling the helper does not regenerate the envs by itself (only re-provisioning a client
# does), and without the export restic inside the prune script does not see the repository, so
# the cleanup silently does nothing. Ansible-managed envs (they carry their own header) are left
# alone - they have `set -a` anyway.
for _f in /app/rest-server/system/envs/*.env; do
  [ -f "$_f" ] || continue
  grep -q '^# generated by kervax' "$_f" || continue
  grep -q '^set -a' "$_f" && continue
  if awk 'NR==1{print; print "set -a"; next} {print} END{print "set +a"}' "$_f" > "$_f.kvtmp" \
     && [ "$(wc -l < "$_f.kvtmp")" -eq $(( $(awk 'END{print NR}' "$_f") + 2 )) ]; then
    chmod 0600 "$_f.kvtmp"; chown root:root "$_f.kvtmp"; mv -f "$_f.kvtmp" "$_f"
    echo "backupserver-setup: repaired prune-env $_f (it was not exported)"
  else
    rm -f "$_f.kvtmp"
  fi
done

# The server's own restic (prune, forget, check) up to the version baked into the helper. A
# failed download changes nothing: the old restic keeps working and the panel shows it is old.
if _out="$("$HELPER" restic-update 2>&1)"; then
  printf '%s\n' "$_out" | sed 's/^/backupserver-setup: /'
else
  printf '%s\n' "$_out" | sed 's/^/backupserver-setup: restic not updated: /' >&2
fi

# one immediate run (so the file appears) plus a cron entry every minute (stats are cheap)
"$HELPER" refresh
put "$CRON" <<CRON_EOF
* * * * * root $HELPER refresh
CRON_EOF

# path unit: as soon as the agent drops a request into the spool, root executes it immediately
put /etc/systemd/system/kervax-bsrv-req.service <<UNIT_EOF
[Unit]
Description=Kervax backup-server request processor
[Service]
Type=oneshot
ExecStart=$HELPER process-spool
UNIT_EOF
put /etc/systemd/system/kervax-bsrv-req.path <<UNIT_EOF
[Unit]
Description=Kervax backup-server request spool watch
[Path]
DirectoryNotEmpty=$REQ_DIR
Unit=kervax-bsrv-req.service
[Install]
WantedBy=multi-user.target
UNIT_EOF
systemctl daemon-reload
systemctl enable --now kervax-bsrv-req.path >/dev/null
systemctl is-active --quiet kervax-bsrv-req.path

# The scripts of already provisioned clients are copies of the previous template: they are
# refreshed right away, otherwise fixes (rotation metrics, --group-by) would reach new clients
# only. Each keeps its state: a cleanup turned off stays off (0.34), and the output names them.
regen="$("$HELPER" regen-prune 2>/dev/null || true)"
[ -z "$regen" ] || printf '%s\n' "$regen" | sed 's/^/backupserver-setup: /'
# the stats above still call a script broken that has just been written anew
case "$regen" in *"written anew"*) "$HELPER" refresh || true ;; esac
# ...and the cleanups the ansible role scheduled in root's crontab are not run a second time
"$HELPER" dedup-cron 2>&1 | sed 's/^/backupserver-setup: /' || true

echo "$KERVAX_SETUP_VERSION" > /var/lib/kervax/versions/backupserver-setup.ver
chmod 0644 /var/lib/kervax/versions/backupserver-setup.ver  # the unprivileged agent reads it
if systemctl cat kervax-agent >/dev/null 2>&1; then
  systemctl try-restart kervax-agent
fi

echo "backupserver-setup: done -> $HELPER; statistics in $STATS (cron every minute), provisioning through the spool $REQ_DIR."
echo "backupserver-setup: current statistics:"
head -c 500 "$STATS" 2>/dev/null; echo
