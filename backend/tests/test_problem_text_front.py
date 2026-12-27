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

from app import changes, checks, net_guard
from tests.test_backup_text_front import CLI, FRONT

APP = FRONT.parent / "backend" / "app"
CYR = re.compile("[а-яё]", re.I)
# (файл, функция): текст не для карточек панели
SKIP = {
    ("client_ip.py", "check_config"),  # предупреждения в журнал бэкенда при старте
    ("onboard.py", "known_entry"),  # вместо этого текста панель пишет свою фразу (knownText)
}
# Отказы вне app/api, которые доходят до окна
REFUSING = ("deps.py", "mute_limits.py", "schemas.py", "settings_store.py", "backup.py")
# отвечают агенту, скриптам установки и ansible, в панели этих ответов не видно
FOR_AGENTS = {
    ("servers.py", n) for n in (
        "install_script", "install_script_ru", "kube_setup_script", "backup_setup_script", "backupserver_setup_script",
        "windows_monitor_download", "setup_script", "download_agent", "download_agent_gz", "agent_manifest",
        "agent_manifest_sig", "agent_report", "agent_packages")
} | {("ansible.py", "_unauthorized"), ("ansible.py", "ansible_enroll"), ("ansible.py", "ansible_gre"),
     ("alert_recheck.py", "ingest"), ("alert_rechecks.py", "result")}
# Текст целиком из данных и поля "why": число на их месте фразы не дает, здесь примеры
SHAPES = {
    ("cron_watch.py", "_all"): [
        *(f"крон {where}{sched} {why}\n↳ log"
          for where in ("на хосте", "контейнер app-1", "под shop/web-1") for sched in (" (0 3 * * *)", "")
          for why in ("наслаивается: идут 3 копии, самая старая 2 ч 5 мин, обычно до 4 мин",
                      "висит 3 ч, обычно меньше минуты, съела 50 мин процессора")),
    ],
    ("workers.py", "_all"): [
        "воркер mail (Supervisor, контейнер app-1) не запускается, supervisor перестал его поднимать",
        "воркер mail (PM2, на хосте) не запускается, pm2 перестал его поднимать",
        "воркер mail (host) не может запуститься, supervisor пробует снова и снова - так 2 копии из 5\n↳ log",
        "воркер mail (host) завершился с кодом 1 и не перезапускается",
        "воркер mail (host) падает и поднимается: 7 перезапусков за 15 минут",
    ],
    ("mem_limit.py", "problems"): [
        "под shop/web уперся в лимит памяти 512Mi: используется 99%, major faults 87/с"
        " - тормозит, но не падает; поднимите limit памяти пода",
        "контейнер app-1 уперся в лимит памяти 512Mi: используется 99%, PSI full 4.8, refault 87/с"
        " - тормозит, но не падает; поднимите лимит памяти контейнера (mem_limit)",
        "юнит php8.3-fpm.service уперся в лимит памяти 2G: используется 99%, PSI some 12"
        " - тормозит, но не падает; поднимите MemoryMax / MemoryHigh юнита",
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
        *(f"похоже на взлом: {head} в /var/www/shop{at}: a.php, b.php{owner}" for head, at, owner in (
            ("php в загрузках", "", ", владелец www-data (веб-сервер)"), ("php похож на веб-шелл", " (web-1)", ""),
            (".htaccess запускает php", "", ", владелец root"), ("лишний php в ядре WordPress", "", ""),
            ("файл WordPress не как в выпуске", "", ""), ("файлы ядра WordPress не как в выпуске 6.8", "", ""),
            ("файлы плагина shop не как в выпуске 1.2", "", ""), ("признаки взлома в файлах", "", ""))),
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
# Тексты _server_problems и changes, которые складываются из словарей и разобранных кортежей: сборщик
# вариантов их не соберет, а невозможные сочетания (IMPOSSIBLE) соберет зря
WHOLE = [
    *(f"foo.service перезапускается в цикле: {n} за 10 минут{why}" for n, why in (
        ("1 перезапуск", ""), ("3 перезапуска", ", последний раз: код 1"), ("7 перезапусков", ", последний раз: упал"))),
    *(f"foo.service: {why}" for why in (
        "код 3", "убит сигналом KILL", "не уложился во время", "упал с дампом памяти", "слишком часто перезапускался",
        "не хватило ресурсов", "убит из-за нехватки памяти", "перестал отвечать watchdog", "нарушил протокол запуска")),
    "inode на /var кончатся через 6 ч", "/data заполнится через 3 дн", "/data заполнится меньше чем через час",
    "CPU 97% за 30 мин, сейчас 80% - снимется, если продержится ниже 85% еще 5 мин", "диск 61°C",
    "CPU без ожидания I/O 97%", "DNS: резолвер 192.0.2.1 отвечает ошибкой SERVFAIL",
    "DNS: резолвер 192.0.2.1 отвечает 2100 мс", "DNS: резолверы 192.0.2.1 нет ответа, 192.0.2.2 2100 мс, 192.0.2.3 SERVFAIL",
    "диск не успевает: процессы ждут диск 50% времени (во время бэкапа (restic) так бывает, но не дольше 6 ч)",
    "диск не успевает: процессы ждут диск 50% времени (во время бэкапа (бэкап) так бывает, но не дольше 6 ч)",
    "диск не успевает: процессы ждут диск 50% времени (так каждый день в 03:00-05:00, алерт не шлем)",
    "под не работает: shop/web-0 (CrashLoopBackOff, 83 рестарта)",
    "поды не работают: shop/web-0 (Pending: 0/3 nodes are available), shop/web-1 (Error), и ещё 2",
    "изменился доступ: новый пользователь bob (uid 1001, /bin/bash); bob добавлен в группу sudo; добавлен крон root; и еще 2",
    "ошибка чтения логов",
]
IMPOSSIBLE = re.compile(r"минут(?=[а-я])|отвечает нет ответа|отвечает ошибкой (?:нет ответа|\d+ мс)|из панели нельзя: 5$")
_ANY = ["5"]
_CAP = 40


class _Fn:
    """Варианты строки внутри одной функции"""

    def __init__(self, funcs: dict, node, consts: dict | None = None):
        self.funcs, self.names, self.col, self.consts = funcs, {}, {}, consts or {}
        for x in ast.walk(node):  # сверху вниз: отступ узла - у самой внутренней инструкции
            if isinstance(x, ast.stmt):
                self.col.update({y: x.col_offset for y in ast.walk(x)})
        for x in sorted((x for x in ast.walk(node) if isinstance(x, ast.Assign)), key=lambda x: x.lineno):
            if len(x.targets) == 1 and isinstance(x.targets[0], ast.Name):
                self.names.setdefault(x.targets[0].id, []).append(x)

    def _const(self, node) -> list | None:
        """Константа модуля: сама строка или все значения словаря (и записанного на месте), из которого
        берут по ключу"""
        name = node.func.value if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "get" \
            else node.value if isinstance(node, ast.Subscript) else node
        if isinstance(name, ast.Dict) and name is not node:
            value = name
        elif not isinstance(name, ast.Name) or name.id in self.names or name.id not in self.consts:
            return None
        else:
            value = self.consts[name.id]
        if isinstance(value, ast.Dict):
            return [v for v in value.values if isinstance(v, (ast.Constant, ast.JoinedStr, ast.BinOp))]
        return [value] if name is node else None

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
        if (const := self._const(node)) is not None:
            return self._ru([v for x in const for v in go(x)])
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
                inner = _Fn(self.funcs, fn, self.consts)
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
        # collector._server_problems: add(вид, уровень, текст) и metric(вид, уровень, текст),
        # changes.diff: add(группа, вид, текст)
        elif isinstance(x, ast.Call) and getattr(x.func, "id", "") in ("add", "metric") and len(x.args) >= 3:
            yield x.args[2]
        elif isinstance(x, ast.Dict):
            keys = {k.value: v for k, v in zip(x.keys, x.values) if isinstance(k, ast.Constant)}
            if "text" in keys and ("level" in keys or "problems" in fn.name):
                yield keys["text"]
        # traffic.problem, workers.trouble: return уровень, текст
        elif isinstance(x, ast.Return) and isinstance(x.value, ast.Tuple) and len(x.value.elts) >= 2 \
                and isinstance(x.value.elts[0], ast.Constant) and x.value.elts[0].value in (1, 2, 3) \
                and x.value.elts[0].value is not True:
            yield from x.value.elts[1:]


def module_of(path) -> tuple[dict, dict, dict]:
    """(функции модуля, они же и взятые из других модулей app, константы)"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    own = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    seen = {}
    for n in tree.body:
        if isinstance(n, ast.ImportFrom) and (n.module or "").startswith("app."):
            src = APP / (n.module[4:].replace(".", "/") + ".py")
            names = {a.name: a.asname or a.name for a in n.names}
            for f in ast.parse(src.read_text(encoding="utf-8")).body if src.is_file() else []:
                if isinstance(f, ast.FunctionDef) and f.name in names:
                    seen[names[f.name]] = f
    consts = {n.targets[0].id: n.value for n in tree.body
              if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name)}
    return own, seen | own, consts


def change_texts() -> list[str]:
    """Лента "Изменения": события двух снимков и их пометки (позже удален, ключ уже был в парке)"""
    full = {"keys": [{"u": "bob", "fp": "SHA256:x", "t": "ssh-ed25519", "c": "bob@example"}],
            "users": [{"n": "bob", "uid": 1001, "sh": "/bin/bash"}], "cron": {"root": "a"}, "units": ["a.service"],
            "sudo": {"groups": {"sudo": ["bob"]}, "files": {"/etc/sudoers.d/bob": "a"}}}
    empty = {"sudo": {"groups": {"sudo": []}, "files": {}}}
    came, gone = changes.diff(empty, full), changes.diff(full, empty)
    known = [{**e, "known": True} for e in came if e["kind"] == "key"]
    return [e["text"] for log in (came, gone, gone + came, known, gone + known) for e in changes.annotate(log)]


def problem_texts() -> dict[str, str]:
    """{текст: где в коде}"""
    out: dict[str, str] = dict.fromkeys(WHOLE, "WHOLE") | dict.fromkeys(change_texts(), "changes.py")
    for p in sorted(APP.glob("*.py")):
        own, funcs, consts = module_of(p)
        for name, fn in own.items():
            if (p.name, name) in SKIP:
                continue
            if (p.name, name) in SHAPES:
                out.update({text: f"{p.name} {name}" for text in SHAPES[p.name, name]})
                continue
            ctx = _Fn(funcs, fn, consts)
            for expr in _texts_of(fn):
                for text in ctx.variants(expr):
                    # "!контейнера" - имя по умолчанию, вместо него код пишет "!<адрес>"
                    if CYR.search(text) and "!контейнера" not in text and not IMPOSSIBLE.search(text):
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


def refusal_texts() -> dict[str, str]:
    """Отказы API: HTTPException(detail) и ValueError полей (schemas.py). Окно показывает их как есть."""
    out = {net_guard.ADMIN_ONLY_TEXT: "net_guard.py", "Этот адрес проверять из панели нельзя: "
           + net_guard.FORBIDDEN_TEXT: "net_guard.py"}
    for p in [*sorted((APP / "api").glob("*.py")), *(APP / n for n in REFUSING)]:
        tree = ast.parse(p.read_text(encoding="utf-8"))
        # валидаторы - методы схем, отказы бывают и во вложенных функциях
        nodes = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        funcs = {n.name: n for n in nodes}
        for fn in nodes:
            if (p.name, fn.name) in FOR_AGENTS:
                continue
            ctx = _Fn(funcs, fn)
            for x in ast.walk(fn):
                if not isinstance(x, ast.Call):
                    continue
                name = getattr(x.func, "id", "")
                args = [k.value for k in x.keywords if k.arg == "detail"] + x.args[1:2] if name == "HTTPException" \
                    else x.args[:1] if name in ("ValueError", "TooManyRoutes") else []
                for text in (t for a in args for t in ctx.variants(a)):
                    if CYR.search(text) and not IMPOSSIBLE.search(text):
                        out.setdefault(text, f"{p.name}:{x.lineno} {fn.name}")
    return out


def _refusals(tmp_path, texts: dict[str, str]) -> dict:
    """Вывод frontend/tests/refusalText.check.ts: {"texts": переводы по порядку, "memo": ...}"""
    node = shutil.which("node")
    if not node or not CLI.exists():
        pytest.skip("нет node или node_modules фронта (npm ci в frontend)")
    src, out = tmp_path / "texts.json", tmp_path / "check.mjs"
    src.write_text(json.dumps(list(texts), ensure_ascii=False), encoding="utf-8")
    subprocess.run([node, str(CLI), "tests/refusalText.check.ts", "--format", "esm", "--platform", "node",
                    "--banner", "globalThis.localStorage={getItem(){return 'en'},setItem(){},removeItem(){}};",
                    "-o", str(out)], cwd=FRONT, check=True, capture_output=True)
    run = subprocess.run([node, str(out), str(src)], cwd=FRONT, check=True, capture_output=True, text=True,
                         encoding="utf-8")
    return json.loads(run.stdout)


def test_every_refusal_is_translated(tmp_path):
    texts = refusal_texts()
    for part in ("Монитор не найден", "Такой логин уже есть", "Сервер 5 уже есть в панели"):
        assert any(part in t for t in texts), part
    got = _refusals(tmp_path, texts)
    left = [f"{texts[ru]}: {ru}" for ru, en in zip(texts, got["texts"]) if CYR.search(en)]
    assert not left, "нет перевода в i18n.tsx или backendText.ts:\n" + "\n".join(left)
    # перевод запоминается, но не без конца: вкладка бывает открыта неделями
    assert got["memo"] == {"same": True, "bounded": True, "kept": 1}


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


def test_one_is_singular_and_notes_read_naturally(tmp_path):
    want = {
        "под не работает: shop/web-0 (CrashLoopBackOff, 1 рестарт)": "pod is not working: shop/web-0 (CrashLoopBackOff, 1 restart)",
        "1 рестарт за 5 мин": "1 restart in 5 min",
        "воркер mail (host) падает и поднимается: 1 перезапуск за 15 минут":
            "worker mail (host) keeps crashing: 1 restart in 15 minutes",
        "не установлено 1 обновление безопасности": "1 security update is not installed",
        "11 раз за сутки": "11 times a day",
        "1 раз за сутки": "once a day",
        "добавлен /etc/sudoers.d/bob (позже удален)": "added /etc/sudoers.d/bob (removed later)",
        "bob добавлен в группу sudo (позже убран)": "bob added to group sudo (removed from it later)",
        "новый пользователь bob (uid 1001, /bin/bash) (позже удален или больше не может войти)":
            "new user bob (uid 1001, /bin/bash) (later removed or cannot sign in any more)",
    }
    assert dict(zip(want, _refusals(tmp_path, dict.fromkeys(want, ""))["texts"])) == want
