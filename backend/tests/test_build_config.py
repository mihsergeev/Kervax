"""Сборка и запуск: контекст образа бэкенда, остановка базы и health в compose, токен в checkout.

Было: контекст образа бэкенда - весь корень репозитория без .dockerignore, и в сборку уходили .git,
data/ установки (база, бэкапы) и .env с секретами. База останавливалась за 10 с по умолчанию
и на большой базе добивалась SIGKILL, у backend в обычном режиме не было healthcheck, фронтенд не
получал DEPS_EPOCH и слой apk не обновлялся. actions/checkout оставлял токен в .git/config на
весь job.
Стало: backend/Dockerfile.dockerignore пускает только то, что берут COPY, db получает 120 с, health
backend как в compose.scale.yml, DEPS_EPOCH доходит до обоих образов, checkout без токена."""
import fnmatch
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


# --- backend/Dockerfile.dockerignore ---


def _ignore_rules() -> list[tuple[bool, str]]:
    rules = []
    for line in (ROOT / "backend/Dockerfile.dockerignore").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            rules.append((line.startswith("!"), line.lstrip("!")))
    return rules


def _included(path: str) -> bool:
    """Правила .dockerignore по порядку, последнее совпавшее решает; правило каталога - на все внутри."""
    keep = True
    parts = path.split("/")
    for negate, pattern in _ignore_rules():
        pattern = pattern.rstrip("/")
        prefixes = ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]
        if pattern.startswith("**/"):
            hit = any(fnmatch.fnmatchcase(p, pattern[3:]) for p in parts)
        else:
            hit = any(fnmatch.fnmatchcase(p, pattern) and p.count("/") == pattern.count("/") for p in prefixes)
        if hit:
            keep = negate
    return keep


def _copy_sources() -> list[str]:
    text = (ROOT / "backend/Dockerfile").read_text(encoding="utf-8")
    text = re.sub(r"\\\n\s*", " ", text)
    sources = []
    for line in text.splitlines():
        m = re.match(r"\s*COPY\s+(.*)$", line)
        if not m or "--from=" in m.group(1):
            continue
        sources += m.group(1).split()[:-1]
    return sources


def test_every_copy_source_of_the_backend_image_is_in_the_context():
    sources = _copy_sources()
    assert "backend/app" in sources and "agent/*.go" in sources and "agent-dist/" in sources
    for src in sources:
        src = src.rstrip("/")
        if src == "agent-dist":
            # каталог нужен и пустым, из него - только подписанный манифест
            assert all(_included(p) for p in ("agent-dist", "agent-dist/manifest.json", "agent-dist/manifest.sig"))
            continue
        files = sorted(p.relative_to(ROOT).as_posix() for p in ROOT.glob(src) if p.is_file()) \
            or sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / src).rglob("*") if p.is_file())
        assert files, src
        assert all(_included(f) for f in files if "__pycache__" not in f), (src, [f for f in files if not _included(f)])


@pytest.mark.parametrize("path", [
    ".git/config", ".env", "data/postgres/PG_VERSION", "data/heartbeat", "frontend/package.json",
    "backend/tests/conftest.py", "backend/.venv/bin/python", "backend/app/__pycache__/main.cpython-315.pyc",
    "agent-dist/kervax-agent-amd64", "agent/testdata/x", "docs/install.md", "ops/quickstart.sh",
])
def test_the_rest_of_the_tree_stays_out_of_the_context(path):
    assert not _included(path)


# --- compose.yml ---


class _ComposeLoader(yaml.SafeLoader):
    """Оверлеи compose пишут !reset и !override: значение под тегом здесь не нужно, ключ остается."""


_ComposeLoader.add_multi_constructor("!", lambda loader, suffix, node: None)


def _compose(name: str) -> dict:
    return yaml.load((ROOT / name).read_text(encoding="utf-8"), Loader=_ComposeLoader)["services"]


def test_database_gets_time_to_stop():
    grace = _compose("compose.yml")["db"]["stop_grace_period"]
    assert re.fullmatch(r"\d+s", grace) and int(grace[:-1]) >= 120


@pytest.mark.parametrize("name", sorted(p.name for p in ROOT.glob("compose*.yml") if "scale" not in p.name))
def test_backend_without_scale_has_no_health_check(name):
    # ops/agent-proxy-peers-sync.py принимает только health None или healthy: сразу после up -d
    # healthcheck дает starting, и обновление с KERVAX_AGENT_SOURCE_GUARD=1 уходит в откат
    assert "healthcheck" not in (_compose(name).get("backend") or {})
    assert "healthcheck" in _compose("compose.scale.yml")["backend"]
    # миграция большой базы идет до первого ответа: без запаса up -d не дождался бы и не запустил планировщик
    assert _compose("compose.scale.yml")["backend"]["healthcheck"]["start_period"] == "10m"


def test_both_images_get_the_week_of_os_packages():
    services = _compose("compose.yml")
    for name in ("backend", "frontend"):
        assert services[name]["build"]["args"]["DEPS_EPOCH"] == "${KERVAX_DEPS_EPOCH:-}", name
    assert services["frontend"]["build"]["context"] == "./frontend"
    for name in ("frontend/Dockerfile", "backend/Dockerfile"):
        assert "ARG DEPS_EPOCH=" in (ROOT / name).read_text(encoding="utf-8")


# --- GitHub Actions ---


@pytest.mark.parametrize("workflow", sorted(p.name for p in (ROOT / ".github/workflows").glob("*.yml")))
def test_checkout_does_not_keep_the_token(workflow):
    jobs = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text(encoding="utf-8"))["jobs"]
    checkouts = [step for job in jobs.values() for step in job.get("steps", [])
                 if str(step.get("uses", "")).startswith("actions/checkout@")]
    assert checkouts, workflow
    # ни один job не пушит через git: токен в .git/config не нужен никому после checkout
    assert all(step.get("with", {}).get("persist-credentials") is False for step in checkouts), workflow


def test_backend_tests_in_ci_do_not_skip_for_a_missing_tool():
    """Было: gawk, restic и busybox в CI не ставились, и если их нет в образе ubuntu-latest, тесты с
    skipif(not shutil.which(...)) пропускались молча. Стало: job backend их ставит, а прогон с
    KERVAX_REQUIRE_TOOLS=1 падает при отсутствии любой утилиты из conftest.REQUIRED_TOOLS."""
    from tests.conftest import REQUIRED_TOOLS

    job = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]["backend"]
    runs = "\n".join(str(step.get("run", "")) for step in job["steps"])
    tests = next(step for step in job["steps"] if str(step.get("run", "")).startswith("pytest "))
    assert tests.get("env", {}).get("KERVAX_REQUIRE_TOOLS") == "1"
    assert {"gawk", "restic", "busybox"} <= set(REQUIRED_TOOLS)
    install = re.search(r"apt-get install [^\n]*", runs)
    assert install and {"gawk", "mawk", "restic", "busybox"} <= set(install.group(0).split())
    assert runs.index("apt-get install") < runs.index(tests["run"])
    # gawk забирает alternatives awk у mawk: awk возвращается на mawk после установки, и прогон это проверяет
    back = runs.index("update-alternatives --set awk /usr/bin/mawk")
    assert runs.index("apt-get install") < back < runs.index(tests["run"])
    # зеркало apt, не ответившее один раз, не роняет job: update повторяется
    assert re.search(r"for i in 1 2 3; do sudo apt-get update[^\n]*&& break; sleep \d+; done", runs)


def test_ci_runs_every_part_of_the_suite():
    """Части - из матрицы, их число - в проверке, что вместе они дают весь набор: одно без другого не меняется."""
    job = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]["backend"]
    parts = [p for p in job["strategy"]["matrix"]["part"] if p != "checks"]
    assert parts == [f"{i}/{len(parts)}" for i in range(1, len(parts) + 1)]
    tests = next(step for step in job["steps"] if step.get("name") == "Tests")
    assert tests["env"]["KERVAX_TEST_PART"] == "${{ matrix.part }}"
    check = next(step for step in job["steps"] if step.get("name") == "Every test is in one part")
    assert check["run"] == f"python tests/parts.py --check {len(parts)}"


def test_parts_take_every_file_once_and_are_close_in_time():
    from tests import parts

    names = [f"test_{i}.py" for i in range(40)] + ["test_new.py"]
    seconds = {f"test_{i}.py": 1 + i * i % 90 for i in range(40)}
    out = parts.split(names, seconds, 3)
    assert sorted(n for p in out for n in p) == sorted(names)  # и новый файл без времени
    assert out == parts.split(names[::-1], seconds, 3)  # процессы xdist делят одинаково
    load = [sum(seconds.get(n, 0) for n in p) for p in out]
    assert max(load) - min(load) <= max(seconds.values())
    # настоящие файлы и записанное время
    real = [parts.files_of(f"{i}/3") for i in (1, 2, 3)]
    here = sorted(p.name for p in (ROOT / "backend/tests").glob("test_*.py"))
    assert sorted(n for p in real for n in p) == here
    for wrong in ("0/3", "4/3", "3", "a/b", "1/3 "):
        with pytest.raises(ValueError):
            parts.files_of(wrong)


def test_required_tools_cover_every_tool_the_tests_look_for():
    """Список conftest.REQUIRED_TOOLS собран руками: новая утилита в which(...) теста без строки в нем
    снова ушла бы в тихий skip. Имена берутся из кода тестов: which("x"), кортежи утилит рядом с which
    (TOOLS, for tool in (...)) и оболочки SHELLS."""
    from tests.conftest import NOT_REQUIRED_TOOLS, REQUIRED_TOOLS

    found: dict[str, str] = {}
    for path in sorted((ROOT / "backend/tests").glob("*.py")) + sorted((ROOT / "ops/tests").glob("*.py")):
        if path.resolve() == Path(__file__).resolve():
            continue  # здесь сами шаблоны поиска
        src = path.read_text(encoding="utf-8")
        names = re.findall(r"""which\(\s*["']([\w.+-]+)["']""", src)
        # which(t) в цикле: перебираемый кортеж (for t in (...)) или TOOLS, по которому идет цикл
        for var in set(re.findall(r"which\(\s*([a-z_]\w*)\s*\)", src)):
            loops = re.findall(rf"for\s+{var}\s+in\s+(\w+|\([^()]*\))", src)
            for loop in loops:
                if not loop.startswith("("):
                    tuple_ = re.search(rf"^{loop}\s*=\s*(\([^()]*\))", src, re.M)
                    loop = tuple_.group(1) if tuple_ else ""
                names += re.findall(r"""["']([\w.+-]+)["']""", loop)
        if "which(shell[0])" in src:
            m = re.search(r"SHELLS\s*=\s*\((.*?)\)\n", src)
            names += re.findall(r"""\[\s*["']([\w.+-]+)["']""", m.group(1))
        for name in names:
            found.setdefault(name, path.name)
    assert {"seq", "md5sum", "timeout", "dd", "cut", "tar", "busybox"} <= set(found)  # сам поиск работает
    missing = {n: f for n, f in found.items() if n not in REQUIRED_TOOLS and n not in NOT_REQUIRED_TOOLS}
    assert not missing, f"добавьте в REQUIRED_TOOLS или NOT_REQUIRED_TOOLS (tests/conftest.py): {missing}"
