"""Строки отчета и сводки истории алертов в английской панели: "что шумело" и "почему".

app/alert_what.py режет сохраненный текст алерта на куски ("воркер mail (...) не запускается" и
"supervisor перестал его поднимать"), и правила для целых фраз их не узнают. Тексты - все проблемы и
сообщения мониторов из исходников, шаблоны алертов и примеры test_alert_what.py, разобранные так же, как
в отчете. Кусок без перевода роняет тест: допишите его в FRAGMENTS (frontend/src/backendText.ts)."""

import ast
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from app import alert_what, settings_store
from tests.test_backup_text_front import CLI, FRONT
from tests.test_problem_text_front import CYR, monitor_texts, problem_texts

# что стоит в шаблонах settings_store.SERVER_ALERT_KINDS на месте данных
SAMPLE = {
    "cause": " - больше всего CPU у php-fpm 80%", "repos": "web-1 (нет новых бэкапов 6 дн), web-2 (бэкап опоздал: "
    "обычно раз в сутки, последний 30 ч назад)", "jobs": "shop/dump (последний прогон не удался)",
    "pods": "shop/web-0 (CrashLoopBackOff, 83 рестарта)", "why": ": код 1", "unit": "app.service",
    "container": "app-1", "engine": "PostgreSQL", "where": ". Больше всего: shop.example - 41",
    "source": "контейнер app-1", "details": "резолвер 192.0.2.1 не отвечает", "mount": "/var", "queue": "orders",
}
# сообщения панели о себе самой, а не о сервере
NOT_HERE = {"uncovered", "helper_old", "bogus_requests", "kube_expiry", "flux_down"}


class _Sample(dict):
    def __missing__(self, key):
        return "5"


def _alerts() -> list[tuple[str, str, str]]:
    """[(вид, текст алерта, откуда)]"""
    out = [("", f"🔴 node-1 — {t}", where) for t, where in (problem_texts() | monitor_texts()).items()]
    for kind, (_label, tpl) in settings_store.SERVER_ALERT_KINDS.items():
        if "{detail}" in tpl or kind in NOT_HERE:
            continue
        data = _Sample(SAMPLE, repos="web-1, web-2") if kind == "backup_unmonitored" else _Sample(SAMPLE)
        out.append((kind, f"🔴 node-1 — {tpl.format_map(data)}", f"settings_store {kind}"))
    tree = ast.parse(Path(__file__).with_name("test_alert_what.py").read_text(encoding="utf-8"))
    for fn in tree.body:
        text = ""
        for x in fn.body if isinstance(fn, ast.FunctionDef) else []:
            if isinstance(x, ast.Assign) and isinstance(x.value, ast.Constant) and isinstance(x.value.value, str):
                text = x.value.value
            for call in ast.walk(x):
                if isinstance(call, ast.Call) and getattr(call.func, "id", "") == "items" and text \
                        and isinstance(call.args[0], ast.Constant):
                    out.append((call.args[0].value, text, f"test_alert_what.py {fn.name}"))
    return out


def report_texts() -> dict[str, str]:
    out: dict[str, str] = {}
    for kind, text, where in _alerts():
        for item in alert_what.items(kind, text):
            for part in item:
                # обрезанный на полуслове кусок ("...") не перевести, он остается как есть
                if CYR.search(part) and not part.endswith("..."):
                    out.setdefault(part, f"{where} <= {text}")
    return out


def test_every_report_line_is_translated(tmp_path):
    node = shutil.which("node")
    if not node or not CLI.exists():
        pytest.skip("нет node или node_modules фронта (npm ci в frontend)")
    texts = report_texts()
    for part in ("упал a.service", "перезапускается под shop/worker", "supervisor перестал его поднимать",
                 "репозитории требуют внимания: web-1", "плохой ответ от бэкенда", "к концу периода выйдет"):
        assert any(part in t for t in texts), part
    src, out = tmp_path / "texts.json", tmp_path / "check.mjs"
    src.write_text(json.dumps(list(texts), ensure_ascii=False), encoding="utf-8")
    subprocess.run([node, str(CLI), "tests/backupText.check.ts", "--format", "esm", "--platform", "node",
                    "-o", str(out)], cwd=FRONT, check=True, capture_output=True)
    run = subprocess.run([node, str(out), str(src)], cwd=FRONT, check=True, capture_output=True, text=True,
                         encoding="utf-8")
    got = dict(zip(texts, json.loads(run.stdout)))
    left = [f"{ru}   ({texts[ru]})" for ru, en in got.items() if re.search(CYR, en)]
    assert not left, "нет перевода в backendText.ts FRAGMENTS:\n" + "\n".join(left)
    assert got["перезапускается под shop/worker"] == "restarting pod shop/worker"
    assert got["supervisor перестал его поднимать"] == "supervisor gave up restarting it"
