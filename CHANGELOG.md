# Cambios

Formato basado en [Keep a Changelog](https://keepachangelog.com/es-ES/1.1.0/). Versionado [SemVer](https://semver.org/lang/es/).

## [Sin publicar]

### Añadido
- **Historial y deshacer** (*Herramientas* → *Historial*): cada acción en masa, correo clasificado a mano en *Por revisar*, cambio de etiqueta de una lista y regla aplicada a correos anteriores queda en `data/roost.db` (cuándo, cuenta, qué y a qué correos por su `X-GM-MSGID`; nunca asuntos, y del filtro no se guarda el texto del asunto ni de la búsqueda extra). Durante 30 días se puede **deshacer**: sacar de la Papelera devolviendo sus etiquetas y la bandeja de entrada, volver a poner en Recibidos lo archivado, volver a marcar como no leído lo que no estaba leído, o devolver la etiqueta quitada y quitar la puesta. Se hace en segundo plano; lo que Gmail ya no tiene se salta. La regla que se creara no se borra.
- *Tareas recientes* en el historial: cómo terminó cada cambio en segundo plano. El estado se guarda en `data/roost.db`, así que tras reiniciar el panel se sigue sabiendo, y las que se cortaron quedan como interrumpidas (no se repiten solas).
- Las reglas aplicadas a correos anteriores se guardan en `data/roost.db`: las que un reinicio deja pendientes o a medias se retoman al arrancar el panel, y *Reglas* sigue enseñando las terminadas.
- **Salud del worker**: en cada vuelta deja su latido y el estado de cada cuenta en `data/roost.db`. `roost health` lo comprueba y es el *healthcheck* del contenedor `worker` (unhealthy tras 15 minutos sin señales). *Resumen* avisa si el worker no da señales o si una cuenta no se puede clasificar (con el error y desde cuándo), y *Cuentas* enseña cuándo se clasificó cada una.
- Aviso por ntfy cuando una cuenta falla `alerts.errors_after` veces seguidas (3 por defecto; 0 = nunca) y otro cuando vuelve a funcionar. Basta con tener el tema de ntfy, sin activar las alertas.
- **Correo nuevo al momento con IMAP IDLE** (`general.idle`, activado por defecto): un hilo por cuenta espera en la bandeja de entrada y, cuando llega algo, el worker clasifica esa cuenta (como mucho una vez cada 15 s). La clasificación cada `classify_every_minutes` sigue de respaldo. Necesita Python 3.14 o posterior, como la imagen Docker; con uno anterior se queda en la clasificación periódica.
- **Copias de seguridad**: `roost backup` deja en `data/backups/` un `.tar.gz` con `config/` y una copia coherente de `data/roost.db`, **sin** la clave de cifrado salvo con `--with-key`; `--keep N` borra las antiguas. El worker hace una al día (`[backup]`: `enabled`, `keep = 7`, `time = "03:30"`).
- **Limpieza diaria** de `data/roost.db`: correos clasificados y cambios del historial de más de `general.keep_days` (365), los correos de cada cambio pasados los 30 días en que se puede deshacer, alertas enviadas de más de 30 días y tareas terminadas de más de 30 días.
- **Reglas sugeridas**: si has llevado a mano al menos dos correos de un remitente a la misma etiqueta (y nunca a otra) y no tiene regla manual, *Por revisar* y *Reglas* proponen crearla, con la opción de aplicarla también a sus correos anteriores.
- `scripts/actualizar.sh` vuelve solo a la versión anterior si la nueva no llega a *healthy*: `git reset` al commit de antes, reconstruye y espera otra vez. `VOLVER_ATRAS=0` lo desactiva.
- Sección **Herramientas** en el panel:
  - *Acciones en masa*: mandar a la Papelera, archivar, marcar como leídos, poner una etiqueta o quitar la del filtro, en una cuenta o en todas. Filtros combinables: etiqueta, remitente o dominio, desde/hasta, antigüedad, asunto, leídos/sin leer, con adjuntos, tamaño mínimo, categoría de Gmail, en la bandeja de entrada o sin etiqueta tuya, y búsqueda extra de Gmail. Primero una vista previa (cuántos y los más recientes, sin cambiar nada); para aplicar, confirmación y contraseña del panel. Se hace en segundo plano, una tarea por cuenta. Los destacados no se tocan nunca, nada se borra para siempre y, si aparecen bastantes más correos que en la vista previa, se para.
  - *Remitentes*: quién te manda más correo en 30 días, 3 meses o 1 año (correos, sin leer y espacio).
  - *Pesados*: los correos de más de 2, 5, 10 o 25 MB, de mayor a menor.
  - *Bajas*: boletines con enlace de baja (`List-Unsubscribe`, solo `https:` o `mailto:`), que abres tú.
- Abrir un correo en Gmail: botón *Abrir en Gmail* en las tarjetas de *Por revisar*, y el asunto enlazado en la lista de una etiqueta. Abre la cuenta correcta (`?authuser=<correo>`; con `/mail/u/<correo>/` Gmail daba «Temporary Error (404)» si esa cuenta no tenía sesión en el navegador). Con `nomobile=1` también abre el correo en el móvil: la versión móvil de Gmail web lo perdía y acababa en la bandeja. No abre la app de Gmail: no hay enlace para abrir un correo concreto en ella. En el móvil lo abre la app de Gmail si el sistema le deja abrir los enlaces de mail.google.com; si no, el navegador.
- *Cuentas*: botones ↑ ↓ para elegir en qué orden salen las cuentas en *Estadísticas* (cifras, pestañas y tarjetas). Se guarda en `data/roost.db`; `config/roost.toml` no se toca.
- *Estadísticas*: orden «Más reciente», con la etiqueta que recibió el último correo arriba y la fecha de ese correo al lado.

### Cambiado
- Los correos clasificados a mano desde el panel se guardan en `data/roost.db` con `rule_source = 'panel'` (antes `manual`, igual que los de una regla manual), para poder sugerir reglas.
- `roost/web/server.py` se queda con el App, el acceso y las rutas; el HTML de cada sección pasa a `ui.py`, `resumen.py`, `correos.py`, `reglas.py` y `cuentas.py`. Mismo HTML y mismas rutas.
- El worker solo escribe en el log las vueltas en que clasifica algo (con IDLE hay muchas más).
- *Estadísticas* pasa a llamarse *Resumen*.
- Menú superior: *Salir* va aparte, a la derecha; en el móvil queda a la altura del logo y las secciones en la fila de debajo.
- *Estadísticas* sale por partes: la página llega al momento con lo que ya estaba en caché y lo de Roost, y cada cuenta que falta sale como tarjeta con el logo de Roost dentro; se piden todas a la vez (`/api/cuenta`) y cada una aparece en cuanto llega, con su cifra y el «Total» al día. Antes la página entera esperaba a la cuenta más lenta.
- *Clasificar* (*Por revisar*) y *Cambiar etiqueta* ya no tapan la pantalla mientras Gmail responde: el panel acepta la petición al momento y la hace en segundo plano (una cola por cuenta, de una en una), con la regla y los correos anteriores si se marcaron. La tarjeta o las filas quedan atenuadas con «Clasificando…» y, al terminar, se quitan con el resultado o vuelven con el error. Mientras, se puede seguir clasificando otros. Sin JavaScript funciona como antes.
- *Estadísticas*: mientras una cuenta tiene cambios en marcha en Gmail (clasificar, mover o una regla aplicándose a correos anteriores), su tarjeta sale cargando con «Clasificando…» o «Aplicando regla…» y no se lee a medias. La página pregunta cada pocos segundos y, al terminar, pone sus cifras nuevas sin recargar.
- *Estadísticas*: el aviso «Leído de Gmail…» va centrado y en dos líneas. Lo de que cada correo cuenta una vez pasa a la ayuda de «Total con etiqueta».
- *Estadísticas* ordena por «Carpetas» por defecto.
- En el móvil, los filtros (periodo, cuenta y orden) son desplegables en una sola fila en vez de tres filas de botones. Son menús propios de cristal, no el selector del sistema, y funcionan sin JavaScript.
- Colores de énfasis del logo (azul marino `#101D37` y blanco) en lugar del degradado azul y morado: lo elegido va en blanco con texto marino y las acciones en marino con borde blanco.

### Corregido
- Un correo clasificado desde el panel podía volver a *Por revisar*: Gmail respondía OK a quitar la etiqueta (`-X-GM-LABELS` desde «Todos») sin quitarla, y el correo quedaba con las dos. Ahora se comprueba; si sigue, se quita por la carpeta de la etiqueta (`\Deleted` + `UID EXPUNGE` de ese correo solo, que en Gmail solo quita la etiqueta), y si ni así, el panel lo avisa. Solo se hace si el correo sigue en Recibidos o en su etiqueta nueva. Igual al aplicar una regla a correos anteriores.
- Móvil: los menús de filtros no se abrían (la fila iba en un `<nav>` y heredaba el `overflow` del menú principal, que los recortaba) y la fila quedaba pegada a la tarjeta de debajo.
- *Estadísticas* tardaba más desde «Más reciente»: la fecha del último correo de cada etiqueta se pedía siempre. Ahora solo con ese orden.
- CI en rojo desde «Estadísticas por carpetas…»: un f-string usaba sus mismas comillas dentro de `{…}`, algo que Python 3.11 (el mínimo de Roost) no admite. En 3.12 o posterior funcionaba.
- *Por revisar* y *Cambiar etiqueta* en el móvil: con *Aplicar también a sus correos anteriores* a la vista, el formulario se salía de la tarjeta. Ahora los textos de los interruptores saltan de línea.
- *Por revisar*: al clasificar un correo, se le ponía la etiqueta elegida pero seguía en *Por revisar* (Gmail no quita por IMAP la etiqueta de la carpeta abierta, aunque responde OK). Ahora las etiquetas se cambian desde *Todos*, localizando el correo por su `X-GM-MSGID`. Los que se quedaron con las dos etiquetas salen al volver a clasificarlos o al quitarles *Por revisar* en Gmail.

### Cambiado
- Filtros más compactos: en escritorio los grupos (*Periodo*, *Cuenta*, *Orden*) van seguidos en la misma línea si caben; en el móvil, filas finas con píldoras más pequeñas y menos espacio entre ellas.
- El panel abre por defecto con las últimas 24 horas (antes, 30 días): es la consulta más ligera.
- Logo de la cabecera sin el cuadrado azul: solo el pájaro blanco. En las tarjetas de *Por revisar*, el nombre del remitente y su dirección se ven enteros y ya no se repite la dirección.
- Diseño Liquid Glass en todo el panel (cabecera, menú, *Estadísticas*, *Por revisar*, *Reglas*, *Cuentas* y acceso): superficies de cristal translúcido con `backdrop-filter`, borde de 1 px con brillo, sombras suaves y esquinas amplias sobre un fondo con luces difusas. Botones, desplegables, interruptores y pestañas de periodo y de cuenta comparten el mismo estilo. Texto con contraste WCAG AA sobre el cristal (comprobado en las pruebas). Con *reducir transparencia* usa fondos sólidos y con *reducir movimiento* no hay animaciones. Sin estilos ni scripts en línea.
- Nuevo diseño del panel: cabecera fija con la sección actual resaltada, filtros agrupados (*Periodo*, *Cuenta*) que se desplazan en horizontal en el móvil, cifra total destacada, barras con degradado y página de acceso con el logo. En el móvil, la lista de asuntos y las reglas se muestran como fichas en lugar de tablas anchas. *Reglas* distingue con distintivos las manuales de las aprendidas y muestra cuántas hay de cada tipo. Mismas rutas y misma lógica.
- El panel adopta el estilo visual de las otras apps de la casa (Kalorika y JDM): tema oscuro casi negro con superficies de borde fino, títulos y cifras en negrita itálica, cabeceras de sección en versalitas con barrita de acento, filtros y menú como selector segmentado (chips desplazables en el móvil) y botones en píldora. Solo cambia la hoja de estilos y el color del tema; mismo HTML, rutas y lógica.

### Añadido
- Al crear una regla de remitente (en *Por revisar* o al mover correos), el interruptor *Aplicar también a sus correos anteriores* la aplica en segundo plano a todos los correos pasados de esa dirección exacta: les pone la etiqueta de la regla y les quita la de la que venían (*Por revisar* o la etiqueta desde la que se movían); las demás etiquetas se quedan. Las tareas van de una en una, con una conexión cada vez, y su estado (pendiente, en curso, hecho con cuántos correos, o error) se ve en *Reglas* hasta que se reinicia el panel. Al terminar se renuevan las cifras de esa cuenta.
- Animación de carga al enviar cualquier formulario (*Clasificar*, *Cambiar etiqueta*, *Cuentas*, *Entrar*, *Salir*): la pantalla se tapa con el icono de Roost y un texto («Clasificando en Gmail…») hasta que llega la respuesta, y un segundo toque no repite la acción. `app.js` se carga ahora en todas las páginas.
- Lista de una etiqueta y *Por revisar*: selector *Orden* para los correos (más recientes, más antiguos, remitente o asunto; por asunto no cuenta el «Re:»/«Fwd:» del principio). Se mantiene al cambiar de periodo, al mover correos y al clasificar. Con más de 100 correos en el periodo, *Más antiguos* muestra los 100 más antiguos.
- *Estadísticas*: nuevo selector *Orden*. *Cantidad* es la lista de siempre, de más a menos. *Carpetas* las agrupa como en Gmail («Padre/Hija» dentro de «Padre», en desplegables, sin JavaScript), en orden alfabético; una carpeta muestra la suma de la suya y sus subcarpetas. *Por revisar* sale siempre arriba y resaltada, sea cual sea el orden o el filtro.
- Lista de una etiqueta: casillas para marcar correos (o todos) y *Cambiar etiqueta*, como en *Por revisar*: se les pone la etiqueta elegida y se les quita la actual, con la opción de crear regla para esos remitentes. Hasta 100 de una vez; antes de tocar nada comprueba que todos siguen ahí y son los mismos (`X-GM-MSGID`). Tocar una fila también la marca.
- *Estadísticas* precarga en segundo plano el resto de periodos de todas las cuentas (una conexión por cuenta, de uno en uno), para que al cambiar de filtro los datos salgan al momento.
- Etiqueta de seguridad por asunto (`[security]` en `roost.toml`, desactivada por defecto). Con `label = "Seguridad"`, los correos cuyo asunto habla de un problema de seguridad («incidente de seguridad», «problemas de seguridad», «brecha/filtración de datos», «actividad sospechosa», «acceso no autorizado», «cuenta comprometida», «security alert», «data breach»…) van a esa etiqueta antes de mirar ninguna regla de remitente. No distingue mayúsculas ni tildes; `extra_keywords` añade frases propias. Solo se lee el asunto, nunca el cuerpo. *Reglas* indica si está activada.
- Clasificar a mano los correos de *Por revisar*: en su lista del panel, en estilo cristal (una tarjeta esmerilada por correo con la inicial del remitente, desplegable en píldora e interruptor para la regla), cada correo tiene un desplegable con tus etiquetas de Gmail y el botón *Clasificar*, que le pone esa etiqueta y le quita *Por revisar*. La casilla *Crear regla para este remitente* añade además una regla manual (`address`) en `config/rules/<cuenta>.toml`, para que los siguientes se clasifiquen solos. Comprueba que el correo sigue siendo el mismo (`X-GM-MSGID`), solo permite etiquetas tuyas existentes y renueva la caché de estadísticas de esa cuenta. **Importante:** el panel puede ahora cambiar etiquetas en Gmail (ver `docs/seguridad.md`).
- `scripts/actualizar.sh`: actualiza una instalación con un solo comando (`git pull --ff-only`, `docker compose up -d --build` y espera a que el panel esté *healthy*). Aborta si hay cambios sin commit o si el pull no es un avance rápido. El healthcheck del panel comprueba cada 10 s (antes cada 60 s) con un margen de arranque de 60 s; funciona desde Docker Engine 20.10.
- Carga inmediata de *Estadísticas* y de la lista de asuntos: la página responde al momento con la cabecera, el menú y la animación de carga (`RoostIco.png` a 80 px, animada con CSS, con el texto «Consultando Gmail…»). `/app.js` pide los datos con `fetch()` a `/api/estadisticas` y `/api/asuntos` (JSON con el HTML y los datos) y rellena la página. Si no llegan a tiempo, la animación se cambia por el aviso con *Reintentar*. La CSP permite solo ese script propio (`script-src 'self'`), nada en línea. Sin JavaScript, la página lo avisa. Un error inesperado responde ahora 500 en la ruta JSON.
- Tiempo máximo de espera en el panel: si Gmail no responde en 30 segundos, la página muestra un aviso con un botón *Reintentar* en vez de quedarse colgada. En *Estadísticas* la consulta sigue en segundo plano y, si termina, el reintento la muestra al momento sin abrir otra conexión. Cada operación IMAP del panel tiene además un timeout de 20 segundos (antes 60).
- *Estadísticas* muestra el modo actual (simulación o apply), y cada cifra de cuenta lleva a sus estadísticas solas.
- La lista de asuntos de una etiqueta permite cambiar de periodo sin volver atrás.
- Página de «No encontrado» con enlace a *Estadísticas*.

### Corregido
- Tras actualizar, el navegador podía seguir usando durante una hora el `style.css` o el `app.js` anteriores, y los controles nuevos se veían sin estilo. Ahora se enlazan con la huella de su contenido (`?v=…`).
- Alertas: si una cuenta falla (sin contraseña, sin red…), se registra el error y se siguen revisando las demás. Antes se dejaban de revisar las cuentas que iban detrás.

## [0.2.0] - 2026-12-15

### Añadido
- Logos de Roost en el panel: logo en la cabecera, favicon, icono de pantalla de inicio (apple-touch-icon) y manifest con iconos `any` y `maskable`. Se generan con `scripts/iconos.py`.
- Página *Cuentas* en el panel: añadir cuentas y guardar o cambiar su contraseña de aplicación, con prueba de conexión. Cada cambio pide de nuevo la contraseña del panel.

### Cambiado
- El aprendizaje elige la subetiqueta cuando un remitente está en una etiqueta y su subetiqueta (`Compras` y `Compras/Tiendas`) y la subetiqueta reúne al menos el 90 % de sus correos. Antes no se creaba regla.
- Las estadísticas del panel cuentan en vivo desde Gmail los correos de cada etiqueta en el periodo y la cuenta elegidos, con caché de 5 minutos, y muestran la hora de la última consulta. Lo clasificado por Roost se muestra aparte.
- Imagen Docker basada en `python:3.15-slim` (antes 3.12); las pruebas de CI incluyen Python 3.15.

### Importante
- El panel ya no es solo de lectura: la página *Cuentas* guarda contraseñas de aplicación. Hazlo conectado por Tailscale; por la LAN sin Tailscale viajan sin cifrar. Ver `docs/seguridad.md`.
- Al actualizar, reconstruye la imagen (`docker compose up -d --build`) y vuelve a ejecutar `learn --apply` para aprovechar el aprendizaje de subetiquetas.

## [0.1.0] - 2026-12-14

Primera versión pública.

### Añadido
- Clasificación de la bandeja de entrada por reglas manuales (dirección, dominio, regex) y reglas aprendidas de los remitentes ya etiquetados; sin regla si un remitente está en varias etiquetas.
- Etiqueta de fallback ("Por revisar" por defecto), excluida siempre del aprendizaje.
- Multicuenta, con cuentas y reglas solo en `config/`.
- Secretos cifrados con una clave generada en cada instalación, con bloqueo entre procesos al escribir.
- Panel web local con contraseña: estadísticas por etiqueta y periodo, y asuntos leídos en vivo.
- Alertas y resumen diario por ntfy.
- `classify --days N --max M` para clasificar correo antiguo en una sola ejecución.
- Docker, docker compose e instalador para Linux; integración continua y Dependabot.

### Importante
- Arranca en **modo simulación**: no modifica Gmail hasta que pones `mode = "apply"`.

[Sin publicar]: https://github.com/JaviHubProject/roost/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/JaviHubProject/roost/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/JaviHubProject/roost/releases/tag/v0.1.0
