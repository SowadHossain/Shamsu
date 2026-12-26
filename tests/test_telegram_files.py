"""A file sent from the phone must arrive, and the model must know where it is.

It used to be saved empty: only its name was kept, the reply said "Received",
and the model was told nothing. The real transport talks to a local stand-in
for Telegram here; only the bot token and the model are made up.
"""
from __future__ import annotations

import asyncio
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from shamsu.integrations.telegram.files import MAX_UPLOAD_BYTES, sanitize_filename
from shamsu.integrations.telegram.models import (
    TelegramChat,
    TelegramFile,
    TelegramMessage,
    TelegramUpdate,
    TelegramUser,
)
from shamsu.integrations.telegram.service import TelegramService
from shamsu.integrations.telegram.transport import TelegramBotApiTransport

TOKEN = "123456:AAH-made-up"
CSV = b"name,price\ntea,3\n"
assert len(CSV) == 17


class Telegram:
    """Hands out files and keeps what the bot says."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {"prices": CSV}
        self.broken: set[str] = set()
        self.said: list[str] = []
        self.sent_bytes = 0
        self.hold = threading.Event()
        self.hold.set()
        #: After this many bytes the rest of the file does not come.
        self.stall_after = 0
        self.give_up = threading.Event()
        self.sent_all = False
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _json(self, payload, status=200):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path.endswith("/getFile"):
                    if body["file_id"] in fake.files:
                        self._json({"ok": True, "result": {"file_path": body["file_id"]}})
                    else:
                        self._json({"ok": False, "description": "Bad Request: wrong file_id"}, 400)
                    return
                if self.path.endswith("/sendMessage"):
                    fake.said.append(body["text"])
                self._json({"ok": True, "result": {"message_id": len(fake.said)}})

            def do_GET(self):
                name = self.path.rsplit("/", 1)[1]
                assert self.path == f"/file/bot{TOKEN}/{name}"
                fake.hold.wait(20)
                data = fake.files[name]
                self.send_response(200)
                # No length, as a server is free to do: the limit must hold anyway.
                if name in fake.broken:
                    self.send_header("Content-Length", str(len(data) + 100))
                self.end_headers()
                try:
                    for start in range(0, len(data), 65536):
                        self.wfile.write(data[start:start + 65536])
                        fake.sent_bytes += 65536
                        if fake.sent_bytes == fake.stall_after:
                            fake.give_up.wait(10)
                    fake.sent_all = True
                except OSError:
                    pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()


class Model:
    """Reads the first file it is told about, then answers with what was in it."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.reading = False

    async def chat(self, **kwargs):
        if self.reading:
            self.reading = False
            read = next(m["content"] for m in reversed(kwargs["messages"]) if m["role"] == "tool")
            return {"message": {"content": f"It says: {read}", "tool_calls": []}}
        text = next(m["content"] for m in reversed(kwargs["messages"]) if m["role"] == "user")
        self.asked.append(text)
        found = re.search(r"\.shamsu/[^\s,]+", text)
        if not found:
            return {"message": {"content": "No file.", "tool_calls": []}}
        path, self.reading = found.group(), True
        call = {"function": {"name": "read_file", "arguments": {"filepath": path}}}
        return {"message": {"content": "", "tool_calls": [call]}}


@pytest.fixture
def telegram():
    fake = Telegram()
    yield fake
    fake.hold.set()
    fake.give_up.set()
    fake.http.shutdown()
    fake.http.server_close()


@pytest.fixture
def model(monkeypatch):
    fake = Model()
    monkeypatch.setattr("shamsu.agents.chat_loop._default_ollama_client", lambda *_a, **_k: fake)
    return fake


@pytest.fixture
def phone(tmp_path, telegram, model):
    """Send messages the way Telegram delivers them, and wait for the answers."""
    project = tmp_path / "shop"
    project.mkdir()
    numbers = iter(range(1, 100))

    def send(*messages: dict, paired: bool = True, between=None) -> list[str]:
        async def deliver():
            transport = TelegramBotApiTransport(
                bot_token=TOKEN, offset_getter=lambda: 0, offset_setter=lambda _v: None,
                base_url=telegram.url,
            )
            service = TelegramService(project, token=TOKEN, transport=transport)
            user, chat = TelegramUser(100, first_name="Sam"), TelegramChat(200)
            if paired:
                service.store.authorize_user(
                    telegram_user_id=user.user_id, telegram_chat_id=chat.chat_id,
                    display_name="Sam", installation_id="test",
                )
            for message in messages:
                number = next(numbers)
                await service.process_update(TelegramUpdate(
                    number, message=TelegramMessage(number, user, chat, **message)
                ))
                if between is not None:
                    await between()
            while service._background_tasks:
                await asyncio.gather(*list(service._background_tasks))
            await transport.close()

        telegram.said.clear()
        asyncio.run(deliver())
        return list(telegram.said)

    send.project = project
    return send


def _file(file_id="prices", name="prices.csv", size=17) -> dict:
    return {"document": TelegramFile(file_id, name, file_size=size)}


def _saved(project: Path) -> list[Path]:
    folder = project / ".shamsu" / "telegram" / "attachments"
    return [path for path in folder.rglob("*") if path.is_file()]


def test_a_file_arrives_whole_and_the_next_message_can_use_it(phone, model):
    said = phone(_file())

    [saved] = _saved(phone.project)
    assert saved.read_bytes() == CSV
    assert "prices.csv" in said[-1] and "What should SHAMSU do" in said[-1]
    assert not model.asked, "nothing to do yet"

    said = phone({"text": "what is in it?"})

    assert saved.relative_to(phone.project).as_posix() in model.asked[0]
    assert "tea,3" in said[-1], "the model could really read it"


def test_it_is_mentioned_once(phone, model):
    phone(_file())
    phone({"text": "what is in it?"})
    phone({"text": "thanks"})

    assert model.asked[-1].startswith("thanks") and ".shamsu/" not in model.asked[-1]


def test_a_caption_is_the_request(phone, model):
    said = phone({**_file(), "text": "summarise this"})

    assert len(model.asked) == 1 and model.asked[0].startswith("summarise this")
    assert "tea,3" in said[-1]


def test_several_files_are_all_listed(phone, model, telegram):
    telegram.files["more"] = b"x\n"
    phone(_file(), _file("more", "more.txt", 2))
    phone({"text": "compare them"})

    assert "prices.csv" in model.asked[0] and "more.txt" in model.asked[0]


def test_a_message_sent_right_after_waits_for_the_file(phone, model, telegram):
    telegram.hold.clear()

    async def let_the_message_overtake():
        await asyncio.sleep(0.3)

    threading.Timer(1.0, telegram.hold.set).start()
    phone(_file(), {"text": "clean this up"}, between=let_the_message_overtake)

    assert "prices.csv" in model.asked[0]


@pytest.mark.parametrize("announced", [MAX_UPLOAD_BYTES + 1, 0])
def test_a_file_over_the_limit_is_refused_and_not_kept(phone, telegram, announced):
    """Announced or not: a missing size must not switch the limit off."""
    telegram.files["prices"] = b"x" * (MAX_UPLOAD_BYTES + 5 * 65536)
    telegram.stall_after = MAX_UPLOAD_BYTES + 2 * 65536

    said = phone(_file(size=announced))

    assert "prices.csv is too large. The limit is 10 MB." in said[-1]
    assert not _saved(phone.project)
    assert not telegram.sent_all, "it waited for the rest of a file it cannot use"


def test_a_file_that_breaks_off_is_not_passed_on(phone, model, telegram):
    telegram.broken.add("prices")

    said = phone(_file(size=len(CSV) + 100))
    phone({"text": "what is in it?"})

    assert "could not download prices.csv" in said[-1]
    assert not _saved(phone.project)
    assert ".shamsu/" not in model.asked[0]


def test_a_file_telegram_no_longer_has_is_reported(phone, telegram):
    said = phone(_file("gone"))

    assert "could not download prices.csv" in said[-1]
    assert not any(TOKEN in text for text in said)


def test_a_stranger_cannot_store_anything(phone, telegram):
    phone(_file(), paired=False)

    assert telegram.sent_bytes == 0
    assert not _saved(phone.project)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("../../secret.env", "secret.env"),
        ("con.txt", "file_con.txt"),
        ("NUL", "file_NUL"),
        ("contract.txt", "contract.txt"),
        ("a" * 300 + ".csv", "a" * 156 + ".csv"),
        ("", "attachment"),
    ],
)
def test_names_are_safe_on_every_system(name, expected):
    assert sanitize_filename(name) == expected
