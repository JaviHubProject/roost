// Roost · carga de Estadísticas y de la lista de asuntos.
// La página llega al momento con la animación; aquí se piden los datos de Gmail a la ruta JSON
// (data-api de <main id="contenido">) y se ponen en su sitio. Si no llegan a tiempo
// (data-timeout, en segundos) se cambia la animación por el aviso con el botón Reintentar.
"use strict";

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
