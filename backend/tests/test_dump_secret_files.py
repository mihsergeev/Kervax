"""helper backup-setup 0.61: пароль базы из *_FILE, Grafana по цели, свои бэкапы Vault и задания
без имени контейнера.

Живые случаи (имена нейтральные): bitnami-чарт MariaDB 20.x в k3s отдает только
MARIADB_ROOT_PASSWORD_FILE, и проба дампа входила с пустым паролем; на ноде с двумя Grafana
(по namespace) дамп брал первую найденную grafana.db; свой таймер `vault operator raft snapshot`
не закрывал находку по Vault; скрипт `docker exec "$DB"` с именем из COMPOSE_PROJECT_NAME не
закрывал базу, потому что на ноде еще две postgres.
"""
import json
import os
import re
import shutil
import subprocess
import sys

import pytest

from tests.test_dump_reason import SRC, _run


def _snippet(name: str) -> str:
    m = re.search(rf"^{name}='(.*)'$", SRC, re.M)
    assert m, name
    assert "'" not in m.group(1)  # уходит внутрь sh -c '...' сгенерированных скриптов
    return m.group(1)


def _sh(snippet: str, show: str, env: dict) -> str:
    sh = shutil.which("sh")
    if not sh:
        pytest.skip("нет sh")
    out = subprocess.run([sh, "-c", snippet + " " + show], env={"PATH": os.environ.get("PATH", ""), **env},
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return out.stdout


@pytest.mark.parametrize("env,want", [
    ({"MARIADB_ROOT_PASSWORD_FILE": "{f}"}, "root|s3cret"),
    ({"MYSQL_ROOT_PASSWORD_FILE": "{f}"}, "root|s3cret"),
    ({"MARIADB_ROOT_PASSWORD": "from-env", "MARIADB_ROOT_PASSWORD_FILE": "{f}"}, "root|from-env"),
    ({"MYSQL_ROOT_PASSWORD": "from-env"}, "root|from-env"),
    ({"MARIADB_ROOT_USER": "admin", "MARIADB_ROOT_PASSWORD_FILE": "{f}"}, "admin|s3cret"),
    ({"MARIADB_ROOT_PASSWORD_FILE": "{missing}"}, "root|"),
    ({}, "root|"),
])
def test_mysql_password_from_env_or_file(tmp_path, env, want):
    secret = tmp_path / "root-password"
    secret.write_text("s3cret\n", encoding="utf-8")
    env = {k: v.format(f=secret.as_posix(), missing=(tmp_path / "nope").as_posix()) for k, v in env.items()}
    assert _sh(_snippet("MY_PW_SH"), 'printf "%s|%s" "$MYU" "$MYSQL_PWD"', env) == want


@pytest.mark.parametrize("env,want", [
    ({"POSTGRES_PASSWORD_FILE": "{f}"}, "s3cret"),
    ({"POSTGRESQL_POSTGRES_PASSWORD_FILE": "{f}"}, "s3cret"),
    ({"POSTGRESQL_PASSWORD_FILE": "{f}"}, "s3cret"),
    ({"POSTGRES_PASSWORD": "from-env", "POSTGRES_PASSWORD_FILE": "{f}"}, "from-env"),
    ({"POSTGRESQL_POSTGRES_PASSWORD": "pg-admin", "POSTGRESQL_PASSWORD": "app"}, "pg-admin"),
    ({}, ""),
])
def test_pg_password_from_env_or_file(tmp_path, env, want):
    secret = tmp_path / "pg-password"
    secret.write_text("s3cret\n", encoding="utf-8")
    env = {k: v.format(f=secret.as_posix()) for k, v in env.items()}
    assert _sh(_snippet("PG_PW_SH"), 'printf "%s" "$PGPASSWORD"', env) == want


def test_probe_and_generated_scripts_use_the_shared_snippets():
    probe = SRC[SRC.index("dump_probe() {"):SRC.index("# Compression of the dumps (0.30)")]
    setup = SRC[SRC.index("cmd_dump_setup() {"):SRC.index("cmd_dump_remove() {")]
    # пароль только из окружения контейнера больше нигде не собирается сам по себе
    for src in (probe, setup):
        assert 'MYSQL_PWD="${MYSQL_ROOT_PASSWORD:-${MARIADB_ROOT_PASSWORD:-}}"; export MYSQL_PWD; if' not in src
        assert "PGPASSWORD=\"${POSTGRES_PASSWORD:-${PGPASSWORD:-}}\"" not in src
    assert 'KEX sh -c "$(my_dump_sh --no-data)"' in probe
    assert 'docker exec "$container" sh -c "$(my_dump_sh --no-data)"' in probe
    assert 'PGPW="$PG_PW_SH"' in SRC[SRC.index("pg_probe() ("):SRC.index("dump_probe() {")]
    script = SRC[SRC.index("dump_script() {"):SRC.index("dump_script_write() {")]
    assert "printf 'PGPW=%q\\n' \"$PG_PW_SH\"" in script and "\"$(my_dump_sh '\"$@\"')\"" in script


STUB_BIN = r'''
mkdir -p "$T/bin"; printf 's3cret\n' > "$T/secret"; export SECRET="$T/secret" PATH="$T/bin:$PATH"
'''


def test_mysql_dump_in_container_with_password_file_only(tmp_path):
    """bitnami: в окружении только MARIADB_ROOT_PASSWORD_FILE - проба проходит, дамп снимается, а
    пароля нет ни в аргументах docker exec, ни в сгенерированном скрипте"""
    got = _run(tmp_path, STUB_BIN + r'''
cat > "$T/bin/docker" <<'EOF'
#!/bin/sh
[ "$1" = inspect ] && { case "$*" in *State.Status*) echo running ;; esac; exit 0; }
[ "$1" = exec ] || exit 1
shift; [ "$1" = -u ] && shift 2; shift
case "$*" in *s3cret*) echo "password in argv" >&2; exit 9 ;; esac
exec env -i PATH="$PATH" MARIADB_ROOT_PASSWORD_FILE="$SECRET" "$@"
EOF
cat > "$T/bin/mariadb-dump" <<'EOF'
#!/bin/sh
[ "$MYSQL_PWD" = s3cret ] || { echo "Access denied for user '$2' (using password: NO)" >&2; exit 2; }
echo "-- MariaDB dump as $2"
EOF
chmod +x "$T/bin/docker" "$T/bin/mariadb-dump"
cmd_dump_setup mysql db-a; echo "RC=$?"
echo "IN_SCRIPT=$(grep -c s3cret "$DUMPS_D/mysql@db-a.sh")"
bash "$DUMPS_D/mysql@db-a.sh"; echo "DUMP_RC=$?"
for f in "$T"/backup/mysql/db-a/mysqldump-all-*.sql.gz; do gzip -dc "$f"; done
''')
    assert "OK mysql dumps enabled" in got and "RC=0" in got, got
    assert "IN_SCRIPT=0" in got and "DUMP_RC=0" in got, got
    assert "-- MariaDB dump as root" in got, got


def test_pg_dump_in_container_with_password_file_only(tmp_path):
    """образ без пользователя postgres (-u postgres не входит), пароль только в POSTGRES_PASSWORD_FILE"""
    got = _run(tmp_path, STUB_BIN + r'''
cat > "$T/bin/docker" <<'EOF'
#!/bin/sh
[ "$1" = inspect ] && { case "$*" in *State.Status*) echo running ;; esac; exit 0; }
[ "$1" = exec ] || exit 1
shift; [ "$1" = -u ] && exit 1
shift
exec env -i PATH="$PATH" POSTGRES_PASSWORD_FILE="$SECRET" "$@"
EOF
for t in pg_dumpall psql pg_dump; do
  printf '#!/bin/sh\n[ "$PGPASSWORD" = s3cret ] || { echo "password authentication failed" >&2; exit 2; }\n' > "$T/bin/$t"
done
echo 'echo "-- globals"' >> "$T/bin/pg_dumpall"
echo 'printf "appdb\0"' >> "$T/bin/psql"
echo 'for a; do last=$a; done; echo "-- database $last"; echo "-- PostgreSQL database dump complete"' >> "$T/bin/pg_dump"
chmod +x "$T/bin/"*
cmd_dump_setup pg db-a; echo "RC=$?"
bash "$DUMPS_D/pg@db-a.sh"; echo "DUMP_RC=$?"
for f in "$T"/backup/pg/db-a/*/appdb.sql.gz "$T"/backup/pg/db-a/*/globals.sql.gz; do gzip -dc "$f"; done
''')
    assert "OK pg dumps enabled" in got and "RC=0" in got, got
    assert "DUMP_RC=0" in got and "-- database dbname='appdb'" in got and "-- globals" in got, got


# ---------------------------------------------------------------- Grafana

# Корни поиска на хосте (GRAFANA_HOST_DBS, GRAFANA_ROOTS) - константы helper'а, тест направляет их
# во временный каталог: настоящие /var/lib/grafana и /data машины, где идет тест, не смотрятся.
# kubectl - заглушка: Deployment monitoring/grafana с подом на этой ноде (KNODE), в поде контейнер
# Grafana с PVC на /var/lib/grafana и чужой контейнер с hostPath на тот же путь (не берется).
GRAFANA = STUB_BIN + r'''
GRAFANA_HOST_DBS=("$T/host/grafana.db" "$T/host/data/grafana.db")
GRAFANA_ROOTS=("$T/roots")
export KNODE="$(uname -n | tr '[:upper:]' '[:lower:]')" KIMG="grafana/grafana:11.3.0" KPODS=1 KSUB= KPV="$T/pv/pvc-123_monitoring_storage"
mk() { python3 -c 'import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute("create table dashboard(title text)"); c.execute("insert into dashboard values(?)",(sys.argv[2],)); c.commit()' "$1" "$2"; }
show() { gzip -dc "$1" > "$T/out.db" && python3 -c 'import sqlite3,sys; print("TITLE=" + sqlite3.connect(sys.argv[1]).execute("select title from dashboard").fetchone()[0])' "$T/out.db"; }
mkdir -p "$T/host" "$T/v1" "$T/v2/data" "$T/roots/a" "$T/roots/b" "$T/pv/pvc-123_monitoring_storage" "$T/decoy"
mk "$T/v1/grafana.db" one; mk "$T/v2/data/grafana.db" two; mk "$T/roots/a/grafana.db" ra; mk "$T/roots/b/grafana.db" rb
mk "$T/pv/pvc-123_monitoring_storage/grafana.db" kube; mk "$T/decoy/grafana.db" decoy
cat > "$T/bin/docker" <<'EOF'
#!/bin/sh
[ "$1" = inspect ] || exit 1
for a; do last=$a; done
case "$last" in graf-a) echo "$T/v1"; echo "$T/missing" ;; graf-b) echo "$T/v2" ;; graf-c) echo "$T/v3" ;; graf-d) echo "$T/v4" ;; ext) echo "$T/roots" ;; *) exit 1 ;; esac
EOF
cat > "$T/bin/kubectl" <<'EOF'
#!/bin/sh
case "$*" in
  *matchLabels*) printf '{"app":"grafana"}' ;;
  *nodeName*) [ "$KPODS" = 1 ] && printf 'grafana-6d9f-abcde\t%s\n' "$KNODE" ;;
  *volumeMounts*) printf '%s\tstorage|/var/lib/grafana|%s config|/etc/grafana|\n' "$KIMG" "$KSUB"
                  printf 'busybox:1.36\textra|/var/lib/grafana|\n' ;;
  *".spec.volumes"*) printf 'storage\t\tstorage-claim\nextra\t%s\t\nconfig\t\t\n' "$T/decoy" ;;
  *"get pvc"*) printf 'pvc-123' ;;
  *"get pv "*) printf '%s' "$KPV" ;;
  *"get node"*) printf '198.51.100.7 ' ;;
esac
exit 0
EOF
chmod +x "$T/bin/"*
kube_ctl() { echo "$T/bin/kubectl"; }
'''


def _need_python3():
    if not shutil.which("python3"):
        pytest.skip("нет python3 с sqlite3")


def test_grafana_db_belongs_to_its_target(tmp_path):
    _need_python3()
    got = _run(tmp_path, GRAFANA + r'''
echo "A=$(grafana_db_path graf-a)"
echo "B=$(grafana_db_path graf-b)"
echo "K=$(grafana_db_path k8s.monitoring.deploy.grafana)"
grafana_db_path ""; echo "HOST_RC=$?"
grafana_db_path ext; echo "EXT_RC=$?"
grafana_db_path gone; echo "GONE_RC=$?"
rm -r "$T/roots/b"; echo "HOST=$(grafana_db_path "")"
mk "$T/host/grafana.db" host; echo "HOST2=$(grafana_db_path "")"
''')
    t = re.search(r"^A=(.*)/v1/grafana\.db$", got, re.M)
    assert t, got
    root = t.group(1)
    assert f"B={root}/v2/data/grafana.db" in got, got
    # из пода - том контейнера Grafana на /var/lib/grafana (PVC), не hostPath чужого контейнера
    assert f"K={root}/pv/pvc-123_monitoring_storage/grafana.db" in got and "decoy" not in got, got
    assert "several grafana.db on this node (" in got and "enable the dump for each Grafana container or workload" in got
    assert "HOST_RC=1" in got, got
    # каталог томов, где grafana.db глубже data/, - не его база; внешняя БД - честная причина
    assert "no grafana.db in the volumes of the container ext (Grafana with an external database?)" in got
    assert "docker does not know the container gone" in got and "GONE_RC=1" in got and "EXT_RC=1" in got
    assert f"HOST={root}/roots/a/grafana.db" in got, got
    # корни хоста подменены: первым идет "/var/lib/grafana" теста, а не настоящий
    assert f"HOST2={root}/host/grafana.db" in got, got


def test_grafana_pod_reasons_are_their_own(tmp_path):
    """Под на другой ноде, нет пода, под без контейнера Grafana (loki): у каждого своя причина, без
    склейки с "no grafana.db in the persistent volumes". Том без grafana.db - та причина."""
    _need_python3()
    got = _run(tmp_path, GRAFANA + r'''
t=k8s.monitoring.deploy.grafana
KNODE=node-b grafana_db_path $t; echo "AWAY_RC=$?"
KPODS=0 grafana_db_path $t; echo "NOPOD_RC=$?"
KIMG=grafana/loki:3.2 grafana_db_path $t; echo "LOKI_RC=$?"
mkdir -p "$T/empty-pv"; KPV="$T/empty-pv" grafana_db_path $t; echo "EMPTY_RC=$?"
grafana_image_ok docker.io/bitnami/grafana:11@sha256:0123 && echo IMG_BITNAMI=yes
grafana_image_ok grafana/grafana-oss:10.4 && echo IMG_OSS=yes
grafana_image_ok grafana/alloy:1.4 || echo IMG_ALLOY=no
grafana_image_ok grafana/promtail:3 || echo IMG_PROMTAIL=no
''')
    lines = got.splitlines()
    away = [x for x in lines if x.startswith("pod not found for k8s.monitoring.deploy.grafana on this node:")]
    assert away == ["pod not found for k8s.monitoring.deploy.grafana on this node: its pods run on node-b, "
                    "enable the dump there"], got
    assert ("pod not found for k8s.monitoring.deploy.grafana: no running pod of deployment grafana in "
            "namespace monitoring") in lines, got
    assert any(x.startswith("no Grafana container in the pod of k8s.monitoring.deploy.grafana "
                            "(monitoring/grafana-6d9f-abcde)") for x in lines), got
    assert lines.count("no grafana.db in the persistent volumes of k8s.monitoring.deploy.grafana on this node "
                       "(Grafana with an external database or an emptyDir volume)") == 1, got
    for rc in ("AWAY_RC=1", "NOPOD_RC=1", "LOKI_RC=1", "EMPTY_RC=1"):
        assert rc in lines, got
    for ok in ("IMG_BITNAMI=yes", "IMG_OSS=yes", "IMG_ALLOY=no", "IMG_PROMTAIL=no"):
        assert ok in lines, got


@pytest.mark.skipif(sys.platform != "linux", reason="нужны настоящие символьные ссылки")
def test_grafana_db_refuses_symlinks(tmp_path):
    """Том контейнера - его содержимое: ссылка data -> наружу и ссылка вместо -wal/-journal не
    ведут root за пределы тома."""
    _need_python3()
    got = _run(tmp_path, GRAFANA + r'''
mkdir -p "$T/v3" "$T/outside"; mk "$T/outside/grafana.db" outside; ln -s "$T/outside" "$T/v3/data"
echo "ESCAPE=$(grafana_db_path graf-c)"
rm "$T/v3/data"; mk "$T/v3/grafana.db" three; ln -s /etc/hostname "$T/v3/grafana.db-wal"
grafana_db_path graf-c; echo "WAL_RC=$?"
rm "$T/v3/grafana.db-wal"; ln -s /etc/hostname "$T/v3/grafana.db-journal"
grafana_db_path graf-c; echo "JOURNAL_RC=$?"
rm "$T/v3/grafana.db-journal"; echo "OK=$(grafana_db_path graf-c)"
''')
    lines = got.splitlines()
    assert "ESCAPE=" in lines and "no grafana.db in the volumes of the container graf-c" in got, got
    assert any(x.startswith("a symlink next to grafana.db (") and x.endswith("grafana.db-wal): the database is not dumped")
               for x in lines), got
    assert any(x.endswith("grafana.db-journal): the database is not dumped") for x in lines), got
    assert "WAL_RC=1" in lines and "JOURNAL_RC=1" in lines, got
    assert any(x.startswith("OK=") and x.endswith("/v3/grafana.db") for x in lines), got


@pytest.mark.skipif(sys.platform != "linux", reason="нужны настоящие символьные ссылки")
def test_grafana_subpath_symlink_out_of_the_volume(tmp_path):
    """Другой под на том же PVC подменяет каталог subPath ссылкой наружу: граница - корень тома, а
    subPath обязан быть именно каталогом в нем; иначе root искал бы grafana.db где угодно на хосте."""
    _need_python3()
    got = _run(tmp_path, GRAFANA + r'''
t=k8s.monitoring.deploy.grafana
mkdir -p "$T/pvroot/grafana-data" "$T/outside"; mk "$T/pvroot/grafana-data/grafana.db" sub; mk "$T/outside/grafana.db" outside
echo "SUB=$(KPV="$T/pvroot" KSUB=grafana-data grafana_db_path $t)"
mkdir -p "$T/pvroot2"; ln -s "$T/outside" "$T/pvroot2/grafana-data"
KPV="$T/pvroot2" KSUB=grafana-data grafana_db_path $t; echo "ESC_RC=$?"
KPV="$T/pvroot" KSUB=../outside grafana_db_path $t; echo "DOTS_RC=$?"
''')
    lines = got.splitlines()
    assert any(x.startswith("SUB=") and x.endswith("/pvroot/grafana-data/grafana.db") for x in lines), got
    assert "ESC_RC=1" in lines and "DOTS_RC=1" in lines, got
    assert any(x.startswith("the subPath of the Grafana volume leads out of it (")
               and x.endswith("/pvroot2/grafana-data): the database is not dumped") for x in lines), got
    assert "/outside/grafana.db" not in got, got


@pytest.mark.skipif(sys.platform != "linux", reason="нужны настоящие символьные ссылки")
def test_grafana_host_symlink_only_to_a_root_file(tmp_path):
    """Нативная Grafana на хосте может держать grafana.db ссылкой (в 0.60 такая база находилась):
    берется, если ссылка ведет на обычный файл root. В томе контейнера ссылка не берется никогда."""
    _need_python3()
    got = _run(tmp_path, GRAFANA + r'''
rm -r "$T/roots/b"
mkdir -p "$T/real"; mk "$T/real/grafana.db" real; ln -s "$T/real/grafana.db" "$T/host/grafana.db"
echo "HOST=$(grafana_db_path "")"
mkdir -p "$T/v4"; mk "$T/v4/real.db" vol; ln -s "$T/v4/real.db" "$T/v4/grafana.db"
grafana_db_path graf-d; echo "VOL_RC=$?"
''')
    lines = got.splitlines()
    if os.geteuid() == 0:
        assert any(x.startswith("HOST=") and x.endswith("/real/grafana.db") for x in lines), got
    else:
        # файл не root: ссылку не берем, остается единственная база из корней поиска
        assert any(x.startswith("HOST=") and x.endswith("/roots/a/grafana.db") for x in lines), got
    assert "VOL_RC=1" in lines and "no grafana.db in the volumes of the container graf-d" in got, got


@pytest.mark.skipif(sys.platform != "linux" or not hasattr(os, "geteuid") or os.geteuid() != 0,
                    reason="каталог CSI-тома должен принадлежать root")
def test_grafana_csi_volume_by_exact_pv_name(tmp_path):
    _need_python3()
    got = _run(tmp_path, GRAFANA + r'''
GRAFANA_ROOTS=("$T/csi")
mkdir -p "$T/csi/pvc-123_monitoring_storage" "$T/csi/pvc-1234_other_storage"
chmod 0755 "$T/csi/pvc-123_monitoring_storage" "$T/csi/pvc-1234_other_storage"
mk "$T/csi/pvc-123_monitoring_storage/grafana.db" csi; mk "$T/csi/pvc-1234_other_storage/grafana.db" other
echo "CSI=$(KPV= grafana_db_path k8s.monitoring.deploy.grafana)"
chmod 0777 "$T/csi/pvc-123_monitoring_storage"
KPV= grafana_db_path k8s.monitoring.deploy.grafana; echo "OPEN_RC=$?"
''')
    assert re.search(r"^CSI=.*/csi/pvc-123_monitoring_storage/grafana\.db$", got, re.M), got
    assert "OPEN_RC=1" in got, got


def test_grafana_dumps_each_instance_on_its_own(tmp_path):
    """Два контейнера Grafana и Grafana в поде: у каждого свой слот и своя база. База ищется на
    каждом запуске, пропавшая база - ошибка дампа, а не копия пути, найденного при настройке."""
    _need_python3()
    got = _run(tmp_path, GRAFANA + r'''
cmd_dump_setup grafana graf-b; echo "RC_B=$?"
cmd_dump_setup grafana k8s.monitoring.deploy.grafana; echo "RC_K=$?"
K="$DUMPS_D/grafana@k8s.monitoring.deploy.grafana.sh"
echo "KUBE_ENTER=$(grep -cE 'kube_enter|KEX' "$K")"
echo "FROZEN_PATH=$(grep -c 'v2/data/grafana.db' "$DUMPS_D/grafana@graf-b.sh")"
echo "READONLY=$(grep -c -- '-readonly' "$K")"
echo "MODE_RO=$(grep -c 'mode=ro' "$K")"
bash "$DUMPS_D/grafana@graf-b.sh" >/dev/null; echo "DUMP_B=$?"
bash "$K" >/dev/null; echo "DUMP_K=$?"
for f in "$T"/backup/grafana/graf-b/grafana-*.db.gz; do show "$f"; done
for f in "$T"/backup/grafana/k8s.monitoring.deploy.grafana/grafana-*.db.gz; do show "$f"; done
mv "$T/v2/data/grafana.db" "$T/v2/moved.db"
bash "$DUMPS_D/grafana@graf-b.sh"; echo "GONE_RC=$?"
echo "GONE_WHY=$(cut -f2 "$DUMPS_D/grafana@graf-b.error")"
mv "$T/v2/moved.db" "$T/v2/data/grafana.db"
bash "$DUMPS_D/grafana@graf-b.sh" >/dev/null; echo "BACK_RC=$?"
if [ -e "$DUMPS_D/grafana@graf-b.error" ]; then echo ERR_LEFT=yes; else echo ERR_LEFT=no; fi
cmd_dump_setup grafana ""; echo "RC_HOST=$?"
''')
    lines = got.splitlines()
    assert "RC_B=0" in lines and "RC_K=0" in lines and "DUMP_B=0" in lines and "DUMP_K=0" in lines, got
    # в под за Grafana не входим: база читается с диска ноды
    assert "KUBE_ENTER=0" in lines, got
    # путь, найденный при настройке, в скрипт не зашит; источник открывается только на чтение
    assert "FROZEN_PATH=0" in lines and "READONLY=0" not in lines and "MODE_RO=0" not in lines, got
    assert got.index("TITLE=two") < got.index("TITLE=kube"), got
    assert "GONE_RC=1" in lines and "GONE_WHY=nodb" in lines, got
    assert "kervax-dump: grafana@graf-b dump failed: the Grafana database of this target was not found" in got, got
    assert "no grafana.db in the volumes of the container graf-b" in got, got
    assert "BACK_RC=0" in lines and "ERR_LEFT=no" in lines, got
    # без цели и с двумя базами на ноде - отказ с объяснением, а не первая попавшаяся
    assert "RC_HOST=2" in lines and "several grafana.db on this node" in got, got


# ---------------------------------------------------------------- свои бэкапы

def test_own_backup_recognition(tmp_path):
    got = _run(tmp_path, r'''
echo "V1=$(cb_engines "vault-snapshot.timer vault-snapshot.service" "" "vault-snapshot.timer vault-snapshot.service")"
echo "V2=$(cb_engines "nightly.timer" "docker exec vault vault operator raft snapshot save /backup/vault.snap")"
echo "V3=$(cb_engines "vaultwarden-backup.timer" "sqlite3 /data/db.sqlite3 .backup /backup/vw.sqlite3")"
echo "V4=$(cb_engines "raft.timer" "curl -H X-Vault-Token -o /b/s.snap https://127.0.0.1:8200/v1/sys/storage/raft/snapshot")"
grep -qiE "$CB_TOOL_RE" <<<"vault operator raft snapshot save /b/x.snap" && echo TOOL=yes
# "vault" в аргументах файлового бэкапа - не дамп Vault, files остается
E5="$(cb_engines "backup.sh restic backup /etc /opt/vault" "" "")"; echo "V5=$E5"
cb_files "backup.sh restic backup /etc /opt/vault" "" "$E5" && echo "F5=yes"
# имя vault-backup у таймера restic: по одному имени Vault не засчитывается
E6="$(cb_engines "vault-backup.timer vault-backup.service" "restic backup /opt/vault/data" "vault-backup.timer vault-backup.service")"
echo "V6=$E6"; cb_files "vault-backup.timer vault-backup.service" "restic backup /opt/vault/data" "$E6" && echo "F6=yes"
CB_CONTAINERS=(db app-db-1 myapp-db-1)
echo "C1=$(cb_containers '# kervax-backup-of: db, app-db-1')"
echo "C2=$(cb_containers 'cd /db; echo db; docker exec "$DB" pg_dump')"
mkdir -p "$T/srv/app/ops"; : > "$T/srv/app/ops/backup.sh"
echo "CWD=$(cb_cmd_cwd "cd $T/srv/app/ && ops/backup.sh >> /var/log/b.log 2>&1")"
echo "CWD2=$(cb_cmd_cwd "/usr/local/bin/backup.sh")"
echo "SCRIPT=$(cb_script_of "cd $T/srv/app && ops/backup.sh" "$T/srv/app")"
echo "UP=$(cb_script_of "cd $T/srv/app && ../app/ops/backup.sh" "$T/srv/app")"
echo "W=$(cb_workdirs "$T/srv/app" "cd $T/srv/app/ops; docker compose -f $T/srv/app/compose.yml exec -T db pg_dump; cd /nonexistent; cd /")"
echo "W0=$(cb_workdirs "" "pg_dump -h db")"
mkdir -p "$T/srv/old" "$T/srv/k8s"
echo "W2=$(cb_workdirs "" "rm -f $T/srv/old/compose.yml; kubectl apply -f $T/srv/k8s/app.yaml")"
echo "W3=$(cb_workdirs "" "COMPOSE_FILE=$T/srv/app/compose.yml docker-compose --file=$T/srv/k8s/c.yaml ps")"
''')
    lines = dict(x.split("=", 1) for x in got.splitlines() if "=" in x and x.split("=", 1)[0].isupper())
    assert "HashiCorp Vault" in json.loads(lines["V1"]) and "HashiCorp Vault" in json.loads(lines["V2"]), got
    assert "HashiCorp Vault" in json.loads(lines["V4"]), got
    assert json.loads(lines["V3"]) == ["SQLite"], got
    assert json.loads(lines["V5"]) == [] and lines.get("F5") == "yes", got
    assert json.loads(lines["V6"]) == [] and lines.get("F6") == "yes", got
    assert lines["TOOL"] == "yes"
    assert json.loads(lines["C1"]) == ["db", "app-db-1"], got
    assert json.loads(lines["C2"]) == [], got
    root = lines["CWD"].removesuffix("/srv/app")
    assert lines["CWD"].endswith("/srv/app") and lines["CWD2"] == "", got
    assert lines["SCRIPT"] == f"{root}/srv/app/ops/backup.sh" and lines["UP"] == "", got
    assert json.loads(lines["W"]) == [f"{root}/srv/app", f"{root}/srv/app/ops"], got
    assert json.loads(lines["W0"]) == [], got
    # -f у rm и kubectl apply - не файл compose
    assert json.loads(lines["W2"]) == [], got
    assert json.loads(lines["W3"]) == [f"{root}/srv/app", f"{root}/srv/k8s"], got


def test_scan_reports_where_a_job_runs():
    scan = SRC[SRC.index("cmd_custom_scan() {"):SRC.index("# ------- the nightly growth of the backup")]
    assert "-p WorkingDirectory" in scan and '"$wdir"' in scan
    assert '"$(cb_cmd_cwd "$cmd")"' in scan
    assert scan.count('script="$(cb_script_of "$cmd" "$(cb_cmd_cwd "$cmd")")"') == 2
    assert '\\"workdirs\\":$(cb_workdirs "$cwd"' in scan


def test_kube_grafana_dump_needs_new_helper():
    from app.api.servers import _kube_dump_block

    rep = {"setup_versions": {"backup-setup": "0.60"}, "extras": {"kube-dumps": {"ctl": "k0s"}}}
    assert "0.61" in _kube_dump_block(rep, "grafana")
    rep["setup_versions"]["backup-setup"] = "0.61"
    # Grafana в под не входит: exec не нужен, нужен kubectl у helper'а
    assert _kube_dump_block(rep, "grafana") == ""
    assert "нет доступа к кластеру" in _kube_dump_block(rep, "pg")
    rep["extras"]["kube-dumps"] = {}
    assert "нет доступа к кластеру" in _kube_dump_block(rep, "grafana")


def test_kube_grafana_button_only_for_grafana_images():
    """Кнопку дампа из пода даем только образу Grafana, а не grafana/loki, promtail, alloy."""
    from app.api.servers import _kube_grafana_block

    def rep(image):
        return {"kube": {"pods": [{"ns": "monitoring", "name": "grafana-6d9f8b7c5d-abcde", "phase": "Running",
                                   "owner": "ReplicaSet", "image": image}]}}

    target = "k8s.monitoring.deploy.grafana"
    for ok in ("grafana/grafana:11.3.0", "docker.io/grafana/grafana-oss:10.4.1", "grafana/grafana-enterprise:11",
               "bitnami/grafana:11@sha256:0123", "registry.example.com:5000/grafana/grafana:11"):
        assert _kube_grafana_block(rep(ok), target) == "", ok
    for bad in ("grafana/loki:3.2", "grafana/promtail:3", "grafana/alloy:1.4", "grafana/tempo:2.6",
                "example.com/grafana-agent:0.40"):
        assert "только с пода с образом Grafana" in _kube_grafana_block(rep(bad), target), bad
    assert _kube_grafana_block(rep("grafana/grafana:11"), "k8s.monitoring.deploy.other") != ""


def test_legacy_grafana_slot_is_not_given_to_the_first_of_several():
    """старый слот grafana без цели дампил первую найденную базу: при двух Grafana его нельзя
    засчитать первой, а при одной - можно, как раньше"""
    from app.api.servers import _backup_coverage
    from tests.test_custom_backups import _server

    dumps = [{"engine": "grafana", "container": "", "files": 2, "last_ts": 1, "enabled_ts": 1}]

    def kinds(names):
        s = _server([], report={"docker": {"present": True, "access": True, "containers": [
            {"name": n, "image": "grafana/grafana:11", "state": "running"} for n in names]},
            "db_engines": [], "backup": {"present": True, "manageable": True, "configured": True, "dumps": dumps}})
        return {a.instance: a.kind for a in _backup_coverage(s) if a.subject == "Grafana"}

    assert kinds(["graf-a"]) == {"graf-a": "db_ok"}
    assert kinds(["graf-a", "graf-b"]) == {"graf-a": "db", "graf-b": "db"}

    # стек grafana + loki + promtail: loki и promtail - не Grafana (своей grafana.db нет), слот
    # достается настоящей Grafana, даже когда она в списке не первая
    def stack(containers):
        s = _server([], report={"docker": {"present": True, "access": True, "containers": [
            {"name": n, "image": img, "state": "running"} for n, img in containers]},
            "db_engines": [], "backup": {"present": True, "manageable": True, "configured": True, "dumps": dumps}})
        return {a.instance: a.kind for a in _backup_coverage(s) if a.subject == "Grafana"}

    got = stack([("logs-loki", "grafana/loki:3.2"), ("logs-promtail", "grafana/promtail:3.2"),
                 ("mon-grafana", "grafana/grafana:11.3.0")])
    assert got == {"mon-grafana": "db_ok"}, got
    # две настоящие Grafana рядом с loki - слот никому
    got = stack([("logs-loki", "grafana/loki:3.2"), ("mon-a", "grafana/grafana:11"), ("mon-b", "grafana/grafana-oss:11")])
    assert "db_ok" not in got.values(), got
