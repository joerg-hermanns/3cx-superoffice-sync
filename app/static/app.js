/* SuperOffice → 3CX Sync – kleine Helfer für die Oberfläche (wie MailRouter, ohne externe Bibliotheken) */
(function () {
  const tr = window.tr || ((s) => s);

  /* Seitenmenü: ☰ öffnet es auf schmalen Bildschirmen (Hintergrund, Escape oder ein Link schließt es);
     Menüs (<details class="menu-more">) schließen bei Klick daneben, mit Escape und wenn ein anderes aufgeht */
  function navMenus() {
    const toggle = document.getElementById("nav-toggle");
    const setNav = (open) => {
      document.body.classList.toggle("nav-open", open);
      if (toggle) toggle.setAttribute("aria-expanded", open ? "true" : "false");
    };
    if (toggle) toggle.addEventListener("click", () => setNav(!document.body.classList.contains("nav-open")));
    const backdrop = document.getElementById("sidebar-backdrop");
    if (backdrop) backdrop.addEventListener("click", () => setNav(false));
    const menus = () => [...document.querySelectorAll("details.menu-more[open]")];
    document.addEventListener("click", (ev) => menus().forEach((d) => { if (!d.contains(ev.target)) d.open = false; }));
    document.addEventListener("toggle", (ev) => {
      const d = ev.target;
      if (d.matches && d.matches("details.menu-more") && d.open) menus().forEach((o) => { if (o !== d) o.open = false; });
    }, true);
    document.addEventListener("keydown", (ev) => {
      if (ev.key !== "Escape") return;
      menus().forEach((d) => { d.open = false; d.querySelector("summary").focus(); });
      setNav(false);
    });
  }

  /* Darstellung sofort umschalten; das Formular speichert die Wahl im Cookie */
  function themeToggle() {
    const form = document.getElementById("theme-form");
    if (!form) return;
    const order = ["auto", "light", "dark"];
    form.addEventListener("submit", () => {
      const cur = document.documentElement.dataset.theme || "auto";
      const next = order[(order.indexOf(cur) + 1) % order.length];
      form.querySelector("input[name=theme]").value = next;
      document.documentElement.dataset.theme = next;
    });
  }

  /* Erfolgsmeldungen als kurze Meldung unten rechts; Warnungen und Fehler bleiben oben auf der Seite */
  function toasts() {
    const msgs = [...document.querySelectorAll(".flash.ok[data-flash]")];
    if (!msgs.length) return;
    const box = document.createElement("div");
    box.className = "toasts";
    box.setAttribute("role", "status");
    document.body.appendChild(box);
    msgs.forEach((m, i) => {
      const x = document.createElement("button");
      x.type = "button"; x.setAttribute("aria-label", tr("Close")); x.textContent = "×";
      const gone = () => { m.classList.add("out"); setTimeout(() => m.remove(), 300); };
      x.addEventListener("click", gone);
      m.appendChild(x);
      box.appendChild(m);
      let timer = setTimeout(gone, 6000 + i * 800);
      m.addEventListener("mouseenter", () => clearTimeout(timer));
      m.addEventListener("mouseleave", () => { timer = setTimeout(gone, 2500); });
    });
  }

  /* Speicherleiste: zeigt, ob es ungespeicherte Änderungen gibt, und warnt beim Verlassen der Seite */
  function stickySave() {
    document.querySelectorAll(".actions.sticky .dirty-note").forEach((note) => {
      const bar = note.closest(".actions.sticky");
      const form = bar.closest("form") || document.getElementById(bar.dataset.form || "");
      if (!form) return;
      const fields = () => [...form.elements, ...document.querySelectorAll(`[form="${form.id}"]`)];
      const snap = () => fields().filter((e) => e.name && e.type !== "file")
        .map((e) => `${e.name}=${e.type === "checkbox" || e.type === "radio" ? e.checked : e.value}`).join("&");
      let initial = snap();
      let submitting = false;
      const check = () => {
        const dirty = snap() !== initial;
        bar.classList.toggle("dirty", dirty);
        note.textContent = dirty ? tr("Unsaved changes") : tr("No unsaved changes");
        return dirty;
      };
      ["input", "change", "click"].forEach((t) => document.addEventListener(t, () => setTimeout(check, 0)));
      form.addEventListener("submit", () => { submitting = true; });
      window.addEventListener("beforeunload", (ev) => {
        if (!submitting && check()) { ev.preventDefault(); ev.returnValue = ""; }
      });
      check();
    });
  }

  /* Lauf-Protokoll: Warnungen und Fehler farbig */
  function logColors() {
    document.querySelectorAll("pre.log").forEach((pre) => {
      const frag = document.createDocumentFragment();
      pre.textContent.split("\n").forEach((line, i) => {
        if (i) frag.appendChild(document.createTextNode("\n"));
        const m = / (WARN|ERROR) /.exec(line.slice(0, 40));
        if (!m) { frag.appendChild(document.createTextNode(line)); return; }
        const span = document.createElement("span");
        span.className = m[1] === "WARN" ? "l-warn" : "l-err";
        span.textContent = line;
        frag.appendChild(span);
      });
      pre.replaceChildren(frag);
    });
  }

  navMenus();
  themeToggle();
  toasts();
  stickySave();
  logColors();
})();
