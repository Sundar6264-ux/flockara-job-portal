/* Shared across every page (loaded by base.html). Deliberately dependency-free:
   the whole tool must work on a box with no internet, and everything here is a
   fetch plus a DOM swap. Guards every page-specific element by existence, since
   the dashboard, My Downloads, Account and Admin pages each use a different
   subset of these. */
(function () {
  "use strict";
  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  async function post(url, body) {
    const res = await fetch(url, { method: "POST", body });
    if (res.status === 401) {          // session expired mid-session
      window.location.href = "/";
      return "";
    }
    return res.text();
  }

  /* ---- detail drawer: dashboard's live results AND My Downloads' static list ---- */
  const drawer = $("#drawer");
  const drawerContent = $("#drawer-content");
  const scrim = $("#scrim");

  if (drawer && drawerContent && scrim) {
    function openDrawer() { drawer.hidden = false; scrim.hidden = false; }
    function closeDrawer() { drawer.hidden = true; scrim.hidden = true; }

    document.body.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-detail]");
      if (!btn) return;
      openDrawer();
      drawerContent.innerHTML = '<div class="drawer-body"><p class="muted">Loading…</p></div>';
      const res = await fetch("/job/" + btn.dataset.detail);
      drawerContent.innerHTML = await res.text();
      drawerContent.scrollTop = 0;
      document.dispatchEvent(new CustomEvent("jp:drawer"));
    });
    const closeBtn = $("#drawer-close");
    if (closeBtn) closeBtn.addEventListener("click", closeDrawer);
    scrim.addEventListener("click", closeDrawer);
    document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeDrawer(); });
  }

  /* ---- "mark downloaded" toggle: results list, detail drawer, My Downloads ---- */
  document.body.addEventListener("click", async (e) => {
    const btn = e.target.closest(".dl-toggle");
    if (!btn) return;
    btn.disabled = true;
    try {
      const fd = new FormData();
      fd.append("posting_id", btn.dataset.posting);
      const html = await post("/downloads/toggle", fd);
      const tmp = document.createElement("div");
      tmp.innerHTML = html.trim();
      const fresh = tmp.firstElementChild;
      btn.replaceWith(fresh);
      const row = fresh.closest(".job");
      if (row) row.classList.toggle("downloaded", fresh.classList.contains("dl-on"));
    } catch (err) {
      btn.disabled = false;
      alert("Could not update: " + err);
    }
  });

  /* ==== everything below is the /jobs search dashboard only ==== */
  const filters = $("#filters");
  const results = $("#results");
  const exportBtn = $("#export-btn");
  const selCount = $("#selcount");
  const selectAll = $("#select-all");
  const candidateField = $("#candidate");
  const MAX_SELECTION = 500;

  if (!filters || !results || !exportBtn) return;

  /* ---- Location: multiple picks as chips, each its own hidden name="location"
     input so FormData collects them the same way it already does for the
     ats/workplace checkboxes - _build_clauses() in search.py ORs them
     together. The dropdown itself is a custom dark-theme menu instead of
     the browser's own <datalist> popup (unstyled, and on at least one real
     browser it showed up as a jarring light panel on an otherwise dark
     page); it reads suggestions from the same server-rendered
     #location-options data, just renders them itself. The text input stays
     free-text throughout - typing something not in the list and pressing
     Enter adds it as a chip too, so nothing that worked before is lost. */
  (function () {
    const input = $("#location-input");
    const menu = $("#location-menu");
    const chips = $("#location-chips");
    const field = $("#location-field");
    if (!input || !menu || !chips || !field) return;

    const allOptions = $$("#location-options option").map((o) => o.value);
    field._addChip = (value) => addChip(value);   // used by the saved filters restore below
    const selected = [];
    let activeIndex = -1;

    function addChip(value) {
      value = value.trim();
      if (!value || selected.includes(value)) return;
      selected.push(value);

      const hidden = document.createElement("input");
      hidden.type = "hidden";
      hidden.name = "location";
      hidden.value = value;

      const chip = document.createElement("span");
      chip.className = "chip";
      chip.textContent = value;
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "chip-remove";
      remove.setAttribute("aria-label", "Remove " + value);
      remove.textContent = "×";
      remove.addEventListener("click", () => {
        selected.splice(selected.indexOf(value), 1);
        hidden.remove();
        chip.remove();
        input.focus();
      });
      chip.appendChild(remove);

      chips.appendChild(hidden);
      chips.appendChild(chip);
      input.value = "";
      close();
    }

    function matchesFor(query) {
      const q = query.trim().toLowerCase();
      if (!q) return [];
      return allOptions
        .filter((o) => !selected.includes(o) && o.toLowerCase().includes(q))
        .slice(0, 12);
    }

    function render(matches) {
      menu.innerHTML = "";
      matches.forEach((value, i) => {
        const li = document.createElement("li");
        li.className = "combo-option" + (i === activeIndex ? " is-active" : "");
        li.textContent = value;
        // mousedown, not click: fires before the input's blur, so the menu
        // is still open (and this listener still runs) when a suggestion
        // is picked with the mouse.
        li.addEventListener("mousedown", (e) => {
          e.preventDefault();
          addChip(value);
        });
        menu.appendChild(li);
      });
    }

    function open(matches) {
      render(matches);
      menu.hidden = matches.length === 0;
    }

    function close() {
      menu.hidden = true;
      activeIndex = -1;
    }

    input.addEventListener("input", () => { activeIndex = -1; open(matchesFor(input.value)); });
    input.addEventListener("focus", () => open(matchesFor(input.value)));
    input.addEventListener("blur", close);

    input.addEventListener("keydown", (e) => {
      const matches = matchesFor(input.value);
      if (e.key === "ArrowDown" && !menu.hidden) {
        e.preventDefault();
        activeIndex = Math.min(activeIndex + 1, matches.length - 1);
        render(matches);
      } else if (e.key === "ArrowUp" && !menu.hidden) {
        e.preventDefault();
        activeIndex = Math.max(activeIndex - 1, 0);
        render(matches);
      } else if (e.key === "Enter") {
        // A highlighted suggestion wins; otherwise whatever was typed - the
        // free-text path, so a place not in the list can still be added.
        e.preventDefault();
        if (!menu.hidden && activeIndex >= 0 && matches[activeIndex]) {
          addChip(matches[activeIndex]);
        } else if (input.value.trim()) {
          addChip(input.value);
        }
      } else if (e.key === "Escape") {
        close();
      } else if (e.key === "Backspace" && !input.value && selected.length) {
        // Empty box, hit backspace again: drop the most recent chip, the
        // same shorthand every tag-style input (email "To" fields, etc) uses.
        selected.pop();
        chips.lastChild.remove();  // the visible chip
        chips.lastChild.remove();  // its paired hidden input
      }
    });
  })();

  function formData() {
    const fd = new FormData(filters);
    const resume = $("#resume_text");
    if (resume && !fd.has("resume_text")) fd.append("resume_text", resume.value);
    return fd;
  }

  /* ---- search ---- */
  // Only the newest search may paint results: the automatic one on arrival can
  // come back after a search the person started themselves, and must not
  // overwrite it.
  let searchSeq = 0;
  async function runSearch() {
    const mine = ++searchSeq;
    results.innerHTML = '<p class="empty">Searching…</p>';
    let html;
    try {
      html = await post("/search", formData());
    } catch (err) {
      html = '<p class="empty" role="alert">We could not run that search just now. Check your connection and try again.<br><button type="button" class="btn small" data-retry-search>Try again</button></p>';
    }
    if (mine !== searchSeq) return;
    results.innerHTML = html;
    syncSelection();
    document.dispatchEvent(new CustomEvent("jp:results"));
  }
  results.addEventListener("click", (e) => {
    if (e.target.closest("[data-retry-search]")) runSearch();
  });

  filters.addEventListener("submit", (e) => { e.preventDefault(); saveFilters(); runSearch(); });

  /* ---- remember the last search in this browser, and run it on arrival ----
     The page used to open empty until Find jobs was pressed, and every visit
     started from blank filters. Only the filter fields are kept (never the
     resume text), in this browser's localStorage, and every read and write is
     guarded: private windows and blocked storage just behave as before. */
  const SAVED_KEY = "jp.filters.v1";
  const SKIP = new Set(["resume_text", "location"]);

  function saveFilters() {
    const saved = { location: $$('#location-chips input[name="location"]').map((i) => i.value) };
    $$("input, select", filters).forEach((el) => {
      if (!el.name || SKIP.has(el.name) || el.type === "file" || el.type === "hidden") return;
      if (el.type === "checkbox" || el.type === "radio") {
        if (el.checked) (saved[el.name] = saved[el.name] || []).push(el.value);
      } else if (el.value || el.tagName === "SELECT") {
        saved[el.name] = el.value;   // a select's "" (Any) is a real choice, not a gap
      }
    });
    try { localStorage.setItem(SAVED_KEY, JSON.stringify(saved)); } catch (err) { /* storage off */ }
  }

  function restoreFilters() {
    let saved = null;
    try { saved = JSON.parse(localStorage.getItem(SAVED_KEY) || "null"); } catch (err) { saved = null; }
    if (!saved || typeof saved !== "object") return;
    $$("input, select", filters).forEach((el) => {
      if (!el.name || SKIP.has(el.name) || el.type === "file" || el.type === "hidden") return;
      const v = saved[el.name];
      if (el.type === "checkbox" || el.type === "radio") {
        if (Array.isArray(v)) el.checked = v.includes(el.value);
      } else if (typeof v === "string") {
        if (el.tagName === "SELECT" && !$$("option", el).some((o) => o.value === v)) return;
        el.value = v;
      }
    });
    const lf = $("#location-field");
    if (lf && lf._addChip && Array.isArray(saved.location)) saved.location.forEach(lf._addChip);
    // Reopen Advanced filters when something inside it is set, so nothing is hidden.
    const adv = $("details.card", filters);
    if (adv && $$("input, select", adv).some(changedFromDefault)) adv.open = true;
  }

  function changedFromDefault(el) {
    if (el.type === "checkbox" || el.type === "radio") return el.checked !== el.defaultChecked;
    if (el.tagName === "SELECT") {
      const initial = $$("option", el).find((o) => o.defaultSelected) || el.options[0];
      return !!initial && el.value !== initial.value;
    }
    return el.value !== el.defaultValue;
  }

  const clearFilters = $("#clear-filters");
  if (clearFilters) {
    clearFilters.addEventListener("click", () => {
      try { localStorage.removeItem(SAVED_KEY); } catch (err) { /* storage off */ }
      window.location.reload();
    });
  }

  /* One click for the most common case among people on a student visa: US roles,
     hiding the ones that state a citizenship, clearance or no sponsorship rule. */
  const waPreset = $("#wa-preset");
  if (waPreset) {
    waPreset.addEventListener("click", () => {
      const set = (name, value) => { const el = $('[name="' + name + '"]', filters); if (el) el.value = value; };
      const country = $('select[name="country"]', filters);
      if (country && $$("option", country).some((o) => o.value === "United States")) country.value = "United States";
      set("wa_citizen", "hide"); set("wa_clearance", "hide"); set("wa_sponsor", "hide");
      saveFilters();
      runSearch();
    });
  }

  restoreFilters();
  runSearch();

  /* ---- selection ---- */
  function checks() { return $$(".jobcheck", results); }

  function syncSelection() {
    const boxes = checks();
    const picked = boxes.filter((b) => b.checked);
    selCount.textContent = picked.length + " selected";
    exportBtn.disabled = picked.length === 0;
    if (selectAll) {
      selectAll.checked = boxes.length > 0 && picked.length === boxes.length;
      selectAll.indeterminate = picked.length > 0 && picked.length < boxes.length;
    }
    boxes.forEach((b) => b.closest(".job").classList.toggle("selected", b.checked));
  }

  results.addEventListener("change", (e) => {
    if (!e.target.classList.contains("jobcheck")) return;
    if (e.target.checked && checks().filter((b) => b.checked).length > MAX_SELECTION) {
      e.target.checked = false;
      alert("You can export at most " + MAX_SELECTION + " jobs at once.");
    }
    syncSelection();
  });

  if (selectAll) {
    selectAll.addEventListener("change", () => {
      checks().slice(0, selectAll.checked ? MAX_SELECTION : undefined)
        .forEach((b) => { b.checked = selectAll.checked; });
      if (!selectAll.checked) checks().forEach((b) => { b.checked = false; });
      syncSelection();
    });
  }

  /* ---- export ---- */
  exportBtn.addEventListener("click", async () => {
    const picked = checks().filter((b) => b.checked);
    if (!picked.length) return;
    const fd = new FormData();
    picked.forEach((b) => fd.append("ids", b.value));
    fd.append("candidate", (candidateField.value || "candidate").trim());

    exportBtn.disabled = true;
    const original = exportBtn.textContent;
    exportBtn.textContent = "Building…";
    try {
      const res = await fetch("/export", { method: "POST", body: fd });
      if (!res.ok) throw new Error((await res.json()).error || res.statusText);
      // Read the server's filename so the count/date/name convention survives.
      const disp = res.headers.get("Content-Disposition") || "";
      const match = /filename="([^"]+)"/.exec(disp);
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = match ? match[1] : "jobs.zip";
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      // Exporting marks each job downloaded server-side; reflect it without a
      // full re-search so the just-exported rows show their new state.
      picked.forEach((b) => {
        const row = b.closest(".job");
        const toggle = row && row.querySelector(".dl-toggle");
        if (toggle && !toggle.classList.contains("dl-on")) {
          toggle.classList.add("dl-on");
          toggle.dataset.downloaded = "true";
          toggle.textContent = "✓ Downloaded";
          row.classList.add("downloaded");
        }
      });
    } catch (err) {
      alert("We could not build that download. Please try again in a moment.");
    } finally {
      exportBtn.textContent = original;
      syncSelection();
    }
  });

  /* ---- resume ---- */
  async function loadResume(body) {
    $("#resume-slot").innerHTML = await post("/resume", body);
    wireResume();
    const name = $("#candidate-src");
    if (name && !candidateField.value) candidateField.value = name.value;
  }

  function wireResume() {
    const loadBtn = $("#resume-load");
    if (loadBtn) {
      loadBtn.addEventListener("click", () => {
        const fd = new FormData();
        const file = $("#resume-file");
        const paste = $("#resume-paste");
        if (file && file.files[0]) fd.append("file", file.files[0]);
        if (paste && paste.value.trim()) fd.append("pasted", paste.value);
        loadBtn.textContent = "Reading…";
        loadResume(fd).finally(() => { loadBtn.textContent = "Load resume"; });
      });
    }
    const clearBtn = $("#resume-clear");
    if (clearBtn) clearBtn.addEventListener("click", () => loadResume(new FormData()));
    const fkList = $("[data-fk-resumes]");
    async function offerFlockaraResumes() {
      fkList.textContent = "Loading…";
      $("#fk-resumes").innerHTML = await post("/resume/flockara", new FormData());
      $$("[data-fk-resume]").forEach((b) => b.addEventListener("click", () => {
        const fd = new FormData();
        fd.append("flockara_resume", b.dataset.fkResume);
        b.textContent = "Reading…";
        loadResume(fd);
      }));
    }
    if (fkList) {
      fkList.addEventListener("click", offerFlockaraResumes);
      // Offer the person's Tailorbird resumes without a click: listing them is
      // free and nothing is loaded until one is chosen.
      if ($("[data-fk-autoload]")) offerFlockaraResumes();
    }
    const fkSave = $("[data-fk-save]");
    if (fkSave) fkSave.addEventListener("click", async () => {
      const fd = new FormData();
      fd.append("resume_text", ($("#resume_text") || {}).value || "");
      fkSave.disabled = true; fkSave.textContent = "Saving…";
      $("#fk-save").innerHTML = await post("/resume/save-flockara", fd);
    });
    const nameSrc = $("#candidate-src");
    if (nameSrc) nameSrc.addEventListener("input", () => { candidateField.value = nameSrc.value; });
  }
  wireResume();

  /* ---- refresh ---- */
  const panel = $("#refresh-panel");
  let pollTimer = null;

  function afterRefreshRender() {
    if ($("[data-poll]", panel)) {
      clearTimeout(pollTimer);
      pollTimer = setTimeout(pollRefresh, 1500);
    } else if ($("[data-reload]", panel)) {
      // Counts in the header are now stale; re-running the search is enough.
      if (checks().length) runSearch();
    }
  }

  async function pollRefresh() {
    const res = await fetch("/refresh/status");
    panel.innerHTML = await res.text();
    afterRefreshRender();
  }

  const refreshBtn = $("#refresh-btn");
  if (refreshBtn) {
    refreshBtn.addEventListener("click", async () => {
      panel.innerHTML = await post("/refresh", new FormData());
      afterRefreshRender();
    });
  }

  // A refresh started before this page loaded should still show progress.
  if (panel) pollRefresh();

  /* ---- password show/hide toggle (login, account password change) ----
     Wraps every password field on the page rather than requiring each
     template to opt in, so any future one gets this for free. Added after
     a real user couldn't tell why sign-in kept failing - with no way to
     see what was actually typed, a typo (extra character, wrong case,
     autocorrect) looks identical to a masked field either way. */
  $$('input[type="password"]').forEach((input) => {
    const wrap = document.createElement("span");
    wrap.className = "password-field";
    input.parentNode.insertBefore(wrap, input);
    wrap.appendChild(input);

    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "password-toggle";
    toggle.textContent = "Show";
    toggle.setAttribute("aria-label", "Show password");
    wrap.appendChild(toggle);

    toggle.addEventListener("click", () => {
      const nowShowing = input.type === "password";
      input.type = nowShowing ? "text" : "password";
      toggle.textContent = nowShowing ? "Hide" : "Show";
      toggle.setAttribute("aria-label", nowShowing ? "Hide password" : "Show password");
    });
  });
})();

/* Landing page enhancements. A separate block on purpose: the main block above
   returns early on any page without the dashboard's filter form, so nothing
   after that point ever runs on the sign in page. Everything here is
   enhancement only: without JS the page reads and the form still posts. */
(function () {
  "use strict";
  const fkHeader = document.getElementById("fk-header");
  const fkTop = document.getElementById("fk-top");
  if (fkHeader && fkTop && "IntersectionObserver" in window) {
    new IntersectionObserver((entries) => {
      fkHeader.classList.toggle("is-scrolled", !entries[0].isIntersecting);
    }).observe(fkTop);
  }

  const form = document.getElementById("signin-form");
  if (!form) return;
  const submit = document.getElementById("signin-submit");
  const idle = submit ? submit.textContent : "";

  // Show/hide password: the button ships hidden and only appears once JS can
  // make it work.
  const pw = document.getElementById("password");
  const toggle = form.querySelector("[data-pw-toggle]");
  if (pw && toggle) {
    toggle.hidden = false;
    toggle.addEventListener("click", () => {
      const showing = pw.type === "password";
      pw.type = showing ? "text" : "password";
      toggle.textContent = showing ? "Hide" : "Show";
      toggle.setAttribute("aria-pressed", showing ? "true" : "false");
      toggle.setAttribute("aria-label", showing ? "Hide password" : "Show password");
    });
  }

  // Focus the first field only where a keyboard is the likely input. On a phone
  // autofocus opens the on screen keyboard over the page before it is read.
  const idField = document.getElementById("identifier");
  if (idField && window.matchMedia("(min-width: 900px) and (hover: hover)").matches) {
    idField.focus({ preventScroll: true });
  }

  form.addEventListener("submit", (e) => {
    if (form.dataset.busy) { e.preventDefault(); return; }
    form.dataset.busy = "1";
    if (submit) { submit.setAttribute("aria-busy", "true"); submit.textContent = "Signing in"; }
  });
  // The back forward cache restores the busy state with the page; clear it.
  window.addEventListener("pageshow", () => {
    delete form.dataset.busy;
    if (submit) { submit.removeAttribute("aria-busy"); submit.textContent = idle; }
  });
})();

/* ---- fit check on results and in the drawer (fit_intelligence flag) ----
   Results arrive at once. The server also marks the rows it offered to
   Flockara for a deeper check (data-ai-poll on the list); this polls a small
   JSON endpoint until those settle, and fills each row's chip. The drawer
   loads its "Fit for your resume" panel after the job itself, and re-fetches
   it while a deeper check is running. Own block: the main one returns early on
   pages without the dashboard's filter form. */
(function () {
  "use strict";
  const resumeText = () => { const r = document.getElementById("resume_text"); return r ? r.value.trim() : ""; };
  let pollSeq = 0;

  async function pollChips(list, mine, round) {
    if (mine !== pollSeq || round > 36 || !document.body.contains(list)) return;
    const ids = (list.dataset.aiPoll || "").split(",").filter(Boolean);
    const text = resumeText();
    if (!ids.length || !text) return;
    const fd = new FormData();
    fd.append("resume_text", text);
    const prefs = document.getElementById("fk_prefs");
    if (prefs) fd.append("fk_prefs", prefs.value);
    ids.forEach((id) => fd.append("ids", id));
    let data = null;
    try {
      const res = await fetch("/fit/ai-status", { method: "POST", body: fd });
      if (res.ok) data = await res.json();
    } catch (err) { data = null; }
    if (mine !== pollSeq) return;
    const banner = document.querySelector(".fit-state");
    if (banner && data) {
      const show = data.state && data.state !== "ready" && data.state_text;
      banner.hidden = !show;
      if (show) { banner.textContent = data.state_text; banner.dataset.fitState = data.state; }
    }
    if (data && data.items) {
      Object.keys(data.items).forEach((id) => {
        const slot = list.querySelector('.aichip[data-ai-id="' + id + '"]');
        if (slot) slot.innerHTML = data.items[id].html;
      });
    }
    // The first answers can take a moment to be recorded, so keep asking a few
    // times even when nothing is pending yet; then stop once nothing is.
    if (round < 3 || (data && data.pending > 0)) {
      setTimeout(() => pollChips(list, mine, round + 1), round < 3 ? 1500 : 5000);
    }
  }

  document.addEventListener("jp:results", () => {
    const list = document.querySelector(".joblist[data-ai-poll]");
    const mine = ++pollSeq;
    if (list) setTimeout(() => pollChips(list, mine, 0), 1200);
  });

  let panelSeq = 0;
  async function loadPanel(slot, mine, round) {
    const text = resumeText();
    if (!text || mine !== panelSeq || !document.body.contains(slot) || round > 24) return;
    const fd = new FormData();
    fd.append("resume_text", text);
    const prefs = document.getElementById("fk_prefs");
    if (prefs) fd.append("fk_prefs", prefs.value);
    if (round > 0) fd.append("poll", "1");
    let html = "";
    try {
      const res = await fetch("/job/" + slot.dataset.posting + "/fit", { method: "POST", body: fd });
      if (res.ok) html = await res.text();
    } catch (err) { html = ""; }
    if (mine !== panelSeq || !document.body.contains(slot)) return;
    slot.innerHTML = html;
    if (slot.querySelector("[data-fit-poll]")) setTimeout(() => loadPanel(slot, mine, round + 1), 5000);
  }

  document.addEventListener("jp:drawer", () => {
    const slot = document.getElementById("fit-panel");
    const mine = ++panelSeq;
    if (slot && slot.dataset.posting) loadPanel(slot, mine, 0);
  });
})();


/* The filters sidebar is position:sticky so it stays beside a long results
   column. A sticky box taller than the viewport pins its TOP and takes its own
   bottom with it, so once a resume is loaded (the panel grows by the resume
   block) Advanced filters and Find jobs sit below the fold and are only
   reachable after scrolling past every result: the panel reads as frozen
   (owner report, 2026-09-23). Neither earlier attempt fixed this: an inner
   scroll region was its own scrollbar (dropped 2026-09-07) and plain sticky
   does not "scroll normally when tall", it pins. So: stick only while the
   panel actually fits, and let it scroll with the page when it does not. */
(() => {
  "use strict";
  const side = document.querySelector(".sidebar");
  if (!side) return;
  const GAP = 76;                       // .sidebar's top:60px plus a little air
  let tall = null;
  const measure = () => {
    const fits = side.offsetHeight <= window.innerHeight - GAP;
    const next = !fits;
    if (next === tall) return;          // no thrash: only touch the class on a real change
    tall = next;
    side.classList.toggle("sidebar--tall", next);
  };
  measure();
  window.addEventListener("resize", measure, { passive: true });
  document.addEventListener("jp:results", measure);
  if (window.ResizeObserver) new ResizeObserver(measure).observe(side);
  // <details> opening (Advanced filters) and the resume panel swapping both
  // change the height without a resize event.
  side.addEventListener("toggle", measure, true);
})();
