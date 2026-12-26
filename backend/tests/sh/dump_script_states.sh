#!/usr/bin/env bash
# Not a test: makes the list DUMP_OLD_SUMS of agent/backup-setup.sh. Prints the sum of every dump
# script the helpers 0.23-0.61 generated and of every form the refresh of a later version left it in,
# whichever versions a node went through. The versions are published, the list does not change.
# Overwrites /lib65/kervax: only as root in a throwaway container, with the full history of the repo:
#   dump_script_states.sh prepare <repo> <dir>   take the helpers out of git into <dir>
#   dump_script_states.sh run <dir> <out>        generate; <out>/states/<slot>/<sum>, <out>/sums
set -u
export LC_ALL=C
D=/lib65/kervax/dumps.d

if [ "$1" = prepare ]; then
  n=0; mkdir -p "$3"
  cp "$2/agent/backup-setup.sh" "$3/current.sh.full"
  for c in v1.1.1 $(git -C "$2" log --reverse --format=%h v1.8.220 -- agent/backup-setup.sh); do
    git -C "$2" show "$c:agent/backup-setup.sh" > "$3/full"
    n=$((n + 1)); f="$3/$(printf %02d $n)-$(sed -n 's/^KERVAX_SETUP_VERSION=\([0-9.]*\).*/\1/p' "$3/full" | head -n 1)"
    # the body of the helper without its last "case"
    awk "/<<-?'?HELPER_EOF/ { on = 1; next } on && /^HELPER_EOF\$/ { exit } on" "$3/full" > "$3/body"
    k=$(grep -n '^case "${1:-}" in' "$3/body" | tail -n 1 | cut -d: -f1)
    head -n $((k - 1)) "$3/body" > "$f.lib"
    # what its refresh did to the scripts already there, in that order
    tail -n +"$k" "$3/body" | awk '/refresh\)/ { on = 1 } on { print } on && /;;/ { exit }' \
      | grep -oE 'dumps_[a-z_]+_maybe' | grep -v dumps_trigger_maybe | tr '\n' ' ' > "$f.refresh"
  done
  awk '/^dump_script_norm\(\) \{/ { on = 1 } on { print } on && /^}/ { exit }' "$3/current.sh.full" > "$3/norm.sh"
  rm -f "$3/full" "$3/body" "$3/current.sh.full"
  exit 0
fi

L=$2 OUT=$3; S=$OUT/states; W=$(mktemp -d); mkdir -p "$S" /lib65/kervax; : > "$OUT/sums"
DUMPS_D=$D; . "$L/norm.sh"
add() {  # file slot
  local s; s=$(dump_script_norm "$1" "$2" | cksum | cut -d' ' -f1)
  [ ! -e "$S/$2/$s" ] || return 0
  mkdir -p "$S/$2"; cp "$1" "$S/$2/$s"; echo "$s" >> "$OUT/sums"; echo "$2 $s" >> "$W/new"
}
refresh() {  # helper, its functions, file with the "<slot> <sum>" to go through
  cp "$3" "$W/left"
  while [ -s "$W/left" ]; do  # one script of every slot at a time
    rm -rf "$D"; mkdir -p "$D"; : > "$W/now"; : > "$W/rest"
    awk -v now="$W/now" -v rest="$W/rest" '!($1 in s) { s[$1] = 1; print > now; next } { print > rest }' "$W/left"
    while read -r slot s; do cp "$S/$slot/$s" "$D/$slot.sh"; chmod 700 "$D/$slot.sh"; done < "$W/now"
    ( . "$1"; set +euo pipefail; for f in $2; do "$f"; done ) > /dev/null 2>&1
    while read -r slot s; do add "$D/$slot.sh" "$slot"; done < "$W/now"
    mv "$W/rest" "$W/left"
  done
}
# up to 0.60 the path of the database stood in the script of Grafana, and dump_script_norm knows a real one
mkdir -p /var/lib/grafana; : > /var/lib/grafana/grafana.db
last=""
for lib in "$L"/*.lib; do
  : > "$W/new"; rm -f "$W/script"; what=$(cat "${lib%.lib}.refresh")
  for target in "" app-db.x_1 k8s.ns1.sts.db1; do for e in pg mysql mongo ch redis rabbitmq k8s grafana neo4j qdrant; do
    rm -rf "$D" /backup; mkdir -p "$D" /var/lib/kervax
    ( . "$lib"; set +euo pipefail; declare -f kube_ctl > "$W/kube_ctl"
      dump_probe() { MY_BIN=mariadb-dump; MY_DEF=/etc/mysql/debian.cnf; }
      write_run_dumps() { :; }; refresh_config() { :; }; find_script() { return 1; }; systemctl() { return 1; }
      kube_ctl() { echo kubectl; }
      # up to 0.26 enabling a dump took a trial one
      docker() { echo "$*"; }; sudo() { :; }; mysqldump() { echo x; }; k3s() { :; }; k0s() { :; }
      cmd_dump_setup $e $target ) > /dev/null 2>&1
    slot=$e${target:+@$target}
    [ -f "$D/$slot.sh" ] || continue
    # the script carries kube_ctl: the real one, not the stub it was generated with
    awk -v real="$W/kube_ctl" '/^kube_ctl \(\) *$/ { while ((getline l < real) > 0) print l; skip = 1; next }
      skip { if ($0 == "}") skip = 0; next } { print }' "$D/$slot.sh" > "$W/script"
    add "$W/script" "$slot"
  done; done
  [ -s "$W/script" ] || { echo "${lib##*/} generated nothing" >&2; exit 1; }
  if [ -n "$what" ]; then
    # a refresh that does what the one before it did has nothing to add to scripts that went through that one
    same=$( ( . "$lib"; set +euo pipefail
      declare -f $what dump_path_guard dump_sys_dir dump_path_safe dump_mem_guard cg_of dx_why dump_gz_header pg_dump_body dumps_pg_body
      set | grep -aE '^(DUMP_|PG_)' ) 2>/dev/null | cksum)
    if [ "$same" = "$last" ]; then cp "$W/new" "$W/todo"
    else find "$S" -type f | sed "s#^$S/##; s#/# #" > "$W/todo"; fi
    last=$same; refresh "$lib" "$what" "$W/todo"
  fi
  echo "${lib##*/}: $(wc -l < "$OUT/sums") forms"
done
sort -nu "$OUT/sums" -o "$OUT/sums"; rm -rf "$W"
