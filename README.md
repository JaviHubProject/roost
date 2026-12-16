# Roost

Clasificador de correo de Gmail **autoalojado**. Cada persona lo instala en su propio equipo con Docker: no hay servidor central, cuentas compartidas ni telemetría.

- **Multicuenta**: cada instalación define sus cuentas en `config/`. En el código no hay ni cuentas ni reglas.
- **Reglas aprendidas**: Roost lee los remitentes que ya tienes etiquetados en cada cuenta y propone reglas. Si un remitente aparece en varias etiquetas, es ambiguo y no se crea regla.
- **Reglas manuales** por dirección, dominio o expresión regular, que mandan sobre las aprendidas.
- **Modo simulación** por defecto: no toca Gmail hasta que lo activas.
- **Panel web local** con contraseña, accesible solo desde la red local o Tailscale: estadísticas por etiqueta y periodo leídas en vivo de Gmail (caché de 5 minutos en memoria), y lista de asuntos por etiqueta, leída en vivo y sin guardarse.
- **Al momento**: con IMAP IDLE, el correo nuevo se clasifica en cuanto llega; la pasada periódica sigue de respaldo.
- **Alertas y resumen diario** por [ntfy](https://ntfy.sh), configurables en cada instalación, y aviso si una cuenta deja de poder clasificarse.
- **Historial con deshacer**: lo que cambias desde el panel queda apuntado y se puede deshacer durante 30 días.
- **Se vigila solo**: el panel avisa si el worker no da señales, hay *healthcheck* en los dos contenedores y una copia de seguridad diaria (sin la clave de cifrado).
- **Secretos cifrados** en disco con una clave que se genera en tu instalación.
- **Una sola dependencia directa** en ejecución (`cryptography`), fijada con hash. El resto es la biblioteca estándar de Python, para que el código sea fácil de auditar.

## Inicio rápido

```bash
git clone https://github.com/JaviHubProject/roost.git && cd roost
./install.sh
```

El instalador construye la imagen, genera la clave de cifrado y te pide las cuentas, sus contraseñas de aplicación y la contraseña del panel. Opcionalmente configura ntfy. Guía completa en [docs/instalacion.md](docs/instalacion.md).

Requisitos: Linux amd64 o arm64, git y Docker con `docker compose` v2. Detalles en la guía.

## Cómo funciona

```
Gmail (IMAP, contraseña de aplicación)
   │  solo cabeceras From/Date (y Subject al ver el panel)
   ▼
worker ── reglas (config/rules/*.toml) ──► añade la etiqueta en Gmail (modo apply)
   │                                       └► data/roost.db: fecha, remitente, etiqueta
   ├─► alertas ntfy (etiquetas que elijas, respuestas a hilos destacados)
   └─► resumen diario ntfy
web ── panel con contraseña ── recuentos y asuntos leídos en vivo de Gmail + actividad de Roost (data/roost.db)
```

El worker clasifica cada `classify_every_minutes` y, con IMAP IDLE, también en cuanto llega un correo.

Lo que hace Roost en Gmail por su cuenta se limita a esto: lee cabeceras sin marcar como leído, crea etiquetas y las añade a los correos de la bandeja de entrada que aún no tienen ninguna etiqueta tuya. No borra, no archiva y no envía nada.

Solo cuando tú lo pides en la sección **Herramientas** del panel, y tras ver una vista previa, confirmarlo y volver a escribir la contraseña del panel, cambia correos en masa: los manda a la Papelera (Gmail los guarda 30 días), los archiva, los marca como leídos o les pone o quita una etiqueta. Los destacados no se tocan nunca y nada se borra para siempre.

### Herramientas

- **Acciones en masa** en una cuenta o en todas, con filtros combinables: etiqueta, remitente (dirección o dominio), fechas desde/hasta, antigüedad, asunto, leídos o sin leer, con adjuntos, tamaño mínimo, categoría de Gmail (Promociones, Social…), en la bandeja de entrada o sin etiqueta tuya, y una búsqueda extra con la sintaxis de Gmail.
- **Remitentes**: quién te manda más correo (cuántos, cuántos sin leer y cuánto ocupan), con acceso directo a sus acciones en masa.
- **Pesados**: los correos que más ocupan, para liberar espacio.
- **Bajas**: boletines con enlace para darte de baja (cabecera `List-Unsubscribe`). Roost no lo pulsa: te lo enseña y lo abres tú.
- **Historial**: cada cambio hecho desde el panel (acciones en masa, *Por revisar*, cambios de etiqueta y reglas aplicadas a correos anteriores), con **Deshacer** durante 30 días: saca de la Papelera devolviendo las etiquetas, vuelve a poner en Recibidos, a marcar como no leído o a dejar la etiqueta de antes.

En *Por revisar* y en *Reglas*, Roost **sugiere reglas** para los remitentes que ya has llevado a mano varias veces a la misma etiqueta.

## Órdenes

Con Docker: `docker compose run --rm web <orden>`. Sin Docker: `roost <orden>`.

| Orden | Qué hace |
|---|---|
| `init` | Crea `config/`, `data/` y la clave de cifrado |
| `check` | Valida la configuración y muestra el estado |
| `account add <id> <email>` | Añade una cuenta |
| `account set-password <id>` | Guarda cifrada su contraseña de aplicación (también desde el panel, en *Cuentas*) |
| `account test [id]` | Prueba la conexión IMAP |
| `learn [-a id] [-v] [--apply]` | Aprende reglas de tus etiquetas (vista previa; `--apply` las guarda) |
| `rules [-a id]` | Muestra las reglas activas |
| `classify [-a id] [-v] [--apply\|--simulate] [--days N] [--max M]` | Clasifica la bandeja de entrada una vez (`--days` para correo antiguo) |
| `panel-password` | Fija la contraseña del panel y cierra las sesiones abiertas |
| `secret set ntfy.topic` / `ntfy.token` | Secretos de ntfy |
| `alerts` / `digest [--dry-run]` | Ejecuta las alertas o el resumen una vez |
| `backup [--with-key] [--keep N]` | Copia de `config/` y `data/roost.db` en `data/backups` (sin la clave de cifrado salvo `--with-key`) |
| `health [--max-age S]` | Sale con 0 si el worker ha dado señales en los últimos 15 minutos (lo usa el *healthcheck*) |
| `serve` / `worker` | Panel web y tareas programadas (los usa docker compose) |

## Desarrollo

```bash
python3 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.txt
.venv/bin/pip install --no-deps -e . && .venv/bin/pip install pytest
.venv/bin/pytest
```

La integración continua (`.github/workflows/ci.yml`) ejecuta las pruebas con Python 3.11, 3.12 y 3.15 (la versión de la imagen Docker), `shellcheck` sobre `install.sh`, y construye y arranca el contenedor. Los cambios se anotan en [CHANGELOG.md](CHANGELOG.md).

Las pruebas usan un Gmail falso en memoria (`tests/fakegmail.py`): no necesitan red ni cuentas reales.

## Seguridad

Lee [docs/seguridad.md](docs/seguridad.md) antes de instalar. Explica qué protege Roost, qué no y qué puede ver quien administra el equipo donde lo instalas. Para informar de una vulnerabilidad, ver [SECURITY.md](SECURITY.md).

## Licencia

MIT. Ver [LICENSE](LICENSE).
