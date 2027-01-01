"use strict";

// Keep navigation local to this tab and account. Never persist form contents.
(() => {
  const { user, view } = document.body.dataset;
  if (user) {
    // Hide the frozen document before the browser takes a history snapshot.
    window.addEventListener("pagehide", () => {
      document.documentElement.style.visibility = "hidden";
    });
    window.addEventListener("pageshow", event => {
      if (event.persisted && document.documentElement.style.visibility === "hidden") {
        // Fresh GET also checks object permissions after revocation or account change.
        location.replace(location.pathname + location.search);
      }
    });
  }
  const key = "lapki.navigation";
  let state;
  try {
    state = JSON.parse(sessionStorage.getItem(key));
    if (!user || state?.user !== user) {
      sessionStorage.removeItem(key);
      state = { user, sections: {}, pages: {} };
    }
  } catch {
    return;
  }
  if (!user) return;

  const page = location.pathname + location.search;
  const nav = document.querySelector("nav");
  const active = nav?.querySelector('[aria-current="page"]');
  const landing = ["today", "calendar", "pets", "pet", "diaries", "diary", "reports", "report"];
  function rememberSection() {
    if (!active || !landing.includes(view)) return;
    const root = active.pathname;
    if (nav.dataset.pet) {
      // Resolve the previous pet against current access when the link is opened.
      const query = new URLSearchParams(location.search);
      query.set("resume", nav.dataset.pet);
      state.sections[root] = root + "?" + query;
    } else {
      state.sections[root] = view === "calendar" ? page : root;
    }
  }
  rememberSection();

  // Clicking the active section still opens its index (for example all pets).
  const defaults = new Map([...nav.querySelectorAll("a")].map(a => [a, a.pathname]));
  function updateLinks() {
    for (const [link, root] of defaults) {
      const target = new URL(state.sections[root] || root, location.origin);
      link.href = link !== active && target.origin === location.origin && target.pathname === root
        ? target.href : root;
    }
  }
  updateLinks();

  const filters = document.querySelector(".month-filters");
  const buttons = () => [...document.querySelectorAll("#visibility button")];
  const saved = state.pages[page];
  document.addEventListener("DOMContentLoaded", () => {
    if (!saved) return;
    if (filters) filters.open = saved.open;
    for (const button of buttons()) {
      if (saved.hidden.includes(button.textContent)) button.click();
    }
  });

  let resetPage = null;
  function save() {
    // Live catalog filters can replace the URL without loading a new document.
    const currentPage = location.pathname + location.search;
    delete state.pages[currentPage];
    state.pages[currentPage] = {
      y: window.scrollY,
      open: Boolean(filters?.open),
      hidden: buttons().filter(b => b.getAttribute("aria-pressed") === "false").map(b => b.textContent)
    };
    if (resetPage !== null && state.pages[resetPage]) state.pages[resetPage].hidden = [];
    const pages = Object.keys(state.pages);
    if (pages.length > 100) delete state.pages[pages[0]];
    try { sessionStorage.setItem(key, JSON.stringify(state)); } catch {}
  }
  window.addEventListener("pagehide", save);
  window.addEventListener("pageshow", event => {
    resetPage = null;
    if (event.persisted) {
      // A cached document may have older links than the pages visited since.
      const latest = JSON.parse(sessionStorage.getItem(key));
      if (latest?.user === user) {
        state = latest;
        rememberSection();
        updateLinks();
      }
      return;
    }
    if (!saved || location.hash || view === "reminders") return;
    // Show the pet's name and warning before the confirmation controls on every visit.
    if (view === "delete_pet") return;
    // Keep the conflict and the new draft visible after submitting a long form.
    if (["edit_pet", "edit_observation"].includes(view) && document.querySelector("main form [role=alert], main form [role=status], main form .errorlist")) return;
    if (["edit_course", "edit_rx"].includes(view) && document.querySelector("main [role=alert], main form .errorlist")) return;
    // Keep publication feedback visible after a POST from the bottom of a long preview.
    if (view === "rx" && document.querySelector("main > [role=status]")) return;
    const restore = () => window.scrollTo({ top: saved.y, behavior: "instant" });
    restore();
    document.fonts.ready.then(restore);
  });
  // Capture the position before navigating, including ordinary links back from a detail view.
  document.addEventListener("click", event => {
    const link = event.target.closest("a[href]");
    if (!link) return;
    if (link.hasAttribute("data-calendar-reset") && !event.defaultPrevented &&
        event.button === 0 && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) {
      resetPage = link.pathname + link.search;
    }
    save();
  }, true);

  const deletePetForm = document.querySelector("form[data-delete-pet]");
  deletePetForm?.addEventListener("submit", () => {
    const { deletePet, petPath } = deletePetForm.dataset;
    for (const [section, target] of Object.entries(state.sections)) {
      const url = new URL(target, location.origin);
      if (url.pathname.startsWith(petPath) || url.searchParams.get("pet") === deletePet ||
          url.searchParams.get("resume") === deletePet) {
        delete state.sections[section];
      }
    }
    save();
  });
})();
