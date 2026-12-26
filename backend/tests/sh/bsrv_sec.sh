#!/usr/bin/env bash
# Scenario test of backupserver-setup.sh (helper 0.36): the root side keeps its boundary. Through
# the real spool: answers cannot be redirected by a symlink, repopass, hpass and the repository name
# are checked before they reach the prune env and htpasswd, hpass stays out of argv, the weekly
# check state cannot be planted, the prune metrics do not follow a symlink, a bad DNS name stays
# out of the certificate. Runs the real helper in a scratch directory, as root, with fake htpasswd,
# curl, restic, docker and ufw. Usage: bsrv_sec.sh <repo root>. Prints PASS or the failures.
set -uo pipefail
ROOT="${1:?repo root}"
T="$(mktemp -d /tmp/kv-bsrvsec.XXXXXX)"
chmod 0755 "$T"
trap 'rm -rf "$T"' EXIT
mkdir -p "$T/bin" "$T/cron.d" "$T/app/rest-server/data" "$T/app/rest-server/system/scripts" \
  "$T/app/rest-server/system/envs" "$T/var/bsrv-req" "$T/var/bsrv-res" "$T/ne" "$T/vartmp"
chmod 0750 "$T/var/bsrv-res"
: > "$T/etc-crontab"

# fakes: each logs its argv (and htpasswd/curl their stdin) so the test sees where the password went
cat > "$T/bin/htpasswd" <<EOF
#!/usr/bin/env bash
echo "argv: \$*" >> "$T/htpasswd.log"; p="\$(cat)"; echo "stdin: \$p" >> "$T/htpasswd.log"
# the real one writes the line of the user into the file, -iB -C 10 <file> <name>
sed -i "/^\$5:/d" "\$4"; echo "\$5:synthetic-hash" >> "\$4"
EOF
cat > "$T/bin/curl" <<EOF
#!/usr/bin/env bash
echo "argv: \$*" >> "$T/curl.log"
case "\$*" in *"-K -"*) echo "stdin: \$(cat)" >> "$T/curl.log" ;; esac
# without an answer the real one prints 000 and fails
v=http; case "\$*" in *https://*) v=tls ;; esac
if [ -e "$T/dead" ] || { [ -e "$T/\$v-dead" ] && ! grep -qs ':0.14.0\$' "$T/run-\$v"; }; then printf 000; exit 7; fi
if [ -e "$T/slow" ] && [ "\$v" = http ] && [ "\$(date +%s)" -lt "\$(cat "$T/slow")" ]; then printf 000; exit 7; fi
case "\$*" in *"-K -"*) printf 200 ;; *) if [ -e "$T/\$v-code" ]; then cat "$T/\$v-code"; ! grep -q 000 "$T/\$v-code"; else printf 401; fi ;; esac
EOF
cat > "$T/bin/restic" <<'EOF'
#!/usr/bin/env bash
case "$*" in version*) echo "restic 0.19.1 compiled with go1.24 on linux/amd64" ;; *--json*) echo "[]" ;; esac
exit 0
EOF
cat > "$T/bin/docker" <<EOF
#!/usr/bin/env bash
echo "\$PWD: \$*" >> "$T/docker.log"
img() { sed -n 's/^ *image: *//p' "\$1/docker-compose.yml" 2>/dev/null; }
case "\$*" in
  "image inspect restic/rest-server:0.14.0") [ ! -e "$T/no-old" ]; exit ;;
  "image inspect "*) [ ! -e "$T/no-image" ]; exit ;;
  "tag sha256:old restic/rest-server:0.14.0") rm -f "$T/no-old" ;;
  "logs "*) echo "listen tcp :8000: PASSWORD=synthetic-secret refused" >&2 ;;
  "inspect "*.Image*" rest-server") [ -e "$T/no-tag" ] || echo "sha256:old|restic/rest-server:0.14.0" ;;
  "pull "*) [ ! -e "$T/no-image" ] || { echo "registry does not answer" >&2; exit 1; } ;;
  "inspect "*Config.Image*" kervax-rest-tls") [ ! -e "$T/tls-stopped" ] && echo "true|\$(cat "$T/run-tls" 2>/dev/null)" ;;
  "inspect "*" kervax-rest-tls") [ ! -e "$T/tls-stopped" ] && case "\$*" in *Restarting*) echo true false ;; *Count*) echo true 0 ;; *) echo true ;; esac ;;
  "inspect "*Restarting*" rest-server") echo true false ;;
  "inspect "*Count*" rest-server") new=1; ! grep -qs ':0.14.0\$' "$T/run-http" || new=
    if [ "\$new" ] && [ -e "$T/http-exits" ]; then echo false 0; elif [ "\$new" ] && [ -e "$T/http-loops" ]; then echo x >> "$T/loops"; echo true "\$(grep -c x "$T/loops")"; else echo true 0; fi ;;
  "inspect "*State.Running*" rest-server") echo true ;;
  "ps -qf name=rest-server") echo rest-server ;;
  "exec "*"--version") f="$T/run-http"; [ "\$2" != kervax-rest-tls ] || f="$T/run-tls"; sed 's/.*:/rest-server /' "\$f" 2>/dev/null ;;
  "compose up -d")
    case "\$PWD" in
      "$T/app/rest-server") if [ -e "$T/no-old" ] && img "\$PWD" | grep -q ':0.14.0\$'; then echo "no such image" >&2; exit 1; fi; img "\$PWD" > "$T/run-http"
         [ ! -e "$T/slow" ] || echo "\$((\$(date +%s) + 13))" > "$T/slow" ;;
      *) if [ -e "$T/tls-fails" ] && ! img "\$PWD" | grep -q ':0.14.0\$'; then echo "no such device" >&2; [ ! -e "$T/tls-gone" ] || touch "$T/tls-stopped"; exit 1; fi
         [ ! -e "$T/tls-gone" ] || exit 1
         rm -f "$T/tls-stopped"; img "\$PWD" > "$T/run-tls" ;;
    esac ;;
esac
exit 0
EOF
printf '#!/usr/bin/env bash\necho "$*" >> %s/ufw.log\nexit 0\n' "$T" > "$T/bin/ufw"
printf '#!/usr/bin/env bash\nexit 1\n' > "$T/bin/crontab"
printf '#!/usr/bin/env bash\n[ -e "%s/dead" ] || exec /bin/sleep "$@"\n' "$T" > "$T/bin/sleep"
chmod 0755 "$T/bin/"*
export PATH="$T/bin:/usr/sbin:/usr/bin:/sbin:/bin"

sed -n '/^cat > "\$HELPER.new" <<.HELPER_EOF.$/,/^HELPER_EOF$/p' "$ROOT/agent/backupserver-setup.sh" | sed '1d;$d' \
  | sed -e "s#/app/rest-server#$T/app/rest-server#g" -e "s#/var/lib/kervax#$T/var#g" \
        -e "s#/var/lib/node_exporter/textfile_collector#$T/ne#g" -e "s#/etc/systemd-rest.conf#$T/systemd-rest.conf#g" \
        -e "s#/etc/cron.d#$T/cron.d#g" -e "s#/var/spool/cron/crontabs/root#$T/crontab#g" \
        -e "s#/etc/crontab#$T/etc-crontab#g" -e "s#/var/tmp/restic-check#$T/vartmp/restic-check#g" > "$T/helper"
# update-image waits up to 60 seconds for a server that does not answer. A case that waits it out cuts
# that with LIMIT; the others keep it, a loaded machine must not run out of it on the way
cp "$T/helper" "$T/helper-full"
sed -i -e 's/started + 60/started + ${LIMIT:-60}/; s/SECONDS + 30/SECONDS + ${LIMIT:-60} \/ 2/g
  s/PROBE_BY - SECONDS)) -ge 20/PROBE_BY - SECONDS)) -ge $((${LIMIT:-60} \/ 3))/; s/SECONDS - from)) -lt 10/SECONDS - from)) -lt 1/' "$T/helper"
chmod 0755 "$T/helper" "$T/helper-full"
H="$T/helper"
D="$T/app/rest-server/data"
fail=0
check() { if eval "$2"; then :; else echo "FAIL: $1"; fail=1; fi; }
n=0
spool() {
  n=$((n+1)); printf '%s\n' "$@" > "$T/var/bsrv-req/r$n.req"
  "$H" process-spool >/dev/null 2>&1
  ok="$(sed -n 's/^ok=//p' "$T/var/bsrv-res/r$n.res" 2>/dev/null)"
  out="$(sed -n 's/^output=//p' "$T/var/bsrv-res/r$n.res" 2>/dev/null | tr '\r' ' ')"
}
prov() { spool action=provision_client "$@" client_ip=203.0.113.5 keep_last=3 keep_daily=7 keep_weekly=4 keep_monthly=6; }

# 1) bad names and secrets are refused before htpasswd, the env or the repository
for bad in "name=.." "name=.htpasswd" "name=-rf" "name=a/b"; do
  prov "$bad" hpass=fake-token-example repopass=fakepass
  check "refused $bad" '[ "$ok" = false ] && [ ! -e "$T/htpasswd.log" ]'
done
prov name=node-a hpass=fake:pass1 repopass=fakepass
check "an hpass with : is refused" '[ "$ok" = false ] && [ ! -e "$T/htpasswd.log" ]'
prov name=node-a hpass=fake-token-example "repopass=a\";touch $T/pwned;\""
check "a quote in repopass is refused" '[ "$ok" = false ] && [ ! -e "$T/app/rest-server/system/envs/node-a.env" ] && [ ! -e "$T/pwned" ]'

# 2) a good client: hpass on stdin only, the env holds the password, ufw gets the actual port
prov name=node-a hpass=fake-token-example repopass=fakepass
check "provisioning works ($out)" '[ "$ok" = true ]'
check "hpass is not in htpasswd argv" '! grep "^argv:" "$T/htpasswd.log" | grep -q fake-token-example && grep -q "^argv: -iB -C 10 .* node-a$" "$T/htpasswd.log"'
check "hpass reaches htpasswd on stdin" 'grep -qx "stdin: fake-token-example" "$T/htpasswd.log"'
check "hpass is not in curl argv" '! grep "^argv:" "$T/curl.log" | grep -q fake-token-example && grep -q "^stdin: user = \"node-a:fake-token-example\"" "$T/curl.log"'
check "the prune env holds the password" 'grep -qx "RESTIC_PASSWORD=\"fakepass\"" "$T/app/rest-server/system/envs/node-a.env"'
check "ufw opens the rest port" 'grep -q "port 64100" "$T/ufw.log"'
touch "$T/dead"; prov name=node-dead hpass=fake-token-example repopass=fakepass; rm -f "$T/dead"
check "a rest-server that does not answer is named ($out)" '[ "$ok" = false ] && [[ "$out" == *"rest-server on :64100 does not answer"* ]]'
PS="$T/app/rest-server/system/scripts/restic-prune-node-a.sh"
check "the prune script keeps its check state out of /var/tmp" 'grep -q "^CHECK_STATE=\"$T/var/bsrv-check/" "$PS"'

# 3) the weekly check state: a file someone else planted is neither imported nor evaluated
mkdir -p "$D/node-a"; : > "$D/node-a/config"
cp "$T/htpasswd.log" "$T/htpasswd.before"; cp "$T/ufw.log" "$T/ufw.before"
spool action=provision_new name=node-a hpass=synthetic-other-http repopass=synthetic-other-restic client_ip=203.0.113.7
check "provision_new keeps an existing repo, password and firewall rule" '
  [ "$ok" = false ] && [[ "$out" == *"already exists"* && "$out" != *"REPOPASS_B64"* ]] &&
  cmp -s "$T/htpasswd.before" "$T/htpasswd.log" && cmp -s "$T/ufw.before" "$T/ufw.log" &&
  grep -qx "RESTIC_PASSWORD=\"fakepass\"" "$T/app/rest-server/system/envs/node-a.env"'
printf '%s\n' 'node-partial:synthetic-hash' > "$D/.htpasswd"
spool action=provision_new name=node-partial hpass=synthetic-other-http repopass=synthetic-other-restic client_ip=203.0.113.7
check "provision_new keeps a reserved htpasswd identity" '[ "$ok" = false ] && cmp -s "$T/htpasswd.before" "$T/htpasswd.log"'
(
  flock -x 9 || exit 2
  spool action=provision_new name=node-fresh hpass=synthetic-fresh-http repopass=synthetic-fresh-restic client_ip=203.0.113.7
  check "provision_new requires the lock before making changes" '[ "$ok" = false ] && [[ "$out" == *"already running"* ]] && cmp -s "$T/htpasswd.before" "$T/htpasswd.log"'
  exit "$fail"
) 9>"$T/var/bsrv-provision.lock" || fail=1
spool action=provision_new name=node-fresh hpass=synthetic-fresh-http repopass=synthetic-fresh-restic client_ip=203.0.113.7
check "provision_new creates an unused repository" '[ "$ok" = true ] && [[ "$out" == *"OK provisioned node-fresh"* ]]'
cp "$T/htpasswd.log" "$T/htpasswd.before"
spool action=provision_new name=node-fresh hpass=synthetic-retry-http repopass=synthetic-retry-restic client_ip=203.0.113.7
check "provision_new retry does not overwrite a repository reservation" '
  [ "$ok" = false ] && cmp -s "$T/htpasswd.before" "$T/htpasswd.log" &&
  grep -qx "RESTIC_PASSWORD=\"synthetic-fresh-restic\"" "$T/app/rest-server/system/envs/node-fresh.env"'
printf 'a[$(touch${IFS}%s/pwned2)] 1\n' "$T" > "$T/vartmp/restic-check-node-a.state"; chown nobody "$T/vartmp/restic-check-node-a.state"
bash "$PS"
check "a planted /var/tmp state is not imported" '[ ! -e "$T/pwned2" ] && ! grep -q pwned2 "$T/var/bsrv-check/node-a.state"'
printf 'a[$(touch${IFS}%s/pwned3)] 1\n' "$T" > "$T/var/bsrv-check/node-a.state"
bash "$PS"
check "a state that is not numbers is ignored" '[ ! -e "$T/pwned3" ] && grep -qE "^[0-9]+ " "$T/var/bsrv-check/node-a.state"'
# a state root wrote before 0.36 moves over once
rm -f "$T/var/bsrv-check/node-b.state"
sed "s/node-a/node-b/g" "$PS" > "$T/prune-b.sh"
sed "s/node-a/node-b/g" "$T/app/rest-server/system/envs/node-a.env" > "$T/app/rest-server/system/envs/node-b.env"
printf '%s 1 3 8\n' "$(date +%s)" > "$T/vartmp/restic-check-node-b.state"
mkdir -p "$D/node-b"; : > "$D/node-b/config"
bash "$T/prune-b.sh"
check "root's old state is taken over" 'grep -q " 1 3 8$" "$T/var/bsrv-check/node-b.state"'

# 4) the prune metrics: a symlink left in the node_exporter directory is not followed
echo victim > "$T/victim"
ln -s "$T/victim" "$T/ne/restic_server_node-a.prom.partial"
ln -sf "$T/victim" "$T/ne/restic_server_node-a.prom"
bash "$PS"
check "the metrics do not follow a symlink" '[ "$(cat "$T/victim")" = victim ] && [ ! -L "$T/ne/restic_server_node-a.prom" ] && grep -q "^restic_server_prune_success" "$T/ne/restic_server_node-a.prom"'
check "the metrics are 0644" '[ "$(stat -c %a "$T/ne/restic_server_node-a.prom")" = 644 ]'
check "no temporary metrics are left" '[ -z "$(ls "$T/var/bsrv-check" | grep metrics)" ]'
# the node_exporter directory is not chmod'ed when it exists (backup-setup makes it 1775)
chmod 1775 "$T/ne"
spool action=provision_client name=node-c hpass=fake-token-example repopass=fakepass client_ip=203.0.113.6
check "provisioning leaves the metrics directory mode" '[ "$ok" = true ] && [ "$(stat -c %a "$T/ne")" = 1775 ]'

# 5) the spool: a planted symlink in place of the answer is replaced, a symlinked request dropped
n=$((n+1)); ln -s "$T/victim" "$T/var/bsrv-res/r$n.res"; printf 'action=nothing\n' > "$T/var/bsrv-req/r$n.req"
"$H" process-spool >/dev/null 2>&1
check "a symlink in place of the answer is replaced" '[ "$(cat "$T/victim")" = victim ] && [ ! -L "$T/var/bsrv-res/r$n.res" ] && [ "$(stat -c %a "$T/var/bsrv-res/r$n.res")" = 644 ]'
ln -s /etc/hostname "$T/var/bsrv-req/sym.req"
"$H" process-spool >/dev/null 2>&1
check "a symlinked request is dropped" '[ ! -L "$T/var/bsrv-req/sym.req" ] && [ ! -e "$T/var/bsrv-res/sym.res" ]'

# 6) the TLS front: a DNS name with a comma does not add SANs of its own
if command -v openssl >/dev/null 2>&1; then
  # (TLS_DIR /app/rest-server-tls is already moved into the scratch directory with /app/rest-server)
  spool action=deploy_tls_front san_ip=203.0.113.9 "san_dns=backup.example.com,IP:198.51.100.66"
  check "the bad DNS name is left out ($out)" '[ "$ok" = true ] && [[ "$out" == *"left out"* ]] && ! openssl x509 -in "$T/app/rest-server-tls/cert.pem" -noout -text | grep -q 198.51.100.66'
fi

# 7) update-image (0.47): the TLS rest-server is a compose project of its own, it gets the new image
#    too; one stopped by hand is not started, only its tag changes
want="$(sed -n 's/^REST_IMAGE="\(.*\)"$/\1/p' "$H")"
http="$T/app/rest-server/docker-compose.yml"; tls="$T/app/rest-server-tls/docker-compose.yml"
mkdir -p "$T/app/rest-server-tls"
old_images() {
  printf 'services:\n  rest-server:\n    image: restic/rest-server:0.14.0\n    ports:\n      - "64100:8000"\n' > "$http"
  printf 'services:\n  rest-server-tls:\n    image: restic/rest-server:0.14.0\n' > "$tls"
  : > "$T/docker.log"
}
old_images
spool action=update_image
check "update-image moves both rest-servers ($out)" '[ "$ok" = true ] && [[ "$out" == "OK rest-server updated -> ${want#*:} (was 0.14.0, now "*"), answering "* ]] &&
  grep -qxF "    image: $want" "$http" && grep -qxF "    image: $want" "$tls" &&
  grep -qxF "$T/app/rest-server: compose up -d" "$T/docker.log" && grep -qxF "$T/app/rest-server-tls: compose up -d" "$T/docker.log"'
old_images; touch "$T/tls-stopped"
spool action=update_image
check "a stopped TLS rest-server stays stopped ($out)" '[ "$ok" = true ] && grep -qxF "    image: $want" "$tls" && ! grep -qF "rest-server-tls: compose" "$T/docker.log"'

# 8) a failure on the way leaves the old version in the report: the panel offers the update by it
new="${want#*:}"
ver() { "$H" stats 2>/dev/null | sed -n 's/^{"present":true,.*"version":"\([^"]*\)".*/\1/p'; }
rm -f "$T/tls-stopped"; old_images; echo restic/rest-server:0.14.0 | tee "$T/run-http" > "$T/run-tls"; touch "$T/no-image"
spool action=update_image
check "a failed pull changes nothing ($out)" '[ "$ok" = false ] && grep -q ":0.14.0$" "$http" && grep -q ":0.14.0$" "$tls" && [ "$(ver)" = 0.14.0 ] && ! grep -q "compose up" "$T/docker.log"'
rm -f "$T/no-image"; touch "$T/tls-fails"
spool action=update_image
check "the TLS one failed: it stays on the old image, the report says so ($out, $(ver))" '[ "$ok" = false ] && [ "$(cat "$T/run-http")" = "$want" ] && grep -q ":0.14.0$" "$tls" && [ "$(cat "$T/run-tls")" = restic/rest-server:0.14.0 ] && [ "$(ver)" = 0.14.0 ]'
rm -f "$T/tls-fails"
spool action=update_image
check "the next try finishes ($out, $(ver))" '[ "$ok" = true ] && [ "$(cat "$T/run-tls")" = "$want" ] && [ "$(ver)" = "$new" ]'
old_images; echo restic/rest-server:0.14.0 | tee "$T/run-http" > "$T/run-tls"; touch "$T/http-dead"
LIMIT=6 spool action=update_image
check "a new HTTP one that does not answer: back to the image before, the TLS one is not touched ($out, $(ver))" '[ "$ok" = false ] && [[ "$out" == *"previous image is back and answers"* ]] &&
  grep -q ":0.14.0$" "$http" && [ "$(cat "$T/run-http")" = restic/rest-server:0.14.0 ] && [ "$(ver)" = 0.14.0 ] &&
  grep -q ":0.14.0$" "$tls" && ! grep -qF "rest-server-tls: compose" "$T/docker.log" && [ "$(ls "$T/app/rest-server" | grep -c "docker-compose")" = 1 ]'
check "with the log of the one that is gone, without its secrets ($out)" '[[ "$out" == *"its log: listen tcp :8000: PASSWORD=*** refused"* && "$out" != *synthetic-secret* && "$out" != *"docker logs"* ]]'
rm -f "$T/http-dead"
both_old() { old_images; echo restic/rest-server:0.14.0 | tee "$T/run-http" > "$T/run-tls"; }
for how in exits loops; do
  both_old; touch "$T/http-$how" "$T/http-dead"; from=$SECONDS
  spool action=update_image
  check "a new one that $how is not waited for ($out)" '[ "$ok" = false ] && [ "$(cat "$T/run-http")" = restic/rest-server:0.14.0 ] && [ $((SECONDS - from)) -lt 40 ]'
  rm -f "$T/http-$how" "$T/http-dead"
done
# a compose changed by hand: --no-auth answers 405, a port on another address nothing
both_old; echo 405 > "$T/http-code"
spool action=update_image
check "the answer it gave before is good ($out)" '[ "$ok" = true ] && [[ "$out" == *"answering 405" ]] && [ "$(ver)" = "$new" ]'
both_old; echo 000 > "$T/http-code"
spool action=update_image
check "no answer before and after, and it runs ($out)" '[ "$ok" = true ] && [[ "$out" == *"running, without an answer on 127.0.0.1:64100 as before the update" ]] && [ "$(ver)" = "$new" ]'
both_old; touch "$T/http-exits"
spool action=update_image
check "no answer before, and it does not run ($out)" '[ "$ok" = false ] && [[ "$out" == *"is not running"*"previous image is back and runs"* ]] && [ "$(ver)" = 0.14.0 ]'
rm -f "$T/http-code"
# the old image has no name on this server any more
both_old; touch "$T/no-old"
spool action=update_image
check "it gets its name back and the way back works ($out)" '[ "$ok" = false ] && [ "$(cat "$T/run-http")" = restic/rest-server:0.14.0 ] && [[ "$out" == *"back and answers"* ]]'
both_old; touch "$T/no-old" "$T/no-tag"
spool action=update_image
check "no way back is said as it is ($out)" '[ "$ok" = false ] && [[ "$out" == *"did not start again"*"no such image"* && "$out" != *"is back"* ]]'
rm -f "$T/http-exits" "$T/no-old" "$T/no-tag"
both_old; echo 0 > "$T/slow"
out="$("$T/helper-full" update-image 2>&1)"
check "a slow start is waited for ($out)" '[[ "$out" == OK* ]] && [ "$(ver)" = "$new" ]'
rm -f "$T/slow"
both_old; touch "$T/tls-dead"
LIMIT=20 spool action=update_image
check "the same for the TLS one ($out, $(ver))" '[ "$ok" = false ] && [ "$(cat "$T/run-http")" = "$want" ] && [ "$(cat "$T/run-tls")" = restic/rest-server:0.14.0 ] &&
  grep -q ":0.14.0$" "$tls" && [ "$(ver)" = 0.14.0 ] && [ ! -e "${tls%/*}/.kervax-update-image" ]'
rm -f "$T/tls-dead"
old_images; echo restic/rest-server:0.14.0 > "$T/run-tls"; touch "$T/tls-fails" "$T/tls-gone"
spool action=update_image
check "left down by the update ($out, $(ver))" '[ "$ok" = false ] && [ -e "$T/tls-stopped" ] && [ "$(ver)" = 0.14.0 ]'
rm -f "$T/tls-fails" "$T/tls-gone"
spool action=update_image
check "it is started by the next try ($out, $(ver))" '[ "$ok" = true ] && [ ! -e "$T/tls-stopped" ] && [ "$(ver)" = "$new" ]'
# the 0.14 layout keeps it under system/
mkdir -p "$T/app/rest-server/system"; old_images; mv "$T/app/rest-server-tls" "$T/app/rest-server/system/kervax-tls"
echo restic/rest-server:0.14.0 > "$T/run-tls"; tls="$T/app/rest-server/system/kervax-tls/docker-compose.yml"
check "the TLS one of the 0.14 layout is reported ($(ver))" '[ "$(ver)" = 0.14.0 ]'
spool action=update_image
check "and updated ($out, $(ver))" '[ "$ok" = true ] && [ "$(cat "$T/run-tls")" = "$want" ] && [ "$(ver)" = "$new" ]'
mv "$T/app/rest-server/system/kervax-tls" "$T/app/rest-server-tls"

# 9) a storage is moved with either image, and with no image that is not ours
head -n "$(( $(grep -nxF 'case "${1:-}" in' "$H" | tail -n 1 | cut -d: -f1) - 1 ))" "$H" > "$T/lib"
for v in 0.14.0 "$new" 0.14.0-evil other; do
  got="$(T="$T" V="$v" bash -c '. "$T/lib"; secure_storage_path() { :; }
    docker() { printf "%s|%s\n" "$COMPOSE" "$DATA"; }
    REST_IMAGE="restic/rest-server:$V" write_http_compose 64100 > "$COMPOSE"
    managed_move_compose "$COMPOSE" rest-server write_http_compose 64100 && echo ours; [ "$REST_IMAGE" != "restic/rest-server:$V" ] || echo same')"
  case "$v" in
    0.14.0) [ "$new" = "$v" ] && w="ours same" || w=ours ;;
    "$new") w="ours same" ;; *) w="" ;; esac
  check "a compose with $v ($got)" '[ "$(echo $got)" = "$w" ]'
done

[ "$fail" -eq 0 ] && echo PASS
exit "$fail"
