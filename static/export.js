"use strict";

(() => {
  const menu = document.getElementById("export");
  const button = menu.querySelector("summary");
  const label = button.querySelector("span");
  const status = document.getElementById("export-status");
  document.addEventListener("click", event => {
    if (!menu.contains(event.target)) menu.open = false;
  });
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && menu.open) {
      menu.open = false;
      button.focus();
    }
  });
  menu.addEventListener("click", async event => {
    if (menu.hasAttribute("aria-busy")) {
      event.preventDefault();
      return;
    }
    const link = event.target.closest("a");
    if (!link) return;
    event.preventDefault();
    menu.open = false;
    menu.setAttribute("aria-busy", "true");
    label.textContent = "Формируем файл…";
    button.focus();
    status.hidden = true;
    try {
      const response = await fetch(link.href);
      if (response.status === 400) {
        const result = await response.json();
        status.textContent = result.error;
        status.hidden = false;
        return;
      }
      const disposition = response.headers.get("Content-Disposition") || "";
      if (!response.ok || response.redirected || !disposition.startsWith("attachment")) {
        throw new Error();
      }
      const filename = disposition.match(/filename\*=utf-8''([^;]+)/i);
      const file = document.createElement("a");
      file.download = filename ? decodeURIComponent(filename[1]) : "Лапки." + link.pathname.split("/").at(-2);
      file.href = URL.createObjectURL(await response.blob());
      file.click();
      setTimeout(() => URL.revokeObjectURL(file.href), 60000);
    } catch {
      status.textContent = "Не удалось скачать отчёт. Проверьте подключение и сформируйте отчёт заново.";
      status.hidden = false;
    } finally {
      menu.removeAttribute("aria-busy");
      label.textContent = "Скачать отчёт";
    }
  });
})();
