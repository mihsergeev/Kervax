"""Root-helper'ы, третий круг (12.2026): lock-файлы, пути контейнера в webfiles, отложенные находки ревью.

Куски скриптов гоняются в bash по-настоящему, все пути подменены на каталог теста, данные
синтетические. Ничего не запускается от root и не трогает систему."""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parents[2] / "agent"
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or not BASH or "system32" in BASH.lower(), reason="нужны Linux, bash и GNU coreutils")
PID = "4242"


def _src(name):
    return (AGENT / name).read_text(encoding="utf-8")


def _heredoc(src, tag):
    m = re.search(r"<<'%s'\n(.*?)\n%s\n" % (tag, tag), src, re.S)
    return m.group(1) if m else ""


def _defs(text, *names):
    out = []
    for name in names:
        m = re.search(r"^%s\(\) \{.*?^\}$" % re.escape(name), text, re.S | re.M)
        if m:
            out.append(m.group(0))
    return "\n".join(out)


def _bash(code, env=None, timeout=60):
    return subprocess.run([BASH, "-c", code], capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, **(env or {})}, stdin=subprocess.DEVNULL)


# ---- lock-файлы fpm, autoban, mirror: root only, 0600 ----

def _lock_lines(name):
    """Строки helper-а, которые открывают lock на fd 9."""
    body = _heredoc(_src(name), "HELPER_EOF")
    return body, [x for x in body.splitlines() if re.search(r"\bexec 9> ?\S", x) and not x.lstrip().startswith("#")]


@pytest.mark.parametrize("name,lock", [("fpm-setup.sh", "/run/kervax-fpm.lock"),
                                       ("autoban-setup.sh", '"$LOCK"'),
                                       ("mirror-setup.sh", '"$LOCK"')])
def test_lock_file_of_fpm_autoban_and_mirror_is_root_only(tmp_path, name, lock):
    # lock 0644: любой пользователь узла открывал его на чтение, держал flock, и прогоны вставали
    body, lines = _lock_lines(name)
    assert "/var/lock/" not in body
    assert len(lines) == 1, lines                    # одно место открытия, и оно же ставит права
    line = lines[0].strip()
    if line.startswith("lock_fd() {"):               # mirror: функция, ее зовут все команды
        line = line[len("lock_fd() {"):].rstrip("}").strip().rstrip(";")
        assert line.startswith("local um; ")
        line = line[len("local um; "):]
        assert body.count("\n  lock_fd\n") == 5 and "exec 9> \"$LOCK\"" not in body.replace(lines[0], "")
    assert line in (f'um=$(umask); umask 077; exec 9>{lock}; umask "$um"; chmod 0600 {lock}',
                    f'um=$(umask); umask 077; exec 9> {lock}; umask "$um"; chmod 0600 {lock}'), line
    # и по-настоящему: файл после этой строки 0600, даже если был 0644; umask прогона прежний
    # (ревью: после lock ставился жесткий 022 вместо того, что был)
    lf = tmp_path / "x.lock"
    lf.write_text("")
    lf.chmod(0o644)
    r = _bash(f'LOCK="{lf}"\numask 027\n' + line.replace("/run/kervax-fpm.lock", str(lf))
              + f'\nstat -c %a "{lf}"; umask; [ -e /proc/self/fd/9 ] || [ -e /dev/fd/9 ] && echo fd9\n')
    assert r.stdout.split() == ["600", "0027", "fd9"], r.stdout + r.stderr


def test_mirror_setup_takes_its_lock_root_only_and_keeps_its_umask(tmp_path):
    src = _src("mirror-setup.sh")
    line = next(x for x in src.split("<<'VERIFY_EOF'", 1)[0].splitlines() if "/run/kervax-mirror.lock" in x
                and "exec 9>" in x)
    lf = tmp_path / "m.lock"
    lf.write_text("")
    lf.chmod(0o644)
    r = _bash("umask 027\n" + line.replace("/run/kervax-mirror.lock", str(lf)) + f'\nstat -c %a "{lf}"; umask\n')
    assert r.stdout.split() == ["600", "0027"], r.stdout + r.stderr


# ---- webfiles: корень контейнера разрешается внутри его корня ----

_WF_FNS = ("in_root", "sys_dir", "pin_dir", "unpin", "scan_path", "nolink", "wp_versions", "listing")


def _wf(tmp, after):
    """функции webfiles, /proc - каталог теста (кроме своих fd: $FDS), затем код after"""
    body = _heredoc(_src("webfiles-setup.sh"), "HELPER_EOF")
    code = _defs(body, *_WF_FNS).replace("/proc/", f"{tmp}/proc/")
    return _bash(f"set -u\nTAB=$'\\t' MAXFILES=200000 FDS=/proc/$$/fd PINS='' PIN=''\nhost_ns='mnt:[host]'\n"
                 f"{code}\n{after}\n")


def _scan(tmp, pid, path):
    out = tmp / "scan.out"
    r = _wf(tmp, f"scan_path {pid} {path} > {out}\n"
                 f'printf "SP=%s\\nSD=%s\\nSF=%s\\n" "${{SP-}}" "${{SD-}}" "${{SF-}}" >> {out}')
    assert r.returncode == 0, r.stderr
    return out.read_text().splitlines()


def _ct_root(tmp):
    root = tmp / "proc" / PID / "root"
    (tmp / "proc" / PID / "ns").mkdir(parents=True)
    (tmp / "proc" / PID / "ns" / "mnt").symlink_to("mnt:[ct]")
    (root / "var").mkdir(parents=True)
    return root


def test_webfiles_root_of_a_container_does_not_lead_to_a_directory_of_the_node(tmp_path):
    # 0.11: /proc/PID/root + путь, и ядро шло по абсолютному симлинку контейнера от корня узла:
    # /var/www -> каталог узла, и root листал код узла под именем контейнера
    node = tmp_path / "node"
    (node / "site").mkdir(parents=True)
    (node / "site" / "index.php").write_text("<?php // node only\n")
    root = _ct_root(tmp_path)
    (root / "var" / "www").symlink_to(node)
    lines = _scan(tmp_path, PID, "/var/www/site")
    listed = [x.split("=", 1)[-1] for x in lines if x.split("=", 1)[-1]]
    assert not any(os.path.realpath(x).startswith(str(node)) for x in listed), lines
    assert "SP=" in lines


def test_webfiles_root_of_a_container_follows_its_symlinks_inside_its_root(tmp_path):
    root = _ct_root(tmp_path)
    (root / "srv/www/site/public").mkdir(parents=True)
    (root / "srv/www/site/public/index.php").write_text("<?php\n")
    (root / "var" / "www").symlink_to("/srv/www")              # абсолютный - от корня контейнера
    lines = _scan(tmp_path, PID, "/var/www/site/public")
    assert f"SP={root}/srv/www/site" in lines and "SD=/var/www/site" in lines, lines
    # системный каталог контейнера, куда бы ни вел путь, не корень сайта
    (root / "var" / "www2").symlink_to("/")
    assert "SP=" in _scan(tmp_path, PID, "/var/www2")
    # петля симлинков - пути нет
    (root / "var" / "loop").symlink_to("/var/loop")
    assert "SP=" in _scan(tmp_path, PID, "/var/loop/site")


def test_in_root_is_the_same_in_cron_and_webfiles():
    copies = {n: _defs(_heredoc(_src(n), "HELPER_EOF"), "in_root") for n in ("cron-setup.sh", "webfiles-setup.sh")}
    assert copies["cron-setup.sh"] and copies["cron-setup.sh"] == copies["webfiles-setup.sh"]


def test_webfiles_reports_the_root_as_declared_and_lists_the_resolved_one():
    body = _heredoc(_src("webfiles-setup.sh"), "HELPER_EOF")
    assert 'scan_path "$pid" "$dir"\n  p=$SF shown=$SD\n' in body and 'inner=${SP#/proc/"$pid"/root}' in body
    assert '\\"path\\":\\"$(esc "$shown")\\"' in body and 'wp_at_root "$shown" "$dir"' in body
    assert "/proc/$pid/root$d" not in body


# ---- vpn: устройство вместо базы, рост базы во время копии, SIGTERM, чужой pid ----

def _vpn_py():
    src = _src("vpn-setup.sh")
    body = src.split("<<'PY'\n", 1)[1].split("\nPY\nthen", 1)[0]
    ns: dict = {}
    exec(compile(body.rstrip()[: -len("main()")], "vpn-setup", "exec"), ns)
    ns["HOST_NS"] = "mnt:[not-this-one]"                  # процесс теста - "контейнер"
    return ns


def _vpn_view(tmp):
    view = tmp / "view"
    view.mkdir()
    return view, {"name": "x-ui", "kind": "3x-ui", "pid": os.getpid(),
                  "mounts": [{"Destination": str(view), "Source": "/srv/kervax-test/unused"}]}


_NODES = [pytest.param("fifo", id="fifo"),
          pytest.param("chardev", id="chardev-1-3", marks=pytest.mark.skipif(
              os.geteuid() != 0, reason="mknod символьного устройства - только root"))]


@pytest.mark.parametrize("node", _NODES)
def test_vpn_device_or_fifo_in_place_of_a_file_is_never_opened_for_reading(tmp_path, monkeypatch, node):
    # ревью 0.3: последний компонент открывался O_RDONLY|O_NONBLOCK и проверялся уже по fd - open
    # драйвера устройства (mknod c 10 130, watchdog) успевал выполниться от root. Теперь O_PATH,
    # тип по fstat, и на чтение открывается только обычный файл
    h = _vpn_py()
    view, ct = _vpn_view(tmp_path)
    for name in ("x-ui.db", "clientsTable"):
        if node == "fifo":
            os.mkfifo(view / name)
        else:
            os.mknod(view / name, 0o600 | __import__("stat").S_IFCHR, os.makedev(1, 3))
    opened = []
    real = os.open

    def spy(path, flags, *a, **kw):
        opened.append((str(path), flags))
        return real(path, flags, *a, **kw)
    monkeypatch.setattr(os, "open", spy)
    h["dexec"] = lambda name, *a, timeout=15: "from-exec"
    assert h["cread"](ct, f"{view}/clientsTable") == "from-exec"
    assert h["ct_db"](ct, f"{view}/x-ui.db") == (None, None)
    mine = [(p, f) for p, f in opened if p in ("x-ui.db", "x-ui.db-wal", "clientsTable")]
    assert mine and all(f & os.O_PATH for p, f in mine), mine
    assert not [p for p, f in opened if p.startswith("/proc/self/fd/")], opened


def test_vpn_sqlite_copy_stops_at_its_cap_however_the_base_grows(tmp_path, monkeypatch):
    # ревью 0.3: размер проверялся один раз (fstat), copyfileobj читал до EOF: база маленькая на
    # проверке и растет разреженным ftruncate во время копии - root писал в /tmp (tmpfs) гигабайты.
    # Здесь fstat "видит" базу до роста, а копия читает выросшую
    import stat as st
    import tempfile
    h = _vpn_py()
    h["DB_CAP"] = 4096
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    view, ct = _vpn_view(tmp_path)
    with open(view / "x-ui.db", "wb") as f:
        f.truncate(1 << 20)
    real = os.fstat

    def small(fd):
        r = real(fd)
        if st.S_ISREG(r.st_mode) and r.st_size == 1 << 20:
            r = os.stat_result(r[:6] + (100,) + r[7:])
        return r
    monkeypatch.setattr(os, "fstat", small)
    copies = []
    orig_rm = h["rm_db"]
    h["rm_db"] = lambda d: (copies.append(sum(p.stat().st_size for p in Path(d).iterdir()) if d else 0), orig_rm(d))
    assert h["ct_db"](ct, f"{view}/x-ui.db") == (None, None)
    assert copies and max(copies) <= 4097, copies
    assert list(scratch.iterdir()) == []


def test_vpn_sigterm_while_the_base_is_copied_leaves_no_copy(tmp_path):
    # ревью 0.3: try/finally с rm_db был только у вызывающего, после возврата ct_db: SIGTERM
    # (timeout 100) во время копии оставлял kervax-vpn.*/db с пользователями VPN
    view = tmp_path / "view"
    view.mkdir()
    (view / "x-ui.db").write_bytes(b"SECRET-VPN-USER " * 4096)
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    code = r'''
import os, signal, sys, tempfile
tempfile.tempdir = sys.argv[2]
src = open(sys.argv[1], encoding="utf-8").read()
body = src.split("<<'PY'\n", 1)[1].split("\nPY\nthen", 1)[0]
h = {}
exec(compile(body.rstrip()[: -len("main()")], "vpn-setup", "exec"), h)
h["HOST_NS"] = "mnt:[not-this-one]"
class W:
    def __init__(s, f): s.f = f
    def __enter__(s): return s
    def __exit__(s, *a): s.f.close()
    def write(s, b):
        n = s.f.write(b); s.f.flush()
        os.kill(os.getpid(), signal.SIGTERM)          # timeout 100 - посреди копии
        return n
h["open"] = lambda p, m="r", *a, **k: W(open(p, m, *a, **k)) if "kervax-vpn." in str(p) else open(p, m, *a, **k)
ct = {"name": "x-ui", "kind": "3x-ui", "pid": os.getpid(), "cmd": [],
      "mounts": [{"Destination": sys.argv[3], "Source": "/srv/kervax-test/unused"}]}
h["containers"] = lambda: [ct]
ct_db = h["ct_db"]                                    # /etc/x-ui/x-ui.db "контейнера" - в каталоге теста
h["ct_db"] = lambda ct, path: ct_db(ct, sys.argv[3] + "/x-ui.db")
h["host_wg"] = h["host_openvpn"] = h["host_xui"] = h["tailscale"] = lambda: []
h["main"]()
'''
    r = subprocess.run([sys.executable, "-c", code, str(AGENT / "vpn-setup.sh"), str(scratch), str(view)],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 143, r.stderr[-2000:]
    assert list(scratch.rglob("*")) == []


def test_vpn_pid_of_another_container_opens_nothing(tmp_path):
    # ревью: pid контейнера мог достаться процессу со своим mnt ns - с известным id контейнера его
    # процесс должен быть в cgroup этого id
    h = _vpn_py()
    view, ct = _vpn_view(tmp_path)
    (view / "f").write_text("inside")
    h["dexec"] = lambda name, *a, timeout=15: "from-exec"
    assert h["cread"](ct, f"{view}/f") == "inside"
    ct["id"] = "0" * 64
    assert h["cread"](ct, f"{view}/f") == "from-exec"
    own = re.search(r"[0-9a-f]{64}", Path("/proc/self/cgroup").read_text())
    if own:                                                 # тест сам в контейнере: его id подходит
        ct["id"] = own.group(0)
        assert h["cread"](ct, f"{view}/f") == "inside"


def _node_wp(tmp):
    """WordPress узла: ядро и плагин с метками NODE"""
    wp = tmp / "nodewp"
    (wp / "wp-includes").mkdir(parents=True)
    (wp / "wp-includes/version.php").write_text("<?php\n$wp_version = '9.9.9-NODE';\n")
    (wp / "wp-content/plugins/akismet").mkdir(parents=True)
    (wp / "wp-content/plugins/akismet/akismet.php").write_text(
        "<?php\n/*\nPlugin Name: Node Plugin\nVersion: 7.7.7-NODE\n*/\n")
    return wp


def test_webfiles_wordpress_is_looked_for_in_the_root_only(tmp_path):
    # ревью 0.12: корень разрешен в контейнере, но wp_versions раскрывал "$p"/*/wp-includes,
    # $w/wp-content и plugins по путям: симлинк ВНУТРИ корня (/srv/www/blog -> /HOSTWP) ядро
    # проходило от корня узла, и в панель шли версии WordPress узла (akismet 7.7.7-NODE)
    wp = _node_wp(tmp_path)
    root = _ct_root(tmp_path)
    (root / "srv/www").mkdir(parents=True)
    (root / "srv/www/index.php").write_text("<?php // container site\n")
    (root / "srv/www/blog").symlink_to(wp)
    (root / "srv/site2/wp-includes").mkdir(parents=True)          # свой WordPress, wp-content - узла
    (root / "srv/site2/wp-includes/version.php").write_text("<?php\n$wp_version = '6.5.2';\n")
    (root / "srv/site2/index.php").write_text("<?php\n")
    (root / "srv/site2/wp-content").symlink_to(wp / "wp-content")
    r = _wf(tmp_path, f"scan_path {PID} /srv/www; wp_versions \"${{SF:-$SP}}\"; echo ---\n"
                      f"scan_path {PID} /srv/site2; wp_versions \"${{SF:-$SP}}\"")
    assert r.returncode == 0, r.stderr
    first, second = r.stdout.split("---\n")
    assert "NODE" not in r.stdout, r.stdout
    assert first == "" and second.startswith("core\t\t6.5.2\t"), r.stdout


def test_webfiles_root_swapped_after_the_check_is_still_the_one_checked(tmp_path):
    # ревью 0.12: in_root возвращал строку, а [ -d ], find, listing, wp_versions, hashes разрешали
    # путь заново: каталог пути, подмененный после scan_path симлинком наружу, давал листинг и
    # чтение файлов узла. Теперь корень открыт один раз (pin_dir), и все идут через его fd
    wp = _node_wp(tmp_path)
    (wp / "node-secret.php").write_text("<?php // NODE code\n")
    host = tmp_path / "hostp"
    host.mkdir()
    (host / "www").symlink_to(wp)
    root = _ct_root(tmp_path)
    (root / "srv/www").mkdir(parents=True)
    (root / "srv/www/index.php").write_text("<?php // container site\n")
    r = _wf(tmp_path, f"scan_path {PID} /srv/www\np=${{SF:-$SP}}\n"
                      f"mv {root}/srv {root}/srv.real && ln -s {host} {root}/srv\n"   # арендатор подменил путь
                      'listing "$p"; wp_versions "$p"; cat "$p"/*.php')
    assert r.returncode == 0, r.stderr
    assert "NODE" not in r.stdout and "node-secret" not in r.stdout, r.stdout
    assert r.stdout.startswith("index.php\t") and "container site" in r.stdout, r.stdout


def test_webfiles_pin_dir_takes_no_symlink_and_no_way_up(tmp_path):
    (tmp_path / "a/b/c").mkdir(parents=True)
    (tmp_path / "a/l").symlink_to("b")
    r = _wf(tmp_path, f"for x in b/c l/c b/../b nope; do\n"
                      f'  if pin_dir {tmp_path}/a "$x"; then echo "$x ok $(stat -c %i "$FDS/$PIN/.")"; else echo "$x no"; fi\n'
                      'done\necho "pins: $(echo $PINS | wc -w)"; unpin; echo "after: ${#PINS}"')
    assert r.returncode == 0, r.stderr
    ino = os.stat(tmp_path / "a/b/c").st_ino
    assert r.stdout.split("\n")[:6] == [f"b/c ok {ino}", "l/c no", "b/../b no", "nope no", "pins: 1", "after: 0"], r.stdout


def test_webfiles_upper_layer_and_git_users_go_by_the_opened_root():
    body = _heredoc(_src("webfiles-setup.sh"), "HELPER_EOF")
    assert 'pin_dir "$up" "$inner" && uf=$FDS/$PIN/.' in body and 'listing "$uf"' in body
    assert '[ -n "$upper" ] && lroot=$uf' in body and 'listing "$upper"' not in body
    # git от другого uid не получает открытые корни
    assert body.count("&& unpin &&") == 3


def test_webfiles_wordpress_of_the_node_follows_the_admins_symlinks_and_a_container_does_not(tmp_path):
    # ревью 92c44ce: nolink в wp_versions действовал и на корни узла (путь не через fd): раскладки
    # site/wp -> /var/www/wp-core и wp-content -> /mnt/... перестали давать версию WordPress.
    # На узле симлинки ставит администратор - по ним идем; в корне контейнера - нет
    core = tmp_path / "wpcore"
    (core / "wp-includes").mkdir(parents=True)
    (core / "wp-includes/version.php").write_text("<?php\n$wp_version = '6.5.2';\n")
    content = tmp_path / "mnt/content"
    (content / "plugins/akismet").mkdir(parents=True)
    (content / "plugins/akismet/akismet.php").write_text("<?php\n/*\nPlugin Name: Akismet\nVersion: 5.3\n*/\n")
    (core / "wp-content").symlink_to(content)
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.php").write_text("<?php\n")
    (site / "wp").symlink_to(core)
    root = _ct_root(tmp_path)                                  # та же раскладка в корне контейнера
    (root / "srv/www").mkdir(parents=True)
    (root / "srv/www/index.php").write_text("<?php\n")
    (root / "srv/www/wp").symlink_to(core)
    r = _wf(tmp_path, f'wp_versions {site}; echo ---\nscan_path {PID} /srv/www; wp_versions "${{SF:-$SP}}"')
    assert r.returncode == 0, r.stderr
    node, ct = r.stdout.split("---\n")
    assert node.splitlines() == ["core\t\t6.5.2\twp/\t", "plugin\takismet\t5.3\twp/wp-content/plugins/akismet/"], r.stdout
    assert ct == "", r.stdout
