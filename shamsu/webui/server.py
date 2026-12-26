"""The portal's HTTP surface: stdlib only, loopback only.

Zero new dependencies, matching the precedent the Telegram integration set -
raw `httpx` over the Bot API, no library, and it worked out. The surface here
is a handful of GETs and one event stream; FastAPI would buy validation this
does not need and cost ~15 MB plus an ASGI server on a tool that advertises low
RAM.

Prompts, the queue and approvals all go through `shamsu.control`, so the
browser is a peer of the CLI and the phone rather than a spectator: a prompt
sent here runs if the thread is free and queues if it is not, and an approval
raised anywhere can be answered here. Watching was always free - `activity.jsonl`
is on disk - and the control store is what made the rest of it safe.
"""
from __future__ import annotations

import json
import os
import secrets
import socketserver
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from shamsu.runtime import workspaces as registry
from shamsu.runtime.hardware import model_memory
from shamsu.webui import api, changes, compare, files, notes, sse, terminal

HOST = "127.0.0.1"
DEFAULT_PORT = 8765
TOKEN_HEADER = "X-Shamsu-Token"
TOKEN_QUERY = "t"

#: Addresses that only this machine can reach.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

#: Set to "1" to demand the token even on a loopback bind.
TOKEN_ENV = "SHAMSU_WEB_TOKEN"


def is_loopback(host: str) -> bool:
    return (host or "").strip().lower() in LOOPBACK_HOSTS

STATIC_DIR = Path(__file__).parent / "static"

#: Bodies larger than this are refused before being read. A prompt is text.
MAX_BODY_BYTES = 256 * 1024
#: How long a refused request may take to finish sending what is thrown away.
REFUSED_BODY_SECONDS = 2.0


class _QuietHTTPServer(ThreadingHTTPServer):
    """A server that does not report a client hanging up as a crash.

    `socketserver` calls `handle_error` for anything raised out of a request
    thread, and the default implementation prints a full traceback to stderr -
    which on this project is the user's own terminal, mid-session.

    A browser closing a tab, refreshing, or navigating away kills the socket at
    whatever point the server happens to be at, and there are several: inside
    the SSE write loop, inside `_error` trying to report the first failure, and
    - the one that is unreachable from any handler - inside
    `http.server.handle_one_request`, reading the next request line off a
    keep-alive connection before `do_GET` is ever entered.
    """

    daemon_threads = True
    # A browser opens about six connections for one page. The default line of
    # five made Windows refuse the sixth whenever this process was busy, and a
    # page that lost its script came up with dead buttons.
    request_queue_size = 128

    def server_bind(self) -> None:
        """Skip `http.server`'s lookup of this computer's network name.

        Nothing here uses the name, and on CI's Macs the lookup held up every
        server by many seconds before it could answer.
        """
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address) -> None:  # noqa: D102
        if isinstance(sys.exc_info()[1], ConnectionError):
            # Guarding the handlers one at a time could never be complete: this
            # fires wherever the disconnect lands, including before any of our
            # code runs. Everything else still reports as loudly as before.
            return
        super().handle_error(request, client_address)


class WebPortal:
    """A loopback web view over the sessions and turn streams on this machine."""

    def __init__(
        self,
        workspace: Path | None = None,
        *,
        port: int = DEFAULT_PORT,
        runner: Any = None,
        host: str | None = None,
        token: str | None = None,
    ) -> None:
        # Optional on purpose. The portal is a view over EVERY workspace this
        # install has used, not a window onto one of them - binding it to the
        # directory it happened to be started in was the reason it showed a
        # single project and, if you started it somewhere fresh, nothing at all.
        self.workspace = Path(workspace).resolve() if workspace else None
        self.host = host or HOST
        self.requested_port = int(port)
        # 32 bytes, minted per start. The URL is the credential, so it must not
        # be guessable and must not outlive the process that printed it.
        self.token = token or os.environ.get("SHAMSU_WEB_AUTH_TOKEN") or secrets.token_urlsafe(32)
        self._download: dict[str, Any] = {"status": "idle", "model": "", "error": ""}
        self._download_lock = threading.Lock()
        self._server: _QuietHTTPServer | None = None
        self._thread: threading.Thread | None = None
        # The port actually bound, remembered across `stop()`. With `port=0`
        # the OS picks one, and reverting to the request afterwards would make
        # `base_url` report `:0` - a URL that was never real.
        self._bound_port = 0
        # Built lazily so importing or constructing the portal does not touch
        # the control database; a test that never sends a prompt should not
        # create files under the install home.
        self._runner = runner
        self._runner_lock = threading.Lock()
        self.terminal = terminal.Terminal()
        self.compare = compare.Compare()
        if self.workspace is not None:
            registry.remember_workspace(self.workspace)

    # -- lifecycle -------------------------------------------------------

    def start(self) -> str:
        if self._server is not None:
            return self.base_url
        handler = _build_handler(self)
        self._server = _QuietHTTPServer((self.host, self.requested_port), handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="shamsu-webui",
            daemon=True,
        )
        self._thread.start()
        self._bound_port = int(self._server.server_address[1])
        return self.base_url

    def stop(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=5)
        self.terminal.stop_all()
        self.compare.close()

    @property
    def port(self) -> int:
        if self._server is not None:
            return int(self._server.server_address[1])
        return self._bound_port or self.requested_port

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def requires_token(self) -> bool:
        """Whether a caller must present the token.

        False on a loopback bind, which is the only bind SHAMSU makes by
        default. The token was buying very little there and costing a great
        deal: the shell is served WITHOUT it - it has to be, because the
        browser has nowhere to put one before the page loads - while every
        `/api/*` call demands it. So the bare `http://127.0.0.1:8765/` that
        anyone would type or bookmark rendered a complete-looking application
        that then failed every single request with a 401, silently. A link that
        half-works is worse than one that refuses.

        What still guards a loopback portal: it is unreachable from anywhere
        else on the network, and `_origin_is_local` refuses a foreign Origin,
        which is the DNS-rebinding attack the token was never the answer to.
        What it does NOT guard: another program on this same machine can drive
        the agent. That is the trade, it is deliberate, and it is why the token
        comes straight back the moment the bind is not loopback - at that point
        anything on the LAN could write files and run commands here.

        `SHAMSU_WEB_TOKEN=1` demands it anyway.
        """
        if os.environ.get(TOKEN_ENV, "").strip() == "1":
            return True
        return not is_loopback(self.host)

    @property
    def url(self) -> str:
        """What to actually open. Just the address, unless a token is needed."""
        if not self.requires_token:
            return self.base_url
        return f"{self.base_url}/?{TOKEN_QUERY}={self.token}"

    # -- what the handler asks -------------------------------------------

    @property
    def runner(self) -> Any:
        with self._runner_lock:
            if self._runner is None:
                from shamsu.control.runner import QueuedRunner

                self._runner = QueuedRunner(surface="web")
            return self._runner

    def workspaces(self) -> list[Path]:
        """Every workspace this install has used, current one first if there is one."""
        known = registry.known_workspaces()
        if self.workspace is not None and self.workspace not in known:
            known.insert(0, self.workspace)
        return known

    def start_model_download(self, chosen: str = "") -> dict[str, Any]:
        """Download a model without blocking an HTTP request.

        The configured one, or one from Shamsu's own list. Not any name a page
        sends: that would be a way to fill the disk with anything.
        """
        from shamsu.runtime.models import is_allowed_model, model_for_role

        model = model_for_role("agent-chat")
        if chosen and chosen != model:
            if not is_allowed_model(chosen):
                raise ValueError("Shamsu does not know that model. Download it with Ollama, and it shows up here.")
            model = chosen
        with self._download_lock:
            if self._download["status"] == "downloading":
                if self._download["model"] != model:
                    raise ValueError(f"Wait until {self._download['model']} is downloaded.")
                return dict(self._download)
            self._download = {"status": "downloading", "model": model, "error": "", "percent": 0}

        def pull() -> None:
            import httpx
            from shamsu.llm.manager import OLLAMA_BASE_URL

            try:
                parts: dict[str, tuple[int, int]] = {}
                finished = False
                with httpx.Client(timeout=httpx.Timeout(10, read=600), trust_env=False) as client:
                    with client.stream("POST", f"{OLLAMA_BASE_URL}/api/pull", json={"name": model}) as response:
                        if response.status_code != 200:
                            raise RuntimeError(compare.error_text(response.read()) or f"Ollama answered {response.status_code}")
                        for line in response.iter_lines():
                            step = json.loads(line) if line.strip() else {}
                            if step.get("error"):
                                raise RuntimeError(str(step["error"]))
                            finished = step.get("status") == "success"
                            if step.get("total"):
                                parts[str(step.get("digest"))] = (int(step.get("completed") or 0), int(step["total"]))
                                done, total = (sum(column) for column in zip(*parts.values()))
                                # 99 until Ollama has checked what it downloaded.
                                self._download["percent"] = min(99, done * 100 // total)
                if not finished:
                    raise RuntimeError("The download stopped before it was complete. Try again to carry on.")
                status, error = "ready", ""
            except Exception as exc:
                status, error = "failed", str(exc)[:400]
            with self._download_lock:
                self._download.update(status=status, error=error)

        threading.Thread(target=pull, name="shamsu-model-download", daemon=True).start()
        return dict(self._download)


def _build_handler(portal: WebPortal):
    class Handler(BaseHTTPRequestHandler):
        server_version = "SHAMSU-webui"
        # The default logger writes every request to stderr, straight over the
        # REPL's live status line.
        def log_message(self, *_args) -> None:  # noqa: D102
            return

        # -- helpers -----------------------------------------------------

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            # No CORS headers at all, deliberately: nothing off this origin has
            # any business reading it.
            self.send_header("X-Content-Type-Options", "nosniff")
            # The Preview tab shows other people's pages. None may show this one.
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, payload: dict, status: int = 200) -> None:
            self._send(status, api.dumps(payload), "application/json; charset=utf-8")

        def _error(self, status: int, message: str) -> None:
            try:
                self._json({"error": message}, status=status)
            except ConnectionError:
                # The last line of defence. `do_GET` calls this from its own
                # `except`, so a failure here escapes the handler completely
                # and socketserver prints the traceback to the console. A
                # client that has already hung up cannot be told anything.
                return

        def _origin_is_local(self) -> bool:
            """DNS-rebinding defence.

            A browser on another origin can be made to resolve a name to
            127.0.0.1 and then talk to this server with the victim's network
            position. An absent Origin is fine - that is a direct fetch, not a
            page - but a foreign one never is.
            """
            authority = self.headers.get("Host", "")
            try:
                host = urlparse("//" + authority).hostname
            except ValueError:
                return False
            configured = {item.strip().lower() for item in os.environ.get(
                "SHAMSU_WEB_ALLOWED_HOSTS", "localhost,127.0.0.1,::1"
            ).split(",") if item.strip()}
            if portal.host not in {"0.0.0.0", "::"}:
                configured.add(portal.host.lower())
            if not host or host.lower() not in configured:
                return False
            origin = self.headers.get("Origin")
            if not origin:
                return True
            return origin in {f"http://{authority}", f"https://{authority}"}

        def _authorized(self, query: dict) -> bool:
            if not portal.requires_token:
                return True
            supplied = self.headers.get(TOKEN_HEADER) or ""
            if not supplied:
                supplied = (query.get(TOKEN_QUERY) or [""])[0]
            return secrets.compare_digest(supplied, portal.token)

        # -- routing -----------------------------------------------------

        def do_GET(self) -> None:  # noqa: N802 - stdlib's spelling
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            query = parse_qs(parsed.query)

            if not self._origin_is_local():
                self._error(403, "cross-origin requests are refused")
                return
            # The shell itself carries no data and must load before the browser
            # has anywhere to put a token.
            if path in ("/", "/index.html"):
                self._serve_static("app.html", "text/html; charset=utf-8")
                return
            if path in ("/app.css", "/app.js", "/panel.js", "/views.js", "/tokens.css", "/theme.js"):
                self._serve_static(
                    path.lstrip("/"),
                    "text/css; charset=utf-8"
                    if path.endswith(".css")
                    else "text/javascript; charset=utf-8",
                )
                return
            if path == "/healthz":
                self._json({"ok": True, "service": "shamsu"})
                return
            if not path.startswith("/api/"):
                self._error(404, "not found")
                return
            if not self._authorized(query):
                self._error(401, "a valid token is required")
                return
            try:
                self._route_api(path, query)
            except api.NotFound as exc:
                self._error(404, str(exc))
            except ValueError as exc:
                self._error(400, str(exc))
            except ConnectionError:
                # The browser navigated away mid-stream. Not an error, and
                # there is nothing left to send a status code TO.
                return
            except Exception as exc:  # noqa: BLE001 - never take the portal down
                self._error(500, f"{type(exc).__name__}: {exc}")

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            query = parse_qs(parsed.query)
            if not self._origin_is_local():
                self._refuse_post(403, "cross-origin requests are refused")
                return
            if not path.startswith("/api/"):
                self._refuse_post(404, "not found")
                return
            if not self._authorized(query):
                self._refuse_post(401, "a valid token is required")
                return
            body = self._read_body()
            if body is None:
                return
            try:
                self._route_post(path, body)
            except api.NotFound as exc:
                self._error(404, str(exc))
            except ValueError as exc:
                self._error(400, str(exc))
            except ConnectionError:
                # Same as do_GET: a client that hung up gets no status code.
                return
            except Exception as exc:  # noqa: BLE001 - never take the portal down
                self._error(500, f"{type(exc).__name__}: {exc}")

        def _refuse_post(self, status: int, message: str) -> None:
            """Answer, after taking the body off the wire.

            Closing a socket with unread data resets it on Windows, and the page
            then saw a dropped connection instead of "a valid token is required".
            """
            try:
                length = int(self.headers.get("Content-Length") or 0)
                self.connection.settimeout(REFUSED_BODY_SECONDS)
                self.rfile.read(max(0, min(length, MAX_BODY_BYTES)))
            except (ValueError, OSError):
                pass
            self._error(status, message)

        def _read_body(self) -> dict | None:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self._error(400, "bad Content-Length")
                return None
            if length < 0 or length > MAX_BODY_BYTES:
                self._error(413, "body too large")
                return None
            raw = self.rfile.read(length) if length else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8") or "{}")
            except (ValueError, UnicodeDecodeError):
                self._error(400, "body must be JSON")
                return None
            if not isinstance(payload, dict):
                self._error(400, "body must be a JSON object")
                return None
            return payload

        def _route_post(self, path: str, body: dict) -> None:
            parts = [part for part in path.split("/") if part][1:]

            # Approvals are addressed by id alone, deliberately: you answer the
            # question you were shown, and the surface showing it need not know
            # which project raised it.
            if len(parts) == 2 and parts[0] == "approvals":
                decision = str(body.get("decision") or "").strip().lower()
                if decision not in ("allow", "deny"):
                    raise ValueError("decision must be allow or deny")
                resolved = portal.runner.broker.resolve(
                    parts[1], decision == "allow", "web"
                )
                self._json({"resolved": resolved, "decision": decision})
                return

            if parts == ["settings"]:
                self._json(_apply_settings(body))
                return

            if parts == ["runtime", "model"]:
                self._json(portal.start_model_download(str(body.get("model") or "")), status=202)
                return

            if parts == ["compare"]:
                models = body.get("models")
                if not isinstance(models, list) or not all(isinstance(name, str) for name in models):
                    raise ValueError("models must be a list of names")
                self._json(portal.compare.start(portal.runner.store, str(body.get("question") or ""), models), status=202)
                return
            if parts == ["compare", "pick"]:
                self._json(portal.compare.pick(str(body.get("choice") or "")))
                return
            if parts == ["compare", "stop"]:
                portal.compare.stop()
                self._json(portal.compare.view())
                return

            if parts == ["telegram"]:
                self._json(_configure_telegram(body))
                return

            if parts and parts[0] == "telegram":
                status, payload = _telegram_action(portal, parts[1:], body)
                self._json(payload, status=status)
                return

            if parts == ["locks", "clear-stale"]:
                removed = portal.runner.store.clear_stale_leases()
                payload = api.locks_payload(portal.runner.store)
                payload["released"] = removed
                self._json(payload)
                return

            if parts == ["ollama", "unload"]:
                self._json({"unloaded": api.unload_our_models()})
                return

            # Add a workspace by path. The only route that takes a path from a
            # caller, and it is checked rather than trusted - see api.add_workspace.
            if parts == ["workspaces"]:
                try:
                    summary = api.add_workspace(
                        str(body.get("path") or ""), create=body.get("create") is True,
                    )
                except api.BadPath as exc:
                    raise ValueError(str(exc)) from exc
                self._json({"workspace": summary}, status=201)
                return

            # New thread in an existing workspace.
            if len(parts) == 3 and parts[0] == "workspaces" and parts[2] == "sessions":
                workspace = api.workspace_for_id(parts[1], portal.workspaces())
                session = api.create_session(workspace, str(body.get("title") or ""))
                self._json({"session": session}, status=201)
                return

            if len(parts) >= 3 and parts[0] == "workspaces" and parts[2] != "sessions":
                workspace = api.workspace_for_id(parts[1], portal.workspaces())
                payload = _panel_action(portal, workspace, parts[2:], body)
                if payload is not None:
                    self._json(payload)
                    return

            if len(parts) == 5 and parts[0] == "workspaces" and parts[2] == "sessions":
                workspace = api.workspace_for_id(parts[1], portal.workspaces())
                session_id, leaf = parts[3], parts[4]
                if not _looks_like_id(session_id):
                    raise ValueError("malformed session id")
                if leaf == "prompt":
                    text = str(body.get("text") or "")
                    # The session must EXIST before work is queued against it.
                    #
                    # `_looks_like_id` only rejects path-shaped strings, so
                    # `None` and `undefined` - the two things a JavaScript bug
                    # produces - sailed through, and the prompt came back
                    # `202 accepted` with a queue id. It then ran against a
                    # thread nobody could open: no answer, no error, no trace.
                    # A prompt that cannot be delivered has to say so at the
                    # moment it is refused.
                    if not api.session_exists(workspace, session_id):
                        self._error(404, f"unknown session: {session_id}")
                        return
                    outcome = portal.runner.submit(workspace, session_id, text)
                    if not outcome.accepted:
                        raise ValueError(outcome.reason or "prompt refused")
                    self._json(
                        {
                            "accepted": True,
                            "queued": outcome.queued,
                            "queue_id": outcome.queue_id,
                            "reason": outcome.reason,
                        },
                        status=202,
                    )
                    return
                if leaf == "stop":
                    self._json({"stopped": portal.runner.cancel(workspace, session_id)})
                    return
                if leaf == "cancel":
                    queue_id = int(body.get("queue_id") or 0)
                    cancelled = portal.runner.store.cancel_queued(queue_id)
                    self._json({"cancelled": cancelled})
                    return
            self._error(404, "not found")

        def _route_api(self, path: str, query: dict) -> None:
            parts = [part for part in path.split("/") if part][1:]  # drop "api"
            if parts == ["health"]:
                self._json(api.health_payload(portal.workspace))
                return
            if parts == ["runtime"]:
                self._json(api.runtime_payload(portal))
                return
            if parts == ["approvals"]:
                self._json(api.approvals_payload(portal.runner.store))
                return
            if parts == ["settings"]:
                self._json(api.settings_payload())
                return
            if parts == ["commands"]:
                self._json(api.commands_payload())
                return
            # Deliberately separate routes: each costs a round trip to Ollama or
            # the control DB, and the settings drawer must open without waiting
            # on either.
            if parts == ["models"]:
                self._json(api.models_payload(portal.workspace))
                return
            if parts == ["graphics"]:
                self._json({"computer": model_memory()})
                return
            if parts == ["compare"]:
                self._json(portal.compare.view())
                return
            if parts == ["locks"]:
                self._json(api.locks_payload(portal.runner.store))
                return
            if parts == ["telegram"]:
                self._json(api.telegram_payload(_bot_workspace(portal)))
                return
            if parts == ["telegram", "pairings"]:
                self._json(api.pairings_payload(_bot_workspace(portal)))
                return
            if parts == ["workspaces"]:
                self._json(api.workspaces_payload(portal.workspaces()))
                return
            if len(parts) == 3 and parts[0] == "workspaces" and parts[2] == "sessions":
                workspace = api.workspace_for_id(parts[1], portal.workspaces())
                self._json(api.sessions_payload(workspace))
                return
            if len(parts) >= 3 and parts[0] == "workspaces" and parts[2] != "sessions":
                workspace = api.workspace_for_id(parts[1], portal.workspaces())
                payload = _panel_view(portal, workspace, parts[2:], query)
                if payload is not None:
                    self._json(payload)
                    return
            # A session is addressed THROUGH its workspace. The first version
            # resolved every session against the portal's own workspace, so
            # opening a thread in any other project looked up an id that was
            # not there - the portal listed workspaces it could not then read.
            if len(parts) == 5 and parts[0] == "workspaces" and parts[2] == "sessions":
                workspace = api.workspace_for_id(parts[1], portal.workspaces())
                session_id, leaf = parts[3], parts[4]
                if not _looks_like_id(session_id):
                    self._error(400, "malformed session id")
                    return
                if leaf == "messages":
                    after = _int_arg(query, "after", 0)
                    self._json(api.session_messages(workspace, session_id, after))
                    return
                if leaf == "activity":
                    self._json(
                        api.session_activity(
                            workspace,
                            session_id,
                            since_seq=_int_arg(query, "since", -1),
                            turn_id=(query.get("turn") or [""])[0],
                        )
                    )
                    return
                if leaf == "stream":
                    self._stream(workspace, session_id)
                    return
                if leaf == "queue":
                    self._json(
                        api.queue_payload(portal.runner.store, workspace, session_id)
                    )
                    return
            self._error(404, "not found")

        # -- SSE ---------------------------------------------------------

        def _stream(self, workspace: Path, session_id: str) -> None:
            path = api.activity_file(workspace, session_id)
            since = _last_event_id(self.headers.get("Last-Event-ID"))
            query = parse_qs(urlparse(self.path).query)
            if since < 0 and "after" in query:
                since = max(0, _int_arg(query, "after", 0))
            if since < 0:
                # A FIRST connection, not a reconnect. `Last-Event-ID` is how a
                # browser says "I have everything up to here"; its absence used
                # to mean `since_seq=-1`, which `tail_events` reads as "send
                # every record from the beginning of the log".
                #
                # But the page has already fetched the conversation from
                # `/api/.../messages` before it opens this stream, so replaying
                # the history appended the whole thread a SECOND time - and in
                # its raw form, tool rows and activity lines included. Live
                # 2026-08-23 that rendered the prompt twice, then every
                # `write_file` / `read_file` / "context is filling" line
                # underneath the finished chat.
                #
                # A new subscriber starts at the beginning of whatever turn is
                # still running - see `sse.resume_line`. A reconnect resumes
                # exactly where it left off, which is what the header is for.
                since = sse.resume_line(path)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            try:
                for chunk in sse.tail_events(
                    path,
                    since_line=since,
                    should_stop=lambda: portal._server is None,
                ):
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (ConnectionError, ValueError):
                # A reader that goes away is the NORMAL end of an SSE stream -
                # closing the tab, navigating, refreshing. `ConnectionError`
                # rather than the two subclasses that were named: Windows
                # raises ConnectionAbortedError (WinError 10053) for the same
                # event, which was not in the tuple, so on Windows a browser
                # refresh escaped this handler, reached `do_GET`, and tried to
                # send a 500 down the socket that had just died - raising a
                # SECOND time, out of the handler entirely, and printing a
                # two-page traceback into the user's terminal.
                return

        # -- static ------------------------------------------------------

        def _serve_static(self, name: str, content_type: str) -> None:
            path = STATIC_DIR / name
            if not path.exists():
                self._error(404, "not found")
                return
            self._send(200, path.read_bytes(), content_type)

    return Handler


def _panel_view(portal: WebPortal, workspace: Path, parts: list[str], query: dict) -> dict | None:
    """What the page shows about one project, apart from its chats."""

    def asked(name: str) -> str:
        return (query.get(name) or [""])[0]

    if parts == ["changes"]:
        return changes.changes_payload(workspace)
    if parts == ["files"]:
        return files.list_folder(workspace, asked("path"))
    if parts == ["file"]:
        return files.read_file(workspace, asked("path"))
    if parts == ["files", "find"]:
        return files.find_files(workspace, asked("q"))
    if parts == ["next"]:
        return api.next_payload(portal.runner.store, workspace)
    if parts == ["memory"]:
        return notes.notes_payload(workspace)
    if parts == ["terminal"]:
        return portal.terminal.listing(workspace)
    if parts == ["preview"]:
        return terminal.preview_payload(portal.terminal, workspace)
    if parts == ["preview", "check"]:
        return terminal.check_page(asked("url"))
    return None


def _panel_action(portal: WebPortal, workspace: Path, parts: list[str], body: dict) -> dict | None:
    if parts == ["terminal"]:
        return portal.terminal.run(
            workspace, str(body.get("command") or ""), str(body.get("folder") or "")
        )
    if parts == ["terminal", "stop"]:
        return {"stopped": portal.terminal.stop(workspace, str(body.get("id") or ""))}
    if parts == ["memory"]:
        return notes.add_note(
            workspace, str(body.get("text") or ""), str(body.get("title") or ""), str(body.get("type") or "convention"),
        )
    if parts == ["memory", "forget"]:
        return notes.forget_note(workspace, str(body.get("id") or ""))
    if parts not in (["changes", "undo"], ["changes", "redo"], ["changes", "keep"], ["changes", "commit"]):
        return None
    # Taking files away from under a running turn would make it work from what
    # it no longer has.
    here = api.workspace_id(workspace)
    if any(item["workspace_id"] == here for item in api.approvals_payload(portal.runner.store)["running"]):
        raise ValueError("Shamsu is working in this project. Wait until it is done, or stop it first.")
    if parts[1] == "undo":
        return changes.undo(workspace, str(body.get("path") or ""))
    if parts[1] == "redo":
        changes.rollback.redo(workspace, str(body.get("id") or ""))
    elif parts[1] == "keep":
        changes.keep_all(workspace)
    else:
        paths = body.get("paths")
        if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
            raise ValueError("paths must be a list of file names")
        return changes.commit(workspace, str(body.get("message") or ""), paths)
    return {"done": True}


def _apply_settings(body: dict) -> dict:
    """Change an install-wide preference. Validated here, not in the browser.

    A window below 4096 cannot hold the system prompt and a tool schema, so it
    would not produce a smaller model - it would produce one that fails on its
    first call.
    """
    from shamsu.runtime.settings import update_settings

    from shamsu.runtime.settings import VERBOSITY_LEVELS

    changes: dict = {}
    if "chat_max_ctx" in body:
        raw = body.get("chat_max_ctx")
        if raw in (None, "", "default"):
            changes["chat_max_ctx"] = None
        else:
            try:
                window = int(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError("chat_max_ctx must be a number") from exc
            if window < 4096:
                raise ValueError("chat_max_ctx must be at least 4096")
            changes["chat_max_ctx"] = window
    if "model" in body:
        raw = body.get("model")
        if raw in (None, "", "default"):
            changes["model"] = None
        else:
            name = str(raw).strip()
            # A model name is passed straight to Ollama, so it is checked for
            # shape, not for membership: refusing anything outside the cookbook
            # would block every model the user has actually pulled.
            if not name or any(character.isspace() for character in name):
                raise ValueError("model must be a single Ollama model name")
            changes["model"] = name
    if "verbosity" in body:
        level = str(body.get("verbosity") or "").strip().lower()
        if level not in VERBOSITY_LEVELS:
            raise ValueError(f"verbosity must be one of: {', '.join(VERBOSITY_LEVELS)}")
        changes["verbosity"] = level
    if not changes:
        raise ValueError("nothing to change")
    update_settings(**changes)
    return api.settings_payload()


def _bot_workspace(portal: Any) -> Path:
    """Which project the Telegram bot drives.

    Saved choice first, then the portal's own workspace, then the most recently
    active one. The portal is a view over every workspace and often has none of
    its own, so "wherever the server was started" is the weakest answer here,
    not the default.
    """
    from shamsu.runtime.settings import telegram_workspace

    chosen = telegram_workspace()
    if chosen is not None:
        return chosen.resolve()
    if portal.workspace is not None:
        return portal.workspace
    known = portal.workspaces()
    return known[0] if known else Path.cwd()


def _telegram_action(portal: Any, parts: list[str], body: dict) -> tuple[int, dict]:
    """Run the bot, probe it, or fix the one setting that silently breaks it."""
    from shamsu.integrations.telegram import diagnostics
    from shamsu.integrations.telegram.local import bridge_manager
    from shamsu.integrations.telegram.service import HELD_ELSEWHERE, load_telegram_bot_token

    workspace = _bot_workspace(portal)
    manager = bridge_manager()

    if parts == ["start"]:
        started = manager.start(workspace)
        payload = api.telegram_payload(workspace)
        payload["outcome"] = started.outcome
        payload["detail"] = started.detail
        if started.outcome == HELD_ELSEWHERE:
            # 409 is the honest code, and it is also the code Telegram itself
            # returns for the same situation.
            payload["error"] = (
                f"Another SHAMSU process (pid {started.holder_pid}) is already polling this bot."
            )
            return 409, payload
        return 200, payload

    if parts == ["stop"]:
        manager.stop()
        return 200, api.telegram_payload(workspace)

    if parts == ["bind"]:
        target = api.workspace_for_id(str(body.get("workspace_id") or ""), portal.workspaces())
        started = manager.rebind(target)
        payload = api.telegram_payload(target)
        payload["outcome"] = started.outcome
        payload["detail"] = started.detail
        return 200, payload

    if parts == ["test"]:
        token, _ = load_telegram_bot_token(workspace)
        return 200, {"probe": diagnostics.probe(token).to_dict()}

    if parts == ["webhook", "delete"]:
        token, _ = load_telegram_bot_token(workspace)
        ok, message = diagnostics.delete_webhook(token)
        return (200 if ok else 400), {
            "ok": ok,
            "message": message,
            "probe": diagnostics.probe(token).to_dict() if ok else {},
        }

    if parts == ["pairings"]:
        service = manager.service_for(workspace)
        code = service.pairing.create_code()
        # Shown once, in a loopback page, exactly as `/remote_control` already
        # prints it in a terminal. It is stored only as a hash and is single-use.
        return 201, {
            "pairing": {"code": code.code, "expires_at": code.expires_at},
        }

    if len(parts) == 3 and parts[0] == "pairings" and parts[2] == "unpair":
        try:
            user_id = int(parts[1])
        except ValueError as exc:
            raise ValueError("malformed telegram user id") from exc
        from shamsu.integrations.telegram.storage import TelegramStateStore

        TelegramStateStore(workspace).disconnect_user(user_id)
        return 200, api.pairings_payload(workspace)

    raise api.NotFound("not found")


def _configure_telegram(body: dict) -> dict:
    """Save a bot token, install-wide. Never echoed back, at any length."""
    from shamsu.integrations.telegram.service import configure_telegram_bot_token

    token = str(body.get("token") or "").strip()
    if not token:
        raise ValueError("give a bot token")
    try:
        configure_telegram_bot_token(Path.cwd(), token)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    return {"telegram": api.telegram_status()}


def _looks_like_id(value: str) -> bool:
    """Session ids are generated, so anything path-shaped is not one.

    Belt and braces: `SessionManager.resolve` would refuse an unknown id
    anyway, but rejecting the shape means a traversal attempt never reaches
    code that touches the filesystem at all.
    """
    return bool(value) and "/" not in value and "\\" not in value and ".." not in value


def _int_arg(query: dict, name: str, default: int) -> int:
    raw = (query.get(name) or [""])[0]
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _last_event_id(raw: str | None) -> int:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return -1
