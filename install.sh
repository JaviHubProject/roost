#!/usr/bin/env bash
# Instalador de Roost para Linux. Ejecútalo desde la carpeta del repositorio:
#   ./install.sh
# Es seguro volver a ejecutarlo: no borra ni sobrescribe la clave ni los secretos.
set -euo pipefail

say()  { printf '\n\033[1m%s\033[0m\n' "$*"; }
warn() { printf '\033[33m%s\033[0m\n' "$*"; }
die()  { printf '\033[31mError: %s\033[0m\n' "$*" >&2; exit 1; }
ask()  { local p="$1" d="${2:-}" r; read -r -p "$p${d:+ [$d]}: " r; echo "${r:-$d}"; }
confirm() { local r; r=$(ask "$1 (s/n)" "${2:-n}"); [[ "$r" =~ ^[sSyY] ]]; }

# Pregunta la etiqueta de fallback. Siempre en la primera instalación (aunque el
# ejemplo ya traiga una); después, solo si ha quedado vacía.
#   configure_fallback <ruta de roost.toml> <1 si es primera instalación, 0 si no>
configure_fallback() {
  local cfg="$1" first="$2" current fb tmp
  current=$(sed -n 's/^fallback_label = "\([^"]*\)".*/\1/p' "$cfg" | head -1)
  if [[ "$first" != "1" && -n "$current" ]]; then
    return 0
  fi
  say "Etiqueta para correos sin regla"
  echo "En modo apply, los correos que no encajen en ninguna regla recibirán esta etiqueta."
  while :; do
    fb=$(ask "Etiqueta" "${current:-Por revisar}")
    if [[ -z "$fb" || "$fb" == *'"'* || "$fb" == *'\'* || "$fb" == /* || "$fb" == */ || "$fb" == *//* ]]; then
      warn "Etiqueta no válida (sin comillas ni \\, sin / al principio o al final)."
      continue
    fi
    break
  done
  # awk en vez de sed: la etiqueta puede contener | & / sin necesidad de escaparla.
  tmp=$(mktemp)
  awk -v fb="$fb" -v cur="$current" '
    !d1 && /^fallback_label = "/ {
      sub(/^fallback_label = "[^"]*"/, ""); $0 = "fallback_label = \"" fb "\"" $0; d1 = 1
    }
    cur != "" && index($0, "ignore_labels = [\"" cur "\"]") == 1 {
      $0 = "ignore_labels = [\"" fb "\"]" substr($0, length("ignore_labels = [\"" cur "\"]") + 1)
    }
    { print }' "$cfg" > "$tmp"
  cat "$tmp" > "$cfg"   # conserva los permisos del fichero original
  rm -f "$tmp"
  echo "Guardado: fallback_label = \"$fb\" (nunca se aprenden reglas de esta etiqueta)."
}

main() {
  cd "$(dirname "$0")"

  [[ "$(uname -s)" == "Linux" ]] || die "Este instalador es para Linux."
  command -v docker >/dev/null || die "No encuentro Docker. Instálalo: https://docs.docker.com/engine/install/"
  docker compose version >/dev/null 2>&1 || die "Falta el plugin 'docker compose' (v2)."
  docker info >/dev/null 2>&1 || die "No puedo hablar con Docker. ¿Está arrancado? ¿Tu usuario tiene permiso?"

  # --- Usuario con el que corren los contenedores (dueño de config/ y data/) ---
  RUID="${SUDO_UID:-$(id -u)}"
  RGID="${SUDO_GID:-$(id -g)}"
  if [[ "$RUID" == "0" ]]; then
    RUID=1000; RGID=1000
    warn "Ejecutando como root: los contenedores usarán el UID 1000, no root."
  fi

  mkdir -p config/rules data
  chmod 700 config config/rules data
  if [[ "$(id -u)" == "0" ]]; then chown -R "$RUID:$RGID" config data; fi

  # --- Dónde escucha el panel ---
  if [[ ! -f .env ]]; then
    say "Acceso al panel web"
    LAN_IP=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<NF;i++) if($i=="src") print $(i+1)}' | head -1 || true)
    TS_IP=$(command -v tailscale >/dev/null && tailscale ip -4 2>/dev/null | head -1 || true)
    echo "  1) Solo este equipo (127.0.0.1)"
    [[ -n "$LAN_IP" ]] && echo "  2) Red local: $LAN_IP"
    [[ -n "$TS_IP" ]]  && echo "  3) Tailscale: $TS_IP"
    echo "  4) Otra IP"
    opt=$(ask "Elige" "1")
    case "$opt" in
      2) BIND="$LAN_IP" ;;
      3) BIND="$TS_IP" ;;
      4) BIND=$(ask "IP en la que escuchar") ;;
      *) BIND="127.0.0.1" ;;
    esac
    [[ -n "$BIND" ]] || die "IP vacía."
    [[ "$BIND" == "0.0.0.0" ]] && warn "0.0.0.0 expone el panel en TODAS las interfaces. Lee docs/seguridad.md."
    PORT=$(ask "Puerto" "8080")
    TZV=$(cat /etc/timezone 2>/dev/null || timedatectl show -p Timezone --value 2>/dev/null || echo UTC)
    umask 077
    cat > .env <<EOF
ROOST_UID=$RUID
ROOST_GID=$RGID
ROOST_BIND=$BIND
ROOST_PORT=$PORT
TZ=$TZV
EOF
    echo "Guardado en .env"
  fi

  say "Construyendo la imagen"
  docker compose build

  roost()   { docker compose run --rm web "$@"; }
  roost_t() { docker compose run --rm -T web "$@"; }

  say "Inicializando (config/ y clave de cifrado)"
  FIRST_INSTALL=0
  [[ -f config/roost.toml ]] || FIRST_INSTALL=1
  roost init
  TZV=$(grep '^TZ=' .env | cut -d= -f2)
  if [[ -n "$TZV" ]] && grep -q '^timezone = "UTC"' config/roost.toml; then
    sed -i "s#^timezone = \"UTC\"#timezone = \"$TZV\"#" config/roost.toml
  fi

  # --- Etiqueta para lo que no encaja en ninguna regla ---
  configure_fallback config/roost.toml "$FIRST_INSTALL"

  # --- Cuentas ---
  say "Cuentas de Gmail"
  cat <<'EOF'
Cada cuenta necesita una contraseña de aplicación de Google:
  1. Activa la verificación en dos pasos en tu cuenta de Google.
  2. Crea la contraseña en https://myaccount.google.com/apppasswords
  3. Comprueba que IMAP está activado en Gmail (Ajustes > Reenvío y correo POP/IMAP).
La contraseña se guarda cifrada en config/secrets.enc.
EOF
  roost check || true
  while confirm "¿Añadir una cuenta?" "s"; do
    id=$(ask "  Nombre corto (p. ej. personal)")
    mail=$(ask "  Dirección de Gmail")
    if roost account add "$id" "$mail"; then
      roost account set-password "$id"
      roost account test "$id" || warn "  No se pudo conectar. Revisa la contraseña con: docker compose run --rm web account set-password $id"
    fi
  done

  # --- Panel ---
  say "Contraseña del panel web"
  if roost_t check 2>/dev/null | grep -q "Panel: contraseña configurada" && ! confirm "Ya hay una. ¿Cambiarla?" "n"; then
    :
  else
    until roost panel-password; do warn "Inténtalo de nuevo."; done
  fi

  # --- ntfy ---
  say "Alertas y resumen diario por ntfy (opcional)"
  if confirm "¿Configurar ntfy?" "n"; then
    topic="roost-$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')"
    echo "$topic" | roost_t secret set ntfy.topic >/dev/null
    echo "Tema generado: $topic"
    echo "Suscríbete a él en la app de ntfy. Quien conozca el tema puede leer tus avisos: no lo publiques."
    sed -i '/^\[alerts\]/,/^\[/ s/^enabled = false/enabled = true/' config/roost.toml
    sed -i '/^\[digest\]/,/^\[/ s/^enabled = false/enabled = true/' config/roost.toml
    echo "Activadas alertas y resumen en config/roost.toml (edita [alerts] labels para elegir etiquetas)."
  fi

  say "Listo"
  cat <<EOF
Roost queda en modo SIMULACIÓN: clasifica y cuenta, pero no toca Gmail.

Siguientes pasos:
  docker compose run --rm web learn            # vista previa de reglas aprendidas
  docker compose run --rm web learn --apply    # guardarlas
  docker compose run --rm web classify -v      # ver qué haría
  # Cuando te convenza: en config/roost.toml pon  mode = "apply"

Arrancar:   docker compose up -d
Panel:      http://$(grep '^ROOST_BIND=' .env | cut -d= -f2):$(grep '^ROOST_PORT=' .env | cut -d= -f2)
Logs:       docker compose logs -f
EOF
  if confirm "¿Arrancar ahora?" "s"; then docker compose up -d; fi
}

# Permite cargar las funciones con `source install.sh` (tests) sin ejecutar la instalación.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
