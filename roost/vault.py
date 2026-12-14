"""Almacén de secretos cifrado en disco.

- La clave (config/secret.key) se genera en cada instalación con `roost init`.
- Los secretos (contraseñas de aplicación, tema de ntfy, hash de la contraseña
  del panel...) se guardan juntos en config/secrets.enc, cifrados con Fernet
  (AES-128-CBC + HMAC-SHA256, de la librería `cryptography`).

Límite honesto: la clave vive en la misma máquina que los datos cifrados. Esto
protege contra fugas accidentales (copiar config/ a un backup, a un issue, a
git...), no contra alguien con acceso de lectura a config/ en el propio equipo.
Ver docs/seguridad.md.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import secrets as _secrets
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken


class VaultError(Exception):
    pass


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    tmp.replace(path)


class Vault:
    def __init__(self, config_dir: Path):
        self.key_path = config_dir / "secret.key"
        self.data_path = config_dir / "secrets.enc"
        self.lock_path = config_dir / "secrets.lock"

    # --- clave ---
    def exists(self) -> bool:
        return self.key_path.exists()

    def create_key(self) -> bool:
        """Genera la clave si no existe. Devuelve True si la ha creado."""
        if self.key_path.exists():
            return False
        _write_private(self.key_path, Fernet.generate_key())
        return True

    def _fernet(self) -> Fernet:
        if not self.key_path.exists():
            raise VaultError("No hay clave de cifrado. Ejecuta `roost init`.")
        try:
            return Fernet(self.key_path.read_bytes().strip())
        except ValueError as e:
            raise VaultError("config/secret.key no es una clave válida") from e

    # --- lectura / escritura ---
    def load(self) -> dict:
        f = self._fernet()
        if not self.data_path.exists():
            return {}
        try:
            return json.loads(f.decrypt(self.data_path.read_bytes()))
        except InvalidToken as e:
            raise VaultError("No se puede descifrar config/secrets.enc con esta clave") from e

    def save(self, data: dict) -> None:
        """Escribe todo el almacén. Para modificarlo usa update(), set() o delete()."""
        token = self._fernet().encrypt(json.dumps(data, sort_keys=True).encode())
        _write_private(self.data_path, token)

    @contextlib.contextmanager
    def _lock(self):
        """Bloqueo exclusivo entre procesos (panel, worker y CLI comparten config/)."""
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def update(self, fn) -> dict:
        """Lee, aplica fn(datos) y guarda, todo bajo bloqueo: no se pierden escrituras."""
        with self._lock():
            d = self.load()
            fn(d)
            self.save(d)
            return d

    def get(self, name: str, default=None):
        return self.load().get(name, default)

    def set(self, name: str, value) -> None:
        self.update(lambda d: d.__setitem__(name, value))

    def delete(self, name: str) -> None:
        self.update(lambda d: d.pop(name, None))

    # --- nombres de los secretos ---
    @staticmethod
    def app_password_key(account_id: str) -> str:
        return f"account.{account_id}.app_password"

    def app_password(self, account_id: str) -> str:
        v = self.get(self.app_password_key(account_id))
        if not v:
            raise VaultError(f"Falta la contraseña de aplicación de '{account_id}'. "
                             f"Usa `roost account set-password {account_id}`.")
        return v

    def session_secret(self) -> bytes:
        d = self.load()
        if "web.session_secret" not in d:
            d = self.update(lambda d: d.setdefault("web.session_secret", _secrets.token_hex(32)))
        return bytes.fromhex(d["web.session_secret"])


# ---------- Contraseña del panel (hash scrypt, stdlib) ----------

_SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1, "dklen": 32}


def hash_password(password: str) -> str:
    salt = _secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    return f"scrypt${_SCRYPT['n']}${_SCRYPT['r']}${_SCRYPT['p']}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        algo, n, r, p, salt, dk = stored.split("$")
        if algo != "scrypt":
            return False
        calc = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt),
                              n=int(n), r=int(r), p=int(p), dklen=len(bytes.fromhex(dk)))
        return hmac.compare_digest(calc, bytes.fromhex(dk))
    except (ValueError, TypeError):
        return False
