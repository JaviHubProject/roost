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

// Clasificar (tarjetas de «Por revisar») y Cambiar etiqueta (lista de una etiqueta) sin esperar a Gmail:
// se envía por fetch, el panel responde al momento con una tarea y se hace en segundo plano; aquí se
// pregunta por ella hasta que termina. Mientras, se puede seguir con otros correos. Va antes que la
// capa de «Un momento…» (que no se pone si este evento ya está atendido).
function enviarEnSegundoPlano(form, datos) {
  return fetch(form.action, {
    method: "POST",
    credentials: "same-origin",
    headers: { Accept: "application/json", "Content-Type": "application/x-www-form-urlencoded" },
    body: datos || new URLSearchParams(new FormData(form)),
  })
    .then((r) => r.json().catch(() => ({})).then((j) => ({ r, j })))
    .then(({ r, j }) => {
      if (j.redirect) { location.href = j.redirect; return new Promise(() => {}); }
      if (!r.ok || !j.tarea) throw new Error(j.error || "No se pudo enviar (error " + r.status + ").");
      return esperarTarea(j.tarea);
    });
}

// Pregunta por la tarea cada segundo (hasta 3 minutos, o `ms`). Resuelve con su mensaje o falla con él.
function esperarTarea(id, ms) {
  const hasta = Date.now() + (ms || 180000);
  return new Promise((ok, mal) => {
    function mirar() {
      fetch("/api/tarea?id=" + encodeURIComponent(id), { credentials: "same-origin", headers: { Accept: "application/json" } })
        .then((r) => r.json().catch(() => ({})))
        .then((j) => {
          if (j.redirect) { location.href = j.redirect; return; }
          if (j.estado === "hecho") ok(j.mensaje || "Hecho.");
          else if (j.estado === "error") mal(new Error(j.mensaje || "No se pudo completar en Gmail."));
          else if (Date.now() > hasta) mal(new Error("Gmail está tardando mucho. Recarga la página para ver cómo ha quedado."));
          else setTimeout(mirar, 1000);
        })
        .catch(() => (Date.now() > hasta ? mal(new Error("No se pudo conectar con el panel.")) : setTimeout(mirar, 2000)));
    }
    setTimeout(mirar, 600);
  });
}

function estado(donde, clase, texto) {
  let p = donde.querySelector(":scope > .ri-estado");
  if (!p) {
    p = document.createElement("p");
    p.setAttribute("role", "status");
    donde.append(p);
  }
  p.className = "ri-estado" + (clase ? " " + clase : "");
  p.textContent = texto;
  return p;
}

function clasificar(form) {
  const tarjeta = form.closest(".review-item");
  const destino = form.querySelector("select[name=label]");
  tarjeta.classList.add("enviando");
  tarjeta.setAttribute("aria-busy", "true");
  estado(tarjeta, "", "Clasificando en «" + (destino ? destino.value : "") + "»…");
  enviarEnSegundoPlano(form)
    .then((mensaje) => {
      tarjeta.removeAttribute("aria-busy");
      estado(tarjeta, "ok", "✓ " + mensaje);
      form.remove();
      setTimeout(() => {
        tarjeta.classList.add("hecho");
        setTimeout(() => {
          const lista = tarjeta.parentElement;
          tarjeta.remove();
          if (lista && !lista.querySelector(".review-item")) {
            const vacio = document.createElement("div");
            vacio.className = "glass glass-empty";
            const b = document.createElement("b");
            b.textContent = "Nada por revisar";
            const p = document.createElement("p");
            p.textContent = "Ya has clasificado todos los correos de esta lista.";
            vacio.append(b, p);
            lista.append(vacio);
          }
        }, 400);
      }, 2500);
    })
    .catch((err) => {
      tarjeta.classList.remove("enviando");
      tarjeta.removeAttribute("aria-busy");
      estado(tarjeta, "error", err.message);
      delete form.dataset.enviando;
    });
}

function mover(form) {
  const marcadas = Array.from(document.querySelectorAll("input[type=checkbox][name=m][form='" + form.id + "']:checked"));
  if (!marcadas.length) {
    estado(form, "error", "Marca al menos un correo.");
    delete form.dataset.enviando;
    return;
  }
  const filas = marcadas.map((c) => c.closest("tr")).filter(Boolean);
  const destino = form.querySelector("select[name=label]");
  const datos = new URLSearchParams(new FormData(form)); // se lee antes de desactivar las casillas
  filas.forEach((f) => f.classList.add("enviando"));
  marcadas.forEach((c) => { c.disabled = true; });
  estado(form, "", "Moviendo " + marcadas.length + " a «" + (destino ? destino.value : "") + "»…");
  delete form.dataset.enviando; // se pueden marcar y mover otros mientras tanto
  enviarEnSegundoPlano(form, datos)
    .then((mensaje) => {
      filas.forEach((f) => f.remove());
      estado(form, "ok", "✓ " + mensaje);
      document.querySelectorAll("input[data-todos]").forEach((c) => { c.checked = false; });
    })
    .catch((err) => {
      filas.forEach((f) => f.classList.remove("enviando"));
      marcadas.forEach((c) => { c.disabled = false; });
      estado(form, "error", err.message);
    });
}

// Herramientas: la acción en masa se hace en segundo plano, una tarea por cuenta. Se enseña el estado de
// cada una hasta que terminan (pueden ser miles de correos: se espera hasta una hora).
function herramienta(form) {
  const datos = new URLSearchParams(new FormData(form));
  const boton = form.querySelector("button");
  if (boton) boton.disabled = true;
  form.setAttribute("aria-busy", "true");
  const lista = document.createElement("ul");
  lista.className = "tool-tasks";
  lista.setAttribute("role", "status");
  form.querySelectorAll(":scope > .tool-tasks, :scope > .ri-estado").forEach((x) => x.remove());
  form.append(lista);
  function fila(texto, clase) {
    const li = document.createElement("li");
    li.textContent = texto;
    if (clase) li.className = clase;
    lista.append(li);
    return li;
  }
  const espera = fila("Enviando…");
  fetch(form.getAttribute("action"), {
    method: "POST",
    credentials: "same-origin",
    headers: { Accept: "application/json", "Content-Type": "application/x-www-form-urlencoded" },
    body: datos,
  })
    .then((r) => r.json().catch(() => ({})).then((j) => ({ r, j })))
    .then(({ r, j }) => {
      if (j.redirect) { location.href = j.redirect; return null; }
      if (!r.ok || !Array.isArray(j.tareas)) throw new Error(j.error || "No se pudo enviar (error " + r.status + ").");
      espera.remove();
      return Promise.all(j.tareas.map((t) => {
        const li = fila(t.cuenta + ": en marcha en Gmail…");
        return esperarTarea(t.tarea, 3600000)
          .then((m) => { li.textContent = "✓ " + t.cuenta + ": " + m; li.className = "ok"; })
          .catch((err) => { li.textContent = t.cuenta + ": " + err.message; li.className = "error"; });
      }));
    })
    .then((hecho) => {
      if (hecho === null) return;
      const otra = document.createElement("a");
      otra.className = "button";
      otra.href = location.pathname + location.search;
      otra.textContent = "Repetir la vista previa";
      form.append(otra);
    })
    .catch((err) => {
      espera.textContent = err.message;
      espera.className = "error";
      if (boton) boton.disabled = false;
      delete form.dataset.enviando;
    })
    .finally(() => form.removeAttribute("aria-busy"));
}

// La etiqueta nueva solo hace falta (y solo se pide) con «Poner una etiqueta».
document.addEventListener("change", (ev) => {
  const sel = ev.target.closest("form#herramienta select[name=accion]");
  if (!sel) return;
  const campo = sel.form.querySelector("input[name=new_label]");
  if (campo) campo.required = sel.value === "label";
});

document.addEventListener("submit", (ev) => {
  const form = ev.target;
  const tipo = form.matches("form.review") ? clasificar : form.matches("form#mover") ? mover
    : form.matches("form#herramienta") ? herramienta : null;
  if (!tipo || !window.fetch) return; // sin fetch: se envía normal, con la capa de espera
  ev.preventDefault();
  if (form.dataset.enviando) return;
  form.dataset.enviando = "1";
  tipo(form);
});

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

  // Estadísticas por partes: la página llega con las cuentas que ya estaban en caché; las demás
  // salen como tarjeta con la animación de Roost (data-api) y cada una se pide aparte, a la vez.
  // Cada tarjeta y su casilla se sustituyen en cuanto llegan, y el «Total» se recalcula.
  function nodo(texto) {
    const t = document.createElement("template");
    t.innerHTML = texto; // viene del servidor, ya escapado (como el de <main>)
    return t.content.firstElementChild;
  }

  function casilla(cuenta) {
    return Array.from(document.querySelectorAll("a.tile[data-cuenta]")).find((t) => t.dataset.cuenta === cuenta);
  }

  function sumarTotal() {
    const b = document.querySelector("[data-total-general]");
    if (!b) return;
    const casillas = Array.from(document.querySelectorAll("a.tile[data-cuenta]"));
    if (casillas.some((t) => t.dataset.pendiente)) { b.textContent = "…"; return; }
    const con = casillas.filter((t) => t.dataset.total !== undefined);
    b.textContent = con.length ? String(con.reduce((n, t) => n + Number(t.dataset.total), 0)) : "—";
  }

  function falloCuenta(tarjeta, texto) {
    const p = document.createElement("p");
    p.className = "error";
    p.textContent = texto;
    const boton = document.createElement("a");
    boton.className = "button";
    boton.href = location.pathname + location.search;
    boton.textContent = "Reintentar";
    tarjeta.querySelectorAll(".loader").forEach((l) => l.remove());
    tarjeta.append(p, boton);
    tarjeta.classList.remove("pendiente");
    tarjeta.removeAttribute("aria-busy");
    const t = casilla(tarjeta.dataset.cuenta);
    if (t) {
      delete t.dataset.pendiente;
      const b = t.querySelector("b");
      if (b) b.textContent = "—";
    }
    sumarTotal();
  }

  // Cuenta con cambios en marcha en Gmail (una regla aplicándose…): se pregunta cada pocos segundos,
  // sin el límite de espera de una consulta normal, hasta HASTA_OCUPADA; después, aviso.
  const HASTA_OCUPADA = Date.now() + 30 * 60 * 1000;

  function cargarCuenta(tarjeta) {
    const control = new AbortController();
    const reloj = setTimeout(() => control.abort(), (Number(tarjeta.dataset.timeout) || 35) * 1000);
    fetch(tarjeta.dataset.api, {
      credentials: "same-origin",
      headers: { Accept: "application/json" },
      signal: control.signal,
    })
      .then((r) => r.json().catch(() => ({})).then((j) => ({ r, j })))
      .then(({ r, j }) => {
        if (j.redirect) { location.href = j.redirect; return; }
        if (r.ok && j.ocupada) {
          const p = tarjeta.querySelector(".loader p");
          if (p) p.textContent = j.ocupada;
          if (Date.now() > HASTA_OCUPADA) falloCuenta(tarjeta, "Sigue cambiando cosas en Gmail. Recarga más tarde.");
          else setTimeout(() => cargarCuenta(tarjeta), 3000);
          return;
        }
        const nueva = r.ok && typeof j.html === "string" ? nodo(j.html) : null;
        if (!nueva) { falloCuenta(tarjeta, j.error || "No se pudieron cargar los datos (error " + r.status + ")."); return; }
        const vieja = casilla(tarjeta.dataset.cuenta);
        const otra = vieja && typeof j.tile === "string" ? nodo(j.tile) : null;
        tarjeta.replaceWith(nueva);
        if (otra) vieja.replaceWith(otra);
        sumarTotal();
      })
      .catch((err) => {
        falloCuenta(tarjeta, err.name === "AbortError" ? "Gmail no ha respondido a tiempo." : "No se pudo conectar con el panel.");
      })
      .finally(() => clearTimeout(reloj));
  }

  function cargarPendientes() {
    main.querySelectorAll(".card.pendiente[data-api]").forEach(cargarCuenta);
  }

  let api = main.dataset.api;
  if (main.dataset.partes) api += (api.includes("?") ? "&" : "?") + "partes=1";

  const control = new AbortController();
  const reloj = setTimeout(() => control.abort(), limite);

  fetch(api, {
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
        cargarPendientes();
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
