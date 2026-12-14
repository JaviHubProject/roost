# Instalación

## Requisitos

- Linux con Docker Engine y el plugin `docker compose` (v2).
- Una o varias cuentas de Gmail con:
  - **verificación en dos pasos** activada (Google lo exige para crear contraseñas de aplicación);
  - **IMAP** activado (Gmail → Ajustes → *Reenvío y correo POP/IMAP*);
  - una **contraseña de aplicación** creada en <https://myaccount.google.com/apppasswords>.
- Opcional: [Tailscale](https://tailscale.com) para abrir el panel fuera de casa y la app de [ntfy](https://ntfy.sh) para recibir avisos.

> Las cuentas gestionadas por una organización (Google Workspace) pueden tener desactivadas las contraseñas de aplicación o IMAP. Google también puede cambiar en el futuro su política sobre estas contraseñas. Si eso ocurre, Roost no podrá conectarse.

## Instalación con el instalador

```bash
git clone <url-del-repositorio> roost
cd roost
./install.sh
```

El instalador:

1. Comprueba Docker.
2. Crea `config/` y `data/` con permisos `700`. Si lo ejecutas como root, los contenedores corren con el UID 1000, nunca como root.
3. Te pregunta en qué IP debe escuchar el panel (solo este equipo, LAN o Tailscale) y lo guarda en `.env`.
4. Construye la imagen `roost:local` en tu equipo.
5. Ejecuta `roost init`, que copia la configuración de ejemplo y **genera la clave de cifrado** `config/secret.key`.
6. Te pregunta la **etiqueta de fallback**, la que recibirán los correos sin regla ("Por revisar" por defecto). Lo hace siempre en la primera instalación; en las siguientes, solo si la has dejado vacía.
7. Añade tus cuentas y guarda cifradas sus contraseñas de aplicación, y prueba la conexión.
8. Fija la contraseña del panel (mínimo 12 caracteres; se guarda solo su hash scrypt).
9. Opcionalmente genera un tema aleatorio de ntfy y activa las alertas y el resumen.

Puedes volver a ejecutarlo: no regenera la clave ni borra secretos.

## Primeros pasos tras instalar

Roost arranca en **modo simulación**: clasifica y cuenta, pero no modifica Gmail.

```bash
# 1. Ver qué reglas aprendería de tus etiquetas actuales
docker compose run --rm web learn -v

# 2. Guardarlas en config/rules/<cuenta>.learned.toml
docker compose run --rm web learn --apply

# 3. Ver qué haría con la bandeja de entrada
docker compose run --rm web classify -v

# 4. Cuando te convenza, en config/roost.toml:  mode = "apply"
docker compose up -d
```

El worker recarga `config/` en cada vuelta: no hace falta reiniciarlo después de cambiar reglas o ajustes. El panel lee la configuración en cada petición.

## Reglas

- `config/rules/<cuenta>.toml`: **reglas manuales**. Ver `examples/rules.example.toml`. Mandan sobre las aprendidas y se evalúan en orden.
- `config/rules/<cuenta>.learned.toml`: **reglas aprendidas**. Se regeneran con cada `learn --apply`, así que no las edites a mano: si quieres corregir una, crea una regla manual.

Cómo aprende Roost:

- Lee los correos más recientes de cada etiqueta tuya (`learning.max_per_label`, 500 por defecto). Ignora las etiquetas del sistema, la `fallback_label` y las de `learning.ignore_labels`.
- Si todos los correos de un remitente están en **una sola etiqueta** y son al menos `learning.min_messages`, propone `dirección → etiqueta`.
- Si el remitente está en **varias etiquetas**, no crea regla y lo informa. Una etiqueta y su subetiqueta (`Finanzas` y `Finanzas/Banco`) cuentan como distintas.
- Si una regla manual ya cubre al remitente, no la duplica. Si la regla manual dice otra cosa, lo informa como conflicto.

Al clasificar, Roost solo toca correos de la bandeja de entrada que **no tienen ninguna etiqueta tuya**. Si ya los etiquetaste tú o un filtro de Gmail, los respeta.

### Etiqueta de fallback

En **modo apply**, los correos sin etiqueta tuya que no encajan en ninguna regla reciben la etiqueta de `general.fallback_label` ("Por revisar" en la configuración de ejemplo). Así puedes revisarlos todos juntos y crear reglas para ellos. En modo simulación solo se cuentan; no se etiqueta nada en Gmail.

- Para no tocar los correos sin regla, déjala vacía: `fallback_label = ""`.
- Roost **nunca aprende reglas** de la etiqueta de fallback, aunque no esté en `learning.ignore_labels`. Si no fuera así, cualquier remitente que haya caído ahí se aprendería como "va a Por revisar".
- Si la cambias más adelante, los correos que ya la tenían conservan la anterior: Roost no quita etiquetas. Añade la antigua a `learning.ignore_labels` para que tampoco se aprenda de ella.

## Configuración

Todo está en `config/roost.toml` y comentado en `examples/roost.example.toml`. Lo más habitual:

| Clave | Para qué |
|---|---|
| `general.mode` | `simulate` o `apply` |
| `general.fallback_label` | Etiqueta que reciben en modo apply los correos sin regla (vacío = no tocar) |
| `general.timezone` | Para el resumen diario y el panel |
| `alerts.labels` | Avisar de correo nuevo con estas etiquetas |
| `alerts.starred_replies` | Avisar si responden a un hilo que tienes destacado |
| `digest.time` | Hora del resumen diario |
| `ntfy.server` | `https://ntfy.sh` o tu propio servidor |
| `web.allowed_networks` | Redes desde las que se acepta el panel |

Dentro de Docker el panel siempre escucha en el puerto 8080 del contenedor. Para cambiar el puerto o la IP del equipo, edita `ROOST_PORT` y `ROOST_BIND` en `.env` y ejecuta `docker compose up -d`.

### Panel en LAN y en Tailscale a la vez

`.env` admite una sola IP. Para escuchar en las dos, crea `docker-compose.override.yml`:

```yaml
services:
  web:
    ports:
      - "192.168.1.20:8080:8080"   # tu IP de LAN
      - "100.x.y.z:8080:8080"      # tu IP de Tailscale
```

Si escuchas en la IP de Tailscale y Docker arranca antes que Tailscale al encender el equipo, el contenedor puede fallar con *cannot assign requested address*. Ejecuta `docker compose up -d` cuando Tailscale esté activo, o haz que el servicio de Docker arranque después de `tailscaled`.

## ntfy

1. Instala la app de ntfy y suscríbete al tema que generó el instalador, o crea uno con `docker compose run --rm web secret set ntfy.topic`.
2. Si tu servidor ntfy exige autenticación: `docker compose run --rm web secret set ntfy.token`.
3. Prueba el envío: `docker compose run --rm web digest`.

## Copias de seguridad

Guarda `config/` y, si quieres el histórico de estadísticas, `data/`. **No guardes `config/secret.key` junto a `config/secrets.enc`** en el mismo sitio: quien tenga los dos puede descifrar tus contraseñas. Ver [seguridad.md](seguridad.md).

## Actualizar

```bash
git pull
docker compose build
docker compose up -d
```

## Desinstalar

```bash
docker compose down
docker image rm roost:local
```

Después **revoca las contraseñas de aplicación** en <https://myaccount.google.com/apppasswords> y borra la carpeta (`config/` contiene tus secretos).

## Sin Docker

```bash
python3 -m venv .venv && .venv/bin/pip install .
export ROOST_HOME=$PWD
.venv/bin/roost init
# ...mismas órdenes; ejecuta `roost serve` y `roost worker` con systemd o similar
```
