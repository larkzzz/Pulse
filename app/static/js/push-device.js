/* Запрашиваем разрешение Web Push только после нажатия пользователем. */
"use strict";
(() => {
  const WIDGET = "[data-push-device]";
  let registration;

  function worker() {
    if (!registration) {
      registration = navigator.serviceWorker.register("/sw.js", { scope: "/" })
        .then(() => navigator.serviceWorker.ready)
        .catch((error) => { registration = undefined; throw error; });
    }
    return registration;
  }

  function status(widget, text, action = "", label = "") {
    widget.querySelector("[data-push-status]").textContent = text;
    const button = widget.querySelector("[data-push-toggle]");
    button.hidden = !action;
    button.dataset.action = action;
    button.textContent = label;
  }

  function rotateWidget(widget, subscription) {
    const saved = widget.dataset.subscribed === "yes";
    const on = widget.dataset.enabled === "yes";
    const remove = saved ? "disable" : "";
    if (Notification.permission === "denied") {
      status(widget, "Браузер запретил уведомления. Разрешите их в настройках сайта.",
        remove, "Отключить на этом устройстве");
    } else if (!on) {
      status(widget, "Уведомления выключены для всей учётной записи. Чтобы включить их, измените настройку выше и сохраните.",
        remove, "Отключить на этом устройстве");
    } else if (saved && subscription && usesKey(subscription, publicKey(widget))) {
      status(widget, "Уведомления на этом устройстве включены.", "disable", "Отключить на этом устройстве");
    } else {
      status(widget, "Уведомления на этом устройстве не подключены.", "enable", "Включить на этом устройстве");
    }
  }

  async function show(widget) {
    if (!widget || widget.dataset.busy === "yes") return;
    if (!window.isSecureContext) {
      status(widget, "Уведомления работают только при защищённом подключении к сайту.");
      return;
    }
    if (!("serviceWorker" in navigator) || !("PushManager" in window) || !("Notification" in window)) {
      status(widget, "Уведомления в этом браузере недоступны. На iPhone попробуйте добавить «Пульс» на экран «Домой».");
      return;
    }
    try {
      const response = await fetch("/notifications/device/status", {cache: "no-store", redirect: "manual"});
      if (!response.ok) throw new Error("status");
      const state = await response.json();
      if (!state.ready) {
        status(widget, "Сервис уведомлений сейчас недоступен. Попробуйте позже.");
        return;
      }
      widget.dataset.subscribed = state.endpoint_hash ? "yes" : "no";
      widget.dataset.enabled = state.enabled ? "yes" : "no";
      const ready = await worker();
      const subscription = await ready.pushManager.getSubscription();
      if (state.enabled && state.endpoint_hash && subscription && Notification.permission === "granted" &&
          usesKey(subscription, publicKey(widget)) && await endpointHash(subscription.endpoint) !== state.endpoint_hash) {
        const updated = await save(widget, "PUT", subscription);
        if (updated.status !== 204) {
          status(widget, "Подписка изменилась. Подключите уведомления снова.", "enable", "Включить на этом устройстве");
          return;
        }
      }
      rotateWidget(widget, subscription);
    } catch {
      status(widget, "Не удалось проверить уведомления. Обновите страницу и попробуйте снова.");
    }
  }

  function save(widget, method, subscription) {
    return fetch("/notifications/device", {
      method,
      credentials: "same-origin",
      redirect: "manual",
      headers: { "Content-Type": "application/json", "X-Notification-Token": widget.dataset.token },
      ...(subscription ? { body: JSON.stringify(subscription.toJSON()) } : {}),
    });
  }

  function publicKey(widget) {
    const key = widget.dataset.key.replace(/-/g, "+").replace(/_/g, "/");
    return Uint8Array.from(atob(key.padEnd(Math.ceil(key.length / 4) * 4, "=")), (char) => char.charCodeAt(0));
  }

  async function endpointHash(endpoint) {
    const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(endpoint));
    return Array.from(new Uint8Array(hash), (n) => n.toString(16).padStart(2, "0")).join("");
  }

  function usesKey(subscription, key) {
    const savedKey = subscription.options?.applicationServerKey;
    return !savedKey || String(new Uint8Array(savedKey)) === String(key);
  }

  async function enable(widget) {
    if (await Notification.requestPermission() !== "granted") {
      rotateWidget(widget, null);
      return;
    }
    const manager = (await worker()).pushManager;
    const key = publicKey(widget);
    const subscribe = () => manager.subscribe({ userVisibleOnly: true, applicationServerKey: key });
    let current = await manager.getSubscription();
    // Провайдер уже мог отозвать подписку, которую браузер ещё показывает.
    if (current && (widget.dataset.subscribed !== "yes" || !usesKey(current, key))) {
      await current.unsubscribe();
      current = null;
    }
    let subscription = current || await subscribe();
    let response = await save(widget, "POST", subscription);
    if (response.status === 409 && current) {
      await current.unsubscribe();
      subscription = await subscribe();
      response = await save(widget, "POST", subscription);
    }
    if (response.status !== 204) throw new Error(String(response.status));
    widget.dataset.subscribed = "yes";
    rotateWidget(widget, subscription);
  }

  async function disable(widget) {
    const response = await save(widget, "DELETE");
    if (response.status !== 204) throw new Error(String(response.status));
    widget.dataset.subscribed = "no";
    const subscription = await (await worker()).pushManager.getSubscription();
    if (subscription) await subscription.unsubscribe();
    rotateWidget(widget, null);
  }

  document.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-push-toggle]");
    if (!button) return;
    const widget = button.closest(WIDGET);
    const action = button.dataset.action;
    button.disabled = true;
    widget.dataset.busy = "yes";
    try {
      if (action === "disable") await disable(widget);
      else if (action === "enable") await enable(widget);
    } catch (error) {
      widget.querySelector("[data-push-status]").textContent = error.message === "409"
        ? "Не удалось подключить это устройство. Возможно, уже подключено 10 устройств."
        : "Не удалось изменить уведомления. Обновите страницу и попробуйте снова.";
    } finally {
      button.disabled = false;
      widget.dataset.busy = "no";
    }
  });
  document.addEventListener("htmx:afterSwap", (event) => show(event.detail.target.querySelector(WIDGET)));
  navigator.serviceWorker?.addEventListener("message", (event) => {
    if (event.data === "pulse-subscription-changed") show(document.querySelector(WIDGET));
  });
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) show(document.querySelector(WIDGET));
  });
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") show(document.querySelector(WIDGET));
  });
  show(document.querySelector(WIDGET));
})();
