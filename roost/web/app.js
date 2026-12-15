// Roost · carga de Estadísticas y de la lista de asuntos.
// La página llega al momento con la animación; aquí se piden los datos de Gmail a la ruta JSON
// (data-api de <main id="contenido">) y se ponen en su sitio. Si no llegan a tiempo
// (data-timeout, en segundos) se cambia la animación por el aviso con el botón Reintentar.
"use strict";

// Lista de una etiqueta: «Seleccionar todos» y tocar una fila para marcarla (más cómodo en el móvil).
// Delegado en document porque la tabla llega después, por fetch.
document.addEventListener("change", (ev) => {
  const todos = ev.target.closest("input[data-todos]");
  if (!todos) return;
  document.querySelectorAll("input[type=checkbox][name='" + todos.dataset.todos + "'][form]")
    .forEach((c) => { c.checked = todos.checked; });
});
// Menús de filtros del móvil (details.dd): solo uno abierto; se cierran al tocar fuera o con Esc.
// Sin JavaScript también funcionan (son <details> con enlaces); esto solo los hace más cómodos.
document.addEventListener("toggle", (ev) => {
  const d = ev.target;
  if (!(d instanceof HTMLDetailsElement) || !d.classList.contains("dd") || !d.open) return;
  document.querySelectorAll("details.dd[open]").forEach((o) => { if (o !== d) o.open = false; });
}, true);
document.addEventListener("click", (ev) => {
  if (!ev.target.closest("details.dd")) document.querySelectorAll("details.dd[open]").forEach((o) => { o.open = false; });
});
// «Abrir en Gmail» en Android: se pide a la app de Gmail que busque el correo (data-app, un enlace
// intent: con el enlace web como alternativa si la app no lo acepta). En el resto, el enlace web.
const ANDROID = /Android/i.test(navigator.userAgent);
document.addEventListener("click", (ev) => {
  const a = ANDROID && ev.target.closest("a[data-app]");
  if (!a) return;
  ev.preventDefault(); // un intent: en pestaña nueva no siempre llega a la app
  location.href = a.dataset.app;
}, true);
document.addEventListener("keydown", (ev) => {
  if (ev.key !== "Escape") return;
  const open = document.querySelector("details.dd[open]");
  if (open) { open.open = false; open.querySelector("summary").focus(); }
});
document.addEventListener("click", (ev) => {
  const fila = ev.target.closest("table.subjects tr");
  if (!fila || ev.target.closest("a, input, label, button, select")) return;
  const casilla = fila.querySelector("td.pick input[type=checkbox]");
  if (casilla) casilla.checked = !casilla.checked;
});

// Al enviar un formulario (Clasificar, Cambiar etiqueta, Cuentas, Entrar...) la página espera a Gmail:
// se tapa la pantalla con la animación de Roost hasta que llega la respuesta, y no se envía dos veces.
// El texto sale de data-cargando del formulario.
function tapar(texto) {
  const capa = document.createElement("div");
  capa.className = "loader overlay";
  capa.setAttribute("role", "status");
  capa.setAttribute("aria-live", "polite");
  const img = document.createElement("img");
  img.className = "roost-anim";
  img.src = "/loader.png";
  img.alt = "";
  img.width = 80;
  img.height = 80;
  const p = document.createElement("p");
  p.textContent = texto;
  capa.append(img, p);
  document.body.append(capa);
}

document.addEventListener("submit", (ev) => {
  const form = ev.target;
  if (ev.defaultPrevented || (form.getAttribute("method") || "").toLowerCase() !== "post") return;
  if (form.dataset.enviando) {
    ev.preventDefault(); // ya se está enviando: un segundo toque no repite la acción
    return;
  }
  form.dataset.enviando = "1";
  form.setAttribute("aria-busy", "true");
  tapar(form.dataset.cargando || "Un momento…");
});

// Al volver atrás, el navegador puede enseñar la página tal como quedó (con la capa puesta).
window.addEventListener("pageshow", (ev) => {
  if (!ev.persisted) return;
  document.querySelectorAll(".loader.overlay").forEach((c) => c.remove());
  document.querySelectorAll("form[data-enviando]").forEach((f) => {
    delete f.dataset.enviando;
    f.removeAttribute("aria-busy");
  });
});

(function () {
  const main = document.getElementById("contenido");
  if (!main || !main.dataset.api) return;
  const loader = document.querySelector(".loader");
  const limite = (Number(main.dataset.timeout) || 35) * 1000;

  // Sustituye la animación por el contenido. `html` viene del servidor, ya escapado.
  function poner(html) {
    main.innerHTML = html;
    main.classList.add("listo");
    if (loader) loader.remove();
  }

  // Aviso de error con botón Reintentar (recarga esta misma página). Solo texto, sin HTML.
  function aviso(texto) {
    const caja = document.createElement("div");
    caja.className = "card retry";
    const p = document.createElement("p");
    p.className = "error";
    p.textContent = texto;
    const boton = document.createElement("a");
    boton.className = "button";
    boton.href = location.pathname + location.search;
    boton.textContent = "Reintentar";
    caja.append(p, boton);
    main.replaceChildren(caja);
    main.classList.add("listo");
    if (loader) loader.remove();
  }

  const control = new AbortController();
  const reloj = setTimeout(() => control.abort(), limite);

  fetch(main.dataset.api, {
    credentials: "same-origin",
    headers: { Accept: "application/json" },
    signal: control.signal,
  })
    .then((r) => r.json().catch(() => ({})).then((j) => ({ r, j })))
    .then(({ r, j }) => {
      if (j.redirect) {
        location.href = j.redirect; // la sesión ha caducado
      } else if (r.ok && typeof j.html === "string") {
        poner(j.html);
      } else {
        aviso(j.error || "No se pudieron cargar los datos (error " + r.status + ").");
      }
    })
    .catch((err) => {
      aviso(err.name === "AbortError"
        ? "Gmail no ha respondido a tiempo."
        : "No se pudo conectar con el panel.");
    })
    .finally(() => clearTimeout(reloj));
})();
