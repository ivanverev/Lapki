"use strict";

(() => {
  const csrf = document.querySelector('[name="csrfmiddlewaretoken"]')?.value;
  const waiting = new Set();
  let running = false;

  function display(frame, photo) {
    const img = new Image();
    img.decoding = "async";
    if (frame.classList.contains("med-photo")) {
      img.alt = "";
      // Keep the document visible until its replacement has actually loaded.
      img.onload = () => {
        frame.querySelector("img")?.remove();
        frame.prepend(img);
        setCaption(frame, photo.caption);
      };
      img.src = photo.url;
      return;
    }
    const figure = document.createElement("figure");
    figure.className = "med-package";
    img.alt = photo.caption + " — " + document.querySelector(".med-detail h1").textContent;
    figure.hidden = true;
    img.onerror = () => {
      figure.remove();
    };
    const caption = document.createElement("figcaption");
    if (photo.source) {
      const link = document.createElement("a");
      link.href = photo.source;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = photo.caption + " ↗";
      caption.append(link);
    } else caption.textContent = photo.caption;
    const note = document.createElement("small");
    note.textContent = "Дизайн, дозировка и фасовка могут отличаться.";
    caption.append(note);
    figure.append(img, caption);
    const leaflet = frame.parentElement.querySelector("[data-leaflet]");
    img.onload = () => {
      if (!figure.isConnected) return;
      leaflet?.remove();
      figure.hidden = false;
    };
    frame.replaceWith(figure);
    img.src = photo.url;
  }

  async function drain() {
    if (running) return;
    running = true;
    while (waiting.size && !document.hidden) {
      // Fetch known images before spending time searching external catalogs.
      const frame = [...waiting].find(node => node.hasAttribute("data-photo-priority"))
        || waiting.values().next().value;
      waiting.delete(frame);
      if (!frame.isConnected || !frame.dataset.lookup) continue;
      const bounds = frame.getBoundingClientRect();
      if (bounds.bottom < 0 || bounds.top > innerHeight) continue;
      frame.classList.add("med-looking");
      let retry = false;
      const request = new AbortController();
      const timeout = setTimeout(() => request.abort(), 45000);
      try {
        const response = await fetch(frame.dataset.lookup, {
          method: "POST",
          mode: "same-origin",
          headers: { "X-CSRFToken": csrf },
          signal: request.signal
        });
        if (response.status === 202 && Number(frame.dataset.retries || 0) < 30) {
          frame.dataset.retries = Number(frame.dataset.retries || 0) + 1;
          retry = true;
          await new Promise(resolve => setTimeout(resolve, 1200));
          if (frame.isConnected) waiting.add(frame);
        } else if (response.ok && !response.redirected) {
          const { photo } = await response.json();
          if (photo && frame.isConnected) display(frame, photo);
        }
      } catch {
        // An unavailable source must not interrupt filtering or pagination.
      } finally {
        clearTimeout(timeout);
        frame.classList.remove("med-looking");
        if (!retry) {
          lookups?.unobserve(frame);
          waiting.delete(frame);
          delete frame.dataset.lookup;
          if (frame.classList.contains("med-preview")) frame.remove();
        }
      }
    }
    running = false;
  }

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) drain();
  });

  const lookups = "IntersectionObserver" in window
    ? new IntersectionObserver(entries => {
        for (const { target, isIntersecting } of entries) {
          if (isIntersecting) waiting.add(target);
          else waiting.delete(target);
        }
        drain();
      })
    : null;

  function watch(frame) {
    if (!csrf) return;
    frame.hidden = false;
    if (lookups) lookups.observe(frame);
    else requestAnimationFrame(checkVisible);
  }

  function checkVisible() {
    for (const frame of document.querySelectorAll("[data-lookup]")) {
      const rect = frame.getBoundingClientRect();
      if (rect.bottom >= 0 && rect.top <= innerHeight) waiting.add(frame);
    }
    drain();
  }

  if (!lookups && csrf) {
    window.addEventListener("scroll", checkVisible, { passive: true });
    window.addEventListener("resize", checkVisible);
  }

  const form = document.querySelector(".med-catalog");
  if (!form) {
    const preview = document.querySelector(".med-preview");
    if (preview) watch(preview);
    const photo = document.querySelector(".med-package img");
    if (photo) {
      const hide = () => photo.closest("figure")?.remove();
      photo.addEventListener("error", hide, { once: true });
      if (photo.complete && !photo.naturalWidth) hide();
    }
    return;
  }
  const search = form.querySelector('input[type="search"]');
  const filters = form.querySelector(".med-filters");
  const selects = [...filters.querySelectorAll("select")];
  const drawer = document.getElementById("med-drawer");
  const open = document.getElementById("med-open");
  const active = document.getElementById("med-active");
  const chips = form.querySelector(".med-chips");
  const reset = filters.querySelector("[data-med-reset]");
  const error = document.getElementById("med-error");
  const output = form.querySelector(".med-output");
  const narrow = matchMedia("(max-width: 1000px)");
  const more = document.getElementById("med-more");
  const status = document.getElementById("med-status-line");
  const skeleton = document.getElementById("med-skeleton");
  const storageKey = "lapki.catalog." + document.body.dataset.user;
  let list = document.getElementById("med-list");
  let timer, controller, restore;
  const seen = new Set();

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

  // Keep the buttons in place when a search or another page refreshes the options.
  const chipButtons = selects.map(field => {
    const button = chips.querySelector("template").content.firstElementChild.cloneNode(true);
    const label = field.labels[0].textContent.trim();
    button.querySelector(".med-chip-label").textContent = label;
    button.addEventListener("click", () => {
      field.value = "";
      update();
      (chips.querySelector(".med-chip:not([hidden])") || search).focus();
    });
    chips.querySelector("[data-med-reset]").before(button);
    return button;
  });

  // Give long values an ellipsis without shortening the actual menu options.
  function prepareSelect(field) {
    if (!("HTMLSelectedContentElement" in window)) return;
    const button = document.createElement("button");
    button.type = "button";
    button.append(document.createElement("selectedcontent"));
    field.prepend(button);
  }
  selects.forEach(prepareSelect);

  function updateActive() {
    let count = 0;
    selects.forEach((field, index) => {
      const button = chipButtons[index];
      button.hidden = !field.value;
      if (button.hidden) return;
      count++;
      button.querySelector("strong").textContent = field.selectedOptions[0].label;
      button.setAttribute("aria-label", "Снять фильтр " + button.textContent.trim());
    });
    chips.hidden = reset.hidden = !count;
    reset.href = form.action + (search.value ? "?" + new URLSearchParams({ q: search.value }) : "");
    active.textContent = count ? String(count) : "";
  }

  // Keep the current selection and reset available while other choices are stale.
  function pendingOptions(pending) {
    for (const select of selects) {
      for (const option of select.options) {
        option.disabled = pending && !!option.value && !option.selected;
      }
    }
  }

  function showCount(value) {
    for (const label of form.querySelectorAll("[data-med-count]")) label.textContent = value;
  }

  function query() {
    const url = new URL(form.action);
    for (const [key, value] of new FormData(form)) {
      if (value) url.searchParams.set(key, value);
    }
    return url;
  }

  const observer = "IntersectionObserver" in window
    ? new IntersectionObserver(entries => {
        if (entries.some(entry => entry.isIntersecting)) loadMore();
      }, { rootMargin: "0px 0px 450px" })
    : null;

  const registryObserver = observer
    ? new IntersectionObserver(entries => {
        if (entries.some(entry => entry.isIntersecting)) loadMore();
      })
    : null;

  function setCaption(frame, text) {
    const caption = frame.parentElement.querySelector(".med-caption");
    caption.textContent = text;
    caption.classList.remove("med-doc-tag");
  }

  function showPhoto(frame) {
    const img = frame.querySelector("img[data-photo-src]");
    if (!img) return;
    img.onload = () => img.classList.remove("med-loading");
    img.onerror = () => {
      if (!frame.contains(img)) return;
      img.remove();
      setCaption(frame, "");
    };
    img.src = img.dataset.photoSrc;
    delete img.dataset.photoSrc;
  }

  // Observe the fixed-size frame, so a failed image never shifts the grid.
  const photos = "IntersectionObserver" in window
    ? new IntersectionObserver(entries => {
        for (const entry of entries) {
          if (!entry.isIntersecting) continue;
          photos.unobserve(entry.target);
          if (entry.target.isConnected) showPhoto(entry.target);
        }
      }, { rootMargin: "200px 0px" })
    : null;

  function indexCards(container) {
    for (const card of container.querySelectorAll(".med-card")) {
      if (seen.has(card.dataset.id)) {
        card.remove();
        continue;
      }
      seen.add(card.dataset.id);
      const frame = card.querySelector("[data-lookup]");
      if (frame) watch(frame);
      const img = card.querySelector("img[data-photo-src]");
      if (img) {
        if (photos) photos.observe(img.parentElement);
        else showPhoto(img.parentElement);
      }
    }
  }

  // Only an explicit click starts the second pass. A later visit can resume
  // without paging through all local cards first.
  let verifying = false, verificationTimer;
  function setVerification(active, delay = 2000) {
    clearTimeout(verificationTimer);
    const button = list.querySelector("[data-verify]");
    verifying = Boolean(active && button && csrf);
    if (!button) return;
    button.hidden = !csrf;
    button.textContent = verifying ? "Приостановить сверку" : "Продолжить сверку";
    if (!list.dataset.next) more.textContent = button.textContent;
    if (verifying && !document.hidden && !controller) {
      verificationTimer = setTimeout(() => load(Number(list.dataset.page), true), delay);
    }
  }

  output.addEventListener("click", event => {
    if (event.target.closest("[data-verify]")) setVerification(!verifying, 0);
  });
  document.addEventListener("visibilitychange", () => {
    if (verifying) setVerification(true);
  });

  function ready(added = true) {
    const remote = !list.dataset.next && !!list.dataset.extend;
    const hasNext = !!list.dataset.next || remote;
    more.textContent = remote && list.dataset.checking ? "Продолжить сверку" : remote ? "Загрузить ещё из «Галена»" : "Загрузить ещё";
    more.hidden = !hasNext;
    setVerification(verifying);
    status.textContent = !hasNext && seen.size ? "Все препараты загружены" : "";
    if (restore) {
      const row = list.querySelector('[data-id="' + restore.id + '"]');
      if (row) {
        const { offset } = restore;
        restore = null;
        const scroll = () => {
          if (row.isConnected) {
            window.scrollBy({ top: row.getBoundingClientRect().top - offset, behavior: "instant" });
          }
        };
        // Account for navigation.js restoring the previous page scroll after font loading.
        if (document.readyState === "complete") requestAnimationFrame(scroll);
        else window.addEventListener("pageshow", () => document.fonts.ready.then(scroll), { once: true });
      } else if (list.dataset.next && Number(list.dataset.next) <= restore.page) {
        loadMore();
        return;
      } else {
        restore = null;
      }
    }
    // A sparse filter must not start a scan of the entire registry.
    if (list.dataset.start && csrf) load(1, true);
    else if (list.dataset.next) observer?.observe(more);
    else if (remote && !list.dataset.checking && added && seen.size && more.getBoundingClientRect().top > innerHeight) {
      registryObserver?.observe(more);
    }
  }

  async function load(page, remote = false) {
    if (controller) return;
    observer?.disconnect();
    registryObserver?.disconnect();
    clearTimeout(verificationTimer);
    more.hidden = error.hidden = true;
    output.setAttribute("aria-busy", "true");
    status.textContent = remote && list.dataset.checking ? "Сверяем каталог с «Галеном»…" : remote ? "Загружаем препараты из «Галена»…"
      : page > 1 ? "Загружаем препараты…" : "Идёт поиск…";
    const url = query();
    if (page > 1) url.searchParams.set("page", page);
    const headers = { "X-Requested-With": "XMLHttpRequest" };
    if (list.dataset.stream) headers["X-Catalog-Stream"] = "1";
    if (remote) {
      url.pathname = list.dataset.extend;
      headers["X-CSRFToken"] = csrf;
    }
    const before = seen.size;
    controller = new AbortController();
    const { signal } = controller;
    try {
      const response = await fetch(url, {
        signal, headers, method: remote ? "POST" : "GET", mode: "same-origin"
      });
      if (signal.aborted) return;
      if (response.redirected) {
        controller.abort();
        location.assign(query());
        return;
      }
      if (!response.ok) throw new Error();
      const template = document.createElement("template");
      template.innerHTML = await response.text();
      if (signal.aborted) return;
      const next = template.content.querySelector("#med-list");
      if (!next || (!remote && Number(next.dataset.page) !== page)) throw new Error();
      const options = template.content.querySelector("#med-options").content;
      for (const select of selects) {
        const field = options.getElementById(select.id);
        // Moving options can change the selection in the source select.
        const value = field.value;
        select.replaceChildren(...field.children);
        select.value = value;
        prepareSelect(select);
      }
      updateActive();
      indexCards(next);
      if (!before) {
        list.replaceWith(next);
        list = next;
        if (!remote && page === 1) history.replaceState(history.state, "", url);
      } else {
        list.querySelector(".med-grid").append(...next.querySelectorAll(".med-card"));
        const progress = next.querySelector(".med-sync");
        list.querySelector(".med-sync")?.remove();
        if (progress) list.prepend(progress);
        delete list.dataset.extend;
        delete list.dataset.checking;
        delete list.dataset.start;
        Object.assign(list.dataset, next.dataset);
      }
      showCount(list.dataset.count);
    } catch {
      if (signal.aborted) return;
      setVerification(false);
      pendingOptions(false);
      status.textContent = "";
      error.hidden = false;
      if (!remote && page === 1) showCount("—");
      error.querySelector("span").textContent = remote
        ? "Полнота каталога не подтверждена. Повторите загрузку и сверку с «Галеном»."
        : "Не удалось загрузить препараты.";
      error.querySelector("button").onclick = () => load(page, remote);
      if (drawer.open) drawer.close();
    } finally {
      if (!signal.aborted) {
        controller = null;
        skeleton.hidden = true;
        output.removeAttribute("aria-busy");
        if (error.hidden && !list.hidden) ready(seen.size > before);
      }
    }
  }

  function loadMore() {
    if (controller || list.hidden || !error.hidden) return;
    if (list.dataset.next) {
      load(Number(list.dataset.next));
    } else if (list.dataset.extend && csrf) {
      const page = Number(list.dataset.page);
      load(list.dataset.full === "1" ? page + 1 : page, true);
    }
  }

  function update(delay = 0) {
    setVerification(false);
    clearTimeout(timer);
    controller?.abort();
    observer?.disconnect();
    registryObserver?.disconnect();
    photos?.disconnect();
    lookups?.disconnect();
    waiting.clear();
    controller = restore = null;
    seen.clear();
    list.hidden = more.hidden = error.hidden = true;
    list.replaceChildren();
    list.dataset.next = "";
    skeleton.hidden = false;
    status.textContent = "";
    output.setAttribute("aria-busy", "true");
    pendingOptions(true);
    updateActive();
    showCount("…");
    if (delay) timer = setTimeout(() => load(1), delay);
    else load(1);
  }

  more.onclick = () => {
    if (list.dataset.checking && !list.dataset.next) setVerification(!verifying, 0);
    else loadMore();
  };
  search.addEventListener("input", () => update(search.value ? 220 : 0));
  filters.addEventListener("change", () => update());
  form.addEventListener("submit", event => {
    event.preventDefault();
    update();
  });
  form.addEventListener("click", event => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button !== 0) return;
    const card = event.target.closest(".med-card");
    if (card) {
      try {
        sessionStorage.setItem(storageKey, JSON.stringify({
          url: location.href, id: card.dataset.id, page: Number(list.dataset.page),
          offset: card.getBoundingClientRect().top
        }));
      } catch {}
    }
    if (!event.target.closest("[data-med-reset]")) return;
    event.preventDefault();
    for (const field of selects) field.value = "";
    update();
    (drawer.open ? selects[0] : search).focus();
  });
  try {
    const saved = JSON.parse(sessionStorage.getItem(storageKey));
    sessionStorage.removeItem(storageKey);
    if (saved?.url === location.href && /^\d+$/.test(saved.id) &&
        Number.isFinite(saved.offset) && Number.isInteger(saved.page)) restore = saved;
  } catch {}
  window.addEventListener("pageshow", event => {
    if (event.persisted) {
      try { sessionStorage.removeItem(storageKey); } catch {}
    }
  });
  updateActive();
  document.getElementById("med-submit").hidden = true;
  skeleton.hidden = true;
  indexCards(list);
  if (list.dataset.start && csrf && !seen.size) skeleton.hidden = false;
  ready();
})();
