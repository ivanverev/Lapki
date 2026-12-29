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
      img.className = "med-loading";
      img.dataset.photoSrc = photo.url;
      frame.append(img);
      showPhoto(frame);
      return;
    }
    const figure = document.createElement("figure");
    figure.className = "med-package";
    img.alt = photo.caption + " — " + document.querySelector(".med-detail h1").textContent;
    img.onerror = () => figure.remove();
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
    frame.replaceWith(figure);
    img.src = photo.url;
  }

  async function drain() {
    if (running) return;
    running = true;
    while (waiting.size) {
      const frame = waiting.values().next().value;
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

  function updateActive() {
    const count = selects.filter(field => field.value).length;
    active.textContent = count ? String(count) : "";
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

  function showPhoto(frame) {
    const img = frame.querySelector("img[data-photo-src]");
    if (!img) return;
    img.onload = () => img.classList.remove("med-loading");
    img.onerror = () => img.remove();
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

  function ready() {
    const hasNext = !!list.dataset.next;
    more.hidden = !hasNext;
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
      } else if (hasNext && Number(list.dataset.next) <= restore.page) {
        loadMore();
        return;
      } else {
        restore = null;
      }
    }
    if (hasNext) observer?.observe(more);
  }

  async function load(page) {
    if (controller) return;
    observer?.disconnect();
    more.hidden = error.hidden = true;
    output.setAttribute("aria-busy", "true");
    status.textContent = page > 1 ? "Загружаем препараты…" : "Идёт поиск…";
    const url = query();
    if (page > 1) url.searchParams.set("page", page);
    controller = new AbortController();
    const { signal } = controller;
    try {
      const response = await fetch(url, {
        signal,
        headers: { "X-Requested-With": "XMLHttpRequest" }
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
      if (!next || Number(next.dataset.page) !== page) throw new Error();
      indexCards(next);
      if (page === 1) {
        list.replaceWith(next);
        list = next;
        history.replaceState(history.state, "", url);
      } else {
        list.querySelector(".med-grid").append(...next.querySelectorAll(".med-card"));
        Object.assign(list.dataset, next.dataset);
      }
      showCount(list.dataset.count);
    } catch {
      if (signal.aborted) return;
      status.textContent = "";
      error.hidden = false;
      if (page === 1) showCount("—");
      error.querySelector("button").onclick = () => load(page);
      if (drawer.open) drawer.close();
    } finally {
      if (!signal.aborted) {
        controller = null;
        skeleton.hidden = true;
        output.removeAttribute("aria-busy");
        if (error.hidden && !list.hidden) ready();
      }
    }
  }

  function loadMore() {
    if (!controller && !list.hidden && error.hidden && list.dataset.next) {
      load(Number(list.dataset.next));
    }
  }

  function update(delay = 0) {
    clearTimeout(timer);
    controller?.abort();
    observer?.disconnect();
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
    updateActive();
    showCount("…");
    if (delay) timer = setTimeout(() => load(1), delay);
    else load(1);
  }

  more.onclick = loadMore;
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
    search.value = "";
    for (const field of selects) field.value = "";
    if (!drawer.open) search.focus();
    update();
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
  ready();
})();
