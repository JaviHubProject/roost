# Instalación

## Requisitos

- **Linux** en **amd64 (x86_64) o arm64**, por ejemplo una Raspberry Pi 4/5 con sistema de 64 bits. En ARM de 32 bits (armv7) el build falla: una dependencia (`cffi`) no publica binarios para esa arquitectura y la imagen no incluye compilador.
- **git**.
- **Docker Engine** y el plugin **`docker compose` v2**. Comprueba que `docker compose version` funciona. En Debian y Ubuntu, el paquete `docker.io` de la distribución puede venir sin el plugin; sigue la [guía oficial de Docker](https://docs.docker.com/engine/install/).
- Tu usuario debe poder usar Docker: ser root o estar en el grupo `docker`. **Estar en el grupo `docker` equivale a ser root** en ese equipo; ver [seguridad.md](seguridad.md).
- **Acceso a Internet al construir la imagen**, para descargar la imagen de Python y las dependencias. Una vez instalado, solo necesita llegar a Gmail y, si lo usas, a ntfy.
- Una o varias cuentas de Gmail con:
  - **verificación en dos pasos** activada (Google lo exige para crear contraseñas de aplicación);
  - **IMAP** activado (Gmail → Ajustes → *Reenvío y correo POP/IMAP*);
  - una **contraseña de aplicación** creada en <https://myaccount.google.com/apppasswords>. Te recomendamos una por cuenta y por instalación, con un nombre reconocible: así puedes revocarla sin afectar a nada más.
- Opcional: [Tailscale](https://tailscale.com) para abrir el panel fuera de casa y la app de [ntfy](https://ntfy.sh) para recibir avisos.

> Las cuentas gestionadas por una organización (Google Workspace) pueden tener desactivadas las contraseñas de aplicación o IMAP. Google también puede cambiar en el futuro su política sobre estas contraseñas. Si eso ocurre, Roost no podrá conectarse.

## Instalación con el instalador

```bash
git clone https://github.com/JaviHubProject/roost.git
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

## Comprobar que funciona

Después de `docker compose up -d`:

```bash
docker compose ps                 # web debe pasar a "healthy" (tarda hasta un minuto)
docker compose logs worker        # una línea por cuenta y vuelta, cada 10 minutos
docker compose run --rm web check # configuración, contraseñas, reglas y ntfy
```

En los logs del worker deberías ver algo así por cada cuenta:

```
INFO personal: 12 vistos, 7 clasificados (simulación)
```

Abre el panel en `http://<ROOST_BIND>:<ROOST_PORT>` (lo tienes en `.env`) y entra con la contraseña que fijaste.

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

### Correo antiguo

El worker solo revisa los últimos `general.lookback_days` días de la bandeja de entrada (1 por defecto). Lo anterior no se toca. Para clasificar el correo antiguo una sola vez, sin cambiar la configuración:

```bash
docker compose run --rm web classify --days 365 --max 5000 -v           # vista previa
docker compose run --rm web classify --days 365 --max 5000 --apply      # aplicar
```

Haz siempre antes la vista previa: con `--apply`, todo lo que no encaje en una regla recibirá la etiqueta de fallback.

### Volver a aprender

El aprendizaje no es automático. Repite `learn` y `learn --apply` cuando reorganices tus etiquetas o tras unas semanas de uso: las correcciones que hagas a mano en Gmail se convierten en reglas nuevas.

### Añadir más cuentas

Desde el panel, en **Cuentas**: id, correo y contraseña de aplicación. Roost prueba la conexión al guardar. Por la CLI: `account add <id> <email>` y `account set-password <id>`.

`general.mode` vale para todas las cuentas: una cuenta nueva sin reglas, con el modo `apply`, recibe la etiqueta de fallback en todo su correo sin etiquetar. Pon antes `mode = "simulate"`, aprende sus reglas con `learn --apply` y vuelve a `apply`.

## Reglas

- `config/rules/<cuenta>.toml`: **reglas manuales**. Ver `examples/rules.example.toml`. Mandan sobre las aprendidas y se evalúan en orden.
- `config/rules/<cuenta>.learned.toml`: **reglas aprendidas**. Se regeneran con cada `learn --apply`, así que no las edites a mano: si quieres corregir una, crea una regla manual.

Cómo aprende Roost:

- Lee los correos más recientes de cada etiqueta tuya (`learning.max_per_label`, 500 por defecto). Ignora las etiquetas del sistema, la `fallback_label` y las de `learning.ignore_labels`.
- Si todos los correos de un remitente están en **una sola etiqueta** y son al menos `learning.min_messages`, propone `dirección → etiqueta`.
- Si el remitente está en **varias etiquetas**, no crea regla y lo informa.
- Excepción, **etiqueta y subetiqueta**: si sus etiquetas son una cadena padre → hija (`Compras` y `Compras/Tiendas`) y la subetiqueta reúne al menos el 90 % de los correos de la padre, aprende la subetiqueta. Etiquetas hermanas (`Compras/Tiendas` y `Compras/Online`) o sin relación siguen sin regla.
- Si una regla manual ya cubre al remitente, no la duplica. Si la regla manual dice otra cosa, lo informa como conflicto.

Al clasificar, Roost solo toca correos de la bandeja de entrada que **no tienen ninguna etiqueta tuya**. Si ya los etiquetaste tú o un filtro de Gmail, los respeta.

### Etiqueta de fallback

En **modo apply**, los correos sin etiqueta tuya que no encajan en ninguna regla reciben la etiqueta de `general.fallback_label` ("Por revisar" en la configuración de ejemplo). Así puedes revisarlos todos juntos y crear reglas para ellos. En modo simulación solo se cuentan; no se etiqueta nada en Gmail.

- Para clasificarlos, entra en *Por revisar* desde *Resumen*. Cada correo tiene un desplegable con tus etiquetas y el botón **Clasificar**: le pone esa etiqueta en Gmail y le quita *Por revisar*. Con la casilla **Crear regla para este remitente** se añade además una regla manual a `config/rules/<cuenta>.toml`, y los siguientes correos de esa dirección se clasifican solos.
- Para no tocar los correos sin regla, déjala vacía: `fallback_label = ""`.
- Roost **nunca aprende reglas** de la etiqueta de fallback, aunque no esté en `learning.ignore_labels`. Si no fuera así, cualquier remitente que haya caído ahí se aprendería como "va a Por revisar".
- Si la cambias más adelante, los correos que ya la tenían conservan la anterior: Roost no quita etiquetas. Añade la antigua a `learning.ignore_labels` para que tampoco se aprenda de ella.

## Configuración

Todo está en `config/roost.toml` y comentado en `examples/roost.example.toml`. Lo más habitual:

| Clave | Para qué |
|---|---|
| `general.mode` | `simulate` o `apply` |
| `general.fallback_label` | Etiqueta que reciben en modo apply los correos sin regla (vacío = no tocar) |
| `general.lookback_days` | Días hacia atrás que revisa el worker en cada vuelta |
| `general.timezone` | Para el resumen diario y el panel |
| `general.idle` | Clasificar el correo en cuanto llega (IMAP IDLE), además de cada `classify_every_minutes` |
| `general.keep_days` | Días que se guardan los correos clasificados y el historial (365) |
| `alerts.errors_after` | Avisar por ntfy si una cuenta falla tantas veces seguidas (3; 0 = no) |
| `backup.enabled`, `backup.keep`, `backup.time` | Copia diaria en `data/backups` |
| `alerts.labels` | Avisar de correo nuevo con estas etiquetas |
| `alerts.starred_replies` | Avisar si responden a un hilo que tienes destacado |
| `digest.time` | Hora del resumen diario |
| `ntfy.server` | `https://ntfy.sh` o tu propio servidor |
| `web.allowed_networks` | Redes desde las que se acepta el panel |

Dentro de Docker el panel siempre escucha en el puerto 8080 del contenedor, y `web.port` no tiene efecto. Para cambiar el puerto o la IP del equipo, edita `ROOST_PORT` y `ROOST_BIND` en `.env` y ejecuta `docker compose up -d`.

### Panel en LAN y en Tailscale a la vez

`.env` admite una sola IP. Para escuchar en las dos, crea `docker-compose.override.yml`:

```yaml
services:
  web:
    ports:
      - "192.168.1.20:8080:8080"   # tu IP de LAN
      - "100.x.y.z:8080:8080"      # tu IP de Tailscale
```

## ntfy

1. Instala la app de ntfy y suscríbete al tema que generó el instalador, o crea uno con `docker compose run --rm web secret set ntfy.topic`.
2. Si tu servidor ntfy exige autenticación: `docker compose run --rm web secret set ntfy.token`.
3. Prueba el envío: `docker compose run --rm web digest`.

Dos comportamientos que conviene conocer:

- **La primera pasada de alertas no avisa.** Marca como vistos los correos que ya había, para no mandarte decenas de avisos al instalar. A partir de la segunda pasada (`alerts.every_minutes`, 5 por defecto), solo avisa del correo nuevo.
- **El resumen diario puede salir el mismo día de la instalación.** Si arrancas después de `digest.time`, se envía en la primera vuelta del worker; desde el día siguiente sale a su hora.

## Problemas frecuentes

| Síntoma | Causa y solución |
|---|---|
| `AUTHENTICATIONFAILED` en `account test` | IMAP desactivado en Gmail, contraseña de aplicación mal copiada o revocada. Vuelve a guardarla con `docker compose run --rm web account set-password <id>` o desde el panel, en *Cuentas*; los espacios se ignoran. |
| `Application-specific password required` o no aparece la opción de contraseñas de aplicación | Falta la verificación en dos pasos, o la cuenta es de una organización que no las permite. |
| `docker compose up` falla con *port is already allocated* | Otro servicio usa ese puerto. Cambia `ROOST_PORT` en `.env`. |
| `cannot assign requested address` al arrancar `web` | `ROOST_BIND` es una IP que aún no existe, típicamente la de Tailscale cuando Docker arranca antes que `tailscaled`. Ejecuta `docker compose up -d` cuando Tailscale esté activo, o haz que el servicio de Docker arranque después de `tailscaled`. |
| El panel responde **403** | Tu IP no está en `web.allowed_networks`. |
| El panel dice "Demasiados intentos" | 5 contraseñas fallidas bloquean 5 minutos. Detrás del proxy de Docker todas las conexiones pueden llegar con la misma IP, y entonces el bloqueo afecta a todos; ver [seguridad.md](seguridad.md). Reiniciar `web` lo desbloquea. |
| Contraseña del panel olvidada | `docker compose run --rm web panel-password`; cierra además todas las sesiones. |
| `Permission denied` en `config/` o `data/` (Fedora, RHEL, Rocky… con **SELinux**) | Los volúmenes necesitan etiqueta SELinux. Crea `docker-compose.override.yml` con el contenido de abajo. |
| Error de build en una Raspberry Pi | Probablemente es un sistema de 32 bits: hace falta uno de 64 bits (arm64). |

Override para SELinux:

```yaml
services:
  web:
    volumes: ["./config:/roost/config:Z", "./data:/roost/data:Z"]
  worker:
    volumes: ["./config:/roost/config:Z", "./data:/roost/data:Z"]
```

## Copias de seguridad

El worker hace una copia al día en `data/backups/` (a las 03:30 de `general.timezone`; guarda las 7 últimas; se cambia en `[backup]`). A mano:

```bash
docker compose run --rm web backup            # data/backups/roost-AAAAMMDD-HHMMSS.tar.gz
docker compose run --rm web backup --keep 7   # y borra las más antiguas
```

Cada copia lleva `config/` (configuración, reglas y `secrets.enc`) y una copia coherente de `data/roost.db`, pero **no** `config/secret.key`: quien tenga los dos puede descifrar tus contraseñas. Guarda la clave aparte, por ejemplo en tu gestor de contraseñas (es una línea de texto). Con `--with-key` va dentro, y entonces la copia es tan delicada como la carpeta `config/`. Ver [seguridad.md](seguridad.md).

`data/backups/` está en el mismo equipo: cópialo también a otro sitio de vez en cuando.

Para **restaurar**:

1. Clona el repositorio y descomprime la copia en su carpeta (`tar xzf roost-….tar.gz`), antes de ejecutar el instalador. Deja `config/` y `data/roost.db` en su sitio.
2. Copia `secret.key` a `config/secret.key`, con permisos `600`.
3. Ejecuta `./install.sh`: detecta la configuración existente y no la sobrescribe.

Si **has perdido `secret.key`**, `secrets.enc` ya no se puede descifrar. Borra `config/secrets.enc`, ejecuta `docker compose run --rm web init` para generar una clave nueva y vuelve a introducir las contraseñas de aplicación, la del panel y el tema de ntfy. Tus reglas y estadísticas no se pierden.

## Actualizar

```bash
git pull
docker compose build
docker compose up -d
```

O todo de una vez con `scripts/actualizar.sh` (desde la carpeta de Roost, por defecto `~/roost`; otra con `ROOST_DIR=...`). Se niega a seguir si hay cambios sin commit o si `git pull` no es un avance rápido. Después reconstruye, arranca y espera hasta 90 s (`ESPERA=...`) a que el panel esté *healthy*. Si algo falla, enseña el error y los últimos registros del panel y sale con un código distinto de cero. Si la versión nueva no arranca, **vuelve sola a la anterior** (`git reset` al commit de antes, reconstruye y espera otra vez) para que el panel no se quede caído; el siguiente `actualizar.sh` lo vuelve a intentar. `VOLVER_ATRAS=0` lo desactiva.

El contenedor `worker` también tiene *healthcheck*: `docker compose ps` lo marca *unhealthy* si lleva 15 minutos sin dar señales, y el panel lo avisa en *Resumen*.

La imagen base y las dependencias están fijadas por digest y por hash. Las actualizaciones llegan como cambios del repositorio, revisados, y no cada vez que reconstruyes. Mira `CHANGELOG.md` antes de actualizar.

## Desinstalar

```bash
docker compose down
docker image rm roost:local
```

Después **revoca las contraseñas de aplicación** en <https://myaccount.google.com/apppasswords> y borra la carpeta (`config/` contiene tus secretos).

## Sin Docker

```bash
python3 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.txt
.venv/bin/pip install --no-deps .
export ROOST_HOME=$PWD
.venv/bin/roost init
# ...mismas órdenes; ejecuta `roost serve` y `roost worker` con systemd o similar
```

Sin Docker, el puerto del panel es `web.port` (8080 por defecto) y escucha en todas las interfaces salvo que uses `roost serve --host <IP>`.
