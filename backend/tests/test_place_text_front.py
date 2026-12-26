"""Подписи мест и короткие причины в английской панели: «контейнер X», «под ns/имя», «Redis, на хосте,
db 1», «не запускается, supervisor перестал его поднимать».

Подписи остаются в ответе API русскими: из тех же слов сложены ключи заглушек и порогов очередей. Их
переводит показ (frontend/src/backendText.ts placeText). Тексты собираются из исходников бэкенда, как в
test_problem_text_front.py: значения полей where, source, label, why и похожих. Новая подпись или причина
без перевода роняет тест."""

import ast
import json
import re
import shutil
import subprocess

import pytest

from app import backup_state
from tests.test_backup_text_front import CLI, FRONT
from tests.test_problem_text_front import APP, CYR, IMPOSSIBLE, _Fn, module_of

AGENT = FRONT.parent / "agent"
PLACES = ("where", "source", "label")
WHY = ("why", "note", "reason", "reasons", "hint", "what")
# "Сервисы": их подписи показывает только placeText
SERVICES = {"cron_watch.py", "fpm_pools.py", "gitlab.py", "gpu.py", "log_errors.py", "queue_watch.py", "web_certs.py",
            "workers.py"}
# (файл, функция): текст уходит в сообщения Telegram и в журнал, а не в поле панели
SKIP = {
    ("collector.py", "_server_conditions"), ("collector.py", "_evaluate_servers_serial"),
    ("collector.py", "flux_state"), ("collector.py", "kube_expiry_ctx"), ("expiry_snooze.py", "label"),
    ("custom_backups.py", "label"),  # часть строки "свой бэкап: ...", ее проверяет test_backup_text_front.py
    ("software.py", "advice"),  # название с числами вместо версий, пример - в WHOLE
}
WORDS = {"label", "_label", "where_text", "llm_where"}  # функции, которые возвращают саму подпись
# причины, которые код складывает из частей списком: сборщик на их месте видит число
WHOLE = [
    "наслаивается: идут 3 копии, самая старая 2 ч 5 мин, обычно до 4 мин",
    "висит 3 ч, обычно меньше минуты, съела 50 мин процессора",
    "240 строк с ошибками за час, обычно около 12 в час",
    "пропало то, что раньше бэкапилось: /srv/a, /srv/b (не смонтирован диск?)",
    "PHP 7.4, 8.0 и 8.1", "напрямую (без прокси)", "прокси работает · HTTP 204 · 35 мс",
]


def _collect() -> tuple[dict[str, str], dict[str, str]]:
    """({подпись места: где в коде}, {причина: где})"""
    places: dict[str, str] = {}
    why: dict[str, str] = dict.fromkeys([*WHOLE, *(t for _, t in backup_state._FAIL_SHORT)], "WHOLE")  # noqa: SLF001
    for p in [*sorted(APP.glob("*.py")), *sorted((APP / "api").glob("*.py"))]:
        own, funcs, consts = module_of(p)
        for name, fn in own.items():
            if (p.name, name) in SKIP:
                continue
            ctx = _Fn(funcs, fn, consts)
            found: list[tuple[str, ast.AST]] = []
            for x in ast.walk(fn):
                if isinstance(x, ast.Dict):
                    found += [(k.value, v) for k, v in zip(x.keys, x.values) if isinstance(k, ast.Constant)]
                elif isinstance(x, ast.Assign) and isinstance(x.targets[0], ast.Subscript) \
                        and isinstance(x.targets[0].slice, ast.Constant):
                    found.append((x.targets[0].slice.value, x.value))
                elif isinstance(x, ast.Return) and x.value is not None and name in WORDS:
                    found.append(("label", x.value))
                elif isinstance(x, ast.Return) and isinstance(x.value, ast.Tuple) and name == "trouble":
                    found.append(("why", x.value.elts[1]))  # workers: (уровень, что с программой)
            for key, expr in found:
                if key not in PLACES + WHY:
                    continue
                out = places if key in PLACES and p.name in SERVICES else why
                for text in ctx.variants(expr):
                    if CYR.search(text) and not IMPOSSIBLE.search(text):
                        out.setdefault(text, f"{p.name}:{expr.lineno} {name}")
    # брокеры, которых находит сам агент (RabbitMQ, Qdrant)
    for p in (AGENT / "main.go", AGENT / "qdrant.go"):
        for text in re.findall(r'\badd\((?:"\w+", )?"([^"]*[а-яё][^"]*)"\+', p.read_text(encoding="utf-8")):
            places.setdefault(text + "shop/app-1", p.name)
    return places, why


def _translate(tmp_path, places: list[str], why: list[str], mutes: tuple = ()) -> dict:
    node = shutil.which("node")
    if not node or not CLI.exists():
        pytest.skip("нет node или node_modules фронта (npm ci в frontend)")
    src, out = tmp_path / "texts.json", tmp_path / "check.mjs"
    src.write_text(json.dumps({"places": places, "why": why, "mutes": list(mutes)}, ensure_ascii=False), encoding="utf-8")
    subprocess.run([node, str(CLI), "tests/placeText.check.ts", "--format", "esm", "--platform", "node",
                    "--banner", "globalThis.localStorage={getItem(){return 'en'},setItem(){},removeItem(){}};",
                    "-o", str(out)], cwd=FRONT, check=True, capture_output=True)
    run = subprocess.run([node, str(out), str(src)], cwd=FRONT, check=True, capture_output=True, text=True,
                         encoding="utf-8")
    return json.loads(run.stdout)


def test_every_place_and_reason_is_translated(tmp_path):
    places, why = _collect()
    for part in ("на хосте, пул 5", "Redis, контейнер 5", ", таблица 5", "PHP на ноде", "под shop/app-1"):
        assert any(part in t for t in places), part
    for part in ("не запускается, pm2", "сервер бэкапов: ошибка TLS", "контейнер на паузе"):
        assert any(part in t for t in why), part
    got = _translate(tmp_path, list(places), list(why))
    left = [f"{places[ru]}: {ru}" for ru, en in zip(places, got["places"]) if CYR.search(en)]
    left += [f"{why[ru]}: {ru}" for ru, en in zip(why, got["why"]) if CYR.search(en)]
    assert not left, "нет перевода в backendText.ts или i18n.tsx:\n" + "\n".join(left)


def test_places_read_naturally(tmp_path):
    want = {
        "на хосте": "on the host",
        "контейнер web-01-app-1, пул www": "container web-01-app-1, pool www",
        "Redis, на хосте, db 1": "Redis, on the host, db 1",
        "PostgreSQL, контейнер pg, база app, таблица jobs_v2": "PostgreSQL, container pg, database app, table jobs_v2",
        "под shop/web (php)": "pod shop/web (php)",
        "на хосте (php)": "on the host (php)",
        "3 пода default/ingress-nginx-controller (controller)": "3 pods default/ingress-nginx-controller (controller)",
        "Supervisor, контейнер app-01-worker-1": "Supervisor, container app-01-worker-1",
        "example.com, www.example.com и еще 1": "example.com, www.example.com and 1 more",
        # имя базы - данные: переводится только то, что сказал бэкенд
        "PostgreSQL, на хосте, база заказы": "PostgreSQL, on the host, database заказы",
        "kubernetes": "kubernetes",
    }
    assert dict(zip(want, _translate(tmp_path, list(want), [])["places"])) == want


def test_mute_labels_show_the_place_in_english(tmp_path):
    """Место в подписи заглушки: ключ с ним остается прежним, переводится только показ"""
    want = {
        "gitlab:контейнер gitlab": "GitLab: container gitlab",
        "gitlab:git.example.test": "GitLab: git.example.test",
        "fpm:на хосте|www": "PHP-FPM pool: www (on the host)",
        "cron:контейнер web|artisan": "cron: artisan (container web)",
    }
    assert dict(zip(want, _translate(tmp_path, [], [], tuple(want))["mutes"])) == want
