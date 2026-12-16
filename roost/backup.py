"""Copias de seguridad de config/ y data/roost.db en un .tar.gz.

La base de datos se copia con la API de copia de SQLite (coherente aunque el panel o el worker
estén escribiendo). Por defecto la copia NO lleva la clave de cifrado (config/secret.key): sin
ella, los secretos de config/secrets.enc no se pueden leer, así que quien se haga con la copia
no ve tus contraseñas. Guarda la clave aparte (por ejemplo, en tu gestor de contraseñas); con
`--with-key` va dentro, y entonces la copia es tan delicada como la propia carpeta config/.

Restaurar (con Roost parado): descomprimir en la carpeta de Roost, que deja config/ y
data/roost.db en su sitio, y poner config/secret.key si la copia no la llevaba.
"""

from __future__ import annotations

import io
import os
import sqlite3
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from roost.config import Settings

PREFIX = "roost-"
SUFFIX = ".tar.gz"
SKIP = {"secrets.lock"}  # ficheros de trabajo, no datos
KEY = "secret.key"


def _db_bytes(path: Path) -> bytes:
    """Copia coherente de la base de datos (API de copia de SQLite), en memoria."""
    with tempfile.TemporaryDirectory() as tmp:
        dst_path = Path(tmp) / "roost.db"
        src = sqlite3.connect(path)
        dst = sqlite3.connect(dst_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        return dst_path.read_bytes()


def _add_bytes(tar: tarfile.TarFile, name: str, data: bytes, mtime: float) -> None:
    info = tarfile.TarInfo(name)
    info.size, info.mode, info.mtime = len(data), 0o600, int(mtime)
    tar.addfile(info, io.BytesIO(data))


def make(s: Settings, dest: Path | None = None, with_key: bool = False, now: datetime | None = None) -> Path:
    """Crea la copia en `dest` (por defecto data/backups) y devuelve su ruta."""
    now = now or datetime.now(timezone.utc)
    dest = dest or s.data_dir / "backups"
    dest.mkdir(parents=True, exist_ok=True)
    os.chmod(dest, 0o700)
    target = dest / f"{PREFIX}{now.astimezone(s.tz):%Y%m%d-%H%M%S}{SUFFIX}"
    fd, tmp_name = tempfile.mkstemp(prefix=".roost-", suffix=".tmp", dir=dest)
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        os.chmod(tmp, 0o600)
        with tarfile.open(tmp, "w:gz") as tar:
            for path in sorted(s.config_dir.rglob("*")) if s.config_dir.exists() else []:
                if not path.is_file() or path.name in SKIP or path.suffix == ".tmp":
                    continue
                if path.name == KEY and path.parent == s.config_dir and not with_key:
                    continue
                _add_bytes(tar, "config/" + path.relative_to(s.config_dir).as_posix(), path.read_bytes(),
                           path.stat().st_mtime)
            if s.db_path.exists():
                _add_bytes(tar, "data/roost.db", _db_bytes(s.db_path), now.timestamp())
        tmp.replace(target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return target


def prune(dest: Path, keep: int) -> list[Path]:
    """Borra las copias más antiguas y deja las `keep` más recientes. Devuelve las borradas."""
    copies = sorted(p for p in dest.glob(f"{PREFIX}*{SUFFIX}") if p.is_file())
    old = copies[:-keep] if keep > 0 else copies
    for p in old:
        p.unlink(missing_ok=True)
    return old


def due(s: Settings, last_date: str | None, now: datetime | None = None) -> bool:
    """Si toca la copia diaria: pasada la hora `backup.time` y sin copia hoy."""
    local = (now or datetime.now(timezone.utc)).astimezone(s.tz)
    return local.strftime("%H:%M") >= s.backup_time and last_date != local.date().isoformat()
