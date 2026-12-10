"""Установщик докачивает бинарь агента через DPI, который замораживает каждое соединение.

Было: fetch() звал один curl с -C - и --retry 10. Смещение для -C - curl считает один раз при
запуске, и каждый его повтор снова просил тот же Range и выбрасывал докачанное ("Throwing away N
bytes"): за DPI, который замораживает соединение на ~17 КБ, файл 11 минут стоял на одном размере, и
установка падала. Стало: каждая попытка - отдельный curl, он продолжает с текущего конца файла;
fetch сдается только после FETCH_TRIES попыток подряд без роста файла.

Панель здесь - локальный HTTP-сервер: на каждое соединение отдает не больше CHUNK байт тела (Range
понимает) и замирает, как DPI. Чтобы тест шел секунды, а не минуты, замерзшее соединение в
извлеченной функции рвется через секунду, а паузы между попытками нет."""
import os
import re
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parents[2] / "agent"
INSTALLERS = ("install.sh", "install-ru.sh")
BODY = os.urandom(40_000)

pytestmark = pytest.mark.skipif(os.name == "nt" or shutil.which("sh") is None or shutil.which("curl") is None,
                                reason="нужны POSIX sh и curl")


class _Panel:
    """Отдает BODY: не больше chunk байт за соединение, потом держит его открытым без данных.
    longer - объявляет тело на байт длиннее настоящего: файл уже целый, а curl ждет и падает.
    fail_first - столько первых запросов получают 503."""

    def __init__(self, chunk: int, longer: bool = False, fail_first: int = 0):
        self.chunk, self.longer, self.fail_first = chunk, longer, fail_first
        self.ranges: list[str] = []
        self.stop = threading.Event()
        panel = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                rng = self.headers.get("Range") or ""
                panel.ranges.append(rng)
                if len(panel.ranges) <= panel.fail_first:
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                m = re.fullmatch(r"bytes=(\d+)-", rng)
                start = int(m.group(1)) if m else 0
                if start >= len(BODY):
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{len(BODY)}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(206 if m else 200)
                if m:
                    self.send_header("Content-Range", f"bytes {start}-{len(BODY) - 1}/{len(BODY)}")
                self.send_header("Content-Length", str(len(BODY) - start + panel.longer))
                self.end_headers()
                part = BODY[start:start + panel.chunk]
                self.wfile.write(part)
                self.wfile.flush()
                if start + len(part) < len(BODY) + panel.longer:
                    panel.stop.wait(60)  # соединение замерзло: ни байта, но и не закрыто

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/api/agent/download-gz/amd64"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def panel(request):
    p = _Panel(**request.param) if isinstance(request.param, dict) else _Panel(request.param)
    yield p
    p.close()


def _fetch_script(name: str, tries: int) -> str:
    """pcurl и fetch из установщика как есть, только curl рвет замерзшую передачу через 1 с, а не 60,
    паузы между попытками нет, а попыток без роста - tries."""
    s = (AGENT / name).read_text(encoding="utf-8")
    pcurl = s[s.index('PROTO="--proto'):s.index("\n}\n", s.index("pcurl() {")) + 3]
    start = s.index("FETCH_TRIES=10\n")
    fetch = s[start:s.index("\n}\n", s.index("fetch() {")) + 3]
    assert "--retry" not in fetch  # повторы внутри одного curl и обрезали файл назад
    assert fetch.count("--speed-limit 512 --speed-time 60") == 1 and "FETCH_DELAY=5\n" in fetch
    # средняя скорость после куска CHUNK падает ниже 512 Б/с лишь через секунды: порог выше, чтобы
    # замерзшее соединение рвалось через секунду
    fetch = (fetch.replace("--speed-limit 512 --speed-time 60", "--speed-limit 1000000 --speed-time 1")
             .replace("FETCH_DELAY=5\n", "FETCH_DELAY=0\n").replace("FETCH_TRIES=10\n", f"FETCH_TRIES={tries}\n"))
    return 'set -eu\nINSECURE_HTTP=1; PROXY=""\n' + pcurl + fetch + 'rc=0; fetch "$U" "$F" || rc=$?\necho "rc=$rc"\n'


def _run(name: str, panel: _Panel, out: Path, tries: int) -> subprocess.CompletedProcess:
    env = dict(os.environ, U=panel.url, F=out.as_posix())
    return subprocess.run(["sh", "-c", _fetch_script(name, tries)], capture_output=True, text=True,
                          encoding="utf-8", timeout=120, env=env)


@pytest.mark.parametrize("name", INSTALLERS)
@pytest.mark.parametrize("panel", [16_384], indirect=True)
def test_frozen_connections_still_deliver_the_whole_file(name, panel, tmp_path):
    out = tmp_path / "kervax-agent.gz"
    # попыток без роста - 2, а замерзших соединений больше: рост сбрасывает счет
    r = _run(name, panel, out, tries=2)
    assert r.stdout.strip() == "rc=0", (r.stdout, r.stderr)
    assert out.read_bytes() == BODY
    # каждое соединение продолжает с конца файла, а не просит тот же Range снова
    assert panel.ranges == ["", "bytes=16384-", "bytes=32768-"]


@pytest.mark.parametrize("panel", [16_384], indirect=True)
def test_resumes_a_file_left_by_the_previous_attempt(panel, tmp_path):
    out = tmp_path / "kervax-agent.gz"
    out.write_bytes(BODY[:1000])
    r = _run("install.sh", panel, out, tries=2)
    assert r.stdout.strip() == "rc=0", (r.stdout, r.stderr)
    assert out.read_bytes() == BODY
    assert panel.ranges[:2] == ["bytes=1000-", "bytes=17384-"]


@pytest.mark.parametrize("name", INSTALLERS)
@pytest.mark.parametrize("panel", [0], indirect=True)
def test_gives_up_after_attempts_without_growth(name, panel, tmp_path):
    # соединение замерзает, не отдав ни байта: после 3 попыток подряд - код последнего curl
    out = tmp_path / "kervax-agent.gz"
    r = _run(name, panel, out, tries=3)
    assert r.stdout.strip() == "rc=28", (r.stdout, r.stderr)  # CURLE_OPERATION_TIMEDOUT: --speed-limit
    assert len(panel.ranges) == 3


@pytest.mark.parametrize("name", INSTALLERS)
@pytest.mark.parametrize("panel", [{"chunk": len(BODY), "longer": True}], indirect=True)
def test_whole_file_and_a_failed_curl_end_with_416_and_success(name, panel, tmp_path):
    # файл пришел целиком, но curl упал (ждал обещанный байт); следующий просит с конца файла,
    # панель отвечает 416, и curl считает файл скачанным
    out = tmp_path / "kervax-agent.gz"
    r = _run(name, panel, out, tries=2)
    assert r.stdout.strip() == "rc=0", (r.stdout, r.stderr)
    assert out.read_bytes() == BODY
    assert panel.ranges == ["", f"bytes={len(BODY)}-"]


@pytest.mark.parametrize("name", INSTALLERS)
@pytest.mark.parametrize("panel", [{"chunk": len(BODY), "fail_first": 2}], indirect=True)
def test_temporary_http_error_then_success(name, panel, tmp_path):
    # 503 два раза подряд (файл не растет), попыток без роста - 3: третья скачивает
    out = tmp_path / "kervax-agent.gz"
    r = _run(name, panel, out, tries=3)
    assert r.stdout.strip() == "rc=0", (r.stdout, r.stderr)
    assert out.read_bytes() == BODY
    assert panel.ranges == ["", "", ""]
