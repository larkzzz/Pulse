/* Только Web Push. Страницы и данные «Пульса» не кэшируются. */
"use strict";

self.addEventListener("install", (event) => event.waitUntil(self.skipWaiting()));
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

function safePath(path) {
  const allowed = /^\/(?:reminders\/[0-9]+\/[0-9]{4}-[0-9]{2}-[0-9]{2}\/[0-9]{4}|notifications\/chat(?:\/[0-9]+)?)$/;
  return typeof path === "string" && allowed.test(path) ? path : "/";
}

function chatPath(path) {
  if (path === "/notifications/chat") return "/doctor-chat";
  const match = /^\/notifications\/chat\/([0-9]+)$/.exec(path);
  return match ? `/doctor/patients/${match[1]}` : null;
}

self.addEventListener("push", (event) => {
  let data = {};
  try {
    if (event.data) data = event.data.json() || {};
  } catch {
    // Даже если данные не читаются, показываем нейтральную подсказку.
  }
  event.waitUntil(self.registration.showNotification(
    typeof data.title === "string" ? data.title : "Пульс",
    {
      body: typeof data.body === "string" ? data.body : "Откройте «Пульс».",
      tag: typeof data.tag === "string" ? data.tag : "pulse",
      icon: "/static/icons/pulse.svg",
      data: { path: safePath(data.url) },
    },
  ));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = new URL(safePath(event.notification.data?.path), self.location.origin).href;
  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    const finalChat = chatPath(new URL(url).pathname);
    const matching = windows.find((window) => {
      const existing = new URL(window.url);
      return existing.href === url || (finalChat && existing.origin === self.location.origin && existing.pathname === finalChat);
    });
    if (matching) {
      // Старая вкладка могла остаться открытой после выхода. Заново проверяем доступ.
      try {
        const refreshed = await matching.navigate(url);
        if (refreshed) return refreshed.focus();
      } catch {
        // Некоторые браузеры не позволяют перенаправить клиент.
      }
    }
    return self.clients.openWindow(url);
  })());
});

self.addEventListener("pushsubscriptionchange", (event) => {
  event.waitUntil((async () => {
    try {
      const response = await fetch("/notifications/device/status", {cache: "no-store", redirect: "manual"});
      if (!response.ok) return;
      const state = await response.json();
      if (!state.ready || !state.enabled || !state.endpoint_hash || !event.oldSubscription) return;
      const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(event.oldSubscription.endpoint));
      const previous = Array.from(new Uint8Array(hash), (n) => n.toString(16).padStart(2, "0")).join("");
      if (previous !== state.endpoint_hash) return;
      let subscription = event.newSubscription || await self.registration.pushManager.getSubscription();
      if (!subscription && event.oldSubscription.options?.applicationServerKey) {
        subscription = await self.registration.pushManager.subscribe({
          userVisibleOnly: true, applicationServerKey: event.oldSubscription.options.applicationServerKey,
        });
      }
      if (subscription) {
        await fetch("/notifications/device", {
          method: "PUT", redirect: "manual",
          headers: {"Content-Type": "application/json", "X-Notification-Token": state.token},
          body: JSON.stringify(subscription.toJSON()),
        });
      }
    } catch {
      // Если браузер не даёт обновить подписку в фоне, её сверит страница настроек.
    } finally {
      const windows = await self.clients.matchAll({type: "window"});
      windows.forEach((window) => window.postMessage("pulse-subscription-changed"));
    }
  })());
});
