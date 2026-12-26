#!/usr/bin/env bash
# Scenario test of backupserver-setup.sh (helper 0.49): a disk that filled up takes neither the
# cleanup of the repositories nor their retention, passwords and logins with it. Runs the real helper
# in a scratch directory, as root, with fake htpasswd, curl, restic, docker and crontab; "full" is a
# limit of 0 on the size of a written file. Usage: bsrv_full_disk.sh <repo root>. Prints PASS or the failures.
set -uo pipefail
ROOT="${1:?repo root}"
T="$(mktemp -d /tmp/kv-full.XXXXXX)" || exit 1
[ -d "$T" ] || exit 1
trap 'rm -rf "${T:?}"' EXIT
mkdir -p "$T/bin" "$T/cron.d" "$T/app/rest-server/data" "$T/app/rest-server/system/scripts" \
  "$T/app/rest-server/system/envs" "$T/var/bsrv-req" "$T/var/bsrv-res" "$T/ne"
: > "$T/etc-crontab"
cat > "$T/bin/htpasswd" <<'FAKE'
#!/usr/bin/env bash
# htpasswd -iB -C 10 <file> <name>: rewrites the file in place, as the real one does
f="$4" n="$5"; read -r p
# (a new name goes right to its end, also when the last line has no newline)
l="$n:hash-of-$p"
if grep -q "^$n:" "$f"; then new="$(awk -F: -v n="$n" -v l="$l" '$1 == n { print l; next } { print }' "$f")"; printf '%s\n' "$new" > "$f"
else printf '%s\n' "$l" >> "$f"; fi
FAKE
cat > "$T/bin/curl" <<FAKE
#!/usr/bin/env bash
if [ -e "$T/refuses" ]; then printf 401; else printf 200; fi
FAKE
cat > "$T/bin/restic" <<'FAKE'
#!/usr/bin/env bash
case "$*" in version*) echo "restic 0.20.0 compiled with go1.24 on linux/amd64" ;; *--json*) echo "[]" ;; esac
exit 0
FAKE
printf '#!/usr/bin/env bash\nexit 1\n' > "$T/bin/crontab"
for x in docker ufw sleep; do printf '#!/usr/bin/env bash\nexit 0\n' > "$T/bin/$x"; done
chmod 0755 "$T/bin/"*
ln -s "$(command -v python3)" "$T/bin/python3"
export PATH="$T/bin:/usr/sbin:/usr/bin:/sbin:/bin"

sed -n '/^cat > "\$HELPER.new" <<.HELPER_EOF.$/,/^HELPER_EOF$/p' "$ROOT/agent/backupserver-setup.sh" | sed '1d;$d' \
  | sed -e "s#/app/rest-server#$T/app/rest-server#g" -e "s#/var/lib/kervax#$T/var#g" \
        -e "s#/var/lib/node_exporter/textfile_collector#$T/ne#g" -e "s#/etc/systemd-rest.conf#$T/systemd-rest.conf#g" \
        -e "s#/etc/cron.d#$T/cron.d#g" -e "s#/var/spool/cron/crontabs/root#$T/crontab#g" \
        -e "s#/etc/crontab#$T/etc-crontab#g" > "$T/helper"
chmod 0755 "$T/helper"
H="$T/helper"
D="$T/app/rest-server/data"
S="$T/app/rest-server/system/scripts"
fail=0
check() { if eval "$2"; then :; else echo "FAIL: $1"; fail=1; fi; }
full() { bash -c 'trap "" XFSZ; ulimit -f 0; exec "$@"' _ "$@"; }
ps() { printf '%s/restic-prune-%s.sh' "$S" "$1"; }
keep() { sed -n 's/^KEEP=//p' "$(ps "$1")"; }
sums() { (cd "$T" && find cron.d app/rest-server/system app/rest-server/data/.htpasswd -type f ! -name '*.bak-*' -exec cksum {} + | sort -k3); }
prov() { "$H" provision-client "$1" "$2" fake-repo-word 203.0.113.5 "${3:-3}" "${4:-7}" "${5:-4}" "${6:-6}" 2>&1; }

: > "$D/.htpasswd"
for n in repo-a repo-b repo-c repo-d repo-e repo-f repo-g; do
  out="$(prov "$n" "fake-http-$n" 2 5 3 8)" || check "set up $n: $out" false
  mkdir -p "$D/$n/snapshots"; : > "$D/$n/config"
done
"$H" prune-off repo-b >/dev/null 2>&1
K='(--keep-last 2 --keep-daily 5 --keep-weekly 3 --keep-monthly 8)'
check "the scripts are there" '[ "$(keep repo-a)" = "$K" ]'

# 1) an update, a command and a new password on a full disk change nothing
sums > "$T/before"
out="$(full "$H" regen-prune 2>&1)"
check "regen-prune names what it could not write: $out" '[[ "$out" == *"could not be written: repo-a repo-b repo-c"* ]]'
check "a copy that did not fit is not left" '[ -z "$(find "$S" -name "*.bak-*" -size 0)" ]'
check "prune-off says it is not off" '! full "$H" prune-off repo-a >/dev/null 2>&1'
check "a client on a full disk is an error" '! out="$(full "$H" provision-client repo-a fake-http-new1 fake-repo-word 203.0.113.5 3 7 4 6 2>&1)" && [[ "$out" != *"OK "* ]]'
sums > "$T/after"
check "everything is as it was: $(diff "$T/before" "$T/after")" 'cmp -s "$T/before" "$T/after"'
check "the logins of all the clients are there" '[ "$(wc -l < "$D/.htpasswd")" = 7 ]'

# 2) what 0.48 left behind. a: empty; b: empty, its cleanup off; c: written anew with zeros after that;
# d: the zeros are of the owner; e: cut after the retention, which had been changed since the copy;
# f: empty with no copy at all; g: the only copy is cut too
rm -f "$S"/*.bak-*   # a file system with clones makes whole copies in spite of the limit
for n in repo-a repo-b repo-c repo-d repo-e; do cp "$(ps $n)" "$(ps $n).bak-20260101-000000"; done
: > "$(ps repo-a)"; : > "$(ps repo-b)"
: > "$(ps repo-c).bak-20260102-000000"
for n in repo-c repo-d; do sed -i 's/^KEEP=.*/KEEP=(--keep-last 0 --keep-daily 0 --keep-weekly 0 --keep-monthly 0)/' "$(ps $n)"; done
cp "$(ps repo-c)" "$(ps repo-c).bak-20260103-000000"
sed -i 's/--keep-daily 5/--keep-daily 30/' "$(ps repo-e)"; truncate -s 4096 "$(ps repo-e)"
head -c 300 "$(ps repo-g)" > "$(ps repo-g).bak-20260101-000000"
: > "$(ps repo-f)"; : > "$(ps repo-g)"
"$H" refresh >/dev/null 2>&1
broken() { python3 -c 'import json,sys; print(" ".join(sorted(k for k, v in json.load(open(sys.argv[1]))["repos"].items() if v.get("prune_broken"))))' "$T/var/report.d/backup-server.json"; }
check "the stats name every broken one: $(broken)" '[ "$(broken)" = "repo-a repo-b repo-c repo-e repo-f repo-g" ]'
out="$("$H" prune-on repo-f 2>&1)"; rc=$?
check "prune-on does not promise a cleanup by an empty script: $out" '[ "$rc" -ne 0 ]'
out="$("$H" regen-prune 2>&1)"
for n in repo-a repo-b repo-c; do check "$n has its retention back: $(keep $n)" '[ "$(keep $n)" = "$K" ] && grep -q "^snap_suspects()" "$(ps $n)"'; done
check "it says where the retention is from: $out" '[[ "$out" == *"repo-a: "*"restic-prune-repo-a.sh.bak-20260101-000000: last 2, daily 5, weekly 3, monthly 8"* ]]'
check "a cleanup that was off stays off" 'grep -q "^# kervax-prune-off" "$T/cron.d/kervax-prune-repo-b" && ! grep -q "^[0-9]" "$T/cron.d/kervax-prune-repo-b"'
check "zeros of the owner stay" '[[ "$(keep repo-d)" == *"--keep-daily 0 "* ]]'
check "the retention left in a cut script wins over an older copy" '[[ "$(keep repo-e)" == *"--keep-daily 30 "* ]] && tail -n 1 "$(ps repo-e)" | grep -q MTMP'
check "without a whole copy nothing is guessed: $out" '[ ! -s "$(ps repo-f)" ] && [ ! -s "$(ps repo-g)" ] && [[ "$out" == *"no whole copy left"*": repo-f repo-g "* ]]'
"$H" refresh >/dev/null 2>&1
check "the stats name the rest: $(broken)" '[ "$(broken)" = "repo-f repo-g" ]'
echo "KEEP=(--keep-last 1 --keep-daily 9 --keep-weekly 2 --keep-monthly 3)" > "$(ps repo-f)"
echo "KEEP=(--keep-last 0 --keep-daily 0 --keep-weekly 0 --keep-monthly 0)" > "$(ps repo-g)"
"$H" regen-prune >/dev/null 2>&1; "$H" refresh >/dev/null 2>&1
check "so are zeros: $(broken)" '[[ "$(keep repo-g)" == *"--keep-daily 0 "* ]] && [ -z "$(broken)" ]'
check "the retention written by hand is taken" '[[ "$(keep repo-f)" == *"--keep-daily 9 "* ]] && grep -q "^snap_suspects()" "$(ps repo-f)"'
out="$(prov repo-g fake-http-repo-g 4 6 5 7)"
check "set up again, it gets the retention asked for: $out" '[[ "$out" == *"OK existing repo-g"* ]] && [ "$(keep repo-g)" = "(--keep-last 4 --keep-daily 6 --keep-weekly 5 --keep-monthly 7)" ]'

# 3) a client set up again: its login goes back when a later step fails
cp "$D/.htpasswd" "$T/logins"
: > "$T/refuses"; out="$(prov repo-a fake-http-other)"; rc=$?; rm -f "$T/refuses"
check "a refused login is an error: $out" '[ "$rc" -ne 0 ]'
check "the old login is back" 'cmp -s "$D/.htpasswd" "$T/logins"'
prov repo-a fake-http-other >/dev/null
check "and changes when all went well" 'grep -qx "repo-a:hash-of-fake-http-other" "$D/.htpasswd" && [ "$(grep -v "^repo-a:" "$D/.htpasswd")" = "$(grep -v "^repo-a:" "$T/logins")" ]'
check "no copies of the logins are left" '[ -z "$(find "$T/var" -name ".htpasswd*")" ]'
check "no half files are left" '[ -z "$(find "$T" -name ".kervax-new*")" ]'

[ "$fail" = 0 ] && echo PASS
exit "$fail"
# a file edited by hand, its last line without a newline: the new login must not be glued to it
printf 'gate:hash-of-gate' >> "$D/.htpasswd"
out="$(prov repo-m fake-http-repo-m)"
check "a new client after a line without a newline: $out" 'grep -qx "gate:hash-of-gate" "$D/.htpasswd" && grep -qx "repo-m:hash-of-fake-http-repo-m" "$D/.htpasswd"'
