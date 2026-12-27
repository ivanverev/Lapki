document.addEventListener("DOMContentLoaded", () => {
  const mode = document.querySelector("#id_schedule");
  const slots = document.querySelector("#slots");
  const add = document.querySelector("#add-slot");
  const hints = {
    daily: "Добавьте все времена приёма в течение дня.",
    alternate: "Первый приём в день начала, далее с перерывом в один день.",
    days: "Отсчёт от даты начала. Например, интервал 3 означает дни 1, 4, 7 и далее.",
    hours: "Отсчёт от первого приёма, включая ночь. Последний день входит в график.",
    cycle: "Цикл начинается с дней приёма и повторяется до последней даты включительно.",
    once: "Один приём в выбранные дату и время.",
    split: "Будни — с понедельника по пятницу, выходные — суббота и воскресенье.",
    weekly: "Выберите дни недели отдельно для каждого времени."
  };
  const display = (name, visible) => {
    const field = document.querySelector('[data-field="' + name + '"]');
    field.hidden = !visible;
    const input = field.querySelector("input");
    input.disabled = !visible;
    if (name !== "end_date") input.required = visible;
  };
  function update() {
    const kind = mode.value;
    const single = ["hours", "once"].includes(kind);
    const split = kind === "split";
    const selectable = split || kind === "weekly";
    display("interval", ["hours", "days"].includes(kind));
    display("active_days", kind === "cycle");
    display("break_days", kind === "cycle");
    display("end_date", kind !== "once");
    document.querySelector("label[for=id_interval]").textContent =
      kind === "hours" ? "Интервал в часах" : "Интервал в днях";
    document.querySelector("#schedule-help").textContent = hints[kind];
    document.querySelector("#times-heading").textContent =
      kind === "hours" ? "Время первого приёма" : "Время приёма";
    add.hidden = single;
    const rows = [...slots.children].filter(row => !row.hidden || row.dataset.paused);
    rows.forEach((row, i) => {
      const pause = single && i > 0;
      row.hidden = pause;
      row.dataset.paused = pause ? "yes" : "";
      row.querySelector('[name$="-DELETE"]').checked = pause;
      row.querySelector('[type="time"]').disabled = pause;
      row.querySelector(".remove").hidden = single;
      const day = row.querySelector("select");
      day.parentElement.hidden = !selectable;
      row.style.gridTemplateColumns = selectable ? "" : "1fr auto";
      for (const option of day.options) {
        option.hidden = split && !["-2", "-3"].includes(option.value);
      }
      if (!selectable) day.value = "-1";
      if (split && !["-2", "-3"].includes(day.value)) day.value = i === 1 ? "-3" : "-2";
    });
  }
  function ensureRows() {
    update();
    const count = mode.value === "split" ? 2 : 1;
    const missing = count - slots.querySelectorAll(".slot:not([hidden])").length;
    for (let i = 0; i < missing; i++) add.click();
  }
  add.addEventListener("click", () => {
    update();
    slots.lastElementChild.querySelector('[type="time"]').focus();
  });
  mode.addEventListener("change", ensureRows);
  ensureRows();
});
