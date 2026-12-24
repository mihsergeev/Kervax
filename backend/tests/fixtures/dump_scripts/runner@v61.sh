#!/usr/bin/env bash
set -euo pipefail
RESTIC=@T@/bin/restic
ENV_FILE=@T@/etc/backup.env
LOCKFILE=@T@/home/rk.lock
METRICS_DIR=@T@/metrics
METRICS_FILE=@T@/metrics/restic-backup.prom
HOST=node-a
INCLUDE_MODE="include"
EXCLUDES_STR=""
INCLUDES_STR=""/srv/a" "/srv/b""
mkdir -p "$(dirname "$LOCKFILE")" "$METRICS_DIR"
prev_val(){ local n="$1" d="$2" v=""; [ -f "$METRICS_FILE" ] && v="$(awk -v m="$n" 'index($0,m"{")==1{print $NF}' "$METRICS_FILE"|tail -n1)"; [ -n "$v" ]&&echo "$v"||echo "$d"; }
write_metrics(){ local s="$1" sk="$2" du="$3" ts tmp; ts="$(date +%s)"; tmp="${METRICS_FILE}.$$.tmp"
  { echo "restic_last_backup_success{host=\"${HOST}\"} ${s}"; echo "restic_last_backup_timestamp{host=\"${HOST}\"} ${ts}"
    echo "restic_last_backup_skipped{host=\"${HOST}\"} ${sk}"; echo "restic_last_backup_duration_seconds{host=\"${HOST}\"} ${du}"; } > "$tmp"; mv -f "$tmp" "$METRICS_FILE"; }
exec 9>"$LOCKFILE"
if ! flock -n 9; then
  ps="$(prev_val restic_last_backup_success 0)"; pt="$(prev_val restic_last_backup_timestamp "$(date +%s)")"; pd="$(prev_val restic_last_backup_duration_seconds 0)"
  tmp="${METRICS_FILE}.$$.tmp"
  { echo "restic_last_backup_success{host=\"${HOST}\"} ${ps}"; echo "restic_last_backup_timestamp{host=\"${HOST}\"} ${pt}"
    echo "restic_last_backup_skipped{host=\"${HOST}\"} 1"; echo "restic_last_backup_duration_seconds{host=\"${HOST}\"} ${pd}"; } > "$tmp"; mv -f "$tmp" "$METRICS_FILE"; exit 0
fi
source "$ENV_FILE"
$RESTIC unlock >/dev/null 2>&1 || true
if [ "$INCLUDE_MODE" = include ]; then
  [ -n "$INCLUDES_STR" ] || { echo "include mode without paths" >&2; exit 2; }
  BACKUP_CMD="$RESTIC backup ${INCLUDES_STR}"
else
  BACKUP_CMD="$RESTIC backup / --exclude-caches${EXCLUDES_STR:+ $EXCLUDES_STR}"
fi
# kervax-retry-lock: 1
# The server cleanup (prune) locks the repository exclusively: wait for it instead of failing
# (restic 0.16+; an older restic does not know the flag and runs as before).
KV_RETRY_LOCK=""
case "$(${BACKUP_CMD%% *} --help 2>/dev/null)" in *--retry-lock*) KV_RETRY_LOCK=" --retry-lock 2h" ;; esac
ts_start=$(date +%s); set +e
# kervax-net-retry: 1
# A network failure on the way to the backup server is retried: up to 3 attempts 5 minutes apart
# (exit 1 with a network error only; a wrong password, a missing repository or a lock end at once).
BK_TRIES=3
BK_PAUSE=300
BK_OUT="$(mktemp 2>/dev/null)" || BK_OUT=/dev/null
BK_TRY=1
while :; do
  echo "restic backup: attempt $BK_TRY of $BK_TRIES"
  eval "${BACKUP_CMD/ backup / backup$KV_RETRY_LOCK }" 2>&1 | tee "$BK_OUT"
  RC=${PIPESTATUS[0]}
  [ "$RC" -eq 1 ] && [ "$BK_TRY" -lt "$BK_TRIES" ] || break
  grep -aqiE 'timeout|timed out|connection reset|connection refused|broken pipe|unexpected EOF|no route to host|network is unreachable|TLS handshake|502 Bad Gateway|503 Service Unavailable|504 Gateway' "$BK_OUT" || break
  echo "restic backup: attempt $BK_TRY failed on the network (exit $RC), next one in $BK_PAUSE s"
  sleep "$BK_PAUSE"
  BK_TRY=$((BK_TRY + 1))
done
[ "$BK_OUT" = /dev/null ] || rm -f "$BK_OUT"
set -e; dur=$(( $(date +%s) - ts_start ))
if [ $RC -eq 0 ] || [ $RC -eq 3 ]; then write_metrics 1 0 "$dur"; else write_metrics 0 0 "$dur"; fi
# kervax-vanished-ok: 1
if [ "$RC" -eq 3 ] && [ -n "${INVOCATION_ID:-}" ]; then
  sleep 2  # journald writes asynchronously: the last error line may not be in yet
  ERRS=$(journalctl -q -o cat _SYSTEMD_INVOCATION_ID="$INVOCATION_ID" 2>/dev/null | grep -a "^error:" || true)
  if [ -n "$ERRS" ] && ! printf "%s\n" "$ERRS" | grep -a -v -q -i "no such file or directory"; then
    echo "kervax: restic exit 3 only because $(printf "%s\n" "$ERRS" | wc -l) file(s) vanished during the backup, treated as success"
    RC=0
  fi
fi
exit $RC
