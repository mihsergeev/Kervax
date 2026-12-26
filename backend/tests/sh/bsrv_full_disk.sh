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
for n in repo-a repo-b repo-c repo-d repo-e repo-f repo-g repo-h repo-i repo-j repo-k repo-l; do
  out="$(prov "$n" "fake-http-$n" 2 5 3 8)" || check "set up $n: $out" false
  mkdir -p "$D/$n/snapshots"; : > "$D/$n/config"
done
"$H" prune-off repo-b >/dev/null 2>&1; "$H" prune-off repo-j >/dev/null 2>&1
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
check "the logins of all the clients are there" '[ "$(wc -l < "$D/.htpasswd")" = 12 ]'

# 2) what 0.48 left behind. a: empty; b: empty, its cleanup off; c: written anew with zeros after that;
# d: the zeros are of the owner; e: cut after the retention, which had been changed since the copy;
# f: empty with no copy at all; g: the only copy is cut too; h: a copy of the owner next to the one of
# the helper; i, j, k: the cron file is cut too, empty (i), after its "off" header (j), in the middle of
# the line (k); l: only the cron file is empty
rm -f "$S"/*.bak-*   # a file system with clones makes whole copies in spite of the limit
for n in repo-a repo-b repo-c repo-d repo-e repo-h repo-i repo-j repo-k; do cp "$(ps $n)" "$(ps $n).bak-20260101-000000"; done
: > "$(ps repo-a)"; : > "$(ps repo-b)"
: > "$(ps repo-c).bak-20260102-000000"
for n in repo-c repo-d; do sed -i 's/^KEEP=.*/KEEP=(--keep-last 0 --keep-daily 0 --keep-weekly 0 --keep-monthly 0)/' "$(ps $n)"; done
cp "$(ps repo-c)" "$(ps repo-c).bak-20260103-000000"
sed -i 's/--keep-daily 5/--keep-daily 30/' "$(ps repo-e)"; truncate -s 4096 "$(ps repo-e)"
head -c 300 "$(ps repo-g)" > "$(ps repo-g).bak-20260101-000000"
: > "$(ps repo-f)"; : > "$(ps repo-g)"
sed 's/^KEEP=.*/KEEP=(--keep-last 1 --keep-daily 1 --keep-weekly 1 --keep-monthly 1)/' "$(ps repo-h)" > "$(ps repo-h).bak-old"
cp "$(ps repo-h).bak-old" "$(ps repo-h).bak-20260105-000000-before"
C="$T/cron.d/kervax-prune"
for n in repo-h repo-i repo-j repo-k; do : > "$(ps $n)"; done
: > "$C-repo-i"; : > "$C-repo-l"; truncate -s 40 "$C-repo-j"; truncate -s 30 "$C-repo-k"
"$H" refresh >/dev/null 2>&1
broken() { python3 -c 'import json,sys; print(" ".join(sorted("%s=%s" % (k, v["prune_broken"]) for k, v in json.load(open(sys.argv[1]))["repos"].items() if v.get("prune_broken"))))' "$T/var/report.d/backup-server.json"; }
stat_of() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["repos"][sys.argv[2]].get(sys.argv[3]))' "$T/var/report.d/backup-server.json" "$1" "$2"; }
runs() { grep -qE '^[0-9]' "$C-$1"; }
check "the stats name every broken one: $(broken)" '[ "$(broken)" = "repo-a=1 repo-b=1 repo-c=1 repo-e=1 repo-f=1 repo-g=1 repo-h=1 repo-i=1 repo-j=1 repo-k=1 repo-l=3" ]'
check "a cut cron file is not a cleanup turned off, one with its header is" '[ "$(stat_of repo-i prune_off)$(stat_of repo-k prune_off)$(stat_of repo-j prune_off)" = 001 ]'
out="$("$H" prune-on repo-f 2>&1)"; rc=$?
check "prune-on does not promise a cleanup by an empty script: $out" '[ "$rc" -ne 0 ]'
out="$("$H" regen-prune 2>&1)"
for n in repo-a repo-b repo-c repo-h repo-i repo-j repo-k; do check "$n has its retention back: $(keep $n)" '[ "$(keep $n)" = "$K" ] && grep -q "^snap_suspects()" "$(ps $n)"'; done
check "it says where the retention is from: $out" '[[ "$out" == *"repo-a: "*"restic-prune-repo-a.sh.bak-20260101-000000: last 2, daily 5, weekly 3, monthly 8"* ]]'
check "a cleanup that was off stays off" 'grep -q "^# kervax-prune-off" "$T/cron.d/kervax-prune-repo-b" && ! grep -q "^[0-9]" "$T/cron.d/kervax-prune-repo-b"'
check "zeros of the owner stay" '[[ "$(keep repo-d)" == *"--keep-daily 0 "* ]]'
check "the retention left in a cut script wins over an older copy" '[[ "$(keep repo-e)" == *"--keep-daily 30 "* ]] && tail -n 1 "$(ps repo-e)" | grep -q MTMP'
check "without a whole copy nothing is guessed: $out" '[ ! -s "$(ps repo-f)" ] && [ ! -s "$(ps repo-g)" ] && [[ "$out" == *"no whole copy left"*": repo-f repo-g "* ]]'
check "a cleanup of a known retention goes on" 'runs repo-a && runs repo-h && runs repo-e'
check "one whose retention may have changed since the copy waits" '! runs repo-c && grep -q "^# kervax-prune-ask: retention .*bak-20260101-000000" "$C-repo-c"'
check "so does one whose cron file was cut" '! runs repo-i && ! runs repo-k && ! runs repo-l && grep -q "^# kervax-prune-ask: cron " "$C-repo-l"'
check "a cut file that still says off is off" '! runs repo-j && grep -q "^# kervax-prune-off: " "$C-repo-j"'
check "it says who waits: $out" '[[ "$out" == *"NOT cleaned until you confirm it"*": repo-c repo-i repo-k repo-l (look"* ]] && [[ "$out" == *"cleanup left off: repo-b repo-j"* ]]'
"$H" refresh >/dev/null 2>&1
check "the stats name the rest: $(broken)" '[ "$(broken)" = "repo-c=2 repo-f=1 repo-g=1 repo-i=3 repo-k=3 repo-l=3" ]'
check "with the reason" '[[ "$(stat_of repo-c prune_off_why)" == *"may have been changed"* && "$(stat_of repo-l prune_off_why)" == *"cron.d file"* ]]'
"$H" regen-prune >/dev/null 2>&1
check "another update does not turn them on" '! runs repo-c && ! runs repo-i && grep -q "^# kervax-prune-ask: retention" "$C-repo-c"'
out="$(prov repo-c fake-http-repo-c 1 1 1 1)"
check "nor does another setup: $out" '! runs repo-c && [ "$(keep repo-c)" = "$K" ]'
out="$("$H" prune-on repo-c 2>&1)"; "$H" prune-on repo-i >/dev/null 2>&1; "$H" prune-on repo-l >/dev/null 2>&1; "$H" prune-off repo-k >/dev/null 2>&1
check "prune-on does, and says what is kept: $out" 'runs repo-c && runs repo-i && runs repo-l && [[ "$out" == *"--keep-last 2 --keep-daily 5"* ]]'
"$H" regen-prune >/dev/null 2>&1; "$H" refresh >/dev/null 2>&1
check "confirmed, they are like the others: $(broken)" 'runs repo-c && ! runs repo-k && [ "$(broken)" = "repo-f=1 repo-g=1" ]'
# the owner turned it off, and later its retention was lost: the doubt is told next to his reason
"$H" prune-off repo-c >/dev/null 2>&1
cp "$(ps repo-c)" "$(ps repo-c).bak-20990101-000000"; : > "$(ps repo-c).bak-20990102-000000"; : > "$(ps repo-c)"
"$H" regen-prune >/dev/null 2>&1
check "off stays off: $(head -n 1 "$C-repo-c")" '! runs repo-c && grep -q "^# kervax-prune-off: turned off by hand.*may have been changed after that copy" "$C-repo-c"'
# a line of the root crontab that runs it tells it is on
: > "$C-repo-l"; echo "7 3 * * * root $(ps repo-l) >/dev/null 2>&1" > "$T/etc-crontab"
"$H" regen-prune >/dev/null 2>&1
check "another cron line answers for a cut one" 'runs repo-l'
: > "$T/etc-crontab"
echo "KEEP=(--keep-last 1 --keep-daily 9 --keep-weekly 2 --keep-monthly 3)" > "$(ps repo-f)"
echo "KEEP=(--keep-last 0 --keep-daily 0 --keep-weekly 0 --keep-monthly 0)" > "$(ps repo-g)"
"$H" regen-prune >/dev/null 2>&1; "$H" refresh >/dev/null 2>&1
check "so are zeros: $(broken)" '[[ "$(keep repo-g)" == *"--keep-daily 0 "* ]] && [ -z "$(broken)" ]'
check "the retention written by hand is taken" '[[ "$(keep repo-f)" == *"--keep-daily 9 "* ]] && grep -q "^snap_suspects()" "$(ps repo-f)"'
out="$(prov repo-g fake-http-repo-g 4 6 5 7)"
check "set up again, it gets the retention asked for: $out" '[[ "$out" == *"OK existing repo-g"* ]] && [ "$(keep repo-g)" = "(--keep-last 4 --keep-daily 6 --keep-weekly 5 --keep-monthly 7)" ]'
check "its cleanup goes on, the zeros were written by hand" 'runs repo-g'
: > "$(ps repo-g)"; rm -f "$(ps repo-g)".bak-*
out="$(prov repo-g fake-http-repo-g 4 6 5 7)"
check "set up again with nothing known, it waits: $out" '[ "$(keep repo-g)" = "(--keep-last 4 --keep-daily 6 --keep-weekly 5 --keep-monthly 7)" ] && ! runs repo-g && [[ "$out" == *"waits for a confirmation"* ]]'

# 3) a client set up again: its login goes back when a later step fails
cp "$D/.htpasswd" "$T/logins"
: > "$T/refuses"; out="$(prov repo-a fake-http-other)"; rc=$?; rm -f "$T/refuses"
check "a refused login is an error: $out" '[ "$rc" -ne 0 ]'
check "the old login is back" 'cmp -s "$D/.htpasswd" "$T/logins"'
prov repo-a fake-http-other >/dev/null
check "and changes when all went well" 'grep -qx "repo-a:hash-of-fake-http-other" "$D/.htpasswd" && [ "$(grep -v "^repo-a:" "$D/.htpasswd")" = "$(grep -v "^repo-a:" "$T/logins")" ]'
# a file edited by hand, its last line without a newline: the new login must not be glued to it
printf 'gate:hash-of-gate' >> "$D/.htpasswd"
out="$(prov repo-m fake-http-repo-m)"
check "a new client after a line without a newline: $out" 'grep -qx "gate:hash-of-gate" "$D/.htpasswd" && grep -qx "repo-m:hash-of-fake-http-repo-m" "$D/.htpasswd"'
check "no copies of the logins are left" '[ -z "$(find "$T/var" -name ".htpasswd*")" ]'
check "no half files are left" '[ -z "$(find "$T" -name ".kervax-new*")" ]'

[ "$fail" = 0 ] && echo PASS
exit "$fail"
