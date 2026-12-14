"""Alta de cuentas y contraseñas de aplicación. Lo usan la CLI y el panel web."""

from __future__ import annotations

from roost.config import ACCOUNT_ID, ConfigError, Settings, load_settings, toml_str
from roost.vault import Vault


class AccountError(ValueError):
    """Dato de cuenta no válido. El mensaje se puede mostrar tal cual."""


def add_account(s: Settings, account_id: str, email: str) -> None:
    """Añade [[account]] a config/roost.toml. Si el resultado no es válido, deja el fichero como estaba."""
    if not ACCOUNT_ID.match(account_id):
        raise AccountError("id no válido: minúsculas, números, - y _ (máx. 32)")
    if ("@" not in email or len(email) > 254
            or any(c in email for c in '"\\ ') or any(ord(c) < 0x20 or ord(c) == 0x7F for c in email)):
        raise AccountError("email no válido")
    if any(a.id == account_id for a in s.accounts):
        raise AccountError(f"Ya existe la cuenta '{account_id}'")
    path = s.config_dir / "roost.toml"
    before = path.read_bytes()
    with path.open("a", encoding="utf-8") as f:
        f.write(f"\n[[account]]\nid = {toml_str(account_id)}\nemail = {toml_str(email)}\n")
    try:
        load_settings(s.base_dir)  # valida el resultado
    except ConfigError as ex:
        path.write_bytes(before)
        raise AccountError(f"No se pudo añadir: {ex}") from ex


def normalize_app_password(pw: str) -> tuple[str, str]:
    """Quita espacios (Google la muestra en grupos de 4). Devuelve (contraseña, aviso o "")."""
    pw = pw.replace(" ", "").strip()
    if not pw:
        raise AccountError("Falta la contraseña de aplicación")
    warn = "" if len(pw) == 16 and pw.isalpha() else \
        "Las contraseñas de aplicación de Google son 16 letras; se ha guardado igualmente."
    return pw, warn


def set_app_password(vault: Vault, account_id: str, pw: str) -> str:
    """Guarda cifrada la contraseña de aplicación. Devuelve el aviso de normalize_app_password."""
    pw, warn = normalize_app_password(pw)
    vault.set(Vault.app_password_key(account_id), pw)
    return warn
