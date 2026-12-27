"use strict";

(() => {
  const form = document.querySelector(".med-catalog");
  const search = form.querySelector('input[type="search"]');
  const filters = form.querySelector(".med-filters");
  const selects = [...filters.querySelectorAll("select")];
  const drawer = document.getElementById("med-drawer");
  const open = document.getElementById("med-open");
  const active = document.getElementById("med-active");
  const error = document.getElementById("med-error");
  const output = form.querySelector(".med-output");
  const narrow = matchMedia("(max-width: 1000px)");
  let list = document.getElementById("med-list");
  let timer, controller;

  // Keep the same fields and their values when the viewport changes.
  function layout() {
    drawer.close();
    open.hidden = !narrow.matches;
    if (narrow.matches) drawer.append(filters);
    else drawer.after(filters);
  }

  if (drawer.showModal) {
    layout();
    narrow.addEventListener("change", layout);
    open.addEventListener("click", () => drawer.showModal());
    drawer.addEventListener("click", event => {
      if (event.target === drawer || event.target.closest("[data-med-close]")) drawer.close();
    });
  }

  function updateActive() {
    const count = selects.filter(field => field.value).length;
    active.textContent = count ? String(count) : "";
  }

  function showCount(value) {
    for (const label of form.querySelectorAll("[data-med-count]")) label.textContent = value;
  }

  async function refresh() {
    const url = new URL(form.action);
    for (const [key, value] of new FormData(form)) {
      if (value) url.searchParams.set(key, value);
    }
    controller = new AbortController();
    const { signal } = controller;
    try {
      const response = await fetch(url, {
        signal,
        headers: { "X-Requested-With": "XMLHttpRequest" }
      });
      if (signal.aborted) return;
      if (response.redirected) {
        location.assign(url);
        return;
      }
      if (!response.ok) throw new Error();
      const template = document.createElement("template");
      template.innerHTML = await response.text();
      if (signal.aborted) return;
      const next = template.content.querySelector("#med-list");
      if (!next) throw new Error();
      history.replaceState(history.state, "", url);
      list.replaceWith(next);
      list = next;
      showCount(list.dataset.count);
    } catch {
      if (signal.aborted) return;
      list.hidden = true;
      error.querySelector("a").href = url;
      error.hidden = false;
      showCount("—");
      if (drawer.open) drawer.close();
    } finally {
      if (!signal.aborted) output.removeAttribute("aria-busy");
    }
  }

  function update(delay = 0) {
    clearTimeout(timer);
    controller?.abort();
    updateActive();
    if (drawer.open) showCount("…");
    error.hidden = true;
    output.setAttribute("aria-busy", "true");
    if (delay) timer = setTimeout(refresh, delay);
    else refresh();
  }

  search.addEventListener("input", () => update(search.value ? 220 : 0));
  filters.addEventListener("change", () => update());
  form.addEventListener("submit", event => {
    event.preventDefault();
    update();
  });
  form.addEventListener("click", event => {
    if (!event.target.closest("[data-med-reset]") || event.ctrlKey || event.metaKey ||
        event.shiftKey || event.altKey || event.button !== 0) return;
    event.preventDefault();
    search.value = "";
    for (const field of selects) field.value = "";
    if (!drawer.open) search.focus();
    update();
  });
  updateActive();
  document.getElementById("med-submit").hidden = true;
})();
