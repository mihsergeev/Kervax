"""agent-signing/release.py: версия релиза агента проверяется до сборки и подписи. Агент сравнивает
версии по числам через точку (versionNewer), "2.77-rc1" он прочел бы как 2.0, а "2.7.7" - как старше
2.77. Ничего не собирается и не подписывается: сборка и ключ подменены падающими заглушками."""
import importlib.util
import sys
from pathlib import Path

import pytest

SIGNING = Path(__file__).resolve().parents[2] / "agent-signing"


@pytest.fixture
def release(monkeypatch):
    monkeypatch.syspath_prepend(str(SIGNING))
    spec = importlib.util.spec_from_file_location("kervax_agent_release", SIGNING / "release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def forbidden(*_a, **_k):
        raise AssertionError("preflight, build or signing reached")

    for name in ("read_agent_version", "load_signing_key", "read_pubkey", "build_all"):
        monkeypatch.setattr(mod, name, forbidden)
    return mod


@pytest.mark.parametrize("version", ["2.77-rc1", "2.7.7", "2", "2.", ".77", "2.077", "02.77", "2,77",
                                     "2.7７", "v2.77-rc1"])
def test_bad_version_stops_before_build(release, monkeypatch, version):
    monkeypatch.setattr(sys, "argv", ["release.py", version])
    with pytest.raises(SystemExit) as e:
        release.main()
    assert "два числа через точку" in str(e.value.code)


@pytest.mark.parametrize("version", ["2.78", "v2.78", "1.8", "0.1", "10.0"])
def test_good_version_goes_to_preflight(release, monkeypatch, version):
    monkeypatch.setattr(sys, "argv", ["release.py", version])
    with pytest.raises(AssertionError, match="preflight"):
        release.main()
