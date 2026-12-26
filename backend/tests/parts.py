"""CI делит полный набор на части по отдельным машинам: KERVAX_TEST_PART=2/3 pytest берет файлы части 2.

Делятся файлы, по времени: от долгих к быстрым, каждый - в самую свободную часть. Время - в part_seconds.json,
важны только доли. Файл, которого там нет, считается средним, поэтому новый тест всегда попадает ровно в одну часть.

  python tests/parts.py --check 3            части вместе дают ровно тот же набор тестов, что прогон без деления
  python tests/parts.py --times report.xml   обновить part_seconds.json по отчету pytest --junitxml
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SECONDS = HERE / "part_seconds.json"


def split(names, seconds: dict, count: int) -> list[set[str]]:
    """Файлы names по count частям с близкой суммой времени. Ответ зависит только от имен и времени."""
    known = sorted(seconds[n] for n in names if n in seconds)
    usual = known[len(known) // 2] if known else 1
    parts, load = [set() for _ in range(count)], [0.0] * count
    for name in sorted(names, key=lambda n: (-seconds.get(n, usual), n)):
        i = load.index(min(load))
        parts[i].add(name)
        load[i] += seconds.get(name, usual)
    return parts


def files_of(part: str) -> set[str]:
    """Файлы части "2/3"."""
    m = re.fullmatch(r"([1-9]\d*)/([1-9]\d*)", part)
    if not m or int(m[1]) > int(m[2]):
        raise ValueError(f"KERVAX_TEST_PART={part}: нужно вида 2/3")
    names = [p.name for p in HERE.glob("test_*.py")]
    return split(names, json.loads(SECONDS.read_text(encoding="utf-8")), int(m[2]))[int(m[1]) - 1]


def collected(part: str = "") -> list[str]:
    env = {k: v for k, v in os.environ.items() if k not in ("KERVAX_TEST_PART", "PYTEST_ADDOPTS")}
    if part:
        env["KERVAX_TEST_PART"] = part
    r = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"],
                       cwd=HERE.parent, env=env, capture_output=True, text=True, encoding="utf-8")
    if r.returncode:
        raise SystemExit(f"pytest --collect-only {part}: код {r.returncode}\n{r.stdout[-3000:]}{r.stderr[-3000:]}")
    return [line for line in r.stdout.splitlines() if "::" in line and not line.startswith(" ")]


def check(count: int) -> int:
    whole, seen = collected(), []
    for i in range(1, count + 1):
        part = collected(f"{i}/{count}")
        print(f"part {i}/{count}: {len(part)} tests")
        seen += part
    print(f"together: {len(seen)}, the whole suite: {len(whole)}")
    if whole and sorted(seen) == sorted(whole):
        return 0
    lost, twice = sorted(set(whole) - set(seen)), sorted({t for t in seen if seen.count(t) > 1})[:20]
    print("the parts are not the whole suite; in none of them:", *lost[:20], "in several:", *twice, sep="\n  ")
    return 1


def times(report: str) -> int:
    import xml.etree.ElementTree as ET

    total: dict[str, float] = {}
    for case in ET.parse(report).getroot().iter("testcase"):
        name = case.get("classname", "").split(".")[1] + ".py"
        total[name] = total.get(name, 0) + float(case.get("time", 0))
    rows = [f'  "{n}": {max(1, round(t))}' for n, t in sorted(total.items())]
    SECONDS.write_text("{\n" + ",\n".join(rows) + "\n}\n", encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["--check", n]: raise SystemExit(check(int(n)))
        case ["--times", path]: raise SystemExit(times(path))
        case _: raise SystemExit(__doc__)
