"""Тексты, которые панель собирает сама и которых не видят test_problem_text_front и test_report_text_front:
строки истории "закрыто без отбоя, почему" и причины, по которым агент не обновился. Собираются из
исходников (collector.py и agent/*.go), и новая без перевода роняет тест."""

import ast
import json
import re
import shutil
import subprocess

import pytest

from app import settings_store
from app.api.servers import AGENT_UNIT_REQS
from tests.test_backup_text_front import CLI, FRONT
from tests.test_problem_text_front import APP, CYR, _Fn, module_of

AGENT = FRONT.parent / "agent"
# функции, которые возвращают саму причину закрытия, и с чем она пишется в историю
WHY_FUNCS = {("collector.py", "_gone_why"): "", ("gpu.py", "gone_why"): "", ("backup_verify.py", "verdict"): "",
             ("collector.py", "_sig_rule_why"): "больше не считаем проблемой: ",
             ("uncollected.py", "why_closed"): "больше не считаем проблемой: "}
# ошибки обновления в main.go: эти функции, в selfupdate.go - весь файл
UPDATE_FUNCS = {"selfUpdate", "manifestFresh", "httpGetChunkedFrom", "fetchCompressed", "downloadBinary", "gunzipLimited",
                "httpGetLimited", "headSize"}


def closing_reasons() -> dict[str, str]:
    out: dict[str, str] = {}

    def put(ctx, expr, where: str, head: str = "") -> None:
        if isinstance(expr, ast.Name) and expr.id not in ctx.consts:
            return  # причину вернула функция из WHY_FUNCS
        for text in ctx.variants(expr):
            if CYR.search(text) and text != "больше не считаем проблемой: 5":
                out.setdefault(head + text, where)

    for name in sorted({f for f, _ in WHY_FUNCS}):
        own, funcs, consts = module_of(APP / name)
        for fn_name, fn in own.items():
            ctx = _Fn(funcs, fn, consts)
            if (name, fn_name) in WHY_FUNCS:
                for x in ast.walk(fn):
                    if isinstance(x, ast.Return) and x.value is not None:
                        put(ctx, x.value, f"{name} {fn_name}", WHY_FUNCS[name, fn_name])
            if name != "collector.py":
                continue
            for x in ast.walk(fn):
                if isinstance(x, ast.Dict):
                    for k, v in zip(x.keys, x.values):
                        if isinstance(k, ast.Constant) and k.value == "_unknown":
                            put(ctx, v, f"{name}:{v.lineno}")
                elif isinstance(x, ast.Assign) and isinstance(x.targets[0], ast.Subscript) \
                        and getattr(x.targets[0].slice, "value", "") == "_unknown":
                    put(ctx, x.value, f"{name}:{x.lineno}")
                elif isinstance(x, ast.Call):
                    to = getattr(getattr(x.func, "value", None), "id", "")
                    if to in ("quiet_closed", "inst_closed") and x.args:
                        row = x.args[0].elt if isinstance(x.args[0], ast.GeneratorExp) else x.args[0]
                        put(ctx, row.elts[-1], f"{name}:{x.lineno}")
                    elif getattr(x.func, "id", "") in ("gone_instances", "sustain_hot"):
                        for a in x.args[2:]:
                            if isinstance(a, ast.Constant) and isinstance(a.value, str):
                                put(ctx, a, f"{name}:{x.lineno}")
    return out


def closing_lines() -> dict[str, str]:
    """Строки истории, как их пишет сборщик: у каждого вида - одна причина, у каждой причины - один вид"""
    why, titles = closing_reasons(), [v[0] for v in settings_store.SERVER_ALERT_KINDS.values()]
    out = {f"web-1: {titles[i % len(titles)]} - закрыто без отбоя, {w}": at for i, (w, at) in enumerate(why.items())}
    return out | {f"web-1: {t} - app-1, закрыто без отбоя, контейнера больше нет": "SERVER_ALERT_KINDS" for t in titles}


def update_errors() -> dict[str, str]:
    """{текст: где} - с приставкой версии, как их шлет агент"""
    out: dict[str, str] = {}
    lit = r'"(?:[^"\\]|\\.)*"'
    for name in ("main.go", "selfupdate.go"):
        text = (AGENT / name).read_text(encoding="utf-8")
        for fn in re.split(r"(?m)^(?=func |var )", text):
            head = re.match(r"func (?:\([^)]*\) )?(\w+)|var (\w+)", fn)
            if not head or name == "main.go" and not (head[1] in UPDATE_FUNCS or (head[2] or "").startswith(("errGz", "errNoComp"))):
                continue
            for m in re.finditer(rf"(?:Errorf|errors\.New|lastUpdateError\.Store\(fmt\.Sprintf|msg := fmt\.Sprintf)\(({lit}(?:\s*\+\s*{lit})*)", fn):
                s = "".join(json.loads(x) for x in re.findall(lit, m[1]))
                if not CYR.search(s) or "продолжим с этого места" in s:  # докачка: панель показывает ее сама
                    continue
                s = s.replace("(%s UTC)", "(2026-01-02 03:04 UTC)").replace("%d", "5").replace("повтор через %s", "повтор через 6 ч")
                s = re.sub(r"%[wv]", "open /x: no space left on device", s).replace("%s", "2.99")
                out.setdefault(s if s.startswith("2.99: ") else f"2.99: {s}", f"{name} {head[1] or head[2]}")
    out["2.99: версия 2.99 не продержалась пробу (попытка 3 из 3), работаем на 2.98 - больше ее не ставим"] = "selfupdate.go"
    return out


def _translate(tmp_path, texts: list[str]) -> list[str]:
    node = shutil.which("node")
    if not node or not CLI.exists():
        pytest.skip("нет node или node_modules фронта (npm ci в frontend)")
    src, out = tmp_path / "texts.json", tmp_path / "check.mjs"
    src.write_text(json.dumps(texts, ensure_ascii=False), encoding="utf-8")
    subprocess.run([node, str(CLI), "tests/backupText.check.ts", "--format", "esm", "--platform", "node",
                    "-o", str(out)], cwd=FRONT, check=True, capture_output=True)
    run = subprocess.run([node, str(out), str(src)], cwd=FRONT, check=True, capture_output=True, text=True,
                         encoding="utf-8")
    return json.loads(run.stdout)


def _left(tmp_path, texts: dict[str, str]) -> str:
    return "\n".join(f"{texts[ru]}: {ru}" for ru, en in zip(texts, _translate(tmp_path, list(texts))) if CYR.search(en))


def test_every_silent_closing_is_translated(tmp_path):
    texts = closing_lines()
    for part in ("сервер больше не бэкап-сервер", "helper gpu-setup больше не установлен", "остыла ли она, неизвестно",
                 "больше не снимается", "источник молчит", "службы исключены из контроля"):
        assert any(part in t for t in texts), part
    left = _left(tmp_path, texts)
    assert not left, "нет перевода в backendText.ts CLOSED_WHY:\n" + left


def test_every_agent_update_error_is_translated(tmp_path):
    texts = update_errors()
    for part in ("мало места для обновления", "ПОДПИСЬ МАНИФЕСТА", "сжатого бинаря нет", "старше 5 дней по часам ноды"):
        assert any(part in t for t in texts), part
    left = _left(tmp_path, texts | {f"обновление агента отклонено — {t}": w for t, w in texts.items()} | {
        v["title"]: "AGENT_UNIT_REQS" for v in AGENT_UNIT_REQS.values()} | {
        "докачивается 59% (3.4 из 5.8 МБ)": "agent_update_note"})
    assert not left, "нет перевода в backendText.ts:\n" + left
