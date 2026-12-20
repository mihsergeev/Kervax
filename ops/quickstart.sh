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
#   --allow-ips "A B"    let only these addresses reach the panel (see below)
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
BUILD=0
NO_BUILD=0
LOCAL_CA=0
DIR=/opt/kervax
VERSION=""
ALLOW_DOWNGRADE=0
NO_DUMP=0
REPO=https://github.com/mihsergeev/Kervax.git
CADDY_DIR="${KERVAX_CADDY_DIR:-/srv/caddy}"

while [ $# -gt 0 ]; do
    case "$1" in
        --domain) DOMAIN="$2"; shift 2 ;;
        --allow-ips) ALLOW_IPS="$2"; shift 2 ;;
        --build) BUILD=1; NO_BUILD=0; shift ;;
        --no-build) NO_BUILD=1; BUILD=0; shift ;;
        --local-ca) LOCAL_CA=1; shift ;;
        --dir) DIR="$2"; shift 2 ;;
        --version) VERSION="$2"; shift 2 ;;
        --allow-downgrade) ALLOW_DOWNGRADE=1; shift ;;
        --no-dump) NO_DUMP=1; shift ;;
        -h|--help) sed -n '2,42p' "$0"; exit 0 ;;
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
case "$ALLOW_IPS" in
    *[!0-9A-Fa-f.:/\ ]*) die "--allow-ips takes addresses and networks separated by spaces: \"203.0.113.10 198.51.100.0/24\"" ;;
esac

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

# ── 1. Ports ─────────────────────────────────────────────────────────────────
# Caddy needs ports 80/443 to obtain a certificate. A busy port is the most common
# reason for "the certificate was not issued". Checked BEFORE installing Docker:
# otherwise a machine that cannot host the panel would still be left with Docker on it.
for port in 80 443; do
    if ss -lnt 2>/dev/null | awk '{print $4}' | grep -qE "[:.]$port\$"; then
        # our own caddy on that port is fine, but docker may not be installed yet —
        # in which case the port is definitely held by something else
        { command -v docker >/dev/null 2>&1 &&
          docker ps --format '{{.Ports}}' 2>/dev/null | grep -q ":$port->"; } ||
            die "port $port is taken by another process — free it and try again"
    fi
done

# ── 2. Docker ────────────────────────────────────────────────────────────────
if command -v docker >/dev/null 2>&1; then
    say "Docker is already installed: $(docker --version)"
else
    say "Installing Docker"
    curl -fsSL https://get.docker.com | sh >/dev/null || die "could not install Docker"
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

# ── 3. Domain ────────────────────────────────────────────────────────────────
# A repeated run (an upgrade: quickstart without arguments) keeps what the first one
# chose. Otherwise a panel installed with --local-ca was switched back to Let's Encrypt
# and to <public-IP>.sslip.io, and the address everyone uses stopped answering.
# The same goes for --build: such a panel went over to the GHCR images, which carry no
# KERVAX_AGENT_PUBKEY of its own, and agent self-update stopped without a word.
if [ -f "$DIR/.env" ]; then
    grep -q '^COMPOSE_FILE=.*compose\.localca\.yml' "$DIR/.env" && LOCAL_CA=1
    if [ "$BUILD" = 0 ] && [ "$NO_BUILD" = 0 ]; then
        prev_files=$(grep '^COMPOSE_FILE=' "$DIR/.env" | tail -n 1)
        if [ -n "$prev_files" ]; then
            case "$prev_files" in *compose.ghcr.yml*) ;; *) BUILD=1 ;; esac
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
    if [ -z "$DOMAIN" ]; then
        DOMAIN=$(grep '^KERVAX_DOMAIN=' "$DIR/.env" | tail -n 1 | cut -d= -f2- | tr -d '\r' | sed "s/^[\"']//; s/[\"']\$//")
        [ -z "$DOMAIN" ] || DOMAIN_FROM_ENV=1
    fi
    # compose passes the panel's secrets as files made from .env (secrets: environment) and refuses
    # to start the panel when a line of them is missing: said now, before any file is replaced
    for k in KERVAX_JWT_SECRET KERVAX_ADMIN_PASSWORD KERVAX_DB_PASSWORD; do
        grep -Eq "^[[:space:]]*(export[[:space:]]+)?$k[[:space:]]*=" "$DIR/.env" ||
            die "$DIR/.env has no $k line, the panel cannot start without it. Put it back (docs/install.md, Secrets) and run this again"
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
NET_IPV6=$(docker network inspect caddy -f '{{.EnableIPv6}}' 2>/dev/null)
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
      dockerfile_inline: |
        FROM caddy:2.11.9-builder-alpine@sha256:9b3b78b3c3217d80a9c3b1ed0bef225f88a08b13b6ab49d2acb9c25236ce2d8b AS xcaddy
        FROM golang:1.27.5-alpine@sha256:5f45016684b61f62471a0fb44e9f5db16a4583df2cd2897c8e601123415c124d AS build
        COPY --from=xcaddy /usr/bin/xcaddy /usr/bin/xcaddy
        RUN GOTOOLCHAIN=local xcaddy build v2.11.9 --output /out/caddy \
              --with github.com/lucaslorentz/caddy-docker-proxy/v2@v2.13.1 \
              --replace golang.org/x/net=golang.org/x/net@v0.65.0 \
              --replace github.com/klauspost/compress=github.com/klauspost/compress@v1.21.0
        FROM caddy:2.11.9-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0
        RUN apk upgrade --no-cache
        COPY --from=build /out/caddy /usr/bin/caddy
        CMD ["caddy", "docker-proxy"]
    restart: unless-stopped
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
              --replace golang.org/x/net=golang.org/x/net@v0.62.0
              --replace golang.org/x/net=golang.org/x/net@v0.64.0 \
              --replace github.com/klauspost/compress=github.com/klauspost/compress@v1.20.2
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

# A repeated run updates caddy too, when it is ours: the compose file in $CADDY_DIR that this
# script wrote, and the running caddy started from it. Otherwise the caddy of the first install
# stayed as it was for good. Someone else's caddy is not touched, only named.
caddy_line=$(docker ps --format '{{.Names}} {{.Image}} {{.Label "com.docker.compose.project.working_dir"}}' \
    | grep caddy-docker-proxy | head -n 1)
caddy_wd=$(printf '%s\n' "$caddy_line" | cut -d' ' -f3-)
if [ -n "$caddy_line" ] && { [ "$caddy_wd" != "$CADDY_DIR" ] || ! caddy_ours; }; then
    say "WARNING: caddy-docker-proxy is running, but not from this script's $CADDY_DIR/compose.yml"
    echo "  (${caddy_wd:-started outside docker compose}). It is not updated here: keep it up to date"
    echo "  yourself, the panel only needs its 'caddy' network."
    if [ "$NET_IPV6" != "true" ] && ip -6 addr show scope global 2>/dev/null | grep -q inet6; then
        say "NOTE: the caddy network has no IPv6 and this host has a public one"
        echo "  An IPv6 client then reaches caddy from the bridge gateway, and the IP"
        echo "  allow-list cannot stop it. Either publish caddy's ports on 0.0.0.0 only,"
        echo "  or recreate the network with IPv6 (stop every stack in it, then"
        echo "  docker network rm caddy && docker network create --ipv6 caddy)."
    fi
elif [ -s "$CADDY_DIR/compose.yml" ] && ! caddy_ours; then
    say "WARNING: caddy-docker-proxy is not running, and $CADDY_DIR/compose.yml is not this script's"
    echo "  The file is left as it is. Start your caddy-docker-proxy yourself: the panel needs one"
    echo "  in the 'caddy' network to be reachable over https."
else
    mkdir -p "$CADDY_DIR"
    caddy_write "$CADDY_DIR/compose.yml.new"
    if [ -s "$CADDY_DIR/compose.yml" ] && cmp -s "$CADDY_DIR/compose.yml.new" "$CADDY_DIR/compose.yml"; then
        rm -f "$CADDY_DIR/compose.yml.new"
        caddy_build=""
    else
        caddy_build="--build"
    fi
    if [ -n "$caddy_line" ] && [ -z "$caddy_build" ]; then
        say "caddy-docker-proxy in $CADDY_DIR is up to date"
    elif [ -n "$caddy_line" ]; then
        say "Updating caddy-docker-proxy in $CADDY_DIR"
        cp -p "$CADDY_DIR/compose.yml" "$CADDY_DIR/compose.yml.prev"
        mv -f "$CADDY_DIR/compose.yml.new" "$CADDY_DIR/compose.yml"
        # the build goes before the containers are recreated: a failed one leaves caddy running
        if (cd "$CADDY_DIR" && docker compose up -d --build </dev/null >/dev/null); then
            rm -f "$CADDY_DIR/compose.yml.prev"
        else
            mv -f "$CADDY_DIR/compose.yml.prev" "$CADDY_DIR/compose.yml"
            (cd "$CADDY_DIR" && docker compose up -d </dev/null >/dev/null 2>&1) || true
            say "WARNING: caddy could not be updated, the previous one stays"
            echo "  Its file is back in $CADDY_DIR/compose.yml. The panel is installed all the same;"
            echo "  run this script again later to update caddy."
        fi
    else
        say "Starting caddy-docker-proxy (TLS and certificates)"
        [ -z "$caddy_build" ] || mv -f "$CADDY_DIR/compose.yml.new" "$CADDY_DIR/compose.yml"
        # a changed file is built anew: an image left from an older file would start otherwise
        (cd "$CADDY_DIR" && docker compose up -d $caddy_build </dev/null >/dev/null) || die "caddy failed to start"
    fi
fi

# ── 5. Repository ────────────────────────────────────────────────────────────
# A release, never main: the scripts below run as root and the images have to match them.
# The latest release is the highest stable vX.Y.Z tag whose images are already in the registry -
# the order ops/release-latest.sh moves the latest images in. GitHub's "latest release" is not
# used: a backport published after a newer version becomes it and would take the panel back. A
# tag comes minutes before its images (the Release workflow), and a failed workflow leaves a tag
# without them for good: such a tag is passed over, before anything in $DIR or .env changes.
# --build builds the images itself and takes the highest tag.
command -v git >/dev/null 2>&1 || (apt-get update -qq && apt-get install -y -qq git) >/dev/null 2>&1
IMAGES=ghcr.io/mihsergeev      # the owner in lower case, as release.yml publishes it
stable_tags() {                # stable tags of the repository, highest first
    git ls-remote --tags --refs "$REPO" 'refs/tags/v*' 2>/dev/null | cut -f2 | sed -n 's#^refs/tags/##p' \
        | grep -E '^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$' \
        | sort -t . -k 1.2,1nr -k 2,2nr -k 3,3nr
}
published() {                  # both images of release $1 are in the registry
    docker manifest inspect "$IMAGES/kervax-backend:${1#v}" >/dev/null 2>&1 &&
        docker manifest inspect "$IMAGES/kervax-frontend:${1#v}" >/dev/null 2>&1
}
# ver_lt A B: version A (without v) is lower than B, by numbers; pre-release suffixes are ignored
ver_lt() {
    [ "${1%%-*}" != "${2%%-*}" ] &&
        [ "$(printf '%s\n%s\n' "${1%%-*}" "${2%%-*}" | sort -t . -k 1,1n -k 2,2n -k 3,3n | head -n 1)" = "${1%%-*}" ]
}
if [ -n "$VERSION" ]; then
    TAG="v${VERSION#v}"
    # the whole value, not line by line: a newline would smuggle anything past grep
    case "$TAG" in *[!0-9A-Za-z.-]*) TAG="" ;; esac
    printf '%s\n' "$TAG" | grep -Eqx 'v[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?' \
        || die "--version must look like vX.Y.Z"
    [ "$BUILD" = 1 ] || published "$TAG" || die "the images of $TAG are not in $IMAGES (not published yet, or is ghcr.io out of reach?).
  Pick another release, wait a few minutes after a fresh tag, or build from source: --build"
else
    TAG=""
    n=0
    for t in $(stable_tags); do
        if [ "$BUILD" = 1 ] || published "$t"; then TAG=$t; break; fi
        echo "  $t: its images are not in $IMAGES (yet), looking at the previous release"
        n=$((n + 1))
        [ "$n" -lt 5 ] || break
    done
    [ -n "$TAG" ] || [ "$n" = 0 ] || die "none of the latest $n releases has its images in $IMAGES: is ghcr.io reachable?
  Or build from source: --build"
    [ -n "$TAG" ] || die "could not get the releases from github.com: is it reachable? Or pass --version vX.Y.Z"
fi
if [ -d "$DIR/.git" ]; then
    say "Updating $DIR to $TAG"
    # only that tag: a tag that changed on the server is refused, not taken over
    git -C "$DIR" fetch -q origin "refs/tags/$TAG:refs/tags/$TAG" >/dev/null || die "could not fetch $TAG into $DIR"
    # Never backwards on its own: the database was migrated by the newer code, and the older
    # backend fails at start on a revision it does not know (alembic) and restarts in a loop.
    CUR=$(grep '^KERVAX_VERSION=' "$DIR/.env" 2>/dev/null | tail -n 1 | cut -d= -f2-)
    printf '%s\n' "$CUR" | grep -Eqx '[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?' || CUR=""
    BACK=""
    if [ -n "$CUR" ]; then
        # the installed release is known: only its number matters (an upgrade from a backport
        # release is not a descendant of the newer tag, and that is fine)
        ver_lt "${TAG#v}" "$CUR" && BACK="$TAG is older than the installed $CUR.
  The database may already have a newer schema, and the older panel would not start on it.
  Pass --allow-downgrade only together with a backup of the $TAG database to restore"
    elif grep '^COMPOSE_FILE=' "$DIR/.env" 2>/dev/null | grep -q 'compose\.ghcr\.yml'; then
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
# The set of overlays is decided HERE because it has to be written into .env (below).
if [ "$BUILD" = "1" ]; then
    COMPOSE_LIST="compose.yml:compose.caddy.yml"
else
    COMPOSE_LIST="compose.yml:compose.ghcr.yml:compose.caddy.yml"
fi
[ "$LOCAL_CA" = "1" ] && COMPOSE_LIST="$COMPOSE_LIST:compose.localca.yml"
FILES=$(printf -- '-f %s ' $(echo "$COMPOSE_LIST" | tr ':' ' '))

UPGRADE=0
OLD_VER=""
if [ -f .env ]; then
    say ".env already exists — leaving it as is"
    # the release the panel runs until the start below (its database is dumped below)
    UPGRADE=1
    OLD_VER=$(grep '^KERVAX_VERSION=' .env | tail -n 1 | cut -d= -f2-)
    printf '%s\n' "$OLD_VER" | grep -Eqx '[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?' || OLD_VER=""
    # compose needs a KERVAX_BACKUP_KEY line (secrets: environment), an empty one will do, and installs
    # older than 1.8.27 have none. Appended in place: the rest of .env, its mode and inode stay
    if ! grep -Eq '^[[:space:]]*(export[[:space:]]+)?KERVAX_BACKUP_KEY[[:space:]]*=' .env; then
        { [ -z "$(tail -c 1 .env)" ] || echo; echo 'KERVAX_BACKUP_KEY='; } >> .env
        echo "  an empty KERVAX_BACKUP_KEY= added to it (compose needs the line)"
    fi
else
    say "Writing .env with random secrets"
    # 0600 from the start: with the default umask the copy was readable by everyone until
    # the chmod below, and the secrets go into it in between
    (umask 077 && cp .env.example .env)
    ADMIN_PW=$(openssl rand -base64 18)
    # The value reaches awk through the environment, never the text of a program (sed "s|..|$2|"
    # ran a crafted value as a command). The copy is 0600 too, and .env keeps its inode and mode.
    set_env() {
        (umask 077 && K="$1" V="$2" awk 'index($0, ENVIRON["K"] "=") == 1 { print ENVIRON["K"] "=" ENVIRON["V"]; next }
            { print }' .env > .env.new) && cat .env.new > .env && rm -f .env.new
    }
    set_env KERVAX_ADMIN_PASSWORD "$ADMIN_PW"
    set_env KERVAX_JWT_SECRET "$(openssl rand -hex 32)"
    set_env KERVAX_DB_PASSWORD "$(openssl rand -hex 24)"
    set_env KERVAX_DOMAIN "$DOMAIN"
    set_env KERVAX_PANEL_URL "https://$DOMAIN"
    set_env KERVAX_ALLOW_IPS "$ALLOW_IPS"
    chmod 600 .env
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
pre_upgrade_dump() {
    envv() { grep "^$1=" .env | tail -n 1 | cut -d= -f2-; }
    db_user=$(envv KERVAX_DB_USER); db_user=${db_user:-kervax}
    db_name=$(envv KERVAX_DB_NAME); db_name=${db_name:-kervax}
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
    PGPASSWORD=$(envv KERVAX_DB_PASSWORD)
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
        name="pre-upgrade-$OLD_VER-$rev.dump"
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
    echo "    cd $DIR && docker compose stop backend"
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
if grep -q '^COMPOSE_FILE=' .env; then
    sed -i "s|^COMPOSE_FILE=.*|COMPOSE_FILE=$COMPOSE_LIST|" .env
else
    printf 'COMPOSE_FILE=%s\n' "$COMPOSE_LIST" >> .env
fi

# KERVAX_VERSION is written ALWAYS as well: it pins the images (compose.ghcr.yml) to the
# release checked out above. Without it they follow latest, and the panel's files and
# images drift apart.
if grep -q '^KERVAX_VERSION=' .env; then
    sed -i "s|^KERVAX_VERSION=.*|KERVAX_VERSION=${TAG#v}|" .env
else
    printf 'KERVAX_VERSION=%s\n' "${TAG#v}" >> .env
fi

# KERVAX_PROXY_GATEWAY is written ALWAYS too. The caddy overlay allows that one
# address so a local probe works: the agent checks a whitelisted site from inside
# its own server, docker publishes the port through its proxy, and caddy sees the
# gateway of its network rather than the loopback. One address, never the whole
# 172.16.0.0/12 - a range there would also let in every neighbouring container and,
# on an IPv4-only network, every IPv6 client.
PROXY_GW=$(docker network inspect caddy \
    -f '{{range .IPAM.Config}}{{if .Gateway}}{{.Gateway}} {{end}}{{end}}' 2>/dev/null \
    | sed 's/ *$//')
if grep -q '^KERVAX_PROXY_GATEWAY=' .env; then
    sed -i "s|^KERVAX_PROXY_GATEWAY=.*|KERVAX_PROXY_GATEWAY=$PROXY_GW|" .env
else
    printf 'KERVAX_PROXY_GATEWAY=%s\n' "$PROXY_GW" >> .env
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
    svcs=$(docker compose $FILES config --services </dev/null 2>/dev/null | grep -x -e backend -e scheduler | tr '\n' ' ')
    svcs=${svcs% }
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
EPOCH=$(date -u +%G-%V)
# shellcheck disable=SC2086  # $FILES is a list of words
if [ "$BUILD" = "1" ]; then
    say "Building images from source (a few minutes, needs about 2 GB of RAM)"
    # the week number, as ops/deploy.sh passes it: the layer of OS packages (apt in the backend,
    # apk in the frontend) is rebuilt once a week, the build cache keeps everything else
    if [ "$DB_CHANGED" = 1 ]; then
        # the build and the db image before the stop: the panel keeps running meanwhile
        env KERVAX_DEPS_EPOCH="$EPOCH" docker compose $FILES build </dev/null || die "the build failed"
        img=$(docker compose $FILES config --images db </dev/null 2>/dev/null | head -n 1)
        if [ -z "$img" ] || [ -z "$(docker image inspect -f '{{.Id}}' "$img" </dev/null 2>/dev/null)" ]; then
            docker compose $FILES pull db </dev/null \
                || die "the database image could not be pulled - the running panel was not stopped"
        fi
        stop_db_clients
        env KERVAX_DEPS_EPOCH="$EPOCH" docker compose $FILES up -d || up_failed
    else
        env KERVAX_DEPS_EPOCH="$EPOCH" docker compose $FILES up -d --build || die "the build failed"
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

# The public address is only checked when the panel is open to everyone: otherwise a
# request from the server is doomed (see above). It doubles as a certificate check.
CADDY_CT=$(docker ps --format '{{.Names}} {{.Image}}' | grep caddy-docker-proxy | head -1 | cut -d' ' -f1)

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

code=""
if [ -z "$ALLOW_IPS" ]; then
    i=0
    while [ $i -lt 30 ]; do
        code=$(curl -s -o /dev/null -w '%{http_code}' $CURL_CA "https://$DOMAIN/api/health" --max-time 5 || true)
        [ "$code" = "200" ] && break
        i=$((i + 1))
        sleep 2
    done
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
if [ "$RATE_LIMITED" = "1" ]; then
    printf '  The panel is running, but the certificate for %s\n' "$DOMAIN"
    printf '  \033[33mwas not issued: Let'"'"'s Encrypt refused on a rate limit\033[0m (5 certificates\n'
    printf '  per name per 168 hours — usually the result of repeated reinstalls).\n'
    printf '  What to do: use a different name (--domain other.%s)\n' "$DOMAIN"
    printf '  or wait for the limit to lift. The exact time is in the log:\n'
    printf '    docker logs %s | grep rateLimited\n' "$CADDY_CT"
    printf '  For the future: do not delete /srv/caddy/data — the certificates live there.\n'
elif [ "$ready" = "1" ] && { [ -z "$ALLOW_IPS" ] && [ "$code" = "200" ] || [ -n "$ALLOW_IPS" ]; }; then
    printf '  The panel is ready:  \033[1mhttps://%s\033[0m\n' "$DOMAIN"
    if [ -n "$ALLOW_IPS" ]; then
        printf '  Open it from the allowed addresses: %s\n' "$ALLOW_IPS"
        printf '  From the server itself it deliberately does not answer — it is not on the list.\n'
    fi
elif [ "$ready" = "1" ]; then
    printf '  The panel works, but https has not answered yet (the first certificate\n'
    printf '  takes up to a minute). Address: https://%s\n' "$DOMAIN"
    printf '  If nothing appears in a couple of minutes: docker compose %s logs caddy --tail=50\n' "$FILES"
else
    printf '  The containers are up, but the panel does not answer from the inside yet.\n'
    printf '  Address: https://%s\n' "$DOMAIN"
    printf '  Check: docker compose %s logs --tail=50\n' "$FILES"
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
if [ -z "$ALLOW_IPS" ] && [ "$LOCAL_CA" = "1" ]; then
    printf '\n\033[33m  WARNING: the whole local network reaches the panel, only the password\n'
    printf '  protects it. Restrict access with:\n'
    printf '    KERVAX_ALLOW_IPS="your.ip" in %s/.env, then\n' "$DIR"
    printf '    docker compose %s up -d frontend\033[0m\n' "$FILES"
elif [ -z "$ALLOW_IPS" ]; then
    printf '\n\033[33m  WARNING: the panel is open to the whole internet (the allow-list is\n'
    printf '  empty) — only the password protects it. Restrict access with:\n'
    printf '    KERVAX_ALLOW_IPS="your.ip" in %s/.env, then\n' "$DIR"
    printf '    docker compose %s up -d frontend\033[0m\n' "$FILES"
fi
printf '\033[32m════════════════════════════════════════════════════════\033[0m\n\n'
printf 'Next: change the password, enable 2FA in the ⚙ menu, and add your first server\n'
printf 'with the "Add server" button — the panel will show the agent install command.\n'
