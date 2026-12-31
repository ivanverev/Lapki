"use strict";

(() => {
  if (!window.HTMLDialogElement?.prototype.showModal) return;
  const pad = n => String(n).padStart(2, "0");
  const localTime = new Intl.DateTimeFormat("ru-RU", {
    timeZone: document.body.dataset.inputZone, hour: "2-digit", minute: "2-digit", hourCycle: "h23"
  });
  const dialog = document.createElement("dialog");
  dialog.id = "clock-picker";
  dialog.className = "date-picker clock-picker";
  dialog.setAttribute("aria-label", "Выбор времени");
  dialog.innerHTML = `
    <div class="clock-columns">
      <div>Часы<div class="clock-list" role="group" aria-label="Часы"></div></div>
      <div>Минуты<div class="clock-list" role="group" aria-label="Минуты"></div></div>
    </div>
    <div class="date-bottom">
      <button type="button">Сейчас</button><button type="button">Очистить</button>
      <button type="button" class="primary">Готово</button>
    </div>`;
  const [hours, minutes] = dialog.querySelectorAll(".clock-list");
  const [now, clear, done] = dialog.querySelectorAll(".date-bottom button");
  let active, toggle, hour, minute;

  function select(list, value, center = false) {
    for (const button of list.children) {
      const current = button.value === value;
      button.tabIndex = current ? 0 : -1;
      button.setAttribute("aria-pressed", String(current));
      if (current && center) list.scrollTop = button.offsetTop - list.offsetTop
        - (list.clientHeight - button.offsetHeight) / 2;
    }
  }

  function show(value, center) {
    [hour, minute] = value.slice(0, 5).split(":");
    select(hours, hour, center);
    select(minutes, minute, center);
    for (const button of hours.children) {
      button.disabled = !!active.max && button.value > active.max.slice(0, 2);
    }
    for (const button of minutes.children) {
      button.disabled = !!active.max && hour + ":" + button.value > active.max;
    }
  }

  function choose(list, button, center) {
    const value = list === hours ? button.value + ":" + minute : hour + ":" + button.value;
    show(active.max && value > active.max ? active.max : value, false);
    if (center) button.scrollIntoView({ block: "nearest" });
    if (list === hours) select(minutes, minute, true);
    button.focus({ preventScroll: true });
  }

  for (const list of [hours, minutes]) {
    const total = list === hours ? 24 : 60;
    for (let i = 0; i < total; i++) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = button.value = pad(i);
      button.onclick = () => choose(list, button, false);
      list.append(button);
    }
    list.onkeydown = event => {
      const choices = [...list.querySelectorAll("button:enabled")];
      const index = choices.indexOf(event.target);
      const offsets = { ArrowUp: index - 1, ArrowDown: index + 1, Home: 0, End: choices.length - 1 };
      if (Object.hasOwn(offsets, event.key)) {
        event.preventDefault();
        const target = choices[offsets[event.key]];
        if (target) choose(list, target, true);
      } else if (event.key === "ArrowRight" || event.key === "ArrowLeft") {
        event.preventDefault();
        const other = list === hours ? minutes : hours;
        other.querySelector('[tabindex="0"]').focus();
      } else if (event.key === "Enter") {
        event.preventDefault();
        done.click();
      }
    };
  }

  function commit(value) {
    active.value = value;
    for (const type of ["input", "change"]) active.dispatchEvent(new Event(type, { bubbles: true }));
    dialog.close();
    active.focus({ preventScroll: true });
  }
  clear.onclick = () => commit("");
  done.onclick = () => commit(hour + ":" + minute);
  now.onclick = () => {
    const value = localTime.format(new Date());
    show(active.max && value > active.max ? active.max : value, true);
  };
  dialog.onclose = () => toggle.setAttribute("aria-expanded", "false");
  dialog.onclick = event => {
    if (event.target !== dialog) return;
    const r = dialog.getBoundingClientRect();
    if (event.clientX < r.left || event.clientX > r.right ||
        event.clientY < r.top || event.clientY > r.bottom) dialog.close();
  };
  function position() {
    if (!dialog.open || matchMedia("(max-width: 560px)").matches) return;
    const r = active.getBoundingClientRect();
    const top = r.bottom + 8 + dialog.offsetHeight > innerHeight ? r.top - dialog.offsetHeight - 8 : r.bottom + 8;
    dialog.style.top = Math.max(8, Math.min(top, innerHeight - dialog.offsetHeight - 8)) + "px";
    dialog.style.left = Math.max(8, Math.min(r.left, innerWidth - dialog.offsetWidth - 8)) + "px";
  }
  window.addEventListener("resize", position);

  function attach(field) {
    if (field.closest(".clock-field")) return;
    if (!dialog.isConnected) document.body.append(dialog);
    const box = document.createElement("div");
    box.className = "clock-field";
    const button = document.createElement("button");
    button.type = "button";
    button.setAttribute("aria-label", "Выбрать время");
    button.setAttribute("aria-expanded", "false");
    button.setAttribute("aria-haspopup", "dialog");
    button.setAttribute("aria-controls", dialog.id);
    button.innerHTML = '<svg class="icon" aria-hidden="true" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>';
    // A newly added schedule row may already have focused its time field.
    const focused = field === document.activeElement;
    field.before(box);
    box.append(field, button);
    if (focused) field.focus({ preventScroll: true });
    button.disabled = field.disabled;
    new MutationObserver(() => {
      button.disabled = field.disabled;
      if (field.disabled && active === field && dialog.open) dialog.close();
    }).observe(field, { attributes: true, attributeFilter: ["disabled"] });
    button.onclick = () => {
      if (field.disabled || field.readOnly) return;
      active = field;
      toggle = button;
      field.focus({ preventScroll: true });
      const value = field.value || localTime.format(new Date());
      clear.hidden = field.required;
      button.setAttribute("aria-expanded", "true");
      dialog.showModal();
      show(field.max && value > field.max ? field.max : value, true);
      position();
      hours.querySelector('[tabindex="0"]').focus({ preventScroll: true });
    };
    field.addEventListener("keydown", event => {
      if (event.key === "F4" || (event.altKey && event.key === "ArrowDown")) {
        event.preventDefault();
        button.click();
      }
    });
  }
  document.querySelectorAll('input[type="time"]').forEach(attach);
  document.addEventListener("intake:updated", event => {
    event.target.querySelectorAll('input[type="time"]').forEach(attach);
  });
  const slots = document.querySelector("#slots");
  if (slots) new MutationObserver(() => {
    slots.querySelectorAll('input[type="time"]').forEach(attach);
  }).observe(slots, { childList: true });
})();
