"use strict";

// Run before the stylesheets so the first frame uses the saved theme.
(() => {
  const key = "lapki.theme";
  const system = window.matchMedia("(prefers-color-scheme: dark)");
  const root = document.documentElement;
  let preference = "system";
  let picker;

  function applyTheme() {
    const dark = preference === "dark" || (preference === "system" && system.matches);
    const theme = dark ? "dark" : "light";
    if (picker) picker.querySelector(`[value="${preference}"]`).checked = true;
    if (root.dataset.bsTheme === theme) return;
    root.dataset.bsTheme = theme;
    document.dispatchEvent(new Event("themechange"));
  }

  function restoreTheme() {
    try {
      const saved = localStorage.getItem(key);
      preference = saved === "dark" || saved === "light" ? saved : "system";
    } catch {
      // Storage can be disabled. Keep the current choice for this page.
    }
    applyTheme();
  }

  restoreTheme();
  system.addEventListener("change", applyTheme);
  window.addEventListener("storage", event => {
    if (event.key === key || event.key === null) restoreTheme();
  });
  window.addEventListener("pageshow", event => {
    // History navigation can restore old radio values after DOMContentLoaded.
    if (event.persisted) restoreTheme();
    else applyTheme();
  });
  document.addEventListener("DOMContentLoaded", () => {
    picker = document.querySelector(".theme-picker");
    if (!picker) return;
    applyTheme();
    picker.hidden = false;
    picker.addEventListener("change", event => {
      preference = event.target.value;
      applyTheme();
      try {
        localStorage.setItem(key, preference);
      } catch {
        // The switch still works without persistent storage.
      }
    });
  });
})();
