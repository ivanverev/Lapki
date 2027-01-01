"use strict";

(() => {
  const picker = document.getElementById("med-picker");
  const input = document.getElementById("id_medicine_name");
  const id = document.getElementById("id_medication");
  const version = document.getElementById("id_release_version");
  const all = document.getElementById("med-all");
  const status = document.getElementById("med-status");
  const propose = document.getElementById("med-propose");
  const results = document.getElementById("med-results");
  const choice = document.getElementById("med-choice");
  const more = document.getElementById("med-next");
  let timer, controller;

  function resetResults() {
    clearTimeout(timer);
    controller?.abort();
    status.textContent = "";
    propose.hidden = true;
    more.hidden = true;
    results.replaceChildren();
  }

  function manual() {
    id.value = "";
    version.value = "";
    input.readOnly = false;
    choice.hidden = true;
    if (all) all.disabled = false;
  }

  function select(item) {
    resetResults();
    id.value = item.id;
    version.value = item.version;
    choice.querySelector("[role=alert]")?.remove();
    input.value = item.name;
    choice.querySelector("a").href = item.url;
    choice.querySelector("div").textContent = item.info;
    choice.querySelector("small").textContent = item.note;
    choice.querySelector(".med-warning").textContent = item.warning;
    choice.hidden = false;
    if (all) all.disabled = true;
    input.readOnly = true;
    choice.querySelector("a").focus();
  }

  async function search(q, page = 1) {
    more.disabled = true;
    const params = new URLSearchParams({ q, page, species: picker.dataset.species, all: all?.checked ? "1" : "0" });
    controller = new AbortController();
    const { signal } = controller;
    status.textContent = "Поиск в каталоге…";
    try {
      const response = await fetch(picker.dataset.url + "?" + params, { signal });
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (signal.aborted) return;
      if (!data.results.length) {
        propose.search = new URLSearchParams({ name: q });
        propose.hidden = false;
      }
      status.textContent = data.results.length
        ? "Найдено вариантов · " + data.count
        : "Нет совпадений. " + (all && !all.checked ? "Попробуйте поиск по всем видам." : "Можно оставить своё название.");
      more.hidden = !data.next;
      more.onclick = () => search(q, data.next);
      const before = results.childElementCount;
      for (const item of data.results) {
        const button = document.createElement("button");
        button.type = "button";
        const title = document.createElement("strong");
        title.textContent = item.name;
        const info = document.createElement("small");
        info.textContent = item.info;
        button.append(title, info);
        if (item.warning) {
          const warning = document.createElement("span");
          warning.className = "med-warning";
          warning.textContent = item.warning;
          button.append(warning);
        }
        button.addEventListener("click", () => select(item));
        results.append(button);
      }
      if (before) results.children[before]?.focus();
    } catch {
      if (!signal.aborted) status.textContent = "Поиск недоступен. Название можно ввести вручную.";
    } finally {
      if (!signal.aborted) more.disabled = false;
    }
  }

  function update() {
    resetResults();
    manual();
    const q = input.value.trim();
    if (q.length >= 2 && q.length <= 160) timer = setTimeout(() => search(q), 300);
  }

  if (!choice.hidden) {
    input.readOnly = true;
    if (all) all.disabled = true;
  } else manual();
  input.addEventListener("input", update);
  all?.addEventListener("change", update);
  choice.querySelector("button").addEventListener("click", () => {
    manual();
    input.focus();
    input.select();
  });
  input.closest("form").addEventListener("keydown", event => {
    if (event.key === "Escape" && (results.contains(event.target) || event.target === input)) {
      resetResults();
      input.focus();
    } else if (event.key === "ArrowDown" && event.target === input && results.firstChild) {
      event.preventDefault();
      results.firstChild.focus();
    }
  });
})();
