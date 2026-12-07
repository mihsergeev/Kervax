"""helper timesync-setup: запасной путь по HTTP-времени панели не уводит часы вперед без предела.

Helper берется из скрипта и запускается целиком; date, curl, systemctl, timedatectl и sleep -
заглушки, часы - число в файле. Настоящие часы и службы не трогаются."""
import email.utils
import os
import shutil
import subprocess
import sys

import pytest

from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "agent" / "timesync-setup.sh"
BASH = shutil.which("bash")
DATE = shutil.which("date")
pytestmark = pytest.mark.skipif(sys.platform != "linux" or not BASH or not DATE, reason="нужны Linux, bash и GNU date")
T0 = 1_900_000_000
H = 3600


@pytest.fixture
def helper(tmp_path):
    body = SCRIPT.read_text(encoding="utf-8").split("<<'HELPER_EOF'\n", 1)[1].split("\nHELPER_EOF\n", 1)[0]
    state = tmp_path / "state"
    state.mkdir()
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc/kervax-agent.conf").write_text("url=https://panel.example\ntoken=synthetic\n")
    # второй агент на узле: без него glob kervax-agent-*.conf пуст (см. тест про один конфиг)
    (tmp_path / "etc/kervax-agent-2.conf").write_text("url=https://other.example\ntoken=synthetic\n")
    boot = tmp_path / "boot_id"
    boot.write_text("11111111-2222-3333-4444-555555555555\n")
    uptime = tmp_path / "uptime"
    uptime.write_text("600.00 1200.00\n")
    body = (body.replace("/var/lib/kervax", str(state)).replace("/etc/kervax-agent", str(tmp_path / "etc/kervax-agent"))
            .replace("/proc/sys/kernel/random/boot_id", str(boot)).replace("/proc/uptime", str(uptime)))
    script = tmp_path / "helper.sh"
    script.write_text(body, encoding="utf-8")
    stub = tmp_path / "stub"
    stub.mkdir()
    clock, panel = tmp_path / "clock", tmp_path / "panel"
    files = {
        "date": f'#!/bin/bash\nnow=$(cat "{clock}")\ncase "${{1:-}}" in\n'
                f'  -s) echo "${{2#@}}" > "{clock}"; exit 0 ;;\n  -d) exec {DATE} "$@" ;;\nesac\n'
                f'exec {DATE} -d "@$now" "$@"\n',
        "curl": f'#!/bin/sh\nprintf \'HTTP/1.1 200 OK\\r\\nDate: %s\\r\\n\\r\\n\' "$(cat "{panel}")"\n',
        "systemctl": '#!/bin/sh\n[ "$1" = is-active ] && { echo inactive; exit 3; }\nexit 0\n',
        "timedatectl": '#!/bin/sh\n[ "$1" = show ] && echo no\nexit 0\n',
        "sleep": "#!/bin/sh\nexit 0\n",
        "chronyc": "#!/bin/sh\nexit 1\n",
    }
    for name, text in files.items():
        (stub / name).write_text(text)
        (stub / name).chmod(0o755)
    clock.write_text(f"{T0}\n")

    def sync(panel_time):
        panel.write_text(email.utils.formatdate(panel_time, usegmt=True))
        r = subprocess.run([BASH, str(script), "sync", "https://panel.example"], capture_output=True, text=True,
                           timeout=60, env={**os.environ, "PATH": f"{stub}:{os.environ['PATH']}"})
        return r.returncode, int(clock.read_text().strip()), r.stdout + r.stderr

    return sync, boot, tmp_path / "etc", uptime


def test_forward_steps_of_one_boot_stay_within_six_hours(helper):
    sync, _, _, _ = helper
    rc, now, out = sync(T0 + 5 * H)
    assert rc == 0 and now == T0 + 5 * H, out
    # 0.4: еще 5 часов вперед - тоже меньше 6 за раз, и так сколько угодно раз подряд
    rc, now, out = sync(T0 + 10 * H)
    assert rc != 0 and now == T0 + 5 * H, out
    assert "already stepped it ahead" in out
    # мелкая поправка в пределах остатка проходит
    rc, now, out = sync(T0 + 5 * H + 1800)
    assert rc == 0 and now == T0 + 5 * H + 1800, out
    # шаг назад остаток не возвращает
    rc, now, out = sync(T0 + 5 * H)
    assert rc == 0 and now == T0 + 5 * H, out
    rc, now, out = sync(T0 + 6 * H)
    assert rc != 0 and now == T0 + 5 * H, out


def test_a_new_boot_starts_the_count_over(helper):
    sync, boot, _, _ = helper
    assert sync(T0 + 5 * H)[0] == 0
    assert sync(T0 + 8 * H)[0] != 0
    boot.write_text("99999999-2222-3333-4444-555555555555\n")
    rc, now, out = sync(T0 + 8 * H)
    assert rc == 0 and now == T0 + 8 * H, out


def test_a_node_with_one_agent_config_reaches_the_fallback(helper):
    sync, _, etc, _ = helper
    (etc / "kervax-agent-2.conf").unlink()
    # 0.4: grep выходил с кодом 2 на отсутствующем kervax-agent-*.conf, и с pipefail helper завершался молча
    rc, now, out = sync(T0 + H)
    assert rc == 0 and now == T0 + H, out
    assert "set from the panel" in out


def test_the_forward_budget_grows_with_uptime(helper):
    # 0.5: 6 часов на всю загрузку - узел, который работает неделями, панель уже не поправит
    sync, _, _, uptime = helper
    assert sync(T0 + 5 * H)[0] == 0
    assert sync(T0 + 10 * H)[0] != 0
    # 0.7: сутки работы - еще 30 минут, а не 6 часов: за месяц аптайма серия запросов не уведет часы на неделю
    uptime.write_text("86400.00 1.00\n")
    rc, now, out = sync(T0 + 7 * H)         # всего 7 часов > 6.5
    assert rc != 0 and now == T0 + 5 * H, out
    rc, now, out = sync(T0 + 6 * H + 1800)
    assert rc == 0 and now == T0 + 6 * H + 1800, out
    uptime.write_text("2592000.00 1.00\n")  # 30 суток - 6 + 15 = 21 час, не 186
    for t in (12, 18, 21):                   # один шаг - не больше 6 часов
        rc, now, out = sync(T0 + t * H)
        assert rc == 0 and now == T0 + t * H, out
    rc, now, out = sync(T0 + 22 * H)
    assert rc != 0 and now == T0 + 21 * H, out
