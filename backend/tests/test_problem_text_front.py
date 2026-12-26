"""Тексты проблем и советов на английской панели. Бэкенд пишет их только по-русски, панель переводит
по фразам (frontend/src/backendText.ts), и строка с остатком кириллицы остается русской целиком.

Тексты собираются из исходников бэкенда: места, где код складывает проблему - append((уровень, ...
"текст")) и {"level": ..., "text": "текст"}. Вместо подставляемых значений стоит число, варианты
(один или несколько, с причиной или без) перебираются. Новый текст проблемы без перевода роняет
тест: допишите фразу в backendText.ts. Не проблемы, а значит не сюда - см. SKIP."""

import ast
import json
import re
import shutil
import subprocess

import pytest

from app import checks
from tests.test_backup_text_front import CLI, FRONT

APP = FRONT.parent / "backend" / "app"
CYR = re.compile("[а-яё]", re.I)
# (файл, функция): текст не для карточек панели
SKIP = {
    ("client_ip.py", "check_config"),  # предупреждения в журнал бэкенда при старте
}
# Текст целиком из данных и поля "why": число на их месте фразы не дает, здесь примеры
SHAPES = {
    ("cron_watch.py", "_all"): [
        "крон на хосте (*/5 * * * *) наслаивается: идут 3 копии, самая старая 2 ч 5 мин, обычно до 4 мин\n↳ log",
        "крон в контейнере app-1 (0 3 * * *) висит 3 ч, обычно меньше минуты, съела 50 мин процессора\n↳ log",
    ],
    ("workers.py", "_all"): [
        "воркер mail (host) не запускается, supervisor перестал его поднимать",
        "воркер mail (host) не может запуститься, supervisor пробует снова и снова - так 2 копии из 5\n↳ log",
        "воркер mail (host) завершился с кодом 1 и не перезапускается",
        "воркер mail (host) падает и поднимается: 7 перезапусков за 15 минут",
    ],
    ("mem_limit.py", "problems"): [
        "под shop/web уперся в лимит памяти 512Mi: используется 99%, major faults 87/с"
        " - тормозит, но не падает; поднимите limit памяти пода",
    ],
    ("mem_trend.py", "problems"): [
        f"память {what} растет 5 суток подряд: 512 МБ -> 1.4 ГБ, +180 МБ в сутки"
        for what in ("контейнера app-1", "пода shop/web", "процесса php (пользователь www-data)")
    ],
    ("uncollected.py", "stopped"): [
        f"не видны {what}: скрипт {helper} не обновляет данные {age}, проверьте на сервере systemctl status {timer}"
        for what, helper, timer in (("упавшие юниты systemd", "units-setup", "kervax-units.timer"),
                                    ("поломки дисков и RAID", "diskhealth-setup", "kervax-disk-health.timer"))
        for age in ("25 ч", "3 дн")
    ],
    ("webfiles.py", "problems"): [
        "похоже на взлом: php в загрузках в /var/www/shop: a.php, b.php, владелец www-data (веб-сервер)",
    ],
}
# сообщения мониторов (checks.py): поля last_message, ssl_message, domain_message
MONITORS = [
    "нет ключевого слова «ok»", "найдено запрещённое «error»", "медленно: 2840 мс",
    "HTTP 200 · 35 мс", "все 3 адреса OK · 12 мс", "порт 443: недоступен", "порт 443 открыт · 9 мс",
    "порт 443 открыт, медленно: 900 мс", "сертификат истёк 08.09.2026", "сертификат истекает через 5 дн.",
    "сертификат: 61 дн. до истечения", "не HTTPS", "R3, проверено с сервера", "проверено с сервера",
    "агент ещё не присылал сертификат", "сертификат не отдан", "сайт недоступен (таймаут)", "нет данных WHOIS",
    "домен не зарегистрирован", "не удалось проверить срок домена", "нет сигнала 2 ч, ждали каждые 30 мин",
    "сигнал 5 мин назад", "ждем первый сигнал", "агент не присылает результат 12 мин — проверка с сервера не идёт",
    "домен example.test не существует (NXDOMAIN)",
    "сервер отклонил соединение — порт закрыт (connection refused)",
    "3/4 адресов OK; 192.0.2.7 — страница не найдена (HTTP 404)",
    "страница не найдена (HTTP 404) · сервис shop/web в обход шлюза",
    *(f"HTTP 200 · 35 мс · {checks.via_text(via)}" for via in (
        "addr:192.0.2.10", "cluster:shop/web:80", "proxy:caddy container web:8080", "proxy:nginx addr 127.0.0.1:8080")),
    "HTTP 200 · 35 мс · повтор прерван: проверка не уложилась в 30 с",
]
_ANY = ["5"]
_CAP = 40


class _Fn:
    """Варианты строки внутри одной функции"""

    def __init__(self, funcs: dict, node):
        self.funcs, self.names, self.col = funcs, {}, {}
        for x in ast.walk(node):  # сверху вниз: отступ узла - у самой внутренней инструкции
            if isinstance(x, ast.stmt):
                self.col.update({y: x.col_offset for y in ast.walk(x)})
        for x in sorted((x for x in ast.walk(node) if isinstance(x, ast.Assign)), key=lambda x: x.lineno):
            if len(x.targets) == 1 and isinstance(x.targets[0], ast.Name):
                self.names.setdefault(x.targets[0].id, []).append(x)

    def _values(self, name: ast.Name) -> list:
        """Присваивания до этого места: стоящее не глубже него отменяет прежние, ветки if - нет"""
        out: list = []
        for x in self.names[name.id]:
            if x.lineno < name.lineno:
                out = [x.value] if x.col_offset <= self.col.get(name, 0) else [*out, x.value]
        return out

    def variants(self, node, deep: int = 0) -> list[str]:
        if deep > 12:
            return _ANY
        go = lambda n: self.variants(n, deep + 1)  # noqa: E731
        if isinstance(node, ast.Constant):
            return [node.value] if isinstance(node.value, str) else _ANY
        if isinstance(node, ast.JoinedStr):
            return self._join([go(v) for v in node.values])
        if isinstance(node, ast.FormattedValue):
            return go(node.value)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return self._join([go(node.left), go(node.right)])
        if isinstance(node, ast.IfExp):
            return self._uniq(go(node.body) + go(node.orelse))
        if isinstance(node, ast.BoolOp):
            return self._uniq([v for x in node.values for v in go(x)])
        if isinstance(node, ast.Name) and node.id in self.names:
            return self._ru([v for x in self._values(node) for v in go(x)])
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            name = node.func.id
            if name == "_plural":
                return self._uniq([v for x in node.args[1:] for v in go(x)])
            if name in self.funcs:
                fn = self.funcs[name]
                inner = _Fn(self.funcs, fn)
                return self._ru([v for r in ast.walk(fn) if isinstance(r, ast.Return) and r.value
                                 for v in inner.variants(r.value, deep + 2)])
        return _ANY

    @staticmethod
    def _uniq(xs: list[str]) -> list[str]:
        return list(dict.fromkeys(xs))[:_CAP] or _ANY

    def _ru(self, xs: list[str]) -> list[str]:
        """Имя и функция: интересны только русские куски, остальное - данные"""
        return self._uniq([x for x in xs if CYR.search(x)] or _ANY)

    def _join(self, parts: list[list[str]]) -> list[str]:
        """Все варианты каждого куска, но по одному отличию от первого, а не произведение"""
        base = [p[0] for p in parts]
        out = ["".join(base)]
        for i, p in enumerate(parts):
            out += ["".join([*base[:i], v, *base[i + 1:]]) for v in p[1:]]
        return self._uniq(out)


def _texts_of(fn):
    """Выражения с текстом проблемы в функции"""
    for x in ast.walk(fn):
        if isinstance(x, ast.Call) and isinstance(x.func, ast.Attribute) and x.func.attr == "append" and x.args \
                and isinstance(x.args[0], ast.Tuple) and len(x.args[0].elts) >= 2:
            first, *rest = x.args[0].elts
            level = first.body if isinstance(first, ast.IfExp) else first
            if isinstance(level, ast.Constant) and level.value in (1, 2, 3):
                yield from rest
        elif isinstance(x, ast.Dict):
            keys = {k.value: v for k, v in zip(x.keys, x.values) if isinstance(k, ast.Constant)}
            if "text" in keys and ("level" in keys or "problems" in fn.name):
                yield keys["text"]


def problem_texts() -> dict[str, str]:
    """{текст: где в коде}"""
    out: dict[str, str] = {}
    for p in sorted(APP.glob("*.py")):
        tree = ast.parse(p.read_text(encoding="utf-8"))
        funcs = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for name, fn in funcs.items():
            if (p.name, name) in SKIP:
                continue
            if (p.name, name) in SHAPES:
                out.update({text: f"{p.name} {name}" for text in SHAPES[p.name, name]})
                continue
            ctx = _Fn(funcs, fn)
            for expr in _texts_of(fn):
                for text in ctx.variants(expr):
                    # "!контейнера" - имя по умолчанию, вместо него код пишет "!<адрес>"
                    if CYR.search(text) and "!контейнера" not in text:
                        out.setdefault(text, f"{p.name}:{expr.lineno} {name}")
    return out


def monitor_texts() -> dict[str, str]:
    """Сообщения проверок (CheckOutcome message=), коды ответа и пересказ ошибок из checks.py"""
    out = {checks.http_status_text(code): "checks.py _HTTP_REASON" for code in checks._HTTP_REASON}  # noqa: SLF001
    out.update({checks.humanize_error(raw): "checks.py _ERROR_HINTS" for raw, _ in checks._ERROR_HINTS})  # noqa: SLF001
    tree = ast.parse((APP / "checks.py").read_text(encoding="utf-8"))
    funcs = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    for name, fn in funcs.items():
        ctx = _Fn(funcs, fn)
        for call in ast.walk(fn):
            if isinstance(call, ast.Call) and getattr(call.func, "id", "") == "CheckOutcome":
                for kw in call.keywords:
                    cut = isinstance(kw.value, ast.Call) and getattr(kw.value.func, "id", "") == "_short"
                    value = kw.value.args[0] if cut else kw.value
                    for text in ctx.variants(value) if kw.arg == "message" else []:
                        if CYR.search(text):
                            out.setdefault(text, f"checks.py:{kw.value.lineno} {name}")
    return out


def test_every_problem_text_is_translated(tmp_path):
    node = shutil.which("node")
    if not node or not CLI.exists():
        pytest.skip("нет node или node_modules фронта (npm ci в frontend)")
    texts = problem_texts() | monitor_texts() | {m: "checks.py" for m in MONITORS}
    # причины отказа приходят из gzip_request.py переменной, сборщик их не видит
    texts |= {f"панель не принимает отчет агента: {why}. Данные сервера не обновляются": "gzip_request.py"
              for why in ("больше 8 МБ", "больше 2 МБ в сжатом виде", "отчет слишком большой",
                          "в нем 900000 значений при пределе 500000")}
    # сборщик видит и простые строки, и куски из помощников, и варианты
    for part in ("RAID 5 не собран (inactive)", "диск 5 не отвечает", "учетка 5 с uid 0 - это второй root",
                 "порт 5 слушался"):
        assert any(part in t for t in texts), part
    src = tmp_path / "texts.json"
    src.write_text(json.dumps(list(texts), ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "check.mjs"
    subprocess.run([node, str(CLI), "tests/backupText.check.ts", "--format", "esm", "--platform", "node",
                    "-o", str(out)], cwd=FRONT, check=True, capture_output=True)
    run = subprocess.run([node, str(out), str(src)], cwd=FRONT, check=True, capture_output=True, text=True,
                         encoding="utf-8")
    left = [f"{texts[ru]}: {ru}" for ru, en in zip(texts, json.loads(run.stdout)) if CYR.search(en)]
    assert not left, "нет перевода в backendText.ts:\n" + "\n".join(left)
