"use strict";

(() => {
  const clean = text => text.toLowerCase().replaceAll("ё", "е")
    .replace(/[_.,·/]+|-(?=\p{L})/gu, " ").trim();

  for (const select of document.querySelectorAll("select[data-zone-select]:enabled, .med-filters select:enabled")) {
    // The original select owns the submitted IANA key, even after history restoration.
    const catalog = Boolean(select.closest(".med-filters"));
    const labelText = select.labels[0]?.textContent.trim();
    const options = () => Array.from(select.options).filter(option => !option.disabled).map(option => ({
      value: option.value,
      label: option.text,
      search: clean(option.text + " " + option.value)
    }));
    const root = document.createElement("div");
    root.className = "zone-picker";
    root.innerHTML = `
      <button type="button" class="zone-toggle" aria-expanded="false">
        <span></span>
      </button>
      <div class="zone-panel" hidden>
        <input type="search" role="combobox" autocomplete="off" spellcheck="false"
               aria-autocomplete="list" aria-expanded="true"
               placeholder="Город или страна" aria-label="Поиск часового пояса">
        <div class="zone-list" role="listbox" aria-label="Часовые пояса"></div>
        <small role="status" hidden>Ничего не найдено. Проверьте название.</small>
      </div>`;
    const toggle = root.querySelector("button");
    const panel = root.querySelector(".zone-panel");
    const input = root.querySelector("input");
    const list = root.querySelector(".zone-list");
    const empty = root.querySelector("small");
    if (catalog) {
      input.placeholder = "Поиск по списку";
      input.setAttribute("aria-label", "Поиск · " + labelText);
      list.setAttribute("aria-label", labelText);
      const clear = document.createElement("button");
      clear.type = "button";
      clear.textContent = "Очистить поиск";
      clear.className = "plain";
      clear.onclick = () => {
        input.value = "";
        filter();
        input.focus();
      };
      input.after(clear);
    }
    toggle.id = select.id + "_toggle";
    panel.id = select.id + "_panel";
    list.id = select.id + "_list";
    toggle.setAttribute("aria-controls", panel.id);
    input.setAttribute("aria-controls", list.id);
    for (const label of Array.from(select.labels)) label.htmlFor = toggle.id;
    for (const attr of ["aria-describedby", "aria-invalid"]) {
      if (select.hasAttribute(attr)) toggle.setAttribute(attr, select.getAttribute(attr));
    }
    let active = -1;

    function caption() {
      toggle.firstElementChild.textContent = select.selectedOptions[0]?.text || (catalog ? "Все" : "Выберите пояс");
    }

    function close() {
      caption();
      toggle.setAttribute("aria-expanded", "false");
      panel.hidden = true;
    }

    function highlight(index) {
      list.children[active]?.classList.remove("active");
      active = index;
      const item = list.children[index];
      if (!item) {
        input.removeAttribute("aria-activedescendant");
        return;
      }
      item.classList.add("active");
      input.setAttribute("aria-activedescendant", item.id);
      if (item.offsetTop < list.scrollTop) list.scrollTop = item.offsetTop;
      else if (item.offsetTop + item.offsetHeight > list.scrollTop + list.clientHeight) {
        list.scrollTop = item.offsetTop + item.offsetHeight - list.clientHeight;
      }
    }

    function filter() {
      const query = clean(input.value);
      const words = query.split(/\s+/);
      const matches = options().filter(option => words.every(word => option.search.includes(word)));
      if (query) {
        matches.sort((a, b) => Number(b.search.startsWith(query)) - Number(a.search.startsWith(query)));
      }
      const fragment = document.createDocumentFragment();
      for (const option of matches) {
        const item = document.createElement("div");
        item.id = list.id + "_" + fragment.childElementCount;
        item.setAttribute("role", "option");
        item.setAttribute("aria-selected", String(option.value === select.value));
        item.dataset.value = option.value;
        item.textContent = option.label;
        fragment.append(item);
      }
      list.replaceChildren(fragment);
      empty.hidden = matches.length > 0;
      list.scrollTop = query ? 0 : (list.children[select.selectedIndex]?.offsetTop || 0);
      highlight(query ? 0 : matches.findIndex(option => option.value === select.value));
    }

    function open(text = "") {
      const box = toggle.getBoundingClientRect();
      const above = box.top > innerHeight - box.bottom && innerHeight - box.bottom < 310;
      root.classList.toggle("zone-above", above);
      const room = above ? box.top : innerHeight - box.bottom;
      list.style.maxHeight = Math.max(100, Math.min(256, room - 92)) + "px";
      toggle.setAttribute("aria-expanded", "true");
      panel.hidden = false;
      input.value = text;
      filter();
      input.focus();
    }

    function choose(item) {
      if (!item || !options().some(o => o.value === item.dataset.value)) return;
      select.value = item.dataset.value;
      close();
      toggle.focus({ preventScroll: true });
      for (const type of ["input", "change"]) select.dispatchEvent(new Event(type, { bubbles: true }));
    }

    toggle.onclick = () => panel.hidden ? open() : close();
    toggle.onkeydown = event => {
      if (event.ctrlKey || event.altKey || event.metaKey) return;
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        open();
      } else if (event.key.length === 1 && event.key !== " ") {
        event.preventDefault();
        open(event.key);
      }
    };
    input.oninput = filter;
    input.onkeydown = event => {
      if (event.isComposing) return;
      if (event.key === "Escape") {
        event.preventDefault();
        close();
        toggle.focus({ preventScroll: true });
      } else if (event.key === "Enter") {
        event.preventDefault();
        choose(list.children[active]);
      } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        const step = event.key === "ArrowDown" ? 1 : -1;
        highlight(Math.max(0, Math.min(list.childElementCount - 1, active + step)));
      }
    };
    list.onmousedown = event => event.preventDefault();
    list.onclick = event => choose(event.target.closest('[role="option"]'));
    root.onfocusout = event => {
      if (!root.contains(event.relatedTarget)) close();
    };
    document.addEventListener("pointerdown", event => {
      if (!root.contains(event.target)) close();
    });
    select.addEventListener("change", close);
    if (catalog) {
      select.addEventListener("optionsupdated", () => {
        caption();
        if (!panel.hidden) filter();
      });
      select.closest(".med-catalog")?.querySelector("dialog")?.addEventListener("close", close);
    }
    select.form.addEventListener("reset", () => setTimeout(close));
    window.addEventListener("pageshow", close);
    close();
    select.after(root);
    select.hidden = true;
  }
})();
