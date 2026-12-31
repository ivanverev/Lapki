"use strict";

(() => {
  const selector = 'input[type="date"], input[type="datetime-local"]';
  if (!document.querySelector(selector + ", #intake") || !window.HTMLDialogElement?.prototype.showModal) return;

  // Work with civil dates. UTC arithmetic keeps DST and browser offsets out of the grid.
  const pad = n => String(n).padStart(2, "0");
  const iso = day => day.toISOString().slice(0, 10);
  const date = (year, month, day) => {
    const d = new Date(0);
    d.setUTCFullYear(year, month, day);
    return d;
  };
  const shift = (d, days) => date(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate() + days);
  const weekday = d => (d.getUTCDay() + 6) % 7;
  const readable = value => value ? value.split("-").reverse().join(".") : "";
  function parse(text) {
    const pieces = /^(\d{2})\.(\d{2})\.(\d{4})$/.exec(text);
    if (!pieces) return "";
    const [, dd, mm, yyyy] = pieces;
    const value = yyyy + "-" + mm + "-" + dd;
    return iso(date(+yyyy, +mm - 1, +dd)) === value ? value : "";
  }
  function now() {
    const parts = new Intl.DateTimeFormat("ru-RU", {
      timeZone: active?.source.dataset.zone || document.querySelector("#id_report_zone, #id_schedule_zone")?.value || document.body.dataset.inputZone, year: "numeric", month: "2-digit",
      day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23"
    }).formatToParts(new Date());
    const p = Object.fromEntries(parts.map(({type, value}) => [type, value]));
    return p.year + "-" + p.month + "-" + p.day + "T" + p.hour + ":" + p.minute;
  }

  const dialog = document.createElement("dialog");
  dialog.className = "date-picker";
  dialog.id = "date-picker";
  dialog.setAttribute("aria-label", "Выбор даты");
  dialog.innerHTML = [
    '<div class="date-tools">',
    '<button type="button" aria-label="Предыдущий месяц">‹</button>',
    '<select aria-label="Месяц"></select>',
    '<input aria-label="Год" type="number" min="2" max="9999" inputmode="numeric">',
    '<button type="button" aria-label="Следующий месяц">›</button></div>',
    '<div class="date-week" aria-hidden="true"></div>',
    '<div class="date-days" role="group" aria-label="Дни месяца"></div>',
    '<div class="date-bottom"><button type="button">Сегодня</button>',
    '<button type="button">Очистить</button><button type="button">Закрыть</button></div>'
  ].join("");
  document.body.append(dialog);
  const [prev, next, today, clear, close] = dialog.querySelectorAll("button");
  const month = dialog.querySelector("select");
  const year = dialog.querySelector("input");
  const grid = dialog.querySelector(".date-days");
  const months = "Январь Февраль Март Апрель Май Июнь Июль Август Сентябрь Октябрь Ноябрь Декабрь".split(" ");
  months.forEach((name, i) => month.add(new Option(name, String(i))));
  for (const day of ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]) {
    const label = document.createElement("span");
    label.textContent = day;
    dialog.querySelector(".date-week").append(label);
  }

  let active, focus, lower, upper;
  const fields = new Map();
  const clamp = value => value < lower ? lower : value > upper ? upper : value;
  const fromIso = value => new Date(value + "T00:00:00Z");
  const labelDate = new Intl.DateTimeFormat("ru-RU", { dateStyle: "full", timeZone: "UTC" });
  function partner(field, name) {
    return fields.get(field.source.form?.elements.namedItem(name));
  }

  function sync(field) {
    const { source, input, time } = field;
    const text = input.value.trim();
    const day = parse(text);
    let error = "";
    if (text && !day) error = "Введите существующую дату в формате ДД.ММ.ГГГГ.";
    if (day && (day < field.min || day > field.max)) {
      error = "Допустимый период " + readable(field.min) + " – " + readable(field.max) + ".";
    }
    const start = partner(field, "start_date");
    if (source.name === "end_date" && day && start && day < start.source.value) {
      error = "Окончание не может быть раньше начала.";
    }
    if (time) {
      input.required = source.required || !!time.value;
      time.required = source.required || !!text;
      const current = now();
      time.max = day === current.slice(0, 10) ? current.slice(11) : "23:59";
      if (day && day > current.slice(0, 10)) error = "Дата не может быть в будущем.";
    }
    input.setCustomValidity(error);
    source.value = !day || error || (time && !time.value) ? "" :
      day + (time ? "T" + time.value : "");
    if (source.name === "start_date") {
      const end = partner(field, "end_date");
      if (end) sync(end);
    }
  }

  function choose(value) {
    active.input.value = readable(value);
    if (active.time && !value) active.time.value = "";
    sync(active);
    active.source.dispatchEvent(new Event("change", { bubbles: true }));
    dialog.close();
    active.input.focus({ preventScroll: true });
  }

  function position() {
    if (!dialog.open || matchMedia("(max-width: 560px)").matches) return;
    const r = active.box.getBoundingClientRect();
    const w = dialog.offsetWidth, h = dialog.offsetHeight;
    const above = r.bottom + 8 + h > innerHeight && r.top > h + 8;
    dialog.style.left = Math.max(8, Math.min(r.left, innerWidth - w - 8)) + "px";
    dialog.style.top = Math.max(8, Math.min(above ? r.top - h - 8 : r.bottom + 8,
      innerHeight - h - 8)) + "px";
  }
  function show(value, moveFocus = false) {
    focus = fromIso(clamp(value));
    const y = focus.getUTCFullYear(), m = focus.getUTCMonth();
    const first = date(y, m, 1);
    month.value = String(m);
    year.value = String(y);
    prev.disabled = iso(first) <= lower;
    next.disabled = y === 9999 && m === 11 || iso(date(y, m + 1, 1)) > upper;
    for (const option of month.options) {
      const n = Number(option.value);
      option.disabled = iso(date(y, n + 1, 0)) < lower || iso(date(y, n, 1)) > upper;
    }
    const selected = parse(active.input.value);
    const start = parse(partner(active, "start_date")?.input.value || "");
    const end = parse(partner(active, "end_date")?.input.value || "");
    const current = now().slice(0, 10);
    today.disabled = current !== clamp(current);
    clear.hidden = active.source.required;
    grid.replaceChildren();
    for (let i = 1; i <= date(y, m + 1, 0).getUTCDate(); i++) {
      const day = date(y, m, i), key = iso(day);
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = i;
      button.dataset.day = key;
      if (i === 1) button.style.gridColumnStart = String(weekday(first) + 1);
      button.tabIndex = key === iso(focus) ? 0 : -1;
      button.disabled = key !== clamp(key);
      button.setAttribute("aria-label", labelDate.format(day));
      button.setAttribute("aria-pressed", String(key === selected));
      if (key === current) button.setAttribute("aria-current", "date");
      if (start && end && key >= start && key <= end) button.classList.add("in-range");
      if (key === start || key === end) button.classList.add("endpoint");
      grid.append(button);
    }
    position();
    if (moveFocus) grid.querySelector('[tabindex="0"]').focus();
  }
  function jump(y, m, moveFocus = false) {
    if (y < 2 || y > 9999 || (y === 9999 && m > 11)) return;
    const last = date(y, m + 1, 0).getUTCDate();
    show(iso(date(y, m, Math.min(last, focus.getUTCDate()))), moveFocus);
  }
  prev.onclick = () => jump(+year.value, +month.value - 1);
  next.onclick = () => jump(+year.value, +month.value + 1);
  month.onchange = () => jump(+year.value, +month.value);
  year.onchange = () => {
    if (year.value && year.validity.valid) jump(+year.value, +month.value);
    else year.value = String(focus.getUTCFullYear());
  };
  year.onkeydown = event => {
    if (event.key === "Enter") {
      event.preventDefault();
      year.blur();
      grid.querySelector('[tabindex="0"]').focus();
    }
  };
  grid.onclick = event => {
    if (event.target.dataset.day) choose(event.target.dataset.day);
  };
  grid.onkeydown = event => {
    const offsets = {
      ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7,
      Home: -weekday(focus), End: 6 - weekday(focus)
    };
    if (Object.hasOwn(offsets, event.key)) {
      event.preventDefault();
      const d = shift(focus, offsets[event.key]);
      if (d.getUTCFullYear() >= 2 && d.getUTCFullYear() <= 9999) show(iso(d), true);
    } else if (event.key === "PageUp" || event.key === "PageDown") {
      event.preventDefault();
      const step = event.key === "PageUp" ? -1 : 1;
      jump(+year.value + (event.shiftKey ? step : 0),
        +month.value + (event.shiftKey ? 0 : step), true);
    }
  };
  today.onclick = () => choose(now().slice(0, 10));
  clear.onclick = () => choose("");
  close.onclick = () => dialog.close();
  dialog.addEventListener("click", event => {
    if (event.target !== dialog) return;
    const r = dialog.getBoundingClientRect();
    if (event.clientX < r.left || event.clientX > r.right ||
        event.clientY < r.top || event.clientY > r.bottom) dialog.close();
  });
  window.addEventListener("resize", position);
  dialog.onclose = () => active.toggle.setAttribute("aria-expanded", "false");

  function attach(source) {
    const withTime = source.type === "datetime-local";
    const original = source.value;
    const labels = [...source.labels];
    const box = document.createElement("div");
    box.className = "date-field";
    const input = document.createElement("input");
    input.type = "text";
    input.id = source.id + "_display";
    input.required = source.required;
    input.placeholder = "ДД.ММ.ГГГГ";
    input.inputMode = "numeric";
    input.autocomplete = "off";
    input.maxLength = 10;
    input.value = readable(original.slice(0, 10));
    input.defaultValue = input.value;
    for (const attr of ["aria-describedby", "aria-invalid"]) {
      if (source.hasAttribute(attr)) input.setAttribute(attr, source.getAttribute(attr));
    }
    for (const label of labels) label.htmlFor = input.id;
    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.setAttribute("aria-label", "Выбрать дату");
    toggle.setAttribute("aria-haspopup", "dialog");
    toggle.setAttribute("aria-controls", dialog.id);
    toggle.setAttribute("aria-expanded", "false");
    toggle.innerHTML = '<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="5" width="18" height="16" rx="3"/><path d="M7 3v4m10-4v4M3 10h18M8 15h2m4 0h2"/></svg>';
    box.append(input, toggle);
    let time;
    if (withTime) {
      time = document.createElement("input");
      time.type = "time";
      time.setAttribute("aria-label", "Время · " + document.body.dataset.inputLabel);
      time.value = original.slice(11, 16);
      time.defaultValue = time.value;
      box.append(time);
    }
    const field = {
      input, time, toggle, box, source,
      min: source.min.slice(0, 10) || "0002-01-01",
      max: source.max.slice(0, 10) || "9999-12-31"
    };
    fields.set(source, field);
    source.type = "hidden";
    source.after(box);
    const disable = () => {
      input.disabled = toggle.disabled = source.disabled;
      if (time) time.disabled = source.disabled;
      if (source.disabled && active === field && dialog.open) dialog.close();
    };
    new MutationObserver(disable).observe(source, { attributes: true, attributeFilter: ["disabled"] });
    disable();
    toggle.onclick = () => {
      active = field;
      lower = field.min;
      if (source.name === "end_date") {
        const start = partner(field, "start_date")?.source.value;
        if (start && start > lower && start <= field.max) lower = start;
      }
      const current = now().slice(0, 10);
      upper = time && current < field.max ? current : field.max;
      year.min = Number(lower.slice(0, 4));
      year.max = Number(upper.slice(0, 4));
      toggle.setAttribute("aria-expanded", "true");
      show(parse(input.value) || current);
      dialog.showModal();
      position();
      grid.querySelector('[tabindex="0"]').focus({ preventScroll: true });
    };
    input.onkeydown = event => {
      if (event.key === "ArrowDown" || event.key === "F4") {
        event.preventDefault();
        toggle.click();
      }
    };
    input.oninput = input.onchange = () => {
      if (/^\d{8}$/.test(input.value)) {
        input.value = input.value.replace(/^(\d{2})(\d{2})/, "$1.$2.");
      }
      sync(field);
    };
    if (time) {
      time.oninput = () => sync(field);
      time.onfocus = () => sync(field);
    }
    sync(field);
  }
  document.querySelectorAll(selector).forEach(attach);
  document.addEventListener("intake:updated", event => {
    for (const source of fields.keys()) {
      if (!source.isConnected) fields.delete(source);
    }
    event.target.querySelectorAll(selector).forEach(attach);
  });
  window.addEventListener("pageshow", () => fields.forEach(sync));
  document.addEventListener("reset", () => queueMicrotask(() => fields.forEach(sync)));
})();
