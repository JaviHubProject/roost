import os
import shutil
import stat
import tomllib
from pathlib import Path

import pytest

from roost.classify import Rule
from roost.config import (ConfigError, load_rules, load_settings, parse_settings,
                          write_learned_rules)
from roost.vault import Vault, VaultError, hash_password, verify_password

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def home(tmp_path):
    (tmp_path / "config" / "rules").mkdir(parents=True)
    shutil.copy(ROOT / "examples" / "roost.example.toml", tmp_path / "config" / "roost.toml")
    return tmp_path


def test_example_config_loads(home):
    s = load_settings(home)
    assert s.accounts == []  # el ejemplo no trae cuentas
    assert s.mode == "simulate" and not s.apply


def test_cli_account_add(home, monkeypatch):
    from roost.cli import main
    monkeypatch.setenv("ROOST_HOME", str(home))
    assert main(["account", "add", "personal", "alguien@example.test"]) == 0
    assert main(["account", "add", "personal", "otra@example.test"]) == 2
    assert main(["account", "add", "Mal", "x@example.test"]) == 2
    assert main(["account", "add", "dos", 'x"@example.test']) == 2
    assert [a.id for a in load_settings(home).accounts] == ["personal"]


def test_example_rules_load(home):
    shutil.copy(ROOT / "examples" / "rules.example.toml", home / "config" / "rules" / "personal.toml")
    s = load_settings(home)
    rules = load_rules(s, "personal")
    assert len(rules) == 3 and all(r.source == "manual" for r in rules)


@pytest.mark.parametrize("raw", [
    {"account": [{"id": "Mayus", "email": "a@b.c"}]},
    {"account": [{"id": "a", "email": "a@b.c"}, {"id": "a", "email": "d@e.f"}]},
    {"account": [{"id": "a", "email": "nada"}]},
    {"general": {"mode": "yolo"}},
    {"general": {"timezone": "Marte/Olympus"}},
    {"digest": {"time": "25:00"}},
    {"web": {"allowed_networks": ["no-es-red"]}},
    {"general": {"lookback_days": 0}},
    {"general": {"max_per_run": "300"}},
])
def test_invalid_config(raw, tmp_path):
    with pytest.raises(ConfigError):
        parse_settings(raw, tmp_path)


def test_learned_rules_roundtrip_with_odd_characters(home):
    s = load_settings(home)
    rules = [Rule("address", 'a"b\\c@x.test', "Hogar/Calefacción", "learned")]
    p = write_learned_rules(s, "personal", rules)
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    with p.open("rb") as f:
        raw = tomllib.load(f)
    assert raw["rule"][0]["value"] == 'a"b\\c@x.test'
    loaded = load_rules(s, "personal")
    assert loaded == rules


def test_manual_rules_come_before_learned(home):
    s = load_settings(home)
    (home / "config" / "rules" / "personal.toml").write_text(
        '[[rule]]\nmatch="domain"\nvalue="x.test"\nlabel="Manual"\n')
    write_learned_rules(s, "personal", [Rule("address", "a@x.test", "Aprendida", "learned")])
    assert [r.source for r in load_rules(s, "personal")] == ["manual", "learned"]


def test_vault_roundtrip_and_permissions(tmp_path):
    v = Vault(tmp_path)
    assert v.create_key() is True
    assert v.create_key() is False
    v.set("account.personal.app_password", "abcd efgh")
    assert Vault(tmp_path).app_password("personal") == "abcd efgh"
    for p in (v.key_path, v.data_path):
        assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    assert b"abcd" not in v.data_path.read_bytes()


def test_vault_wrong_key_fails(tmp_path):
    v = Vault(tmp_path)
    v.create_key()
    v.set("x", "y")
    v.key_path.unlink()
    v.create_key()
    with pytest.raises(VaultError):
        v.load()


def test_vault_without_key_fails(tmp_path):
    with pytest.raises(VaultError):
        Vault(tmp_path).load()


def test_missing_app_password(tmp_path):
    v = Vault(tmp_path)
    v.create_key()
    with pytest.raises(VaultError):
        v.app_password("nadie")


def test_password_hash():
    h = hash_password("correcta caballo")
    assert h.startswith("scrypt$") and "correcta" not in h
    assert verify_password("correcta caballo", h)
    assert not verify_password("otra", h)
    assert not verify_password("x", None)
    assert not verify_password("x", "basura")
    assert hash_password("a") != hash_password("a")


def _writer(config_dir, worker, n):
    v = Vault(Path(config_dir))
    for i in range(n):
        v.set(f"w{worker}.{i}", "x")


def test_vault_concurrent_writers_do_not_lose_secrets(tmp_path):
    # Panel (session_secret) y CLI (secret set) pueden escribir a la vez:
    # ninguna escritura debe perderse.
    import multiprocessing as mp
    v = Vault(tmp_path)
    v.create_key()
    ctx = mp.get_context("fork")
    procs = [ctx.Process(target=_writer, args=(str(tmp_path), w, 15)) for w in range(6)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(30)
        assert p.exitcode == 0
    data = v.load()
    missing = [f"w{w}.{i}" for w in range(6) for i in range(15) if f"w{w}.{i}" not in data]
    assert missing == []


def test_cli_classify_days_and_max_override_only_this_run(home, monkeypatch):
    import roost.jobs
    from roost.cli import main
    monkeypatch.setenv("ROOST_HOME", str(home))
    assert main(["init"]) == 0
    assert main(["account", "add", "personal", "alguien@example.test"]) == 0
    seen = {}

    def fake_classify(s, account, db, opener, apply):
        seen.update(days=s.lookback_days, max=s.max_per_run, apply=apply)
        return roost.jobs.ClassifyReport(account.id)
    monkeypatch.setattr(roost.jobs, "classify_account", fake_classify)
    assert main(["classify", "--days", "365", "--max", "5000"]) == 0
    assert seen == {"days": 365, "max": 5000, "apply": False}
    s = load_settings(home)
    assert (s.lookback_days, s.max_per_run) == (1, 300)  # config/ intacta
    with pytest.raises(SystemExit):
        main(["classify", "--days", "0"])
