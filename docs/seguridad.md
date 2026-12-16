# Modelo de seguridad

Este documento explica qué protege Roost y qué no. Si algo de aquí no te convence, mejor saberlo antes de darle acceso a tu correo.

## Resumen en cinco frases

1. Roost corre **en tu equipo**. Nadie más, ni los autores, recibe tus datos: no hay servidor central ni telemetría.
2. Una contraseña de aplicación de Gmail da **acceso completo** al buzón. Roost solo lee cabeceras y añade etiquetas, pero esa credencial permitiría mucho más. Por eso el código es pequeño y auditable.
3. Los secretos se guardan **cifrados**, pero la clave está **en el mismo equipo**. Eso protege contra fugas accidentales, no contra quien controla el equipo.
4. **Quien administra el equipo donde instalas Roost puede leer tu correo.** Instálalo solo en un equipo tuyo o de alguien en quien confíes tanto como en tu proveedor de correo.
5. El panel está pensado para **LAN o Tailscale**, nunca para Internet.

## Qué puede ver el equipo de cada persona

"El servidor" aquí es la máquina donde se ejecuta Roost: tu PC, un mini-PC, una Raspberry Pi o un VPS. Lo que pueden ver ahí:

| Quién | Qué puede ver |
|---|---|
| **root**, o cualquier usuario del grupo `docker` (equivale a root) | Todo: la clave y los secretos, así que tus contraseñas de aplicación y, con ellas, **todo tu correo**. También la base de datos, los logs y la memoria de los procesos (asuntos mientras se muestran). |
| El usuario dueño de `config/` y `data/` | Lo mismo que root respecto a Roost: puede leer la clave y descifrar los secretos. |
| Otros usuarios sin privilegios del equipo | Nada: `config/` y `data/` tienen permisos `700` y los ficheros `600`. |
| El proveedor del VPS o del hipervisor | En la práctica, todo lo anterior: puede leer el disco y la memoria de la máquina virtual. |
| Cualquiera con una copia de `config/` completa | Tus contraseñas de aplicación, porque la clave va dentro. |

Si instalas Roost en el equipo de otra persona, esa persona tiene acceso potencial a todo tu correo. No hay forma técnica de evitarlo con este diseño. Cifrar con una clave que el propio servidor necesita para funcionar no protege frente al administrador de ese servidor.

## Qué guarda Roost en disco

| Fichero | Contenido | Protección |
|---|---|---|
| `config/secret.key` | Clave Fernet generada en tu instalación | Permisos `600`. Sin cifrar: es la raíz de confianza. |
| `config/secrets.enc` | Contraseñas de aplicación, tema y token de ntfy, hash de la contraseña del panel y secreto de sesión | Cifrado con Fernet (AES-128-CBC + HMAC-SHA256) |
| `config/secrets.lock` | Vacío. Sirve para que panel, worker y CLI no escriban `secrets.enc` a la vez | Permisos `600` |
| `config/roost.toml`, `config/rules/` | Direcciones de tus cuentas, reglas, remitentes aprendidos y etiquetas | Permisos `600`/`700`, sin cifrar |
| `data/roost.db` | Por cada correo clasificado: id de Gmail, cuenta, fecha, **remitente** y etiqueta. El historial de cambios hechos desde el panel (qué, cuándo, cuenta, el filtro en palabras sin el texto del asunto ni de la búsqueda extra, los ids de Gmail de los correos y, al mandarlos a la Papelera, sus etiquetas), el estado de las tareas en segundo plano y las señales del worker (incluido el último error de cada cuenta). Lo de más de `general.keep_days` (365) se borra solo | Permisos `600`, sin cifrar |
| `data/backups/` | Copias diarias de `config/` y `data/roost.db`, **sin** `secret.key` (salvo `roost backup --with-key`) | Carpeta `700`, ficheros `600` |

Roost **no guarda** asuntos ni cuerpos de correo. Nunca descarga el cuerpo. Los asuntos solo se piden a Gmail cuando abres la lista de una etiqueta en el panel; se muestran y se descartan.

La contraseña del panel se guarda como hash **scrypt** con sal, nunca en claro.

### Qué protege el cifrado y qué no

Lo que **sí** protege:
- subir `config/secrets.enc` por error a git, a un issue o a un foro;
- una copia de seguridad que incluya `secrets.enc` pero no `secret.key`;
- leer secretos por encima del hombro o con un `cat` accidental.

Lo que **no** protege:
- quien tenga a la vez `secret.key` y `secrets.enc`;
- quien tenga root o acceso al grupo `docker` en el equipo;
- un proceso malicioso que corra con tu usuario.

Por eso conviene **guardar `secret.key` aparte** de las copias de `config/`, o excluirla y volver a introducir las contraseñas si restauras.

## Permisos en Gmail

Roost usa IMAP con contraseñas de aplicación:

- **Alcance real de la credencial**: lectura y escritura de todo el buzón por IMAP (y, con la misma contraseña, envío por SMTP). Google no ofrece contraseñas de aplicación de "solo etiquetar".
- **Lo que hace el código**:
  - `SEARCH` y `FETCH` de cabeceras `From`, `Date` y, en el panel, `Subject`, siempre con `BODY.PEEK` para no marcar nada como leído;
  - `LIST` de etiquetas;
  - `CREATE` de etiquetas que no existan;
  - `STORE +X-GM-LABELS` para añadir una etiqueta;
  - solo desde **Herramientas** y a petición tuya: `UID MOVE` a la Papelera, `STORE +FLAGS (\Seen)` para marcar como leído y `\Deleted` + `UID EXPUNGE` de esos UID en la bandeja de entrada (archivar) o en una etiqueta (quitarla). Antes de archivar o quitar etiquetas comprueba que *Todos* está visible por IMAP, para que Gmail no lo trate como un borrado.
  - al **deshacer** desde el historial, lo contrario: `UID MOVE` de la Papelera a Recibidos o a su etiqueta, `STORE ±X-GM-LABELS` (también `\Inbox`) y `STORE -FLAGS (\Seen)`, solo en los correos que apuntó ese cambio.
  - `IDLE` en la bandeja de entrada, en solo lectura, para enterarse de que ha llegado correo (`general.idle`).

  No hay código que borre para siempre ni que envíe. Puedes comprobarlo en `roost/imap.py`, el único módulo que habla con Gmail.
- La conexión usa TLS con verificación de certificado (`ssl.create_default_context()`).
- **Revocación**: cada cuenta tiene su propia contraseña de aplicación. Revócala en <https://myaccount.google.com/apppasswords> si dejas de usar Roost o sospechas de una fuga. Cambiar la contraseña principal de Google también revoca las contraseñas de aplicación.

## Panel web

- **Contraseña local** única, sin usuarios ni recuperación por correo. Se cambia con `roost panel-password`, que además cierra todas las sesiones.
- **Sesión** en una cookie firmada con HMAC-SHA256 (`HttpOnly`, `SameSite=Strict`), con caducidad de `web.session_hours`.
- **CSRF**: las acciones que cambian estado (cerrar sesión, la página **Cuentas**, clasificar a mano en *Por revisar*, mover correos entre etiquetas y las acciones de **Herramientas**) exigen un token; el resto del panel es de solo lectura.
- **Mover correos y aplicar reglas al pasado**: desde la lista de cualquier etiqueta tuya, el panel puede mover los correos marcados (hasta 100 a la vez) a otra etiqueta tuya: les pone esa y les quita la actual. Si al crear una regla marcas *Aplicar también a sus correos anteriores*, en segundo plano busca en *Todos* los correos de **esa dirección exacta** y les pone la etiqueta de la regla, quitándoles la de la que venían. Solo añade y quita etiquetas: nunca borra correos ni lee su contenido. Una sesión robada podría, por tanto, reetiquetar muchos correos de golpe; no podría borrarlos ni leerlos.
- **Clasificar a mano desde el panel**: en la lista de la etiqueta de fallback (*Por revisar*), el panel puede **cambiar etiquetas en Gmail**: pone la elegida y quita *Por revisar*, solo en ese correo y solo hacia etiquetas tuyas que ya existan (nunca de sistema). Antes comprueba que el correo sigue siendo el mismo (`X-GM-MSGID`). Si marcas *Crear regla*, además **escribe** una regla manual `address` en `config/rules/<cuenta>.toml` (no duplica ni cambia las que ya hay). Lo hace aunque Roost esté en modo simulación, porque lo pides tú correo a correo. No pide otra vez la contraseña del panel: una sesión robada podría mover correos de *Por revisar* a otra etiqueta tuya, pero no borrarlos, leer su contenido ni tocar credenciales.
- **Herramientas (acciones en masa)**: pueden mandar a la Papelera, archivar, marcar como leídos o cambiar etiquetas de miles de correos que cumplan un filtro. Para reducir el daño de un error o de una sesión robada: la vista previa no cambia nada; aplicar exige un filtro (nunca todo el buzón), marcar la confirmación y **otra vez la contraseña del panel** (con la limitación de intentos); los **destacados nunca se tocan** (`-is:starred` en cada búsqueda); si al aplicar hay bastantes más correos que en la vista previa, se para; y nada se borra para siempre: lo de la Papelera se recupera durante 30 días. Cada acción queda en el log del panel con la cuenta, la acción y el número de correos (sin el filtro, que puede llevar direcciones o asuntos). Los análisis (*Remitentes*, *Pesados*, *Bajas*) solo leen cabeceras. Los enlaces de baja vienen del correo: solo se enseñan si son `https:` o `mailto:`, con su destino a la vista, y Roost nunca los abre.
- **Cuentas desde el panel**: la página *Cuentas* permite añadir una cuenta y guardar o cambiar su contraseña de aplicación. Cada cambio pide **otra vez la contraseña del panel**, con la misma limitación de intentos que el inicio de sesión, así que una sesión robada no basta para cambiar credenciales. La contraseña de aplicación se guarda cifrada y nunca se vuelve a mostrar ni se escribe en los logs. Sin HTTPS, por la LAN viaja **en claro**: hazlo conectado por Tailscale.
- **Limitación de intentos**: 5 fallos desde una IP la bloquean 5 minutos. El contador vive en memoria y se reinicia si reinicias el contenedor. Cuando Docker usa su proxy de espacio de usuario (ver más abajo), todas las conexiones llegan con la IP de la pasarela de Docker. En ese caso el límite es **común para todos**: cualquiera que llegue a la página de acceso puede bloquear el panel durante 5 minutos fallando a propósito. Es una molestia, no una fuga, y reiniciar `web` lo desbloquea.
- **Cabeceras**: CSP estricta: sin recursos externos y sin JavaScript en línea. El único script es `/app.js`, servido por el propio panel (`script-src 'self'`). Solo pide datos al mismo panel (`connect-src 'self'`, rutas `/api/*`, con la misma sesión) y pone en la página el HTML que el servidor ya ha escapado. También `X-Frame-Options: DENY`, `no-referrer` y `no-store`. Todo el texto que viene de Gmail se escapa.
- **Control de red, en dos capas**:
  1. Docker publica el puerto solo en la IP que eliges (`ROOST_BIND`). Por defecto, `127.0.0.1`.
  2. La aplicación rechaza con 403 cualquier IP fuera de `web.allowed_networks` (por defecto, redes privadas, loopback y el rango de Tailscale `100.64.0.0/10`).

Limitaciones que debes conocer:

- **Sin HTTPS.** En la LAN la contraseña y la cookie viajan **en claro**: cualquiera que pueda espiar tu red local, por ejemplo una wifi compartida, podría verlas. Por eso la cookie no lleva `Secure`. A través de **Tailscale** el tráfico va cifrado (WireGuard). Si necesitas acceso en LAN en una red no confiable, pon delante un proxy inverso con TLS (Caddy, nginx) o usa solo Tailscale.
- **Docker se salta el cortafuegos del sistema** (ufw/firewalld): un puerto publicado en `0.0.0.0` queda abierto aunque ufw diga lo contrario. No uses `0.0.0.0` en un equipo con IP pública.
- El filtro por IP de la aplicación es una **segunda capa**, no la principal. Cuando Docker usa su proxy de espacio de usuario (por ejemplo, conexiones a `127.0.0.1`), la IP que ve el contenedor es la de la pasarela de Docker (`172.x`), que está dentro de las redes permitidas.
- Todo el que esté en tu tailnet o en tu LAN puede **llegar** a la página de acceso. La contraseña es lo único que lo separa de tus estadísticas, tus asuntos y la página *Cuentas*: usa una larga.
- **No expongas el panel a Internet** con redirección de puertos ni Tailscale Funnel. No está diseñado ni probado para eso.

## ntfy (alertas y resumen)

Las notificaciones salen de tu equipo hacia el servidor de ntfy que configures (`https://ntfy.sh` por defecto):

- **Qué se envía**:
  - en las alertas, el id de cuenta, el motivo (la etiqueta o "respuesta a un hilo destacado") y **la dirección del remitente**;
  - en el resumen, el id de cuenta, los nombres de etiqueta y los recuentos.
  
  No se envían asuntos ni cuerpos.
- **Quién lo ve**: el operador del servidor ntfy, y en `ntfy.sh` público **cualquiera que conozca o adivine el nombre del tema**. El instalador genera un tema aleatorio de 32 caracteres hexadecimales para que no sea adivinable, pero sigue siendo un "secreto compartido" sin autenticación.
- **Para más privacidad**: [aloja tu propio ntfy](https://docs.ntfy.sh/install/) con control de acceso y configura `ntfy.server` y `ntfy.token`.

## Conexiones de red que hace Roost

- Al servidor IMAP de cada cuenta (`imap.gmail.com:993`).
- Al servidor ntfy, solo si activas alertas o el resumen.
- Ninguna más en ejecución: no hay telemetría, comprobación de actualizaciones ni servidor central.
- Al **construir** la imagen, Docker descarga `python:3.15-slim` de Docker Hub y pip descarga `cryptography` (y sus dependencias `cffi` y `pycparser`) de PyPI.
  - La imagen base está fijada por **digest** en el `Dockerfile`, y las dependencias por versión y **hash SHA-256** en `requirements.txt` (`pip install --require-hashes`). Si alguien sustituyera un paquete o la imagen en el registro, el build fallaría en lugar de instalar algo distinto.
  - Las actualizaciones las propone Dependabot como cambios revisables del repositorio, y la integración continua las prueba antes de aceptarlas.

## Logs

`docker compose logs` muestra:
- ids de cuenta y recuentos;
- IPs y rutas del panel, sin parámetros, así que no aparecen nombres de etiqueta ni filtros;
- inicios de sesión fallidos;
- errores, que pueden incluir la dirección de la cuenta afectada o el nombre de una etiqueta.

No se escriben contraseñas, asuntos ni remitentes. Excepción: la orden `classify -v`, que ejecutas a mano, muestra remitentes en tu terminal.

## Endurecimiento del contenedor

- Corre con un usuario sin privilegios (tu UID, o 1000 si instalas como root).
- Tiene el sistema de ficheros de solo lectura salvo `config/`, `data/` y `/tmp`.
- Descarta todas las *capabilities* (`cap_drop: ALL`) y usa `no-new-privileges`.

## Fuera del alcance

- Atacantes con root, con acceso físico al equipo o con malware en él.
- Compromiso de la cuenta de Google, de Docker Hub, de PyPI o de la imagen base.
- Disponibilidad: si Roost se para, el correo sigue llegando, solo que sin etiquetar.

## Informar de un problema de seguridad

Sigue [SECURITY.md](../SECURITY.md): aviso privado en GitHub (*Security → Report a vulnerability*), nunca un issue público.
