"use strict";

(() => {
  const form = document.getElementById("report-filters");
  const applied = document.querySelector(".report-heading").dataset;
  const stale = document.getElementById("report-stale");
  const printLabel = document.querySelector("#report-print span");
  const menu = document.getElementById("export");
  const button = menu.querySelector("summary");
  const label = button.querySelector("span");
  const status = document.getElementById("export-status");
  const pets = document.getElementById("report-pets");
  const filters = () => new URLSearchParams(new FormData(form));
  let pending = null;
  let navigating = false;

  function update() {
    const params = filters();
    stale.hidden = params.get("start_date") === applied.start &&
      params.get("end_date") === applied.end && params.get("course") === applied.course &&
      params.get("report_zone") === applied.zone;
    document.getElementById("report-link").search = params;
    printLabel.textContent = stale.hidden ? "Версия для печати" : "Обновить для печати";
    if (pending) menu.setAttribute("aria-busy", "true");
    else menu.removeAttribute("aria-busy");
    label.textContent = pending ? "Формируем файл…" :
      stale.hidden ? "Скачать отчёт" : "Обновить и скачать";

    // A course belongs to just one pet. Carry the dates and zone to another pet.
    params.delete("course");
    for (const link of pets.querySelectorAll("a:not(.selected)")) link.search = params;
  }

  function cancel() {
    pending?.abort();
    pending = null;
    status.hidden = true;
    menu.open = false;
    update();
  }
  function edited() {
    // A native GET for a previous preview or print can still be waiting for headers.
    if (navigating) window.stop();
    navigating = false;
    cancel();
  }
  form.addEventListener("input", edited);
  form.addEventListener("change", edited);
  form.addEventListener("reset", () => setTimeout(edited));
  window.addEventListener("pagehide", cancel);
  // Let history restoration and the date picker sync the visible fields first.
  window.addEventListener("pageshow", () => {
    navigating = false;
    setTimeout(update);
  });
  update();

  document.addEventListener("click", event => {
    if (!menu.contains(event.target)) menu.open = false;
    const link = event.target.closest("a[href]");
    if (link && !event.ctrlKey && !event.metaKey) {
      cancel();
      navigating = pets.contains(link);
    }
  });
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && menu.open) {
      menu.open = false;
      button.focus();
    }
  });
  button.addEventListener("click", event => {
    if (pending) event.preventDefault();
  });
  form.addEventListener("invalid", cancel, true);
  form.addEventListener("submit", async event => {
    const action = event.submitter;
    if (!menu.contains(action)) {
      cancel();
      navigating = true;
      return;
    }
    event.preventDefault();
    if (pending) return;
    const query = filters().toString();
    const controller = new AbortController();
    pending = controller;
    const current = () => pending === controller && filters().toString() === query;
    menu.open = false;
    button.focus();
    status.hidden = true;
    update();
    try {
      const response = await fetch(action.formAction + "?" + query, {
        signal: controller.signal, headers: { Accept: "application/json" }
      });
      if (response.status === 400) {
        const result = await response.json();
        if (current()) {
          status.textContent = result.error;
          status.hidden = false;
        }
        return;
      }
      const disposition = response.headers.get("Content-Disposition") || "";
      if (!response.ok || response.redirected || !disposition.startsWith("attachment")) {
        throw new Error();
      }
      const blob = await response.blob();
      if (!current()) return;
      const filename = disposition.match(/filename\*=utf-8''([^;]+)/i);
      const file = document.createElement("a");
      file.download = filename ? decodeURIComponent(filename[1]) : "Лапки." + action.formAction.split("/").at(-2);
      file.href = URL.createObjectURL(blob);
      file.click();
      setTimeout(() => URL.revokeObjectURL(file.href), 60000);
      if (!stale.hidden) {
        navigating = true;
        location.assign(form.action + "?" + query);
      }
    } catch {
      if (current()) {
        status.textContent = "Не удалось скачать отчёт. Проверьте подключение и сформируйте отчёт заново.";
        status.hidden = false;
      }
    } finally {
      if (pending === controller) {
        pending = null;
        update();
      }
    }
  });
})();
