"""Cuentas: alta, contraseñas de aplicación, orden en el panel y estado de cada una."""

from __future__ import annotations

from datetime import datetime, timezone

from roost import db as dbm
from roost.config import Settings
from roost.vault import Vault
from roost.web.resumen import read_health
from roost.web.ui import ago, e, page

ACCOUNT_ORDER_KEY = "panel.account_order"  # en la tabla meta de data/roost.db: "id1,id2,..."


def order_accounts(s: Settings) -> Settings:
    """Pone s.accounts en el orden que eligió la persona en «Cuentas» (las que no estén en ese
    orden, al final y en el de config/roost.toml). Solo para el panel: no toca la configuración."""
    if len(s.accounts) < 2 or not s.db_path.exists():
        return s
    db = dbm.connect(s.db_path)
    try:
        saved = (dbm.get_meta(db, ACCOUNT_ORDER_KEY) or "").split(",")
    finally:
        db.close()
    rank = {aid: i for i, aid in enumerate(x for x in saved if x)}
    s.accounts = sorted(s.accounts, key=lambda a: rank.get(a.id, len(rank)))  # sorted es estable
    return s


def move_account(s: Settings, account_id: str, step: int) -> bool:
    """Sube (step=-1) o baja (+1) una cuenta en el orden del panel y lo guarda. False si no se movió."""
    ids = [a.id for a in s.accounts]  # ya ordenadas por order_accounts
    if account_id not in ids:
        return False
    i = ids.index(account_id)
    j = i + step
    if not 0 <= j < len(ids):
        return False
    ids[i], ids[j] = ids[j], ids[i]
    db = dbm.connect(s.db_path)
    try:
        dbm.set_meta(db, ACCOUNT_ORDER_KEY, ",".join(ids))
        db.commit()
    finally:
        db.close()
    return True


def accounts_page(s: Settings, vault, csrf, msg="", err="", where=None):
    """`where`: formulario que se envió ("add" o "password"); su mensaje va debajo de él."""
    def field(fid, text, control):
        return f"<div class='field'><label for='{fid}'>{e(text)}</label>{control}</div>"

    def notice(form):
        if where != form:
            return ""
        return ((f"<p class='msg ok'>{e(msg)}</p>" if msg else "")
                + (f"<p class='msg error'>{e(err)}</p>" if err else ""))

    def form(name, title, fields, button):
        return (f"<div class='card'><h2>{e(title)}</h2><form class='form' method='post' action='/accounts' data-cargando='Probando la conexión con Gmail…'>"
                f"<input type='hidden' name='csrf' value='{e(csrf)}'>"
                f"<input type='hidden' name='action' value='{name}'>{fields}"
                f"<button>{e(button)}</button></form>{notice(name)}</div>")

    def secrets(prefix):
        return (field(f"{prefix}-app", "Contraseña de aplicación (16 letras)",
                      f"<input id='{prefix}-app' type='password' name='app_password' autocomplete='off' required>")
                + field(f"{prefix}-panel", "Contraseña del panel",
                        f"<input id='{prefix}-panel' type='password' name='panel_password' "
                        f"autocomplete='current-password' required>"))

    def arrows(i, a):
        """Subir/bajar la cuenta en el orden del panel (Estadísticas la enseña en este orden)."""
        def btn(d, sym, text, off):
            return ("<button disabled aria-hidden='true' tabindex='-1'>" + sym + "</button>" if off else
                    f"<form method='post' action='/accounts/order' data-cargando='Guardando el orden…'>"
                    f"<input type='hidden' name='csrf' value='{e(csrf)}'>"
                    f"<input type='hidden' name='account' value='{e(a.id)}'>"
                    f"<input type='hidden' name='dir' value='{d}'>"
                    f"<button aria-label='{e(text)} {e(a.id)}' title='{e(text)}'>{sym}</button></form>")
        return (f"<td class='order'>{btn('up', '↑', 'Subir', i == 0)}"
                f"{btn('down', '↓', 'Bajar', i == len(s.accounts) - 1)}</td>")

    h = read_health(s)
    now = datetime.now(timezone.utc)

    def status(a) -> str:
        st = h.accounts.get(a.id)
        if st and st.fails:
            return f"<span class='badge no' title='{e(st.error[:200])}'>falla ({st.fails})</span>"
        if st and st.ok:
            return f"<small class='note'>{e(ago((now - st.ok).total_seconds()))}</small>"
        return "<small class='note'>—</small>"

    rows = "".join(
        f"<tr>{arrows(i, a) if len(s.accounts) > 1 else ''}<td>{e(a.id)}</td><td>{e(a.email)}</td><td>"
        + ("<span class='badge yes'>sí</span>" if vault.get(Vault.app_password_key(a.id))
           else "<span class='badge no'>NO</span>") + f"</td><td>{status(a)}</td></tr>"
        for i, a in enumerate(s.accounts))
    order_th = "<th>Orden</th>" if len(s.accounts) > 1 else ""
    options = "".join(f"<option value='{e(a.id)}'>{e(a.id)} · {e(a.email)}</option>" for a in s.accounts)
    add = form("add", "Añadir cuenta",
               field("add-id", "Id (minúsculas, números, - y _)",
                     "<input id='add-id' name='account' pattern='[a-z0-9][a-z0-9_\\-]{0,31}' required>")
               + field("add-email", "Correo de Gmail",
                       "<input id='add-email' type='email' name='email' required>")
               + secrets("add"), "Añadir y probar conexión")
    change = form("password", "Cambiar contraseña de aplicación",
                  field("pw-account", "Cuenta", f"<select id='pw-account' name='account'>{options}</select>")
                  + secrets("pw"), "Guardar y probar conexión") if s.accounts else ""
    loose = "" if where in ("add", "password") else notice(where)
    body = (
        "<h1>Cuentas</h1>" + loose
        + "<p class='note'>Crea la contraseña de aplicación en "
        "<a href='https://myaccount.google.com/apppasswords' rel='noreferrer'>myaccount.google.com/apppasswords</a> "
        "(necesita la verificación en dos pasos) y activa IMAP en Gmail. Se guarda cifrada. "
        "Hazlo conectado por Tailscale: por la LAN sin Tailscale viaja sin cifrar.</p>"
        + ("<p class='note'>Con ↑ y ↓ eliges en qué orden salen las cuentas en Resumen.</p>"
           if len(s.accounts) > 1 else "")
        +
        "<div class='card'><div class='scroll'><table class='striped'>"
        f"<thead><tr>{order_th}<th>Id</th><th>Correo</th><th>Contraseña</th><th>Clasificada</th></tr></thead>"
        f"<tbody>{rows}</tbody></table></div></div>"
        f"<div class='grid two'>{add}{change}</div>"
        "<p class='note'>Las cuentas nuevas empiezan sin reglas: aprende las suyas con "
        "<code>roost learn --apply</code> antes de usar el modo <code>apply</code>.</p>")
    return page("Cuentas", body, csrf, active="/accounts")
