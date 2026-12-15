#!/usr/bin/env bash
# Actualiza Roost en CT 106 con un solo comando: trae main, reconstruye y espera a que el panel esté sano.
# Uso (en el CT):  ~/roost/scripts/actualizar.sh
# Variables opcionales: ROOST_DIR (por defecto ~/roost), ESPERA (segundos, por defecto 60).
set -euo pipefail

ROOST_DIR="${ROOST_DIR:-$HOME/roost}"
ESPERA="${ESPERA:-60}"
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
if ! git pull --ff-only origin main; then
  fallo "git pull no es fast-forward: la rama local se ha desviado de origin/main; revísalo a mano"
fi
despues="$(git rev-parse --short HEAD)"
echo "Código: $antes -> $despues"

# 3. Reconstruir y arrancar.
docker compose up -d --build || fallo "docker compose up falló"

# 4. Esperar a que el panel responda (healthcheck del contenedor web).
echo "Esperando a que $CONTENEDOR esté healthy (máx. ${ESPERA} s)..."
estado=""
for ((i = 0; i < ESPERA; i += 2)); do
  estado="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}sin-healthcheck{{end}}' "$CONTENEDOR" 2>/dev/null || echo "no-existe")"
  [[ "$estado" == "healthy" ]] && break
  [[ "$estado" == "unhealthy" || "$estado" == "no-existe" ]] && break
  sleep 2
done

docker compose ps

if [[ "$estado" != "healthy" ]]; then
  docker compose logs --tail 30 web >&2 || true
  if [[ "$estado" == "starting" ]]; then
    fallo "$CONTENEDOR sigue arrancando tras ${ESPERA} s"
  fi
  fallo "$CONTENEDOR no está healthy (estado: $estado)"
fi
echo "Roost actualizado a $despues y funcionando."
