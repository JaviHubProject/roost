#!/usr/bin/env bash
# Actualiza Roost en CT 106 con un solo comando: trae main, reconstruye y espera a que el panel esté sano.
# Si la versión nueva no llega a healthy, vuelve sola a la anterior (git reset al commit de antes,
# reconstruye y espera otra vez) para que el panel no se quede caído.
# Uso (en el CT):  ~/roost/scripts/actualizar.sh
# Variables opcionales: ROOST_DIR (por defecto ~/roost), ESPERA (segundos, por defecto 90),
# VOLVER_ATRAS=0 para no volver a la versión anterior si falla.
set -euo pipefail

ROOST_DIR="${ROOST_DIR:-$HOME/roost}"
# 90 s: el healthcheck comprueba cada 10 s y no marca unhealthy hasta pasado el margen de
# arranque (60 s) más 3 fallos (30 s). Si todo va bien termina en unos 10-15 s.
ESPERA="${ESPERA:-90}"
VOLVER_ATRAS="${VOLVER_ATRAS:-1}"
CONTENEDOR="roost-web-1"

# Muestra el error y sale con código distinto de cero.
fallo() {
  echo "ERROR: $*" >&2
  exit 1
}
trap 'echo "ERROR: falló la línea $LINENO (código $?)" >&2' ERR

cd "$ROOST_DIR" || fallo "no existe $ROOST_DIR"

# 1. Nada sin commit: el pull no debe mezclar cambios locales.
cambios="$(git status --short)"
if [[ -n "$cambios" ]]; then
  echo "$cambios" >&2
  fallo "hay cambios sin commit en $ROOST_DIR; guárdalos o descártalos antes de actualizar"
fi

# 2. Solo avance rápido: si el historial local se ha desviado de origin/main, no se toca nada.
antes="$(git rev-parse --short HEAD)"
antes_completo="$(git rev-parse HEAD)"
if ! git pull --ff-only origin main; then
  fallo "git pull no es fast-forward: la rama local se ha desviado de origin/main; revísalo a mano"
fi
despues="$(git rev-parse --short HEAD)"
echo "Código: $antes -> $despues"

# Reconstruye, arranca y espera a que el panel responda (healthcheck del contenedor web).
# Deja el estado final en la variable global `estado` (healthy, unhealthy, starting...).
estado=""
arrancar() {
  estado="fallo-al-construir"
  docker compose up -d --build || return 0
  echo "Esperando a que $CONTENEDOR esté healthy (máx. ${ESPERA} s)..."
  local limite=$((SECONDS + ESPERA))
  while ((SECONDS < limite)); do
    estado="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}sin-healthcheck{{end}}' "$CONTENEDOR" 2>/dev/null || echo "no-existe")"
    [[ "$estado" == "healthy" ]] && return 0
    [[ "$estado" == "unhealthy" || "$estado" == "no-existe" || "$estado" == "sin-healthcheck" ]] && return 0
    sleep 2
  done
}

# 3. Reconstruir, arrancar y esperar.
arrancar
docker compose ps || true

if [[ "$estado" != "healthy" ]]; then
  docker compose logs --tail 30 web >&2 || true
  echo "ERROR: $CONTENEDOR no está healthy con $despues (estado: $estado)" >&2
  # 4. Volver a la versión anterior, si es otra y no se ha pedido lo contrario.
  if [[ "$VOLVER_ATRAS" != "0" && "$antes" != "$despues" ]]; then
    echo "Volviendo a la versión anterior ($antes)..." >&2
    git reset --hard "$antes_completo"
    arrancar
    docker compose ps || true
    if [[ "$estado" == "healthy" ]]; then
      fallo "la versión $despues no arrancó: Roost ha vuelto a $antes y funciona. El próximo actualizar.sh volverá a intentarlo."
    fi
    fallo "la versión $despues no arrancó y la anterior ($antes) tampoco (estado: $estado); revísalo a mano"
  fi
  fallo "$CONTENEDOR no está healthy (estado: $estado)"
fi
echo "Roost actualizado a $despues y funcionando."
