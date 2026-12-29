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
    // Paused rows still post their times so an invalid form can restore them.
    // Rows removed by the user stay hidden in every mode.
    const rows = [...slots.children].filter(row =>
      !row.hidden || row.querySelector('[name$="-paused"]').value === "1"
    );
    rows.forEach((row, i) => {
      const pause = single && i > 0;
      row.hidden = pause;
      row.querySelector('[name$="-paused"]').value = pause ? "1" : "";
      row.querySelector('[name$="-DELETE"]').checked = pause;
      row.querySelector('[type="time"]').required = !pause;
      row.querySelector(".remove").hidden = single;
      const day = row.querySelector("select");
      const weeklyDay = row.querySelector('[name$="-weekly_day"]');
      const splitDay = row.querySelector('[name$="-split_day"]');
      if (row.dataset.mode === "weekly") weeklyDay.value = day.value;
      if (row.dataset.mode === "split") splitDay.value = day.value;
      // On first render the bound select already contains the latest submitted choice.
      if (row.dataset.mode && row.dataset.mode !== kind) {
        if (kind === "weekly" && weeklyDay.value) day.value = weeklyDay.value;
        if (split && splitDay.value) day.value = splitDay.value;
      }
      row.dataset.mode = kind;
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
  mode.form.addEventListener("formdata", event => {
    // The disabled date stays available if validation fails. A successful
    // one-off prescription always takes its end date from the start date.
    if (mode.value === "once") {
      event.formData.set("end_date", mode.form.elements.end_date.value);
    }
  });
  mode.addEventListener("change", ensureRows);
  ensureRows();
});
