#!/usr/bin/env bash
# Kervax: errors in container logs. A service that starts failing usually says so in its own log
# long before anything else notices: exceptions, tracebacks, FATAL from a database, [error] from
# nginx. Nobody reads hundreds of container logs, and a log that always carries some errors makes
# grep useless. A root helper counts error lines in every container log on the node (Docker
# json-file logs and Kubernetes pod logs alike) every minute, reading only the bytes written since
# the previous run, so even a node with hundreds of chatty containers costs little. Counts go into
# 10-minute buckets for a day: the panel compares the last hour with the usual hour of the same
# log and alerts on a spike, not on a log that is always noisy.
# Writes /var/lib/kervax/report.d/logerr.json; the agent hands report.d to the panel as is.
#
# An error line: ERROR, FATAL, CRITICAL, PANIC, Exception, a Python traceback, [error] [crit]
# [alert] [emerg] of nginx and Apache, level=error and "level":"error" of structured logs, PHP Fatal
# and Parse errors, Uncaught. The last such line of each log is kept as an example, with values
# of passwords, tokens and keys masked. A log is read from where it ended the previous run;
# a new log starts from its end, a truncated or rotated one from its beginning. More than CAP new
# bytes in a minute: the last CAP are read and the count is scaled. Read only.
#
# 0.2: a stack frame is not an error line of its own: "3. DB::Exception::Exception<>(...) @ 0x..."
# of ClickHouse, "at org.foo.Bar(Bar.java:12)" of Java and Node, "#3 /app/x.php(12): ..." of PHP,
# "Caused by:" and "... 12 more". One exception with thirty frames counted as thirty errors, and a
# ClickHouse pod reached the "no usual hour yet" threshold with a few dozen of them.
#
# 0.3: nginx lines the client causes are not errors of the server: limit_req and limit_conn
# rejections, deny rules, a missing file (404), a directory without an index, a body over
# client_max_body_size, basic auth failures, a client TLS handshake that failed, "while sending to
# client" (the client left) and "Primary script unknown" (404 through PHP-FPM). nginx logs them at
# [error], and one bot hitting a rate limit made ingress-nginx look like it was failing. The report
# also carries the error count of each 10-minute bucket of the last hour ("hb", oldest first, the
# last one still filling): the panel alerts only on a spike that holds, not on a five-minute burst.
#
# 0.4: the report is valid UTF-8. The example line is cut by bytes and once ended in half a
# Cyrillic letter; the panel rejected every report of that node with 400 and it looked down.
#
# 0.5: the lock file in /run was 0644: anyone on the node could open it and hold the lock, and
# every run stopped at flock. It is root's own now, 0600.
# A log path with an apostrophe or a control character is not read: the path goes into the
# command line awk hands to sh, in apostrophes.
#
# 0.6: the example line hid only the value after password=, token= and the like: a URL with
# user:pass@, a Bearer token, a query token=, AWS and private keys, tokens of GitHub, GitLab,
# Slack, OpenAI and Telegram, JWTs went to the panel and to the alert in the chat. One mask hides
# them now, the same block in cron-, logerr-, queues- and workers-setup (and on the panel for
# older helpers); an example kept from the previous run is masked again.
#
# 0.7: the mask also hides the token of "vault login <token>", the password in "echo <password> |
# sudo -S" (and printf ... | sudo -S, sudo -S ... <<< <password>), response= of an Authorization: Digest header (a response= elsewhere stays) and the
# value of "auth:" when it looks like a token (auth: failed, auth: none stay).
#
# 0.8: the mask also hides the password of a MySQL address of Go programs (user:password@tcp(db:3306)/app)
# and secretKey:, accessKey:, privateKey: written in one word. A message about a cookie
# ("invalid cookie: name is empty") stays: only name=value after "Cookie:" and the header given to a command are hidden.
set -euo pipefail

KERVAX_SETUP_VERSION=0.8  # MAJOR.MINOR; compared component-wise
KERVAX_SETUP_ALWAYS=1     # safe on any node: without Docker and pods it writes an empty report

HELPER_DIR=/lib65/kervax
HELPER="$HELPER_DIR/kervax-logerr"
STATE_DIR=/var/lib/kervax
OUT="$STATE_DIR/report.d/logerr.json"

if [ "$(id -u)" != 0 ]; then echo "Root required." >&2; exit 1; fi

# The parent /var/lib/kervax is set to 0755 EXPLICITLY (under umask 077 the unprivileged agent could not enter).
install -d -m 0755 "$HELPER_DIR" "$STATE_DIR" "$STATE_DIR/versions" "$STATE_DIR/report.d"

# Written next to the old one and swapped in with mv: bash reads a running script as it goes,
# and rewriting it in place would make a run in progress continue from the same byte offset.
cat > "$HELPER.new" <<'HELPER_EOF'
#!/usr/bin/env bash
# Error lines in container logs -> /var/lib/kervax/report.d/logerr.json. Read only: docker ps,
# docker info, the new bytes of each log file.
set -u
export LC_ALL=C
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
OUT=${KERVAX_LOGERR_OUT:-/var/lib/kervax/report.d/logerr.json}
STATE=${KERVAX_LOGERR_STATE:-/var/lib/kervax/logerr.state}
PODS=${KERVAX_LOGERR_PODS:-/var/log/pods}
CAP=8388608       # bytes of one log read in a run; more is counted by proportion
BUDGET=67108864   # bytes read in a run in all; past it a log only moves its offset
MAX_SRC=150       # logs in the report: those with errors in a day, the most erring first

# root's own lock, 0600: a lock file others can open is a lock they can hold, and every run stops
umask 077; exec 9>/run/kervax-logerr.lock; umask 022; chmod 0600 /run/kervax-logerr.lock
flock -n 9 || exit 0
NOW=$(date +%s)
TMPD=$(mktemp -d /tmp/kervax-logerr.XXXXXX) || exit 0
trap 'rm -rf "$TMPD"' EXIT

# -- the logs: "path<TAB>where<TAB>container" --
: > "$TMPD/src"
if command -v docker >/dev/null 2>&1; then
  root=$(timeout 10 docker info -f '{{.DockerRootDir}}' 2>/dev/null) || root=""
  root=${root:-/var/lib/docker}
  # containers of Kubernetes under dockershim (k8s_*) are read from the pod logs below
  timeout 10 docker ps --no-trunc --format '{{.ID}}	{{.Names}}' 2>/dev/null \
    | awk -F'\t' -v r="$root" '$2 !~ /^k8s_/ { printf "%s/containers/%s/%s-json.log\tcontainer %s\t\n", r, $1, $1, $2 }' >> "$TMPD/src"
fi
if [ -d "$PODS" ]; then
  # /var/log/pods/<ns>_<pod>_<uid>/<container>/<restart>.log: the newest file of a container
  for d in "$PODS"/*/*/; do
    best=""
    for f in "$d"*.log; do
      [ -f "$f" ] || continue
      if [ -z "$best" ] || [ "$f" -nt "$best" ]; then best=$f; fi
    done
    [ -n "$best" ] || continue
    p=${d#"$PODS"/}; p=${p%%/*}; ns=${p%%_*}; rest=${p#*_}; pod=${rest%_*}
    c=${d%/}; c=${c##*/}
    printf '%s\tpod %s/%s\t%s\n' "$best" "$ns" "$pod" "$c" >> "$TMPD/src"
  done
fi

# a path goes to sh in apostrophes (AWKFN): one with an apostrophe or a control character is not read
awk -F'\t' '$1 !~ /[\047\001-\037]/' "$TMPD/src" > "$TMPD/src.ok" && mv -f "$TMPD/src.ok" "$TMPD/src"

# inode and size of each, one stat
cut -f1 "$TMPD/src" | tr '\n' '\0' | xargs -0 -r stat -c '%i	%s	%n' 2>/dev/null > "$TMPD/stat"
[ -f "$STATE" ] || : > "$STATE"

AWKFN='
function e(s,   _jp, _jn, _ji) { gsub(/[[:cntrl:]]/, "", s); _jn = split(s, _jp, "\\"); s = _jp[1]; for (_ji = 2; _ji <= _jn; _ji++) s = s "\\\\" _jp[_ji]; gsub(/"/, "\\\"", s); return s }
# >>> secret mask: the same text in cron-, logerr-, queues- and workers-setup; the panel applies
# the same rules (app/secret_masks.py) to what older helpers sent. mask(s) is the line with the
# value of every secret replaced by ***, the name of its key or flag kept: user:pass@ of a URL,
# user:pass@tcp(host) of the MySQL driver for Go,
# token=, key=, sig= and the like in a query, Bearer and Basic, NAME_PASSWORD= NAME_SECRET=
# NAME_TOKEN= NAME_KEY= NAME_PASSPHRASE= (an env prefix, export, a config line, JSON), a password
# flag with its value apart, -p of the mysql and mongo clients and docker login, -a of redis-cli
# and its kin, -u user:pass of curl and wget, -b of curl, Cookie:, sshpass -p, zip -P, 7z -p,
# openssl pass:, smbclient -U u%pass, lftp -u u,pass, ldapsearch -w, htpasswd -b, vault login
# <token>, echo or printf <password> | sudo -S, sudo -S <<< <password>, response= of
# Authorization: Digest, Slack and Discord webhooks, AWS access keys, private keys, tokens of
# GitHub, GitLab, Slack, OpenAI, Stripe, Telegram and JWTs, and what the mask of older helpers
# left: "Authorization: *** <token>" and the rest of a quoted value. Matched on a lower-case
# copy (the same length under LC_ALL=C), without {n} and without ^ inside a group: mawk 1.3.3
# has neither. A line over 2000 bytes loses the word it was cut in (one word without a space -
# up to its last sign, no sign - all of it becomes ***); at most 300 bytes come out.
function mrep(c, mln,   r) { r = ""; while (mln-- > 0) r = r c; return r }
function minit(   q, w) { MI = 1; q = "\"[^\"]*\"?|\047[^\047]*\047?"
  MV = "(" q "|[^ \"\047]+)"; MVD = "(" q "|[^ \"\047-][^ \"\047]*)"; MB = "[ /\"\047=(;|&]"
  MCS = "(\"[^\"\\\\]*\"|\"[^\"\\\\]*([\\\\].[^\"\\\\]*)+(\"|[\\\\]?$)|\047[^\047]*\047|[^;|&\"\047])*([\"\047][^;|&]*)?"
  NT = 0; w = "[a-z0-9]"
  TR[++NT] = "[^a-z0-9_]gh[pousr]_" mrep(w, 20) w "*"; TK[NT] = "^[^a-z0-9_]gh[pousr]_"
  TR[++NT] = "[^a-z0-9_]github_pat_" mrep("[a-z0-9_]", 20) "[a-z0-9_]*"; TK[NT] = "^[^a-z0-9_]github_pat_"
  TR[++NT] = "[^a-z0-9_-]glpat-" mrep("[a-z0-9_-]", 20) "[a-z0-9_-]*"; TK[NT] = "^[^a-z0-9_-]glpat-"
  TR[++NT] = "[^a-z0-9_-]xox[abposr]-" mrep("[a-z0-9-]", 10) "[a-z0-9-]*"; TK[NT] = "^[^a-z0-9_-]xox[abposr]-"
  TR[++NT] = "[^a-z0-9_-]sk-" mrep("[a-z0-9_-]", 20) "[a-z0-9_-]*"; TK[NT] = "^[^a-z0-9_-]sk-"
  TR[++NT] = "[^a-z0-9_][rs]k_(live|test)_" mrep(w, 16) w "*"; TK[NT] = "^[^a-z0-9_][rs]k_(live|test)_"
  TR[++NT] = "kvx_" mrep("[a-z0-9_-]", 16) "[a-z0-9_-]*"; TK[NT] = "^kvx_"
  TR[++NT] = "[^0-9]" mrep("[0-9]", 6) "[0-9]*:" mrep("[a-z0-9_-]", 30) "[a-z0-9_-]*"; TK[NT] = "^[^0-9][0-9]*:"
  TR[++NT] = "[^a-z0-9_-]eyj[a-z0-9_-]+[.]eyj[a-z0-9_-]+[.][a-z0-9_-]+"; TK[NT] = "^[^a-z0-9_-]eyj"
  MAK = "(AKIA|ASIA)" mrep("[0-9A-Z]", 16)
  MPK = "-----begin [a-z ]*private key-----[^*-]+(-----end [a-z ]*private key-----)?"
  w = "(token|key|secret|password|passwd|pass|passphrase|pwd|auth|signature|sig|credential|credentials)"
  MQ = "[?&][a-z0-9_.%-]*" w "=[^&# \"\047]+"; MQK = "^[?&][a-z0-9_.%-]*" w "="
  w = "(pass|passwd|password|passphrase|pwd|secret|token|apikey|api-key|access-key|secret-key|private-key|auth|credential|credentials)"
  MF = " --?[a-z0-9-]*" w " +" MVD; MFK = "^ --?[a-z0-9-]*" w " +"
  MFX = "^ --?no-|^ --?(ask|skip)-|^ --?[a-z0-9-]*bypass |key +[\"\047]?[~.]| +[\"\047]?(/|(env|file|fd):|pass:[*])"
  # key = value: the word ends the key or is followed by its parts (DB_PASSWORD, password_hash,
  # "secret_key"); key alone or NAME_KEY and auth only with =
  MKE = "[\\\\]?[\"\047]?[a-z0-9_.-]+[\\\\]?[\"\047]?[ ]*$"
  MKWD = "(pass|passwd|password|passwords|passphrase|pwd|secret|secrets|token|apikey|api[_-]key|key|credential|credentials|authorization|auth|dsn)[0-9]*([_.-][a-z0-9_.-]*)?$"
  MKP = "^[ ]*((bearer|basic|token|digest) +)?"
  MKV = "^([\\\\]?\"[^\"]*\"?|[\\\\]?\047[^\047]*\047?|[^ \"\047,;&]+)"
  MKW = "(pass|passwd|password|passwords|passphrase|pwd|secret|secrets|token|apikey|api[_-]key|secret[_-]?key|access[_-]?key|private[_-]?key|credential|credentials|authorization|dsn)[0-9]*([_.-][a-z0-9_.-]*)?$"
  MKX = "^(file|path|dir|type|name|count|len|length|min|max|ttl|timeout|expires|expiry|expiration|url|uri|endpoint|header|stdin|env|mode|policy|limit|size|hint|prompt|reset|required|enabled|changed|version|format|id|ids|field|column|pattern|rotation|age)$"
  MQT = "^[\\\\]?[\"\047]"; MQS = "[\\\\\"\047)}]"; MKN = "^(yes|no|on|off|true|false|null|none|nil|loaded)$" }
# every match of r in s (in the lower-case copy when lc): its start that k matches stays, the
# rest becomes *** followed by t; a match that x matches stays as it is
function msub(s, r, k, t, lc, x,   o, st, ln, m, l) { o = ""
  while (match(lc ? tolower(s) : s, r)) { st = RSTART; ln = RLENGTH; m = substr(s, st, ln); l = lc ? tolower(m) : m
    o = o substr(s, 1, st - 1); s = substr(s, st + ln)
    if (x != "" && l ~ x) { o = o m; continue }
    o = o (match(l, k) ? substr(m, 1, RLENGTH) : "") "***" t }
  return o s }
# msub inside each command of program p (up to ; | &), case as written
function mseg(s, p, r, k, x, t,   o, st, ln) { o = ""
  while (match(tolower(s), p)) { st = RSTART; ln = RLENGTH
    o = o substr(s, 1, st - 1) msub(substr(s, st, ln), r, k, t, 0, x); s = substr(s, st + ln) }
  return o s }
# Bearer and Basic: a token of eight characters or more with a digit, + / = or two capitals, not
# followed by a letter or a digit ("Bearer expires_in=3600" is a key); "basic authentication" stays
function mbear(s,   o, st, ln, m, v, c, h) { o = ""
  while (match(tolower(s), "(bearer|basic) +[a-z0-9._~+/-]+=*")) { st = RSTART; ln = RLENGTH; m = substr(s, st, ln)
    o = o substr(s, 1, st - 1); s = substr(s, st + ln)
    match(m, / +/); h = RSTART + RLENGTH - 1; v = substr(m, h + 1); c = v
    o = o ((length(v) >= 8 && substr(s, 1, 1) !~ /[A-Za-z0-9]/ && (v ~ /[0-9+\/=]/ || gsub(/[A-Z]/, "", c) >= 2)) ? substr(m, 1, h) "***" : m) }
  return o s }
# what may be left of a secret after the one word taken for its value (the mask of older helpers
# took one word too): the rest of a quoted value when the quotes of the line do not pair
# (password: *** two" -> password: ***"), or the next word after an Authorization header (all of
# it is the credential: "Bearer" went for the value), after "token:" and after other auth keys a
# word that looks like a token (after other keys the next word is the command, pg_dump after the
# password), and after "key =***" the quoted value that followed "=>" (the old mask took ">" for
# it). The new text for after ***, MTL - how much of r it replaces (0 - nothing to do)
function mtail(o, r, h, k, sp,   a, c, w, mln, q, t) { a = substr(r, h + 4); MTL = 0
  if (sp == "=" && !h && substr(o, length(o) - 1, 1) == " " && match(a, /^ +("[^"]*"|\047[^\047]*\047)/)) {
    MTL = RLENGTH; return "" }
  for (q = 1; q <= 2; q++) { c = q == 1 ? "\"" : "\047"
    if (match(a, "^ [^" c "]+" c) && RLENGTH <= 200) { mln = RLENGTH; w = o r
      if (gsub(c, "", w) % 2) { MTL = mln; return c } } }
  t = sp == ":" && k ~ /token$/
  if ((k !~ /auth/ && !t) || !match(a, /^ +[A-Za-z0-9][A-Za-z0-9_.~+\/-]*=*/)) return ""
  mln = RLENGTH; w = substr(a, 1, mln); sub(/^ +/, "", w); c = substr(a, mln + 1, 1)
  if (c != "" && c !~ /[ "\047,;]/) return ""
  q = w; sub(/=+$/, "", q); c = w
  # a path (bin/x-2024.sh) is not a token: with / only base64 that has + or = at its end
  if (k !~ /authorization$/ && (length(q) < 8 || (!t && w ~ /\// && w !~ /[+]|=$/) ||
      !(length(q) >= 20 || w ~ /[0-9+=]/ || gsub(/[A-Z]/, "", c) >= 2))) return ""
  MTL = mln; return substr(a, 1, mln - length(w)) "***" }
# key = value: a separator, the word right before it (a quote and spaces between allowed, the last
# 70 characters looked at) and the value after it. One regex over the whole line took mawk seconds
# on a long word: it backtracks
function mkv(s,   o, p, sp, b, mln, k, g, r, lr, h, v, q, t, w, c) { o = ""
  while (match(s, /=>|[=:]/)) { p = RSTART; sp = substr(s, p, RLENGTH)
    b = substr(s, 1, p - 1); mln = length(b); b = substr(b, mln > 70 ? mln - 69 : 1)
    o = o substr(s, 1, p - 1) sp; r = substr(s, p + length(sp)); s = r
    if (!match(tolower(b), MKE)) continue
    k = tolower(substr(b, RSTART)); gsub(/[^a-z0-9_.-]/, "", k); sub(/^-+/, "", k); mln = split(k, g, /[_.-]/)
    # "auth: x" - only a value that looks like a token (auth: failed, auth: none stay)
    w = sp == ":" && k ~ /auth$/ && k !~ MKW
    if (k !~ MKWD || g[mln] ~ MKX || k == "pwd" || (k == "pass" && sp == ":") ||
        (!w && k !~ MKW && (sp == ":" || (k != "key" && k !~ /[_.-]key$/ && k !~ /auth$/)))) continue
    lr = tolower(r); match(lr, MKP); h = RLENGTH
    if (!match(substr(lr, h + 1), MKV)) { match(lr, /^ */); h = RLENGTH; if (!match(substr(lr, h + 1), MKV)) continue }
    v = substr(r, h + 1, RLENGTH)
    # Digest: the value is its parameters (username=, realm=), mdig() hid response=
    if (substr(lr, 1, h) ~ /^ *digest/ && v ~ /=/) continue
    if (w && v != "***") { q = v; sub(/=+$/, "", q); c = v
      if (length(q) < 8 || v ~ /[*]/ || (v ~ /\// && v !~ /[+]|=$/) || !(length(q) >= 20 || v ~ /[0-9+=]/ || gsub(/[A-Z]/, "", c) >= 2)) continue }
    if (v != "***") {
      # "using password: NO" of MySQL says no password was given; ***... is masked already
      q = tolower(v); gsub(MQS, "", q); if (q ~ MKN || substr(q, 1, 3) == "***") continue
      q = match(v, MQT) ? substr(v, 1, RLENGTH) : ""
      if (q != "") { o = o substr(r, 1, h) q "***" ((length(v) > length(q) && substr(v, length(v) - length(q) + 1) == q) ? q : "")
        s = substr(r, h + length(v) + 1); continue }
      r = substr(r, 1, h) "***" substr(r, h + length(v) + 1) }
    # a word for the value, masked now or before: what may be left of the secret after it
    MTL = 0; t = substr(r, 1, h) ~ /^ *$/ ? mtail(o, r, h, k, sp) : ""
    o = o substr(r, 1, h) "***" t; s = substr(r, h + 4 + MTL) }
  return o s }
# vault login <token>: the first word after the flags that is not key=value
function mvault(s,   o, m, sp, i) { o = ""
  while (match(s, "(^|" MB ")vault +login( +-[^ ]+)* +[^- =\"\047][^ =\"\047]*( |$)")) {
    m = substr(s, RSTART, RLENGTH); o = o substr(s, 1, RSTART - 1); s = substr(s, RSTART + RLENGTH)
    sp = sub(/ $/, "", m); for (i = length(m); substr(m, i, 1) != " "; i--);
    o = o substr(m, 1, i) "***" (sp ? " " : "") }
  return o s }
# echo <...> | sudo -S and printf <...> | sudo -S: all echo or printf prints (after the flags of
# echo), a | inside quotes too (a line without sudo -S is let be, one without quotes is looked at
# by the same regex without quotes: faster in mawk); sudo -S ... <<< <password>: the here-string,
# mhere (the rest of the line is looked at again)
function msudo(s,   o, m, h, v, f, q) { o = ""; f = "sudo +(-[A-Za-z]+ +([a-z_][a-z0-9_-]* +)?)*(-[A-Za-z]*[S][A-Za-z]*|--stdin)"
  q = "(\"[^\"]*\"|\047[^\047]*\047|[^|;&\"\047])*(\"[^\"]*\"|\047[^\047]*\047|[^|;&\"\047 ])"
  if (s !~ f) return mhere(s); if (s !~ /["\047]/) q = "[^|;&]*[^|;& ]"
  while (match(s, "(^|" MB ")(echo +(-[neE]+ +)*|printf +)" q " *[|] *" f "( |$)")) {
    m = substr(s, RSTART, RLENGTH); o = o substr(s, 1, RSTART - 1); s = substr(s, RSTART + RLENGTH)
    match(m, "(echo +(-[neE]+ +)*|printf +)"); h = RSTART + RLENGTH - 1
    if (!match(substr(m, h + 1), "^" q)) { v = substr(m, 1, h); sub(/-[neE]+ +$/, "", v); h = length(v); match(substr(m, h + 1), "^" q) }
    o = o substr(m, 1, h) "***"; s = substr(m, h + RLENGTH + 1) s }
  return mhere(o s) }
# the here-string after <<< in a command of sudo with -S or --stdin (in the same command: after the
# last | ; &), all of it up to ; | & or the end (a | inside quotes too); looked at piece by piece: a
# regex over the whole of it is slow in mawk
function mhere(s,   o, p, b, a, g, h, sp, v, w) { o = ""
  while ((p = index(s, "<<<")) > 0) {
    b = substr(s, 1, p - 1); a = substr(s, p + 3); g = " " b; h = 0
    if (match(g, /[|;&][^|;&]*$/)) g = " " substr(g, RSTART + 1)
    if (match(g, MB "sudo ")) h = match(substr(g, RSTART + RLENGTH - 1) " ", / (-[A-Za-z]*[S][A-Za-z]*|--stdin) /)
    sp = match(a, /^ +/) ? RLENGTH : 0; v = substr(a, sp + 1); w = ""
    if (h && match(v, "^(\"[^\"]*\"|\047[^\047]*\047|[^|;&\"\047])*(\"[^\"]*|\047[^\047]*)?")) { w = substr(v, 1, RLENGTH); sub(/ +$/, "", w) }
    if (w != "") { o = o b "<<<" substr(a, 1, sp) "***"; s = substr(v, length(w) + 1) }
    else { o = o b "<<<"; s = a } }
  return o s }
# response= of an Authorization: Digest header: the hash that checks a password; a response=
# elsewhere in a log is not it
function mdig(s,   o) { o = ""
  while (match(tolower(s), "authorization[\"\047]? *[:=] *[\"\047]?digest ")) {
    o = o substr(s, 1, RSTART + RLENGTH - 1); s = substr(s, RSTART + RLENGTH)
    if (!match(tolower(s), "^[^|;&]*[ ,]response *= *")) continue
    o = o substr(s, 1, RLENGTH); s = substr(s, RLENGTH + 1)
    if (match(s, "^\"[^\"]*\"")) { o = o "\"***\""; s = substr(s, RLENGTH + 1) }
    else if (substr(s, 1, 1) == "\"") { o = o "\"***"; s = "" }
    else if (match(s, "^[^ ,\"\047]+")) { o = o "***"; s = substr(s, RLENGTH + 1) } }
  return o s }
# user:password@tcp(db:3306)/app, the address of the MySQL driver for Go, has no ://. The password goes
# from the first : of the word up to "@tcp(": it may have an @, a : and a / of its own
function mdsn(s,   o, b, m, w, i, c) { o = ""
  while (match(tolower(s), /@(tcp|udp|unix)[46]?[(]/)) { b = substr(s, 1, RSTART - 1); m = substr(s, RSTART, RLENGTH); s = substr(s, RSTART + RLENGTH)
    for (i = length(b); i > 0 && substr(b, i, 1) !~ /[ "\047]/; i--);
    w = substr(b, i + 1); c = index(w, ":")
    if (c && c < length(w) && w !~ /:[*][*][*]$/) b = substr(b, 1, i + c) "***"
    o = o b m }
  return o s }
# what the mask of older helpers left of a quoted value after a flag: the rest of the word up to
# the quote when the quotes of the line do not pair (mysql -p*** 2x" db -> mysql -p***" db)
function mqt(s,   q, c, w, mln) {
  for (q = 1; q <= 2; q++) { c = q == 1 ? "\"" : "\047"; w = s
    if (gsub(c, "", w) % 2 && match(s, "[*][*][*] [^ " c "]+" c "([ ,;)]|$)")) {
      mln = RLENGTH - (substr(s, RSTART + RLENGTH - 1, 1) != c)
      s = substr(s, 1, RSTART + 2) c substr(s, RSTART + mln) } }
  return s }
function mask(s,   i, mln) { if (!MI) minit()
  mln = length(s) > 2000; s = substr(s, 1, 2001); gsub(/[[:cntrl:]]/, " ", s)
  if (mln) { for (i = 2001; i > 0 && substr(s, i, 1) != " "; i--);
    if (!i) for (i = 2001; i > 0 && substr(s, i, 1) ~ /[A-Za-z0-9]/; i--);
    s = i ? substr(s, 1, i) : "***" }
  s = " " s
  s = msub(s, MPK, "^-----begin [a-z ]*private key-----", "", 1, "")
  s = msub(s, "://[^/ :@\"\047]*:[^/ ,]+@", "^://[^/ :@\"\047]*:", "@", 1, "")
  s = mdsn(s)
  s = msub(s, MQ, MQK, "", 1, "")
  s = msub(s, "hooks[.]slack[.]com/(services|workflows|triggers)/[^ \"\047?#]+", "^hooks[.]slack[.]com/[a-z]+/", "", 1, "")
  s = msub(s, "discord(app)?[.]com/api/webhooks/[^ \"\047?#]+", "^discord(app)?[.]com/api/webhooks/", "", 1, "")
  s = msub(s, "[^a-z0-9_-](set-)?cookie *: *[^ \"\047=;]+=[^\"\047]*", "^[^a-z0-9_-](set-)?cookie *: *", "", 1, "")
  s = msub(s, " (-h|--header)( +|=)?[\\\\]?[\"\047]?(set-)?cookie *: *[^ \"\047][^\"\047]*", "^ (-h|--header)( +|=)?[\\\\]?[\"\047]?(set-)?cookie *: *", "", 1, "")
  s = msub(s, " (-b|--cookie)( +|=)[*][*][*](; *[^ ;=\"\047]+=[^ ;\"\047]*)*; *[^ ;=\"\047]+=[^ ;\"\047]+;? *[\"\047]", "^ (-b|--cookie)( +|=)", "", 0, "")
  s = mbear(s)
  for (i = 1; i <= NT; i++) s = msub(s, TR[i], TK[i], "", 1, "")
  s = msub(s, MAK, "^(AKIA|ASIA)", "", 0, "")
  s = mseg(s, MB "(mysql[a-z_-]*|mariadb[a-z_-]*|mydumper|myloader) [^;|&]*", " -p" MV, "^ -p", "^ -port")
  s = mseg(s, MB "(redis|valkey|keydb)-cli [^;|&]*", " -a +" MVD, "^ -a +", "")
  s = mseg(s, MB "(curl|wget) " MCS, " (-u|-U|--user|--proxy-user)( +|=)?[\"\047]?[^ :\"\047]*:[^ \"\047]+", "^ (-u|-U|--user|--proxy-user)( +|=)?[\"\047]?[^ :\"\047]*:", "")
  s = mseg(s, MB "curl " MCS, " (-b|--cookie)( +|=)" MVD, "^ (-b|--cookie)( +|=)", "^ (-b|--cookie)( +|=)[^=]*$")
  s = mseg(s, MB "(mongo[a-z]*|(docker|podman|nerdctl|buildah) +login) [^;|&]*", " -p +" MVD, "^ -p +", "")
  s = mseg(s, MB "(zip|unzip|zipcloak) [^;|&]*", " -P +" MVD, "^ -P +", "")
  s = mseg(s, MB "7z[ar]? [^;|&]*", " -p" MV, "^ -p", "")
  s = mseg(s, MB "openssl [^;|&]*", " -pass(in|out)? +\"pass:[^\"]*\"", "^ -pass(in|out)? +\"pass:", "", "\"")
  s = mseg(s, MB "openssl [^;|&]*", " -pass(in|out)? +\047pass:[^\047]*\047", "^ -pass(in|out)? +\047pass:", "", "\047")
  s = mseg(s, MB "openssl [^;|&]*", " -pass(in|out)? +[\"\047]?pass:" MV, "^ -pass(in|out)? +[\"\047]?pass:", "")
  s = mseg(s, MB "openssl [^;|&]*", " -[kK] +" MVD, "^ -[kK] +", "^ -[kK] +[\"\047]?(env|file|fd):")
  s = mseg(s, MB "(smbclient|rpcclient|smbcacls|smbget) [^;|&]*", " (-U|--user)( +|=)[\"\047]?[^ %\"\047]*%[^ \"\047]+", "^ (-U|--user)( +|=)[\"\047]?[^ %\"\047]*%", "")
  s = mseg(s, MB "lftp [^;|&]*", " -u +[\"\047]?[^ ,\"\047]*,[^ \"\047]+", "^ -u +[\"\047]?[^ ,\"\047]*,", "")
  s = mseg(s, MB "ldap[a-z]* [^;|&]*", " -w *" MVD, "^ -w *", "")
  s = mseg(s, MB "htpasswd [^;|&]*", " -[a-mo-zA-Z]*b[a-mo-zA-Z]* +[^ ]+ +[^ ]+ +" MV, "^ -[a-mo-zA-Z]*b[a-mo-zA-Z]* +[^ ]+ +[^ ]+ +", "")
  s = mseg(s, MB "htpasswd [^;|&]*", " -[a-zA-Z]*(n[a-zA-Z]*b|b[a-zA-Z]*n)[a-zA-Z]* +[^ ]+ +" MV, "^ -[a-zA-Z]*(n[a-zA-Z]*b|b[a-zA-Z]*n)[a-zA-Z]* +[^ ]+ +", "")
  s = msub(s, MB "sshpass +-p *" MV, "^" MB "sshpass +-p *", "", 0, "")
  s = msudo(mvault(s))
  s = msub(s, MF, MFK, "", 1, MFX)
  s = mqt(mkv(mdig(s)))
  gsub(/^ +| +$/, "", s); return substr(s, 1, 300) }
# <<< secret mask
# the message of a log line: the "log" field of Docker json-file (unescaped), or the text after
# "time stream tag" of a CRI pod log
function msg(l,   q, s) {
  if (substr(l, 1, 8) == "{\"log\":\"") {
    s = substr(l, 9); q = index(s, "\",\"stream\":"); if (q) s = substr(s, 1, q - 1)
    gsub(/\\n/, " ", s); gsub(/\\t/, " ", s); gsub(/\\r/, "", s); gsub(/\\u003c/, "<", s); gsub(/\\u003e/, ">", s)
    gsub(/\\u0026/, "\\&", s); gsub(/\\"/, "\"", s)
    return s }
  if (match(l, /^[0-9T:.+Z-]+ (stdout|stderr) [FP] /)) return substr(l, RLENGTH + 1)
  return l }
'

awk -F'\t' -v OFS='\t' -v now="$NOW" -v cap="$CAP" -v budget="$BUDGET" -v ns="$TMPD/state" -v jout="$TMPD/rows" "$AWKFN"'
  BEGIN {
    RE = "ERROR|FATAL|CRITICAL|PANIC|Traceback \\(most recent|Exception|\\[(error|crit|alert|emerg)\\]|level=(error|fatal|panic|crit)|level[\\\\]?\"?: ?[\\\\]?\"(error|fatal|panic|crit)|PHP (Fatal|Parse) error|Uncaught "
    # a frame of a stack trace, the error itself is the line before it
    FR = "^[ \t]*([0-9]+\\. .* @ 0x[0-9a-fA-F]+|at .*[(:]|#[0-9]+ |Caused by: |\\.\\.\\. [0-9]+ (more|common frames))"
    # an nginx [error] the client caused: rate limit, deny, 404, no index, big body, basic auth, client
    # TLS, the client left, a php script that does not exist
    NG = "\\[(error|crit)\\] [0-9]+#[0-9]+: (\\*[0-9]+ )?(limiting (requests|connections)|access forbidden by rule|open\\(\\) \".*\" failed \\(2: No such file or directory\\)|\".*\" is not found \\(2: No such file or directory\\)|directory index of \".*\" is forbidden|client intended to send too large|no user/password was provided for basic authentication|user \".*\" was not found in|user \".*\": password mismatch|SSL_do_handshake\\(\\) failed .* while SSL handshaking, client|.* while sending to client|.*Primary script unknown)"
    nowb = int(now / 600); used = 0
  }
  t == "state" {
    if ($1 == "O") { ino[$2] = $3; off[$2] = $4 }           # O path inode offset
    else if ($1 == "B") { eb[$2] = $3; lb[$2] = $4 }        # B key err-buckets line-buckets ("b:n,b:n")
    else if ($1 == "F") first[$2] = $3                      # F key first-seen
    else if ($1 == "L") { lts[$2] = $3; lsm[$2] = mask($4) } # L key ts example (masked again: 0.5 hid less)
    next }
  t == "src" { sw[$1] = $2; sc[$1] = $3; next }
  t == "stat" {
    f = $3; if (!(f in sw)) next
    k = sw[f] "|" sc[f]; seen[k] = 1; kw[k] = sw[f]; kc[k] = sc[f]
    if (!(k in first)) first[k] = now
    size = $2 + 0; o = 0
    if (!(f in off)) { no[f] = $1; nf[f] = size; next }     # a new log: from its end
    if (ino[f] == $1 && size >= off[f] + 0) o = off[f] + 0  # else rotated or truncated: from the start
    n = size - o; no[f] = $1; nf[f] = size
    if (n <= 0) next
    if (used >= budget) { skipped++; next }
    rd = n > cap ? cap : n; from = size - rd
    # sizes past 2 GiB: mawk turns a big integer into 7.1983e+09 in a string and %d cuts it at 2^31
    cmd = "tail -c +" sprintf("%.0f", from + 1) " \047" f "\047 2>/dev/null | head -c " sprintf("%.0f", rd)
    errs = 0; lines = 0; last = ""
    while ((cmd | getline l) > 0) { lines++; if (l ~ RE) { m = msg(l); if (m !~ FR && m !~ NG) { errs++; last = l } } }
    close(cmd); used += rd
    if (rd < n) { errs = int(errs * n / rd + 0.5); lines = int(lines * n / rd + 0.5) }
    ne[k] += errs; nl[k] += lines
    if (last != "") { lts[k] = now; lsm[k] = mask(msg(last)) }
    next }
  function merge(old, add,   a, n, i, p, b, c, res) {
    n = split(old, a, ","); for (i = 1; i <= n; i++) { p = index(a[i], ":"); if (!p) continue; b = substr(a[i], 1, p - 1) + 0
      if (b > nowb - 150) c[b] += substr(a[i], p + 1) }
    if (add > 0) c[nowb] += add
    res = ""; for (b = nowb - 149; b <= nowb; b++) if (c[b] > 0) res = res (res == "" ? "" : ",") b ":" c[b]
    return res }
  function sum(bs, from,   a, n, i, p, s) { s = 0; n = split(bs, a, ",")
    for (i = 1; i <= n; i++) { p = index(a[i], ":"); if (p && substr(a[i], 1, p - 1) + 0 > from) s += substr(a[i], p + 1) }
    return s }
  # the six buckets of the last hour, oldest first: "[0,0,12,340,410,95]"
  function hbs(bs,   a, n, i, p, b, c, res) { n = split(bs, a, ",")
    for (i = 1; i <= n; i++) { p = index(a[i], ":"); if (p) c[substr(a[i], 1, p - 1) + 0] = substr(a[i], p + 1) + 0 }
    res = ""; for (b = nowb - 5; b <= nowb; b++) res = res (res == "" ? "" : ",") sprintf("%.0f", c[b] + 0)
    return "[" res "]" }
  END {
    for (f in nf) printf "O\t%s\t%s\t%.0f\n", f, no[f], nf[f] > ns
    for (k in seen) {
      e1 = merge(eb[k], ne[k]); l1 = merge(lb[k], nl[k])
      printf "F\t%s\t%d\n", k, first[k] > ns
      if (e1 != "" || l1 != "") printf "B\t%s\t%s\t%s\n", k, e1, l1 > ns
      if ((k in lts) && lts[k] > now - 86400) printf "L\t%s\t%d\t%s\n", k, lts[k], lsm[k] > ns
      d1 = sum(e1, nowb - 144); if (d1 <= 0) continue
      h1 = sum(e1, nowb - 6); hl = sum(l1, nowb - 6)
      span = now - first[k]; if (span > 86400) span = 86400
      printf "%09d\t%09d\t{\"where\":\"%s\",\"container\":\"%s\",\"h1\":%d,\"d1\":%d,\"lines1\":%d,\"span\":%d,\"hb\":%s,\"last_ts\":%d,\"last\":\"%s\"}\n",
        999999999 - h1, 999999999 - d1, e(kw[k]), e(kc[k]), h1, d1, hl, span, hbs(e1), lts[k] + 0, e(lsm[k]) > jout
    }
    printf "%d\t%.0f\n", skipped + 0, used
  }' t=state "$STATE" t=src "$TMPD/src" t=stat "$TMPD/stat" > "$TMPD/head" || exit 0
mv -f "$TMPD/state" "$STATE" 2>/dev/null || : > "$STATE"

read -r SKIP USED < "$TMPD/head"
NSRC=$(wc -l < "$TMPD/stat")
ROWS=$( { [ -f "$TMPD/rows" ] && sort "$TMPD/rows"; } | head -$MAX_SRC | cut -f3 | awk '{ printf "%s%s", (NR > 1 ? "," : ""), $0 }')
mkdir -p "${OUT%/*}"
printf '{"v":1,"ts":%s,"logs":%s,"read":%s,"skipped":%s,"sources":[%s]}\n' "$NOW" "${NSRC:-0}" "${USED:-0}" "${SKIP:-0}" "$ROWS" > "$OUT.tmp.$$"
# substr counts bytes (LC_ALL=C, mawk): an example line cut at 300 could end in half a letter,
# and that one broken byte made the panel reject the whole report of the node. iconv -c drops
# what is not UTF-8; without iconv the file goes as it is.
if command -v iconv >/dev/null 2>&1; then
  iconv -f UTF-8 -t UTF-8 -c "$OUT.tmp.$$" > "$OUT.tmp.$$.u" 2>/dev/null || :
  if [ -s "$OUT.tmp.$$.u" ]; then mv -f "$OUT.tmp.$$.u" "$OUT.tmp.$$"; else rm -f "$OUT.tmp.$$.u"; fi
fi
chmod 0644 "$OUT.tmp.$$"
mv -f "$OUT.tmp.$$" "$OUT"
HELPER_EOF
chmod 0755 "$HELPER.new" && mv -f "$HELPER.new" "$HELPER"
chown root:root "$HELPER"

cat > /etc/systemd/system/kervax-logerr.service <<EOF
[Unit]
Description=Kervax: error lines in container logs (read only)
[Service]
Type=oneshot
ExecStart=$HELPER
Nice=10
IOSchedulingClass=idle
TimeoutStartSec=5min
EOF
cat > /etc/systemd/system/kervax-logerr.timer <<'EOF'
[Unit]
Description=Kervax: count the errors in container logs every minute
[Timer]
OnBootSec=2min
OnUnitActiveSec=1min
[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now kervax-logerr.timer >/dev/null 2>&1 || true
systemctl start --no-block kervax-logerr.service >/dev/null 2>&1 || true

echo "$KERVAX_SETUP_VERSION" > "$STATE_DIR/versions/logerr-setup.ver"
chmod 0644 "$STATE_DIR/versions/logerr-setup.ver"
echo "✓ logerr-setup: error lines in container logs -> $OUT (every minute)."
