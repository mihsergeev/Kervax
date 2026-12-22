#!/usr/bin/env bash
# Kervax: expiry dates of everything a Kubernetes cluster silently dies on - cluster PKI,
# kubeconfigs, TLS certificates and the credentials Flux uses to reach Git and registries.
#
# WHY. This is written after a real outage: a GitLab project access token in the flux-system
# secret expired, GitRepository went Ready=False with "HTTP Basic: Access denied", and for two
# days nothing was deployed anywhere in the cluster. Everything already running kept running,
# so no dashboard turned red - the only visible symptom was that new builds quietly stopped
# arriving. Both halves are covered here: the date before it happens, and the failed state
# after, in case a token is revoked rather than expired.
#
# WHAT IS READ, AND BY WHOM. Everything runs as ROOT ON THE NODE:
#  * PKI files of k0s/k3s/kubeadm and the kubeconfigs next to them - the notAfter of each cert;
#  * Flux sources and their secrets, through the node's own admin kubectl. The panel's
#    ServiceAccount has no access to secrets and gets none: the helper computes dates locally.
#  * A personal or project access token carries no expiry inside it - only the forge knows it.
#    So the helper asks the forge named in the source URL (self-hosted GitLab included) and
#    reads the date from the answer. The token is used for that single request, is never
#    written anywhere and never leaves the node. A short salted hash of it stays on the node, in
#    a file of root's: it tells a replaced token from the one whose date is known.
#
# WHAT LEAVES THE NODE: a kind, a location (file path or namespace/name), a date, and for Flux
# resources their Ready state. No key material, no token values, not even their length.
#
# TWO PASSES, ONE FILE. Dates move over months, so collecting them hourly is plenty - and the
# forge is asked about token expiry only that often. Ready state moves in seconds: a broken
# delivery must be noticed quickly, and a delivery that has just been REPAIRED must stop being
# reported as broken just as quickly. Hourly it looked like the panel was lying - the cluster
# was already green while the alert stood for another forty minutes. So Ready state gets its own
# lightweight pass (--flux-only) every 5 minutes: it reads nothing but the Flux objects
# themselves, touches no secrets, calls no forge, and refreshes that one field.
#
# Result: /var/lib/kervax/kube-expiry.json, world-readable; the agent only reads it. The time Flux
# state was last read is in /var/lib/kervax/report.d/kube-flux.json, the agent sends it as is.
#
# 0.5: the Flux token went to curl on its command line (every user of the node saw it in ps)
# and to whatever host the source's url named. It goes on curl's stdin now, and only to the host
# it went to the first time (/var/lib/kervax/kubeexpiry-hosts.json, root only): whoever may edit
# a GitRepository but not read its secret can no longer point the url at a server of their own.
# A forge that really moved: remove that file. The temporary list of rows is made by mktemp.
# 0.6: the stderr of kubectl went to "<mktemp name>.err" in /tmp, a name anyone could plant a
# symlink at once the list was made: both live in a directory of their own now. The lock moved
# from /var/lock, open to every user, to root's /run, 0600. The capture_output argument of
# subprocess.run does not exist in Python 3.6 (CentOS 7): the certificates of Flux sources and
# the forge were never read there.
# 0.7: the quick pass handed the Flux list to python3 in an environment variable. Linux limits one
# such string to 128 KB: with some 600 objects the pass died with "Argument list too long", "|| exit 0"
# hid it, and Ready state was refreshed only once an hour by the full pass. Lists go through files
# now. A read that failed (the API server is away, an answer cut short) was written as "no Flux
# objects", which the panel took for a recovery: the last state stays now, with its own time. Such a
# read ends with exit status 75, which the units take for a success; when Flux state could not be
# read for over an hour, or the helper itself failed, the quick unit fails and the panel lists it
# among the problems. The time of the last good read goes to report.d/kube-flux.json: the panel
# judges by it how long a resource has really been seen broken.
# "The server doesn't have a resource type" passed for "there is no Flux here", and one missing type
# is enough for that answer: a Flux without its optional image controllers was never watched at all,
# and an API server that had just started wiped a real failure. The types are taken from the CRDs
# now. The full pass keeps the dates found in secrets as well when the API server does not answer:
# for three days, its unit fails after three hours. A forge that did not answer, or answered 401 to a
# token that had just expired, made the date of that token disappear, and the panel said all was well.
set -euo pipefail

KERVAX_SETUP_VERSION=0.7  # MAJOR.MINOR; compared component-wise
# Which nodes need this helper at all. Read by the ansible playbook on the
# CONTROL machine and evaluated as a shell condition ON THE NODE, so a new
# helper lands where it belongs without anyone editing the playbook.
# Only where a cluster actually runs - and regardless of whether the panel has
# access to it: this helper works through the node's own admin kubectl.
KERVAX_SETUP_WHEN="command -v k0s >/dev/null 2>&1 || command -v k3s >/dev/null 2>&1 || command -v microk8s >/dev/null 2>&1 || command -v kubelet >/dev/null 2>&1 || [ -e /etc/kubernetes/admin.conf ] || [ -d /var/lib/k0s ] || [ -d /var/lib/rancher/k3s ]"
# Deliberately NOT "always": on a node without Kubernetes there is nothing to collect, and
# asking a forge for token expiry is a network call - it belongs only where Flux actually runs.

HELPER_DIR=/lib65/kervax
HELPER="$HELPER_DIR/kervax-kube-expiry"
STATE_DIR=/var/lib/kervax
OUT="$STATE_DIR/kube-expiry.json"

if [ "$(id -u)" != 0 ]; then echo "Root required." >&2; exit 1; fi

# The parent /var/lib/kervax is set to 0755 EXPLICITLY (under umask 077 the unprivileged agent
# could not enter it and would never read the file).
install -d -m 0755 "$HELPER_DIR" "$STATE_DIR" "$STATE_DIR/versions" "$STATE_DIR/report.d"

# Written next to the old one and swapped in with mv: bash reads a running script as it goes,
# and rewriting it in place (cat >) made a run that was in progress continue from the same
# byte offset in the new text - a syntax error in the middle of a line and a failed unit.
cat > "$HELPER.new" <<'HELPER_EOF'
#!/usr/bin/env bash
# Collects expiry dates and Flux state -> /var/lib/kervax/kube-expiry.json.
# Read only; no secret material is stored or transmitted.
set -u
OUT=/var/lib/kervax/kube-expiry.json
TMP="$OUT.tmp.$$"
BLOCK=/var/lib/kervax/report.d/kube-flux.json   # {"v":1,"ts":<when Flux state was last read>}
LOST_MAX=3600   # Flux state not read for longer than this: the quick unit fails
DATES_MAX=10800   # the same for the dates found in secrets and the hourly unit
DROP_MAX=259200   # dates not confirmed for longer are given up: the certificate may be a new one
DATES=/var/lib/kervax/report.d/kube-dates.json   # only while dates are kept or given up
TO=15   # per-command timeout: a hung API server must not hang the collection
SLOW=60   # for the heavy steps of the hourly pass: all secrets, all certificates, the forges

# --flux-only: refresh just the Ready state of Flux objects, keep the dates already collected.
FLUX_ONLY=0
[ "${1:-}" = "--flux-only" ] && FLUX_ONLY=1

# Both passes write the same file and the slow one runs for a while: without a lock the hourly
# pass could land on top of a fresher Ready state with its own, older copy.
# The lock is root's own in /run: /var/lock is open to every user (a file planted there, or one
# anyone could open and hold the lock on, stopped every pass)
if command -v flock >/dev/null 2>&1; then
  umask 077
  exec 9>/run/kervax-kube-expiry.lock
  chmod 0600 /run/kervax-kube-expiry.lock
  umask 022
  # 75 like any other pass that read nothing, see the end of the file
  flock -w 60 9 || { echo "kervax-kube-expiry: the other pass has been running for over 60 s, this one is skipped" >&2; exit 75; }
  # what a pass killed half way (SIGKILL) left behind: we hold the lock, so nobody is using it
  rm -rf /run/kervax-kube-expiry.tmp.* "$OUT".tmp.* "$BLOCK".tmp.* "$DATES".tmp.*
fi

have() { command -v "$1" >/dev/null 2>&1; }
say() { echo "kervax-kube-expiry: $*" >&2; }
die() { say "$*"; exit 1; }
esc() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g' | tr -d '\000-\037'; }

ITEMS=""
# A list of objects for the "who uses this secret" check: the JSON, {"items":[]} when the cluster has
# no such resource type (no Gateway API, no Traefik), nothing when the read failed - "unknown". An API
# server that is still starting does not know its own types yet: unknown as well
kget() {
  local out
  if out=$(timeout $TO $KC get "$1" -A -o json 2>"$ROWS.err"); then printf '%s' "$out"
  elif [ "$READY" != 1 ] && grep -q "have a resource type" "$ROWS.err" 2>/dev/null; then
    echo "$1" >> "$RDIR/missing"; printf '{"items":[]}'
  fi
}

add() { # kind where expires_ts note [fingerprint] [used: 1 | 0 | empty = unknown]
  local k="$1" w="$2" ts="$3" n="${4:-}" fp="${5:-}" ing="${6:-}" extra=""
  [ -n "$ts" ] && [ "$ts" -gt 0 ] 2>/dev/null || return 0
  [ -n "$fp" ] && extra="$extra,\"fp\":\"$(esc "$fp")\""
  case "$ing" in 1) extra="$extra,\"ingress\":true" ;; 0) extra="$extra,\"ingress\":false" ;; esac
  ITEMS="$ITEMS${ITEMS:+,}{\"kind\":\"$(esc "$k")\",\"where\":\"$(esc "$w")\",\"expires\":$ts,\"note\":\"$(esc "$n")\"$extra}"
}

cert_ts() { # PEM on stdin -> unix timestamp of notAfter
  local d
  d=$(timeout $TO openssl x509 -noout -enddate 2>/dev/null | sed 's/^notAfter=//') || return 0
  [ -n "$d" ] || return 0
  date -d "$d" +%s 2>/dev/null || true
}

# ── 1. cluster PKI: the files the control plane itself runs on ────────────────
if [ "$FLUX_ONLY" = 0 ]; then
for dir in /var/lib/k0s/pki /var/lib/k0s/pki/etcd /etc/kubernetes/pki /etc/kubernetes/pki/etcd \
           /var/lib/rancher/k3s/server/tls; do
  [ -d "$dir" ] || continue
  for crt in "$dir"/*.crt; do
    [ -f "$crt" ] || continue
    case "$crt" in *ca.crt) continue;; esac   # a CA lives ~10 years: noise, not a signal
    add cluster-cert "$crt" "$(cert_ts < "$crt")" "$(basename "$crt" .crt)"
  done
done

# ── 2. kubeconfigs: the client certificates inside them ──────────────────────
# They expire on the same schedule as the PKI but break differently: the cluster keeps running
# while a human suddenly cannot reach it.
for kc in /etc/kubernetes/admin.conf /etc/kubernetes/super-admin.conf \
          /var/lib/k0s/pki/admin.conf /var/lib/rancher/k3s/server/cred/admin.kubeconfig \
          /etc/rancher/k3s/k3s.yaml /root/.kube/config; do
  [ -f "$kc" ] || continue
  data=$(sed -n 's/.*client-certificate-data:[[:space:]]*//p' "$kc" | head -1)
  [ -n "$data" ] || continue
  add kubeconfig "$kc" "$(printf '%s' "$data" | base64 -d 2>/dev/null | cert_ts)" "$(basename "$kc")"
done

# ── 2b. kubelet client certificate ───────────────────────────────────────────
# This one is supposed to rotate itself, and that is exactly why it is worth watching: when
# rotation silently stops working (a rejected CSR, a clock skew, a full disk), nothing complains
# until the certificate runs out and the node drops out of the cluster in one step.
for kp in /var/lib/kubelet/pki/kubelet-client-current.pem /var/lib/k0s/kubelet/pki/kubelet-client-current.pem; do
  [ -f "$kp" ] || continue
  add kubelet-cert "$kp" "$(cert_ts < "$kp")" ""   # the kind already says what it is
done
fi   # /FLUX_ONLY = 0: dates read from files on disk

# ── 3. inside the cluster: Flux credentials, Flux state, TLS secrets ─────────
# The node's own admin kubectl: k0s/k3s ship one, kubeadm leaves admin.conf behind.
KC=""
if have k0s && timeout $TO k0s status >/dev/null 2>&1; then KC="k0s kubectl"
elif have k3s && [ -e /etc/rancher/k3s/k3s.yaml ]; then KC="k3s kubectl"
elif have kubectl && [ -e /etc/kubernetes/admin.conf ]; then KC="kubectl --kubeconfig /etc/kubernetes/admin.conf"
elif have microk8s; then KC="microk8s kubectl"
fi
# A control plane node must be able to read the cluster, a worker has the same binaries and no way in
CP=0
case "$KC" in
  "k3s kubectl"|"kubectl --"*) CP=1 ;;
  "microk8s kubectl") mk8s=/var/snap/microk8s/current/var; [ -e "$mk8s/lock/clustered.lock" ] || CP=1 ;;
  *) have k0s && [ -e /var/lib/k0s/pki/admin.conf ] && CP=1 ;;
esac

# rows and the stderr of kubectl in a directory of our own: "$ROWS.err" next to a mktemp file in
# /tmp was a name anyone could guess and plant a symlink at between the two. In root's /run, under a
# name of our own: what a killed pass leaves there is removed by the next one
RDIR=$(mktemp -d /run/kervax-kube-expiry.tmp.XXXXXX) || die "no temporary directory"
ROWS=$RDIR/rows
trap 'rm -rf "$RDIR" "$TMP" "$BLOCK.tmp.$$" "$DATES.tmp.$$"' EXIT

# Ready state of the Flux objects. It travels in files, never in a variable given to a command: one
# argument or environment string is limited to 128 KB, and a big cluster has more
FLUX=$RDIR/flux.json
FLUX_TS=""    # when the state in it was read, empty - never
FLUX_ERR=""   # why it could not be read this time
CERT_ERR=""   # the same for the certificates in secrets
TOKEN_ERR=""  # and for the tokens Flux uses
TOKEN_WAIT=0  # a forge did not answer, the known date of its token is kept
READY=0
echo '[]' > "$FLUX" || die "cannot write to $RDIR"

FLUX_TYPES="gitrepositories.source.toolkit.fluxcd.io ocirepositories.source.toolkit.fluxcd.io
  helmrepositories.source.toolkit.fluxcd.io kustomizations.kustomize.toolkit.fluxcd.io
  helmreleases.helm.toolkit.fluxcd.io imagerepositories.image.toolkit.fluxcd.io
  imageupdateautomations.image.toolkit.fluxcd.io"

why() { # exit status, file with the stderr, time limit -> the reason in one line
  local m
  if [ "$1" = 124 ]; then echo "no answer from kubectl in ${3:-$TO} seconds"; return; fi
  m=$(tail -n 1 "$2" 2>/dev/null | head -c 300)
  echo "kubectl: ${m:-exit status $1}"
}

# An API server that has just started may answer with nothing at all: "not found", or no such
# resource type. Such an answer erases what was known only when the server calls itself ready
# (/readyz appeared in 1.16, /healthz before it). READY: 0 - ready, 1 - not ready, 2 - it does not let
# us ask, then the same answer has to come twice (confirmed)
api_ready() {
  timeout $TO $KC get --raw /readyz >/dev/null 2>"$RDIR/ready.err"; READY=$?
  if [ $READY -ne 0 ] && grep -q "could not find the requested resource" "$RDIR/ready.err"; then
    timeout $TO $KC get --raw /healthz >/dev/null 2>"$RDIR/ready.err"; READY=$?
  fi
  [ $READY -ne 0 ] || return 0
  NOT_READY="an empty answer is not taken, the API server is not ready: $(why $READY "$RDIR/ready.err")"
  READY=1
  if grep -Eq "\((Forbidden|Unauthorized)\)" "$RDIR/ready.err"; then
    READY=2
    NOT_READY="an empty answer waits for the next pass to confirm it, readiness is not known: $(why 1 "$RDIR/ready.err")"
  fi
  return $READY
}
SEEN=/run/kervax-kube-expiry.seen
confirmed() { # what, the answer -> 0 when the pass before, at least 4 minutes ago, got the same one
  local t=0 now
  now=$(date +%s)
  if [ -f "$SEEN-$1" ] && [ "$(tail -n +2 "$SEEN-$1")" = "$2" ]; then
    t=$(head -n 1 "$SEEN-$1")
    [ $((now - t)) -ge 240 ]; return
  fi
  printf '%s\n%s\n' "$now" "$2" > "$SEEN-$1"
  return 1
}
unseen() { rm -f "$SEEN-$1"; }

# All Flux objects -> flux.raw, or the reason in FLUX_ERR. kubectl refuses the whole list when the
# cluster lacks one type of it, so only the types whose CRDs exist are asked for. "No such type"
# after that is a failure like any other
read_flux() {
  local rc types t n=0
  FLUX_ERR=""
  MISSING=""
  asked=$(date +%s)
  # shellcheck disable=SC2086
  timeout $TO $KC get crd $FLUX_TYPES --ignore-not-found -o name > "$RDIR/crd" 2> "$RDIR/flux.err"; rc=$?
  if [ $rc -eq 0 ]; then
    types=$(sed -n 's#^customresourcedefinition[^/]*/##p' "$RDIR/crd" | paste -sd, -)
    if [ -z "$types" ]; then echo '{"items":[]}' > "$RDIR/flux.raw"; return; fi
    timeout $TO $KC get "$types" -A -o json > "$RDIR/flux.raw" 2> "$RDIR/flux.err"; rc=$?
    [ $rc -eq 0 ] || FLUX_ERR=$(why $rc "$RDIR/flux.err")
    return
  fi
  if ! grep -q "(Forbidden)" "$RDIR/flux.err"; then FLUX_ERR=$(why $rc "$RDIR/flux.err"); return; fi
  # No right to read CRDs: type by type, a missing one is skipped if the server is ready
  api_ready
  if [ $READY = 1 ]; then FLUX_ERR=$NOT_READY; return; fi
  rm -f "$RDIR"/part.*
  for t in $FLUX_TYPES; do
    n=$((n + 1))
    timeout $TO $KC get "$t" -A -o json > "$RDIR/part.$n" 2> "$RDIR/flux.err"; rc=$?
    [ $rc -ne 0 ] || continue
    rm -f "$RDIR/part.$n"
    if ! grep -q "have a resource type" "$RDIR/flux.err"; then FLUX_ERR=$(why $rc "$RDIR/flux.err"); return; fi
    [ $READY = 0 ] || MISSING="$MISSING $t"
  done
  python3 - "$RDIR"/part.* > "$RDIR/flux.raw" 2> "$RDIR/flux.err" <<'PARTS_EOF' || FLUX_ERR="unreadable answer of kubectl"
import io, json, os, sys
out = []
for p in sys.argv[1:]:
    if os.path.exists(p):  # the pattern itself when there is no part
        with io.open(p, encoding="utf-8", errors="replace") as f:
            out += json.load(f)["items"]
print(json.dumps({"items": out}))
PARTS_EOF
}

# flux.raw -> flux.new, the list for the panel. ASCII on output and UTF-8 on input whatever the
# locale: a unit has none, and Python 3.6 then fails on any other character
parse_flux() {
  timeout $TO python3 - "$RDIR/flux.raw" > "$RDIR/flux.new" 2> "$RDIR/flux.err" <<'FLUX_EOF' || FLUX_ERR="unreadable answer of kubectl: $(tail -n 1 "$RDIR/flux.err" | head -c 200)"
import io, json, sys
with io.open(sys.argv[1], encoding="utf-8", errors="replace") as f:
    items = json.load(f)["items"]
out = []
for i in items:
    m = i.get("metadata") or {}
    conds = (i.get("status") or {}).get("conditions") or []
    ready = next((c for c in conds if c.get("type") == "Ready"), None)
    if not ready:
        continue
    ns = m.get("namespace", "")
    nm = m.get("name", "")
    out.append({
        "kind": i.get("kind", ""),
        "where": f"{ns}/{nm}",
        "ready": ready.get("status") == "True",
        # the reason is what an engineer reads first: GitOperationFailed says "credentials",
        # BuildFailed says "manifests" - very different mornings
        "reason": str(ready.get("reason") or "")[:60],
        "message": str(ready.get("message") or "")[:200],
    })
print(json.dumps(out))
FLUX_EOF
}

# What the last pass left in $OUT, for the reads that fail now. A file that is missing or broken
# holds nothing
prev_flux() { # -> flux.prev and "<time> <number of objects>"
  python3 - "$OUT" "$RDIR/flux.prev" <<'PREV_EOF'
import io, json, sys
try:
    with io.open(sys.argv[1], encoding="utf-8", errors="replace") as f:
        doc = json.load(f)
    flux, ts = doc["flux"], int(doc["flux_ts"])
except Exception:
    flux, ts = [], 0
if not isinstance(flux, list) or ts <= 0:
    flux, ts = [], 0
with open(sys.argv[2], "w") as f:
    json.dump(flux, f)
print(ts, len(flux))
PREV_EOF
}
known_dates() { # is there anything from secrets in the last result
  python3 - "$OUT" <<'KNOWN_EOF'
import io, json, sys
try:
    with io.open(sys.argv[1], encoding="utf-8", errors="replace") as f:
        items = json.load(f)["items"]
    print(sum(1 for i in items if i.get("kind") in ("secret-cert", "flux-token")))
except Exception:
    print(0)
KNOWN_EOF
}

# Dates from secrets that could not be read now: the last known ones for three days, then none, but
# the kind is named as lost, so that the panel does not take their absence for "all is well".
# state of secret-cert, state of flux-token (ok | err | wait - read, but a new token has no date yet)
# -> kept.json, read.json and "<time of the oldest good read or 0> <dates kept> <kinds lost>"
# A worker names a lost kind once: it may have been a control plane node, and will never read it again
carry() {
  python3 - "$OUT" "$RDIR" "$(date +%s)" "$DROP_MAX" "$CP" "$1" "$2" <<'CARRY_EOF'
import io, json, sys
out, rdir, now, drop = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
try:
    with io.open(out, encoding="utf-8", errors="replace") as f:
        doc = json.load(f)
    items = [i for i in doc["items"] if isinstance(i, dict)]
except Exception:
    doc, items = {}, []
was_read = doc.get("read") if isinstance(doc.get("read"), dict) else {}
was_lost = doc.get("lost") if isinstance(doc.get("lost"), list) else []
kept, read, lost, since = [], {}, [], []
try:
    with open(rdir + "/use") as f:
        read["use"] = int(f.read())
except Exception:   # secrets were not read: the time of the last answer about their usage stays
    if isinstance(was_read.get("use"), int):
        read["use"] = was_read["use"]
for kind, state in zip(("secret-cert", "flux-token"), sys.argv[6:]):
    if state != "err":
        read[kind] = now
        if state == "wait":
            lost.append(kind)
        continue
    mine = [i for i in items if i.get("kind") == kind]
    # before 0.7 the only time in the file is that of the last full pass
    at = was_read.get(kind) or doc.get("ts")
    read[kind] = at = at if isinstance(at, int) and 0 < at <= now else now
    if not mine and kind not in was_lost:
        continue
    since.append(at)
    if now - at > drop or not mine:
        lost.append(kind)
    else:
        kept += mine
named = lost if sys.argv[5] == "1" or not since else []
for name, data in (("kept.json", kept), ("read.json", {"read": read, "lost": named})):
    with open(rdir + "/" + name, "w") as f:
        f.write(json.dumps(data)[1:-1])
print(min(since) if since else 0, len(kept), ",".join(lost))
CARRY_EOF
}

# Releases of Helm are left out: there are no certificates or tokens in them, and they are most of
# the volume (6000 secrets, 2000 of them releases: 170 MB and 11-15 s with them, 10 MB and 2-3 s without)
read_secrets() { # -> SEC, or the reason in CERT_ERR
  local rc
  CERT_ERR=""
  SEC=$(timeout $SLOW $KC get secrets -A -o json --field-selector 'type!=helm.sh/release.v1' 2>"$RDIR/sec.err"); rc=$?
  [ $rc -eq 0 ] || CERT_ERR=$(why $rc "$RDIR/sec.err" $SLOW)
}

if [ -n "$KC" ] && have python3; then
  # Sources carry the URL and the name of the secret with the credentials; the secrets hold the
  # token itself; the resources hold the Ready state. Three cheap reads, one pass.
  # The quick pass takes only the last of the three: reading every secret in the cluster and
  # asking the forge about token expiry has no business running every five minutes.
  SEC=''
  ING=''
  USE=''
  read_flux
  [ -n "$FLUX_ERR" ] || parse_flux
  answer=""   # an answer that may be that of a server still starting
  if [ -z "$FLUX_ERR" ]; then
    if [ "$(head -c 2 "$RDIR/flux.new")" = "[]" ]; then answer=empty; else answer=$MISSING; fi
  fi
  if [ -n "$answer" ]; then
    last=$(prev_flux) || die "the last result could not be read"
    [ "${last#* }" -gt 0 ] || answer=""   # there were no objects, nothing to lose
  fi
  if [ "$answer" = empty ]; then
    api_ready
    if [ $READY = 0 ]; then   # ask once more, a server that is ready
      answer=""
      read_flux
      [ -n "$FLUX_ERR" ] || parse_flux
    elif [ $READY = 1 ]; then answer=""; FLUX_ERR=$NOT_READY
    fi
  fi
  if [ -z "$answer" ]; then unseen flux
  elif ! confirmed flux "$answer"; then FLUX_ERR=$NOT_READY
  fi
  if [ -z "$FLUX_ERR" ]; then
    mv -f "$RDIR/flux.new" "$FLUX" || die "cannot write to $RDIR"
    FLUX_TS=$asked
  fi

  if [ "$FLUX_ONLY" = 0 ]; then
  read_secrets
  answer=""
  if [ -z "$CERT_ERR" ] && printf '%s' "$SEC" | grep -Eq '"items": *\[\]'; then
    last=$(known_dates) || die "the last result could not be read"
    if [ "$last" -gt 0 ]; then
      api_ready
      if [ $READY = 0 ]; then read_secrets
      elif [ $READY = 1 ]; then CERT_ERR=$NOT_READY
      else answer=empty; fi
    fi
  fi
  if [ -z "$answer" ]; then unseen secrets
  elif ! confirmed secrets "$answer"; then CERT_ERR=$NOT_READY
  fi
  if [ -z "$CERT_ERR" ]; then
    # Which TLS secrets something points at: an expired secret nobody uses is most likely just
    # forgotten, and the panel does not alert on it. Ingress spec.tls[].secretName, Gateway API
    # certificateRefs, Traefik IngressRoute tls.secretName, pod volumes and env (hubble and webhooks
    # mount their certificates and have no Ingress at all). Empty when a read failed - "unknown",
    # not "unused"
    ING=$(timeout $TO $KC get ingresses -A -o json 2>/dev/null || true)
    api_ready || true
    for r in gateways.gateway.networking.k8s.io ingressroutes.traefik.io ingressroutetcps.traefik.io \
             ingressroutes.traefik.containo.us ingressroutetcps.traefik.containo.us pods; do
      USE="$USE
---
$(kget "$r")"
    done
    # a type that is missing on a server we cannot ask whether it is ready
    if [ $READY != 2 ] || [ ! -s "$RDIR/missing" ]; then unseen use
    elif ! confirmed use "$(cat "$RDIR/missing")"; then ING=''; USE=''
    fi
  fi

  # The sources and their secrets are among the objects already read
  if [ -n "$FLUX_ERR$CERT_ERR" ]; then TOKEN_ERR=${FLUX_ERR:-$CERT_ERR}
  else
  { cat "$RDIR/flux.raw"; printf '\n---\n%s\n' "$SEC"; } | timeout $SLOW python3 -c '
import base64, hashlib, json, os, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

os.umask(0o077)
OUT, RDIR, DROP = sys.argv[1], sys.argv[2], int(sys.argv[3])
NOW = int(time.time())
DEADLINE = time.time() + 40  # for all forges together, the limit of the whole step is 60

raw = sys.stdin.read().split("\n---\n")
sources = json.loads(raw[0] or "{}") or {}
secrets = json.loads(raw[1] or "{}") or {}

# secrets by namespace/name, so a source can find its own without a second API call
by_name = {}
for s in secrets.get("items", []):
    m = s.get("metadata") or {}
    by_name[(m.get("namespace"), m.get("name"))] = s


def run(cmd, timeout=12, data=None):
    try:
        return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, input=data)
    except Exception:
        return None


def load(path):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save(path, data):
    try:
        with open(path + ".tmp", "w") as f:
            os.chmod(path + ".tmp", 0o600)
            json.dump(data, f)
        os.replace(path + ".tmp", path)
    except Exception:
        pass


# A token goes only to the host it went to the first time: whoever may edit a GitRepository
# but not read its secret would otherwise point its url at a server of their own and get the
# token. Kept by secret, root only
PIN = "/var/lib/kervax/kubeexpiry-hosts.json"
pins = load(PIN)
pins_new = dict(pins)

# The date a token was last known to have, by secret, with a salted hash of the token: the date
# never changes for one token, so it stays valid until the token is replaced. Root only
KNOWN = "/var/lib/kervax/kubeexpiry-tokens.json"
known = load(KNOWN)
salt = str(known.get("salt") or "") or os.urandom(16).hex()
dates = known.get("tokens") if isinstance(known.get("tokens"), dict) else {}
dates_new = {}
# the first run with this file, or a damaged one: the dates of the last result, for whatever token
# is there
last = {}
if not isinstance(known.get("tokens"), dict):
    for i in load(OUT).get("items") or []:
        if isinstance(i, dict) and i.get("kind") == "flux-token":
            last[i.get("where")] = i.get("expires")


def to_ts(stamp):
    p = run(["date", "-d", stamp, "+%s"], 10)
    try:
        return int((p.stdout or b"").strip() or 0) or None
    except Exception:
        return None


def forge_expiry(token, host):
    """Ask the forge that hosts this source when its token expires.

    The host comes from the source URL, so a self-hosted GitLab is asked about its own token
    rather than gitlab.com. The token is used for this one request only.
    -> ("date", when), ("none", "") - it does not expire or the forge does not say,
    ("refused", HTTP status) - the token is not accepted, ("silent", why) - no usable answer
    """
    base = f"https://{host}"
    # the header goes on stdin (-H @-): on the command line every user of the node sees it in ps
    cmd = ["curl", "-sS", "--connect-timeout", "5", "-m", "8", "-w", "\n%{http_code}", "-H", "@-"]
    gitlab = token.startswith(("glpat-", "gldt-"))
    if gitlab:
        # project access tokens answer here too: they belong to a project bot user
        p = run(cmd + [f"{base}/api/v4/personal_access_tokens/self"],
                data=("PRIVATE-TOKEN: " + token + "\n").encode())
    else:
        api = "https://api.github.com" if host.endswith("github.com") else f"{base}/api/v3"
        p = run(cmd + ["-o", "/dev/null", "-D", "-", f"{api}/user"],
                data=("Authorization: Bearer " + token + "\n").encode())
    if p is None or p.returncode:
        return "silent", "curl exit status %s" % (p.returncode if p else "unknown")
    body, _, code = (p.stdout or b"").decode(errors="replace").rpartition("\n")
    if code in ("401", "403"):
        return "refused", code
    if code != "200":
        return "silent", "HTTP " + code
    stamp = None
    if gitlab:
        try:
            stamp = json.loads(body).get("expires_at")
        except Exception:
            return "silent", "not an answer of GitLab"
    else:
        for line in body.splitlines():
            if line.lower().startswith("github-authentication-token-expiration:"):
                stamp = line.split(":", 1)[1].strip()
    if not stamp:
        return "none", ""
    ts = to_ts(stamp)
    return ("date", ts) if ts else ("silent", "unreadable date")


jobs = []   # (secret, url, source, token, its hash)
seen = set()
for src in sources.get("items", []):
    meta = src.get("metadata") or {}
    spec = src.get("spec") or {}
    ns = meta.get("namespace", "")
    ref = (spec.get("secretRef") or {}).get("name")
    url = spec.get("url") or ""
    if not ref:
        continue
    sec = by_name.get((ns, ref))
    if not sec:
        continue
    key = (ns, ref, url)
    if key in seen:
        continue
    seen.add(key)
    data = sec.get("data") or {}
    for field in ("password", "token", "bearerToken"):
        raw_val = data.get(field)
        if not raw_val:
            continue
        try:
            token = base64.b64decode(raw_val).decode("utf-8", "replace").strip()
        except Exception:
            continue
        kind = src.get("kind", "source")
        name = meta.get("name", "")
        jobs.append((f"{ns}/{ref}", url, f"{kind} {name}", token,
                     hashlib.sha256((salt + token).encode()).hexdigest()[:16]))
        break

# One thread per forge: the one that does not answer costs its own tokens 8 seconds, not the rest
answers = {}   # (secret, url) -> answer
by_host = {}
for secret, url, _, token, _ in jobs:
    host = urlsplit(url).netloc.split("@")[-1]
    if not host or not token.startswith(("glpat-", "gldt-", "ghp_", "github_pat_", "gho_")):
        answers[secret, url] = ("none", "")
    elif pins.get(secret, host) != host:
        answers[secret, url] = ("silent", "the token was first used with another host, see " + PIN)
    else:
        pins_new[secret] = host
        by_host.setdefault(host, []).append((secret, url, token))


def ask_host(host):
    done, down = {}, None
    for secret, url, token in by_host[host]:
        if token not in done:
            if down is None and time.time() > DEADLINE:
                down = ("silent", "no time left")
            done[token] = down or forge_expiry(token, host)
            if done[token][0] == "silent" and done[token][1].startswith("curl"):
                down = done[token]
        answers[secret, url] = done[token]


if by_host:
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(ask_host, sorted(by_host)))

rows, notes, lost = [], [], False
for secret in sorted({j[0] for j in jobs}):
    mine = [(j, answers[j[0], j[1]]) for j in jobs if j[0] == secret]
    got = [("flux-token", secret, a[1], j[2]) for j, a in mine if a[0] == "date"]
    fp = mine[0][0][4]
    old = dates.get(secret) if isinstance(dates.get(secret), dict) else None
    if got:
        rows += got
        dates_new[secret] = {"fp": fp, "exp": min(r[2] for r in got)}
        continue
    # refused says more than silence
    job, (what, detail) = min((m for m in mine if m[1][0] != "none"), key=lambda m: m[1][0], default=(None, ("none", "")))
    if what == "none":
        continue
    exp = last.get(secret) if old is None else old.get("exp") if old.get("fp") == fp else None
    if exp:
        rows.append(("flux-token", secret, exp, job[2] + (", HTTP 401" if detail == "401" else "")))
        dates_new[secret] = {"fp": fp, "exp": exp}
        if what == "silent":
            notes.append(f"wait the token of {secret} was not checked, the known date is kept: {detail}")
        else:
            notes.append(f"info the token of {secret} is not accepted, the known date is kept: HTTP {detail}")
    elif old is not None:
        # another token, about which nothing is known yet: not the same as "all is well"
        since = old.get("new") or NOW
        if NOW - since < DROP:
            dates_new[secret] = dict(old, new=since)
            lost = True
            notes.append(f"wait the new token of {secret} was not checked: {detail}")

print("\n".join(f"{k}\t{w}\t{t}\t{n}" for k, w, t, n in rows))
with open(RDIR + "/tokens.log", "w") as f:
    f.write("".join(n + "\n" for n in notes))
if lost:
    open(RDIR + "/tokens.lost", "w").close()
if pins_new != pins:
    save(PIN, pins_new)
known_new = {"salt": salt, "tokens": dates_new}
if known_new != known:
    save(KNOWN, known_new)
' "$OUT" "$RDIR" "$DROP_MAX" >> "$ROWS" 2>/dev/null || TOKEN_ERR="the check failed or took over $SLOW seconds"
  if [ -z "$TOKEN_ERR" ] && [ -s "$RDIR/tokens.log" ]; then
    while read -r what note; do
      say "$note"
      [ "$what" != wait ] || TOKEN_WAIT=1
    done < "$RDIR/tokens.log"
  fi
  fi

  # TLS certificates in secrets (cert-manager, ingress, Flux mTLS): the date is inside the
  # certificate, no network call needed. The fingerprint tells a renewed certificate from the old
  # one: the panel's "do not watch" mark holds only for the certificate it was set on.
  [ -n "$CERT_ERR" ] || printf '%s\n---\n%s%s\n' "$SEC" "$ING" "$USE" | timeout $SLOW python3 -c '
import base64, io, json, subprocess, sys, time
raw = sys.stdin.read().split("\n---\n")
data = json.loads(raw[0])
OUT, RDIR, DROP = sys.argv[1], sys.argv[2], int(sys.argv[3])


def items(text):
    try:
        d = json.loads(text) if text.strip() else None
    except Exception:
        return None
    return d.get("items") if isinstance(d, dict) and isinstance(d.get("items"), list) else None


# secrets something points at: Ingress, Gateway, IngressRoute(TCP) of both Traefik groups, pods.
# None - one of the reads failed, usage unknown
# (the reads go in this order, kubectl does not always fill kind of a list item)
KINDS = ["Ingress", "Gateway", "IngressRoute", "IngressRouteTCP", "IngressRoute", "IngressRouteTCP", "Pod"]
lists = [items(x) for x in raw[1:]]
used = None if len(lists) < len(KINDS) or any(x is None for x in lists) else set()
for kind, i in [] if used is None else [(k, i) for k, x in zip(KINDS, lists) for i in x]:
    ns = (i.get("metadata") or {}).get("namespace", "")
    spec = i.get("spec") or {}
    names = []
    if kind == "Ingress":
        names = [t.get("secretName") for t in spec.get("tls") or []]
    elif kind == "Gateway":
        for li in spec.get("listeners") or []:
            for ref in (li.get("tls") or {}).get("certificateRefs") or []:
                if (ref.get("kind") or "Secret") == "Secret" and ref.get("name"):
                    used.add((ref.get("namespace") or ns) + "/" + ref["name"])
    elif kind in ("IngressRoute", "IngressRouteTCP"):
        names = [(spec.get("tls") or {}).get("secretName")]
    elif kind == "Pod":
        for v in spec.get("volumes") or []:
            names.append((v.get("secret") or {}).get("secretName"))
            for src in (v.get("projected") or {}).get("sources") or []:
                names.append((src.get("secret") or {}).get("name"))
        for c in (spec.get("containers") or []) + (spec.get("initContainers") or []):
            names += [(e.get("secretRef") or {}).get("name") for e in c.get("envFrom") or []]
            names += [((e.get("valueFrom") or {}).get("secretKeyRef") or {}).get("name") for e in c.get("env") or []]
    used.update(ns + "/" + n for n in names if n)
# Usage unknown now: what was known of the same certificate stays, or an expired secret nobody uses
# would raise an alert each time. For as long as the dates themselves, then it is unknown
was, use_ts = {}, int(time.time())
if used is None:
    try:
        with io.open(OUT, encoding="utf-8", errors="replace") as f:
            doc = json.load(f)
        at = (doc.get("read") or {}).get("use") or doc["ts"]
        if 0 <= use_ts - at <= DROP:
            was = {(i.get("where"), i["fp"]): i["ingress"] for i in doc["items"]
                   if i.get("kind") == "secret-cert" and i.get("fp") and "ingress" in i}
        use_ts = int(at)
    except Exception:
        was, use_ts = {}, 0
rows = []
for s in data["items"]:
    if s.get("type") != "kubernetes.io/tls":
        continue
    m = s.get("metadata") or {}
    blob = (s.get("data") or {}).get("tls.crt")
    if not blob:
        continue
    try:
        pem = base64.b64decode(blob)
        p = subprocess.run(["openssl", "x509", "-noout", "-enddate", "-fingerprint", "-sha256"], input=pem,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        lines = p.stdout.decode().splitlines()
        end = next((x[9:] for x in lines if x.startswith("notAfter=")), "")
        fp = next((x.split("=", 1)[1] for x in lines if "Fingerprint=" in x), "")
        if not end:
            continue
        d = subprocess.run(["date", "-d", end, "+%s"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        ts = int((d.stdout or b"").strip() or 0)
    except Exception:
        continue
    if ts:
        where = m.get("namespace", "") + "/" + m.get("name", "")
        fp = fp.replace(":", "").lower()[:16]
        ing = was.get((where, fp)) if used is None else where in used
        ing = "" if ing is None else "1" if ing else "0"
        rows.append(("secret-cert", where, ts, "tls.crt", fp, ing))
print("\n".join("\t".join(map(str, r)) for r in rows))
with open(RDIR + "/use", "w") as f:
    f.write(str(use_ts))
' "$OUT" "$RDIR" "$DROP_MAX" >> "$ROWS" 2>/dev/null || CERT_ERR="the check failed or took over $SLOW seconds"
  fi   # /FLUX_ONLY = 0: secrets and the forge
elif [ -z "$KC" ] && have k0s; then
  FLUX_ERR="k0s is not running"
  [ "$FLUX_ONLY" = 1 ] || { CERT_ERR=$FLUX_ERR; TOKEN_ERR=$FLUX_ERR; }
fi

if [ -s "$ROWS" ]; then
  while IFS=$'\t' read -r k w ts n fp ing; do
    [ -n "${ts:-}" ] && add "$k" "$w" "$ts" "$n" "${fp:-}" "${ing:-}"
  done < "$ROWS"
fi
rm -f "$ROWS" "$ROWS.err"

# The read failed: what was known stays, Flux state with the time it was read. Changing nothing beats
# erasing a real report of a broken delivery or an expiring certificate because of one failed read.
FLUX_N=0   # objects in the state that is kept
SINCE=0    # last good read of the dates that are kept or given up
KEPT_N=0
LOST=''    # kinds given up
echo '"read": {}, "lost": []' > "$RDIR/read.json" || die "cannot write to $RDIR"
if have python3; then
  if [ -n "$FLUX_ERR" ]; then
    last=$(prev_flux) || die "the last result could not be read"
    FLUX_N=${last#* }
    # an empty state of a worker means nothing: helpers before 0.7 wrote it after every failed read
    if [ "$FLUX_N" -gt 0 ] || { [ "$CP" = 1 ] && [ "${last% *}" -gt 0 ]; }; then
      FLUX_TS=${last% *}
      mv -f "$RDIR/flux.prev" "$FLUX" || die "cannot write to $RDIR"
    fi
  fi
  if [ "$FLUX_ONLY" = 0 ]; then
    cert=ok; token=ok
    [ -z "$CERT_ERR" ] || cert=err
    if [ -n "$TOKEN_ERR" ]; then token=err; elif [ -e "$RDIR/tokens.lost" ]; then token="wait"; fi
    last=$(carry "$cert" "$token") || die "the last result could not be read"
    read -r SINCE KEPT_N LOST <<< "$last"
    [ "$KEPT_N" = 0 ] || ITEMS="$ITEMS${ITEMS:+,}$(cat "$RDIR/kept.json")"
  fi
fi

# 75 (EX_TEMPFAIL) is a success for the units: a restart of the API server is not a broken helper.
# Not for the panel's "check again": it must not take the kept state for a fresh one. A long failure
# of Flux state is told by the quick unit alone, the hourly one would stay failed long after the API is
# back; that one tells about dates from secrets not read for three hours. Right after a boot everything
# is old because the node was off. A worker that never read anything has
# nothing to say, on a control plane node the reason goes to the journal
finish() {
  local age=0 dates_age=0 up
  [ -n "$FLUX_ERR$CERT_ERR$TOKEN_ERR" ] || [ "$TOKEN_WAIT" = 1 ] || exit 0
  if [ "$CP" = 0 ] && [ -z "$FLUX_TS" ] && [ "$KEPT_N" = 0 ] && [ -z "$LOST" ]; then exit 0; fi
  if [ -n "$FLUX_ERR" ] && [ -z "$FLUX_TS" ]; then say "Flux state not read, it never was: $FLUX_ERR"
  elif [ -n "$FLUX_ERR" ]; then
    age=$(( $(date +%s) - FLUX_TS ))
    say "Flux state not read, the one from ${age}s ago is kept: $FLUX_ERR"
  fi
  [ -z "$CERT_ERR" ] || say "certificates in secrets not read: $CERT_ERR"
  [ -z "$TOKEN_ERR" ] || say "tokens of Flux sources not read: $TOKEN_ERR"
  if [ "$SINCE" -gt 0 ]; then
    dates_age=$(( $(date +%s) - SINCE ))
    say "dates from secrets are ${dates_age}s old, kept: $KEPT_N, given up: ${LOST:-none}"
  fi
  up=$(cut -d. -f1 /proc/uptime 2>/dev/null)
  if [ "$FLUX_ONLY" = 1 ] && [ "$FLUX_N" -gt 0 ] && [ "$age" -gt "$LOST_MAX" ] \
     && [ "${up:-0}" -gt "$LOST_MAX" ]; then exit 1; fi
  if [ "$dates_age" -gt "$DATES_MAX" ] && [ "${up:-0}" -gt "$DATES_MAX" ]; then exit 1; fi
  exit 75
}

if [ "$FLUX_ONLY" = 1 ]; then
  have python3 || exit 0   # Flux is never read on such a node, by either pass
  [ -z "$FLUX_ERR" ] || finish
  # Keep the dates from the last full pass, replace only the Ready state
  python3 - "$OUT" "$TMP" "$FLUX" "${FLUX_TS:-0}" <<'MERGE_EOF' || die "Flux state could not be merged into $OUT"
import io, json, sys, time
out, tmp, flux, ts = sys.argv[1:]
try:
    with io.open(out, encoding="utf-8", errors="replace") as f:
        doc = json.load(f)
    doc.setdefault("items", [])
except Exception:
    doc = {"items": []}
doc.setdefault("ts", int(time.time()))
with open(flux) as f:
    doc["flux"] = json.load(f)
doc["flux_ts"] = int(ts)
with open(tmp, "w") as f:
    json.dump(doc, f)
MERGE_EOF
else
  # printf is a builtin: its arguments have no limit
  printf '{"ts":%s,"items":[%s],"flux":%s,"flux_ts":%s,%s}\n' \
    "$(date +%s)" "$ITEMS" "$(cat "$FLUX")" "${FLUX_TS:-0}" "$(cat "$RDIR/read.json")" > "$TMP" || die "cannot write $TMP"
fi
chmod 0644 "$TMP" && mv -f "$TMP" "$OUT" || die "cannot write $OUT"
# no block where Flux state was never read: the panel then judges by the reports alone, as before
if [ -n "$FLUX_TS" ]; then
  printf '{"v":1,"ts":%s}\n' "$FLUX_TS" > "$BLOCK.tmp.$$" && chmod 0644 "$BLOCK.tmp.$$" \
    && mv -f "$BLOCK.tmp.$$" "$BLOCK" || die "cannot write $BLOCK"
fi
if [ "$FLUX_ONLY" = 0 ]; then
  if [ "$SINCE" -gt 0 ] || [ -n "$LOST" ]; then
    lost=""
    [ -z "$LOST" ] || lost="\"${LOST//,/\",\"}\""
    printf '{"v":1,"ts":%s,"since":%s,"lost":[%s]}\n' "$(date +%s)" "$SINCE" "$lost" > "$DATES.tmp.$$" \
      && chmod 0644 "$DATES.tmp.$$" && mv -f "$DATES.tmp.$$" "$DATES" || die "cannot write $DATES"
  elif { [ -n "$KC" ] && [ -z "$CERT_ERR$TOKEN_ERR" ]; } || [ -n "$(find "$DATES" -mmin +2880 2>/dev/null)" ]; then
    # Nothing is lost any more. Without a good read the last block stays for two days: the panel stops
    # trusting it after one and closes the alert without calling it a recovery
    rm -f "$DATES"
  fi
fi
finish
HELPER_EOF
chmod 0755 "$HELPER.new" && mv -f "$HELPER.new" "$HELPER"
chmod 0755 "$HELPER"; chown root:root "$HELPER"

cat > /etc/systemd/system/kervax-kube-expiry.service <<EOF
[Unit]
Description=Kervax: collect Kubernetes and Flux expiry dates
[Service]
Type=oneshot
ExecStart=$HELPER
# the API server or a forge did not answer, what was known is kept: a failure only when it lasts (exit 1)
SuccessExitStatus=75
EOF
cat > /etc/systemd/system/kervax-kube-expiry.timer <<'EOF'
[Unit]
Description=Kervax: refresh Kubernetes and Flux expiry dates
[Timer]
OnBootSec=5min
# Certificates and tokens move slowly, so hourly is frequent enough - and it keeps the
# requests to the forge down to a couple of dozen a day.
OnUnitActiveSec=1h
Persistent=true
[Install]
WantedBy=timers.target
EOF

cat > /etc/systemd/system/kervax-kube-flux.service <<EOF
[Unit]
Description=Kervax: refresh Flux Ready state (quick pass)
[Service]
Type=oneshot
ExecStart=$HELPER --flux-only
# the API server did not answer, the last state is kept: a failure only when it lasts (exit 1)
SuccessExitStatus=75
EOF
cat > /etc/systemd/system/kervax-kube-flux.timer <<'EOF'
[Unit]
Description=Kervax: refresh Flux Ready state every few minutes
[Timer]
OnBootSec=6min
# Ready state is the half that moves fast: a stopped delivery should be seen within minutes,
# and a repaired one should stop being reported just as fast. This pass touches no secrets and
# makes no outside calls, so it is cheap enough to run often.
OnUnitActiveSec=5min
Persistent=true
[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now kervax-kube-expiry.timer >/dev/null 2>&1 || true
systemctl enable --now kervax-kube-flux.timer >/dev/null 2>&1 || true
# the first collection right away, in the background: on a node with dozens of containers it
# takes minutes, and the installer (ansible waits 120 seconds) must not wait for it
systemctl start --no-block kervax-kube-expiry.service >/dev/null 2>&1 || true

echo "$KERVAX_SETUP_VERSION" > "$STATE_DIR/versions/kubeexpiry-setup.ver"
chmod 0644 "$STATE_DIR/versions/kubeexpiry-setup.ver"
echo "✓ kubeexpiry-setup: $OUT (dates hourly, Flux state every 5 min)."
