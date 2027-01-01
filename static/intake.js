"use strict";

(() => {
  const intake = document.getElementById("intake");
  const card = document.getElementById("intake-card");
  const message = document.getElementById("intake-message");
  const retry = document.getElementById("intake-retry");
  const interval = 3000;
  let lastCheck = new Date();
  let timer, pending;
  let stopped = false;
  let confirmed = false;

  function announce(text) {
    if (message.textContent === text) return;
    message.classList.toggle("notice", Boolean(text));
    message.textContent = text;
  }

  function lock(value) {
    confirmed = !value;
    for (const save of card.querySelectorAll("[data-save]")) {
      save.disabled = value;
      save.classList.toggle("opacity-50", value);
    }
  }

  function unavailable() {
    lock(true);
    retry.hidden = false;
    const time = lastCheck.toLocaleString("ru-RU", { timeZone: document.body.dataset.zone });
    announce("Не удалось обновить приём. Последняя проверка — " + time +
      " (" + document.body.dataset.zoneLabel + "). Перед сохранением проверьте статус ещё раз.");
  }

  function replaceCard(html, notice) {
    const moveFocus = card.contains(document.activeElement) || document.querySelector("dialog[open]") ||
      document.activeElement === retry;
    document.querySelectorAll("dialog[open]").forEach(dialog => dialog.close());
    card.innerHTML = html;
    const reminders = card.querySelector("template[data-reminders-label]");
    const badge = reminders?.content.querySelector(".bell-count");
    for (const link of document.querySelectorAll(".reminders-link")) {
      link.querySelector(".bell-count")?.remove();
      if (badge) link.append(badge.cloneNode(true));
      if (link.hasAttribute("aria-label")) {
        link.setAttribute("aria-label", reminders?.dataset.remindersLabel || "Напоминания");
      }
    }
    reminders?.remove();
    card.dispatchEvent(new Event("intake:updated", { bubbles: true }));
    announce(notice);
    if (moveFocus) message.focus();
  }

  function denyAccess() {
    stopped = true;
    retry.hidden = true;
    replaceCard("", "Приём недоступен. Проверьте вход в аккаунт и доступ к питомцу.");
  }

  function pause() {
    lock(true);
    clearTimeout(timer);
    pending?.abort();
    pending = null;
  }

  function schedule() {
    if (!stopped && !document.hidden && navigator.onLine) timer = setTimeout(check, interval);
  }

  async function check() {
    if (stopped || document.hidden || pending) return;
    clearTimeout(timer);
    lock(true);
    if (!navigator.onLine) return unavailable();
    const request = new AbortController();
    pending = request;
    const timeout = setTimeout(() => request.abort(), 5000);
    try {
      const response = await fetch(intake.dataset.stateUrl, {
        cache: "no-store",
        redirect: "manual",
        headers: { "X-Intake-Version": intake.dataset.version },
        signal: request.signal
      });
      if (pending !== request) return;
      // LoginRequiredMiddleware redirects expired sessions to the login page.
      if (response.type === "opaqueredirect" || [401, 403, 404].includes(response.status)) {
        denyAccess();
        return;
      }
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (pending !== request) return;
      if (request.signal.aborted || !navigator.onLine || document.hidden) throw new Error();
      if (String(data.viewer) !== document.body.dataset.user) {
        denyAccess();
        return;
      }
      if (data.zone !== document.body.dataset.zone) {
        lock(true);
        announce("Часовой пояс изменился. Обновите страницу перед сохранением.");
        return;
      }
      if (data.version !== intake.dataset.version) {
        if (!data.html) throw new Error();
        const author = data.marked_by ? " · " + data.marked_by : "";
        const action = data.revision && data.state === "due" ? "Отметка отменена. " : "Приём обновлён. ";
        const time = data.actual_at ? " · " + data.actual_at.slice(11, 16) : "";
        const notice = data.archived ? "Курс удалён. Приём доступен только для чтения." :
          action + data.label + time + author;
        replaceCard(data.html, notice);
        intake.dataset.version = data.version;
      } else if (!retry.hidden) {
        announce("Статус проверен. " + data.label);
      } else if (message.querySelector("a")) {
        announce("");
      }
      lastCheck = new Date();
      retry.hidden = true;
      lock(false);
    } catch {
      if (pending === request) unavailable();
    } finally {
      clearTimeout(timeout);
      if (pending === request) {
        pending = null;
        schedule();
      }
    }
  }

  card.addEventListener("submit", event => {
    if (!confirmed || pending || stopped || !navigator.onLine || document.hidden) {
      event.preventDefault();
    }
  }, true);
  card.addEventListener("submit", event => {
    if (!event.defaultPrevented) pause();
  });
  retry.addEventListener("click", check);
  function resume() {
    pause();
    check();
  }
  document.addEventListener("visibilitychange", () => document.hidden ? pause() : resume());
  window.addEventListener("pagehide", pause);
  window.addEventListener("pageshow", event => {
    if (event.persisted || performance.getEntriesByType("navigation")[0]?.type === "back_forward") {
      resume();
    }
  });
  window.addEventListener("offline", () => {
    if (stopped) return;
    pause();
    unavailable();
    schedule();
  });
  window.addEventListener("online", resume);
  check();
})();
