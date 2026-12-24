#!/usr/bin/env bash
# Kervax: the domains served by host and container web servers (nginx, apache) for the
# Services section. The unprivileged agent (kervax) cannot read configs, and docker exec is
# blocked by its own proxy, so a root helper dumps `nginx -T` on a timer (plus `docker exec`
# straight into nginx containers, bypassing the proxy; plus apache -S; plus Traefik Host()
# labels) and writes /var/lib/kervax/web-sites.json. The agent ONLY READS that file.
# Installed by the ansible playbook. Route domains only (server_name / namevhost), without
# secrets or config contents.
set -euo pipefail

# 0.21: a log shared by several sites is split by domain when its log_format has $host (or
#       $http_host, $server_name): the map gets the format as a 4th column, the counter takes the
#       domain out of every line by that format and reports requests and 5xx per domain
# 0.22: the domain is found in docker json logs of tab-separated formats (docker writes the tab
#       as \u0009), and a log_format in double quotes with \" inside keeps its $host
# 0.23: the configs are tested every 15 minutes (nginx -t on the host and in nginx containers,
#       apachectl -t, caddy validate for a Caddyfile, haproxy -c) -> report.d/web-config.json:
#       a config that fails the test takes the sites down at the next reload or restart
# 0.24: the certificates nginx serves (ssl_certificate on the host and in nginx containers):
#       expiry date and names -> report.d/web-certs.json, plus whether certbot renews them.
#       Public sites are watched by monitors, sites behind an allowlist are not
# 0.25: certbot installed from snap renews through snap.certbot.renew.timer: it counts as the
#       timer (and a failed snap.certbot.renew.service as failed), not as renewal not set up
# 0.26: why nginx answers 502/504: the error log lines about the upstream (refused, timed out,
#       no live upstreams, socket queue full, no socket file, reset, prematurely closed...) are
#       counted per upstream address and kind -> "up" of the log in web-rate.json. A docker
#       address becomes the container name, a pod address the ingress upstream name. The
#       error log of the host nginx goes to the map as a 5th column and is read once a minute
#       too, split between the sites by its "server:" field
# 0.27: whom nginx (host, containers, pods with ingress-nginx), Caddy and Traefik believe about
#       the client address: real_ip_header + set_real_ip_from, trusted_proxies, forwardedHeaders
#       -> report.d/web-realip.json. Trust in anyone plus 80/443 open past Cloudflare means the
#       allow/deny lists open to a forged CF-Connecting-IP or X-Forwarded-For
# 0.28: a 503 that ingress-nginx answers itself (empty $upstream_addr right after
#       [ns-svc-port]) is the "noep" kind of "up": the service has no ready pods. With
#       "limiting requests" lines in the same stream it is "limit" (limit_req) instead. The
#       upstream name gets the namespace, service, Ingress and hosts from the controller's
#       nginx.conf, so the alert names the service instead of all domains of the controller
# 0.29: the config test repeats the running server instead of fixed paths: the config, adapter
#       and envfile (caddy), -c/-p/-e (nginx), -f/-C (haproxy) come from the command line of the
#       process, the environment from its /proc/<pid>/environ (an entrypoint that computes
#       {$VAR} before exec caddy no longer makes a working Caddyfile "fail"). The values go to
#       docker exec through the environment, not argv. No server process - no verdict
# 0.30: the sixth map column says whether nginx log_format ends in $http_x_forwarded_for.
#       autoban uses it to distinguish a real final X-Forwarded-For field from User-Agent.
# 0.31: the command line and environment of the server are read without mapfile -d (bash 4.4):
#       on bash 4.2 (CentOS 7) the configuration test never ran
# 0.41: the config test took the program and its arguments from the command line of a process called
# nginx, caddy or haproxy, whoever had started it, and ran them as root of the host. Such a process is
# tested as its own user now, one of root goes first, and in a container only one of root or of the
# container's own user counts. The environment of the server no longer passes through programs of root:
# docker exec gets it as a file (docker before 20.10 cannot - no verdict for caddy and haproxy there).
# 0.40: the map "ingress-nginx upstream -> service, Ingress, hosts", the names of containers and the
# domains of an error log were arguments of awk, and Linux limits one to 128 KB: in a cluster with
# some 800 Ingress paths awk did not start and the reasons of 5xx were lost. They go through files.
# 0.39: whether an image has sh was kept per container name for the run: a container created again
# under that name from another image meanwhile got the answer of the old one, and a command meant for
# one container could go to the other. dxe asks for the container id first, keys the answer by it
# and runs the question and the command in the container of that id.
# 0.38: the room a container must have left under its memory limit before anything runs in it was a flat
# 64 MiB: a container limited to 64-128 MiB (a socket proxy, nginx, redis) was never asked. It is a
# quarter of the limit now, 8 MiB at least and 64 MiB at most, on every level; where the OOM killer takes
# the whole cgroup (memory.oom.group, pods) half of it, 16 MiB at least.
# nginx -T, cat of a certificate, the type of a log and the config test went in by docker exec with the
# oom_score_adj of the container; they run under the container's sh now, which asks the OOM killer to
# take them first (dxe; an image without sh gets the command as is: whether it has sh is asked
# once per container and run by docker exec sh -c :, and the command itself runs exactly once.
# Reading docker's message about a missing sh did not work: docker puts it on stdout, and the bare
# command never ran. The config test of an image without sh gives its verdict as before).
# web-rate rebuilt the log map as a background child of its own oneshot unit, systemd stopped it half way when the unit ended, and empty
# web-logs.tsv.tmp.PID files piled up: the rebuild is a unit of its own now (systemctl start --no-block),
# a stopped run removes its scratch files and older leftovers go after an hour. The awk of the log map
# no longer has \" in a regexp, gawk warned about it on every run.
# 0.37: a container skipped for its memory or freeze (0.36) left the log map, and the counter of
# its nginx fell silent; its rows of the last map stay now.
# 0.36: page cache counted as used: a container with a big cache but little else under its limit was
# skipped (122). What the kernel can drop - file pages but shmem/tmpfs - counts as free now. docker exec into
# a container at its memory limit or a frozen one (nginx -T, cat of a certificate, a config test) is
# skipped the same way, with a line in the journal.
# 0.35: the client could go into the memory cgroup of a container at its limit and get the
# container's own process OOM-killed. It goes in only with 64 MiB left under every memory.max
# above it (cgroup v2; v1: never into memory), asks the OOM killer to take it first, and does not
# enter a frozen (paused) cgroup or one /proc/PID/cgroup names twice or with a control character.
# 0.34: without python3 the configs of a container were read by its own sh in its mount and PID
# namespaces only, and that sh stayed in the helper's cgroup: outside the container's device cgroup (a node
# its root made opened there) and its limits. It runs in the cgroup of the process now (cgroup v2, or
# devices, pids and memory of v1), and nothing runs when that cannot be joined.
# Its network namespace is entered too.
# 0.33: without python3 on the host the nginx and traefik configs of a container or a pod were
# not read at all (their domains, real IP settings and ingress hosts were lost): they are read
# inside its own namespaces as its own user then (root of a container as nobody). rootio no longer
# opens a device node or a fifo under a config's name, and expands a pattern in any component.
# 0.32: the nginx configs of a pod (its domains, whom it believes about the client address, the
#       upstream names of ingress-nginx) and the static config of Traefik were read through
#       /proc/PID/root by the host's path walk: an absolute symlink or ".." in a container led
#       root to a file of the host, and what matched went to the report. They are opened inside
#       the process' own root now, by kervax-web-rootio.py: one component at a time with
#       O_NOFOLLOW, a symlink resolved against that root (RESOLVE_IN_ROOT). Without python3 only
#       the files of a server on the host itself are read
KERVAX_SETUP_VERSION=0.41  # MAJOR.MINOR; compared component-wise
KERVAX_SETUP_ALWAYS=1     # safe on any node: the refresh is a no-op without a web server

HELPER_DIR=/lib65/kervax
HELPER="$HELPER_DIR/kervax-web-sites"
RATE="$HELPER_DIR/kervax-web-rate"
STATE_DIR=/var/lib/kervax
OUT="$STATE_DIR/web-sites.json"

if [ "$(id -u)" != 0 ]; then echo "Root required." >&2; exit 1; fi

# The parent /var/lib/kervax is set to 0755 EXPLICITLY (otherwise, under an active umask
# 077, the unprivileged agent cannot enter it and never reads the file — the very bug from
# kube-setup).
install -d -m 0755 "$HELPER_DIR" "$STATE_DIR" "$STATE_DIR/versions" "$STATE_DIR/report.d"

# Files of a server process as the process itself sees them (0.32), for both scripts below
cat > "$HELPER_DIR/kervax-web-rootio.py.new" <<'ROOTIO_EOF'
"""Files and sockets of a process as the process itself sees them, read by root of the host.

Through /proc/PID/root an absolute symlink and ".." in a container are resolved by the kernel from
the root of the host: a container's /etc/nginx/conf.d/x.conf -> /etc/shadow led root to the host's
file. Here every component is opened relative to an already opened directory with O_NOFOLLOW, a
symlink is read and resolved against the process' own root, and ".." never goes above it: what
openat2(RESOLVE_IN_ROOT) does. Nothing of the process is run. Usage:
  cat PID CAP PATH...       each regular file (any component may be a pattern), CAP bytes of it
  sock PID PATH CMD...      runs CMD with @SOCK@ replaced by /proc/self/fd/N of the socket
"""
import fcntl
import fnmatch
import os
import stat
import sys

PROC = os.environ.get("KERVAX_ROOTIO_PROC", "/proc")
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
DIRECTORY = getattr(os, "O_DIRECTORY", 0)
CLOEXEC = getattr(os, "O_CLOEXEC", 0)
OPATH = getattr(os, "O_PATH", 0)
WILD = set("*?[")
if not NOFOLLOW or not DIRECTORY or not OPATH:
    raise SystemExit(1)


def root_fd(pid):
    if not pid.isdigit():
        raise ValueError("bad pid")
    procfd = os.open(PROC, os.O_RDONLY | DIRECTORY | CLOEXEC)
    try:
        pidfd = os.open(pid, os.O_RDONLY | DIRECTORY | NOFOLLOW | CLOEXEC, dir_fd=procfd)
    finally:
        os.close(procfd)
    try:
        # the magic link of the pinned PID directory: a process that is gone makes this fail
        return os.open("root", os.O_RDONLY | DIRECTORY | CLOEXEC, dir_fd=pidfd)
    finally:
        os.close(pidfd)


def parts(path):
    return [x for x in path.split("/") if x]


def resolve(root, path, kind):
    """An fd of path inside root: kind "dir", "file" (a regular one) or "sock" (O_PATH)."""
    stack = [os.dup(root)]
    todo = parts(path)[::-1]
    links = 0
    try:
        while todo:
            name = todo.pop()
            if name == ".":
                continue
            if name == "..":
                if len(stack) > 1:
                    os.close(stack.pop())
                continue
            st = os.stat(name, dir_fd=stack[-1], follow_symlinks=False)
            if stat.S_ISLNK(st.st_mode):
                links += 1
                if links > 40:
                    raise ValueError("too many symlinks")
                target = os.readlink(name, dir_fd=stack[-1])
                if target.startswith("/"):
                    while len(stack) > 1:
                        os.close(stack.pop())
                todo.extend(parts(target)[::-1])
                continue
            if todo or kind == "dir":
                stack.append(os.open(name, os.O_RDONLY | DIRECTORY | NOFOLLOW | CLOEXEC, dir_fd=stack[-1]))
                continue
            # O_PATH first: opening a device node or a fifo is an action of its own, done by
            # root of the host; only a regular file is opened for reading, through its O_PATH fd
            fd = os.open(name, OPATH | NOFOLLOW | CLOEXEC, dir_fd=stack[-1])
            fst = os.fstat(fd)
            ok = (stat.S_ISSOCK(fst.st_mode) if kind == "sock" else stat.S_ISREG(fst.st_mode)) \
                and (fst.st_dev, fst.st_ino) == (st.st_dev, st.st_ino)
            if not ok:
                os.close(fd)
                raise ValueError("not a " + kind)
            if kind == "sock":
                return fd
            try:
                return os.open("/proc/self/fd/%d" % fd, os.O_RDONLY | CLOEXEC)
            finally:
                os.close(fd)
        if kind != "dir":
            raise ValueError("not a " + kind)
        return os.dup(stack[-1])
    finally:
        for fd in stack:
            os.close(fd)


def expand(root, path):
    """Patterns in any component, like the shell: no dot files unless asked for, 256 paths at most."""
    ps = parts(path)
    if not any(WILD & set(x) for x in ps):
        return [path]
    found = [[]]
    for comp in ps:
        if not WILD & set(comp):
            found = [f + [comp] for f in found]
            continue
        more = []
        for f in found:
            try:
                dfd = resolve(root, "/" + "/".join(f), "dir")
            except (OSError, ValueError):
                continue
            try:
                names = sorted(n for n in os.listdir(dfd)
                               if fnmatch.fnmatchcase(n, comp) and (comp.startswith(".") or not n.startswith(".")))
            finally:
                os.close(dfd)
            more.extend(f + [n] for n in names)
            if len(more) >= 256:
                break
        found = more[:256]
    return ["/" + "/".join(f) for f in found]


def cat(pid, cap, paths):
    root = root_fd(pid)
    done = 0
    try:
        for path in paths:
            for one in expand(root, path):
                try:
                    fd = resolve(root, one, "file")
                except (OSError, ValueError):
                    continue
                try:
                    left = cap
                    while left > 0:
                        chunk = os.read(fd, min(65536, left))
                        if not chunk:
                            break
                        os.write(1, chunk)
                        left -= len(chunk)
                    os.write(1, b"\n")
                    done += 1
                finally:
                    os.close(fd)
    finally:
        os.close(root)
    return 0 if done else 1


def sock(pid, path, argv):
    root = root_fd(pid)
    try:
        fd = resolve(root, path, "sock")
    finally:
        os.close(root)
    # inherited by the command; fcntl, not os.set_inheritable: older Pythons fail it on O_PATH
    fcntl.fcntl(fd, fcntl.F_SETFD, 0)
    argv = ["/proc/self/fd/%d" % fd if a == "@SOCK@" else a for a in argv]
    os.execvp(argv[0], argv)


try:
    if sys.argv[1] == "cat":
        sys.exit(cat(sys.argv[2], int(sys.argv[3]), sys.argv[4:]))
    elif sys.argv[1] == "sock" and len(sys.argv) > 4:
        sock(sys.argv[2], sys.argv[3], sys.argv[4:])
    raise ValueError("usage")
except (OSError, ValueError, IndexError):
    sys.exit(1)
ROOTIO_EOF
chmod 0644 "$HELPER_DIR/kervax-web-rootio.py.new" && mv -f "$HELPER_DIR/kervax-web-rootio.py.new" "$HELPER_DIR/kervax-web-rootio.py"
chown root:root "$HELPER_DIR/kervax-web-rootio.py"

# -- refresh script (root, on a timer). Single quotes keep the body literal, no expansion. --
# Written next to the old one and swapped in with mv: bash reads a running script as it goes,
# and rewriting it in place (cat >) made a run that was in progress continue from the same
# byte offset in the new text - a syntax error in the middle of a line and a failed unit.
cat > "$HELPER.new" <<'HELPER_EOF'
#!/usr/bin/env bash
# Collects server_name from host and container nginx plus apache namevhost -> web-sites.json.
set -u
# the journal, whatever a call redirects: why nothing ran in a container (nsx)
exec {NSX_ERR}>&2
OUT=/var/lib/kervax/web-sites.json
TMP="$OUT.tmp.$$"
LOGTMP="/var/lib/kervax/web-logs.tsv.tmp.$$"
# which containers have sh (dxe), root's own mktemp file
DXSH=$(mktemp 2>/dev/null) || DXSH=""
# a run stopped half way (the unit's stop, a SIGTERM) left its empty .tmp.PID files behind, one more
# every time: they go on any exit now, and those of older runs after an hour
trap 'rm -f "$TMP" "$LOGTMP" ${DXSH:+"$DXSH"} /var/lib/kervax/report.d/web-config.json.tmp.$$ /var/lib/kervax/report.d/web-certs.json.tmp.$$ /var/lib/kervax/report.d/web-realip.json.tmp.$$' EXIT
trap 'exit 143' TERM INT HUP
find /var/lib/kervax /var/lib/kervax/report.d -maxdepth 1 -type f \
  \( -name 'web-sites.json.tmp.*' -o -name 'web-logs.tsv.tmp.*' -o -name 'web-config.json.tmp.*' \
     -o -name 'web-certs.json.tmp.*' -o -name 'web-realip.json.tmp.*' \) -mmin +60 -delete 2>/dev/null

# server_name from nginx -T: drop _/localhost/garbage and reduce regexes to a readable form.
# IMPORTANT: quotes are stripped BEFORE the checks — regexes are often written exactly like
# this:
#   server_name "~^(?<sub>.+)\.example\.tech$";
# so the "first character is ~" test missed it, backslashes leaked into the JSON and the
# agent discarded the WHOLE file (that is how all 50+ domains of a node were lost).
# Строго директива server_name: по префиксу ловились и server_name_in_redirect off, и
# server_names_hash_* - у ingress-nginx они стоят в каждом конфиге, и в домены попадало
# "off".
extract_nginx() {
  awk '$1 == "server_name" {
    for (i=2;i<=NF;i++){ g=$i; sub(/;$/,"",g);
      gsub(/^["\047]+|["\047]+$/,"",g);           # strip quotes (\047 = apostrophe)
      if (g=="" || g=="_" || g=="localhost") continue;
      if (g ~ /^[~^]/) {                          # regex: reduce to *.domain.tld
        r=g; sub(/^~/,"",r); sub(/^\^/,"",r); sub(/\$$/,"",r);
        gsub(/\([^)]*\\\.\)\?/,"",r);             # optional prefix (www\.)? is simply removed
        gsub(/\(\?<[A-Za-z0-9_]+>[^)]*\)/,"*",r); # (?<sub>.+) → *
        gsub(/\([^)]*\)\??/,"*",r);               # other groups become *
        gsub(/\\\./,".",r);                       # \. → .
        gsub(/\.\+|\.\*/,"*",r);
        g=r }
      if (g !~ /[A-Za-z]/) continue;              # not a domain
      if (g !~ /^[A-Za-z0-9.*_-]+$/) continue;    # domain or wildcard only: keeps the JSON valid
      print g }
  }'
}

collect_nginx() {
  command -v nginx >/dev/null 2>&1 && nginx -T 2>/dev/null | extract_nginx
  if command -v docker >/dev/null 2>&1; then
    # nginx containers (root dumps them via docker exec directly, bypassing the agent proxy)
    docker ps --format '{{.Names}} {{.Image}}' 2>/dev/null \
      | awk '/nginx/{print $1}' | sort -u | while read -r c; do
        [ -n "$c" ] && dx_ok "$c" && dxe 0 "$c" nginx -T 2>/dev/null | extract_nginx
      done
  fi
}

collect_apache() {
  local a
  for a in apache2ctl apachectl httpd; do
    if command -v "$a" >/dev/null 2>&1; then
      "$a" -S 2>/dev/null | grep -oiE 'namevhost [^ ]+' | awk '{print $2}' \
        | grep -viE '^(localhost|\*|_default_)$'
      break
    fi
  done
}

# Caddy: with caddy-docker-proxy the domains live in the containers' `caddy` label (its
# value is a list of site addresses). Plus a host Caddyfile (site addresses before `{`).
# The scheme and port are stripped.
# Зона - буквы или punycode (xn--p1ai): иначе кириллические домены .рф выпадали из списка.
extract_domains() { tr ' ,' '\n' | sed -E 's~^https?://~~; s~:[0-9]+$~~; s~/.*$~~' | grep -E '^\*?[A-Za-z0-9._-]+\.([A-Za-z]{2,}|xn--[A-Za-z0-9-]+)$'; }
# Контейнеры, чьи метки считаем: работающие, только что созданные и перезапускающиеся.
# Только работающих мало. Compose при деплое сначала создаёт новый контейнер и лишь
# потом запускает его; сбор, попавший в эти секунды, видел старый уже остановленным, а
# новый ещё не запущенным — и все домены с его меток выпадали из списка до следующего
# сбора через 15 минут. Мониторы этих сайтов теряли ноду, и приходил алерт «агент не
# присылает результат» на живые сайты. Повтор --filter status — это ИЛИ.
label_containers() {
  docker ps -q --filter status=running --filter status=created --filter status=restarting 2>/dev/null
}

collect_caddy() {
  if command -v docker >/dev/null 2>&1; then
    for cid in $(label_containers); do
      # Адрес сайта живёт в метке `caddy` — ЛИБО в пронумерованных `caddy_0`,
      # `caddy_1`… когда один контейнер обслуживает несколько сайтов. Раньше читалась
      # только первая форма, и нода с метками caddy_0 выглядела как сервер вообще без
      # доменов: веб-сервер найден, сайтов ноль. Ключи с точкой (caddy_0.reverse_proxy
      # и прочие директивы) пропускаем — там не адреса.
      docker inspect --format '{{json .Config.Labels}}' "$cid" 2>/dev/null \
        | tr ',' '\n' \
        | sed -n 's/.*"caddy\(_[0-9][0-9]*\)\{0,1\}"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\2/p'
    done | extract_domains
  fi
  [ -f /etc/caddy/Caddyfile ] && grep -vE '^[[:space:]]*#' /etc/caddy/Caddyfile \
    | grep -oiE '(^|[[:space:]])\*?[A-Za-z0-9._-]+\.[A-Za-z]{2,}[[:space:]]*\{' | extract_domains
}

# Traefik: domains live in the routers' docker labels —
#   traefik.http.routers.<r>.rule = Host(`a.tld`) || Host(`b.tld`)
# (the docker provider; same idea as caddy-docker-proxy). HostSNI covers TCP routers.
collect_traefik() {
  command -v docker >/dev/null 2>&1 || return 0
  for cid in $(label_containers); do
    docker inspect --format '{{json .Config.Labels}}' "$cid" 2>/dev/null
  done | grep -oE 'Host(SNI)?\(`[^)]*\)' | grep -oE '`[^`]+`' | tr -d '`' | extract_domains
}

# ── access-логи: какой лог какие домены обслуживает ───────────────────────────
# Нужно для счёта запросов в минуту (его делает kervax-web-rate раз в минуту). Здесь
# только карта «файл лога -> домены», её кладём в web-logs.tsv рядом: файл служебный,
# агент читает не его, а готовый web-rate.json.
#
# Разбор дампа nginx -T: у каждого server-блока запоминаем его access_log (или
# унаследованный с уровня http) и server_name. Вложенные location со своим логом не
# трогаем - считаем виртуальный хост целиком.
extract_logs() {
  awk -v edef="${1:-}" '
    # Пятая колонка (0.26) - error-лог этого server-блока (свой или унаследованный, без него -
    # путь по умолчанию из nginx -V): из него счетчик берет, почему nginx отвечал 502/504.
    # Только файл: stderr, syslog: и memory: не читаем.
    # Четвертая колонка - формат лога, если в нем есть домен ($host, $http_host,
    # $server_name): по нему счетчик разложит общий лог по сайтам. Формат с табуляцией не
    # берем - он сломал бы колонки карты. Шестая - безопасный флаг для autoban: последнее
    # поле действительно X-Forwarded-For. Третья колонка (имя для показа) тут пустая.
    function hostfmt(f) {
      if (index(f, "\t")) return ""
      return (f ~ /\$(host|http_host|server_name)([^A-Za-z0-9_]|$)/ || f ~ /\$\{(host|http_host|server_name)\}/) ? f : ""
    }
    function xfflast(f) { sub(/[ \t]+$/, "", f)
      # ["] and not \": gawk warns about an unknown regexp escape on every run (the journal of web-sites)
      return (f ~ /\$http_x_forwarded_for["]?$/ || f ~ /\$\{http_x_forwarded_for\}["]?$/) ? 1 : 0 }
    # лог печатаем и без доменов: общий access.log ловит всё, что не разложено по
    # виртуальным хостам, и его поток тоже надо видеть
    function flush() { if (slog!="") print slog "\t" names "\t\t" hostfmt(fmtdef[sfmt]) "\t" selog "\t" xfflast(fmtdef[sfmt]) }
    function elogof(   p) { p=$2; sub(/;$/,"",p); return (p ~ /^\//) ? p : "" }
    # формат у access_log: третье слово, если это не параметр (buffer=, if=...); по умолчанию combined
    function fmtname(   f) { f=$3; sub(/;$/,"",f); if (f=="" || f ~ /=/) f="combined"; return f }
    # log_format идет на несколько строк до ";" вне кавычек: собираем содержимое кавычек.
    # \" и \t внутри кавычек оставляем как есть: кавычка после \ строку не закрывает, а
    # счетчик получает формат через awk -v, и тот раскрывает такие последовательности так же,
    # как nginx (\t - табуляция, \" - кавычка)
    function lf_feed(x,   i, c) {
      for (i = 1; i <= length(x); i++) {
        c = substr(x, i, 1)
        if (lf_q != "") {
          if (c == "\\" && i < length(x)) { lf_fmt = lf_fmt c substr(x, i + 1, 1); i++ }
          else if (c == lf_q) lf_q = ""
          else lf_fmt = lf_fmt c
        }
        else if (c == "\"" || c == "\047") lf_q = c
        else if (c == ";") { fmtdef[lf_name] = lf_fmt; lf_on = 0; return }
      }
    }
    BEGIN { fmtdef["combined"] = "$remote_addr - $remote_user [$time_local] \"$request\" $status $body_bytes_sent \"$http_referer\" \"$http_user_agent\""; hel = edef }
    lf_on { lf_feed($0); next }
    !insrv && $1=="log_format" {
      lf_name=$2; lf_fmt=""; lf_q=""; lf_on=1; x=$0
      sub(/^[[:space:]]*log_format[[:space:]]+[^[:space:]]+/, "", x); lf_feed(x); next
    }
    /^[[:space:]]*server[[:space:]]*\{/ && !insrv { insrv=1; depth=1; names=""; slog=hlog; sfmt=hfmt; selog=hel; next }
    !insrv && $1=="access_log" { p=$2; sub(/;$/,"",p); if (p!="off") { hlog=p; hfmt=fmtname() } next }
    !insrv && $1=="error_log" { hel=elogof(); next }
    insrv {
      o=gsub(/\{/,"{"); c=gsub(/\}/,"}"); depth += o-c
      if ($1=="server_name") {
        for (i=2;i<=NF;i++) { g=$i; sub(/;$/,"",g); gsub(/^["\047]+|["\047]+$/,"",g);
          if (g=="" || g=="_" || g=="localhost") continue;
          if (g ~ /^[~^]/) {                          # regexp сводим к *.domain.tld, как в доменах
            r=g; sub(/^~/,"",r); sub(/^\^/,"",r); sub(/\$$/,"",r);
            gsub(/\([^)]*\\\.\)\?/,"",r);
            gsub(/\(\?<[A-Za-z0-9_]+>[^)]*\)/,"*",r);
            gsub(/\([^)]*\)\??/,"*",r);
            gsub(/\\\./,".",r);
            gsub(/\.\+|\.\*/,"*",r);
            g=r }
          if (g !~ /[A-Za-z]/) continue;
          if (g !~ /^[A-Za-z0-9.*_-]+$/) continue;
          names = names (names==""?"":" ") g }
      } else if ($1=="access_log" && depth==1) { p=$2; sub(/;$/,"",p); slog=(p=="off"?"":p); sfmt=fmtname() }
      else if ($1=="error_log" && depth==1) selog=elogof()
      if (depth<=0) { flush(); insrv=0 }
    }
  '
}

# Один лог - одна строка: иначе десяток виртуальных хостов с общим логом дал бы десяток
# строк, и счётчик сложил бы один и тот же поток столько же раз. Третья колонка - имя для
# показа (у логов подов домены неизвестны, и «0.log» в панели ни о чём не говорит).
# Переменная lg, а не log: log - встроенная функция awk (логарифм), и awk на такой
# переменной падает синтаксической ошибкой. Карта уезжала пустой, а с ней молчал счётчик.
merge_logs() {
  awk -F'\t' '
    { lg=$1; if (!(lg in seen_log)) { seen_log[lg]=1; a[lg]=""; nm[lg]=$3; fm[lg]=$4; er[lg]=$5; xb[lg]=0 }
      if (nm[lg]=="" && $3!="") nm[lg]=$3
      if (fm[lg]=="" && $4!="") fm[lg]=$4
      if (er[lg]=="" && $5!="") er[lg]=$5
      if ($6 != 1) xb[lg]=1
      n=split($2, w, " ")
      for (i=1;i<=n;i++) if (w[i]!="" && !((lg SUBSEP w[i]) in seen)) {
        seen[lg SUBSEP w[i]]=1; a[lg]=a[lg] (a[lg]==""?"":" ") w[i] } }
    END { for (k in a) printf "%s\t%s\t%s\t%s\t%s\t%d\n", k, a[k], nm[k], fm[k], er[k], (xb[k] ? 0 : 1) }'
}

# Путь лога внутри контейнера -> путь на хосте по его bind-mount'ам.
host_path() {
  awk -F'|' -v p="$1" '
    { d=$1; s=$2; if (d=="" || s=="") next;
      if (p==d) { print s; exit }
      if (substr(p,1,length(d)+1)==d"/") { print s substr(p,length(d)+1); exit } }'
}

# Логи одного nginx-контейнера в хостовых путях. Два случая:
#  * лог смонтирован с хоста - берём его по bind-mount'ам;
#  * лог уходит в stdout (в образе nginx access.log это симлинк на /dev/stdout) - тогда
#    строки лежат в json-файле докера, и путь к нему знает сам докер (.LogPath). Драйвер
#    обязан быть json-file: у local формат бинарный, строки в нём не посчитать.
# В json-файл попадает и stderr, то есть редкие строки ошибок nginx тоже считаются.
container_logs() {
  c="$1"
  mounts=$(docker inspect --format '{{range .Mounts}}{{.Destination}}|{{.Source}}
{{end}}' "$c" 2>/dev/null)
  logpath=$(docker inspect --format '{{.LogPath}}' "$c" 2>/dev/null)
  driver=$(docker inspect --format '{{.HostConfig.LogConfig.Type}}' "$c" 2>/dev/null)
  # имя контейнера - для показа: в пути json-лога только хеш, и без доменов лог в панели
  # был бы безымянным
  cname=$(docker inspect --format '{{.Name}}' "$c" 2>/dev/null); cname=${cname#/}
  if ! dx_ok "$c"; then
    # nginx -T is not run there (memory, frozen): its rows of the last map stay - by its name, its
    # json log or a file under one of its bind mounts - or the counter of its nginx falls silent
    KVX_KEY=${cname:+docker:$cname} KVX_LP=$logpath KVX_MOUNTS=$mounts awk -F'\t' '
      BEGIN { n = split(ENVIRON["KVX_MOUNTS"], ms, "\n")
              for (i = 1; i <= n; i++) { s = ms[i]; sub(/^[^|]*\|/, "", s); sub(/\/+$/, "", s); if (s != "") src[s] = 1 } }
      $1 == "" { next }
      $1 == ENVIRON["KVX_KEY"] || $1 == ENVIRON["KVX_LP"] { print; next }
      { for (s in src) if (substr($1, 1, length(s) + 1) == s "/") { print; next } }' /var/lib/kervax/web-logs.tsv 2>/dev/null
    return 0
  fi
  # Coolify называет контейнеры <id приложения>-<время деплоя>
  # (x47reo0hm6t0s5gwq1fziepm-082822316403): в панели такое ни о чем не говорит и меняется
  # с каждым деплоем, а с ним строка графика и заглушенный лог. Имя приложения Coolify
  # кладет в метку coolify.resourceName - показываем его (shop, blog).
  label=$(docker inspect --format '{{index .Config.Labels "coolify.resourceName"}}' "$c" 2>/dev/null)
  case "$label" in ""|"<no value>") label=$cname ;; esac
  T=$(printf '\t')
  dxe 0 "$c" nginx -T 2>/dev/null | extract_logs | while IFS= read -r line; do
    # колонки разбираем руками: read с IFS=таб склеивает пустые поля, и формат вставал бы
    # на место пустых доменов
    # (0.26: extract_logs печатает пятую колонку - error-лог; у контейнера она не нужна, его
    # stderr и так лежит в json-логе докера, поэтому формат берем именно четвертой колонкой)
    lg=${line%%"$T"*}; rest=${line#*"$T"}; names=${rest%%"$T"*}
    hf=${rest#*"$T"}; hf=${hf#*"$T"}; hf=${hf%%"$T"*}; xf=${line##*"$T"}
    [ "$hf" = "$rest" ] && hf=""
    # Обычный файл - берём его путь, иначе это поток: в образе nginx access.log ведёт в
    # /dev/stdout, а оттуда в pipe, и readlink -f отвечает то /dev/..., то /proc/...,
    # то «/pipe:[816111754]» (busybox во фронте панели). Спрашиваем тип, а не путь.
    real=$(dxe 0 "$c" sh -c 'if [ -f "$1" ] && [ ! -c "$1" ]; then readlink -f "$1"; else echo STREAM; fi' _ "$lg" 2>/dev/null)
    [ -n "$real" ] || real="$lg"
    case "$real" in
      STREAM|/dev/*|/proc/*|*pipe:*|*socket:*)
        case "$driver" in
          json-file|"")
            # В карту - имя контейнера, а не путь его json-лога: путь содержит id и
            # меняется при каждом пересоздании (деплой, рестарт), а карта обновляется раз
            # в 15 минут. Нода «слепла» до следующего обновления. Путь разрешает счётчик.
            if [ -n "$cname" ]; then
              printf 'docker:%s\t%s\t%s\t%s\t\t%s\n' "$cname" "$names" "$label" "$hf" "$xf"
            elif [ -n "$logpath" ] && [ -f "$logpath" ]; then
              printf '%s\t%s\t%s\t%s\t\t%s\n' "$logpath" "$names" "$label" "$hf" "$xf"
            fi
            ;;
        esac
        ;;
      *)
        hp=$(printf '%s\n' "$mounts" | host_path "$real")
        [ -n "$hp" ] && printf '%s\t%s\t%s\t%s\t\t%s\n' "$hp" "$names" "$label" "$hf" "$xf"
        ;;
    esac
  done
}

# nginx ищем по процессам, а не по имени образа: nginx часто живёт внутри образа
# приложения (фронт самой панели - kervax-frontend), и по имени его не найти. У каждого
# master-процесса cgroup называет контейнер: docker-<id>.scope у докера и .../pod<uid>/<id>
# у kubernetes. Пустой id - nginx на самом хосте.
nginx_container_ids() {
  for p in /proc/[0-9]*; do
    [ "$(cat "$p/comm" 2>/dev/null)" = nginx ] || continue
    tr '\0' ' ' < "$p/cmdline" 2>/dev/null | grep -q 'master process' || continue
    cid=$(grep -o '[0-9a-f]\{64\}' "$p/cgroup" 2>/dev/null | tail -n 1)
    [ -n "$cid" ] && echo "$cid ${p#/proc/}"
  done | sort -u -k1,1
}

# Files of a server process as it sees them: inside its own root, never by the host's path walk
# through /proc/PID/root (an absolute symlink or ".." in a container leads there to the host).
# Patterns are expanded. Without python3 a container's are read inside its namespaces as its user
ROOTIO=/lib65/kervax/kervax-web-rootio.py
ROOTIO_PY=$(command -v python3 2>/dev/null || true)
[ -n "$ROOTIO_PY" ] || [ ! -x /usr/libexec/platform-python ] || ROOTIO_PY=/usr/libexec/platform-python
[ -f "$ROOTIO" ] || ROOTIO_PY=""
HOSTMNT=$(readlink /proc/1/ns/mnt 2>/dev/null) || HOSTMNT=""
# nsenter enters namespaces only: what runs from a container's mount namespace stays in the helper's
# cgroup, outside the container's device cgroup (a device node made by the container's root opens
# there) and its pids limit. nsx moves the child into the cgroup of the process first (cgroup v2: its
# one cgroup; v1: devices, and pids where it is mounted, never memory) and runs nothing when it
# cannot: 125, and a line in the journal. Nor when it may cost the container its memory: on v2 with
# too little left under a memory.max of its cgroup or any above it (cg_of: a quarter of that limit,
# 8 to 64 MiB; half of it, 16 to 64 MiB, under memory.oom.group), page cache the kernel
# can drop counted as free (122; the child counts
# against that limit, and with memory.oom.group the whole container would be killed for it), and the
# child asks the OOM killer to take it first (oom_score_adj 1000). Nor in a frozen (paused) cgroup:
# 123 at once instead of the timeout. timeout stays in the helper's own cgroup.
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
nsx() { # pid seconds "nsenter options" command... -> the command in those namespaces of pid, with -m in its cgroup too
  local p=$1 t=$2 o=$3 l r=0 f=()
  shift 3
  case " $o " in
    *" -m "*)
      l=$(cg_of "$p") || r=$?
      [ "$r" != 0 ] || [ -n "$l" ] || r=1
      case "$r" in
        0) mapfile -t f <<< "$l" ;;
        2) echo "pid $p: too little memory left under the memory limit of its cgroup, nothing run in its namespaces" >&"${NSX_ERR:-2}"
           return 122 ;;
        3) echo "pid $p: its cgroup is frozen (paused), nothing run in its namespaces" >&"${NSX_ERR:-2}"
           return 123 ;;
        *) echo "pid $p: cannot join its cgroup, nothing run in its namespaces" >&"${NSX_ERR:-2}"
           return 125 ;;
      esac ;;
  esac
  # shellcheck disable=SC2016,SC2086
  timeout -k 2 "$t" /bin/sh -c 'echo 1000 > /proc/self/oom_score_adj || exit 125
while [ "$1" != -- ]; do echo $$ > "$1" || exit 125; shift; done; shift; exec "$@"' \
    sh ${f[@]+"${f[@]}"} -- nsenter -t "$p" $o -- "$@"
}
# docker exec runs in the container's cgroup too, so the same limits as for nsx: nothing is exec'd
# into a container with too little memory left under its limit (cg_of) or a frozen one. A cgroup
# cg_of cannot join is no reason here: docker exec confines the command itself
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
# docker exec keeps the container's own oom_score_adj, and the command counts against the memory
# limit of the container (cgroup v1 and v2 alike): with nothing to spare it, the OOM killer could
# take the database or nginx instead of it. The command runs under the container's sh, which asks
# to be taken first; a read-only /proc only loses that. Whether the image has sh at all is asked
# once per container and run (sh -c :, the answer kept in DXSH): an image without it (126/127 -
# docker could not start sh) gets the command as is. Either way the command runs exactly once.
# The message about a missing sh is not read: docker puts it on stdout, podman on stderr, and its
# wording differs between runtimes and versions. A container that did not answer (stopped,
# no answer in time) gets nothing: docker's error goes to stderr and its exit is returned.
# seconds (0 - none), then docker exec options (-u, -w, -e NAME, --env-file FILE, -i), the container and the command
dxe() { # seconds [options] container command...
  local t=$1 o=() s e r=0 c
  shift
  while :; do
    case "$1" in
      -u|-w|-e|--env-file) o+=("$1" "$2"); shift 2 ;;
      -i) o+=("$1"); shift ;;
      *) break ;;
    esac
  done
  # The container by its id: the answer about sh is of that container, and the command goes to it,
  # not to one created under the same name meanwhile from another image. No id (an old runtime) -
  # by the name, as it was given
  c=$(timeout 10 docker inspect --type container -f '{{.Id}}' "$1" < /dev/null 2>/dev/null) || c=""
  case $c in *[!0-9a-f]*|'') c=$1 ;; *) [ "${#c}" = 64 ] || c=$1 ;; esac
  s=$(awk -F'\t' -v c="$c" '$1 == c { print $2; exit }' "${DXSH:-/dev/null}" 2>/dev/null)
  if [ -z "$s" ]; then
    # the question has its own time limit even when the command has none, and never reads stdin
    e=$(timeout "$([ "$t" -gt 0 ] && [ "$t" -le 30 ] && echo "$t" || echo 30)" docker exec "$c" sh -c : < /dev/null 2>&1) || r=$?
    case $r in
      0) s="sh" ;;
      126|127) s=bare ;;
      *) [ -z "$e" ] || printf '%s\n' "$e" >&2
         return "$r" ;;
    esac
    [ -z "${DXSH:-}" ] || printf '%s\t%s\n' "$c" "$s" >> "$DXSH"
  fi
  if [ "$s" = sh ]; then
    # shellcheck disable=SC2016
    timeout "$t" docker exec ${o[@]+"${o[@]}"} "$c" sh -c '{ echo 1000 > /proc/self/oom_score_adj; } 2>/dev/null; exec "$@"' sh "${@:2}"
  else
    timeout "$t" docker exec ${o[@]+"${o[@]}"} "$c" "${@:2}"
  fi
}
dx_ok() { # container [its pid] -> status 1 and a line in the journal when docker exec is skipped
  local w
  w=$(dx_why "$@") || return 0
  echo "container $1: ${w/memory/too little memory left under its memory limit}, docker exec skipped" >&"${NSX_ERR:-2}"
  return 1
}
root_cat() { # pid path-or-pattern...
  local p=$1 g f u
  shift
  if [ -n "$ROOTIO_PY" ]; then "$ROOTIO_PY" -I "$ROOTIO" cat "$p" 4194304 "$@" 2>/dev/null; return; fi
  if [ -n "$HOSTMNT" ] && [ "$(readlink "/proc/$p/ns/mnt" 2>/dev/null)" = "$HOSTMNT" ] \
     && [ "$(stat -L -c %d:%i "/proc/$p/root" 2>/dev/null)" = "$(stat -L -c %d:%i /)" ]; then
    for g in "$@"; do
      for f in $g; do [ -f "$f" ] && cat -- "$f" 2>/dev/null; done
    done
    return 0
  fi
  # without python3: inside the server's own namespaces, as its own user (root of a container as
  # nobody), by its own sh and cat - nothing of the host is reached from there
  read -r u g < <(awk '/^Uid:/ { u = $2 } /^Gid:/ { g = $2 } END { if (u != "") print u, g }' "/proc/$p/status" 2>/dev/null) \
    && [ -n "$u" ] || return 1
  [ "$u" = 0 ] && { u=65534; g=65534; }
  # its network namespace too, and its cgroup (nsx): the container's own sh runs there confined
  # like the container itself
  nsx "$p" 10 "-m -n -p -S $u -G $g" /bin/sh -c \
    'for g in "$@"; do for f in $g; do [ -f "$f" ] && cat -- "$f"; done; done; exit 0' sh "$@" 2>/dev/null
}

# Лог пода по id его контейнера: kubelet держит симлинк
# /var/log/containers/<под>_<ns>_<контейнер>-<id>.log -> /var/log/pods/.../0.log
# Домены - из конфига nginx внутри контейнера: читаем его внутри его корня (root_cat), в
# контейнер ничего не запускаем. У ingress-nginx там все хосты его Ingress, и без них
# строка в панели называлась только именем пода.
pod_log_by_id() {
  names=""
  if [ -n "${2:-}" ] && [ -d "/proc/$2/root/etc/nginx" ]; then
    names=$(root_cat "$2" /etc/nginx/nginx.conf '/etc/nginx/conf.d/*.conf' '/etc/nginx/sites-enabled/*' \
              | extract_nginx | sort -u | tr '\n' ' ')
    names=${names% }
  fi
  for l in /var/log/containers/*-"$1".log; do
    [ -e "$l" ] || continue
    f=$(readlink -f "$l" 2>/dev/null) || continue
    [ -f "$f" ] || continue
    base=${l##*/}; pod=${base%%_*}; rest=${base#*_}; ns=${rest%%_*}
    printf '%s\t%s\t%s/%s\n' "$f" "$names" "$ns" "$pod"
  done
}

# Логи ищем ТОЛЬКО по живым процессам nginx. Поиск по имени (образ или контейнер с nginx
# в названии) оставлял ложные находки: на stats-dev контейнер «nginx» в поде
# фронта крутит node, и его вывод («> stats-frontend start») считался запросами без
# кода. Ещё он брал 0.log пода, хотя после рестарта контейнер пишет уже в 1.log.
# Процесс и симлинк kubelet дают ровно текущий лог настоящего nginx.
collect_logs() {
  command -v nginx >/dev/null 2>&1 \
    && nginx -T 2>/dev/null | extract_logs "$(nginx -V 2>&1 | grep -o -- '--error-log-path=[^ ]*' | cut -d= -f2)"
  have_docker=0
  command -v docker >/dev/null 2>&1 && have_docker=1
  nginx_container_ids | while read -r id pid; do
    if [ "$have_docker" = 1 ] && docker inspect "$id" >/dev/null 2>&1; then
      container_logs "$id"
    else
      pod_log_by_id "$id" "$pid"
    fi
  done
}

# Caddy считаем не по логам, а по его метрикам: access-лог у Caddy по умолчанию выключен
# и включается только у каждого сайта отдельно (app-e: caddy-docker-proxy перед
# сотней контейнеров, логов нет ни одного). Счетчики запросов по кодам ответа он отдает
# на admin-эндпоинте (localhost:2019/metrics), туда ходим из его сетевого пространства.
# В карту идет ключ caddy:<контейнер> (caddy:host - Caddy на самой ноде), домены - из
# его живого конфига, а не из меток: так видны и сайты из Caddyfile.
caddy_get() {  # PID путь: запрос к admin-эндпоинту Caddy из сетевого пространства процесса
  nsenter -t "$1" -n curl -s -m 5 "http://localhost:2019$2" 2>/dev/null \
    || nsenter -t "$1" -n wget -qO- -T 5 "http://localhost:2019$2" 2>/dev/null
}
caddy_sources() {
  for p in /proc/[0-9]*; do
    [ "$(cat "$p/comm" 2>/dev/null)" = caddy ] || continue
    pid=${p#/proc/}
    cid=$(grep -o '[0-9a-f]\{64\}' "$p/cgroup" 2>/dev/null | tail -n 1)
    if [ -z "$cid" ]; then
      key=host; name=caddy
    elif command -v docker >/dev/null 2>&1 && name=$(docker inspect -f '{{.Name}}' "$cid" 2>/dev/null); then
      name=${name#/}; key=$name
    else
      continue  # Caddy в поде kubernetes пока не считаем
    fi
    # HTTP-метрики есть не всегда: в новых версиях Caddy их включают отдельно
    # (servers { metrics }). Без них про этот Caddy молчим, а не рисуем ноль.
    caddy_get "$pid" /metrics | grep -q '^caddy_http_requests_total{' || continue
    hosts=$(caddy_get "$pid" /config/apps/http/servers | grep -o '"host":\[[^]]*\]' \
      | sed 's/^"host":\[//; s/\]$//' | tr ',' '\n' | tr -d '"' | extract_domains | sort -u | tr '\n' ' ')
    [ -n "$hosts" ] || hosts=$(collect_caddy | sort -u | tr '\n' ' ')
    printf 'caddy:%s\t%s\t%s\n' "$key" "${hosts% }" "$name"
  done | awk -F'\t' '!seen[$1]++'
}

collect_logs | merge_logs | sort > "$LOGTMP" 2>/dev/null || : > "$LOGTMP"
# Caddy - только если nginx на ноде не нашелся. Обычно Caddy стоит перед nginx (так у
# самой панели: caddy-docker-proxy -> фронт на nginx), и один запрос считался бы дважды.
[ -s "$LOGTMP" ] || caddy_sources >> "$LOGTMP" 2>/dev/null || true
mv -f "$LOGTMP" /var/lib/kervax/web-logs.tsv
chmod 0644 /var/lib/kervax/web-logs.tsv

# -- config test: with a config like this the next reload or restart takes the sites down --
# Only the first error line leaves the node (the file and line it points at), not the config.
CFG=""
cesc() { printf '%s' "$1" | tr -d '\000-\037' | cut -c1-240 | sed 's/\\/\\\\/g; s/"/\\"/g'; }
# No verdict when the test could not run at all: no such program in the container, no Caddyfile
# (caddy-docker-proxy builds its config from labels). A missing include file IS a verdict.
CFG_NA='executable file not found|reading config (from )?file: open /etc/caddy/Caddyfile'
cfg_run() { # server where command...
  local srv="$1" where="$2" out rc err
  shift 2
  # 40 seconds for the output: what the test left running with its stdout must not hold the helper
  # "(" before the patterns: bash 4.2 (CentOS 7) takes the ")" of a case after "{" for the end of $( )
  out=$({ case "$1" in (dxe|cfg_host) "$@" ;; (*) timeout 30 "$@" ;; esac; } 2>&1 | timeout 40 head -c 65536
        exit "${PIPESTATUS[0]}"); rc=$?  # dxe and cfg_host have their own timeout
  [ "$rc" -eq 124 ] && return 0  # the test did not finish in time: no verdict
  [ "$rc" -eq 125 ] && return 0  # docker, setpriv or timeout itself failed (docker before 20.10 has no --env-file)
  [ "$rc" -ne 0 ] && printf '%s\n' "$out" | grep -qiE "$CFG_NA" && return 0
  err=""
  if [ "$rc" -ne 0 ]; then
    err=$(printf '%s\n' "$out" | grep -m1 -iE 'emerg|error|failed|invalid|unknown|syntax' | sed 's/^nginx: //')
    [ -n "$err" ] || err=$(printf '%s\n' "$out" | grep -m1 .)
  fi
  CFG="$CFG${CFG:+,}{\"server\":\"$srv\",\"where\":\"$(cesc "$where")\",\"ok\":$([ "$rc" -eq 0 ] && echo true || echo false),\"err\":\"$(cesc "$err")\"}"
}
# The test repeats the running server: the config path and flags come from the command line of
# its process, the environment from /proc/<pid>/environ. docker exec gets only Config.Env, while
# an entrypoint may compute variables and then exec the server (a bcrypt hash for basic_auth):
# without them {$VAR} is empty and a working Caddyfile "fails". The values reach the test only
# through a pipe (docker exec --env-file, cfg_host), never through argv that anyone on the node can
# read, and never through the environment of a program of root: a server in a container chooses
# them, and libc of the host obeys some (LOCPATH, GCONV_PATH). The server process not found, or its command
# line says nothing about the config - no test, no verdict: a false "fails" is worse than none.
# Not taken over: the shell's and the docker client's own variables, the systemd ones (a test with
# NOTIFY_SOCKET would report to the unit of the server) and HAPROXY_* that the haproxy master
# sets for itself on re-exec (with HAPROXY_MWORKER_* haproxy -c finds "no listener")
CFG_ENV_SKIP='^(PATH|HOME|PWD|OLDPWD|SHLVL|IFS|ENV|BASH_ENV|SHELLOPTS|BASHOPTS|CDPATH|GLOBIGNORE|PS[0-9]|TMPDIR|_|BASH_.*|LD_.*|DOCKER_.*|NOTIFY_SOCKET|LISTEN_.*|WATCHDOG_.*|INVOCATION_ID|JOURNAL_STREAM|SYSTEMD_.*|HAPROXY_.*)$'
CFG_PID="" CFG_CWD="" CFG_UID=""
CFG_ARGV=() CFG_ENVS=() CFG_CMD=()
# The real uid of a process: for a setuid program it is the one who started it
cfg_uid() { awk '/^Uid:/ { print $2; exit }' "/proc/$1/status" 2>/dev/null; }
# cfg_find COMM PID: the topmost process named COMM (its parent is named otherwise: the nginx
# or haproxy master, not a worker) in the pid namespace of PID (1 = the host, or pid 1 of a
# container) -> CFG_PID, CFG_UID, CFG_ARGV. Any user can give a process this name and this command line. On
# the host one of root goes first, and another is tested as its own user (cfg_host); in a container
# only one of root or of the user of its pid 1 counts: docker exec runs as that user
cfg_find() {
  local ns p c pp pc a u u1
  CFG_PID="" CFG_UID="" CFG_ARGV=()
  u1=$(cfg_uid "$2")
  ns=$(readlink "/proc/$2/ns/pid" 2>/dev/null) || return 1
  for p in /proc/[0-9]*; do
    p=${p#/proc/}
    read -r c 2>/dev/null < "/proc/$p/comm" || continue
    [ "$c" = "$1" ] || continue
    [ "$(readlink "/proc/$p/ns/pid" 2>/dev/null)" = "$ns" ] || continue
    pp=$(awk '/^PPid:/ { print $2; exit }' "/proc/$p/status" 2>/dev/null)
    pc=""
    [ -n "$pp" ] && [ "$pp" != 0 ] && { read -r pc 2>/dev/null < "/proc/$pp/comm" || pc=""; }
    [ "$pc" = "$1" ] && continue
    u=$(cfg_uid "$p")
    case "$u" in ''|*[!0-9]*) continue ;; esac
    if [ "$u" != 0 ] && [ "$u" != "$u1" ]; then
      [ "$2" = 1 ] || continue
      [ -n "$CFG_PID" ] || { CFG_PID=$p CFG_UID=$u; }
      continue
    fi
    CFG_PID=$p CFG_UID=$u
    break
  done
  [ -n "$CFG_PID" ] || return 1
  # NUL-separated; the last one may lack its NUL (a title written over argv)
  while IFS= read -r -d '' a || [ -n "$a" ]; do CFG_ARGV+=("$a"); done 2>/dev/null < "/proc/$CFG_PID/cmdline" || return 1
  [ "${#CFG_ARGV[@]}" -gt 0 ]
}
# the environment of CFG_PID -> CFG_ENVS (NAME=value)
cfg_env() {
  local kv n envs=()
  CFG_ENVS=()
  while IFS= read -r -d '' kv || [ -n "$kv" ]; do envs+=("$kv"); done 2>/dev/null < "/proc/$CFG_PID/environ" || return 0
  for kv in ${envs[@]+"${envs[@]}"}; do
    [[ $kv == *=* ]] || continue
    n=${kv%%=*}
    [[ $n =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
    # HOME: a test as the user of the server looks for its files where the server does
    [[ $n =~ $CFG_ENV_SKIP ]] && ! { [ "$n" = HOME ] && [ "$CFG_UID" != 0 ]; } && continue
    CFG_ENVS+=("$kv")
  done
}
# cfg_host COMMAND...: the test on the host, in the working directory and with the environment (on fd
# 9) of CFG_PID, and as its user with its groups: the program and its arguments come from the command line
# of that process, and root ran whatever a local user had written there
cfg_host() {
  local g gs as=()
  if [ "$CFG_UID" != 0 ]; then
    command -v setpriv >/dev/null 2>&1 || return 125
    g=$(awk '/^Gid:/ { print $2; exit }' "/proc/$CFG_PID/status" 2>/dev/null)
    gs=$(awk '/^Groups:/ { for (i = 2; i <= NF; i++) s = s (i > 2 ? "," : "") $i; print s; exit }' "/proc/$CFG_PID/status" 2>/dev/null)
    case "$g" in ''|*[!0-9]*) return 125 ;; esac
    as=(setpriv --reuid "$CFG_UID" --regid "$g" --no-new-privs)
    if [ -n "$gs" ]; then as+=(--groups "$gs"); else as+=(--clear-groups); fi
    # an old setpriv, or the one of busybox, does not know these options, and its complaint would pass
    # for a broken config: tried first, no verdict where it does not work
    ${as[@]+"${as[@]}"} true >/dev/null 2>&1 || return 125
  fi
  # shellcheck disable=SC2016
  timeout 30 ${as[@]+"${as[@]}"} bash -c 'while IFS= read -r -d "" kv <&9; do [ -z "$kv" ] || export "$kv"; done
    exec 9<&-; [ -z "$1" ] || cd "$1" 2>/dev/null; shift; exec "$@"' bash "$CFG_CWD" "$@" \
    9< <(printf '%s\0' ${CFG_ENVS[@]+"${CFG_ENVS[@]}"}) < /dev/null
}
# caddy run [--config F] [--adapter A] [--envfile F] -> CFG_CMD: caddy validate with the same.
# Not "run" (caddy-docker-proxy runs "caddy docker-proxy" with a config from labels) or no
# --config (a Caddyfile in the working directory of the process) - nothing to test
cfg_caddy() {
  local i a k v cfg="" extra=()
  CFG_CMD=()
  [ "${CFG_ARGV[1]:-}" = run ] || return 1
  for ((i = 2; i < ${#CFG_ARGV[@]}; i++)); do
    a=${CFG_ARGV[i]}
    k=${a#--}
    k=${k#-}
    case "$k" in
      config=*|adapter=*|envfile=*) v=${k#*=}; k=${k%%=*} ;;
      config|c|adapter|a|envfile) v=${CFG_ARGV[i + 1]:-}; i=$((i + 1)) ;;
      *) continue ;;
    esac
    case "$k" in
      config|c) cfg=$v ;;
      adapter|a) extra+=(--adapter "$v") ;;
      envfile) extra+=(--envfile "$v") ;;
    esac
  done
  [ -n "$cfg" ] || return 1
  a=caddy
  case "${CFG_ARGV[0]}" in /*) a=${CFG_ARGV[0]} ;; esac
  CFG_CMD=("$a" validate --config "$cfg" ${extra[@]+"${extra[@]}"})
}
# The nginx master shows "nginx: master process /usr/sbin/nginx -c F -g daemon off;" as one
# string -> CFG_CMD: nginx -t with the same binary, -c, -p and -e. -g is left out: its value has
# spaces, and directives from it do not change the test. nginx writes its title over the
# environment, so the environment is not taken over (the nginx config does not read it anyway)
cfg_nginx() {
  local t i toks bin=nginx extra=()
  CFG_CMD=()
  read -ra toks <<< "${CFG_ARGV[*]}"
  [ "${toks[0]:-}" = "nginx:" ] && [ "${toks[1]:-}" = master ] && [ "${toks[2]:-}" = process ] || return 1
  case "${toks[3]:-}" in /*) bin=${toks[3]} ;; esac
  for ((i = 4; i < ${#toks[@]}; i++)); do
    t=${toks[i]}
    case "$t" in
      -c|-p|-e) [ -n "${toks[i + 1]:-}" ] && extra+=("$t" "${toks[i + 1]}"); i=$((i + 1)) ;;
      -g) while [ $i -lt ${#toks[@]} ] && [[ ${toks[i]} != *';' ]]; do i=$((i + 1)); done ;;
    esac
  done
  CFG_CMD=("$bin" -t ${extra[@]+"${extra[@]}"})
}
# haproxy -W -f F [-f F2] [-C DIR] ... -> CFG_CMD: haproxy -c with the same -f and -C
cfg_haproxy() {
  local i a bin=haproxy extra=()
  CFG_CMD=()
  case "${CFG_ARGV[0]}" in /*) bin=${CFG_ARGV[0]} ;; esac
  for ((i = 1; i < ${#CFG_ARGV[@]}; i++)); do
    a=${CFG_ARGV[i]}
    case "$a" in
      -f|-C) [ -n "${CFG_ARGV[i + 1]:-}" ] && extra+=("$a" "${CFG_ARGV[i + 1]}"); i=$((i + 1)) ;;
    esac
  done
  [ "${#extra[@]}" -gt 0 ] || return 1
  CFG_CMD=("$bin" -c "${extra[@]}")
}
# cfg_test SERVER CONTAINER|"" : the test of the running SERVER on the host or in the container
cfg_test() {
  local srv="$1" c="$2" pid1=1 kv
  CFG_ENVS=() CFG_CWD=""
  if [ -n "$c" ]; then
    pid1=$(docker inspect -f '{{.State.Pid}}' "$c" 2>/dev/null) || return 0
    case "$pid1" in ''|0|*[!0-9]*) return 0 ;; esac
    dx_ok "$c" "$pid1" || return 0
  fi
  cfg_find "$srv" "$pid1" || return 0
  "cfg_$srv" || return 0
  [ "$srv" = nginx ] || cfg_env
  # the same process all along: a number is given again to another, of anybody
  [ "$(cfg_uid "$CFG_PID")" = "$CFG_UID" ] || return 0
  if [ -z "$c" ]; then
    # a relative path is relative to the working directory of the server
    CFG_CWD=$(readlink "/proc/$CFG_PID/cwd" 2>/dev/null) || CFG_CWD=""
    cfg_run "$srv" host cfg_host "${CFG_CMD[@]}"
  elif [ "${#CFG_ENVS[@]}" -eq 0 ]; then
    cfg_run "$srv" "$c" dxe 30 "$c" "${CFG_CMD[@]}"
  else
    # one variable a line: a value of several lines cannot be passed, and without it no verdict
    for kv in "${CFG_ENVS[@]}"; do case "$kv" in *$'\n'*) return 0 ;; esac; done
    cfg_run "$srv" "$c" dxe 30 --env-file /dev/fd/9 "$c" "${CFG_CMD[@]}" 9< <(printf '%s\n' "${CFG_ENVS[@]}")
  fi
  CFG_ENVS=() CFG_CWD=""
}
check_configs() {
  local a c
  command -v nginx >/dev/null 2>&1 && cfg_test nginx ""
  for a in apache2ctl apachectl; do
    if command -v "$a" >/dev/null 2>&1; then
      { pgrep -x apache2 || pgrep -x httpd; } >/dev/null 2>&1 && cfg_run apache host "$a" -t
      break
    fi
  done
  command -v caddy >/dev/null 2>&1 && cfg_test caddy ""
  command -v haproxy >/dev/null 2>&1 && cfg_test haproxy ""
  command -v docker >/dev/null 2>&1 || return 0
  while read -r c; do
    [ -n "$c" ] && cfg_test nginx "$c"
  done < <(docker ps --format '{{.Names}} {{.Image}}' 2>/dev/null | awk '/nginx/{print $1}' | sort -u)
  while read -r c; do
    [ -n "$c" ] && cfg_test caddy "$c"
  done < <(docker ps --format '{{.Names}} {{.Image}}' 2>/dev/null | awk '/caddy/{print $1}' | sort -u)
}
check_configs
CFGOUT=/var/lib/kervax/report.d/web-config.json
printf '{"v":1,"ts":%s,"items":[%s]}\n' "$(date +%s)" "$CFG" > "$CFGOUT.tmp.$$"
chmod 0644 "$CFGOUT.tmp.$$"
mv -f "$CFGOUT.tmp.$$" "$CFGOUT"

# -- certificates nginx serves: when they expire. Only the date, the names and the path leave --
CERTS=""
NCERT=0
cert_paths() { awk '$1 == "ssl_certificate" { p = $2; sub(/;$/, "", p); gsub(/["\047]/, "", p); print p }' \
  | grep -v '[$]' | grep -v '^data:' | sort -u | head -n 50; }
cert_add() { # where file; the PEM comes on stdin
  local pem end cn names
  pem=$(cat)
  [ -n "$pem" ] && [ "$NCERT" -lt 100 ] || return 0
  end=$(printf '%s\n' "$pem" | openssl x509 -noout -enddate 2>/dev/null | sed -n 's/^notAfter=//p')
  end=$(date -d "$end" +%s 2>/dev/null) || return 0
  cn=$(printf '%s\n' "$pem" | openssl x509 -noout -subject 2>/dev/null | grep -o 'CN *= *[^,/]*' | head -1 | sed 's/CN *= *//')
  names=$(printf '%s\n' "$pem" | openssl x509 -noout -ext subjectAltName 2>/dev/null | grep -o 'DNS:[^, ]*' \
    | sed 's/^DNS://' | head -n 8 | paste -sd' ' -)
  CERTS="$CERTS${CERTS:+,}{\"where\":\"$(cesc "$1")\",\"file\":\"$(cesc "$2")\",\"end\":$end,\"cn\":\"$(cesc "$cn")\",\"names\":\"$(cesc "$names")\"}"
  NCERT=$((NCERT + 1))
}
collect_certs() {
  local f c
  command -v openssl >/dev/null 2>&1 || return 0
  if command -v nginx >/dev/null 2>&1 && pgrep -x nginx >/dev/null 2>&1; then
    while IFS= read -r f; do
      [ -f "$f" ] && cert_add host "$f" < "$f"
    done < <(nginx -T 2>/dev/null | cert_paths)
  fi
  command -v docker >/dev/null 2>&1 || return 0
  while read -r c; do
    [ -n "$c" ] || continue
    dx_ok "$c" || continue
    while IFS= read -r f; do
      dxe 0 "$c" cat "$f" 2>/dev/null | cert_add "$c" "$f"
    done < <(dxe 0 "$c" nginx -T 2>/dev/null | cert_paths)
  done < <(docker ps --format '{{.Names}} {{.Image}}' 2>/dev/null | awk '/nginx/{print $1}' | sort -u)
}
# who renews Let's Encrypt certificates: the certbot timer, a cron line, or nobody.
# certbot from snap renews with its own snap.certbot.renew.timer / .service
cert_renew() {
  systemctl is-failed --quiet certbot.service 2>/dev/null && { echo failed; return; }
  systemctl is-failed --quiet snap.certbot.renew.service 2>/dev/null && { echo failed; return; }
  systemctl is-active --quiet certbot.timer 2>/dev/null && { echo timer; return; }
  systemctl is-active --quiet snap.certbot.renew.timer 2>/dev/null && { echo timer; return; }
  grep -qsE 'certbot|acme\.sh|letsencrypt' /etc/crontab /etc/cron.d/* /var/spool/cron/crontabs/* 2>/dev/null \
    && { echo cron; return; }
  echo none
}
collect_certs
CERTOUT=/var/lib/kervax/report.d/web-certs.json
printf '{"v":1,"ts":%s,"renew":"%s","certs":[%s]}\n' "$(date +%s)" "$(cert_renew)" "$CERTS" > "$CERTOUT.tmp.$$"
chmod 0644 "$CERTOUT.tmp.$$"
mv -f "$CERTOUT.tmp.$$" "$CERTOUT"

# -- 0.27: whom the web servers believe about the client address (CF-Connecting-IP, X-Forwarded-For) --
# A server that takes the client address from a header sent by anyone lets a direct visitor with
# a forged header through allow/deny lists. The panel raises it only together with 80/443 open
# past Cloudflare. Only the header names, the trusted ranges, the listen ports, whether the site
# has allow/deny and up to three domains leave the node.
# nginx (on the host via nginx -T, in containers via docker exec, in pods - ingress-nginx too -
# from the config files under /proc/<pid>/root): each server block takes real_ip_header and
# set_real_ip_from of its own or from the http level. nginx -T prints included files one after
# another, not inside http {}, so everything outside a server block counts as the http level and
# is applied at the end. Without set_real_ip_from nginx believes nobody - not printed.
extract_realip() {
  awk '
    function val(   v) { v = $2; sub(/;$/, "", v); gsub(/["\047]/, "", v); return v }
    function port_of(v,   a, p) {
      if (v ~ /^unix:/) return ""
      if (v ~ /^[0-9]+$/) { a = ""; p = v }
      else if (v ~ /:[0-9]+$/) { p = v; sub(/^.*:/, "", p); a = v; sub(/:[0-9]+$/, "", a) }
      else { a = v; p = 80 }
      if (a ~ /^(127\.|\[::1\]|localhost)/) return ""
      return p
    }
    function add(list, x) { return (index(" " list " ", " " x " ")) ? list : list (list == "" ? "" : " ") x }
    { sub(/(^|[[:space:]])#.*$/, "") }
    /^[[:space:]]*stream[[:space:]]*\{/ && !insrv { instream = 1; sdepth = 0 }
    instream { o = gsub(/\{/, "{"); c = gsub(/\}/, "}"); sdepth += o - c; if (sdepth <= 0) instream = 0; next }
    /^[[:space:]]*server[[:space:]]*\{/ && !insrv { insrv = 1; depth = 0; n++; hdr[n] = ""; from[n] = ""; ports[n] = ""; acl[n] = 0; name[n] = ""; lis[n] = 0 }
    !insrv && $1 == "real_ip_header" { h_hdr = val(); next }
    !insrv && $1 == "set_real_ip_from" { h_from = add(h_from, val()); next }
    insrv {
      o = gsub(/\{/, "{"); c = gsub(/\}/, "}"); depth += o - c
      if ($1 == "real_ip_header") hdr[n] = val()
      else if ($1 == "set_real_ip_from") from[n] = add(from[n], val())
      else if ($1 == "listen") { lis[n] = 1; p = port_of(val()); if (p != "") ports[n] = add(ports[n], p) }
      else if ($1 == "server_name" && name[n] == "") {
        for (i = 2; i <= NF; i++) { g = $i; sub(/;$/, "", g); gsub(/["\047]/, "", g)
          if (g != "" && g != "_" && g != "localhost" && g ~ /^[A-Za-z0-9.*-]+$/ && g ~ /[A-Za-z]/) { name[n] = g; break } }
      }
      if ($0 ~ /(^|[{;[:space:]])deny[[:space:]]/) acl[n] = 1
      if (depth <= 0) insrv = 0
    }
    END {
      for (i = 1; i <= n; i++) {
        h = (hdr[i] != "") ? hdr[i] : h_hdr
        f = (from[i] != "") ? from[i] : h_from
        if (h == "" || h == "proxy_protocol" || f == "") continue
        if (!lis[i]) ports[i] = "80"
        if (ports[i] == "") continue
        print h "\t" f "\t" ports[i] "\t" acl[i] "\t" name[i]
      }
    }'
}
# Server blocks of one web server -> one JSON item: headers (those of the named sites with
# allow/deny first), trusted ranges, ports, how many sites have allow/deny, up to three domains.
realip_item() { # server where; extract_realip lines on stdin
  awk -F'\t' -v srv="$1" -v wh="$(cesc "$2")" '
    function put(arr, cnt, x, max) { if (x == "" || ((arr, x) in seen_) || cnt >= max) return cnt
      seen_[arr, x] = 1; out[arr, cnt] = x; return cnt + 1 }
    function js(arr, cnt, num,   i, s) { s = ""; for (i = 0; i < cnt; i++) s = s (i ? "," : "") (num ? out[arr, i] : "\"" out[arr, i] "\""); return "[" s "]" }
    function ok(x) { return x ~ /^[A-Za-z0-9._:\/*-]+$/ }
    BEGIN { nh = nf = np = nn = na = 0 }
    { line[NR] = $0 }
    END {
      if (NR == 0) exit
      for (pass = 1; pass <= 3; pass++)
        for (r = 1; r <= NR; r++) { split(line[r], c, "\t")
          rank = (c[4] == 1) ? ((c[5] != "") ? 1 : 2) : 3
          if (rank == pass && ok(c[1])) nh = put("h", nh, c[1], 4) }
      for (r = 1; r <= NR; r++) {
        split(line[r], c, "\t")
        m = split(c[2], fr, " "); for (k = 1; k <= m; k++) if (ok(fr[k])) nf = put("f", nf, fr[k], 40)
        m = split(c[3], pp, " "); for (k = 1; k <= m; k++) if (pp[k] ~ /^[0-9]+$/) np = put("p", np, pp[k] + 0, 16)
        if (c[4] == 1) { na++; if (c[5] != "" && ok(c[5])) nn = put("n", nn, c[5], 3) }
      }
      printf "{\"server\":\"%s\",\"where\":\"%s\",\"hdr\":%s,\"from\":%s,\"ports\":%s,\"acl\":%d,\"names\":%s}", \
        srv, wh, js("h", nh, 0), js("f", nf, 0), js("p", np, 1), na, js("n", nn, 0)
    }'
}
words() { tr '\n' ' ' | tr -s ' ' | sed 's/^ //; s/ $//'; }  # строки в одну, без раскрытия "*"
REALIP=""
realip_add() { [ -n "$1" ] && REALIP="$REALIP${REALIP:+,}$1"; return 0; }
# pod name by the container id: the kubelet symlink /var/log/containers/<pod>_<ns>_<container>-<id>.log
pod_of() {
  local l base rest
  for l in /var/log/containers/*-"$1".log; do
    [ -e "$l" ] || continue
    base=${l##*/}; rest=${base#*_}; printf '%s/%s' "${rest%%_*}" "${base%%_*}"; return 0
  done
  echo pod
}
collect_realip_nginx() {
  local id pid name
  if command -v nginx >/dev/null 2>&1 && pgrep -x nginx >/dev/null 2>&1; then
    nginx -T 2>/dev/null | extract_realip | realip_item nginx host
    echo
  fi
  nginx_container_ids | while read -r id pid; do
    if command -v docker >/dev/null 2>&1 && name=$(docker inspect -f '{{.Name}}' "$id" 2>/dev/null); then
      dx_ok "$id" "$pid" || continue
      dxe 0 "$id" nginx -T 2>/dev/null | extract_realip | realip_item nginx "${name#/}"
    elif [ -d "/proc/$pid/root/etc/nginx" ]; then
      root_cat "$pid" /etc/nginx/nginx.conf '/etc/nginx/conf.d/*.conf' '/etc/nginx/sites-enabled/*' \
        | extract_realip | realip_item nginx "pod $(pod_of "$id")"
    fi
    echo
  done
}
# Caddy: its live config from the admin endpoint. trusted_proxies (private_ranges arrives already
# expanded), client_ip_headers (X-Forwarded-For when not set), the client_ip matcher - the
# allow/deny that believes the header; remote_ip with "forwarded":true (before Caddy 2.7) believes
# X-Forwarded-For from anyone. Without the admin endpoint we do not know - nothing is printed.
caddy_realip() { # the live config on stdin -> one extract_realip line, nothing without trust
  local cfg from hdr ports acl
  cfg=$(tr -d '\n' | head -c 4000000)
  from=$(printf '%s' "$cfg" | grep -o '"trusted_proxies":{[^}]*}' | grep -o '"ranges":\[[^]]*\]' \
    | grep -o '"[^"]*"' | tr -d '"' | grep -v '^ranges$')
  printf '%s' "$cfg" | grep -q '"forwarded":true' && from="$from *"
  [ -n "$(printf '%s' "$from" | tr -d ' \n')" ] || return 0
  hdr=$(printf '%s' "$cfg" | grep -o '"client_ip_headers":\[[^]]*\]' | head -n 1 | grep -o '"[^"]*"' | tr -d '"' | grep -v '^client_ip_headers$')
  [ -n "$hdr" ] || hdr=X-Forwarded-For
  ports=$(printf '%s' "$cfg" | grep -o '"listen":\[[^]]*\]' | grep -o ':[0-9]*"' | tr -d ':"' | sort -u)
  [ -n "$ports" ] || ports="80 443"
  acl=$(printf '%s' "$cfg" | grep -o '"client_ip":{\|"forwarded":true' | wc -l)
  [ "$acl" -gt 0 ] && acl=1 || acl=0
  printf '%s\t%s\t%s\t%s\t\n' "$(printf '%s\n' "$hdr" | awk 'NF {print $1; exit}')" "$(printf '%s' "$from" | words)" \
    "$(printf '%s' "$ports" | words)" "$acl"
}
collect_realip_caddy() {
  local p pid cid where
  for p in /proc/[0-9]*; do
    [ "$(cat "$p/comm" 2>/dev/null)" = caddy ] || continue
    pid=${p#/proc/}
    cid=$(grep -o '[0-9a-f]\{64\}' "$p/cgroup" 2>/dev/null | tail -n 1)
    if [ -z "$cid" ]; then
      where=host
    elif command -v docker >/dev/null 2>&1 && where=$(docker inspect -f '{{.Name}}' "$cid" 2>/dev/null); then
      where=${where#/}
    else
      continue
    fi
    caddy_get "$pid" /config/ | caddy_realip | realip_item caddy "$where"
    echo
  done
}
# Traefik: entryPoints.<name>.forwardedHeaders.insecure / trustedIPs in its arguments or its static
# config file. Its ipAllowList looks at the connection address, not at the headers, unless an
# ipStrategy (depth, excludedIPs) is set: only those count as allow/deny that believe the header
# (docker labels, arguments, the static file).
collect_realip_traefik() {
  local p pid cid where args files from acl ports f conf
  for p in /proc/[0-9]*; do
    [ "$(cat "$p/comm" 2>/dev/null)" = traefik ] || continue
    pid=${p#/proc/}
    cid=$(grep -o '[0-9a-f]\{64\}' "$p/cgroup" 2>/dev/null | tail -n 1)
    if [ -z "$cid" ]; then
      where=host
    elif command -v docker >/dev/null 2>&1 && where=$(docker inspect -f '{{.Name}}' "$cid" 2>/dev/null); then
      where=${where#/}
    else
      where="pod $(pod_of "$cid")"
    fi
    args=$(tr '\0' '\n' < "$p/cmdline" 2>/dev/null)
    # the static config as Traefik sees it, inside its root
    files=$(printf '%s\n' "$args" | sed -n 's/^--configfile=//Ip')
    # shellcheck disable=SC2086
    conf=$(root_cat "$pid" $files /etc/traefik/traefik.yml /etc/traefik/traefik.yaml /etc/traefik/traefik.toml)
    from=$(printf '%s\n' "$args" | grep -iE '^--entrypoints\.[^.]+\.forwardedheaders\.trustedips=' | sed 's/^[^=]*=//' | tr ',' ' ')
    printf '%s\n' "$args" | grep -qiE '^--entrypoints\.[^.]+\.forwardedheaders\.insecure(=true)?$' && from="$from *"
    if [ -n "$conf" ]; then
      from="$from $(printf '%s\n' "$conf" | awk '
        tolower($0) ~ /forwardedheaders/ { left = 8; next }
        left > 0 { left--
          if (tolower($0) ~ /insecure[[:space:]]*[:=][[:space:]]*true/) print "*"
          s = $0; while (match(s, /[0-9a-fA-F.:]+\/[0-9]+/)) { print substr(s, RSTART, RLENGTH); s = substr(s, RSTART + RLENGTH) } }')"
    fi
    [ -n "$(printf '%s' "$from" | tr -d ' \n')" ] || continue
    acl=0
    { printf '%s\n' "$args"; printf '%s\n' "$conf"
      command -v docker >/dev/null 2>&1 && for c in $(label_containers); do docker inspect --format '{{json .Config.Labels}}' "$c" 2>/dev/null; done
    } | grep -qi 'ipstrategy' && acl=1
    ports=$(printf '%s\n' "$args" | sed -n 's/^--entrypoints\.[^.]*\.address=.*:\([0-9][0-9]*\).*$/\1/Ip' | sort -u)
    [ -n "$ports" ] || ports="80 443"
    printf 'X-Forwarded-For\t%s\t%s\t%s\t\n' "$(printf '%s' "$from" | words)" "$(printf '%s' "$ports" | words)" "$acl" \
      | realip_item traefik "$where"
    echo
  done
}
while IFS= read -r line; do realip_add "$line"; done < <(collect_realip_nginx; collect_realip_caddy; collect_realip_traefik)
REALIPOUT=/var/lib/kervax/report.d/web-realip.json
printf '{"v":1,"ts":%s,"items":[%s]}\n' "$(date +%s)" "$REALIP" > "$REALIPOUT.tmp.$$"
chmod 0644 "$REALIPOUT.tmp.$$"
mv -f "$REALIPOUT.tmp.$$" "$REALIPOUT"

NGINX=$(collect_nginx | sort -u)
APACHE=$(collect_apache | sort -u)
CADDY=$(collect_caddy | sort -u)
TRAEFIK=$(collect_traefik | sort -u)

# JSON without jq: escape quotes just in case and join the array
json_arr() { awk 'BEGIN{printf "["} {gsub(/[\\"]/,""); printf "%s\"%s\"", (NR>1?",":""), $0} END{printf "]"}'; }
put() { [ $c -eq 1 ] && printf ','; printf '"%s":' "$1"; printf '%s\n' "$2" | json_arr; c=1; }
{
  printf '{'
  c=0
  [ -n "$NGINX" ]  && put nginx  "$NGINX"
  [ -n "$APACHE" ] && put Apache "$APACHE"
  [ -n "$CADDY" ]  && put Caddy  "$CADDY"
  [ -n "$TRAEFIK" ] && put Traefik "$TRAEFIK"
  printf '}\n'
} > "$TMP"
mv -f "$TMP" "$OUT"
chmod 0644 "$OUT"
HELPER_EOF
chmod 0755 "$HELPER.new" && mv -f "$HELPER.new" "$HELPER"
chmod 0755 "$HELPER"

# -- счёт запросов в минуту (root, раз в минуту) --
cat > "$RATE.new" <<'RATE_EOF'
#!/usr/bin/env bash
# Сколько строк добавилось в каждый access-лог с прошлого запуска -> запросов в минуту.
# Карту лог -> домены пишет сборщик доменов (web-logs.tsv). Из новых строк берем код ответа
# и путь, в web-rate.json уходят числа, домены, коды, пути без query и до пяти последних
# строк с 5xx (значения секретов в query замаскированы здесь же, на ноде). У Caddy логов
# нет - там разница его собственных счетчиков запросов с прошлого запуска.
set -u
# the journal, whatever a call redirects: why nothing ran in a container (nsx)
exec {NSX_ERR}>&2
# Кладём в report.d: агент отдаёт этот каталог панели как есть, своей версии ему для
# новых блоков не нужно.
OUT=/var/lib/kervax/report.d/web-rate.json
MAP=/var/lib/kervax/web-logs.tsv
STATE=/var/lib/kervax/web-rate.state
TMP="$OUT.tmp.$$"
NEW="$STATE.tmp.$$"
# stopped half way (a SIGTERM), the run leaves none of its scratch files behind
trap 'rm -f "$TMP" "$NEW"; [ -z "${ETMP:-}" ] || rm -rf "$ETMP"' EXIT
trap 'exit 143' TERM INT HUP
CAP=$((64 * 1024 * 1024))     # больше за раз не вычитываем
SAMPLE=$((8 * 1024 * 1024))   # на таком куске оцениваем среднюю длину строки
TAB=$(printf '\t')

now=$(date +%s)
: > "$NEW"
ITEMS=""
TOTAL=0
T5=0
# Счетчик пропавших логов - здесь, а не внутри разбора карты. Раньше он заводился только
# когда карта не пустая, а проверялся всегда: на ноде, где логов не нашлось (nginx из пода
# ушел, Caddy без метрик), set -u ронял скрипт раньше, чем тот убирал старый блок. Блок
# многочасовой давности так и уезжал в панель (corp-landings), а юнит падал раз в минуту.
MISSING=0
# Сколько логов пропущено из-за того, что прошлый запуск был только что (меньше 20 секунд
# назад): установка helper'а считает руками, и тут же срабатывает таймер. Такой запуск не
# должен убирать свежий блок прошлого - раньше раздел "Веб" в панели пропадал на минуту.
SOON=0

esc() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g' | tr -d '\000-\037'; }
sites_json() { tr ' ' '\n' | awk 'BEGIN{printf "["} {gsub(/[\\"]/,""); if($0=="")next; printf "%s\"%s\"", (n++?",":""), $0} END{printf "]"}'; }

# Почему nginx отвечал 502/504 (0.26): строки его error-лога про upstream -> вид отказа и
# адрес. Общие функции счетчика access-логов (там строки ошибок идут в тот же поток контейнера)
# и разбора error-лога хостового nginx. Вид - по тексту nginx и errno в скобках:
#   refused - (111) порт закрыт, сервис не запущен или перезапускается
#   busy    - (11) на unix-сокет: очередь соединений полна (php-fpm listen.backlog)
#   nofile  - (2) сокета нет: сервис не запущен
#   perm    - (13) нет прав на сокет
#   ctimeout/timeout - не дождался соединения / ответа (proxy_connect_timeout, proxy_read_timeout)
#   nolive  - все серверы группы upstream помечены упавшими
#   unreach - (101, 112, 113) сеть или хост недоступны
#   closed/reset - закрыл или сбросил соединение, не ответив до конца
#   bighdr, resolve, ssl, bad - заголовок больше буфера, имя не резолвится, TLS к бэкенду,
#   ответ не по протоколу; other - прочее "while ... upstream"
# Не про upstream: "FastCGI sent in stderr" (это вывод PHP, а не отказ связи) и все, что
# "while sending to client" (клиент ушел сам). Уровни ниже error (warn, info) не берем.
UPFN='
    function up_kind(l) {
      if (l !~ /\[(error|crit|alert)\]/) return ""
      if (l ~ /FastCGI sent in stderr|while sending to client/) return ""
      if (l ~ /no live upstreams/) return "nolive"
      if (l ~ /could not be resolved/) return "resolve"
      if (l !~ /upstream/) return ""
      if (l ~ /upstream timed out|\(110: /) return (l ~ /while connecting to upstream/) ? "ctimeout" : "timeout"
      if (l ~ /\(111: /) return "refused"
      if (l ~ /\(11: /) return "busy"
      if (l ~ /\(2: /) return "nofile"
      if (l ~ /\(13: /) return "perm"
      if (l ~ /\((101|112|113): /) return "unreach"
      if (l ~ /prematurely closed/) return "closed"
      if (l ~ /\((104|32): /) return "reset"
      if (l ~ /too big header/) return "bighdr"
      if (l ~ /SSL/) return "ssl"
      if (l ~ /upstream sent/) return "bad"
      if (l ~ /while [a-z ]*upstream/) return "other"
      return ""
    }
    # адрес без схемы и пути: 172.18.0.5:8000, unix:/run/php/php8.3-fpm.sock, имя группы
    # upstream у "no live upstreams"; в json-логе докера кавычка экранирована
    function up_addr(l,   a) {
      if (match(l, /upstream: \\?"[a-z0-9]+:\/\/[^"\\]*/)) {
        a = substr(l, RSTART, RLENGTH); sub(/^upstream: \\?"[a-z0-9]+:\/\//, "", a)
        if (a ~ /^unix:/) sub(/:[^:]*$/, "", a)
        else sub(/\/.*$/, "", a)
      } else if (match(l, /[*][0-9]+ [^ ]+ could not be resolved/)) {
        a = substr(l, RSTART, RLENGTH); sub(/^[*][0-9]+ /, "", a); sub(/ could not be resolved$/, "", a)
      } else if (match(l, /connect\(\) to [^ ]+ failed/)) {
        a = substr(l, RSTART + 13, RLENGTH - 20)
      } else a = "?"
      gsub(/[^A-Za-z0-9._:\/@\[\]-]/, "", a)
      return (a == "") ? "?" : substr(a, 1, 120)
    }
    function up_take(l,   k) { k = up_kind(l); if (k != "") un[up_addr(l) SUBSEP k]++ }
    # пять самых частых "адрес + вид" в минуту; c - имя upstream у ingress-nginx (из его
    # access-строк с 5xx: там [ns-svc-port] стоит перед адресом пода)
    function up_out(el, kk,   t, best, bn, x, k, sp, v) {
      printf "["; k = 0
      for (t = 0; t < 5; t++) {
        best = ""; bn = 0
        for (x in un) if (un[x] > bn) { best = x; bn = un[x] }
        if (best == "") break
        split(best, sp, SUBSEP)
        v = bn * 60 * kk / el; if (v < 1) v = 1
        printf "%s{\"u\":\"%s\",\"k\":\"%s\",\"n\":%.0f%s}", (k++ ? "," : ""), sp[1], sp[2], v, \
          ((sp[1] in ing) ? ",\"c\":\"" ing[sp[1]] "\"" : "")
        delete un[best] }
      printf "]\n"
    }
'

# Строки -> «всего 5xx 4xx нераспознано». Код ответа ищем четырьмя способами, потому что
# формат лога у всех свой: после кавычки с запросом (combined, в том числе внутри
# docker-json, где кавычка экранирована), перед ней (так пишет loki-gateway: `204 "POST
# ...`), полем через табуляцию (ingress-nginx) и как "status":503 в json-логах. Не нашли -
# строка идёт в «нераспознано»: без этого «ошибок ноль» и «код не нашёлся» выглядели бы
# одинаково.
# $1 - формат лога с доменом (пусто - не делим), $2 - секунд с прошлого счета, $3 - во сколько
# раз домножать (большой прирост считается выборкой). Пятая строка вывода - домены:
# [{"h":"site","rpm":N,"e5":N}] в минуту, по убыванию ошибок, потом запросов. Шестая (0.26) -
# почему 502/504: [{"u":"адрес","k":"вид","n":N}] в минуту, см. UPFN.
count_codes() {
  awk -v fmt="${1:-}" -v el="${2:-60}" -v kk="${3:-1}" "$UPFN"'
    # План формата: L[0] V[1] L[1] V[2] ... V[N] L[N] - кусок текста, переменная, кусок.
    # Домен в строке - текст между L[i-1] и L[i] для его переменной. Только index/substr:
    # у mawk нет захвата групп в match.
    function plan(f,   i, j, nm) {
      N = 0; L[0] = ""
      while (f != "") {
        i = index(f, "$")
        if (i == 0) { L[N] = L[N] f; break }
        L[N] = L[N] substr(f, 1, i - 1); f = substr(f, i + 1)
        if (substr(f, 1, 1) == "{") { j = index(f, "}"); nm = substr(f, 2, j - 2); f = substr(f, j + 1) }
        else if (match(f, /^[A-Za-z0-9_]+/)) { nm = substr(f, 1, RLENGTH); f = substr(f, RLENGTH + 1) }
        else { L[N] = L[N] "$"; continue }
        N++; V[N] = nm; L[N] = ""
      }
    }
    function hostof(x,   i, p, k, v) {
      if (substr(x, 1, length(L[0])) != L[0]) return ""
      p = length(L[0]) + 1
      for (i = 1; i <= HI; i++) {
        if (L[i] == "") { v = substr(x, p); break }  # переменная последняя: до конца строки
        k = index(substr(x, p), L[i])
        if (k == 0) return ""
        v = substr(x, p, k - 1); p += k - 1 + length(L[i])
      }
      v = tolower(v); sub(/:[0-9]+$/, "", v); sub(/\.$/, "", v)
      if (v == "" || v == "-" || v !~ /^[a-z0-9.*_-]+$/) return ""
      return v
    }
    BEGIN {
      HI = 0
      if (fmt != "") {
        plan(fmt)
        for (i = 1; i <= N && !HI; i++) if (V[i] == "host" || V[i] == "http_host" || V[i] == "server_name") HI = i
        # домен посреди двух переменных без текста между ними не отделить
        if (HI && L[HI] == "" && HI < N) HI = 0
      }
    }
    # Строка ошибки для панели (helper 0.19): без обертки json-лога докера и префикса CRI,
    # значения секретов в query замаскированы (token=***), только печатные ASCII - один
    # кривой байт ронял бы JSON отчета, - не длиннее 400 символов. Докер в json-логе пишет
    # & как \u0026: без раскодирования маска token= не сработала бы.
    function clean(s,   l, out, eq) {
      if (s ~ /^\{"log":"/) {
        sub(/^\{"log":"/, "", s); sub(/\\n","stream".*$/, "", s)
        gsub(/\\"/, "\"", s); gsub(/\\u0009|\\t/, " ", s)
        gsub(/\\u0026/, "\\&", s); gsub(/\\u003c/, "<", s); gsub(/\\u003e/, ">", s)
      }
      sub(/^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[^ ]* (stdout|stderr) [FP] /, "", s)
      out = ""; l = tolower(s)
      while (match(l, /[?&;](access_token|api_key|apikey|token|secret|password|passwd|pass|pwd|auth|signature|sig|session|sid|key|hash|code)=[^& "]*/)) {
        eq = index(substr(l, RSTART, RLENGTH), "=")
        out = out substr(s, 1, RSTART + eq - 1) "***"
        s = substr(s, RSTART + RLENGTH); l = substr(l, RSTART + RLENGTH)
      }
      s = out s
      gsub(/[^ -~]/, "?", s)
      return substr(s, 1, 400)
    }
    # JSON-экранирование по символу: gsub с обратными слэшами в замене gawk и mawk
    # понимают по-разному
    function jesc(s,   i, c, out) {
      out = ""
      for (i = 1; i <= length(s); i++) {
        c = substr(s, i, 1)
        if (c == "\\") out = out "\\\\"
        else if (c == "\"") out = out "\\\""
        else out = out c
      }
      return out
    }
    # Строки error-лога nginx («2026/09/26 09:25:31 [error] 29#29: ... request: "GET
    # /.env"») идут в тот же поток контейнера, но это не запросы: у них нет кода, и
    # они раздували и «всего», и «без кода». В счет запросов не идут; с 0.26 из них берем,
    # почему nginx не достучался до upstream.
    # "limiting requests" (0.28) - limit_req срезал запрос: 503 без upstream тогда не "нет подов"
    /[0-9][0-9][0-9][0-9]\/[0-9][0-9]\/[0-9][0-9] [0-9][0-9]:[0-9][0-9]:[0-9][0-9] \[(emerg|alert|crit|error|warn|notice|info|debug)\]/ { if ($0 ~ /limiting requests/) lim++; up_take($0); next }
    { s=""
      if (match($0, /\\?"[ \t]+[1-5][0-9][0-9]([ \t]|$)/)) { s=substr($0,RSTART,RLENGTH); gsub(/[^0-9]/,"",s) }
      else if (match($0, /[ \t][1-5][0-9][0-9][ \t]+\\?"[A-Z]+ /)) { s=substr($0,RSTART+1,3) }
      else if (match($0, /"status"[ \t]*:[ \t]*"?[1-5][0-9][0-9]/)) { s=substr($0,RSTART+RLENGTH-3,3) }
      else if (match($0, /\t[1-5][0-9][0-9]\t/)) { s=substr($0,RSTART+1,3) }
      # тот же формат с табуляцией, но через json-лог докера: там таб закодирован как
      # \u0009 (feed-a), а иной кодировщик пишет \t
      else if (match($0, /\\u0009[1-5][0-9][0-9]\\u0009/)) { s=substr($0,RSTART+6,3) }
      else if (match($0, /\\t[1-5][0-9][0-9]\\t/)) { s=substr($0,RSTART+2,3) }
      # Кода нет. Если в строке есть сам запрос («GET /x HTTP/1.1») - это запрос в
      # незнакомом формате, его считаем и помечаем «без кода». Иначе это вовсе не access-
      # строка: служебный вывод контроллера (klog у ingress-nginx: «I0926 15:01:57
      # admission.go:149] ...»), вывод приложения, пустая строка - такое не считаем, иначе
      # на stats-dev 73 строки контроллера в минуту выглядели как 73 запроса.
      if (s=="") {
        if ($0 ~ /[A-Z][A-Z][A-Z]+ \/[^ ]* HTTP\/[0-9]/) { n++; u++ }
        next }
      n++
      c=s+0
      if (HI) {
        x = $0
        # json-лог докера: снимаем обертку и раскрываем то, что докер закодировал. Табуляцию
        # он пишет как \u0009 (а иной кодировщик как \t), а в формате она настоящая: формат с
        # \t между полями (web-c) иначе не совпадал ни с одной строкой
        if (x ~ /^\{"log":"/) {
          sub(/^\{"log":"/, "", x); sub(/\\n","stream".*$/, "", x)
          gsub(/\\u0009|\\t/, "\t", x); gsub(/\\"/, "\"", x)
        }
        sub(/^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[^ ]* (stdout|stderr) [FP] /, "", x)
        h = hostof(x)
        if (h == "") h = "-"
        hn[h]++; if (c >= 500) he5[h]++
      }
      if (c>=500) {
        e5++; c5[s]++
        sl[nl % 5] = $0; nl++  # последние пять строк с 5xx - для панели
        # ingress-nginx: "[ns-svc-port] [альтернативный] адрес_пода" - имя для адреса из error-строки
        if (match($0, /\[[A-Za-z0-9_.-]+\] \[[^]]*\] [0-9.]+:[0-9]+/)) {
          q = substr($0, RSTART, RLENGTH); ad = q; sub(/^.*\] /, "", ad)
          ing[ad] = substr(q, 2, index(q, "]") - 2) }
        # 503 без upstream (0.28): у ingress-nginx за [ns-svc-port] [альтернативный] сразу "-"
        # вместо адреса - nginx ответил сам, не спросив под: у сервиса нет живых подов (или
        # limit_req, см. END). Такой ответ - 190 байт за 0.000 с
        else if (s == "503" && match($0, /\[[A-Za-z0-9_.-]+\] \[[^]]*\] - /)) {
          q = substr($0, RSTART + 1, RLENGTH); ne[substr(q, 1, index(q, "]") - 1)]++ }
        # Путь запроса с ошибкой: «МЕТОД /путь» ищем где угодно в строке - так он
        # находится во всех форматах. Query отрезаем (там бывают токены), номера и
        # длинные hex-идентификаторы сворачиваем, чтобы /user/123 и /user/456 были одним
        # путём и чтобы идентификаторы не уезжали в панель.
        if (match($0, /[A-Z][A-Z][A-Z]+ \/[^ "\\?]*/)) {
          q=substr($0,RSTART,RLENGTH); sub(/^[A-Z]+ /,"",q)
          m=split(q, seg, "/"); q=""
          for (i=2;i<=m;i++) {
            g=seg[i]
            if (length(g)>=16 && g ~ /^[0-9a-fA-F-]+$/) g="{id}"
            else gsub(/[0-9][0-9]+/,"{n}",g)
            q=q "/" g }
          if (q=="") q="/"
          gsub(/[^A-Za-z0-9\/_.~%:+,;=@!$&()*{}-]/,"",q)
          p5[substr(q,1,80)]++ }
      }
      else if (c>=400) e4++ }
    END {
      printf "%d %d %d %d\n", n+0, e5+0, e4+0, u+0
      # коды 5xx: {"502":30,"504":11}
      printf "{"; k=0
      for (x in c5) { printf "%s\"%s\":%d", (k++?",":""), x, c5[x] }
      printf "}\n"
      # пять самых частых путей с ошибками - сортировки в mawk нет, выбираем максимум
      printf "["; k=0
      for (t=0;t<5;t++) {
        best=""; bn=0
        for (x in p5) if (p5[x]>bn) { best=x; bn=p5[x] }
        if (best=="") break
        printf "%s{\"p\":\"%s\",\"n\":%d}", (k++?",":""), best, bn
        delete p5[best] }
      printf "]\n"
      # сами строки с 5xx, последние пять, очищенные (см. clean)
      printf "["; k=0
      for (t = (nl > 5 ? nl - 5 : 0); t < nl; t++) printf "%s\"%s\"", (k++?",":""), jesc(clean(sl[t % 5]))
      printf "]\n"
      # домены: десять самых важных - сначала по ошибкам, потом по запросам
      printf "["; k=0
      if (el < 1) el = 60
      for (t=0;t<10;t++) {
        best=""; be=-1; bq=-1
        for (x in hn) if (he5[x]+0 > be || (he5[x]+0 == be && hn[x] > bq)) { best=x; be=he5[x]+0; bq=hn[x] }
        if (best=="") break
        printf "%s{\"h\":\"%s\",\"rpm\":%.0f,\"e5\":%.0f}", (k++?",":""), best, hn[best]*60*kk/el, be*60*kk/el
        delete hn[best] }
      printf "]\n"
      for (x in ne) un[x SUBSEP (lim ? "limit" : "noep")] += ne[x]
      up_out(el, kk) }'
}

# Error-лог хостового nginx (0.26): только строки про upstream, и только сайтов этого
# access-лога (поле "server:" строки). Строки сайтов, которых нет ни у одного access-лога с этим
# error-логом (server_name _, regexp), берет первый из них - иначе они пропали бы.
# $1 - домены этого лога, $2 - 1, если он первый, $3 - все домены этого error-лога,
# $4 - секунд с прошлого чтения, $5 - множитель (кусок больше ECAP считается выборкой)
up_errlog() {
  # домены - файлом, а не через -v: один аргумент команды не бывает больше 128 КБ
  awk -v first="$2" -v el="$4" -v kk="$5" "$UPFN"'
    NR == FNR { n = split($0, w, " "); for (i = 1; i <= n; i++) if (FNR == 1) mine[w[i]] = 1; else known[w[i]] = 1
                next }
    { sv = ""; if (match($0, /, server: [^,]*/)) sv = substr($0, RSTART + 10, RLENGTH - 10)
      if ((sv in mine) || (first && !(sv in known))) up_take($0) }
    END { if (el < 1) el = 60; up_out(el, kk) }' <(printf '%s\n%s\n' "$1" "$3") -
}

# Новый кусок каждого error-лога из карты - один раз за запуск, сколько бы access-логов его ни
# делили, и до разбора access-логов: иначе лог, пропущенный в этот раз (первый запуск,
# ротация), не записал бы и точку отсчета error-лога. Из куска оставляем только строки про
# upstream - дальше его читают по разу на каждый access-лог.
ECAP=$((16 * 1024 * 1024))
declare -A EL_FILE=() EL_EL=() EL_K=() EL_FIRST=() EL_ALL=()
ETMP=""
errlog_chunk() {  # $1 - путь error-лога
  local f="$1" ino size prev pino psize pts el delta k chunk
  [ -f "$f" ] || return 0
  ino=$(stat -c %i "$f" 2>/dev/null) || return 0
  size=$(stat -c %s "$f" 2>/dev/null) || return 0
  prev=$(awk -F"$TAB" -v p="err:$f" '$1==p{print $2, $3, $4; exit}' "$STATE" 2>/dev/null)
  # shellcheck disable=SC2086
  set -- $prev
  pino="${1:-}"; psize="${2:-0}"; pts="${3:-0}"
  if ! { [ -n "$pino" ] && [ "$pino" = "$ino" ] && [ "$size" -ge "$psize" ]; }; then
    printf '%s\t%s\t%s\t%s\n' "err:$f" "$ino" "$size" "$now" >> "$NEW"
    return 0
  fi
  el=$((now - pts))
  if [ "$el" -lt 20 ]; then
    printf '%s\t%s\t%s\t%s\n' "err:$f" "$pino" "$psize" "$pts" >> "$NEW"
    return 0
  fi
  printf '%s\t%s\t%s\t%s\n' "err:$f" "$ino" "$size" "$now" >> "$NEW"
  delta=$((size - psize))
  [ "$delta" -gt 0 ] || return 0
  [ -n "$ETMP" ] || ETMP=$(mktemp -d /var/lib/kervax/web-err.XXXXXX) || return 0
  chunk="$ETMP/${#EL_FILE[@]}"
  k=1
  if [ "$delta" -le "$ECAP" ]; then
    tail -c "+$((psize + 1))" "$f" 2>/dev/null
  else
    k=$((delta / ECAP + 1))
    tail -c "$ECAP" "$f" 2>/dev/null
  fi | grep -aE '\[(error|crit|alert)\].*(upstream|could not be resolved)' > "$chunk" 2>/dev/null
  EL_FILE[$f]=$chunk; EL_EL[$f]=$el; EL_K[$f]=$k
}

# Адрес контейнера docker -> его имя: "kervax-backend-1:8000" понятнее, чем "172.18.0.5:8000".
# Один вызов докера за запуск и только если есть что называть.
IPMAP=""
IPMAP_DONE=0
ipmap_load() {
  IPMAP_DONE=1
  command -v docker >/dev/null 2>&1 || return 0
  # shellcheck disable=SC2046
  IPMAP=$(docker ps -q 2>/dev/null | xargs -r docker inspect \
          -f '{{.Name}}{{range .NetworkSettings.Networks}} {{.IPAddress}}{{end}}' 2>/dev/null | sed 's#^/##')
}
# Files of a server process as it sees them: inside its own root, never by the host's path walk
# through /proc/PID/root (an absolute symlink or ".." in a container leads there to the host).
# Patterns are expanded. Without python3 a container's are read inside its namespaces as its user
ROOTIO=/lib65/kervax/kervax-web-rootio.py
ROOTIO_PY=$(command -v python3 2>/dev/null || true)
[ -n "$ROOTIO_PY" ] || [ ! -x /usr/libexec/platform-python ] || ROOTIO_PY=/usr/libexec/platform-python
[ -f "$ROOTIO" ] || ROOTIO_PY=""
HOSTMNT=$(readlink /proc/1/ns/mnt 2>/dev/null) || HOSTMNT=""
# nsenter enters namespaces only: what runs from a container's mount namespace stays in the helper's
# cgroup, outside the container's device cgroup (a device node made by the container's root opens
# there) and its pids limit. nsx moves the child into the cgroup of the process first (cgroup v2: its
# one cgroup; v1: devices, and pids where it is mounted, never memory) and runs nothing when it
# cannot: 125, and a line in the journal. Nor when it may cost the container its memory: on v2 with
# too little left under a memory.max of its cgroup or any above it (cg_of: a quarter of that limit,
# 8 to 64 MiB; half of it, 16 to 64 MiB, under memory.oom.group), page cache the kernel
# can drop counted as free (122; the child counts
# against that limit, and with memory.oom.group the whole container would be killed for it), and the
# child asks the OOM killer to take it first (oom_score_adj 1000). Nor in a frozen (paused) cgroup:
# 123 at once instead of the timeout. timeout stays in the helper's own cgroup.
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
nsx() { # pid seconds "nsenter options" command... -> the command in those namespaces of pid, with -m in its cgroup too
  local p=$1 t=$2 o=$3 l r=0 f=()
  shift 3
  case " $o " in
    *" -m "*)
      l=$(cg_of "$p") || r=$?
      [ "$r" != 0 ] || [ -n "$l" ] || r=1
      case "$r" in
        0) mapfile -t f <<< "$l" ;;
        2) echo "pid $p: too little memory left under the memory limit of its cgroup, nothing run in its namespaces" >&"${NSX_ERR:-2}"
           return 122 ;;
        3) echo "pid $p: its cgroup is frozen (paused), nothing run in its namespaces" >&"${NSX_ERR:-2}"
           return 123 ;;
        *) echo "pid $p: cannot join its cgroup, nothing run in its namespaces" >&"${NSX_ERR:-2}"
           return 125 ;;
      esac ;;
  esac
  # shellcheck disable=SC2016,SC2086
  timeout -k 2 "$t" /bin/sh -c 'echo 1000 > /proc/self/oom_score_adj || exit 125
while [ "$1" != -- ]; do echo $$ > "$1" || exit 125; shift; done; shift; exec "$@"' \
    sh ${f[@]+"${f[@]}"} -- nsenter -t "$p" $o -- "$@"
}
root_cat() { # pid path-or-pattern...
  local p=$1 g f u
  shift
  if [ -n "$ROOTIO_PY" ]; then "$ROOTIO_PY" -I "$ROOTIO" cat "$p" 4194304 "$@" 2>/dev/null; return; fi
  if [ -n "$HOSTMNT" ] && [ "$(readlink "/proc/$p/ns/mnt" 2>/dev/null)" = "$HOSTMNT" ] \
     && [ "$(stat -L -c %d:%i "/proc/$p/root" 2>/dev/null)" = "$(stat -L -c %d:%i /)" ]; then
    for g in "$@"; do
      for f in $g; do [ -f "$f" ] && cat -- "$f" 2>/dev/null; done
    done
    return 0
  fi
  # without python3: inside the server's own namespaces, as its own user (root of a container as
  # nobody), by its own sh and cat - nothing of the host is reached from there
  read -r u g < <(awk '/^Uid:/ { u = $2 } /^Gid:/ { g = $2 } END { if (u != "") print u, g }' "/proc/$p/status" 2>/dev/null) \
    && [ -n "$u" ] || return 1
  [ "$u" = 0 ] && { u=65534; g=65534; }
  # its network namespace too, and its cgroup (nsx): the container's own sh runs there confined
  # like the container itself
  nsx "$p" 10 "-m -n -p -S $u -G $g" /bin/sh -c \
    'for g in "$@"; do for f in $g; do [ -f "$f" ] && cat -- "$f"; done; done; exit 0' sh "$@" 2>/dev/null
}
# Upstream ingress-nginx -> namespace, сервис, Ingress и хосты (0.28): строка "имя TAB ns/сервис
# TAB ingress TAB хосты". Берем из nginx.conf контроллера внутри его корня (root_cat): у каждого
# location там set $namespace, $ingress_name, $service_name и $proxy_upstream_name, а выше -
# server_name. Только когда есть 503 без upstream, один раз за запуск.
INGMAP=""
INGMAP_DONE=0
ingmap_load() {
  INGMAP_DONE=1
  INGMAP=$(for p in /proc/[0-9]*; do
      [ "$(cat "$p/comm" 2>/dev/null)" = nginx ] || continue
      tr '\0' ' ' < "$p/cmdline" 2>/dev/null | grep -q 'master process' || continue
      root_cat "${p#/proc/}" /etc/nginx/nginx.conf
    done | ing_conf)
}
# до трех хостов на upstream; только имена из [A-Za-z0-9_.-], иначе JSON отчета сломается
ing_conf() {
  awk '
    function v(x) { gsub(/[";]/, "", x); return (x ~ /^[A-Za-z0-9_.-]+$/) ? x : "" }
    $1 == "server" && $2 == "{" { h = ns = ig = sv = "" }
    $1 == "server_name" { h = $2; sub(/;$/, "", h); if (h == "_" || h !~ /^[A-Za-z0-9.*_-]+$/) h = "" }
    $1 == "set" && $2 == "$namespace" { ns = v($3) }
    $1 == "set" && $2 == "$ingress_name" { ig = v($3) }
    $1 == "set" && $2 == "$service_name" { sv = v($3) }
    $1 == "set" && $2 == "$proxy_upstream_name" {
      u = v($3); if (u == "" || ns == "" || sv == "") next
      who[u] = ns "/" sv; ing[u] = ig
      if (h != "" && !((u, h) in seen) && nh[u] < 3) { seen[u, h] = 1; nh[u]++; hs[u] = hs[u] (hs[u] == "" ? "" : " ") h } }
    END { for (u in who) printf "%s\t%s\t%s\t%s\n", u, who[u], ing[u], hs[u] }'
}
ing_names() {  # $1 - JSON из up_out; к "noep" и "limit" дописываем "s" (ns/сервис), "i" и "h"
  [ -n "$INGMAP" ] || { printf '%s' "$1"; return; }
  # карта - файлом, а не через -v: в кластере с сотнями Ingress она больше 128 КБ, предела одного
  # аргумента команды
  printf '%s' "$1" | awk '
    NR == FNR { if (split($0, f, "\t") >= 2) { sv[f[1]] = f[2]; ig[f[1]] = f[3]; hs[f[1]] = f[4] }; next }
    { out = ""; s = $0
      while (match(s, /"u":"[A-Za-z0-9_.-]+","k":"(noep|limit)"/)) {
        u = substr(s, RSTART + 5); u = substr(u, 1, index(u, "\"") - 1)
        out = out substr(s, 1, RSTART + RLENGTH - 1)
        if (u in sv) out = out ",\"s\":\"" sv[u] "\",\"i\":\"" ig[u] "\",\"h\":\"" hs[u] "\""
        s = substr(s, RSTART + RLENGTH) }
      printf "%s", out s }' <(printf '%s\n' "$INGMAP") -
}
up_names() {  # $1 - JSON из up_out; имя контейнера кладем в "c", если там еще нет имени
  [ -n "$IPMAP" ] || { printf '%s' "$1"; return; }
  printf '%s' "$1" | awk '
    NR == FNR { for (j = 2; j <= NF; j++) nm[$j] = $1; next }
    { out = ""; s = $0
      while (match(s, /"u":"[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+[:"]/)) {
        ip = substr(s, RSTART + 5, RLENGTH - 6)
        rest = substr(s, RSTART + RLENGTH); seg = substr(rest, 1, index(rest, "}"))
        out = out substr(s, 1, RSTART - 1) (((ip in nm) && seg !~ /"c":/) ? "\"c\":\"" nm[ip] "\"," : "") substr(s, RSTART, RLENGTH)
        s = rest }
      printf "%s", out s }' <(printf '%s\n' "$IPMAP") -
}

caddy_get() {  # PID путь: запрос к admin-эндпоинту Caddy из сетевого пространства процесса
  nsenter -t "$1" -n curl -s -m 5 "http://localhost:2019$2" 2>/dev/null \
    || nsenter -t "$1" -n wget -qO- -T 5 "http://localhost:2019$2" 2>/dev/null
}
# Ключ из карты -> PID, в чье сетевое пространство идти за метриками
caddy_pid() {
  if [ "$1" = host ]; then
    for p in /proc/[0-9]*; do
      [ "$(cat "$p/comm" 2>/dev/null)" = caddy ] || continue
      grep -q '[0-9a-f]\{64\}' "$p/cgroup" 2>/dev/null && continue
      echo "${p#/proc/}"
      return
    done
  else
    docker inspect -f '{{.State.Pid}}' "$1" 2>/dev/null | grep -v '^0$'
  fi
}
# Метрики Caddy -> накопленные счетчики "tot=... e5=... e4=... err=... c502=...". Считаем
# только конечные обработчики (reverse_proxy, file_server, static_response): subroute и
# прочие обертки видят тот же запрос еще раз, и счет удвоился бы. Ошибки обработчика
# (прокси не достучался до приложения ИЛИ клиент ушел, не дождавшись ответа) кода в
# метриках не имеют, а 499 от ушедшего клиента не отличить от 502 - идут в "без кода",
# а не в 5xx. printf %.0f, а не %d: у mawk %d режет числа больше 2^31, а счетчики с
# запуска Caddy бывают и больше.
caddy_counters() {
  awk '
    function term(l) { return l ~ /handler="(reverse_proxy|file_server|static_response)"/ }
    /^caddy_http_requests_total\{/ && term($0) { tot += $NF; seen = 1 }
    /^caddy_http_request_errors_total\{/ && term($0) { err += $NF }
    /^caddy_http_request_duration_seconds_count\{/ && term($0) && match($0, /code="[0-9]+"/) {
      c = substr($0, RSTART + 6, RLENGTH - 7)
      if (c ~ /^5/) { e5 += $NF; c5[c] += $NF } else if (c ~ /^4/) e4 += $NF }
    END {
      if (!seen) exit
      printf "tot=%.0f e5=%.0f e4=%.0f err=%.0f", tot, e5, e4, err
      for (c in c5) printf " c%s=%.0f", c, c5[c]
      printf "\n" }'
}
# Текущие и прошлые счетчики -> "в минуту" (первая строка: всего 5xx 4xx без_кода) и коды
# 5xx за минуту в JSON (вторая). Код 1 - считать не из чего: первый замер или счетчики
# сбросились (Caddy перезапустили).
caddy_delta() {
  awk -v cur="$1" -v prev="$2" -v el="$3" 'BEGIN {
    n = split(prev, a, " "); for (i = 1; i <= n; i++) { split(a[i], kv, "="); p[kv[1]] = kv[2] }
    if (!("tot" in p)) exit 1
    n = split(cur, a, " ")
    for (i = 1; i <= n; i++) { split(a[i], kv, "="); d[kv[1]] = kv[2] - p[kv[1]]; if (d[kv[1]] < 0) exit 1 }
    printf "%d %d %d %d\n", d["tot"] * 60 / el, d["e5"] * 60 / el, d["e4"] * 60 / el, d["err"] * 60 / el
    printf "{"; k = 0
    for (x in d) if (x ~ /^c5/ && d[x] > 0) printf "%s\"%s\":%d", (k++ ? "," : ""), substr(x, 2), d[x] * 60 / el + 0.5
    printf "}\n" }'
}

if [ -s "$MAP" ]; then
  # error-логи (пятая колонка, 0.26): первый access-лог каждого и все домены, что его делят
  ELIST=$(awk -F"$TAB" '$5 ~ /^\// { if (!($5 in f)) { f[$5] = $1; o[++n] = $5 } u[$5] = u[$5] " " $2 }
                         END { for (i = 1; i <= n; i++) print o[i] "\t" f[o[i]] "\t" u[o[i]] }' "$MAP")
  if [ -n "$ELIST" ]; then
    while IFS= read -r eline; do
      ef=${eline%%"$TAB"*}; erest=${eline#*"$TAB"}
      EL_FIRST[$ef]=${erest%%"$TAB"*}; EL_ALL[$ef]=${erest#*"$TAB"}
      errlog_chunk "$ef"
    done <<< "$ELIST"
  fi
  # Колонки режем руками: read с IFS=TAB схлопывает подряд идущие табы (таб для
  # оболочки - пробельный разделитель), и у логов подов, где вторая колонка пустая,
  # имя уезжало в домены.
  # docker:<имя> -> текущий путь json-лога, одним вызовом докера на все контейнеры
  DPATHS=""
  dnames=$(awk -F"$TAB" '$1 ~ /^docker:/ {sub(/^docker:/,"",$1); print $1}' "$MAP" | sort -u)
  if [ -n "$dnames" ] && command -v docker >/dev/null 2>&1; then
    # shellcheck disable=SC2086
    DPATHS=$(docker inspect -f '{{.Name}}|{{.LogPath}}' $dnames 2>/dev/null | sed 's#^/##')
  fi
  while IFS= read -r line; do
    lg=${line%%"$TAB"*}
    rest=${line#*"$TAB"}
    [ "$rest" = "$line" ] && rest=""
    names=${rest%%"$TAB"*}
    name=${rest#*"$TAB"}
    [ "$name" = "$rest" ] && name=""
    # четвертая колонка (0.21) - формат лога с доменом, пятая (0.26) - error-лог,
    # шестая (0.30) - последнее поле формата X-Forwarded-For
    fmt=""; elog=""
    case "$name" in *"$TAB"*) fmt=${name#*"$TAB"}; name=${name%%"$TAB"*} ;; esac
    case "$fmt" in *"$TAB"*) elog=${fmt#*"$TAB"}; fmt=${fmt%%"$TAB"*} ;; esac
    case "$elog" in *"$TAB"*) elog=${elog%%"$TAB"*} ;; esac
    [ -n "$lg" ] || continue
    case "$lg" in
      caddy:*)
        cpid=$(caddy_pid "${lg#caddy:}")
        if [ -z "$cpid" ]; then MISSING=$((MISSING + 1)); continue; fi
        cur=$(caddy_get "$cpid" /metrics | caddy_counters)
        [ -n "$cur" ] || continue
        prevline=$(awk -F"$TAB" -v p="$lg" '$1==p{print $2 "|" $3; exit}' "$STATE" 2>/dev/null)
        if [ -z "$prevline" ]; then
          printf '%s\t%s\t%s\n' "$lg" "$cur" "$now" >> "$NEW"
          continue
        fi
        el=$((now - ${prevline##*|}))
        # запуск следом за прошлым: точку отсчета не двигаем (как у файловых логов ниже)
        if [ "$el" -lt 20 ]; then
          printf '%s\t%s\t%s\n' "$lg" "${prevline%|*}" "${prevline##*|}" >> "$NEW"
          SOON=$((SOON + 1))
          continue
        fi
        printf '%s\t%s\t%s\n' "$lg" "$cur" "$now" >> "$NEW"
        out=$(caddy_delta "$cur" "${prevline%|*}" "$el") || continue
        # shellcheck disable=SC2046
        set -- $(printf '%s\n' "$out" | sed -n 1p)
        rpm=${1:-0}; r5=${2:-0}; r4=${3:-0}; ru=${4:-0}
        c5=$(printf '%s\n' "$out" | sed -n 2p); [ -n "$c5" ] || c5="{}"
        TOTAL=$((TOTAL + rpm))
        T5=$((T5 + r5))
        ITEMS="$ITEMS${ITEMS:+,}{\"log\":\"$(esc "$lg")\",\"name\":\"$(esc "$name")\",\"rpm\":$rpm,\"e5\":$r5,\"e4\":$r4,\"un\":$ru,\"c5\":$c5,\"p5\":[],\"sites\":$(printf '%s' "$names" | sites_json)}"
        continue
        ;;
    esac
    src="$lg"
    case "$lg" in
      docker:*) src=$(printf '%s\n' "$DPATHS" | awk -F'|' -v n="${lg#docker:}" '$1==n{print $2; exit}') ;;
    esac
    # лог пропал: под перевыкатили, контейнер удалили - карту надо пересобрать
    if [ -z "$src" ] || [ ! -f "$src" ]; then MISSING=$((MISSING + 1)); continue; fi
    # новый контейнер под тем же именем - это новый файл с другим inode, и проверка
    # ниже просто начнёт счёт заново, как после ротации
    ino=$(stat -c %i "$src" 2>/dev/null) || continue
    size=$(stat -c %s "$src" 2>/dev/null) || continue
    prev=$(awk -F"$TAB" -v p="$lg" '$1==p{print $2, $3, $4; exit}' "$STATE" 2>/dev/null)
    # shellcheck disable=SC2086
    set -- $prev
    pino="${1:-}"; psize="${2:-0}"; pts="${3:-0}"
    # Первый запуск, ротация (сменился inode) или лог обрезали - точки отсчёта нет,
    # в этот раз про него молчим, посчитаем со следующего запуска.
    if ! { [ -n "$pino" ] && [ "$pino" = "$ino" ] && [ "$size" -ge "$psize" ]; }; then
      printf '%s\t%s\t%s\t%s\n' "$lg" "$ino" "$size" "$now" >> "$NEW"
      continue
    fi
    el=$((now - pts))
    # Запуск следом за прошлым - считать не за что. Точку отсчета оставляем прежней, иначе
    # строки этих секунд выпали бы из счета.
    if [ "$el" -lt 20 ]; then
      printf '%s\t%s\t%s\t%s\n' "$lg" "$pino" "$psize" "$pts" >> "$NEW"
      SOON=$((SOON + 1))
      continue
    fi
    printf '%s\t%s\t%s\t%s\n' "$lg" "$ino" "$size" "$now" >> "$NEW"
    delta=$((size - psize))
    out="0 0 0 0"
    if [ "$delta" -gt 0 ]; then
      if [ "$delta" -le "$CAP" ]; then
        out=$(tail -c "+$((psize + 1))" "$src" 2>/dev/null | count_codes "$fmt" "$el" 1)
      else
        # Слишком много за раз: считаем кусок и масштабируем числа. Коды и пути не
        # масштабируем - они про то, КАКИЕ ошибки, а не сколько.
        k=$((delta / SAMPLE + 1))
        out=$(tail -c "+$((psize + 1))" "$src" 2>/dev/null | head -c "$SAMPLE" \
              | count_codes "$fmt" "$el" "$k" | awk -v k="$k" 'NR==1{printf "%d %d %d %d\n", $1*k, $2*k, $3*k, $4*k; next} {print}')
      fi
    fi
    counts=$(printf '%s\n' "$out" | sed -n 1p)
    c5=$(printf '%s\n' "$out" | sed -n 2p); [ -n "$c5" ] || c5="{}"
    p5=$(printf '%s\n' "$out" | sed -n 3p); [ -n "$p5" ] || p5="[]"
    l5=$(printf '%s\n' "$out" | sed -n 4p); [ -n "$l5" ] || l5="[]"
    hosts=$(printf '%s\n' "$out" | sed -n 5p); [ -n "$hosts" ] || hosts="[]"
    up=$(printf '%s\n' "$out" | sed -n 6p); [ -n "$up" ] || up="[]"
    # хостовый nginx: почему 502/504 - из его error-лога, своя доля строк по полю "server:"
    if [ -n "$elog" ] && [ -n "${EL_FILE[$elog]+x}" ]; then
      fl=0; [ "${EL_FIRST[$elog]:-}" = "$lg" ] && fl=1
      ue=$(up_errlog "$names" "$fl" "${EL_ALL[$elog]:-}" "${EL_EL[$elog]}" "${EL_K[$elog]}" < "${EL_FILE[$elog]}")
      [ -n "$ue" ] && [ "$ue" != "[]" ] && up=$ue
    fi
    case "$up" in *\"u\":\"[0-9]*) [ "$IPMAP_DONE" = 1 ] || ipmap_load; up=$(up_names "$up") ;; esac
    case "$up" in *'"k":"noep"'*|*'"k":"limit"'*) [ "$INGMAP_DONE" = 1 ] || ingmap_load; up=$(ing_names "$up") ;; esac
    uj=""; [ "$up" != "[]" ] && uj=",\"up\":$up"
    # shellcheck disable=SC2086
    set -- $counts
    lines=${1:-0}; e5=${2:-0}; e4=${3:-0}; un=${4:-0}
    rpm=$((lines * 60 / el))
    r5=$((e5 * 60 / el))
    r4=$((e4 * 60 / el))
    ru=$((un * 60 / el))
    TOTAL=$((TOTAL + rpm))
    T5=$((T5 + r5))
    # домены - только у логов, которые делятся (формат с $host): иначе блок рос бы зря
    hj=""; [ -n "$fmt" ] && hj=",\"hosts\":$hosts"
    ITEMS="$ITEMS${ITEMS:+,}{\"log\":\"$(esc "$lg")\",\"name\":\"$(esc "$name")\",\"rpm\":$rpm,\"e5\":$r5,\"e4\":$r4,\"un\":$ru,\"c5\":$c5,\"p5\":$p5,\"l5\":$l5$hj$uj,\"sites\":$(printf '%s' "$names" | sites_json)}"
  done < "$MAP"
fi

mv -f "$NEW" "$STATE"
chmod 0600 "$STATE"
[ -z "$ETMP" ] || rm -rf "$ETMP"
# Лог из карты пропал (под перевыкатили, контейнер пересоздали без имени) - пересобираем
# карту сейчас, а не через 15 минут. В фоне и не чаще раза в 5 минут: на ноде с полусотней
# контейнеров сборка занимает минуту, а пропавший навсегда лог иначе дёргал бы её каждый раз.
if [ "$MISSING" -gt 0 ] && [ -x /lib65/kervax/kervax-web-sites ] \
   && [ -z "$(find "$MAP" -mmin -5 2>/dev/null)" ]; then
  # its own unit, not a child of this one: systemd stops whatever is left in the cgroup of a
  # oneshot when it ends, and the rebuild died half way, its .tmp.PID files left behind (0.38)
  systemctl start --no-block kervax-web-sites.service >/dev/null 2>&1 || true
fi
# Ни одного посчитанного лога - блок не пишем вовсе (и убираем старый). Пустой блок
# означал бы "запросов ноль", хотя правда в другом: логи уехали в stdout контейнера
# либо nginx тут вообще не пишет их в файлы. Исключение - прошлый запуск был только что:
# его блок свежий, оставляем.
if [ -z "$ITEMS" ]; then
  [ "$SOON" -gt 0 ] || rm -f "$OUT"
  exit 0
fi
printf '{"ts":%s,"rpm":%s,"e5":%s,"logs":[%s]}\n' "$now" "$TOTAL" "$T5" "$ITEMS" > "$TMP"
mv -f "$TMP" "$OUT"
chmod 0644 "$OUT"
RATE_EOF
chmod 0755 "$RATE.new" && mv -f "$RATE.new" "$RATE"
chmod 0755 "$RATE"

cat > /etc/systemd/system/kervax-web-rate.service <<EOF
[Unit]
Description=Kervax: count web server requests per minute
[Service]
Type=oneshot
ExecStart=$RATE
EOF
cat > /etc/systemd/system/kervax-web-rate.timer <<'EOF'
[Unit]
Description=Kervax: count web server requests every minute
[Timer]
OnBootSec=1min
OnUnitActiveSec=1min
AccuracySec=5s
[Install]
WantedBy=timers.target
EOF

# -- systemd: a oneshot unit plus a timer (at boot and every 15 minutes) --
cat > /etc/systemd/system/kervax-web-sites.service <<EOF
[Unit]
Description=Kervax: collect web server domains (server_name)
[Service]
Type=oneshot
ExecStart=$HELPER
EOF
cat > /etc/systemd/system/kervax-web-sites.timer <<'EOF'
[Unit]
Description=Kervax: refresh web server domains periodically
[Timer]
OnBootSec=2min
OnUnitActiveSec=15min
Persistent=true
[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now kervax-web-sites.timer >/dev/null 2>&1 || true
systemctl enable --now kervax-web-rate.timer >/dev/null 2>&1 || true
# the first collection right away, in the background: on a node with dozens of containers it
# takes minutes, and the installer (ansible waits 120 seconds) must not wait for it
systemctl start --no-block kervax-web-sites.service >/dev/null 2>&1 || true
# первый запуск только запоминает позиции в логах (счет со второго) - тоже фоном
systemctl start --no-block kervax-web-rate.service >/dev/null 2>&1 || true

echo "$KERVAX_SETUP_VERSION" > "$STATE_DIR/versions/webserver-setup.ver"
chmod 0644 "$STATE_DIR/versions/webserver-setup.ver"
echo "✓ webserver-setup: web server domains -> $OUT (refreshed at boot and every 15 minutes),"
echo "  requests per minute -> /var/lib/kervax/report.d/web-rate.json (every minute; nginx by"
echo "  its access logs, Caddy by its own metrics when there is no nginx on the node)."
