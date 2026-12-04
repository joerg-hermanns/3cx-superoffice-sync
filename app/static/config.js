(function () {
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
  toggle("source_mode", "data-src");
  toggle("sync_target", "data-target");

  // Limit nur editierbar, wenn Teildateien aktiv sind
  const split = document.getElementById("csv_split");
  const partSize = document.getElementById("csv_part_size");
  const applySplit = () => { partSize.disabled = !split.checked; };
  split.addEventListener("change", applySplit);
  applySplit();

  // Zuordnungszeile hinzufügen
  function addMapRow(field = "", template = "") {
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td><input type="text" name="map_field" list="tcxfields"></td>
      <td><input type="text" name="map_template" spellcheck="false"></td>
      <td><button type="button" class="link danger">entfernen</button></td>`;
    const [f, t] = tr.querySelectorAll("input");
    f.value = field; t.value = template;
    tr.querySelector("button").addEventListener("click", () => tr.remove());
    document.getElementById("maprows").appendChild(tr);
    return tr;
  }
  document.getElementById("addmap").addEventListener("click", () => addMapRow().querySelector("input").focus());

  // Standardwerte für die gewählte SuperOffice-Quelle einsetzen
  document.getElementById("apply_preset").addEventListener("click", () => {
    const mode = document.getElementById("source_mode").value;
    const p = (window.PRESETS || {})[mode];
    if (!p || !confirm("Spalten, Schlüsselspalte und Feldzuordnung durch die Standardwerte ersetzen?")) return;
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
    body.replaceChildren(el("p", "Teste Verbindung …", "muted"));
    btn.disabled = true;
    try {
      const r = await fetch(`/api/test/${which}`, {
        method: "POST", credentials: "same-origin", headers: {"X-CSRF-Token": window.CSRF}
      });
      if (r.status === 401) { location.href = "/login"; return; }
      const d = await r.json();
      body.replaceChildren();
      if (!d.ok) {
        body.appendChild(el("div", d.error || d.detail || "Fehler", "flash flash-err"));
      } else if (which === "webhook") {
        body.appendChild(el("div", `Webhook-Status in SuperOffice: ${d.state}`, d.active ? "flash flash-ok" : "flash flash-warn"));
        const dl = el("p", undefined, "small");
        [["Ziel", d.target], ["Ereignisse", (d.events || []).join(", ")], ["Aufrufe gesamt", d.calls],
         ["Fehler gesamt", d.errors], ["Fehler in Folge", d.consecutive], ["Letzter Fehler", d.last_error || "–"],
         ["Zuletzt hier empfangen", `${d.last_received} ${d.last_event || ""}`]].forEach(([k, v]) => {
          dl.appendChild(el("b", k + ": ")); dl.appendChild(document.createTextNode(v == null ? "–" : String(v)));
          dl.appendChild(el("br"));
        });
        body.appendChild(dl);
      } else if (which === "3cx") {
        body.appendChild(el("div", `Verbindung zu 3CX erfolgreich – ${d.contacts} Kontakte im Firmen-Telefonbuch.`, "flash flash-ok"));
      } else {
        body.appendChild(el("div", `${d.source}: ${d.count} Beispieldatensätze gelesen.`, "flash flash-ok"));
        if (d.missing && d.missing.length) {
          body.appendChild(el("div", "Diese angeforderten Spalten hat SuperOffice nicht geliefert (Spaltenname bei dieser Quelle unbekannt): "
            + d.missing.join(", "), "flash flash-warn"));
        }
        body.appendChild(el("h3", "Gelieferte Spalten"));
        body.appendChild(el("p", d.columns.join(", ") || "(keine)", "mono small"));
        if (d.rows.length) {
          body.appendChild(el("h3", "Rohdaten"));
          body.appendChild(table(d.rows, d.columns));
          const fields = [];
          d.preview.forEach(p => Object.keys(p).forEach(k => { if (!fields.includes(k)) fields.push(k); }));
          body.appendChild(el("h3", "Vorschau: so wird es in 3CX angelegt"));
          body.appendChild(table(d.preview, fields));
        }
      }
    } catch (e) {
      body.replaceChildren(el("div", "Fehler: " + e, "flash flash-err"));
    } finally {
      btn.disabled = false;
      box.scrollIntoView({behavior: "smooth"});
    }
  }));
})();
