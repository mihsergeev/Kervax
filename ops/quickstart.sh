#!/bin/sh
# Kervax: deploy the panel on a clean server with one command.
#
#   curl -fsSL https://github.com/mihsergeev/Kervax/releases/latest/download/quickstart.sh | sudo sh
#
# What it does: installs Docker (if missing), brings up caddy-docker-proxy for TLS,
# clones the repository, generates the secrets, starts the panel and prints its
# address together with the admin password.
#
# This script is attached to every GitHub Release as it is in the tag, so the command
# above runs the newest release's script, not main. The repository is checked out at that
# tag and the images are pinned to it (KERVAX_VERSION in .env): a commit in main reaches
# an installation only through a release. A repeated run upgrades to the newest release.
#
# The default domain is <public-IP>.sslip.io. sslip.io is a public DNS service that
# answers with the address written in the name itself: 203.0.113.10.sslip.io →
# 203.0.113.10. Such a name needs no registration, so Let's Encrypt issues an
# ordinary certificate for it and the panel opens over https right away. For a
# permanent installation prefer your own domain:
#   ... | sudo sh -s -- --domain kervax.example.com
#
# A server in a local network (a lab VM, a home LAN) is out of Let's Encrypt's reach,
# and a home router often refuses to resolve <private-IP>.sslip.io at all (DNS
# rebinding protection). For that case:
#   ... | sudo sh -s -- --local-ca
# The panel opens at https://<LAN-IP>, its certificate comes from caddy's internal CA,
# and the agent install command in the panel carries that CA's root.
#
# Main options:
#   --domain <name>      domain instead of <IP>.sslip.io
#   --local-ca           local network: caddy's internal CA instead of Let's Encrypt,
#                        the LAN address instead of sslip.io (docs/install.md)
#   --allow-ips "A B"    let only these addresses reach the panel (on an installed one: a new
#                        list; "" opens it to everyone)
#   --build              build images from source instead of pulling from GHCR
#                        (a repeated run keeps building)
#   --no-build           a repeated run after --build: the images from GHCR again
#   --dir <path>         install directory (default /opt/kervax)
#   --version <vX.Y.Z>   this release instead of the latest one
#   --allow-downgrade    let a repeated run go to an older release (see step 5)
#   --no-dump            no database dump before an upgrade (see step 6)
#
# Russian version of this script: ops/quickstart-ru.sh
set -eu

DOMAIN=""
DOMAIN_FROM_ENV=0
ALLOW_IPS=""
ALLOW_SET=0
BUILD=0
NO_BUILD=0
LOCAL_CA=0
DIR=/opt/kervax
VERSION=""
ALLOW_DOWNGRADE=0
NO_DUMP=0
REPO=https://github.com/mihsergeev/Kervax.git
CADDY_DIR="${KERVAX_CADDY_DIR:-/srv/caddy}"

# compose takes a variable of the shell over the same line of .env, and this script goes by .env alone: KERVAX_VERSION
# left there would start other images than the ones written into .env. The other two are compared with .env below
ENV_LIST=${COMPOSE_FILE:-}; ENV_PROJECT=${COMPOSE_PROJECT_NAME:-}
unset KERVAX_VERSION COMPOSE_FILE COMPOSE_PROJECT_NAME

while [ $# -gt 0 ]; do
    case "$1" in
        --domain) DOMAIN="$2"; shift 2 ;;
        --allow-ips) ALLOW_IPS="$2"; ALLOW_SET=1; shift 2 ;;
        --build) BUILD=1; NO_BUILD=0; shift ;;
        --no-build) NO_BUILD=1; BUILD=0; shift ;;
        --local-ca) LOCAL_CA=1; shift ;;
        --dir) DIR="$2"; shift 2 ;;
        --version) VERSION="$2"; shift 2 ;;
        --allow-downgrade) ALLOW_DOWNGRADE=1; shift ;;
        --no-dump) NO_DUMP=1; shift ;;
        -h|--help) sed -n '2,43p' "$0"; exit 0 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
done

[ "$(id -u)" = "0" ] || { echo "Run as root (sudo)." >&2; exit 1; }

say() { printf '\n\033[1m→ %s\033[0m\n' "$*"; }
die() { printf '\n\033[31m✗ %s\033[0m\n' "$*" >&2; exit 1; }

# The domain and the allowed addresses go into .env, caddy's labels and the commands below:
# only a host name or an address passes. A value with | ; or a newline (or a forged answer of
# api.ipify.org) used to run commands as root through the sed that wrote .env.
# The whole value is checked, not line by line: a newline would smuggle anything past grep.
valid_host() {
    case "$1" in ''|*[!A-Za-z0-9.-]*) return 1 ;; esac
    printf '%s\n' "$1" | grep -Eqx '[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*'
}
valid_ipv4() {
    case "$1" in ''|*[!0-9.]*) return 1 ;; esac
    printf '%s\n' "$1" | grep -Eqx '([0-9]{1,3}\.){3}[0-9]{1,3}'
}
# What in the list $1 is not an address or a network. caddy loads one configuration for all its sites and
# refuses it whole over a single wrong address: the panel stops opening, and after a restart of caddy so
# does every other site behind it. The rules are those of caddy: no leading zeros, masks 0-32 and 0-128.
bad_ips() {
    L="$1" awk 'function v4(s,  p, i) {
            if (split(s, p, ".") != 4) return 0
            for (i = 1; i <= 4; i++) if (p[i] !~ /^(0|[1-9][0-9]?[0-9]?)$/ || p[i] + 0 > 255) return 0
            return 1
        }
        function v6(s,  p, i, n, c, g, t) {
            if (s !~ /:/ || s ~ /:::|^:[^:]|[^:]:$/) return 0
            n = split(s, p, ":")
            if (p[n] ~ /[.]/) { if (!v4(p[n])) return 0; p[n] = 0; g = 1 }
            for (i = 1; i <= n; i++) if (p[i] != "") { if (p[i] !~ /^[0-9A-Fa-f][0-9A-Fa-f]?[0-9A-Fa-f]?[0-9A-Fa-f]?$/) return 0; g++ }
            t = s; c = gsub(/::/, "", t)
            return c ? c == 1 && g < 8 : g == 8
        }
        BEGIN {
            n = split(ENVIRON["L"], l, " ")
            for (i = 1; i <= n; i++) {
                k = split(l[i], c, "/"); four = v4(c[1])
                if (c[1] ~ /:.*%./) sub(/%.*/, "", c[1])
                if (!(four || v6(c[1])) || k > 2 || (k == 2 && (c[2] !~ /^(0|[1-9][0-9]?[0-9]?)$/ || c[2] + 0 > (four ? 32 : 128)))) print l[i]
            }
        }'
}
IPS_HELP="An address looks like 203.0.113.10 or 2001:db8::10, a network has a mask after it: 198.51.100.0/24 (0-32)
  or 2001:db8::/32 (0-128). They are separated by spaces, without commas and leading zeros"
wrong=$(bad_ips "$ALLOW_IPS" | tr '\n' ' ')
# a newline is a separator for awk and a new line of .env for the rest
case "$ALLOW_IPS" in *[!0-9A-Fa-f.:/\ ]*) wrong=${wrong:-$ALLOW_IPS} ;; esac
[ -z "$wrong" ] || die "--allow-ips has what is not an address or a network: $wrong
  $IPS_HELP. Nothing was changed"
ALLOW_IPS=$(printf '%s\n' "$ALLOW_IPS" | sed 's/  */ /g; s/^ //; s/ $//')

# One value of .env as compose reads it: the last line of it, without quotes, a comment and a Windows CR
env_get() {
    sed -n "s/^[[:space:]]*\(export[[:space:]]\{1,\}\)\{0,1\}$1[[:space:]]*=//p" "$DIR/.env" 2>/dev/null | tail -n 1 |
        tr -d '\r' | sed "s/[[:space:]]#.*//; s/^[[:space:]]*//; s/[[:space:]]*\$//; s/^[\"']//; s/[\"']\$//"
}

# The script is often run right after removing the panel — from a directory that no
# longer exists. git and docker then fail with an opaque "Unable to read current
# working directory", and the script blames a failed clone: the wrong cause, sending
# you to look in the wrong place. Move to the root, expanding a relative --dir first,
# while the current directory can still be read.
case "$DIR" in
    /*) ;;
    *) DIR="$(pwd 2>/dev/null || echo /root)/$DIR" ;;
esac
cd / || die "could not change to /"
[ "$DIR" = / ] || DIR=${DIR%/}

# The released images are amd64 only: said before Docker or anything else is downloaded.
case "$(uname -m)" in
    x86_64|amd64) ;;
    *) [ "$BUILD" = 1 ] || [ -f "$DIR/.env" ] || die "the released images are for amd64 (x86_64) only, and this server is $(uname -m).
  Take an amd64 server. A build from source (--build) is not tested on other processors" ;;
esac

# A panel published without caddy (behind a proxy of your own, or straight on a port) has no compose.caddy.yml
# in COMPOSE_FILE. This script would add it: caddy takes 80/443 and the port of the panel closes.
OLD_LIST=$(env_get COMPOSE_FILE)
if [ -f "$DIR/.env" ] && [ -n "$ENV_LIST" ] && [ "$ENV_LIST" != "$OLD_LIST" ]; then
    die "COMPOSE_FILE=$ENV_LIST is set in the environment, and $DIR/.env has ${OLD_LIST:-no such line}. This script goes by .env:
  files named only in the environment (another place of the database, say) would be left out. Nothing was changed.
  If the panel runs with them: write COMPOSE_FILE=$ENV_LIST into $DIR/.env. If not: unset COMPOSE_FILE. Then run this again"
fi
case "$OLD_LIST" in
    *[!A-Za-z0-9._/:@+=,-]*) die "COMPOSE_FILE in $DIR/.env has characters this script cannot pass on: $OLD_LIST
  Use plain file names separated by colons. Nothing was changed" ;;
    *compose.caddy.yml*) ;;
    *) case "$OLD_LIST$(env_get KERVAX_BIND)" in
        ''|127.*|localhost:*|'[::1]:'*) ;;
        *) die "the panel in $DIR is published without caddy: COMPOSE_FILE=$OLD_LIST, KERVAX_BIND=$(env_get KERVAX_BIND) in its .env.
  This script would start caddy on ports 80/443 and close the port the panel opens on now. Nothing was changed.
  To upgrade it as it is: the commands under Upgrading in docs/install.md
  To put it behind caddy: add compose.caddy.yml to COMPOSE_FILE (compose.yml:compose.ghcr.yml:compose.caddy.yml) and run this again" ;;
    esac ;;
esac

# "name image directory" of the running caddy-docker-proxy. The image is the one the container was
# created from: docker ps shows a bare id instead of it once a rebuild has moved the name to
# another image, and caddy was taken for one that is not running. An image of your own build has any
# name: it is known by its command (caddy docker-proxy), or as a caddy that holds 80/443 from $CADDY_DIR.
# The words alone are not enough: other containers wait for a host named docker-proxy.
caddy_running() {
    docker inspect -f '{{slice .Name 1}} {{.Config.Image}}|{{index .Config.Labels "com.docker.compose.project.working_dir"}}|{{range .NetworkSettings.Ports}}{{range .}}{{.HostPort}} {{end}}{{end}}|"{{.Path}}" {{json .Args}}' \
        $(docker ps -q) 2>/dev/null | D="$CADDY_DIR" awk -F'|' '
            $1 ~ / .*caddy-docker-proxy/ { if (img == "") img = $1 " " $2; next }
            /\|.*caddy(" \["|","| )docker-proxy[" \\]/ { if (cmd == "") cmd = $1 " " $2; next }
            $2 == ENVIRON["D"] && $3 ~ /(^| )(80|443) / && ($1 ~ / .*caddy/ || $4 ~ /^"[^"]*caddy"/) { own = $1 " " $2 }
            END { r = img != "" ? img : (cmd != "" ? cmd : own); if (r != "") print r }'
}

# ── 1. Ports ─────────────────────────────────────────────────────────────────
# Caddy needs ports 80/443 to obtain a certificate. A busy port is the most common
# reason for "the certificate was not issued". Checked BEFORE installing Docker:
# otherwise a machine that cannot host the panel would still be left with Docker on it.
for port in 80 443; do
    if ss -lnt 2>/dev/null | awk '{print $4}' | grep -qE "[:.]$port\$"; then
        # our own caddy on that port is fine, but docker may not be installed yet —
        # in which case the port is definitely held by something else
        holder=$(command -v docker >/dev/null 2>&1 && docker ps --format '{{.Names}} {{.Ports}}' 2>/dev/null | grep ":$port->" | head -n 1 || true)
        [ -n "$holder" ] ||
            die "port $port is taken by another process — free it and try again"
        [ -n "$(caddy_running)" ] ||
            die "port $port is published by the container ${holder%% *}, and caddy needs it. Free it and try again"
    fi
done

# caddy that this script installs looks for sites in "caddy": a new panel in another network would answer 503.
if [ "${KERVAX_CADDY_NETWORK:-caddy}" != caddy ] && [ ! -f "$DIR/.env" ] && [ ! -s "$CADDY_DIR/compose.yml" ] &&
        { ! command -v docker >/dev/null 2>&1 || [ -z "$(caddy_running)" ]; }; then
    die "KERVAX_CADDY_NETWORK=$KERVAX_CADDY_NETWORK is set, and no caddy-docker-proxy is running. The variable is for a caddy of your
  own that already runs: it names the docker network that caddy looks for sites in. Nothing was changed.
  Without it this script installs caddy and its network itself: run it again without KERVAX_CADDY_NETWORK.
  If you have a caddy of your own, start it first"
fi

# ── 2. Docker ────────────────────────────────────────────────────────────────
if command -v docker >/dev/null 2>&1; then
    say "Docker is already installed: $(docker --version)"
else
    say "Installing Docker"
    # the status of the pipe is that of sh: an empty script (get.docker.com out of reach) is a success
    curl -fsSL https://get.docker.com | sh >/dev/null && command -v docker >/dev/null 2>&1 ||
        die "could not install Docker: is get.docker.com reachable? Install Docker yourself and run this again"
    echo "  $(docker --version)"
fi
docker compose version >/dev/null 2>&1 || die "Docker Compose v2 is required (the compose plugin)"
# compose.yml passes the panel's secrets to the containers as files made from the .env values
# (secrets: environment), and compose knows that since 2.23.1. An older one would stop at the start
# of the panel, after its files were already replaced. A version it does not print plainly is let through.
compose_ver=$(docker compose version --short 2>/dev/null | sed 's/^v//; s/[^0-9.].*//')
case "$compose_ver" in
    [0-9]*.[0-9]*.[0-9]*)
        [ "$(printf '%s\n2.23.1\n' "$compose_ver" | sort -t . -k 1,1n -k 2,2n -k 3,3n | head -n 1)" = 2.23.1 ] ||
            die "Docker Compose 2.23.1 or newer is required, this one is $compose_ver: update the docker-compose-plugin package" ;;
esac

# compose names a project after its directory: /opt/kervax and /srv/kervax are both "kervax". A
# panel started from the second one took the containers of the first and came up empty, while the
# data stayed in the first directory. Checked before anything is changed.
name=$(env_get COMPOSE_PROJECT_NAME)
[ -n "$name" ] || name=$(basename "$DIR" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9_-' | sed 's/^[_-]*//')
if [ -f "$DIR/.env" ] && [ -n "$ENV_PROJECT" ] && [ "$ENV_PROJECT" != "$name" ]; then
    die "COMPOSE_PROJECT_NAME=$ENV_PROJECT is set in the environment, and by $DIR/.env the project is '$name'. This script goes by
  .env and would start the panel under that name, next to the containers of the other one. Nothing was changed.
  If the panel runs as '$ENV_PROJECT': add the line COMPOSE_PROJECT_NAME=$ENV_PROJECT to $DIR/.env.
  If not: unset COMPOSE_PROJECT_NAME. Then run this again"
fi
other=$(docker ps -a --filter "label=com.docker.compose.project=$name" \
    --format '{{.Label "com.docker.compose.project.working_dir"}}' </dev/null | grep . | sort -u || true)
here=$(readlink -f "$DIR" || echo "$DIR")
for d in $other; do
    [ "$(readlink -f "$d" || echo "$d")" != "$here" ] || other=""
done
if [ -f "$DIR/.env" ]; then
    # the directory was moved here together with its .env: the containers are this panel's own
    for d in $other; do [ -f "$d/.env" ] || other=""; done
elif [ -z "$other" ] && [ "$name" = kervax ] && [ "$here" != /opt/kervax ] && [ -f /opt/kervax/.env ]; then
    other=/opt/kervax    # stopped with docker compose down
fi
if [ -n "$other" ]; then
    other=$(printf '%s\n' "$other" | head -n 1)
    die "a panel is already installed in $other, and docker compose would mix the two up
  (it names a project after the directory: $name). Nothing was changed.
  To upgrade that panel:  run this with --dir $other
  To move it to $DIR:  cd $other && docker compose down && cd / && mv $other $DIR
    and run this again with --dir $DIR
  A second panel next to it needs a directory and a domain of its own: --dir ${DIR}2 --domain <another name>
  (only one panel of a server can use --local-ca)"
fi

# Two PostgreSQL servers on one data directory destroy it without a word in the log. Under another project name
# compose does not see the containers started from this directory by its previous name (mv without docker
# compose down) or by its other path (a symlink), and starts a second database on the same files. The directory is
# compared by device and inode: a running container keeps seeing its own after mv, a stopped one is
# looked up by path, a reboot may start it again.
pg_id=$(stat -Lc %d:%i "$DIR/data/postgres" 2>/dev/null || true)
if [ -n "$pg_id" ]; then
    # shellcheck disable=SC2046  # a list of ids
    used=$(docker inspect -f '{{$c := .}}{{range .Mounts}}{{$c.Name}}|{{$c.State.Pid}}|{{index $c.Config.Labels "com.docker.compose.project"}}|{{index $c.Config.Labels "com.docker.compose.project.working_dir"}}|{{.Source}}|{{.Destination}}|{{json $c.Config.Env}}{{println}}{{end}}' \
        $(docker ps -aq </dev/null) </dev/null 2>/dev/null | grep '"PGDATA=' | while IFS='|' read -r ct pid proj wd src dst _; do
            [ "$proj" != "$name" ] || continue
            id=""
            [ "$pid" = 0 ] || id=$(stat -Lc %d:%i "/proc/$pid/root$dst" 2>/dev/null || true)
            [ -n "$id" ] || id=$(stat -Lc %d:%i "$src" 2>/dev/null || true)
            [ "$id" != "$pg_id" ] || { printf '%s|%s|%s\n' "${ct#/}" "$proj" "$wd"; break; }
        done)
    if [ -n "$used" ]; then
        ct=${used%%|*}; wd=${used##*|}; proj=${used#*|}; proj=${proj%|*}
        [ "$wd" != "$DIR" ] || die "the containers of $DIR run under the docker compose project '$proj' ($ct), and this script would start
  a second PostgreSQL on the same data as '$name'. Nothing was changed.
  Add the line COMPOSE_PROJECT_NAME=$proj to $DIR/.env and run this again"
        if [ -n "$wd" ] && [ "$(readlink -f "$wd")" = "$here" ]; then
            die "the database of $DIR already belongs to the container $ct: $wd is the same directory, and two
  PostgreSQL servers on it would destroy the data. Nothing was changed. Run this with --dir $wd"
        fi
        [ -z "$proj" ] && down="docker rm -f $ct" || down="docker compose -p $proj down"
        die "the database of $DIR already belongs to the container $ct (started from ${wd:-an unknown directory}), and two
  PostgreSQL servers on one directory would destroy the data. Nothing was changed.
  If the directory was renamed: stop the containers of the old name, the data stays in $DIR, and run this again:
    $down"
    fi
fi

# ── 3. Domain ────────────────────────────────────────────────────────────────
# A repeated run (an upgrade: quickstart without arguments) keeps what the first one
# chose. Otherwise a panel installed with --local-ca was switched back to Let's Encrypt
# and to <public-IP>.sslip.io, and the address everyone uses stopped answering.
# The same goes for --build: such a panel went over to the GHCR images, which carry no
# KERVAX_AGENT_PUBKEY of its own, and agent self-update stopped without a word.
if [ -f "$DIR/.env" ]; then
    # the same check for the list already in .env, edited by hand or written by an older version of this script.
    # A reference to another variable ($) is left to the check with caddy itself, before the start
    if [ "$ALLOW_SET" = 0 ]; then
        wrong=$(bad_ips "$(env_get KERVAX_ALLOW_IPS)" | grep -vxF -e private_ranges | grep -vF '$' | tr '\n' ' ')
        [ -z "$wrong" ] || die "KERVAX_ALLOW_IPS in $DIR/.env has what is not an address or a network: $wrong
  caddy refuses its whole configuration over it, and the panel and its other sites stop opening.
  $IPS_HELP. Nothing was changed.
  Fix that line, or run this again with --allow-ips \"the right list\" (--allow-ips \"\" opens the panel to everyone)"
    fi
    case "$OLD_LIST" in *compose.localca.yml*) LOCAL_CA=1 ;; esac
    if [ "$BUILD" = 0 ] && [ "$NO_BUILD" = 0 ]; then
        if [ -n "$OLD_LIST" ]; then
            case "$OLD_LIST" in *compose.ghcr.yml*) ;; *) BUILD=1 ;; esac
        elif grep -q '^KERVAX_AGENT_PUBKEY=..*' "$DIR/.env"; then
            BUILD=1    # an install older than COMPOSE_FILE: its key works only in an image built here
        fi
        if [ "$BUILD" = 1 ]; then
            say "The panel is built from source: building it again"
            echo "  (--no-build switches it to the released images from GHCR)"
        fi
    fi
    # The domain the first run wrote. A value edited by hand is cleaned of quotes and of the CR of a
    # Windows editor; anything else odd in it only gets a warning below: it goes into no sed, awk or
    # command text here, and caddy takes it from .env as before
    env_domain=$(env_get KERVAX_DOMAIN)
    if [ -z "$DOMAIN" ]; then
        DOMAIN=$env_domain
        [ -z "$DOMAIN" ] || DOMAIN_FROM_ENV=1
    elif [ -n "$env_domain" ] && [ "$DOMAIN" != "$env_domain" ]; then
        # the first run writes the domain once. Changing it here would leave every agent on the old address
        die "this panel is installed as $env_domain, --domain does not change that. Run this without --domain;
  to give the panel another name see docs/install.md (Your own domain)"
    fi
    # compose passes the panel's secrets as files made from .env (secrets: environment) and refuses
    # to start the panel when a line of them is missing: said now, before any file is replaced
    for k in KERVAX_JWT_SECRET KERVAX_ADMIN_PASSWORD KERVAX_DB_PASSWORD; do
        grep -Eq "^[[:space:]]*(export[[:space:]]+)?$k[[:space:]]*=" "$DIR/.env" ||
            die "$DIR/.env has no $k line, the panel cannot start without it. Put it back (docs/install.md, Secrets) and run this again"
        grep -Eq "^[[:space:]]*(export[[:space:]]+)?${k}[[:space:]]*=[[:space:]\"']*[^[:space:]\"']" "$DIR/.env" ||
            die "$DIR/.env has an empty $k: a first run that was cut short leaves it so. If no panel ever ran
  from here, remove $DIR/.env and run this again; otherwise put the value back"
    done
fi
if [ -z "$DOMAIN" ] && [ "$LOCAL_CA" = "1" ]; then
    # The panel is addressed by its LAN IP itself: no DNS name means nothing to put into
    # /etc/hosts on every machine, and nothing for a router to block. caddy's internal
    # CA issues certificates for an IP address.
    IP=$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1)
    [ -n "$IP" ] || IP=$(hostname -I 2>/dev/null | awk '{print $1}')
    [ -n "$IP" ] || die "could not determine the LAN address, pass --domain"
    DOMAIN="$IP"
    say "Local network, the panel is addressed by IP: $DOMAIN"
    echo "  (the certificate comes from caddy's internal CA, see the end of the output)"
elif [ -z "$DOMAIN" ]; then
    IP=$(curl -fsS --max-time 10 https://api.ipify.org 2>/dev/null || true)
    valid_ipv4 "$IP" || IP=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{print $7; exit}')
    valid_ipv4 "$IP" || die "could not determine the public IP — pass --domain"
    DOMAIN="$IP.sslip.io"
    say "No domain given, using $DOMAIN"
    echo "  (sslip.io resolves to $IP — Let's Encrypt will issue a certificate for that name)"
else
    say "Domain: $DOMAIN"
    if [ "$LOCAL_CA" = "1" ]; then
        echo "  (caddy's internal CA. Every agent machine and your computer must resolve"
        echo "  this name to the panel: local DNS or /etc/hosts, see docs/install.md)"
    fi
fi
if ! valid_host "$DOMAIN"; then
    [ "$DOMAIN_FROM_ENV" = 1 ] || die "the domain must be a host name or an IPv4 address (letters, digits, - and .)"
    say "WARNING: KERVAX_DOMAIN in $DIR/.env is not a plain host name or IPv4 address: $DOMAIN"
    echo "  The upgrade goes on with it, caddy takes it from .env as before. If the panel does not open, fix it there."
fi

all_labels() {      # name|running|project|directory|label|value of every container
    # shellcheck disable=SC2046  # a list of ids
    docker inspect -f '{{$c := .}}{{range $k, $v := .Config.Labels}}{{$c.Name}}|{{$c.State.Running}}|{{index $c.Config.Labels "com.docker.compose.project"}}|{{index $c.Config.Labels "com.docker.compose.project.working_dir"}}|{{$k}}|{{$v}}{{println}}{{end}}' \
        $(docker ps -aq </dev/null) </dev/null 2>/dev/null
}
# default_sni, which --local-ca needs for a panel opened by a bare IP, is one for the whole caddy: a second
# panel would take it over, and the first one would answer there with the certificate of the second: its agents
# refuse that. A panel that already has it is only told.
if [ "$LOCAL_CA" = 1 ]; then
    used=$(all_labels | N="$name" awk -F'|' '
        $3 != ENVIRON["N"] && $5 ~ /^caddy(_[0-9]+)?\.([0-9]+_)?default_sni$/ { print substr($1, 2) "|" $3 "|" $4; exit }')
    if [ -n "$used" ]; then
        ct=${used%%|*}; wd=${used##*|}; proj=${used#*|}; proj=${proj%|*}
        [ -z "$proj" ] && down="docker rm -f $ct" || down="docker compose -p $proj down"
        case "$OLD_LIST" in
            *compose.localca.yml*)
                say "WARNING: the container $ct (started from ${wd:-an unknown directory}) sets default_sni for caddy too"
                echo "  There is one default_sni for the whole caddy, so of two panels with --local-ca only one has the right certificate by a bare IP."
                echo "  If that one is not needed any more, remove its containers: $down" ;;
            *)  die "--local-ca is already used by the container $ct (started from ${wd:-an unknown directory}). It sets default_sni,
  one for the whole caddy: with a second one that panel would answer by its IP with the certificate of the new one,
  and its agents would not connect. Nothing was changed.
  Install the new panel with a public domain and without --local-ca, or on another server.
  If that one is not needed any more (its directory was moved, for example), remove its containers: $down" ;;
        esac
    fi
fi

# caddy gives a domain of two containers to both in turn: two panels under one name answer every other sign-in
# with 401. A new panel does not take a name anyone serves; an installed one only checks for another
# Kervax, stopped ones too: extra containers of your own may add paths to its site.
[ -f "$DIR/.env" ] && new=0 || new=1
used=$(all_labels | N="$name" H="$DOMAIN" NEW="$new" awk -F'|' '
        $3 == ENVIRON["N"] { next }
        $5 == "caddy.handle_1.@denied.not.remote_ip" { panel[$1] = 1 }
        $5 ~ /^caddy(_[0-9]+)?$/ {
            n = split(tolower($6), site, /[ ,]+/)
            for (i = 1; i <= n; i++) {
                sub(/^https:\/\//, "", site[i]); sub(/(:443)?(\/.*)?$/, "", site[i])
                if (site[i] == tolower(ENVIRON["H"])) hit[$1] = substr($1, 2) "|" $3 "|" $4
            }
            up[$1] = $2
        }
        END { for (c in hit) if (panel[c] || (ENVIRON["NEW"] == 1 && up[c] == "true")) { print hit[c]; exit } }')
if [ -n "$used" ]; then
    ct=${used%%|*}; wd=${used##*|}; proj=${used#*|}; proj=${proj%|*}
    [ -z "$proj" ] && down="docker rm -f $ct" || down="docker compose -p $proj down"
    die "the domain $DOMAIN already belongs to the container $ct (started from ${wd:-an unknown directory}): caddy would send
  the requests to both in turn, and signing in would fail every other time. Nothing was changed.
  A new panel needs a name of its own: --domain <another name>
  If that one is not needed any more (its directory was moved, for example), remove its containers: $down"
fi

# The week number: the layers of OS packages (caddy, --build) are rebuilt when it changes.
KERVAX_DEPS_EPOCH=$(date -u +%G-%V)
export KERVAX_DEPS_EPOCH

# ── 4. Caddy ─────────────────────────────────────────────────────────────────
# --ipv6 here is not cosmetic. In an IPv4-only network docker forwards IPv6
# connections through its own userland proxy, and caddy then sees the bridge gateway
# instead of the client: an IP allow-list cannot tell anyone apart and lets every
# IPv6 client in. With IPv6 on the network the port is forwarded by ip6tables and
# the real address arrives. An older docker that cannot do it falls back to IPv4,
# and then the ports below are bound to IPv4 so that no IPv6 client reaches caddy.
if ! docker network inspect caddy >/dev/null 2>&1; then
    docker network create --ipv6 caddy >/dev/null 2>&1 || docker network create caddy >/dev/null
fi
NET_IPV6=$(docker network inspect caddy -f '{{.EnableIPv6}}' 2>/dev/null || true)
if [ "$NET_IPV6" = "true" ]; then
    CADDY_PORTS='["80:80", "443:443"]'
else
    CADDY_PORTS='["0.0.0.0:80:80", "0.0.0.0:443:443"]'
fi
# The compose file of caddy as this script writes it; __PORTS__ and __DGID__ are filled in below.
# caddy faces the internet, so it does not get the docker socket (a hole in caddy would be root
# on the host): it reads the container list, networks and events through a read-only proxy that
# only caddy may connect to.
caddy_template() {
    cat <<'YML'
# Written by the Kervax quickstart: a repeated run rewrites this file to update caddy.
# A file with any line of your own is left alone (the run warns about it instead).
services:
  caddy:
    image: local/kervax-caddy-docker-proxy:2.11.9
    pull_policy: build
    build:
      context: .
      args:
        DEPS_EPOCH: ${KERVAX_DEPS_EPOCH:-}
      labels:
        kervax.deps-epoch: ${KERVAX_DEPS_EPOCH:-}
      dockerfile_inline: |
        FROM caddy:2.11.9-builder-alpine@sha256:9b3b78b3c3217d80a9c3b1ed0bef225f88a08b13b6ab49d2acb9c25236ce2d8b AS xcaddy
        FROM golang:1.27.5-alpine@sha256:8a75a689dd0c842764e6df05ff6d8a06fd2c2824f3668352f747bef28e6b39fa AS build
        COPY --from=xcaddy /usr/bin/xcaddy /usr/bin/xcaddy
        RUN GOTOOLCHAIN=local xcaddy build v2.11.9 --output /out/caddy \
              --with github.com/lucaslorentz/caddy-docker-proxy/v2@v2.13.1 \
              --replace golang.org/x/net=golang.org/x/net@v0.65.0 \
              --replace github.com/klauspost/compress=github.com/klauspost/compress@v1.21.0 && \
              go clean -cache -modcache
        FROM caddy:2.11.9-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0
        ARG DEPS_EPOCH
        RUN apk upgrade --no-cache
        COPY --from=build /out/caddy /usr/bin/caddy
        CMD ["caddy", "docker-proxy"]
    restart: unless-stopped
    logging: {driver: json-file, options: {max-size: 10m, max-file: "3"}}
    ports: __PORTS__
    environment:
      CADDY_INGRESS_NETWORKS: caddy
      DOCKER_HOST: tcp://docker-api:2375
    volumes:
      - ./data:/data
    networks: [caddy, docker-api]
    depends_on: [docker-api]
  docker-api:
    image: wollomatic/socket-proxy:1.14.0@sha256:fead157c4de4092461267092be49c993c2e6dd296a54c89ed04b8c870016b045
    restart: unless-stopped
    logging: {driver: json-file, options: {max-size: 10m, max-file: "3"}}
    user: "65534:__DGID__"
    read_only: true
    mem_limit: 64M
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
    networks: [docker-api]
    command:
      - -loglevel=warn
      - -listenip=0.0.0.0
      - -allowfrom=caddy
      - -shutdowngracetime=5
      - -watchdoginterval=600
      - -stoponwatchdog
      - -allowHEAD=/_ping
      - -allowGET=/(v[0-9]+\.[0-9]+/)?(_ping|version|info|events|containers/json|networks(/[a-zA-Z0-9][a-zA-Z0-9_.-]*)?)
networks:
  caddy:
    external: true
  docker-api:
    internal: true
YML
}
caddy_write() {     # the filled-in file into $1
    caddy_template | sed "s|__PORTS__|$CADDY_PORTS|; s|__DGID__|$(stat -c %g /var/run/docker.sock)|" > "$1"
}
# Ours is a file every line of which some version of this script wrote: the current template
# or an older one (their lines below), the ports and the docker group aside. A single line of
# anyone else's - a site, a volume, a comment - and the file is left as it is.
caddy_ours() {
    [ -s "$CADDY_DIR/compose.yml" ] || return 1
    known=$(caddy_template; cat <<'OLD'
    image: lucaslorentz/caddy-docker-proxy:2.10-alpine
    image: lucaslorentz/caddy-docker-proxy:2.13.1-alpine
    image: wollomatic/socket-proxy:1
    image: wollomatic/socket-proxy:1.13.1
    image: wollomatic/socket-proxy:1.13.2@sha256:ff95d6ff6c27853005ef85eb8f4ab5923dc3d2f1e055f98fb6aeeaceec3fe848
        FROM caddy:2.11.9-builder-alpine@sha256:646fee578e680989ca5c7fd1ce6f1de574d19fd71ef2221810cc0510a9f40c86 AS xcaddy
        FROM golang:1.27.4-alpine@sha256:70bd7ddea8b6cbe5d6943cde279d6b67feb10cc924fb9100d1d8757c1575b280 AS build
        FROM golang:1.27.5-alpine@sha256:5f45016684b61f62471a0fb44e9f5db16a4583df2cd2897c8e601123415c124d AS build
              --replace golang.org/x/net=golang.org/x/net@v0.62.0
              --replace golang.org/x/net=golang.org/x/net@v0.64.0 \
              --replace github.com/klauspost/compress=github.com/klauspost/compress@v1.20.2
              --replace github.com/klauspost/compress=github.com/klauspost/compress@v1.21.0
    networks: [caddy]
      - -allowHEAD=^/_ping$$
      - -allowGET=^/(v[0-9.]+/)?(_ping|version|info|events|containers/json|networks(/[a-zA-Z0-9_.-]+)?)$$
OLD
)
    sed -e 's/^    ports: .*/    ports: __PORTS__/' -e 's/^    user: "65534:[0-9]*"$/    user: "65534:__DGID__"/' \
        "$CADDY_DIR/compose.yml" | (
        while IFS= read -r line; do
            printf '%s\n' "$known" | grep -qxF -e "$line" || exit 1
        done
    )
}

# The docker network the panel joins for caddy (KERVAX_CADDY_NETWORK). caddy of this script looks for
# sites in "caddy"; someone else's may look in another one, and the panel in "caddy" would then be
# up and unreachable. A name of your own in .env or in the environment of this script stays, with a
# warning if the running caddy does not look there: compose.override.yml may change where ours looks.
CADDY_NET=${KERVAX_CADDY_NETWORK:-}
[ -n "$CADDY_NET" ] || CADDY_NET=$(env_get KERVAX_CADDY_NETWORK)
CADDY_NET=${CADDY_NET:-caddy}
docker network inspect "$CADDY_NET" >/dev/null 2>&1 || die "there is no docker network $CADDY_NET, and the panel is told to join it (KERVAX_CADDY_NETWORK in $DIR/.env).
  Put the network your caddy looks for sites in there (docker network ls). The panel was not touched"
caddy_network() {   # the network that caddy $1 looks in; with $2 (the panel has one already) only compared
    nets=$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$1" 2>/dev/null \
        | sed -n 's/^CADDY_INGRESS_NETWORKS=//p' | tr ',' ' ')
    if [ -z "$nets" ]; then
        nets=$(docker inspect -f '{{range $n, $v := .NetworkSettings.Networks}}{{$n}} {{end}}' "$1" 2>/dev/null \
            | tr ' ' '\n' | grep -vx -e bridge -e host -e none -e '' | tr '\n' ' ')
        case "${nets% }" in *' '*) many=1 ;; *) many=0 ;; esac
    else
        many=0
    fi
    case " $nets " in *" $CADDY_NET "*) return 0 ;; esac
    if [ "$CADDY_NET" != caddy ] || [ -n "${2:-}" ]; then
        [ -n "$nets" ] || return 0
        say "WARNING: caddy ($1) does not look for sites in the docker network $CADDY_NET"
        echo "  The panel joins it because of KERVAX_CADDY_NETWORK=$CADDY_NET in $DIR/.env, caddy looks in: ${nets% }."
        echo "  If the panel does not open (503), put the network of caddy into KERVAX_CADDY_NETWORK there and run this again."
        return 0
    fi
    if [ -z "$nets" ] || [ "$many" = 1 ]; then
        say "WARNING: could not tell which docker network this caddy looks for sites in"
        echo "  Its networks: ${nets:-none of its own}. The panel joins 'caddy'. If it does not open, put the right"
        echo "  one into KERVAX_CADDY_NETWORK in $DIR/.env and run this script again."
        return 0
    fi
    CADDY_NET=$(echo "$nets" | awk '{ print $1 }')
    echo "  It looks in the network '$CADDY_NET': the panel joins that one."
}

# A repeated run updates caddy too, when it is ours: the compose file in $CADDY_DIR that this
# script wrote, and the running caddy started from it. Otherwise the caddy of the first install
# stayed as it was for good. Someone else's caddy is not touched, only named.
GW_SHARED=0
caddy_line=$(caddy_running)
caddy_wd=$(printf '%s\n' "$caddy_line" | cut -d' ' -f3-)
if [ -n "$caddy_line" ] && { [ "$caddy_wd" != "$CADDY_DIR" ] || ! caddy_ours; }; then
    say "WARNING: caddy-docker-proxy is running, but not from this script's $CADDY_DIR/compose.yml"
    echo "  (${caddy_wd:-started outside docker compose}). It is not updated here: keep it up to date"
    echo "  yourself, the panel only needs the docker network it looks for sites in."
    caddy_network "${caddy_line%% *}" "$(env_get KERVAX_CADDY_NETWORK)"
    # published on IPv6 as well, while the network has none: docker passes such a client on from the gateway
    NET_IPV6=$(docker network inspect "$CADDY_NET" -f '{{.EnableIPv6}}' 2>/dev/null || true)
    if [ "$NET_IPV6" != "true" ] && docker inspect -f '{{range .NetworkSettings.Ports}}{{range .}}{{.HostIp}} {{end}}{{end}}' \
            "${caddy_line%% *}" 2>/dev/null | grep -q ::; then
        GW_SHARED=1
        say "WARNING: the docker network $CADDY_NET has no IPv6, and caddy is published on it"
        echo "  Every IPv6 client reaches caddy from the address of the bridge gateway. The IP allow-list"
        echo "  cannot tell them apart, so it does not let that address in: over IPv6 the panel opens for no one."
        echo "  Either publish caddy's ports on 0.0.0.0 only, or recreate the network with IPv6 (stop every"
        echo "  stack in it, then docker network rm $CADDY_NET && docker network create --ipv6 $CADDY_NET)"
        echo "  and run this script again."
    fi
elif [ -s "$CADDY_DIR/compose.yml" ] && ! caddy_ours; then
    [ "$(docker network inspect "$CADDY_NET" -f '{{.EnableIPv6}}' 2>/dev/null)" = true ] || GW_SHARED=1
    say "WARNING: caddy-docker-proxy is not running, and $CADDY_DIR/compose.yml is not this script's"
    echo "  The file is left as it is. Start your caddy-docker-proxy yourself: the panel needs one"
    echo "  in the 'caddy' network to be reachable over https."
else
    mkdir -p "$CADDY_DIR"
    caddy_write "$CADDY_DIR/compose.yml.new"
    # rebuilt when the file changed or was last built in another week: the Alpine packages of the image
    # are upgraded once a week then, the build cache keeps the rest
    caddy_week=$(docker image inspect -f '{{index .Config.Labels "kervax.deps-epoch"}}' \
        "$(sed -n 's/^    image: \(local\/.*\)/\1/p' "$CADDY_DIR/compose.yml.new")" 2>/dev/null || true)
    if [ "$caddy_week" = "$KERVAX_DEPS_EPOCH" ] && cmp -s "$CADDY_DIR/compose.yml.new" "$CADDY_DIR/compose.yml"; then
        rm -f "$CADDY_DIR/compose.yml.new"
        caddy_build=""
    else
        caddy_build="--build"
    fi
    # the compose project of the caddy that is there, running or stopped: started once with COMPOSE_PROJECT_NAME
    # in the environment it is not 'caddy', and a plain up would create a second pair next to it on the same ports
    caddy_project=$(for all in '' -a; do
        docker ps $all --filter "label=com.docker.compose.project.working_dir=$CADDY_DIR" \
            --filter label=com.docker.compose.service=caddy --format '{{.Label "com.docker.compose.project"}}'
    done 2>/dev/null | head -n 1)
    caddy_compose() { (cd "$CADDY_DIR" && docker compose ${caddy_project:+-p "$caddy_project"} "$@" </dev/null >/dev/null); }
    caddy_up() { caddy_compose up -d --no-build && rm -f "$CADDY_DIR/compose.yml.prev"; }
    # built from the new file before it takes the place of the old one: a run cut short here builds again next time
    caddy_make() { [ -z "$caddy_build" ] || caddy_compose -f compose.yml.new build; }
    if [ -n "$caddy_line" ] && [ -z "$caddy_build" ]; then
        say "caddy-docker-proxy in $CADDY_DIR is up to date"
        # a run cut short after the build left the container on the previous image; otherwise nothing changes
        caddy_up || echo "  docker compose up failed in $CADDY_DIR, caddy goes on as it is"
    elif [ -n "$caddy_line" ]; then
        say "Updating caddy-docker-proxy in $CADDY_DIR"
        cp -p "$CADDY_DIR/compose.yml" "$CADDY_DIR/compose.yml.prev"
        if ! { caddy_make && mv -f "$CADDY_DIR/compose.yml.new" "$CADDY_DIR/compose.yml" && caddy_up; }; then
            rm -f "$CADDY_DIR/compose.yml.new"
            mv -f "$CADDY_DIR/compose.yml.prev" "$CADDY_DIR/compose.yml"
            caddy_compose up -d 2>/dev/null || true
            say "WARNING: caddy could not be updated, the previous one stays"
            echo "  Its file is back in $CADDY_DIR/compose.yml. The panel is installed all the same;"
            echo "  run this script again later to update caddy."
        fi
    else
        say "Starting caddy-docker-proxy (TLS and certificates)"
        caddy_make || die "caddy could not be built"
        [ -z "$caddy_build" ] || mv -f "$CADDY_DIR/compose.yml.new" "$CADDY_DIR/compose.yml"
        caddy_up || die "caddy failed to start"
    fi
    ct=$(caddy_running)
    [ -z "$ct" ] || caddy_network "${ct%% *}" compare
fi

# ── 5. Repository ────────────────────────────────────────────────────────────
# A release, never main: the scripts below run as root and the images have to match them.
# The latest release is the highest stable vX.Y.Z tag whose images are already in the registry -
# the order ops/release-latest.sh moves the latest images in. GitHub's "latest release" is not
# used: a backport published after a newer version becomes it and would take the panel back. A
# tag comes minutes before its images (the Release workflow), and a failed workflow leaves a tag
# without them for good: such a tag is passed over, before anything in $DIR or .env changes.
# --build builds the images itself and takes the highest tag.
command -v git >/dev/null 2>&1 || (apt-get update -qq && apt-get install -y -qq git) >/dev/null 2>&1 ||
    die "git is needed and could not be installed: install it and run this again"
IMAGES=ghcr.io/mihsergeev      # the owner in lower case, as release.yml publishes it
stable_tags() {                # stable tags of the repository, highest first
    git ls-remote --tags --refs "$REPO" 'refs/tags/v*' 2>/dev/null | cut -f2 | sed -n 's#^refs/tags/##p' \
        | grep -E '^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$' \
        | sort -t . -k 1.2,1nr -k 2,2nr -k 3,3nr
}
# 0 - both images of release $1 are in the registry, 1 - the registry says there is no such image,
# 2 - it did not answer in three tries, 3 - it refused access: these two say nothing about the release
published() {
    for image in kervax-backend kervax-frontend; do
        try=1
        until REG_ERR=$(docker manifest inspect "$IMAGES/$image:${1#v}" 2>&1 >/dev/null); do
            case "$REG_ERR" in
                *"manifest unknown"*|*"no such manifest"*) return 1 ;;
                *denied*|*nauthorized*|*"authentication required"*) return 3 ;;
            esac
            [ "$try" -lt 3 ] || return 2
            try=$((try + 1))
            sleep 5
        done
    done
}
registry_failed() {            # $1 - the code of published
    [ "$1" != 3 ] || die "${IMAGES%%/*} refused access to $IMAGES: $REG_ERR
  The images of the panel are public there, so it is most likely an old login: docker logout ${IMAGES%%/*} (as root).
  For a closed registry of your own: docker login ${IMAGES%%/*} (as root). Then run this again. The panel was not touched"
    die "${IMAGES%%/*} did not answer in three tries: $REG_ERR
  Run this again later, or build from source: --build. The panel was not touched"
}
# ver_lt A B: version A (without v) is lower than B, by numbers; pre-release suffixes are ignored
ver_lt() {
    [ "${1%%-*}" != "${2%%-*}" ] &&
        [ "$(printf '%s\n%s\n' "${1%%-*}" "${2%%-*}" | sort -t . -k 1,1n -k 2,2n -k 3,3n | head -n 1)" = "${1%%-*}" ]
}
SKIPPED=""
if [ -n "$VERSION" ]; then
    TAG="v${VERSION#v}"
    # the whole value, not line by line: a newline would smuggle anything past grep
    case "$TAG" in *[!0-9A-Za-z.-]*) TAG="" ;; esac
    printf '%s\n' "$TAG" | grep -Eqx 'v[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?' \
        || die "--version must look like vX.Y.Z"
    rc=0
    [ "$BUILD" = 1 ] || published "$TAG" || rc=$?
    [ "$rc" -lt 2 ] || registry_failed "$rc"
    [ "$rc" = 0 ] || die "the images of $TAG are not in $IMAGES (not published yet?).
  Pick another release, wait a few minutes after a fresh tag, or build from source: --build"
else
    TAG=""
    n=0
    for t in $(stable_tags); do
        rc=0
        [ "$BUILD" = 1 ] || published "$t" || rc=$?
        [ "$rc" -lt 2 ] || registry_failed "$rc"
        if [ "$rc" = 0 ]; then TAG=$t; break; fi
        echo "  $t: its images are not in $IMAGES (yet), looking at the previous release"
        SKIPPED=${SKIPPED:-$t}
        n=$((n + 1))
        [ "$n" -lt 5 ] || break
    done
    [ -n "$TAG" ] || [ "$n" = 0 ] || die "none of the latest $n releases has its images in $IMAGES
  Build from source: --build"
    [ -n "$TAG" ] || die "could not get the releases from github.com: is it reachable? Or pass --version vX.Y.Z"
fi
if [ -d "$DIR/.git" ]; then
    say "Updating $DIR to $TAG"
    # only that tag: a tag that changed on the server is refused, not taken over
    git -C "$DIR" fetch -q origin "refs/tags/$TAG:refs/tags/$TAG" >/dev/null || die "could not fetch $TAG into $DIR"
    # Never backwards on its own: the database was migrated by the newer code, and the older
    # backend fails at start on a revision it does not know (alembic) and restarts in a loop.
    CUR=$(env_get KERVAX_VERSION)
    printf '%s\n' "$CUR" | grep -Eqx '[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?' || CUR=""
    BACK=""
    if [ -n "$CUR" ]; then
        # the installed release is known: only its number matters (an upgrade from a backport
        # release is not a descendant of the newer tag, and that is fine)
        ver_lt "${TAG#v}" "$CUR" && BACK="$TAG is older than the installed $CUR.
  The database may already have a newer schema, and the older panel would not start on it.
  Pass --allow-downgrade only together with a backup of the $TAG database to restore"
    elif printf '%s\n' "$OLD_LIST" | grep -q 'compose\.ghcr\.yml'; then
        # Installed from main before the panel was pinned to releases, on the latest images: the
        # database follows the images (the highest release), not the files in $DIR. The latest
        # release with images is that one; an explicitly older one could be below it.
        TOP=$(stable_tags | head -n 1)
        if [ -n "$VERSION" ] && [ -n "$TOP" ] && ver_lt "${TAG#v}" "${TOP#v}"; then
            BACK="$TAG is older than $TOP, the latest images the panel may run on.
  Pass --allow-downgrade only together with a backup of the $TAG database to restore"
        else
            echo "  The panel ran the latest images: from now on it is pinned to $TAG."
        fi
    elif ! git -C "$DIR" merge-base --is-ancestor HEAD "refs/tags/$TAG" 2>/dev/null; then
        # built from source of a commit that $TAG does not contain: its migrations may be in the database
        BACK="$DIR is built from commit $(git -C "$DIR" rev-parse --short HEAD 2>/dev/null), which $TAG does not contain,
  and the database may already have migrations newer than $TAG. Wait for a release that contains
  that commit and run this again. If it never comes (the commit left main), restore a backup made
  on $TAG and pass --allow-downgrade"
    fi
    if [ -n "$BACK" ]; then
        [ "$ALLOW_DOWNGRADE" = 1 ] || die "not going back: $BACK."
        say "WARNING: going back on --allow-downgrade: $BACK"
        echo "  A database schema newer than $TAG stops the backend at start: restore a matching backup."
    fi
    git -C "$DIR" checkout -q --detach "refs/tags/$TAG" >/dev/null || die "could not switch $DIR to $TAG"
elif [ -d "$DIR" ] && [ -n "$(ls -A "$DIR" 2>/dev/null)" ]; then
    die "directory $DIR is not empty and is not a Kervax repository.
  Remove it (rm -rf $DIR) or install the panel elsewhere: --dir /path"
else
    say "Cloning $TAG into $DIR"
    # Clone next to the target and move the finished copy into place: a clone
    # interrupted halfway otherwise leaves a non-empty directory without .git, after
    # which a retry is impossible — it can neither clone (occupied) nor pull (not a
    # repository).
    rm -rf "$DIR.tmp"
    git clone -q --branch "$TAG" "$REPO" "$DIR.tmp" || { rm -rf "$DIR.tmp"; die "could not clone $TAG of $REPO"; }
    rm -rf "$DIR"
    mv "$DIR.tmp" "$DIR"
fi
cd "$DIR"

# ── 6. Configuration ─────────────────────────────────────────────────────────
# The set of overlays is decided HERE because it has to be written into .env (below). An installed
# panel keeps its own set and order - scale mode, files of yours - and only the overlays this
# script answers for are switched: released images or a build, caddy, the internal CA.
COMPOSE_LIST=compose.yml
[ "$BUILD" = "1" ] || COMPOSE_LIST="$COMPOSE_LIST:compose.ghcr.yml"
[ "$LOCAL_CA" = "1" ] && localca=compose.localca.yml || localca=""
for f in $(echo "$OLD_LIST" | tr ':' ' ') compose.caddy.yml $localca; do
    case "$f" in
        compose.ghcr.yml|compose.ghcr-scale.yml) continue ;;
        compose.scale.yml) [ "$BUILD" = "1" ] || f="$f:compose.ghcr-scale.yml" ;;
    esac
    case ":$COMPOSE_LIST:" in *":$f:"*) ;; *) COMPOSE_LIST="$COMPOSE_LIST:$f" ;; esac
done
FILES=$(printf -- '-f %s ' $(echo "$COMPOSE_LIST" | tr ':' ' '))

# One KEY=value of .env: replaced in place, added at the end when missing. The value reaches awk
# through the environment, never the text of a program (sed "s|..|$2|" ran a crafted value as a
# command). The new text is written whole next to .env, with its owner and mode, and renamed over it.
ENV_FILE=.env
set_env() {
    if cp -p "$ENV_FILE" "$ENV_FILE.new" && K="$1" V="$2" awk '
            index($0, ENVIRON["K"] "=") == 1 { print ENVIRON["K"] "=" ENVIRON["V"]; done = 1; next } { print }
            END { if (!done) print ENVIRON["K"] "=" ENVIRON["V"] }' "$ENV_FILE" > "$ENV_FILE.new" &&
            [ "$(wc -l < "$ENV_FILE.new")" -ge "$(wc -l < "$ENV_FILE")" ]; then
        mv -f "$ENV_FILE.new" "$ENV_FILE"
    else
        rm -f "$ENV_FILE.new"
        die "could not write $1 into $DIR/.env, it stays as it was: is there free space?"
    fi
}
UPGRADE=0
OLD_VER=""
IPS_CHANGED=0
if [ -f .env ]; then
    say ".env already exists — its secrets stay as they are"
    # the release the panel runs until the start below (its database is dumped below)
    UPGRADE=1
    ENV_FILE=$(readlink -f .env)    # a link stays a link, its target is written
    OLD_VER=$(env_get KERVAX_VERSION)
    # a run cut short has already put the new release into .env, the container is still of the previous one
    run_ver=$(docker inspect -f '{{.Config.Image}}' "$(docker compose $FILES ps -aq backend </dev/null 2>/dev/null | head -n 1)" </dev/null 2>/dev/null |
        sed -n 's#.*/kervax-backend:\([0-9][0-9A-Za-z.-]*\)$#\1#p' || true)
    OLD_VER=${run_ver:-$OLD_VER}
    printf '%s\n' "$OLD_VER" | grep -Eqx '[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?' || OLD_VER=""
    case "$(stat -Lc %a .env)" in
        *0) ;;
        *) chmod o-rwx .env
           echo "  every user of this server could read it, now only its owner and group can" ;;
    esac
    # compose needs a KERVAX_BACKUP_KEY line (secrets: environment), an empty one will do, and installs
    # older than 1.8.27 have none
    if ! grep -Eq '^[[:space:]]*(export[[:space:]]+)?KERVAX_BACKUP_KEY[[:space:]]*=' .env; then
        set_env KERVAX_BACKUP_KEY ""
        echo "  an empty KERVAX_BACKUP_KEY= added to it (compose needs the line)"
    fi
    # --allow-ips replaces the list (written below, after the dump); without it the list of .env is in
    # force, and the checks and messages at the end go by it
    OLD_IPS=$(env_get KERVAX_ALLOW_IPS)
    if [ "$ALLOW_SET" = 1 ] && [ "$ALLOW_IPS" != "$OLD_IPS" ]; then
        IPS_CHANGED=1
    else
        ALLOW_IPS=$OLD_IPS
    fi
else
    say "Writing .env with random secrets"
    # Filled in under another name and renamed when complete: a run cut short or a full disk left an
    # .env with empty values, and the next run took it for a finished one. 0600 from the start: with
    # the default umask the copy was readable by everyone
    (umask 077 && cp .env.example .env.first) || die "could not write $DIR/.env.first: is there free space?"
    ENV_FILE=.env.first
    ADMIN_PW=$(openssl rand -base64 18) || die "could not generate a password: is openssl installed?"
    set_env KERVAX_ADMIN_PASSWORD "$ADMIN_PW"
    set_env KERVAX_JWT_SECRET "$(openssl rand -hex 32)"
    set_env KERVAX_DB_PASSWORD "$(openssl rand -hex 24)"
    set_env KERVAX_DOMAIN "$DOMAIN"
    set_env KERVAX_PANEL_URL "https://$DOMAIN"
    set_env KERVAX_ALLOW_IPS "$ALLOW_IPS"
    mv -f .env.first .env
    ENV_FILE=.env
fi

# The running caddy is asked whether it takes the labels the panel is about to get, as compose fills them in from
# .env: the domain, the allow-list, references to other variables. A refusal stops the run with the panel and
# the other sites still open. A caddy that cannot be asked (no such command, not running) stops nothing.
caddy_refuses() {   # $1 - site, $2 - list
    # the last line of a refusal is "Error: ..." or, from newer versions, a line of the json log
    printf '%s {\n@denied not remote_ip 127.0.0.1/32 %s\nabort @denied\n}\n' "$1" "$2" |
        docker exec -i "$ct" caddy validate --adapter caddyfile --config - 2>&1 |
        tail -n 1 | sed -n -e 's/^{"level":"error","ts":[^,]*,"msg":"\(.*\)"}$/Error: \1/' -e 's/\\"/"/g' \
        -e 's/^Error: \(.*remote_ip: \)\{0,1\}//p'
}
ct=$(caddy_running | cut -d' ' -f1)
if [ -n "$ct" ] && [ -z "$(caddy_refuses kervax.example.com "")" ]; then
    labels=$([ "$IPS_CHANGED" = 0 ] || export KERVAX_ALLOW_IPS="$ALLOW_IPS"
        KERVAX_PROXY_GATEWAY="" docker compose $FILES config --format json </dev/null 2>/dev/null) || labels=""
    label() { printf '%s\n' "$labels" | sed -n "s/^ *\"$1\": \"\(.*\)\",\{0,1\}\$/\1/p" | head -n 1; }
    site=$(label caddy)
    [ -z "$site" ] || why=$(caddy_refuses "$site" "$(label 'caddy\.handle_1\.@denied\.not\.remote_ip')")
    [ -z "${why:-}" ] || die "caddy does not take the panel's settings, and may stop serving every site over them:
  $why
  Check KERVAX_DOMAIN and KERVAX_ALLOW_IPS in $DIR/.env and run this again. The containers were not touched"
fi

# Before an upgrade the database is dumped: the backend migrates it at start (alembic upgrade
# head), and an older release does not start on a newer schema. The dump is made when the
# release changes or the database is not at the newest migration of the files checked out
# above, into pre-upgrade/pre-upgrade-<release>.dump; the last two stay. A stopped database is
# started alone for it. A dump that fails stops the run before .env is changed and anything is
# restarted: the running panel stays as it is, and a repeated run makes the same dump again
# (--no-dump skips it).
# ops/deploy.sh does not come here: deployments with it keep their own backups.
alembic_head() {    # the newest migration of the files checked out, if there is exactly one
    v="$DIR/backend/alembic/versions"
    [ -d "$v" ] || return 0
    revs=$(sed -n "s/^revision = [\"']\([A-Za-z0-9_]*\)[\"'].*/\1/p" "$v"/*.py 2>/dev/null)
    downs=$(sed -n "s/^down_revision = [\"']\([A-Za-z0-9_]*\)[\"'].*/\1/p" "$v"/*.py 2>/dev/null)
    heads=$(for r in $revs; do printf '%s\n' "$downs" | grep -qxF -e "$r" || printf '%s\n' "$r"; done)
    [ "$(printf '%s\n' "$heads" | grep -c .)" = 1 ] && printf '%s\n' "$heads"
    return 0
}
DUMP_FILE=""
DUMP_WARN=""
dump_warn() {       # the upgrade goes on without a dump: said loudly here and in the summary
    DUMP_WARN="$1"
    say "WARNING: $1"
    echo "  The upgrade goes on without a dump: the new release migrates the database, and the"
    echo "  previous one may not start on it again."
}
db_container() {    # the db container of the panel; a failing docker compose is an error, not "none"
    out=$(docker compose $FILES ps -q db </dev/null) || return 1
    printf '%s\n' "$out" | head -n 1
}
db_clients() {      # the services that write to the database: the scheduler is one of its own in scale mode
    svcs=$(docker compose $FILES config --services </dev/null 2>/dev/null | grep -x -e backend -e scheduler | tr '\n' ' ')
    printf '%s\n' "${svcs% }"
}
pre_upgrade_dump() {
    db_user=$(env_get KERVAX_DB_USER); db_user=${db_user:-kervax}
    db_name=$(env_get KERVAX_DB_NAME); db_name=${db_name:-kervax}
    stay="The files in $DIR are already at $TAG, the running containers are still the previous
  release: nothing was restarted."
    db_ct=$(db_container) || die "docker compose ps failed in $DIR: is the database running? $stay
  Fix docker compose and run this again, or upgrade without the dump: --no-dump"
    if [ -z "$db_ct" ]; then
        # a stopped panel is dumped too: its database alone is started for that
        say "The database is not running: starting it alone for the dump"
        if ! docker compose $FILES up -d --no-deps db </dev/null >/dev/null || ! db_ct=$(db_container) \
                || [ -z "$db_ct" ]; then
            dump_warn "the database did not start, no dump before the upgrade"
            return 0
        fi
        n=0
        until docker exec "$db_ct" pg_isready -q -U "$db_user" -d "$db_name" </dev/null >/dev/null 2>&1; do
            n=$((n + 1))
            if [ "$n" -ge 60 ]; then
                dump_warn "the database did not get ready in 2 minutes, no dump before the upgrade"
                return 0
            fi
            sleep 2
        done
    fi
    # the password through the environment, not argv: ps shows argv to every user of the host
    PGPASSWORD=$(env_get KERVAX_DB_PASSWORD)
    export PGPASSWORD
    rev=$(docker exec -e PGPASSWORD "$db_ct" psql -U "$db_user" -d "$db_name" -tAc \
        'select version_num from alembic_version' </dev/null 2>/dev/null || true)
    case "$rev" in *[!A-Za-z0-9_]*) rev="" ;; esac
    head=$(alembic_head)
    if [ "$OLD_VER" = "${TAG#v}" ]; then
        # the same release: only a migration still to run (an earlier start that failed) needs it
        if [ -z "$rev" ] || [ -z "$head" ] || [ "$rev" = "$head" ]; then
            unset PGPASSWORD
            return 0
        fi
        # the data is of an earlier release, which one is not known here
        OLD_VER=""
        name="pre-upgrade-schema-$rev.dump"
    else
        name="pre-upgrade-${OLD_VER:-unknown}.dump"
    fi
    # the dumps are not in data/: the panel's container writes there. This one is root's alone
    dd="$DIR/pre-upgrade"
    if [ -L "$dd" ] || { [ -e "$dd" ] && [ ! -d "$dd" ]; }; then
        die "$dd is not a directory (a link or a file): move it away and run this again. $stay"
    fi
    (umask 077 && mkdir -p "$dd")
    # test -O is not POSIX: the owner of the directory against the owner of this shell process
    if [ "$(stat -c %u -- "$dd")" != "$(stat -c %u /proc/$$)" ]; then
        die "$dd belongs to another user: give it to $(id -un) or move it away. $stay"
    fi
    chmod 700 "$dd"
    # what a killed run left half-written: it takes the room the next dump needs
    for f in "$dd"/.pre-upgrade.??????????; do
        [ ! -f "$f" ] || [ -L "$f" ] || rm -f -- "$f"
    done
    # the dump is about as big as the database (-Fc compresses, but indexes and bloat vary)
    size=$(docker exec -e PGPASSWORD "$db_ct" psql -U "$db_user" -d "$db_name" -tAc \
        'select pg_database_size(current_database())' </dev/null 2>/dev/null || true)
    free=$(df -Pk "$dd" 2>/dev/null | awk 'NR == 2 { print $4 }')
    case "$size" in ''|*[!0-9]*) size="" ;; esac
    case "$free" in ''|*[!0-9]*) free="" ;; esac
    if [ -n "$size" ] && [ -n "$free" ] && [ $((size / 1024 + 1)) -gt "$free" ]; then
        unset PGPASSWORD
        die "no room for the database dump in $dd: the database takes $((size / 1048576 + 1)) MB, $((free / 1024)) MB are free.
  $stay
  Free some space and run this again, or upgrade without the dump: --no-dump"
    fi
    say "Dumping the database before the upgrade: $dd/$name"
    # a random name created with O_EXCL (noclobber), 0600
    tmp=$(mktemp -u "$dd/.pre-upgrade.XXXXXXXXXX")
    if ! (umask 077 && set -C && docker exec -e PGPASSWORD "$db_ct" pg_dump -U "$db_user" -d "$db_name" -Fc \
            </dev/null > "$tmp") || [ ! -s "$tmp" ]; then
        rm -f "$tmp"
        unset PGPASSWORD
        die "the database dump before the upgrade failed (is there room in $dd?).
  $stay
  Free some space and run this again, or upgrade without the dump: --no-dump"
    fi
    unset PGPASSWORD
    mv -fT "$tmp" "$dd/$name"
    DUMP_FILE="$dd/$name"
    # the newest two stay. Only regular files with a name this script gives are removed:
    # a link or a name with odd characters is left alone
    keep1=""; keep2=""
    for f in "$dd"/pre-upgrade-*.dump; do
        [ -f "$f" ] && [ ! -L "$f" ] || continue
        case "${f##*/}" in *[!0-9A-Za-z._-]*) continue ;; esac
        if [ -z "$keep1" ] || [ "$f" -nt "$keep1" ]; then keep2=$keep1; keep1=$f
        elif [ -z "$keep2" ] || [ "$f" -nt "$keep2" ]; then keep2=$f
        fi
    done
    for f in "$dd"/pre-upgrade-*.dump; do
        [ -f "$f" ] && [ ! -L "$f" ] || continue
        case "${f##*/}" in *[!0-9A-Za-z._-]*) continue ;; esac
        [ "$f" = "$keep1" ] || [ "$f" = "$keep2" ] || rm -f -- "$f"
    done
    echo "  To go back to ${OLD_VER:-the previous release} with this data:"
    svcs=$(db_clients)
    echo "    cd $DIR && docker compose stop ${svcs:-backend}"
    echo "    docker compose exec -T db dropdb -U $db_user --force $db_name"
    echo "    docker compose exec -T db createdb -U $db_user $db_name"
    echo "    docker compose exec -T db pg_restore -U $db_user -d $db_name --no-owner < pre-upgrade/$name"
    echo "    then this script with --version v${OLD_VER:-X.Y.Z} --allow-downgrade"
}
if [ "$UPGRADE" = 1 ] && [ "$NO_DUMP" = 0 ]; then
    pre_upgrade_dump
fi

# COMPOSE_FILE is written ALWAYS, including into an existing .env. Without it,
# "docker compose up -d" in this directory sees only the base compose.yml: it builds
# from source instead of pulling the released images and recreates the containers
# without the caddy network and its labels — the panel silently disappears from its
# domain. That is exactly what the documented upgrade command does, since it carries
# no -f flags.
set_env COMPOSE_FILE "$COMPOSE_LIST"
echo "  COMPOSE_FILE=$COMPOSE_LIST"

# KERVAX_VERSION is written ALWAYS as well: it pins the images (compose.ghcr.yml) to the
# release checked out above. Without it they follow latest, and the panel's files and
# images drift apart.
set_env KERVAX_VERSION "${TAG#v}"

# KERVAX_PROXY_GATEWAY is written ALWAYS too. The caddy overlay allows that one
# address so a local probe works: the agent checks a whitelisted site from inside
# its own server, docker publishes the port through its proxy, and caddy sees the
# gateway of its network rather than the loopback. One address, never the whole
# 172.16.0.0/12 - a range there would also let in every neighbouring container and,
# on an IPv4-only network, every IPv6 client.
PROXY_GW=$(docker network inspect "$CADDY_NET" \
    -f '{{range .IPAM.Config}}{{if .Gateway}}{{.Gateway}} {{end}}{{end}}' 2>/dev/null \
    | sed 's/ *$//')
# When IPv6 clients of a caddy that is not ours come from it (above), it stays out of the list, and only the backend
# is told: an address shared by many is never taken as a client's.
shared=""
[ "$GW_SHARED" = 0 ] || { shared=$PROXY_GW; PROXY_GW=""; }
set_env KERVAX_PROXY_GATEWAY "$PROXY_GW"
[ -z "$shared$(env_get KERVAX_SHARED_GATEWAY)" ] || set_env KERVAX_SHARED_GATEWAY "$shared"
net=$(env_get KERVAX_CADDY_NETWORK)
[ "${net:-caddy}" = "$CADDY_NET" ] || set_env KERVAX_CADDY_NETWORK "$CADDY_NET"
if [ "$IPS_CHANGED" = 1 ]; then
    set_env KERVAX_ALLOW_IPS "$ALLOW_IPS"
    say "KERVAX_ALLOW_IPS in .env is changed on --allow-ips"
    echo "  before: ${OLD_IPS:-(empty, open to everyone)}"
    echo "  now:    ${ALLOW_IPS:-(empty, open to everyone)}"
fi

# ── 7. Start ─────────────────────────────────────────────────────────────────
sh "$DIR/ops/agent-proxy-peers-setup.sh" "$DIR" $FILES || die "proxy peer snapshot could not be prepared"
# `up` also recreates db when its definition changed (image, command, stop_grace_period, the
# .env values it reads): compose recreates a diverged dependency, and Postgres restarted under
# the running backend and scheduler - an alert sent just before could not record its outcome
# and went out again, stages failed. As in ops/deploy-remote.sh: with a changed db every image
# is here first (pulled or built), then the backend and scheduler stop, then db and the release
# start. An image that cannot be pulled stops the run with the panel still running.
# Without `config --hash` (old compose) nothing changes.
# shellcheck disable=SC2086  # $FILES and $svcs are lists of words
db_changed() {
    ct=$(db_container) && [ -n "$ct" ] || return 1
    want=$(docker compose $FILES config --hash db </dev/null 2>/dev/null | awk '$1 == "db" { print $2 }')
    have=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.config-hash"}}' "$ct" </dev/null 2>/dev/null)
    [ -n "$want" ] && [ -n "$have" ] && [ "$want" != "$have" ]
}
# shellcheck disable=SC2086  # $FILES and $svcs are lists of words
stop_db_clients() {
    svcs=$(db_clients)
    if [ -z "$svcs" ]; then
        say "The database definition changed: its container is recreated (compose did not list the services, nothing was stopped)"
        return 0
    fi
    say "The database definition changed: its container is recreated, stopping $svcs first"
    docker compose $FILES stop $svcs </dev/null || echo "  stop failed, compose recreates them anyway"
    STOPPED=$svcs
}
# After the stop a failed start leaves the backend down: said so, with the way back. Nothing is
# started here by hand - db may be half recreated, and a repeated run takes the same path again
up_failed() {
    [ -n "$STOPPED" ] || die "startup failed"
    die "startup failed, and $STOPPED, stopped for the database recreation, stay stopped.
  The cause: docker compose $FILES logs db --tail=50
  Fix it and run this script again: it starts them"
}
STOPPED=""
DB_CHANGED=0
db_changed && DB_CHANGED=1
# shellcheck disable=SC2086  # $FILES is a list of words
if [ "$BUILD" = "1" ]; then
    say "Building images from source (a few minutes, needs about 2 GB of RAM)"
    # the week number, as ops/deploy.sh passes it: the layer of OS packages (apt in the backend,
    # apk in the frontend) is rebuilt once a week, the build cache keeps everything else
    if [ "$DB_CHANGED" = 1 ]; then
        # the build and the db image before the stop: the panel keeps running meanwhile
        docker compose $FILES build </dev/null || die "the build failed"
        img=$(docker compose $FILES config --images db </dev/null 2>/dev/null | head -n 1)
        if [ -z "$img" ] || [ -z "$(docker image inspect -f '{{.Id}}' "$img" </dev/null 2>/dev/null)" ]; then
            docker compose $FILES pull db </dev/null \
                || die "the database image could not be pulled - the running panel was not stopped"
        fi
        stop_db_clients
        docker compose $FILES up -d || up_failed
    else
        docker compose $FILES up -d --build || die "the build failed"
    fi
else
    say "Pulling released images from GHCR"
    # --pull always is required: without it a repeated run starts the image already
    # on disk, and the "upgrade" only updates the repository files. The panel stays
    # on the old version — silently.
    if [ "$DB_CHANGED" = 1 ]; then
        docker compose $FILES pull </dev/null \
            || die "the images could not be pulled - the running panel was not stopped (the images of a release appear a few minutes after its tag)"
        stop_db_clients
        docker compose $FILES up -d --pull missing || up_failed
    else
        docker compose $FILES up -d --pull always || die "startup failed (the images of a release appear a few minutes after its tag)"
    fi
fi

# Without scale mode the backend runs the scheduler itself. A scheduler container left from scale mode is
# in no compose file then: `up` passes it by, it stays on the old code and holds the lock, and the
# new release never sends alerts. Only that container goes: --remove-orphans would also take the
# containers of other people's files that were started under the same project.
# shellcheck disable=SC2086  # $FILES is a list of words
drop_old_scheduler() {
    svcs=$(docker compose $FILES config --services </dev/null 2>/dev/null) || return 0
    if [ -z "$svcs" ] || printf '%s\n' "$svcs" | grep -qx scheduler; then return 0; fi
    ct=$(db_container) && [ -n "$ct" ] || return 0
    project=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$ct" </dev/null 2>/dev/null || true)
    [ -n "$project" ] || return 0
    for ct in $(docker ps -aq --filter "label=com.docker.compose.project=$project" \
            --filter label=com.docker.compose.service=scheduler </dev/null); do
        docker inspect -f '{{json .Config.Cmd}}' "$ct" </dev/null 2>/dev/null | grep -qF app.scheduler_run || continue
        say "Removing the scheduler container left from scale mode ($ct)"
        echo "  It is not in COMPOSE_FILE, so it kept running the previous release. The backend does its work now."
        echo "  For scale mode again: add compose.scale.yml to COMPOSE_FILE in $DIR/.env and run this script."
        docker stop -t 60 "$ct" </dev/null >/dev/null && docker rm "$ct" </dev/null >/dev/null || echo "  could not remove it: docker rm -f $ct"
    done
}
drop_old_scheduler

sh "$DIR/ops/agent-proxy-peers-setup.sh" "$DIR" $FILES || die "proxy peer snapshot could not be refreshed"
say "Waiting for the panel to answer"
# Ask the panel from the INSIDE rather than over its public address. From outside we
# would be connecting from the server's own address, which the allow-list
# (--allow-ips) does not contain — caddy aborts such a connection, so the check would
# always report "no answer" while the panel works fine. The internal health endpoint
# tells exactly what is needed here: the application is up and the database answers.
ready=0
i=0
while [ $i -lt 90 ]; do
    # </dev/null is MANDATORY here. The script is run as "curl … | sh": its own text
    # arrives on stdin and is read as execution proceeds. docker compose exec reads
    # standard input (and -T does not change that), so it swallows the unread
    # remainder — sh then dies mid-line with "Unterminated quoted string". From a
    # file everything works; the main scenario is the one that breaks.
    if docker compose $FILES exec -T backend \
        python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/api/health', timeout=3)" \
        </dev/null >/dev/null 2>&1; then
        ready=1
        break
    fi
    i=$((i + 1))
    sleep 2
done

# The public address, which doubles as a certificate check. With an allow-list a request from the
# server is doomed (see above), except for the agents' paths: caddy lets everyone in there.
CADDY_CT=$(caddy_running | cut -d' ' -f1)

# Local network: the root of caddy's internal CA goes to data/panel-ca.crt. The panel
# puts it into the agent install command (install.sh --ca-file trusts it on the node),
# and the https check below verifies the panel with it instead of skipping the check.
# caddy creates the CA when it loads a site with `tls internal`, a few seconds after the
# panel's container appears. Read through docker: caddy may be someone else's, with its
# data not in /srv/caddy.
CA_FILE="$DIR/data/panel-ca.crt"
CURL_CA=""
if [ "$LOCAL_CA" = "1" ]; then
    say "Taking the root of caddy's internal CA"
    i=0
    root=""
    while [ $i -lt 30 ] && [ -n "$CADDY_CT" ]; do
        # </dev/null: see the note on docker compose exec above
        root=$(docker exec "$CADDY_CT" cat /data/caddy/pki/authorities/local/root.crt </dev/null 2>/dev/null || true)
        case "$root" in *"BEGIN CERTIFICATE"*) break ;; esac
        root=""
        i=$((i + 1))
        sleep 2
    done
    if [ -n "$root" ]; then
        mkdir -p "$DIR/data"
        # data/ is writable by the panel's container, already running: a random name created with
        # O_EXCL (noclobber) and 0644 from umask, no fixed .tmp a planted symlink could redirect
        ca_tmp=$(mktemp -u "$CA_FILE.XXXXXXXXXX") && (umask 022 && set -C && printf '%s\n' "$root" > "$ca_tmp") \
            && mv -fT "$ca_tmp" "$CA_FILE"
        CURL_CA="--cacert $CA_FILE"
        # a name is checked against this server itself: it may well have no DNS record
        case "$DOMAIN" in *[!0-9.]*) ! valid_host "$DOMAIN" || CURL_CA="$CURL_CA --resolve $DOMAIN:443:127.0.0.1" ;; esac
        echo "  $CA_FILE"
    else
        echo "  caddy has not created it yet: docker logs ${CADDY_CT:-<caddy container>} --tail=50"
    fi
fi

health=/api/health
[ -z "$ALLOW_IPS" ] || health=/api/agent/install.sh
code=""
i=0
while [ $i -lt 30 ]; do
    code=$(curl -s -o /dev/null -w '%{http_code}' $CURL_CA "https://$DOMAIN$health" --max-time 5 || true)
    [ "$code" = "200" ] && break
    i=$((i + 1))
    sleep 2
done

# caddy refuses a configuration as a whole and goes on with the previous one: then it is not a matter of waiting
# for a certificate. The last thing it said about a configuration counts, one refused earlier may be fixed.
# The cause may also be another site behind the same caddy
REFUSED=""
if [ -n "$CADDY_CT" ]; then
    REFUSED=$(docker logs --tail 5000 "$CADDY_CT" 2>&1 | grep -F -e 'Successfully configured' \
        -e 'Failed to send configuration to' -e 'Error response from server' | tail -n 1 |
        grep -vF 'Successfully configured' | sed 's/\\"/"/g; s/.*remote_ip: //; s/.*"error":"//; s/"}$//' || true)
    # a site it cannot even read is thrown out alone, the rest is accepted
    [ -n "$REFUSED" ] || [ "$code" = 200 ] || REFUSED=$(docker logs --tail 5000 "$CADDY_CT" 2>&1 |
        grep -F 'Removing invalid block: ' | grep -F "\\n$DOMAIN {" | tail -n 1 |
        sed 's/.*Removing invalid block: //; s/\\n.*//' || true)
fi

# Let's Encrypt counts issuances per SET of names: five for the same name per 168
# hours. Reinstalling the panel while deleting the caddy directory throws away the
# certificate already issued and asks for a new one — on the sixth attempt issuance is
# refused and the panel goes quiet without a word of explanation. Saying so outright
# is cheaper than guessing.
RATE_LIMITED=0
if [ "$LOCAL_CA" != "1" ] && [ -n "$CADDY_CT" ] && docker logs "$CADDY_CT" --since 10m 2>&1 | grep -q rateLimited; then
    RATE_LIMITED=1
fi

printf '\n\033[32m════════════════════════════════════════════════════════\033[0m\n'
if [ -n "$REFUSED" ] && [ "$code" != 200 ]; then
    printf '  \033[31mcaddy refused its configuration, so the panel does not open:\033[0m\n  %s\n' "$REFUSED"
    printf '  The cause is in KERVAX_DOMAIN or KERVAX_ALLOW_IPS of %s/.env, or in the labels of another\n' "$DIR"
    printf '  site behind this caddy: docker logs %s --tail=50\n' "$CADDY_CT"
    printf '  Fix it soon: after a restart of caddy its other sites may not open either. Then run this script again.\n'
elif [ "$RATE_LIMITED" = "1" ]; then
    printf '  The panel is running, but the certificate for %s\n' "$DOMAIN"
    printf '  \033[33mwas not issued: Let'"'"'s Encrypt refused on a rate limit\033[0m (5 certificates\n'
    printf '  per name per 168 hours — usually the result of repeated reinstalls).\n'
    printf '  What to do: take another name, for example other.%s: put it into KERVAX_DOMAIN and\n' "$DOMAIN"
    printf '  KERVAX_PANEL_URL in %s/.env and run this script again (agents already installed use the old one),\n' "$DIR"
    printf '  or wait for the limit to lift. The exact time is in the log:\n'
    printf '    docker logs %s | grep rateLimited\n' "$CADDY_CT"
    printf '  For the future: do not delete /srv/caddy/data — the certificates live there.\n'
elif [ "$ready" = "1" ] && [ "$code" = "200" ]; then
    printf '  The panel is ready:  \033[1mhttps://%s\033[0m\n' "$DOMAIN"
    if [ -n "$ALLOW_IPS" ]; then
        printf '  Open it from the allowed addresses: %s\n' "$ALLOW_IPS"
        printf '  From the server itself it deliberately does not answer — it is not on the list.\n'
    fi
elif [ "$ready" = "1" ]; then
    printf '  The panel works, but does not open over https yet (curl: %s; the first certificate\n' "${code:-000}"
    printf '  takes up to a minute). Address: https://%s\n' "$DOMAIN"
    printf '  If it does not open in a couple of minutes: docker logs %s --tail=50\n' "${CADDY_CT:-<caddy container>}"
    printf '  caddy must look for sites in the docker network %s (KERVAX_CADDY_NETWORK in .env)\n' "$CADDY_NET"
else
    printf '  The containers are up, but the panel does not answer from the inside yet.\n'
    printf '  Address: https://%s\n' "$DOMAIN"
    printf '  Check: docker compose %s logs --tail=50\n' "$FILES"
fi
if [ -n "$REFUSED" ] && [ "$code" = 200 ]; then
    printf '\n  \033[31mWARNING: caddy refused its last configuration and works on the previous one:\033[0m\n  %s\n' "$REFUSED"
    printf '  After its restart none of its sites opens. The cause: docker logs %s --tail=50\n' "$CADDY_CT"
fi
if [ "$UPGRADE" = 1 ]; then
    # an upgrade does not print the password: it stays in the terminal's scrollback and in CI logs,
    # and the one in .env is only the first one, the panel's own may be different by now
    printf '  Login:     admin, the password as before (the first one is KERVAX_ADMIN_PASSWORD in %s/.env)\n' "$DIR"
else
    printf '  Login:     \033[1madmin\033[0m\n'
    printf '  Password:  \033[1m%s\033[0m\n' "$ADMIN_PW"
    printf '  It is also stored in %s/.env\n' "$DIR"
fi
[ -z "$SKIPPED" ] || printf '  \033[33mNOTE: this is %s. The images of %s, the newest release, are not published yet:\033[0m\n  run this script again in half an hour\n' "$TAG" "$SKIPPED"
[ -z "$DUMP_FILE" ] || printf '  Database before the upgrade: %s (how to go back: above)\n' "$DUMP_FILE"
[ -z "$DUMP_WARN" ] || printf '  \033[31mWARNING: %s\033[0m\n' "$DUMP_WARN"
if [ "$LOCAL_CA" = "1" ]; then
    printf '\n  The certificate is issued by caddy'"'"'s internal CA, which nobody trusts yet.\n'
    if [ -f "$CA_FILE" ]; then
        FP=$(openssl x509 -in "$CA_FILE" -noout -fingerprint -sha256 2>/dev/null | cut -d= -f2)
        printf '  Its root: %s\n' "$CA_FILE"
        [ -n "$FP" ] && printf '  SHA-256:  %s\n' "$FP"
        printf '  Agents: nothing to do by hand. The install command in the panel carries\n'
        printf '  this root, and install.sh adds it to the system trust store of the node.\n'
        printf '  Browser: import the root as a trusted authority, it is served at\n'
        printf '    https://%s/api/agent/ca.crt (or copy the file above).\n' "$DOMAIN"
        printf '  Any other Debian/Ubuntu machine (curl, scripts):\n'
        printf '    cp panel-ca.crt /usr/local/share/ca-certificates/kervax-panel.crt && update-ca-certificates\n'
    fi
    case "$DOMAIN" in
        *[!0-9.]*)
            printf '  The name %s must resolve on every agent machine and on your computer:\n' "$DOMAIN"
            printf '  local DNS or a line in /etc/hosts (see docs/install.md).\n' ;;
    esac
fi
# An allow-list without the address of whoever runs this is most often a mistake. sudo drops
# SSH_CONNECTION, the parent processes still have it.
ssh_from() {
    p=$$
    while [ "${p:-0}" -gt 1 ]; do
        from=$(tr '\0' '\n' 2>/dev/null < "/proc/$p/environ" | sed -n 's/^SSH_CONNECTION=\(::ffff:\)\{0,1\}\([^ ]*\) .*/\2/p' | head -n 1)
        [ -z "$from" ] || { printf '%s\n' "$from"; return 0; }
        p=$(sed -n 's/^PPid:[[:space:]]*//p' "/proc/$p/status" 2>/dev/null || true)
    done
}
ip_listed() {       # is address $1 in list $2 (yes also for IPv6 networks and private_ranges, not computed here)
    A="$1" L="$2" awk '
        function num(s, p) { split(s, p, "."); return ((p[1] * 256 + p[2]) * 256 + p[3]) * 256 + p[4] }
        BEGIN {
            a = ENVIRON["A"]; n = split(ENVIRON["L"], l, " ")
            for (i = 1; i <= n; i++) {
                split(l[i], c, "/")
                if (c[1] == a || l[i] == "private_ranges" || (a ~ /:/ && l[i] ~ /:.*\//)) exit 0
                if (a ~ /:/ || l[i] ~ /:/ || c[2] == "") continue
                size = 2 ^ (32 - c[2])
                if (int(num(c[1]) / size) == int(num(a) / size)) exit 0
            }
            exit 1
        }'
}
if [ -n "$ALLOW_IPS" ]; then
    me=$(ssh_from || true)
    if [ -n "$me" ] && ! ip_listed "$me" "$ALLOW_IPS"; then
        printf '\n\033[33m  WARNING: you are connected from %s, and the list does not let it in:\n' "$me"
        printf '  the panel will not open from there. To add it, run this script again:\n'
        printf '    ... | sudo sh -s -- --allow-ips "%s %s"\033[0m\n' "$ALLOW_IPS" "$me"
    fi
fi
if [ "$GW_SHARED" = 1 ]; then
    printf '\n\033[33m  WARNING: the docker network %s of your caddy has no IPv6. Every IPv6 client reaches\n' "$CADDY_NET"
    printf '  caddy from one address, so with an allow-list the panel opens over IPv6 for no one, and a check\n'
    printf '  of the panel from this server itself does not get in. What to do: above, at the caddy step.\033[0m\n'
fi
if [ -z "$ALLOW_IPS" ] && [ "$LOCAL_CA" = "1" ]; then
    printf '\n\033[33m  WARNING: the whole local network reaches the panel, only the password\n'
    printf '  protects it. Restrict access with:\n'
    printf '    ... | sudo sh -s -- --allow-ips "your.ip"\033[0m\n'
elif [ -z "$ALLOW_IPS" ]; then
    printf '\n\033[33m  WARNING: the panel is open to the whole internet (the allow-list is\n'
    printf '  empty) — only the password protects it. Restrict access with:\n'
    printf '    ... | sudo sh -s -- --allow-ips "your.ip"\033[0m\n'
fi
printf '\033[32m════════════════════════════════════════════════════════\033[0m\n\n'
printf 'Next: change the password, enable 2FA in the ⚙ menu, and add your first server\n'
printf 'with the "Add server" button — the panel will show the agent install command.\n'
[ -z "$REFUSED" ] || [ "$code" = 200 ] || exit 1
