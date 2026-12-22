"""Списки, которые растут вместе с сервером, helper'ы не передают аргументом команды.

Linux не дает одному аргументу или одной переменной окружения быть больше 128 КБ (MAX_ARG_STRLEN):
команда не запускается, а "2>/dev/null" рядом это скрывает. Функции настоящих helper'ов получают
данные заведомо больше предела."""
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parents[2] / "agent"
LIMIT = 128 * 1024
pytestmark = pytest.mark.skipif(sys.platform != "linux" or not shutil.which("bash"), reason="нужен Linux с bash")
AWKS = [a for a in ("mawk", "gawk") if shutil.which(a)]


def _src(name):
    return (AGENT / name).read_text(encoding="utf-8")


def _defs(src, *names):
    out = []
    for n in names:
        m = re.search(r"^%s\(\) \{.*?^\}\n" % n, src, re.S | re.M)
        assert m, n
        out.append(m.group(0))
    return "".join(out)


@pytest.fixture(params=AWKS or [None])
def bash(request, tmp_path):
    if request.param is None:
        pytest.skip("нет mawk и gawk")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/awk").symlink_to(shutil.which(request.param))

    def run(code):
        f = tmp_path / "run.sh"
        f.write_text(f"PATH={tmp_path}/bin:$PATH\n" + code, encoding="utf-8")
        r = subprocess.run(["bash", str(f)], capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        assert "Argument list too long" not in r.stderr, r.stderr
        return r.stdout
    return run


def _web():
    src = _src("webserver-setup.sh")
    return re.search(r"^UPFN='.*?^'\n", src, re.S | re.M).group(0) + _defs(src, "up_errlog", "ing_names", "up_names")


def test_web_names_of_a_big_cluster(bash, tmp_path):
    ing = "".join(f"team-{i}-service-back-80\tteam-{i}/service-back\tpublic-{i}\tapp-{i}.example.com www-{i}.example.com\n"
                  for i in range(2500))
    ips = "".join(f"project-{i}-backend-1 172.18.{i // 250}.{i % 250}\n" for i in range(5000))
    assert len(ing) > LIMIT and len(ips) > LIMIT
    (tmp_path / "ing").write_text(ing)
    (tmp_path / "ips").write_text(ips)
    out = bash(_web() + f'INGMAP=$(cat {tmp_path}/ing)\nIPMAP=$(cat {tmp_path}/ips)\n'
               + 'ing_names \'[{"u":"team-2499-service-back-80","k":"noep","n":2},{"u":"no-such-80","k":"noep","n":1}]\'; echo\n'
               + 'up_names \'[{"u":"172.18.19.249:8000","k":"refused","n":3},{"u":"10.0.0.1:80","k":"refused","n":1}]\'; echo\n')
    assert out.splitlines() == [
        '[{"u":"team-2499-service-back-80","k":"noep","s":"team-2499/service-back","i":"public-2499",'
        '"h":"app-2499.example.com www-2499.example.com","n":2},{"u":"no-such-80","k":"noep","n":1}]',
        '[{"c":"project-4999-backend-1","u":"172.18.19.249:8000","k":"refused","n":3},{"u":"10.0.0.1:80","k":"refused","n":1}]']


def test_web_error_log_of_a_server_with_thousands_of_domains(bash, tmp_path):
    names = [f"customer-site-{i}.example.com" for i in range(6000)]
    assert len(" ".join(names[:5000])) > LIMIT
    (tmp_path / "mine").write_text(" ".join(names[:5000]))
    (tmp_path / "all").write_text(" ".join(names))

    def line(site, port):
        return (f'2026/12/01 10:00:00 [error] 1#1: *1 connect() failed (111: Connection refused) while connecting to '
                f'upstream, client: 192.0.2.1, server: {site}, request: "GET / HTTP/1.1", '
                f'upstream: "http://127.0.0.1:{port}/", host: "{site}"\n')
    (tmp_path / "log").write_text(line(names[4999], 3001) + line(names[5999], 3002) + line("other.example.org", 3003))
    call = f'up_errlog "$(cat {tmp_path}/mine)" %d "$(cat {tmp_path}/all)" 60 1 < {tmp_path}/log; echo\n'
    not_first, first = bash(_web() + call % 0 + call % 1).split()
    assert "127.0.0.1:3001" in not_first and "3002" not in not_first and "3003" not in not_first
    assert "127.0.0.1:3001" in first and "3002" not in first and "3003" in first


def _proc(tmp_path):
    """/proc сервера с 20000 соединений: слушающие сокеты - среди них."""
    p = tmp_path / "proc/77"
    (p / "fd").mkdir(parents=True)
    (p / "net").mkdir()
    for i in range(20000):
        (p / "fd" / str(i + 3)).symlink_to(f"socket:[{10000000 + i}]")
    head = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
    row = "   0: 0100007F:18EB 00000000:0000 %s 00000000:00000000 00:00000000 00000000   999        0 %d 1\n"
    (p / "net/tcp").write_text(head + row % ("0A", 5) + row % ("0A", 10019999))
    (p / "net/tcp6").write_text(head)
    (p / "net/unix").write_text("Num       RefCount Protocol Flags    Type St Inode Path\n"
                                "0000: 00000002 00000000 00010000 0001 01 10019998 /run/redis/redis.sock\n")
    return tmp_path / "proc"


def test_sockets_of_a_server_with_many_connections(bash, tmp_path):
    proc = _proc(tmp_path)
    queues = _defs(_src("queues-setup.sh"), "listen_of", "socks_of")
    dbstat = _defs(_src("dbstat-setup.sh"), "unix_of")
    out = bash((queues + dbstat).replace("/proc/", f"{proc}/")
               + 'listen_of 77; echo --; socks_of 77; echo --; unix_of 77 "redis[^/]*$"\n')
    assert out == "-h 127.0.0.1 -p 6379\n--\nT 6379\nU /run/redis/redis.sock\n--\n/run/redis/redis.sock\n"
    # только unix-сокет
    (proc / "77/net/tcp").write_text("header\n")
    assert bash(queues.replace("/proc/", f"{proc}/") + "listen_of 77\n") == "-s /run/redis/redis.sock\n"
