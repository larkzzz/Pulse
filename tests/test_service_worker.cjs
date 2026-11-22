const assert = require("node:assert/strict");
const { createHash, webcrypto } = require("node:crypto");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const test = require("node:test");
const { runInNewContext } = require("node:vm");

const script = readFileSync(join(__dirname, "../app/static/js/sw.js"), "utf8");
const origin = "https://pulse.example";

function worker({ windows = [], registration = {}, fetch } = {}) {
  const handlers = {};
  const opened = [];
  const self = {
    location: { origin },
    registration,
    clients: {
      async matchAll() { return windows; },
      async openWindow(url) { opened.push(url); },
    },
    addEventListener(name, handler) { handlers[name] = handler; },
  };
  runInNewContext(script, { self, URL, crypto: webcrypto, TextEncoder, Uint8Array, fetch });
  return {
    opened,
    async dispatch(name, params) {
      let pending;
      handlers[name]({...params, waitUntil(promise) { pending = promise; }});
      await pending;
    },
  };
}

test("открытая страница лекарства заново проверит доступ перед показом", async () => {
  const path = "/reminders/1/2026-11-22/0905";
  const operations = [];
  const context = worker({windows: [{
    url: origin + path,
    async navigate(url) {
      operations.push(url);
      return { async focus() { operations.push("focus"); } };
    },
  }]});
  await context.dispatch("notificationclick", {notification: {data: {path}, close() {}}});
  assert.deepEqual(operations, [origin + path, "focus"]);
  assert.deepEqual(context.opened, []);
});

test("клик по чату использует окно, находящееся по конечному URL", async () => {
  const path = "/notifications/chat/42";
  const operations = [];
  const context = worker({windows: [{
    url: origin + "/doctor/patients/42#doctor-chat-title",
    async navigate(url) {
      operations.push(url);
      return { async focus() { operations.push("focus"); } };
    },
  }]});
  await context.dispatch("notificationclick", {notification: {data: {path}, close() {}}});
  assert.deepEqual(operations, [origin + path, "focus"]);
  assert.deepEqual(context.opened, []);
});

test("ротация сохраняет только подписку текущего устройства", async () => {
  const previous = "https://fcm.googleapis.com/fcm/send/previous";
  const next = {endpoint: "https://fcm.googleapis.com/fcm/send/next"};
  const endpoint_hash = createHash("sha256").update(previous).digest("hex");
  const calls = [];
  const context = worker({fetch: async (url, options) => {
    calls.push([url, options]);
    return {ok: true, async json() { return {ready: true, enabled: true, endpoint_hash, token: "csrf"}; }};
  }});
  await context.dispatch("pushsubscriptionchange", {
    oldSubscription: {endpoint: previous},
    newSubscription: {toJSON: () => next},
  });
  assert.equal(calls[1][0], "/notifications/device");
  assert.equal(calls[1][1].method, "PUT");
  assert.equal(calls[1][1].headers["X-Notification-Token"], "csrf");
  assert.deepEqual(JSON.parse(calls[1][1].body), next);
  await context.dispatch("pushsubscriptionchange", {
    oldSubscription: {endpoint: previous + "-other-browser"},
    newSubscription: {toJSON: () => next},
  });
  assert.equal(calls.length, 3);
});
