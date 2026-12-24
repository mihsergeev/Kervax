#!/usr/bin/env bash
# Scenario test of backupserver-setup.sh (helper 0.48): the nightly cleanup does not run over
# snapshots whose time does not fit. Runs the real helper and the prune script it generates in a
# scratch directory, as root, with a fake restic that keeps a snapshot as a file "<time>".
# Usage: bsrv_snap_guard.sh <repo root>. Prints PASS or the failures.
set -uo pipefail
ROOT="${1:?repo root}"
T="$(mktemp -d /tmp/kv-snapguard.XXXXXX)"
trap 'rm -rf "$T"' EXIT
R="$T/app/rest-server"
mkdir -p "$T/bin" "$T/cron.d" "$R/data/node-a/snapshots" "$R/system/scripts" "$R/system/envs" "$T/var" "$T/ne"
: > "$T/etc-crontab"; : > "$R/data/node-a/config"

cat > "$T/bin/restic" <<EOF
#!/usr/bin/env bash
# restic 0.20 without HOME does not start: the service that runs the panel's requests has none
[ -n "\${HOME:-}" ] || { echo "Fatal: unable to locate cache directory: neither \\\$XDG_CACHE_HOME nor \\\$HOME are defined" >&2; exit 1; }
S="$R/data/node-a/snapshots"
# a restic check holds the repository: only what asks for no lock gets through
[ -z "\${FX_CHECK:-}" ] || case "\$*" in *--help*|*--no-lock*|version*|unlock*) ;; *) echo "unable to create lock in backend: repository is already locked exclusively" >&2; exit 1 ;; esac
case "\$*" in
  version*) echo "restic 0.20.0 compiled with go1.26 on linux/amd64" ;;
  "forget --help") echo "--retry-lock" ;;
  *"snapshots --json"*)
    out=""; for f in "\$S"/*; do [ -f "\$f" ] || continue
      out="\$out{\"time\":\"\$(cat "\$f")\",\"paths\":[\"/a\\\\\"id\\\\\":\\\\\"\$(printf %064d 0)\\\\\"\"],\"hostname\":\"node-a\",\"id\":\"\${f##*/}\",\"short_id\":\"\$(basename "\$f" | cut -c1-8)\"},"; done
    echo "[\${out%,}]" ;;
  forget*) [ -z "\${FX_LOCKED:-}" ] || { echo "repository is already locked" >&2; exit 1; }
    [ ! -f "$T/late" ] || mv "$T/late" "\$S/\$(printf %064d 99)"
    # keeps the four newest, whatever they are
    for f in \$(cd "\$S" && for i in *; do echo "\$(cat "\$i") \$i"; done | sort -r | awk 'NR>4 {print \$2}'); do rm -f "\$S/\$f"; done ;;
  prune*) echo x >> "$T/pruned" ;;
esac
exit 0
EOF
printf '#!/usr/bin/env bash\nexit 0\n' > "$T/bin/docker"
printf '#!/usr/bin/env bash\nexit 1\n' > "$T/bin/crontab"
chmod 0755 "$T/bin/"*
ln -s "$(command -v python3)" "$T/bin/python3"  # it is not always in /usr/bin
export PATH="$T/bin:/usr/sbin:/usr/bin:/sbin:/bin"
unset HOME

sed -n '/^cat > "\$HELPER.new" <<.HELPER_EOF.$/,/^HELPER_EOF$/p' "$ROOT/agent/backupserver-setup.sh" | sed '1d;$d' \
  | sed -e "s#/app/rest-server#$R#g" -e "s#/var/lib/kervax#$T/var#g" \
        -e "s#/var/lib/node_exporter/textfile_collector#$T/ne#g" -e "s#/etc/systemd-rest.conf#$T/systemd-rest.conf#g" \
        -e "s#/etc/cron.d#$T/cron.d#g" -e "s#/var/spool/cron/crontabs/root#$T/crontab#g" \
        -e "s#/etc/crontab#$T/etc-crontab#g" > "$T/helper"
chmod 0755 "$T/helper"
H="$T/helper"; S="$R/data/node-a/snapshots"; P="$R/system/scripts/restic-prune-node-a.sh"
printf 'export RESTIC_REPOSITORY=%s RESTIC_PASSWORD=synthetic\n' "$R/data/node-a" > "$R/system/envs/node-a.env"
printf '#!/usr/bin/env bash\nBIN=%s\nKEEP=(--keep-last 4 --keep-daily 0 --keep-weekly 0 --keep-monthly 0)\n' "$T/bin/restic" > "$P"; chmod 0755 "$P"
"$H" regen-prune >/dev/null 2>&1
fail=0
check() { if eval "$2"; then :; else echo "FAIL: $1"; fail=1; fi; }
snap() { date -d "$2" '+%FT%T.123456789%:z' > "$S/$(printf %064d "$1")"; }
have() { [ -f "$S/$(printf %064d "$1")" ]; }
prune() { rm -f "$T/pruned"; HOME=/root bash "$P"; }
ok() { grep -q '^restic_server_prune_success.* 1$' "$T/ne/restic_server_node-a.prom"; }

for i in 1 2 3 4 5; do snap $i "-$((40 - i)) days"; done
prune
check "the first run after the update cleans as before" 'ok && [ -s "$T/pruned" ] && ! have 1 && have 5'
snap 6 "now"; prune
check "the usual night" 'ok && ! have 2 && have 6'
FX_LOCKED=1 prune
FX_CHECK=1 prune
check "a restic check next to it is a busy repository, not an error" 'ok && [ ! -e "$T/pruned" ] && tail -n 3 "$R"/system/logs/*node-a.log | grep -q "^BUSY"'
snap 7 "-3 days"
touch -d '-3 days' "$T/var/bsrv-check/node-a.snaps"
sed -i "1s/.*/$(date -d '-4 days' +%s)/" "$T/var/bsrv-check/node-a.snaps"
prune
check "a backup that ran for days while the cleanup waited" 'ok && have 7'

for i in 11 12 13 14; do snap $i "+$i months"; done
prune
check "future snapshots stop it" '! ok && [ ! -e "$T/pruned" ] && have 5 && have 6 && have 7'
check "the panel gets the reason" '"$H" stats >/dev/null; grep -q "\"ERROR: cleanup on hold, 4 new snapshot.*prune-suspects" "$T/var/report.d/backup-server.json"'
prune
check "and keep it stopped" '! ok && have 5'
rm -f "$S"/*1[1-4]
for i in 21 22 23 24; do snap $i "-$i days"; done
prune
check "so do backdated ones" '! ok && [ ! -e "$T/pruned" ] && have 5 && have 6'
out="$("$H" prune-suspects node-a 2>&1)"
check "prune-suspects lists them: $out" '[[ "$out" == *"4 new snapshot(s)"* && "$out" == *"prune-accept node-a"* && "$out" == *"  node-a"* ]]'
"$H" prune-accept node-a >/dev/null 2>&1
prune
check "accepted, the policy applies" 'ok && [ -s "$T/pruned" ] && have 6'

snap 31 "now"; prune
before="$(ls "$S")"
date -d '+3 years' '+%FT%T%:z' > "$T/late"
snap 32 "now"; before="$(ls "$S")"
prune
check "one that came between the comparison and forget: the real ones are back, nothing is pruned" \
  '! ok && [ ! -e "$T/pruned" ] && (for i in $before; do [ -f "$S/$i" ] || exit 1; done)'
rm -f "$S/$(printf %064d 99)"

rm -f "$S"/*; for i in 41 42 43; do snap $i "-$i days"; done
prune
check "another repository in its place starts anew" 'ok && have 41'
# merge-group writes the renamed snapshots down as seen, and nothing else: a snapshot without
# "original" matched the missing "original" of the old ones
sed -n "/^import json, sys$/,/print(snap\[\"id\"\])$/p" "$H" | tail -n 9 > "$T/seen.py"
echo '[{"id":"a1","hostname":"old"},{"id":"a2","hostname":"old","original":"a0"}]' > "$T/before.json"
echo '[{"id":"b1","hostname":"new","original":"a1"},{"id":"b2","hostname":"new","original":"a0"},{"id":"x9","hostname":"new"}]' > "$T/after.json"
got="$(python3 "$T/seen.py" old "$T/before.json" "$T/after.json" 2>&1 | tr '\n' ' ')"
check "merge-group: $got" '[ "$got" = "b1 b2 " ]'
[ "$fail" = 0 ] && echo PASS
