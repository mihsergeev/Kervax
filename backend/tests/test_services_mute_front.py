"""Главная и карточка при молчащих сервисных алертах: фронт глушит строки по списку видов с бэкенда
(alert_category.view), своей копии таблицы у него нет. Сборка frontend/tests/servicesMute.check.ts."""

import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import alert_category
from app.models import Server

ROOT = Path(__file__).resolve().parents[2]
FRONT = ROOT / "frontend"
CLI = FRONT / "node_modules" / "rolldown" / "bin" / "cli.mjs"


def test_home_hides_service_rows_and_keeps_devops(tmp_path):
    node = shutil.which("node")
    if not node or not CLI.exists():
        pytest.skip("нет node или node_modules фронта (npm ci в frontend)")
    now = datetime.now(timezone.utc)
    s = Server(name="srv-a", token_hash="srv-a",
               services_mute={"until": (now + timedelta(hours=1)).isoformat(), "by": "admin", "at": now.isoformat()})
    data = tmp_path / "muted.json"
    data.write_text(json.dumps(alert_category.view(s, now)), encoding="utf-8")
    out = tmp_path / "check.mjs"
    subprocess.run(
        [node, str(CLI), "tests/servicesMute.check.ts", "--format", "esm", "--platform", "node",
         "--banner", "globalThis.localStorage={getItem(){return null},setItem(){},removeItem(){}};",
         "-o", str(out)],
        cwd=FRONT, check=True, capture_output=True,
    )
    got = json.loads(subprocess.run([node, str(out), str(data)], check=True, capture_output=True, text=True,
                                    encoding="utf-8").stdout)
    assert got["off_issues"] == ["db_health", "disk", "kube_restarts", "mem", "unit:app-worker.service",
                                 "unit:docker.service", "web_5xx"]
    # devops и демон Docker - на главной
    assert got["on_issues"] == ["disk", "mem", "unit:docker.service"]
    assert got["on_muted"] == [["db_health", True], ["kube_restarts", True], ["unit:app-worker.service", True],
                               ["web_5xx", True]]
    assert got["expired_issues"] == got["off_issues"] and got["expired_active"] is None
    assert got["own_mutes"] == [] and got["all_has_kube"] is True and got["all_has_disk"] is False
    assert got["both_muted"] == [["db_health", False], ["kube_restarts", True], ["unit:app-worker.service", True],
                                 ["web_5xx", True]]
