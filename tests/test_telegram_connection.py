"""The bot's connection: messages arrive, and keep arriving when it breaks.

Telegram is played by a small local server that posts messages to whatever
address it was last given, exactly as the real one does. The tunnel is a real
separate process that forwards to Shamsu, so closing it really cuts the line.
"""
from __future__ import annotations

import asyncio
import json
import re
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from playwright.sync_api import sync_playwright
from rich.console import Console

from shamsu.integrations.telegram import diagnostics, local, service as service_module
from shamsu.integrations.telegram.service import TelegramService, poller_status
from shamsu.integrations.telegram.transport import TelegramBotApiTransport
from shamsu.integrations.telegram.webhook import (
    CloudflaredQuickTunnel,
    LocalHTTPServer,
    TelegramWebhookError,
    check_public_address,
)
from shamsu.webui.server import WebPortal

TOKEN = "123456:AAH-a-made-up-token-value"
ELSEWHERE = "https://someone-else.example/hook"

#: Run as `python tunnel --url <local address>`, the way cloudflared is run.
TUNNEL = '''
import socketserver, sys, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

class Forward(BaseHTTPRequestHandler):
    def log_message(self, *_args): pass
    def do_GET(self): self.forward(None)
    def do_POST(self): self.forward(self.rfile.read(int(self.headers["Content-Length"])))
    def forward(self, body):
        request = urllib.request.Request(sys.argv[2] + self.path, data=body, headers=dict(self.headers))
        try:
            reply = urllib.request.urlopen(request, timeout=10)
        except urllib.error.HTTPError as error:
            reply = error
        data = reply.read()
        self.send_response(reply.status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

ThreadingHTTPServer.server_bind = socketserver.TCPServer.server_bind  # no slow name lookup
server = ThreadingHTTPServer(("127.0.0.1", 0), Forward)
print(f"INF https://shamsu-{server.server_address[1]}.trycloudflare.com", flush=True)
print("INF Registered tunnel connection", flush=True)
server.serve_forever()
'''


def _real(address: str) -> str:
    """Where a made-up public address leads on this computer."""
    found = re.match(r"https://shamsu-(\d+)\.trycloudflare\.com", address)
    return address.replace(found.group(), f"http://127.0.0.1:{found.group(1)}") if found else address


class Telegram:
    def __init__(self) -> None:
        self.url = ""
        self.secret = ""
        self.waiting: list[dict] = []
        self.calls: list[tuple[str, dict]] = []
        self.said: list[str] = []
        self.refuse: set[str] = set()
        self.number = 0
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
                method = self.path.rsplit("/", 1)[1]
                fake.calls.append((method, body))
                result = True
                if method in fake.refuse:
                    self._reply({"ok": False, "description": "Bad Request: not now"}, 400)
                    return
                if method == "setWebhook":
                    fake.url, fake.secret = body["url"], body["secret_token"]
                    if body["drop_pending_updates"]:
                        fake.waiting.clear()
                elif method == "deleteWebhook":
                    fake.url = ""
                elif method == "getWebhookInfo":
                    result = {"url": fake.url, "pending_update_count": len(fake.waiting)}
                elif method == "getMe":
                    result = {"username": "shamsu_bot"}
                elif method == "sendMessage":
                    fake.said.append(body["text"])
                    result = {"message_id": len(fake.said)}
                self._reply({"ok": True, "result": result})

            def _reply(self, payload, status=200):
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.http = LocalHTTPServer(("127.0.0.1", 0), Handler)
        self.api = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def count(self, method: str) -> int:
        return sum(1 for name, _body in self.calls if name == method)

    def write(self, text: str) -> None:
        """Somebody writes to the bot."""
        self.number += 1
        self.waiting.append({
            "update_id": self.number,
            "message": {
                "message_id": self.number, "text": text,
                "from": {"id": 7, "first_name": "Sam"}, "chat": {"id": 7, "type": "private"},
            },
        })
        self.deliver()

    def deliver(self) -> None:
        """Like Telegram: what the address does not accept waits for the next try."""
        while self.waiting and self.url:
            try:
                reply = httpx.post(
                    _real(self.url), json=self.waiting[0], timeout=10,
                    headers={"X-Telegram-Bot-Api-Secret-Token": self.secret},
                )
            except httpx.HTTPError:
                return
            if reply.status_code != 200:
                return
            self.waiting.pop(0)


@pytest.fixture
def telegram():
    fake = Telegram()
    yield fake
    fake.http.shutdown()
    fake.http.server_close()


class Line:
    """A bot with its connection, and ways to break it."""

    def __init__(self, project: Path, telegram: Telegram) -> None:
        self.telegram = telegram
        self.tunnels: list[CloudflaredQuickTunnel] = []
        self.no_answer: set[str] = set()
        self.checks = 0
        self.fail_tunnels = 0
        self.service = TelegramService(
            project, token=TOKEN, check_seconds=0.05,
            transport=TelegramBotApiTransport(bot_token=TOKEN, base_url=telegram.api),
            tunnel_factory=self._tunnel, check_address=self._check,
        )

    def _tunnel(self, local_url: str) -> CloudflaredQuickTunnel:
        if self.fail_tunnels:
            self.fail_tunnels -= 1
            raise TelegramWebhookError("no tunnel to be had")
        self.tunnels.append(CloudflaredQuickTunnel(local_url, executable=sys.executable))
        return self.tunnels[-1]

    async def _check(self, address: str) -> str:
        self.checks += 1
        return "HTTP 530" if address in self.no_answer else await check_public_address(_real(address))

    def state(self) -> str:
        return poller_status(self.service.workspace)["connection"]

    async def until(self, ready, what: str) -> None:
        deadline = time.monotonic() + 20
        while not ready():
            assert time.monotonic() < deadline, f"never happened: {what}"
            await asyncio.sleep(0.02)

    async def checked(self, times: int) -> None:
        wanted = self.checks + times
        await self.until(lambda: self.checks >= wanted, "a check")

    async def answers(self, text: str = "/help") -> None:
        before = len(self.telegram.said)
        await asyncio.to_thread(self.telegram.write, text)
        await self.until(lambda: len(self.telegram.said) > before, "an answer on the phone")


@pytest.fixture
def line(tmp_path, telegram, monkeypatch):
    project = tmp_path / "shop"
    project.mkdir()
    (tmp_path / "tunnel").write_text(TUNNEL, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(service_module, "RECONNECT_DELAYS", (0.0, 0.05))
    monkeypatch.setattr(service_module, "CHECKS_PER_REGISTRATION", 1)
    made = Line(project, telegram)
    yield made
    for tunnel in made.tunnels:
        tunnel.stop()


def run(line: Line, scenario) -> None:
    async def whole() -> None:
        started = await line.service.start()
        assert started.outcome == "started", started.detail
        try:
            await scenario()
        finally:
            await line.service.stop()

    asyncio.run(asyncio.wait_for(whole(), 60))


def test_opening_the_receiver_looks_up_no_network_name(line, monkeypatch):
    def lookup(*_args):
        raise AssertionError("on some Macs this holds up the start by half a minute")

    monkeypatch.setattr(socket, "getfqdn", lookup)

    async def scenario():
        assert line.state() == "connected"

    run(line, scenario)


def test_a_message_arrives_and_nothing_is_polled(line, telegram):
    async def scenario():
        assert line.state() == "connected"
        await line.answers()

    run(line, scenario)
    assert telegram.count("getUpdates") == 0
    assert telegram.url == ""
    assert not line.tunnels[0].alive()


def test_a_closed_tunnel_is_replaced_and_no_message_is_lost(line, telegram):
    async def scenario():
        first = telegram.url
        line.tunnels[0]._process.kill()
        await asyncio.to_thread(telegram.write, "/help")
        await line.until(lambda: telegram.url not in ("", first), "a new address")
        await line.until(lambda: line.state() == "connected", "connected again")
        await asyncio.to_thread(telegram.deliver)
        await line.until(lambda: telegram.said, "the answer to the waiting message")
        await line.answers()

    run(line, scenario)
    assert len(line.tunnels) == 2
    assert not line.tunnels[1].alive()
    assert poller_status(line.service.workspace)["last_error"] == ""


def test_an_address_that_stops_working_is_replaced(line, telegram):
    """The process can be fine while its address is dead, as after a long sleep."""
    async def scenario():
        first = telegram.url
        line.no_answer.add(re.match(r"https://[^/]+", first).group())
        assert line.tunnels[0].alive()
        await line.until(lambda: telegram.url != first, "a new address")
        await line.answers()

    run(line, scenario)
    assert not line.tunnels[0].alive()


def test_one_missed_check_does_not_change_the_address(line, telegram):
    async def scenario():
        address = re.match(r"https://[^/]+", telegram.url).group()
        for _ in range(3):
            line.no_answer.add(address)
            await line.checked(1)
            line.no_answer.clear()
            await line.checked(2)

    run(line, scenario)
    assert len(line.tunnels) == 1


def test_it_keeps_trying_until_a_tunnel_opens(line, telegram):
    async def scenario():
        line.fail_tunnels = 4
        line.tunnels[0]._process.kill()
        await line.until(lambda: line.state() == "reconnecting", "it says it lost the connection")
        await line.until(lambda: line.state() == "connected", "connected again")
        await line.answers()

    run(line, scenario)


def test_telegram_forgetting_the_address_is_repaired(line, telegram):
    async def scenario():
        first, telegram.url = telegram.url, ""
        await line.until(lambda: telegram.url == first, "the address again")
        await line.answers()

    run(line, scenario)
    assert len(line.tunnels) == 1


def test_another_program_taking_the_bot_is_reported_not_fought(line, telegram):
    async def scenario():
        ours = telegram.url
        telegram.url = ELSEWHERE
        await line.until(lambda: line.state() == "taken-over", "it notices")
        assert "https://someone-else.example" in poller_status(line.service.workspace)["last_error"]
        # Even losing its tunnel must not make it grab the bot back.
        line.tunnels[0]._process.kill()
        seen = telegram.count("getWebhookInfo")
        await line.until(lambda: telegram.count("getWebhookInfo") > seen + 3, "more checks")
        assert telegram.url == ELSEWHERE
        telegram.url = ""
        await line.until(lambda: telegram.url not in ("", ours), "the bot back once it is free")
        await line.answers()

    run(line, scenario)


def test_stopping_leaves_the_other_program_its_bot(line, telegram):
    async def scenario():
        telegram.url = ELSEWHERE
        await line.until(lambda: line.state() == "taken-over", "it notices")

    run(line, scenario)
    assert telegram.url == ELSEWHERE


def test_stopping_during_a_reconnect_leaves_nothing_behind(line, telegram):
    async def scenario():
        telegram.refuse.add("setWebhook")
        line.tunnels[0]._process.kill()
        await line.until(lambda: len(line.tunnels) > 1, "a new tunnel")

    run(line, scenario)
    calls = len(telegram.calls)
    time.sleep(0.5)
    assert len(telegram.calls) == calls
    assert not [tunnel for tunnel in line.tunnels if tunnel.alive()]
    assert poller_status(line.service.workspace)["running"] is False


def test_a_tunnel_stopped_before_it_opens_never_opens(tmp_path, monkeypatch):
    (tmp_path / "tunnel").write_text("import time; time.sleep(60)", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    tunnel = CloudflaredQuickTunnel("http://127.0.0.1:1", executable=sys.executable)
    threading.Timer(0.5, tunnel.stop).start()
    began = time.monotonic()
    with pytest.raises(TelegramWebhookError):
        tunnel.start()
    assert time.monotonic() - began < 15
    assert not tunnel.alive()
    with pytest.raises(TelegramWebhookError):
        tunnel.start()
    assert not tunnel.alive()


def test_your_own_address_is_watched_but_never_replaced(line, telegram, monkeypatch):
    monkeypatch.setenv("SHAMSU_TELEGRAM_WEBHOOK_URL", "https://bot.example")
    down = []

    async def check(address: str) -> str:
        assert address == "https://bot.example"
        return "HTTP 502" if down else ""

    line.service.check_address = check

    async def scenario():
        first = telegram.url
        down.append(True)
        await line.until(lambda: line.state() == "unreachable", "it says so")
        assert "HTTP 502" in poller_status(line.service.workspace)["last_error"]
        down.clear()
        await line.until(lambda: line.state() == "connected", "connected again")
        assert telegram.url == first

    run(line, scenario)
    assert line.tunnels == []


def test_the_secrets_are_different_and_never_shown(line, telegram):
    async def scenario():
        path = urlsplit(telegram.url).path.rsplit("/", 1)[1]
        assert telegram.secret not in telegram.url
        probe = await asyncio.to_thread(diagnostics.probe, TOKEN, base_url=telegram.api)
        line.service._record_error(f"failed {telegram.url} {telegram.secret} {TOKEN}")
        shown = json.dumps([
            poller_status(line.service.workspace), probe.to_dict(),
            line.service.local_panel("status").message,
        ])
        assert probe.webhook_url == poller_status(line.service.workspace)["webhook_url"] != ""
        for secret in (path, telegram.secret, TOKEN):
            assert secret not in shown

    run(line, scenario)


def test_a_failed_start_can_be_tried_again(line, telegram, monkeypatch, tmp_path):
    """The first failure used to leave a closed connection that every later try used."""
    monkeypatch.setattr(local, "TelegramService", lambda *_a, **_k: Line(tmp_path, telegram).service)
    manager = local.LocalTelegramBridgeManager()
    telegram.refuse.add("setWebhook")
    failed = manager.start(tmp_path)
    assert (failed.outcome, "not now" in failed.detail) == ("failed", True)
    telegram.refuse.clear()
    try:
        assert manager.start(tmp_path).outcome == "started"
    finally:
        manager.stop()
    assert telegram.url == ""


@pytest.mark.parametrize(
    ("command", "said"),
    [
        ("/remote_control polling", "Polling was removed"),
        ("/remote_control", "SHAMSU_TELEGRAM_WEBHOOK_URL"),
    ],
)
def test_the_terminal_says_what_to_do(command, said, telegram, monkeypatch, tmp_path):
    """Without cloudflared there is no address, so it names both ways to get one."""
    real = TelegramService

    def make(workspace, **options):
        transport = TelegramBotApiTransport(bot_token=TOKEN, base_url=telegram.api)
        return real(workspace, token=TOKEN, transport=transport, **options)

    monkeypatch.setattr(local, "TelegramService", make)
    monkeypatch.setattr(local, "_MANAGER", local.LocalTelegramBridgeManager())
    console = Console(record=True, width=200)
    local.handle_remote_control_command(command, tmp_path, console)
    text = console.export_text()
    assert said in text
    assert "polling" not in text.lower() or command.endswith("polling")


def test_the_settings_page_says_whether_messages_arrive(monkeypatch, tmp_path):
    here = "https://shamsu-1.trycloudflare.com"
    bot = {"running": True, "connection": "connected", "webhook_url": here}
    probe = {"webhook_url": here}
    status = service_module.poller_status
    monkeypatch.setattr(
        service_module, "poller_status",
        lambda workspace=None: status(workspace) | {"configured": True, "is_this_process": True} | bot,
    )
    monkeypatch.setattr(
        diagnostics, "probe",
        lambda _token: diagnostics.BotProbe(True, bot_username="shamsu_bot", **probe),
    )
    portal = WebPortal(tmp_path, port=0)
    portal.start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(portal.base_url)

            def shown() -> tuple[str, str]:
                page.reload()
                page.locator("#open-settings").click()
                page.get_by_role("button", name="Test connection", exact=True).click()
                page.locator("#tg-probe").wait_for()
                return page.locator("#tg-facts").inner_text(), page.locator("#tg-probe").inner_text()

            facts, answer = shown()
            assert "Connected" in facts
            assert answer == "@shamsu_bot works. Telegram sends its messages to this computer."

            bot["connection"] = "taken-over"
            probe |= {"webhook_url": ELSEWHERE, "pending_updates": 2}
            facts, answer = shown()
            assert "Another program is receiving this bot's messages" in facts
            assert ELSEWHERE in answer
            assert "Messages waiting: 2." in answer

            bot |= {"running": False, "connection": ""}
            facts, answer = shown()
            assert "Status" not in facts
            assert "It isn't running" in answer
            assert errors == []
            browser.close()
    finally:
        portal.stop()
