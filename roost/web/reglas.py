"""Reglas: las de cada cuenta, las sugeridas y las aplicadas a correos anteriores."""

from __future__ import annotations

from roost import db as dbm
from roost.config import Settings, load_rules
from roost.suggest import suggestions
from roost.web.correos import past_text, suggestions_card
from roost.web.ui import e, page

SOURCES = {"manual": "manual", "learned": "aprendida"}


def rules_page(app, s: Settings, csrf, first: dict | None = None):
    first = first or {}
    parts = ["<h1>Reglas</h1><p class='note'>Se editan en config/rules/ y con <code>roost learn --apply</code>; "
             "desde el panel se añaden al clasificar a mano y con las sugeridas. Las manuales mandan sobre "
             "las aprendidas.</p>"]
    if ok := first.get("ok", ""):
        parts.append(f"<p class='msg ok' role='status'>{e(ok[:300])}</p>")
    if past_text(first.get("pasados", "")):
        parts.append("<p class='msg ok' role='status'>Aplicando la regla a sus correos anteriores en "
                     "segundo plano: el avance se ve abajo.</p>")
    if warn := first.get("aviso", ""):
        parts.append(f"<p class='msg error' role='alert'>{e(warn[:300])}</p>")
    if s.db_path.exists():
        db = dbm.connect(s.db_path)
        try:
            items = [x for a in s.accounts for x in suggestions(db, s, a.id)]
        finally:
            db.close()
        parts.append(suggestions_card(items, csrf, {}))
    if s.security_label:
        parts.append(f"<p class='note'>Seguridad activada: los correos cuyo asunto hable de un problema de "
                     f"seguridad van a <span class='chip'>{e(s.security_label)}</span> antes que cualquier regla.</p>")
    if jobs := app.backfill.jobs():
        badge = {"pendiente": "learned", "en curso": "manual", "hecho": "yes", "error": "no"}

        def result(j):
            if j.state == "error":
                return f"<span class='error'>{e(j.error)}</span>"
            if j.state == "hecho":
                return f"{j.changed} correo{'s' if j.changed != 1 else ''}"
            return "—"

        rows = "".join(
            f"<tr><td class='state'><span class='badge {badge[j.state]}'>{e(j.state)}</span></td>"
            f"<td>{e(j.account)}</td><td class='value'><code class='value'>{e(j.sender)}</code></td>"
            f"<td class='label'><span class='chip'>{e(j.label)}</span></td><td>{result(j)}</td></tr>"
            for j in jobs)
        parts.append("<div class='card jobs'><h2>Reglas aplicadas a correos anteriores</h2>"
                     "<p class='note'>En segundo plano, de una en una. Recarga para ver el avance. "
                     "Si el panel se reinicia, las pendientes siguen solas.</p>"
                     f"<div class='scroll'><table class='stack rules'><tr><th>Estado</th><th>Cuenta</th>"
                     f"<th>Remitente</th><th>Etiqueta</th><th>Correos</th></tr>{rows}</table></div></div>")
    for a in s.accounts:
        try:
            rules = load_rules(s, a.id)
        except Exception as ex:
            parts.append(f"<div class='card'><h2>{e(a.id)}</h2><p class='error'>{e(str(ex))}</p></div>")
            continue
        manual = sum(r.source == "manual" for r in rules)
        rows = "".join(f"<tr><td><span class='badge {e(r.source)}'>{e(SOURCES.get(r.source, r.source))}</span></td>"
                       f"<td>{e(r.kind)}</td><td class='value'><code class='value'>{e(r.value)}</code></td>"
                       f"<td class='label'><span class='chip'>{e(r.label)}</span></td></tr>" for r in rules)
        table = (f"<div class='scroll'><table class='stack rules'><tr><th>Origen</th><th>Tipo</th><th>Valor</th>"
                 f"<th>Etiqueta</th></tr>{rows}</table></div>" if rules else "<p class='note'>Sin reglas.</p>")
        parts.append(f"<div class='card'><h2>{e(a.id)} <span class='count'>{len(rules)}</span>"
                     f"<small>manuales: {manual} · aprendidas: {len(rules) - manual}</small></h2>{table}</div>")
    return page("Reglas", "".join(parts), csrf, active="/rules")
