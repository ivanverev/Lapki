"use strict";

(() => {
  const dialog = document.getElementById("delete-course");
  const form = dialog.querySelector("form");
  const cancel = form.querySelector("[type=button]");
  const confirm = form.querySelector("[type=submit]");
  const warning = document.getElementById("delete-history");
  const error = form.querySelector("[role=alert]");
  const result = document.getElementById("course-result");
  let card, version;

  for (const button of document.querySelectorAll("[data-delete-course]")) {
    button.hidden = false;
    button.addEventListener("click", () => {
      card = button.closest("article");
      version = button.dataset.version;
      form.action = button.dataset.deleteCourse;
      dialog.querySelector("h2 span").textContent = card.querySelector("h3").textContent;
      warning.hidden = button.dataset.history !== "yes";
      error.hidden = result.hidden = true;
      dialog.showModal();
    });
  }
  cancel.onclick = () => dialog.close();
  dialog.oncancel = event => {
    if (confirm.disabled) event.preventDefault();
  };

  function updatePage(due) {
    for (const row of document.querySelectorAll('[data-course="' + card.dataset.course + '"]')) {
      const group = row.closest("details");
      row.remove();
      if (group) {
        const count = group.querySelectorAll("[data-course]").length;
        group.querySelector("[data-count]").textContent = count;
        group.querySelector("[data-empty]").hidden = count > 0;
      }
    }
    document.getElementById("no-courses").hidden = !!document.querySelector("article[data-course]");
    for (const badge of document.querySelectorAll(".bell-count")) {
      badge.hidden = !due;
      badge.lastChild.textContent = due > 9 ? "9+" : due;
      if (badge.parentElement.hasAttribute("aria-label")) {
        badge.parentElement.ariaLabel = "Напоминания" + (due ? ", сегодня без отметки по открытым назначениям " + due : "");
      }
    }
    result.textContent = "Курс удалён. Напоминания отменены.";
    result.hidden = false;
    result.focus();
  }

  form.onsubmit = async event => {
    event.preventDefault();
    if (confirm.disabled) return;
    confirm.disabled = cancel.disabled = true;
    const data = new FormData(form);
    data.set("confirm", "delete");
    data.set("version", version);
    if (!warning.hidden) data.set("history", "yes");
    try {
      const response = await fetch(form.action, { method: "POST", body: data });
      if (response.status === 409) {
        const current = await response.json();
        version = current.version;
        warning.hidden = !current.history;
        dialog.querySelector("h2 span").textContent = current.title;
        error.textContent = "Курс изменился. Проверьте состав и подтвердите удаление ещё раз. " +
          (current.prescriptions.join(" / ") || "Назначений нет.");
        error.hidden = false;
        return;
      }
      if (!response.ok || response.redirected) throw new Error();
      const { due } = await response.json();
      dialog.close();
      updatePage(due);
    } catch {
      error.textContent = "Не удалось удалить курс. Обновите страницу и повторите попытку.";
      error.hidden = false;
    } finally {
      confirm.disabled = cancel.disabled = false;
    }
  };
})();
