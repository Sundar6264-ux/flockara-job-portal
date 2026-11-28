/* /fit page only. Dependency-free, same shape as app.js: a fetch plus a DOM
   swap, every element guarded by existence so app.js's own guards and this
   file never collide. The detail drawer and nothing else is shared with
   app.js (both wire #drawer at document.body). */
(function () {
  "use strict";
  const $ = (s, r) => (r || document).querySelector(s);
  const $$ = (s, r) => Array.from((r || document).querySelectorAll(s));

  const search = $("#fit-search");
  const results = $("#fit-results");
  const history = $("#fit-history");
  const hiddenResume = $("#fit-resume-text");
  if (!search || !results || !history || !hiddenResume) return;

  async function post(url, body) {
    const res = await fetch(url, { method: "POST", body });
    if (res.status === 401) { window.location.href = "/"; return ""; }
    return res.text();
  }

  function loadedEl() { return $("#fit-resume-loaded"); }
  function resumeText() { const el = loadedEl(); return el ? el.value : ""; }
  function resumeVersion() { const el = loadedEl(); return (el && el.dataset.version) || ""; }

  function syncResume() { hiddenResume.value = resumeText(); }

  /* ---- polling for in-progress operations ---- */
  const timers = new Map();
  function schedulePolls(root) {
    $$("[data-poll]", root || document).forEach((card) => {
      const id = card.getAttribute("data-poll");
      if (timers.has(id)) return;
      const t = setTimeout(async () => {
        timers.delete(id);
        const live = document.querySelector('.fit-op[data-op="' + id + '"]');
        if (!live) return;
        try {
          const res = await fetch("/fit/op/" + id + "?rv=" + encodeURIComponent(resumeVersion()));
          if (!res.ok) return;
          const tmp = document.createElement("div");
          tmp.innerHTML = (await res.text()).trim();
          const fresh = tmp.firstElementChild;
          if (fresh) { live.replaceWith(fresh); schedulePolls(fresh.parentElement || document); }
        } catch (e) { /* try again on the next tick */ schedulePolls(document); }
      }, 1500);
      timers.set(id, t);
    });
  }

  /* ---- resume load / clear ---- */
  function wireResume() {
    const loadBtn = $("#fit-resume-load");
    if (loadBtn) {
      loadBtn.addEventListener("click", async () => {
        const fd = new FormData();
        const file = $("#fit-resume-file");
        const paste = $("#fit-resume-paste");
        if (file && file.files[0]) fd.append("file", file.files[0]);
        if (paste && paste.value.trim()) fd.append("pasted", paste.value);
        loadBtn.textContent = "Reading...";
        try {
          $("#fit-resume-slot").innerHTML = await post("/fit/resume", fd);
        } finally { wireResume(); syncResume(); refreshHistory(); }
      });
    }
    const clearBtn = $("#fit-resume-clear");
    if (clearBtn) {
      clearBtn.addEventListener("click", async () => {
        $("#fit-resume-slot").innerHTML = await post("/fit/resume", new FormData());
        wireResume(); syncResume(); refreshHistory();
      });
    }
  }
  wireResume();
  syncResume();

  /* ---- retrieval ---- */
  search.addEventListener("submit", async (e) => {
    e.preventDefault();
    syncResume();
    results.innerHTML = '<p class="empty">Retrieving...</p>';
    const fd = new FormData(search);
    fd.set("resume_text", resumeText());
    results.innerHTML = await post("/fit/search", fd);
  });

  /* ---- insert or replace a card by its operation id, so re-assessing the
     same role never shows the card twice ---- */
  function upsertCard(card) {
    const id = card.getAttribute("data-op");
    const existing = id && document.querySelector('#fit-history .fit-op[data-op="' + id + '"]');
    if (existing) {
      existing.replaceWith(card);
    } else {
      let list = $(".fit-history-list", history);
      if (!list) { history.innerHTML = '<div class="fit-history-list"></div>'; list = $(".fit-history-list", history); }
      list.insertBefore(card, list.firstChild);
    }
    schedulePolls(card.parentElement || document);
  }

  /* ---- assess / re-assess (delegated) ---- */
  document.body.addEventListener("click", async (e) => {
    const btn = e.target.closest(".fit-assess-btn, .fit-reassess-btn");
    if (!btn) return;
    if (!resumeText()) { alert("Load a resume first."); return; }
    btn.disabled = true;
    btn.textContent = "Starting...";
    const fd = new FormData();
    fd.append("resume_text", resumeText());
    fd.append("posting_id", btn.getAttribute("data-posting"));
    const html = await post("/fit/assess", fd);
    const tmp = document.createElement("div");
    tmp.innerHTML = html.trim();
    upsertCard(tmp.firstElementChild);
    btn.disabled = false;
    btn.textContent = btn.classList.contains("fit-reassess-btn") ? "Re-assess with current resume" : "Assess fit";
  });

  /* ---- clarification submit (delegated) ---- */
  document.body.addEventListener("submit", async (e) => {
    const form = e.target.closest(".fit-clarify");
    if (!form) return;
    e.preventDefault();
    const card = form.closest(".fit-op");
    const submitBtn = form.querySelector('button[type="submit"]');
    if (submitBtn) { submitBtn.disabled = true; submitBtn.textContent = "Re-assessing..."; }
    const html = await post("/fit/clarify/" + form.getAttribute("data-op"), new FormData(form));
    const tmp = document.createElement("div");
    tmp.innerHTML = html.trim();
    const fresh = tmp.firstElementChild;
    if (fresh && card) { card.replaceWith(fresh); schedulePolls(fresh.parentElement || document); }
  });

  /* ---- history refresh ---- */
  async function refreshHistory() {
    try {
      const res = await fetch("/fit/history?rv=" + encodeURIComponent(resumeVersion()));
      if (res.ok) { history.innerHTML = await res.text(); schedulePolls(history); }
    } catch (e) { /* leave the current list in place */ }
  }

  /* ---- admin: rebuild index ---- */
  const rebuild = $("#fit-rebuild");
  if (rebuild) {
    rebuild.addEventListener("click", async () => {
      rebuild.disabled = true;
      try {
        const res = await fetch("/fit/index/rebuild", { method: "POST" });
        const data = await res.json();
        const line = $("#fit-index-line");
        if (line) line.append(" " + (data.message || data.error || ""));
      } finally { rebuild.disabled = false; }
    });
  }

  /* first load: pick up anything already mid-assessment */
  schedulePolls(document);
})();
