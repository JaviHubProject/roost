"""Línea de órdenes: `roost <orden>`. Ejecuta `roost -h` para ver la ayuda."""

from __future__ import annotations

import argparse
import getpass
import logging
import shutil
import sys
from pathlib import Path

from roost import db as dbm
from roost.accounts import AccountError, add_account, set_app_password
from roost.config import (ConfigError, base_dir, learned_rules_path, load_rules, load_settings,
                          write_learned_rules)
from roost.imap import ImapError
from roost.notify import NotifyError, validate_topic
from roost.vault import Vault, VaultError, hash_password

ALLOWED_SECRETS = {"ntfy.topic", "ntfy.token"}
MIN_PANEL_PASSWORD = 12


def _examples_dir() -> Path:
    for d in (Path(__file__).resolve().parent.parent / "examples", base_dir() / "examples"):
        if (d / "roost.example.toml").exists():
            return d
    raise ConfigError("No encuentro examples/roost.example.toml (ejecuta desde la carpeta del repositorio)")


def _vault(s=None) -> Vault:
    return Vault((s.config_dir if s else base_dir() / "config"))


def _accounts(s, only):
    return [s.account(only)] if only else s.accounts


def _ask_secret(prompt: str) -> str:
    if not sys.stdin.isatty():
        return sys.stdin.readline().rstrip("\n")
    return getpass.getpass(prompt)


# ---------- órdenes ----------

def cmd_init(args) -> int:
    home = base_dir()
    cfg, data = home / "config", home / "data"
    for d in (cfg, cfg / "rules", data):
        d.mkdir(parents=True, exist_ok=True)
        d.chmod(0o700)
    target = cfg / "roost.toml"
    if not target.exists():
        shutil.copy(_examples_dir() / "roost.example.toml", target)
        target.chmod(0o600)
        print(f"Creado {target} a partir del ejemplo: edítalo con tus cuentas.")
    if Vault(cfg).create_key():
        print("Generada la clave de cifrado en config/secret.key (no la compartas ni la subas a git).")
    else:
        print("La clave de cifrado ya existía: no se toca.")
    return 0


def cmd_check(args) -> int:
    s = load_settings()
    v = _vault(s)
    secrets = v.load()
    print(f"Configuración OK · modo: {s.mode} · zona: {s.timezone}")
    for a in s.accounts:
        rules = load_rules(s, a.id)
        manual = sum(r.source == "manual" for r in rules)
        pw = "sí" if secrets.get(v.app_password_key(a.id)) else "NO"
        print(f"  {a.id:<16} {a.email:<32} contraseña: {pw:<3} reglas: {manual} manuales, "
              f"{len(rules) - manual} aprendidas")
    print(f"Panel: contraseña {'configurada' if secrets.get('web.password_hash') else 'SIN configurar'}")
    print(f"ntfy: tema {'configurado' if secrets.get('ntfy.topic') else 'sin configurar'}")
    return 0


def cmd_account_add(args) -> int:
    s = load_settings()
    try:
        add_account(s, args.account, args.email)
    except AccountError as e:
        print(e)
        return 2
    print(f"Cuenta '{args.account}' añadida. Ahora: roost account set-password {args.account}")
    return 0


def cmd_account_password(args) -> int:
    s = load_settings()
    a = s.account(args.account)
    pw = _ask_secret(f"Contraseña de aplicación de {a.email} (16 letras, se guarda cifrada): ")
    try:
        warn = set_app_password(_vault(s), a.id, pw)
    except AccountError as e:
        print(e)
        return 2
    if warn:
        print(f"Aviso: {warn}")
    print("Guardada.")
    return 0


def cmd_account_test(args) -> int:
    from roost.jobs import default_opener
    s = load_settings()
    opener = default_opener(_vault(s))
    ok = True
    for a in _accounts(s, args.account):
        try:
            with opener(a) as g:
                print(f"{a.id}: conexión correcta, {len(g.list_labels())} etiquetas/carpetas")
        except (ImapError, VaultError, OSError) as e:
            ok = False
            print(f"{a.id}: ERROR {e}")
    return 0 if ok else 1


def cmd_secret_set(args) -> int:
    if args.name not in ALLOWED_SECRETS:
        print(f"Secreto desconocido. Opciones: {', '.join(sorted(ALLOWED_SECRETS))}")
        return 2
    val = _ask_secret(f"Valor de {args.name}: ").strip()
    if args.name == "ntfy.topic":
        validate_topic(val)
    _vault().set(args.name, val)
    print("Guardado cifrado.")
    return 0


def cmd_secret_unset(args) -> int:
    _vault().delete(args.name)
    print("Borrado.")
    return 0


def cmd_panel_password(args) -> int:
    pw = _ask_secret(f"Nueva contraseña del panel (mín. {MIN_PANEL_PASSWORD} caracteres): ")
    if sys.stdin.isatty() and _ask_secret("Repítela: ") != pw:
        print("No coinciden.")
        return 1
    if len(pw) < MIN_PANEL_PASSWORD:
        print("Demasiado corta.")
        return 1
    v = _vault()
    v.set("web.password_hash", hash_password(pw))
    v.delete("web.session_secret")  # cierra todas las sesiones abiertas
    print("Contraseña del panel guardada (hash scrypt). Sesiones anteriores cerradas.")
    return 0


def cmd_classify(args) -> int:
    from roost.jobs import classify_account, default_opener
    s = load_settings()
    apply = s.apply if args.apply is None else args.apply
    if args.days is not None:
        s.lookback_days = args.days  # solo para esta ejecución; config/ no cambia
    if args.max is not None:
        s.max_per_run = args.max
    opener = default_opener(_vault(s))
    db = dbm.connect(s.db_path)
    rc = 0
    for a in _accounts(s, args.account):
        try:
            rep = classify_account(s, a, db, opener, apply)
        except (ImapError, VaultError, OSError, RuntimeError) as e:
            print(f"{a.id}: ERROR {e}")
            rc = 1
            continue
        print(f"== {a.id}: {rep.seen} correos · ya etiquetados {rep.already_labeled} · sin regla {rep.no_rule}")
        for label, n in rep.by_label.most_common():
            print(f"  {n:4}  {label}")
        if args.verbose:
            for sender, label, src in rep.details:
                print(f"     {sender} -> {label} ({src})")
    if not apply:
        print("(simulación: no se ha modificado nada en Gmail)")
    return rc


def cmd_learn(args) -> int:
    from roost.jobs import default_opener, learn_account
    s = load_settings()
    opener = default_opener(_vault(s))
    rc = 0
    for a in _accounts(s, args.account):
        try:
            result, per_label = learn_account(s, a, opener)
        except (ImapError, VaultError, OSError) as e:
            print(f"{a.id}: ERROR {e}")
            rc = 1
            continue
        print(f"== {a.id}: {sum(per_label.values())} correos leídos en {len(per_label)} etiquetas")
        print(f"  Reglas nuevas: {len(result.rules)}")
        for r in result.rules:
            print(f"    {r.value:<45} -> {r.label}")
        print(f"  Etiqueta y subetiqueta (se aprende la subetiqueta): {len(result.nested)}")
        if args.verbose:
            for sender, labels in result.nested.items():
                print(f"    {sender}: " + ", ".join(f"{l} ({n})" for l, n in labels.items()))
        print(f"  Remitentes en varias etiquetas (sin regla): {len(result.ambiguous)}")
        if args.verbose:
            for sender, labels in result.ambiguous.items():
                print(f"    {sender}: " + ", ".join(f"{l} ({n})" for l, n in labels.items()))
        print(f"  Con menos de {s.learn_min_messages} correos (sin regla): {len(result.too_few)}")
        print(f"  Ya cubiertos por una regla manual: {len(result.redundant)}")
        for sender, (learned, manual) in result.conflicts.items():
            print(f"  Conflicto: {sender} está en '{learned}' pero tu regla manual dice '{manual}'")
        if args.apply:
            p = write_learned_rules(s, a.id, result.rules,
                                    header=f"{len(result.rules)} reglas de {sum(per_label.values())} correos")
            print(f"  Escritas en {p.relative_to(s.base_dir)}")
    if not args.apply:
        print("(vista previa: usa --apply para guardar las reglas)")
    return rc


def cmd_rules(args) -> int:
    s = load_settings()
    for a in _accounts(s, args.account):
        rules = load_rules(s, a.id)
        print(f"== {a.id} ({len(rules)} reglas; aprendidas en {learned_rules_path(s, a.id).name})")
        for r in rules:
            print(f"  [{r.source[0]}] {r.kind:<7} {r.value:<45} -> {r.label}")
    return 0


def cmd_alerts(args) -> int:
    from roost.jobs import default_opener, run_alerts
    s = load_settings()
    v = _vault(s)
    db = dbm.connect(s.db_path)
    print(f"Alertas enviadas: {run_alerts(s, v, db, default_opener(v))}")
    return 0


def cmd_digest(args) -> int:
    from roost.jobs import digest_text, run_digest
    s = load_settings()
    db = dbm.connect(s.db_path)
    if args.dry_run:
        print(digest_text(s, db))
        return 0
    print(run_digest(s, _vault(s), db))
    return 0


def cmd_health(args) -> int:
    """Para el healthcheck del contenedor worker: 0 si ha dado señales hace poco, 1 si no."""
    from roost import health
    s = load_settings()
    if not s.db_path.exists():
        print("Sin data/roost.db: el worker aún no ha arrancado.")
        return 1
    db = dbm.connect(s.db_path)
    try:
        h = health.read(db, [a.id for a in s.accounts])
    finally:
        db.close()
    age = h.age()
    if age is None:
        print("El worker aún no ha dado señales.")
        return 1
    print(f"Última señal del worker hace {age:.0f} s.")
    for aid, a in h.accounts.items():
        if a.fails:
            print(f"  {aid}: {a.fails} fallo(s) seguido(s): {a.error}")
    return 0 if age <= args.max_age else 1


def cmd_backup(args) -> int:
    from roost import backup
    s = load_settings()
    path = backup.make(s, Path(args.output) if args.output else None, with_key=args.with_key)
    print(f"Copia guardada en {path}")
    if args.with_key:
        print("Lleva la clave de cifrado: guárdala donde guardarías tus contraseñas.")
    else:
        print("No lleva la clave de cifrado (config/secret.key): guárdala aparte o no podrás leer los secretos.")
    if args.keep:
        for old in backup.prune(path.parent, args.keep):
            print(f"Borrada la copia antigua {old.name}")
    return 0


def cmd_serve(args) -> int:
    from roost.web.server import serve
    return serve(load_settings(), host=args.host)


def cmd_worker(args) -> int:
    from roost.worker import run_forever
    return run_forever(load_settings)


# ---------- parser ----------

def _positive(v: str) -> int:
    n = int(v)
    if n < 1:
        raise argparse.ArgumentTypeError("debe ser un entero >= 1")
    return n


def build_parser() -> argparse.ArgumentParser:
    from roost import __version__
    p = argparse.ArgumentParser(prog="roost", description="Clasificador de correo de Gmail autoalojado.")
    p.add_argument("--version", action="version", version=f"roost {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="crea config/, data/ y la clave de cifrado").set_defaults(func=cmd_init)
    sub.add_parser("check", help="valida la configuración y muestra el estado").set_defaults(func=cmd_check)

    acc = sub.add_parser("account", help="contraseñas de aplicación y prueba de conexión")
    accs = acc.add_subparsers(dest="sub", required=True)
    x = accs.add_parser("add", help="añade una cuenta a config/roost.toml")
    x.add_argument("account")
    x.add_argument("email")
    x.set_defaults(func=cmd_account_add)
    x = accs.add_parser("set-password", help="guarda cifrada la contraseña de aplicación")
    x.add_argument("account")
    x.set_defaults(func=cmd_account_password)
    x = accs.add_parser("test", help="prueba el acceso IMAP")
    x.add_argument("account", nargs="?")
    x.set_defaults(func=cmd_account_test)

    sec = sub.add_parser("secret", help="otros secretos (ntfy.topic, ntfy.token)")
    secs = sec.add_subparsers(dest="sub", required=True)
    x = secs.add_parser("set")
    x.add_argument("name")
    x.set_defaults(func=cmd_secret_set)
    x = secs.add_parser("unset")
    x.add_argument("name")
    x.set_defaults(func=cmd_secret_unset)

    sub.add_parser("panel-password", help="fija la contraseña del panel web").set_defaults(func=cmd_panel_password)

    for name, func, hlp in (("classify", cmd_classify, "clasifica la bandeja de entrada"),
                            ("learn", cmd_learn, "aprende reglas de tus etiquetas"),
                            ("rules", cmd_rules, "muestra las reglas activas")):
        x = sub.add_parser(name, help=hlp)
        x.add_argument("--account", "-a")
        if name != "rules":
            x.add_argument("--verbose", "-v", action="store_true")
        x.set_defaults(func=func)
    cl = sub.choices["classify"]
    g = cl.add_mutually_exclusive_group()
    g.add_argument("--apply", dest="apply", action="store_true", default=None, help="etiqueta en Gmail")
    g.add_argument("--simulate", dest="apply", action="store_false", help="solo informa")
    cl.add_argument("--days", type=_positive, help="días hacia atrás (sustituye a general.lookback_days)")
    cl.add_argument("--max", type=_positive, help="máximo de correos por cuenta (sustituye a general.max_per_run)")
    sub.choices["learn"].add_argument("--apply", action="store_true", help="guarda las reglas aprendidas")

    sub.add_parser("alerts", help="revisa y envía alertas una vez").set_defaults(func=cmd_alerts)
    x = sub.add_parser("digest", help="envía el resumen diario ahora")
    x.add_argument("--dry-run", action="store_true", help="solo lo muestra")
    x.set_defaults(func=cmd_digest)
    x = sub.add_parser("serve", help="arranca el panel web")
    x.add_argument("--host", default="0.0.0.0")
    x.set_defaults(func=cmd_serve)
    sub.add_parser("worker", help="ejecuta las tareas programadas").set_defaults(func=cmd_worker)
    from roost.health import MAX_AGE
    x = sub.add_parser("health", help="comprueba que el worker da señales (healthcheck)")
    x.add_argument("--max-age", type=_positive, default=MAX_AGE, help=f"segundos sin señales tolerados ({MAX_AGE})")
    x.set_defaults(func=cmd_health)
    x = sub.add_parser("backup", help="copia de config/ y data/roost.db en data/backups")
    x.add_argument("--output", "-o", help="carpeta donde dejarla (por defecto data/backups)")
    x.add_argument("--with-key", action="store_true", help="incluye la clave de cifrado (config/secret.key)")
    x.add_argument("--keep", type=_positive, help="deja solo las N copias más recientes de esa carpeta")
    x.set_defaults(func=cmd_backup)
    return p


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (ConfigError, VaultError, NotifyError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
