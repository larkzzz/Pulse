"""Браузерное сравнение трёх локальных демоверсий; зависимость: playwright."""
import argparse
import asyncio
import json
from pathlib import Path
from time import perf_counter
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.async_api import async_playwright, expect

PATIENT = "galina.smirnova@mail.ru"
DOCTOR = "safin@pestrechi-crb.ru"
PASSWORD = "demo1234"
MAP_API = "**/api-maps.yandex.ru/v3/**"
MESSAGES = ".doctor-chat-message__text"


def is_message_post(request):
    return request.method == "POST" and request.url.endswith("/messages")


def ms(start):
    return round((perf_counter() - start) * 1000)


class Network:
    def __init__(self, cdp):
        self.cdp = cdp
        self.reset()
        cdp.on("Network.requestWillBeSent", self.request)
        cdp.on("Network.responseReceived", self.response)
        cdp.on("Network.requestServedFromCache", lambda event: self.cached.add(event["requestId"]))
        cdp.on("Network.loadingFinished", lambda event: self.completed.update(
            {event["requestId"]: event["encodedDataLength"]}
        ))
        cdp.on("Network.loadingFailed", lambda event: self.failed.update({event["requestId"]: event["errorText"]}))
        cdp.on("Network.webSocketCreated", lambda _: self.sockets.append(1))
        for direction in ("Received", "Sent"):
            cdp.on(f"Network.webSocketFrame{direction}", self.frame)

    def reset(self):
        self.requests = {}
        self.cached = set()
        self.completed = {}
        self.failed = {}
        self.sockets = []
        self.frames = []

    def request(self, event):
        url = event["request"]["url"]
        if url.startswith(("http://", "https://")):
            self.requests[event["requestId"]] = urlsplit(url).hostname

    def response(self, event):
        if event["response"].get("fromDiskCache"):
            self.cached.add(event["requestId"])

    def frame(self, event):
        frame = event["response"]
        if frame["opcode"] == 1:
            self.frames.append(len(frame["payloadData"].encode()))

    async def measure(self, start):
        await self.cdp.send("Runtime.evaluate", {"expression": "0"})
        return {
            "ms": ms(start), "http_requests": len(self.requests),
            "http_not_cached": len(self.requests.keys() - self.cached),
            "http_received_bytes": sum(self.completed.get(key, 0) for key in self.requests.keys() - self.cached),
            "ws_opened": len(self.sockets), "ws_text_frames": len(self.frames),
            "ws_text_bytes": sum(self.frames),
            "failed_hosts": {self.requests[key]: error for key, error in self.failed.items() if key in self.requests},
        }


async def login(context, email, expected):
    result = await context.request.post("/login", form={"email": email, "password": PASSWORD})
    assert result.headers.get("hx-redirect") == expected, f"Нужна чистая демобаза: {email}"


async def wait_ready(page, websocket):
    await page.locator("#doctor-chat-message").wait_for()
    if websocket:
        await expect(page.locator("#doctor-chat-status")).to_contain_text("Чат подключён")


async def send(page, text):
    await page.locator("#doctor-chat-message").fill(text)
    await page.get_by_role("button", name="Отправить", exact=True).click()
    await expect(page.locator("#doctor-chat-send-status")).to_contain_text("Сообщение отправлено")
    await expect(page.locator(MESSAGES).filter(has_text=text)).to_have_count(1, timeout=15_000)


async def measure_variant(browser, base_url, websocket, idle_seconds, label, output):
    patient_context = await browser.new_context(
        base_url=base_url, viewport={"width": 1280, "height": 900},
        geolocation={"latitude": 55.76, "longitude": 49.66}, permissions=["geolocation"],
    )
    doctor_context = await browser.new_context(base_url=base_url)
    try:
        await login(patient_context, PATIENT, "/")
        await login(doctor_context, DOCTOR, "/doctor")
        page = await patient_context.new_page()
        doctor = await doctor_context.new_page()
        cdp = await patient_context.new_cdp_session(page)
        network = Network(cdp)
        await cdp.send("Network.enable")
        for mode in ("cold", "warm"):
            if mode == "warm":
                # Обычное повторное открытие, не принудительная перезагрузка кэша.
                await page.goto("about:blank")
            network.reset()
            start = perf_counter()
            await page.goto("/doctor-chat", wait_until="load")
            await wait_ready(page, websocket)
            output[mode] = await network.measure(start)

        await doctor.goto("/doctor", wait_until="load")
        await wait_ready(doctor, websocket)
        question = f"Контрольное сообщение {label}"
        answer = f"Контрольный ответ {label}"
        network.reset()
        start = perf_counter()
        await send(page, question)
        output["send"] = await network.measure(start)
        if not websocket:
            await doctor.locator("#doctor-chat-refresh").click()
        await expect(doctor.locator(MESSAGES).filter(has_text=question)).to_have_count(1, timeout=15_000)

        output["stage"] = "reply"
        network.reset()
        start = perf_counter()
        await send(doctor, answer)
        if not websocket:
            await page.locator("#doctor-chat-refresh").click()
        await expect(page.locator(MESSAGES).filter(has_text=answer)).to_have_count(1, timeout=15_000)
        output["receive_from_doctor_click"] = await network.measure(start)

        # Задержка добавляется к HTTP на стороне пациента, без смены остальных параметров.
        await cdp.send("Network.emulateNetworkConditions", {
            "offline": False, "latency": 250, "downloadThroughput": 125_000,
            "uploadThroughput": 62_500,
        })
        network.reset()
        start = perf_counter()
        delayed = f"Сообщение с задержкой {label}"
        await send(page, delayed)
        output["send_delayed"] = await network.measure(start)
        await cdp.send("Network.emulateNetworkConditions", {
            "offline": False, "latency": 0, "downloadThroughput": -1, "uploadThroughput": -1,
        })

        output["stage"] = "offline"
        message = f"Черновик при обрыве {label}"
        await page.locator("#doctor-chat-message").fill(message)
        token = await page.locator('[name="submission_id"]').input_value()
        network.reset()
        start = perf_counter()
        await patient_context.set_offline(True)
        async with page.expect_event("requestfailed", predicate=is_message_post):
            await page.get_by_role("button", name="Отправить", exact=True).click()
        await expect(page.get_by_role("button", name="Отправить", exact=True)).to_be_enabled()
        draft = await page.locator("#doctor-chat-message").input_value()
        assert draft == message and await page.locator('[name="submission_id"]').input_value() == token
        if not websocket:
            await expect(page.locator("#doctor-chat-send-status")).to_contain_text("Не удалось подтвердить отправку")
        output["offline"] = await network.measure(start)
        output["offline"]["visible_status"] = (await page.locator("#doctor-chat-send-status").inner_text()).strip()
        if not websocket:
            await page.locator("#doctor-chat-refresh").click()
            await expect(page.locator("#doctor-chat-status")).to_contain_text("Не удалось проверить новые сообщения")
        await patient_context.set_offline(False)
        network.reset()
        start = perf_counter()
        await send(page, message)
        output["recovery"] = await network.measure(start)

        # Сервер фиксирует POST, но браузер не получает ответ. Повторяем тот же submission_id.
        lost_ack = f"Отправка без подтверждения {label}"
        await page.locator("#doctor-chat-message").fill(lost_ack)
        token = await page.locator('[name="submission_id"]').input_value()

        async def drop_ack(route):
            response = await route.fetch(max_redirects=0)
            assert response.ok
            await route.abort("connectionreset")

        await page.route("**/messages", drop_ack, times=1)
        async with page.expect_event("requestfailed", predicate=is_message_post):
            await page.get_by_role("button", name="Отправить", exact=True).click()
        await expect(page.get_by_role("button", name="Отправить", exact=True)).to_be_enabled()
        assert await page.locator("#doctor-chat-message").input_value() == lost_ack
        assert await page.locator('[name="submission_id"]').input_value() == token
        if not websocket:
            await expect(page.locator("#doctor-chat-send-status")).to_contain_text("Не удалось подтвердить отправку")
        await send(page, lost_ack)
        await page.reload(wait_until="load")
        await wait_ready(page, websocket)
        counts = [await page.locator(MESSAGES).filter(has_text=text).count()
                  for text in (question, answer, delayed, message, lost_ack)]
        output["lost"] = counts.count(0)
        output["duplicates"] = sum(max(0, count - 1) for count in counts)
        assert counts == [1] * len(counts)

        output["stage"] = "map"
        # Нет ключа Яндекса: считаем попытки запроса SDK, не рисуем и не замеряем тайлы.
        map_attempts = []

        async def block_map(route):
            map_attempts.append(True)
            await route.abort()

        await page.route(MAP_API, block_map)
        network.reset()
        start = perf_counter()
        await page.goto("/help", wait_until="load")
        output["help_open"] = await network.measure(start)
        network.reset()
        start = perf_counter()
        await page.locator("#help-locate").click()
        await expect(page.locator("#help-location-status")).to_contain_text("Нашли ближайший медпункт")
        auto_map = await page.locator('head script[src*="api-maps.yandex.ru"]').count()
        if auto_map or map_attempts:
            await expect(page.locator("[data-map-status]")).to_contain_text("Карта не загрузилась")
        output["nearest_fap"] = await network.measure(start)
        output["map_before_click"] = len(map_attempts)
        before = len(map_attempts)
        await page.locator("[data-show-map]").click()
        await expect(page.locator("[data-map-status]")).to_contain_text("Карта не загрузилась")
        output["map_on_click"] = len(map_attempts) - before
        assert output["map_on_click"] == 1
        await page.locator("#help-fap-select").select_option(index=1)
        await page.get_by_role("button", name="Показать адрес").click()
        await expect(page.locator("[data-fap-route]")).to_be_visible()
        output["manual_fap"] = True

        output["stage"] = "idle"
        await page.goto("/doctor-chat", wait_until="load")
        await wait_ready(page, websocket)
        network.reset()
        start = perf_counter()
        await asyncio.sleep(idle_seconds)  # Преднамеренное окно измерения простоя.
        output["idle"] = await network.measure(start)
        del output["stage"]
    finally:
        await patient_context.close()
        await doctor_context.close()


def loopback_url(value):
    url = urlsplit(value)
    if url.scheme != "http" or url.hostname not in ("localhost", "127.0.0.1", "::1") or url.path not in ("", "/"):
        raise argparse.ArgumentTypeError("Укажите http-адрес локальной демоверсии")
    return value


async def main(args):
    label = uuid4().hex[:8]
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel=args.channel)
        variants = {name: {} for name in "ABC"}
        output = {"chromium": browser.version, "idle_seconds": args.idle_seconds, "variants": variants}
        results = await asyncio.gather(*(
            measure_variant(browser, url, variant == "A", args.idle_seconds, label, variants[variant])
            for variant, url in zip(variants, args.urls)
        ), return_exceptions=True)
        for variant, result in zip(variants, results):
            if isinstance(result, BaseException):
                variants[variant]["error"] = str(result)
        args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if any(isinstance(result, BaseException) for result in results):
            raise SystemExit(f"Есть незавершённые сценарии: {args.output}")
        print(args.output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("urls", nargs=3, type=loopback_url, metavar="URL")
    parser.add_argument("--idle-seconds", type=float, default=300)
    parser.add_argument("--channel", default="chrome")
    parser.add_argument("--output", type=Path, default=Path("browser-benchmark.json"))
    asyncio.run(main(parser.parse_args()))
