"""Границы root-части helper'ов агента (аудит 24.10): спулы, docker-прокси, kube-setup, install.sh."""
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parents[2] / "agent"


def _src(name: str) -> str:
    s = (AGENT / name).read_text(encoding="utf-8")
    assert "\r" not in s
    return s


def test_spool_answers_are_root_only():
    # каталог ответов root (агент только читает), ответ через mktemp, без chmod по имени после mv
    for name, ver in (("timesync-setup.sh", "0.10"), ("diskusage-setup.sh", "0.10"), ("units-setup.sh", "0.13")):
        s = _src(name)
        assert f"KERVAX_SETUP_VERSION={ver}  # " in s
        assert '-m 0750 "$RES_DIR"' in s and '-m 0770 "$RES_DIR"' not in s
        assert 'mktemp "$RES_DIR/.res.XXXXXX"' in s and 'mv -fT "$t"' in s
        assert 'chmod 0644 "$RES_DIR/$id.res"' not in s and ".res.tmp" not in s
        # симлинк или не файл вместо запроса выбрасывается непрочитанным, читаются первые 4 КБ
        assert '[ -L "$req" ] || [ ! -f "$req" ]' in s and 'dd if="$req" iflag=nofollow,nonblock bs=4096 count=1' in s
        assert "-mmin +10 -delete" in s


def test_timesync_panel_url_only_from_agent_config():
    s = _src("timesync-setup.sh")
    assert 'grep -lxF "url=$panel" /etc/kervax-agent.conf /etc/kervax-agent-*.conf' in s
    assert "MAX_STEP=21600" in s and 'date -s "@$when"' in s
    # 0.4: шагами по 6 часов часы больше не отводятся - отметка последнего времени у root
    assert "FLOOR=/var/lib/kervax/tsync-floor" in s and '[ $((floor - when)) -gt $MAX_STEP ]' in s


def test_units_whole_journal_needs_fix_conf_and_is_masked():
    s = _src("units-setup.sh")
    assert "journal_all=yes" in s and "/etc/kervax/fix.conf" in s
    assert "(bearer|basic)" in s and "***@" in s
    assert "#journal_all=yes" in _src("diskusage-setup.sh")


def test_docker_proxy_on_a_unix_socket():
    pin = "wollomatic/socket-proxy:1.14.0@sha256:"
    for name in ("dockerproxy-setup.sh", "install.sh", "install-ru.sh"):
        s = _src(name)
        assert pin in s and "--network none" in s and "-proxysocketendpoint /run/kervax/docker.sock" in s
        assert "-listenip" not in s.split("setup_docker_proxy()")[-1] and "tcp://127.0.0.1:2375\\n" not in s
        assert "version|_ping|containers/json" in s and "|info|" not in s
    dp = _src("dockerproxy-setup.sh")
    assert "KERVAX_SETUP_VERSION=0.4  # " in dp and 'install -d -o root -g kervax -m 2770 "$SOCK_DIR"' in dp
    assert '--group-add "$KGID"' in dp and "switch_agents" in dp
    fe = (AGENT.parent / "frontend" / "src" / "DockerPage.tsx").read_text(encoding="utf-8")
    assert pin in fe and "tcp://127.0.0.1:2375" not in fe


def test_agent_private_tmp_and_child_home():
    # docker CLI агента с HOME=/tmp брал плагины из /tmp/.docker (аудит 20.11): свой /tmp у юнитов,
    # helper ставит его на старых нодах, а дети агента живут с HOME только root
    for name in ("install.sh", "install-ru.sh"):
        s = _src(name)
        for unit in ("kervax-agent.service", "kervax-agent@.service"):
            body = s.split(f"cat > /etc/systemd/system/{unit} <<'EOF'\n", 1)[1].split("\nEOF\n", 1)[0]
            assert "\nProtectHome=true\n" in body and "\nPrivateTmp=yes\n" in body, (name, unit)
    wd = _src("agent-watchdog.sh")
    assert "KERVAX_SETUP_VERSION=1.2  # " in wd and "[Service]\nPrivateTmp=yes\n" in wd
    assert '"$(cat "$MARK" 2>/dev/null)" = "$KERVAX_SETUP_VERSION"' in wd and 'prop "$1" PrivateTmp' in wd
    # у systemd 219 (CentOS 7) нет `show --value`: с ним скрипт падал, не записав маркер
    assert "--value" not in wd
    # причина без PrivateTmp - в отдельном файле не *.ver: маркер остается чистой версией для панели
    assert "NOTE=$VERDIR/agent-watchdog.private-tmp" in wd and 'echo "$KERVAX_SETUP_VERSION" > "$MARK"' in wd
    assert "TPLDROP=$TPLDIR/private-tmp.conf" in wd and '/proc/$pid/root/tmp' in wd
    main = _src("main.go")
    assert "HOME=/tmp" not in main.replace("Было HOME=/tmp", "")
    assert 'var childHome = "/nonexistent-kervax"' in main and '"DOCKER_CONFIG="+childHome' in main


def test_kube_patch_only_under_admission_policy():
    s = _src("kube-setup.sh")
    assert "KERVAX_SETUP_VERSION=0.17  # " in s and "kind: ValidatingAdmissionPolicy" in s
    assert 'WORKLOAD_VERBS="get, list, watch"' in s and 'WORKLOAD_VERBS="get, list, watch, patch"' in s
    assert "object.spec.template.spec == oldObject.spec.template.spec" in s
    # 0.17: the rest of the workload is held too - an owner that does not exist (the garbage
    # collector deletes the workload), PVC retention Delete with replicas 0 (the data goes)
    for held in ("object.metadata.?ownerReferences == oldObject.metadata.?ownerReferences",
                 "object.metadata.?finalizers == oldObject.metadata.?finalizers",
                 "object.spec.?replicas == oldObject.spec.?replicas",
                 "object.spec.?persistentVolumeClaimRetentionPolicy == oldObject.spec.?persistentVolumeClaimRetentionPolicy",
                 "object.spec.?volumeClaimTemplates == oldObject.spec.?volumeClaimTemplates"):
        assert held in s, held
    # the annotation the policy lets through is the one the agent sets
    key = re.search(r'"annotations":\{"([^"]+)":%q\}', _src("main.go")).group(1)
    assert f'"{key}"' in s.split("name: rs", 1)[1].split("- name: na", 1)[0], key
    assert re.search(r"resources: \[replicasets\]\n\s+verbs: \[get, list, watch\]", s)
    assert '-H "Authorization: Bearer $TOKEN"' not in s and "curl -sS -K -" in s


def test_install_ca_file_and_token_env():
    for name in ("install.sh", "install-ru.sh"):
        s = _src(name)
        assert "/tmp/kervax-ca-check.err" not in s and 'CA_ERR=$(mktemp)' in s
        assert '[ -L "$CA_FILE" ]' in s and 'cp "$CA_TMP" "$CA_DST"' in s and "SUDO_UID" in s
        assert "unset KERVAX_TOKEN" in s


def test_kubeexpiry_and_dbstat_secrets():
    ke = _src("kubeexpiry-setup.sh")
    assert '"-H", "@-"' in ke and '"PRIVATE-TOKEN: " + token,' not in ke and "kubeexpiry-hosts.json" in ke
    assert "/tmp/kv-kube-rows" not in ke
    db = _src("dbstat-setup.sh")
    assert "/tmp/kv-dbs" not in db and "'''?'''" in db


# --- 12.2026: условия helper'ов с url из конфига агента, чтение спула, маскировка журнала ---

@pytest.mark.skipif(shutil.which("sh") is None or shutil.which("sed") is None, reason="нет sh/sed")
@pytest.mark.parametrize("name,ask", [("gre-setup.sh", "gre-wanted"), ("relay-setup.sh", "relay-wanted"),
                                      ("mirror-setup.sh", "mirror-wanted")])
def test_condition_never_turns_the_agent_url_into_curl_options(tmp_path, name, ask):
    """The installer and the playbook run the condition as root, the agent config is the agent's
    file: url=-o /etc/cron.d/x http://... in it made root's curl write a file of the agent's choice."""
    when = re.search(r'^KERVAX_SETUP_WHEN="([^"]+)"', _src(name), re.M).group(1)
    assert not set(when) & set("{}'\\\"") and "--url $(sed -n -e /^url=https*:[/][/]/!d" in when
    conf, log = tmp_path / "agent.conf", tmp_path / "curl.log"
    when = when.replace("/etc/kervax-agent.conf", conf.as_posix())
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "curl").write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$LOG"; cat > /dev/null; echo yes\n', newline="\n")
    (bin_ / "curl").chmod(0o755)
    env = dict(os.environ, PATH=f"{bin_}{os.pathsep}{os.environ['PATH']}", LOG=log.as_posix())

    def argv(text):
        conf.write_text(text)
        r = subprocess.run(["sh", "-c", 'eval "$1"', "sh", when], env=env, capture_output=True, text=True,
                           timeout=30, cwd=tmp_path)
        return r.returncode, log.read_text().splitlines()

    rc, args = argv("url=https://panel.example\ntoken=t\n")
    assert rc == 0 and args[-2:] == ["--url", f"https://panel.example/api/agent/{ask}"], args
    for bad in ("url=-o /tmp/x http://evil.example\n", "url=https://evil.example -o /tmp/x\n",
                "url=file:///etc/shadow\n", "url=https://a.example\tb\n"):
        rc, args = argv(bad + "token=t\n")
        assert "-o" not in args and args[-2:] == ["--url", f"/api/agent/{ask}"], (bad, args)
    # the first url= that passes, not a second one after it
    rc, args = argv("url=https://panel.example\nurl=https://other.example\ntoken=t\n")
    assert args[-1] == f"https://panel.example/api/agent/{ask}", args


@pytest.mark.skipif(shutil.which("bash") is None or shutil.which("dd") is None or shutil.which("timeout") is None
                    or not hasattr(os, "mkfifo"), reason="нет bash/coreutils")
def test_spool_requests_are_read_without_following_a_swap(tmp_path):
    """[ -L ] / [ -f ] and the read were two steps: a symlink or a FIFO swapped in between made root
    read another file or wait on the FIFO for good, and every request after it waited too."""
    for name in ("units-setup.sh", "diskusage-setup.sh", "timesync-setup.sh", "autoban-setup.sh", "mirror-setup.sh"):
        s = _src(name)
        reads = re.findall(r'done < <\((.*"\$req".*)\)$', s, re.M)
        assert len(reads) == 1 and reads[0].startswith('timeout 5 dd if="$req" iflag=nofollow,nonblock bs='), (name, reads)
        cmd = reads[0]
        target = tmp_path / "secret"
        target.write_text("op=journal\n")
        link, fifo = tmp_path / f"{name}.link", tmp_path / f"{name}.fifo"
        link.symlink_to(target)
        os.mkfifo(fifo)
        for req, want in ((target, "op=journal\n"), (link, ""), (fifo, "")):
            t = time.monotonic()
            r = subprocess.run(["bash", "-c", f'req=$1; {cmd}', "bash", req.as_posix()], capture_output=True,
                               text=True, timeout=30)
            assert r.stdout == want and time.monotonic() - t < 4, (name, req.name, r.stdout)


def _mask(text: str) -> str:
    body = _src("units-setup.sh")
    start = body.index('  head -c 300000 "$tmp" | sed -E \\\n')
    cmd = body[start:body.index("| gzip -c", start)].replace('head -c 300000 "$tmp" |', "")
    r = subprocess.run(["bash", "-c", cmd], input=text, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout


@pytest.mark.skipif(shutil.which("bash") is None or shutil.which("sed") is None, reason="нет bash/sed")
def test_journal_hides_json_and_flag_secrets():
    cases = {
        'app[1]: login {"user": "bob", "password": "fake pass 1"}': 'app[1]: login {"user": "bob", "password": "***"}',
        'app[1]: {"db_password":"fake\\"pw","x":1}': 'app[1]: {"db_password":"***","x":1}',
        'app[1]: cfg {"api_key": 12345, "token":"tok-1"}': 'app[1]: cfg {"api_key": ***, "token":"***"}',
        'app[1]: msg={\\"token\\":\\"tok-2\\"}': 'app[1]: msg={\\"token\\":\\"***\\"}',
        'systemd[1]: Started x - sh -c "echo \\"{\\\\\\"password\\\\\\": \\\\\\"fake pw 6\\\\\\"}\\""':
            'systemd[1]: Started x - sh -c "echo \\"{\\\\\\"password\\\\\\": \\\\\\"***\\\\\\"}\\""',
        "app[1]: token='fake tok 7' user=bob": "app[1]: token='***' user=bob",
        "cron[2]: run /bin/tool --password fake-pw --x 1": "cron[2]: run /bin/tool --password *** --x 1",
        "cron[2]: run tool --db-token tok-3 -v": "cron[2]: run tool --db-token *** -v",
        'cron[2]: run tool --password "fake pw" --y': "cron[2]: run tool --password *** --y",
        "cron[2]: tool --token=tok-4 PGPASSWORD=pw5": "cron[2]: tool --token=*** PGPASSWORD=***",
        "sshd[3]: Accepted password for bob from 192.0.2.1": "sshd[3]: Accepted password for bob from 192.0.2.1",
        "app[4]: refresh of the access-token failed": "app[4]: refresh of the access-token failed",
        "app[4]: GET https://u:fake-pw@host.example/ Authorization: Bearer abcdefgh123":
            "app[4]: GET https://u:***@host.example/ Authorization: Bearer ***",
    }
    got = _mask("".join(k + "\n" for k in cases)).splitlines()
    assert got == list(cases.values())



@pytest.mark.skipif(shutil.which("bash") is None, reason="no bash")
def test_watchdog_hands_old_agent_configs_to_root(tmp_path):
    """install.sh makes the agent config root:kervax 0640 only on a new install: agent-watchdog 1.2
    (every node, every run) does it for the configs left the agent's own, and leaves the rest."""
    wd = _src("agent-watchdog.sh")
    block = re.search(r'\nif \[ "\$\(id -gn kervax 2>/dev/null\)" = kervax \]; then\n.*?\nfi\n', wd, re.S).group(0)
    assert wd.index(block) < wd.index('if [ "$(cat "$MARK" 2>/dev/null)" = "$KERVAX_SETUP_VERSION" ]')
    etc, bin_dir, log = tmp_path / "etc", tmp_path / "bin", tmp_path / "calls"
    etc.mkdir()
    bin_dir.mkdir()
    owners = {"kervax-agent.conf": "kervax", "kervax-agent-p2.conf": "kervax", "kervax-agent-p3.conf": "root"}
    for name in owners:
        (etc / name).write_text("url=https://panel.example\n")
    (etc / "kervax-agent-p4.conf").symlink_to(etc / "kervax-agent.conf")
    stubs = {"id": '[ "$*" = "-gn kervax" ] && echo "${GRP:-kervax}"',
             "stat": 'case "$3" in ' + " ".join(f'*/{n}) echo {o} ;;' for n, o in owners.items()) + ' *) echo kervax ;; esac',
             "chmod": f'echo "chmod $*" >> {log.as_posix()}', "chown": f'echo "chown $*" >> {log.as_posix()}'}
    for name, body in stubs.items():
        (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n")
        (bin_dir / name).chmod(0o755)
    script = block.replace("/etc/kervax-agent", (etc / "kervax-agent").as_posix())
    env = dict(os.environ, PATH=f"{bin_dir.as_posix()}{os.pathsep}{os.environ['PATH']}")
    r = subprocess.run(["bash", "-euo", "pipefail", "-c", script], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    e = etc.as_posix()
    assert log.read_text().splitlines() == [
        f"chmod 0640 {e}/kervax-agent.conf", f"chown root:kervax {e}/kervax-agent.conf",
        f"chmod 0640 {e}/kervax-agent-p2.conf", f"chown root:kervax {e}/kervax-agent-p2.conf"]
    # no group of its own (nogroup): the config stays the agent's
    log.unlink()
    r = subprocess.run(["bash", "-euo", "pipefail", "-c", script], env=dict(env, GRP="nogroup"),
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and not log.exists()


def test_the_version_marker_is_the_last_thing_an_installation_writes():
    """Written first, it made an interrupted installation look finished: nothing installed the rest later."""
    seen = 0
    for path in sorted(AGENT.glob("*-setup.sh")):
        text = path.read_text(encoding="utf-8")
        marks = list(re.finditer(rf'^.*"\$KERVAX_SETUP_VERSION" > \S*versions/{path.stem}\.ver"?$', text, re.M))
        if not marks:
            continue  # its own way: dockerproxy-setup, docker-origin-setup
        seen += 1
        assert len(marks) == 1, path.name
        assert not re.search(r"<<|\bmv -f|\binstall -", text[marks[0].end():]), path.name
    assert seen > 20
