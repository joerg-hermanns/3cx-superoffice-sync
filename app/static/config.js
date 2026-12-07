(function () {
  // Tabs: <nav class="tabs"> mit Links href="#key", Bereiche mit data-tab="key" (mehrere Keys durch Leerzeichen).
  // Gewählter Tab bleibt pro Sitzung erhalten (auch nach "Speichern"); #key oder #element-id in der URL öffnet den Tab.
  (function tabs() {
    const root = document.querySelector("[data-tabs]");
    if (!root) return;
    const links = [...root.querySelectorAll('.tabs a[href^="#"]')];
    const keys = links.map(a => a.getAttribute("href").slice(1));
    const store = "tcx-tab-" + location.pathname;
    const show = (key, scrollTo) => {
      if (!keys.includes(key)) key = keys[0];
      root.querySelectorAll("[data-tab]").forEach(el => el.classList.toggle("tab-on", el.dataset.tab.split(" ").includes(key)));
      links.forEach(a => a.classList.toggle("current", a.getAttribute("href") === "#" + key));
      try { sessionStorage.setItem(store, key); } catch (e) { /* privater Modus */ }
      if (scrollTo) setTimeout(() => scrollTo.scrollIntoView({block: "start"}), 0);
    };
    window.showTab = key => show(key);
    const fromHash = () => {
      const h = decodeURIComponent(location.hash.slice(1));
      if (keys.includes(h)) { show(h); return true; }
      const el = h && document.getElementById(h);
      const panel = el && el.closest("[data-tab]");
      if (panel) { show(panel.dataset.tab.split(" ")[0], el); return true; }
      return false;
    };
    links.forEach(a => a.addEventListener("click", ev => {
      ev.preventDefault();
      const key = a.getAttribute("href").slice(1);
      show(key);
      history.replaceState(null, "", "#" + key);
    }));
    window.addEventListener("hashchange", fromHash);
    root.classList.add("has-tabs");
    if (!fromHash()) {
      let saved = null;
      try { saved = sessionStorage.getItem(store); } catch (e) { /* privater Modus */ }
      show(saved || keys[0]);
    }
    // Ungültiges Feld in einem verborgenen Tab: Tab öffnen, damit der Browser die Meldung zeigen kann
    document.addEventListener("invalid", ev => {
      const panel = ev.target.closest && ev.target.closest("[data-tab]");
      if (panel && !panel.classList.contains("tab-on")) show(panel.dataset.tab.split(" ")[0]);
    }, true);
  })();

  // Bereiche je nach Auswahl ein-/ausblenden
  function toggle(selectId, attr) {
    const sel = document.getElementById(selectId);
    const apply = () => document.querySelectorAll(`[${attr}]`).forEach(el => {
      el.hidden = !el.getAttribute(attr).split(" ").includes(sel.value);
    });
    sel.addEventListener("change", apply);
    apply();
  }
  toggle("auth_mode", "data-auth");
  toggle("query_mode", "data-query");
  toggle("sync_target", "data-target");

  // Wirksame Datenquelle (selection | archive | file) aus „Datenquelle“ (Synchronisation) und
  // „Abfrageart“ (SuperOffice-Daten) – steuert alle Elemente mit data-src
  (function sourceMode() {
    const ds = document.getElementById("data_source"), qm = document.getElementById("query_mode");
    const apply = () => {
      const mode = ds.value === "file" ? "file" : qm.value;
      document.querySelectorAll("[data-src]").forEach(el => {
        el.hidden = !el.getAttribute("data-src").split(" ").includes(mode);
      });
    };
    ds.addEventListener("change", apply); qm.addEventListener("change", apply);
    apply();
  })();

  // Exchange: Ordnername nur ohne „Standard-Kontaktordner verwenden“
  const exDefault = document.getElementById("ex_default_folder"), exFolder = document.getElementById("ex_folder");
  if (exDefault && exFolder) {
    const sync = () => { exFolder.disabled = exDefault.checked; };
    exDefault.addEventListener("change", sync); sync();
  }

  // Limit nur editierbar, wenn Teildateien aktiv sind
  const split = document.getElementById("csv_split");
  const partSize = document.getElementById("csv_part_size");
  const applySplit = () => { partSize.disabled = !split.checked; };
  split.addEventListener("change", applySplit);
  applySplit();

  // Zuordnungszeile hinzufügen
  function addMapRow(field = "", template = "", prefix = "map") {
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td><input type="text" name="${prefix}_field" list="tcxfields"></td>
      <td><input type="text" name="${prefix}_template" spellcheck="false"></td>
      <td><button type="button" class="link danger">${window.tr("remove")}</button></td>`;
    const [f, t] = tr.querySelectorAll("input");
    f.value = field; t.value = template;
    tr.querySelector("button").addEventListener("click", () => tr.remove());
    document.getElementById(prefix + "rows").appendChild(tr);
    return tr;
  }
  document.querySelectorAll("[data-addmap]").forEach(btn => btn.addEventListener("click",
    () => addMapRow("", "", btn.dataset.addmap).querySelector("input").focus()));

  // Standardwerte für die gewählte SuperOffice-Quelle einsetzen
  document.getElementById("apply_preset").addEventListener("click", () => {
    const mode = document.getElementById("query_mode").value;
    const p = (window.PRESETS || {})[mode];
    if (!p || !confirm(tr("Replace columns, key column and field mapping with the default values?"))) return;
    document.getElementById("so_columns").value = p.columns.join("\n");
    document.querySelector("[name=superoffice_key_column]").value = p.key_column;
    document.getElementById("so_updated_columns").value = p.updated_columns.join(", ");
    document.getElementById("maprows").replaceChildren();
    p.mapping.forEach(m => addMapRow(m.field, m.template));
  });

  // Verbindungstests
  const box = document.getElementById("testresult");
  const body = document.getElementById("testbody");

  function el(tag, text, cls) {
    const e = document.createElement(tag);
    if (text !== undefined) e.textContent = text;
    if (cls) e.className = cls;
    return e;
  }

  function table(rows, columns) {
    const wrap = el("div", undefined, "table-wrap");
    const t = el("table");
    const hr = el("tr");
    columns.forEach(c => hr.appendChild(el("th", c)));
    const thead = el("thead"); thead.appendChild(hr); t.appendChild(thead);
    const tb = el("tbody");
    rows.forEach(r => {
      const tr = el("tr");
      columns.forEach(c => tr.appendChild(el("td", r[c] == null ? "" : String(typeof r[c] === "object" ? JSON.stringify(r[c]) : r[c]))));
      tb.appendChild(tr);
    });
    t.appendChild(tb); wrap.appendChild(t);
    return wrap;
  }

  document.querySelectorAll("[data-test]").forEach(btn => btn.addEventListener("click", async () => {
    const which = btn.getAttribute("data-test");
    box.hidden = false;
    body.replaceChildren(el("p", tr("Testing connection …"), "muted"));
    btn.disabled = true;
    try {
      const r = await fetch(`/api/test/${which}`, {
        method: "POST", credentials: "same-origin", headers: {"X-CSRF-Token": window.CSRF}
      });
      if (r.status === 401) { location.href = "/login"; return; }
      const d = await r.json();
      body.replaceChildren();
      if (!d.ok) {
        body.appendChild(el("div", d.error || d.detail || tr("Error"), "flash flash-err"));
      } else if (which === "webhook") {
        body.appendChild(el("div", tr("Webhook status in SuperOffice: {state}", {state: d.state}), d.active ? "flash flash-ok" : "flash flash-warn"));
        const dl = el("p", undefined, "small");
        [[tr("Target"), d.target], [tr("Events"), (d.events || []).join(", ")], [tr("Total calls"), d.calls],
         [tr("Total errors"), d.errors], [tr("Consecutive errors"), d.consecutive], [tr("Last error"), d.last_error || "–"],
         [tr("Last received here"), `${d.last_received} ${d.last_event || ""}`]].forEach(([k, v]) => {
          dl.appendChild(el("b", k + ": ")); dl.appendChild(document.createTextNode(v == null ? "–" : String(v)));
          dl.appendChild(el("br"));
        });
        body.appendChild(dl);
      } else if (which === "exchange") {
        body.appendChild(el("div", d.folder_exists
          ? tr("Connection to Exchange successful – {mailbox}, {folder}: {contacts} contacts, {managed} of them managed by this app.",
               {mailbox: d.mailbox, folder: d.folder, contacts: d.contacts, managed: d.managed})
          : tr("Connection to Exchange successful – {mailbox}: {folder} does not exist yet and will be created on the first run.",
               {mailbox: d.mailbox, folder: d.folder}),
          "flash flash-ok"));
      } else if (which === "3cx") {
        body.appendChild(el("div", tr("Connection to 3CX successful – {contacts} contacts in the company phonebook.", {contacts: d.contacts}), "flash flash-ok"));
      } else {
        body.appendChild(el("div", tr("{source}: {count} sample records read.", {source: d.source, count: d.count}), "flash flash-ok"));
        if (d.missing && d.missing.length) {
          body.appendChild(el("div", tr("SuperOffice did not return these requested columns (column name unknown for this source): {columns}",
            {columns: d.missing.join(", ")}), "flash flash-warn"));
        }
        body.appendChild(el("h3", tr("Returned columns")));
        body.appendChild(el("p", d.columns.join(", ") || tr("(none)"), "mono small"));
        if (d.rows.length) {
          body.appendChild(el("h3", tr("Raw data")));
          body.appendChild(table(d.rows, d.columns));
          const fields = [];
          d.preview.forEach(p => Object.keys(p).forEach(k => { if (!fields.includes(k)) fields.push(k); }));
          body.appendChild(el("h3", tr("Preview: how it will be created in 3CX")));
          body.appendChild(table(d.preview, fields));
        }
      }
    } catch (e) {
      body.replaceChildren(el("div", tr("Error: {error}", {error: e}), "flash flash-err"));
    } finally {
      btn.disabled = false;
      box.scrollIntoView({behavior: "smooth"});
    }
  }));
})();
