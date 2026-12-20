"""Секреты панели не лежат в окружении контейнеров, quickstart не исполняет домен и адреса.

Было: KERVAX_JWT_SECRET, KERVAX_ADMIN_PASSWORD, пароль базы (в KERVAX_DB_URL и POSTGRES_PASSWORD) и
KERVAX_BACKUP_KEY шли в контейнеры переменными окружения, а его отдает docker inspect - и агенту на
хосте панели через socket-proxy (ему нужен inspect ради рестартов и health). quickstart писал .env
через sed "s|^K=.*|K=$V|": домен, --allow-ips или ответ api.ipify.org с | ; и флагом e выполнялись
от root. И печатал пароль админа при каждом обновлении.
Стало: compose secrets (файлы в /run/secrets из значений .env), бэкенд читает KERVAX_<ИМЯ>_FILE и
сам кладет пароль базы в URL; quickstart проверяет домен и адреса и пишет .env через awk ENVIRON."""
import os
import re
import shutil
from pathlib import Path

import pytest
import yaml
from sqlalchemy.engine import make_url

from app.config import Settings
from tests.test_install_release import QUICKSTARTS, _env_lines, _quickstart, _stub, posix

ROOT = Path(__file__).resolve().parents[2]
SECRETS = ("KERVAX_JWT_SECRET", "KERVAX_ADMIN_PASSWORD", "KERVAX_DB_PASSWORD", "KERVAX_BACKUP_KEY")


def _clean_env(monkeypatch):
    for k in list(os.environ):
        if k.startswith("KERVAX_"):
            monkeypatch.delenv(k)


# --- бэкенд: KERVAX_<ИМЯ>_FILE ---

def test_file_wins_over_the_variable_and_loses_its_newline(monkeypatch, tmp_path, caplog):
    _clean_env(monkeypatch)
    (tmp_path / "jwt").write_text("from-file-0123456789abcdef0123456789\n")
    monkeypatch.setenv("KERVAX_JWT_SECRET_FILE", str(tmp_path / "jwt"))
    monkeypatch.setenv("KERVAX_JWT_SECRET", "from-env-fixture")
    assert Settings().jwt_secret == "from-file-0123456789abcdef0123456789"
    # обе сразу - ошибка конфигурации, о ней сказано, значение в лог не попадает
    assert "KERVAX_JWT_SECRET_FILE" in caplog.text and "from-env-fixture" not in caplog.text


def test_missing_file_is_not_set(monkeypatch, tmp_path):
    # compose не создает файл секрета с пустым значением: пустой KERVAX_BACKUP_KEY - это "не задан"
    _clean_env(monkeypatch)
    monkeypatch.setenv("KERVAX_BACKUP_KEY_FILE", str(tmp_path / "absent"))
    assert Settings().backup_key == ""
    monkeypatch.setenv("KERVAX_BACKUP_KEY", "plain-variable-fixture")
    assert Settings().backup_key == "plain-variable-fixture"


def test_unreadable_file_stops_the_start(monkeypatch, tmp_path):
    _clean_env(monkeypatch)
    monkeypatch.setenv("KERVAX_JWT_SECRET_FILE", str(tmp_path))  # каталог, а не файл
    with pytest.raises(RuntimeError, match="KERVAX_JWT_SECRET_FILE"):
        Settings()


def test_plain_variables_still_work(monkeypatch):
    # свой compose или kubernetes без *_FILE: как раньше
    _clean_env(monkeypatch)
    monkeypatch.setenv("KERVAX_DB_URL", "postgresql+asyncpg://" + "kervax:pw-in-url" + "@db:5432/kervax")
    monkeypatch.setenv("KERVAX_ADMIN_PASSWORD", "fixture-admin-password")
    s = Settings()
    assert make_url(s.db_url).password == "pw-in-url" and s.admin_password == "fixture-admin-password"


def test_db_password_goes_into_the_url(monkeypatch, tmp_path):
    _clean_env(monkeypatch)
    (tmp_path / "pw").write_text("p@ss/w:rd%#")
    monkeypatch.setenv("KERVAX_DB_URL", "postgresql+asyncpg://kervax@db:5432/kervax")
    monkeypatch.setenv("KERVAX_DB_PASSWORD_FILE", str(tmp_path / "pw"))
    url = make_url(Settings().db_url)
    assert (url.username, url.password, url.host, url.database) == ("kervax", "p@ss/w:rd%#", "db", "kervax")
    # пароль в самом URL важнее: свой оверлей с URL внешней базы, а compose все равно передает
    # KERVAX_DB_PASSWORD_FILE своей; sqlite пароля не знает и не трогается
    monkeypatch.setenv("KERVAX_DB_URL", "postgresql+asyncpg://" + "kervax:own-external" + "@pg.example.com:5432/kervax")
    url = make_url(Settings().db_url)
    assert (url.password, url.host) == ("own-external", "pg.example.com")
    monkeypatch.setenv("KERVAX_DB_URL", "sqlite+aiosqlite:///./data/x.db")
    assert Settings().db_url == "sqlite+aiosqlite:///./data/x.db"


# --- compose: в environment нет значений секретов, каждый *_FILE смонтирован ---

def _yaml(name: str) -> dict:
    class Loader(yaml.SafeLoader):
        pass
    Loader.add_multi_constructor("!", lambda loader, suffix, node: None)
    return yaml.load((ROOT / name).read_text(encoding="utf-8"), Loader=Loader)


@pytest.mark.parametrize("name", sorted(p.name for p in ROOT.glob("compose*.yml")))
def test_compose_passes_no_secret_value_through_the_environment(name):
    top = _yaml("compose.yml")["secrets"]
    assert {k: v["environment"] for k, v in top.items()} == {
        "kervax_db_password": "KERVAX_DB_PASSWORD", "kervax_jwt_secret": "KERVAX_JWT_SECRET",
        "kervax_admin_password": "KERVAX_ADMIN_PASSWORD", "kervax_backup_key": "KERVAX_BACKUP_KEY"}
    for svc_name, svc in (_yaml(name).get("services") or {}).items():
        env = (svc or {}).get("environment") or {}
        for key, value in env.items():
            for secret in SECRETS:
                assert not re.search(r"\$\{" + secret + r"[:}-]", str(value)), (name, svc_name, key)
            if key.endswith("_FILE"):
                target = str(value).removeprefix("/run/secrets/")
                assert target in top and target in svc["secrets"], (name, svc_name, key)


# --- quickstart ---

@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("args", [
    ["--domain", "x;id>proof;true|e;#.sslip.io"],
    ["--domain", "panel.example.test\nKERVAX_ADMIN_PASSWORD_RESET=1"],
    ["--allow-ips", "203.0.113.10|e id>proof;#"],
    ["--allow-ips", "203.0.113.10\nKERVAX_ADMIN_PASSWORD_RESET=1"],
])
def test_quickstart_refuses_a_domain_or_address_that_is_not_one(name, args, tmp_path):
    r, d, log = _quickstart(name, tmp_path, args)
    assert r.returncode != 0 and not (d / ".env").exists() and " up -d" not in log, r.stdout
    assert not list(tmp_path.rglob("proof"))


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_does_not_take_a_forged_ipify_answer(name, tmp_path):
    _quickstart(name, tmp_path, ["--no-such-flag"])    # только ради заглушек в bin/
    b = tmp_path / "bin"
    _stub(b, "curl", 'case "$*" in *api.ipify.org*) printf "x;id>proof;true|e;#" ;; *api/health*) printf 200 ;; '
                     '*) exit 7 ;; esac\n')
    _stub(b, "ip", "exit 1\n")
    r, d, log = _quickstart(name, tmp_path, ["--domain", ""])
    assert r.returncode != 0 and "--domain" in r.stderr and not (d / ".env").exists(), r.stdout
    assert not list(tmp_path.rglob("proof"))
    # ответ, который и правда адрес, берется как раньше
    _stub(b, "curl", 'case "$*" in *api.ipify.org*) printf 203.0.113.7 ;; *api/health*) printf 200 ;; '
                     '*) exit 7 ;; esac\n')
    r, d, log = _quickstart(name, tmp_path, ["--domain", ""])
    assert r.returncode == 0, r.stdout + r.stderr
    assert _env_lines(d, "KERVAX_DOMAIN") == ["KERVAX_DOMAIN=203.0.113.7.sslip.io"]
    assert _env_lines(d, "KERVAX_PANEL_URL") == ["KERVAX_PANEL_URL=https://203.0.113.7.sslip.io"]


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_writes_env_values_verbatim_and_prints_the_password_once(name, tmp_path):
    b = tmp_path / "bin"
    _quickstart(name, tmp_path, ["--no-such-flag"])    # только ради заглушек в bin/
    # символы, которые sed "s|..|$2|" понимал по-своему: & - найденная строка, \ и |
    _stub(b, "openssl", "printf '%s\\n' 'a&b\\c|d/e'\n")
    r, d, _ = _quickstart(name, tmp_path, ["--allow-ips", "203.0.113.10 2001:db8::/32"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert _env_lines(d, "KERVAX_JWT_SECRET") == ["KERVAX_JWT_SECRET=a&b\\c|d/e"]
    assert _env_lines(d, "KERVAX_ALLOW_IPS") == ["KERVAX_ALLOW_IPS=203.0.113.10 2001:db8::/32"]
    assert oct((d / ".env").stat().st_mode & 0o777) == "0o600" and not (d / ".env.new").exists()
    assert "a&b\\c|d/e" in r.stdout    # первая установка: пароль показан
    r, d, _ = _quickstart(name, tmp_path, [])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "a&b\\c|d/e" not in r.stdout + r.stderr and "KERVAX_ADMIN_PASSWORD" in r.stdout


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("version,ok", [("2.23.0", False), ("v2.17.3", False), ("2.23.1", True),
                                        ("2.40.3+ds1-0ubuntu1", True), ("", True)])
def test_quickstart_needs_compose_with_environment_secrets(name, version, ok, tmp_path):
    b = tmp_path / "bin"
    _quickstart(name, tmp_path, ["--no-such-flag"])    # только ради заглушек в bin/
    shutil.move(b / "docker", b / "docker-stub")
    _stub(b, "docker", f'[ "$*" = "compose version --short" ] && {{ echo "{version}"; exit 0; }}\n'
                       f'exec "{(b / "docker-stub").as_posix()}" "$@"\n')
    r, d, log = _quickstart(name, tmp_path, [])
    if ok:
        assert r.returncode == 0, r.stdout + r.stderr
    else:
        assert r.returncode != 0 and "2.23.1" in r.stderr and "git clone" not in log, r.stdout


def _set_line(d: Path, key: str, line: str | None) -> None:
    """Строка key=... в .env установки: заменить на line или убрать (None)."""
    rows = [x for x in (d / ".env").read_bytes().split(b"\n") if not x.startswith(key.encode() + b"=")]
    if line is not None:
        rows.insert(0, line.encode())
    (d / ".env").write_bytes(b"\n".join(rows))


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_upgrade_adds_a_missing_backup_key_line_in_place(name, tmp_path):
    # установки до 1.8.27: строки KERVAX_BACKUP_KEY нет, а compose без нее не стартует
    r, d, _ = _quickstart(name, tmp_path, [])
    assert r.returncode == 0, r.stdout + r.stderr
    _set_line(d, "KERVAX_BACKUP_KEY", None)
    (d / ".env").write_bytes((d / ".env").read_bytes().rstrip(b"\n"))   # и без перевода строки в конце
    before = (d / ".env").read_text()
    r, d, _ = _quickstart(name, tmp_path, [])
    assert r.returncode == 0, r.stdout + r.stderr
    after = (d / ".env").read_text()
    assert _env_lines(d, "KERVAX_BACKUP_KEY") == ["KERVAX_BACKUP_KEY="]
    # дописана одна строка, остальное как было (quickstart и раньше правил .env через sed -i, inode
    # здесь не сохраняется; deploy-remote дописывает на месте)
    assert after == before + "\nKERVAX_BACKUP_KEY=\n"
    assert oct((d / ".env").stat().st_mode & 0o777) == "0o600"
    r, d, _ = _quickstart(name, tmp_path, [])
    assert r.returncode == 0 and _env_lines(d, "KERVAX_BACKUP_KEY") == ["KERVAX_BACKUP_KEY="]


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("key", ["KERVAX_JWT_SECRET", "KERVAX_ADMIN_PASSWORD", "KERVAX_DB_PASSWORD"])
def test_quickstart_upgrade_stops_early_without_a_secret_line(name, key, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, [], tags=["v1.9.9"])
    assert r.returncode == 0, r.stdout + r.stderr
    _set_line(d, key, None)
    r, d, log = _quickstart(name, tmp_path, [])
    assert r.returncode != 0 and key in r.stderr
    # раньше, чем файлы панели переключены на новый выпуск
    assert "checkout" not in log and "fetch" not in log and " up -d" not in log


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_upgrade_takes_the_domain_from_env_loosely(name, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, [])
    assert r.returncode == 0, r.stdout + r.stderr
    warn = "WARNING: KERVAX_DOMAIN" if name == "quickstart.sh" else "ВНИМАНИЕ: KERVAX_DOMAIN"
    # кавычки и CR редактора из Windows - просто очищаются
    _set_line(d, "KERVAX_DOMAIN", 'KERVAX_DOMAIN="panel.example.test"\r')
    r, d, log = _quickstart(name, tmp_path, ["--domain", ""])
    assert r.returncode == 0 and warn not in r.stdout, r.stdout + r.stderr
    assert "https://panel.example.test/api/health" in log
    # остальное странное (несколько имен, wildcard, даже символы оболочки) - предупреждение, не отказ,
    # и ни во что не исполняется: .env при обновлении не переписывается
    for value in ("a.example.test,b.example.test", "*.example.test", "x;id>proof;true|e;#"):
        _set_line(d, "KERVAX_DOMAIN", "KERVAX_DOMAIN=" + value)
        r, d, _ = _quickstart(name, tmp_path, ["--domain", ""])
        assert r.returncode == 0 and warn in r.stdout, r.stdout + r.stderr
        assert _env_lines(d, "KERVAX_DOMAIN") == ["KERVAX_DOMAIN=" + value]
    assert not list(tmp_path.rglob("proof"))
    # строго проверяется только то, что пришло в --domain
    r, d, _ = _quickstart(name, tmp_path, ["--domain", "a.example.test,b.example.test"])
    assert r.returncode != 0
