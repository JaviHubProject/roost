"""Pruebas de install.sh: la etiqueta de fallback y la detección de primera instalación.

Se ejecuta el script real con bash. Para el flujo completo se usa un `docker`
falso en el PATH que reenvía `docker compose run web <orden>` a la CLI local.
"""

import os
import platform
import shutil
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from roost.config import load_settings

ROOT = Path(__file__).resolve().parent.parent
INSTALL = ROOT / "install.sh"
EXAMPLE = ROOT / "examples" / "roost.example.toml"
HEADER = "Etiqueta para correos sin regla"

pytestmark = pytest.mark.skipif(platform.system() != "Linux" or not shutil.which("bash"),
                                reason="install.sh es para Linux")


def configure(cfg: Path, first: int, answers: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", 'source "$1"; configure_fallback "$2" "$3"', "_", str(INSTALL), str(cfg), str(first)],
        input=answers, capture_output=True, text=True, timeout=30, check=True)


def toml(path: Path) -> dict:
    with path.open("rb") as f:
        return tomllib.load(f)


@pytest.fixture
def cfg(tmp_path):
    p = tmp_path / "roost.toml"
    shutil.copy(EXAMPLE, p)
    p.chmod(0o600)
    return p


# ---------- configure_fallback ----------

def test_first_install_asks_even_if_example_has_fallback(cfg):
    assert toml(cfg)["general"]["fallback_label"] == "Por revisar"  # el ejemplo ya la trae
    r = configure(cfg, 1, "\n")  # Enter: acepta el valor por defecto
    assert HEADER in r.stdout
    assert toml(cfg)["general"]["fallback_label"] == "Por revisar"


def test_first_install_custom_label_updates_fallback_and_ignore(cfg):
    configure(cfg, 1, "Bandeja|Otros & Más/Ñ\n")
    raw = toml(cfg)
    assert raw["general"]["fallback_label"] == "Bandeja|Otros & Más/Ñ"
    assert raw["learning"]["ignore_labels"] == ["Bandeja|Otros & Más/Ñ"]
    assert stat.S_IMODE(cfg.stat().st_mode) == 0o600
    # El resto del fichero queda igual
    before = EXAMPLE.read_text().splitlines()
    after = cfg.read_text().splitlines()
    changed = [i for i, (a, b) in enumerate(zip(before, after)) if a != b]
    assert len(before) == len(after) and len(changed) == 2


def test_invalid_answers_are_asked_again(cfg):
    r = configure(cfg, 1, '"mal"\n/mala\nmala/\nA//B\ncon\\barra\nBuena\n')
    assert r.stdout.count("no válida") == 5
    assert toml(cfg)["general"]["fallback_label"] == "Buena"


def test_reinstall_does_not_ask_if_fallback_is_set(cfg):
    before = cfg.read_text()
    r = configure(cfg, 0, "NoDeberíaLeerse\n")
    assert HEADER not in r.stdout
    assert cfg.read_text() == before


def test_reinstall_asks_if_fallback_is_empty(cfg):
    cfg.write_text(cfg.read_text().replace('fallback_label = "Por revisar"', 'fallback_label = ""'))
    r = configure(cfg, 0, "\n")
    assert HEADER in r.stdout
    assert toml(cfg)["general"]["fallback_label"] == "Por revisar"


# ---------- install.sh completo con docker falso ----------

FAKE_DOCKER = r'''#!/usr/bin/env bash
# docker falso: reenvía `docker compose run [opciones] web <orden>` a la CLI local.
[[ "$1" == "info" ]] && exit 0
[[ "$1 $2" == "compose version" || "$1 $2" == "compose build" ]] && exit 0
if [[ "$1 $2" == "compose up" ]]; then echo "up" >> "$FAKE_LOG"; exit 0; fi
if [[ "$1 $2" == "compose run" ]]; then
  shift 2
  while [[ "$1" == -* ]]; do shift; done
  shift  # servicio
  echo "run $*" >> "$FAKE_LOG"
  case "$*" in
    *panel-password*|*"account set-password"*)
      IFS= read -r line; printf '%s\n' "$line" | ROOST_HOME="$PWD" "$ROOST_PY" -m roost "$@" ;;
    *"secret set"*) ROOST_HOME="$PWD" "$ROOST_PY" -m roost "$@" ;;
    *) ROOST_HOME="$PWD" "$ROOST_PY" -m roost "$@" </dev/null ;;
  esac
  exit $?
fi
echo "docker falso: orden no soportada: $*" >&2
exit 1
'''


@pytest.fixture
def installer(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    shutil.copy(INSTALL, app / "install.sh")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "docker").write_text(FAKE_DOCKER)
    (bindir / "docker").chmod(0o755)
    log = tmp_path / "docker.log"
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "ROOST_PY": sys.executable,
           "FAKE_LOG": str(log), "PYTHONPATH": str(ROOT)}
    env.pop("SUDO_UID", None)
    env.pop("SUDO_GID", None)

    def run(answers: str):
        return subprocess.run(["bash", str(app / "install.sh")], input=answers, env=env,
                              capture_output=True, text=True, timeout=120)
    return app, run, log


def test_full_install_first_time_asks_fallback_then_not_again(installer):
    app, run, log = installer
    first = run("\n"                          # IP del panel: 127.0.0.1
                "\n"                          # puerto: 8080
                "Mi etiqueta\n"               # fallback (primera instalación)
                "n\n"                         # ¿añadir cuenta?
                "contraseña-de-prueba-larga\n"  # contraseña del panel
                "n\n"                         # ¿ntfy?
                "n\n")                        # ¿arrancar?
    assert first.returncode == 0, first.stdout + first.stderr
    assert HEADER in first.stdout
    s = load_settings(app)
    assert s.fallback_label == "Mi etiqueta"
    assert s.learn_ignore_labels == ["Mi etiqueta"]
    assert (app / "config" / "secret.key").exists()
    assert "run init" in log.read_text()
    config_after_first = (app / "config" / "roost.toml").read_text()

    second = run("n\n"   # ¿añadir cuenta?
                 "n\n"   # ya hay contraseña: ¿cambiarla?
                 "n\n"   # ¿ntfy?
                 "n\n")  # ¿arrancar?
    assert second.returncode == 0, second.stdout + second.stderr
    assert HEADER not in second.stdout
    assert (app / "config" / "roost.toml").read_text() == config_after_first


def test_sourcing_install_sh_does_not_run_it(tmp_path):
    r = subprocess.run(["bash", "-c", f'source "{INSTALL}"; type main configure_fallback >/dev/null; echo ok'],
                       cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert r.stdout.strip() == "ok" and not any(tmp_path.iterdir())
