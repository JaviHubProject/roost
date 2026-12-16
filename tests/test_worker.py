"""Worker: latido y estado de las cuentas (roost/health.py), avisos de fallos, IMAP IDLE, limpieza
y copia de seguridad diarias (roost/backup.py), y lo que el panel enseña de todo ello."""

import argparse
import tarfile
import threading
from datetime import datetime, timedelta, timezone

import pytest

from roost import backup, health
from roost import db as dbm
from roost.cli import cmd_health
from roost.config import ConfigError, parse_settings
from roost.vault import Vault
from roost.web.server import worker_notice
from roost.worker import IdleWatcher, Worker
from tests.fakegmail import FakeGmail, msg


def _settings(tmp_path, **general):
    raw = {"account": [{"id": "uno", "email": "uno@example.test"}, {"id": "dos", "email": "dos@example.test"}],
           "general": {"idle": False, "mode": "apply", **general}, "backup": {"enabled": False}}
    s = parse_settings(raw, tmp_path)
    s.config_dir.mkdir(parents=True, exist_ok=True)
    v = Vault(s.config_dir)
    v.create_key()
    v.set("ntfy.topic", "tema-de-prueba")
    return s


def _worker(s, boxes, fail=()):
    told = []

    def opener_factory(vault, timeout=60):
        def open_(acc):
            if acc.id in fail:
                raise OSError("sin red")
            return boxes[acc.id]
        return open_

    w = Worker(lambda: s, opener_factory, notify=lambda s_, v, title, body: told.append(title))
    return w, told


def _health(s):
    db = dbm.connect(s.db_path)
    try:
        return health.read(db, [a.id for a in s.accounts])
    finally:
        db.close()


def test_tick_beats_and_records_accounts(tmp_path):
    s = _settings(tmp_path)
    boxes = {"uno": FakeGmail([msg(1, "a@x.test")]), "dos": FakeGmail([])}
    w, _ = _worker(s, boxes)
    w.tick()
    h = _health(s)
    assert h.alive() and h.accounts["uno"].ok and h.accounts["dos"].ok and not h.accounts["uno"].fails


def test_failing_account_alerts_once_and_on_recovery(tmp_path):
    s = _settings(tmp_path, classify_every_minutes=1)
    boxes = {"uno": FakeGmail([]), "dos": FakeGmail([])}
    fail = {"uno"}
    w, told = _worker(s, boxes, fail)
    for _ in range(4):
        w.last["classify"] = -1e9  # que toque clasificar en cada vuelta
        w.tick()
    h = _health(s)
    assert h.accounts["uno"].fails == 4 and "sin red" in h.accounts["uno"].error and h.accounts["dos"].ok
    assert told == ["Roost: uno falla"]  # a la 3.ª vez, una sola
    fail.clear()
    w.last["classify"] = -1e9
    w.tick()
    assert told == ["Roost: uno falla", "Roost: uno vuelve a funcionar"] and _health(s).accounts["uno"].fails == 0


def test_no_alert_without_ntfy_topic(tmp_path):
    s = _settings(tmp_path)
    Vault(s.config_dir).delete("ntfy.topic")
    w, told = _worker(s, {"uno": FakeGmail([]), "dos": FakeGmail([])}, fail={"uno", "dos"})
    for _ in range(3):
        w.last["classify"] = -1e9
        w.tick()
    assert told == []


def test_new_mail_classifies_only_that_account(tmp_path):
    s = _settings(tmp_path)
    boxes = {"uno": FakeGmail([msg(1, "a@x.test")]), "dos": FakeGmail([msg(2, "b@x.test")])}
    opened = []
    w, _ = _worker(s, boxes)
    inner = w.opener_factory
    w.opener_factory = lambda vault, timeout=60: (lambda acc: (opened.append(acc.id), inner(vault)(acc))[1])
    w.tick()  # la primera vuelta clasifica todas
    opened.clear()
    w.last_account["uno"] = -1e9
    w.new_mail("uno")
    w.tick()
    assert opened == ["uno"]


def test_idle_watcher_calls_back_and_retries(tmp_path):
    g = FakeGmail([])
    g.new_mail = (False, True)  # una espera sin nada, otra con correo nuevo; después se corta
    seen = []
    done = threading.Event()

    def on_new(aid):
        seen.append(aid)

    s = _settings(tmp_path)
    w = IdleWatcher(s.accounts[0], lambda acc: g, on_new, seconds=1, backoff=0.05)
    orig = w._stop.wait

    def stop_after_error(t):
        w.stop()
        done.set()
        return orig(0)

    w._stop.wait = stop_after_error
    w.start()
    assert done.wait(5)
    w.join(5)
    assert seen == ["uno"] and g.selected == "INBOX" and g.readonly


def test_idle_watcher_gives_up_without_idle(tmp_path):
    g = FakeGmail([])
    g.idle = False
    s = _settings(tmp_path)
    w = IdleWatcher(s.accounts[0], lambda acc: g, lambda aid: None)
    w.start()
    w.join(5)
    assert w.unsupported and not w.is_alive()


def test_health_command(tmp_path, monkeypatch, capsys):
    s = _settings(tmp_path)
    (s.config_dir / "roost.toml").write_text('[[account]]\nid = "uno"\nemail = "uno@example.test"\n', encoding="utf-8")
    monkeypatch.setenv("ROOST_HOME", str(tmp_path))
    args = argparse.Namespace(max_age=900)
    assert cmd_health(args) == 1  # sin base de datos
    db = dbm.connect(s.db_path)
    health.beat(db, datetime.now(timezone.utc) - timedelta(hours=1))
    assert cmd_health(args) == 1
    health.beat(db)
    health.account_failed(db, "uno", "contraseña revocada")
    db.close()
    assert cmd_health(args) == 0
    assert "contraseña revocada" in capsys.readouterr().out


def test_panel_worker_notice(tmp_path):
    s = _settings(tmp_path)
    now = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
    assert "aún no ha dado señales" in worker_notice(s, health.WorkerHealth(), now)
    h = health.WorkerHealth(heartbeat=now - timedelta(hours=2))
    assert "no da señales desde" in worker_notice(s, h, now)
    h = health.WorkerHealth(heartbeat=now, accounts={
        "uno": health.AccountHealth(ok=now - timedelta(minutes=3)),
        "dos": health.AccountHealth(error="<b>mal</b>", error_at=now, fails=3)})
    text = worker_notice(s, h, now)
    assert "Worker activo · última clasificación hace 3 min" in text
    assert "dos: no se ha podido clasificar (3 veces seguidas" in text and "&lt;b&gt;" in text


# ---------- Copia de seguridad y limpieza ----------

def test_backup_without_key_and_prune(tmp_path):
    s = _settings(tmp_path)
    (s.rules_dir).mkdir(parents=True, exist_ok=True)
    (s.rules_dir / "uno.toml").write_text("# reglas\n", encoding="utf-8")
    db = dbm.connect(s.db_path)
    dbm.record(db, "uno", "1", "2026-12-14T08:00:00+00:00", "a@b.test", "Compras", "manual", 1)
    db.commit()  # abierta mientras se copia, como con el panel en marcha
    t0 = datetime(2026, 12, 16, 3, 30, tzinfo=timezone.utc)
    paths = [backup.make(s, now=t0 + timedelta(days=i)) for i in range(3)]
    db.close()
    with tarfile.open(paths[-1]) as tar:
        names = tar.getnames()
        dbdata = tar.extractfile("data/roost.db").read()
    assert "config/rules/uno.toml" in names and "config/secrets.enc" in names
    assert "config/secret.key" not in names
    assert dbdata.startswith(b"SQLite format 3")
    assert [p.name for p in backup.prune(paths[0].parent, 2)] == [paths[0].name]
    with tarfile.open(backup.make(s, tmp_path / "otra", with_key=True)) as tar:
        assert "config/secret.key" in tar.getnames()


def test_backup_due_once_a_day(tmp_path):
    s = _settings(tmp_path)
    early = datetime(2026, 12, 16, 2, 0, tzinfo=timezone.utc)
    late = datetime(2026, 12, 16, 4, 0, tzinfo=timezone.utc)
    assert not backup.due(s, None, early) and backup.due(s, None, late)
    assert not backup.due(s, "2026-12-16", late)


def test_daily_runs_backup_and_purge(tmp_path):
    s = _settings(tmp_path)
    s.backup_enabled, s.backup_time = True, "00:00"
    db = dbm.connect(s.db_path)
    dbm.record(db, "uno", "1", "2020-01-01T00:00:00+00:00", "a@b.test", "Viejo", "manual", 1)
    db.commit()
    w, _ = _worker(s, {})
    w.daily(s, db)
    assert db.execute("SELECT COUNT(*) FROM messages").fetchone() == (0,)
    assert len(list((s.data_dir / "backups").glob("roost-*.tar.gz"))) == 1
    w.daily(s, db)  # el mismo día no se repite
    assert len(list((s.data_dir / "backups").glob("roost-*.tar.gz"))) == 1
    db.close()


@pytest.mark.parametrize("raw,text", [
    ({"general": {"keep_days": 10}}, "keep_days"),
    ({"alerts": {"errors_after": -1}}, "errors_after"),
    ({"backup": {"time": "25:00"}}, "backup.time"),
    ({"backup": {"keep": 0}}, "backup_keep"),
])
def test_new_settings_validated(tmp_path, raw, text):
    with pytest.raises(ConfigError, match=text):
        parse_settings(raw, tmp_path)
