"""Browser sign-in for a DeepSeek account. The password stays in the browser."""

from __future__ import annotations

import base64
import hashlib
import json
import platform
import queue
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PLATFORM = "https://platform.deepseek.com"


class LoginError(Exception):
    pass


def sign_in(device_id: str = "") -> tuple[str, str]:
    """Open the DeepSeek sign-in page and return the account token plus device id."""
    identity = device_id or str(uuid.uuid4())
    verifier, challenge, state = _pkce()
    callback: queue.Queue[tuple[str, str]] = queue.Queue()
    reply: queue.Queue[tuple[int, str]] = queue.Queue()
    page_sent = threading.Event()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(state, callback, reply, page_sent))
    port = server.server_address[1]
    redirect_uri = f"http://127.0.0.1:{port}/oauth/callback"
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    authorize_id = ""
    got_callback = False
    try:
        started = _platform(
            "/auth-api/v0/dsh/auth_init",
            {
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": state,
                "redirect_uri": redirect_uri,
                "locale": "en_US",
                "login_source": "desktop",
            },
        )
        authorize_url = str(started.get("authorize_url") or "")
        authorize_id = str(started.get("authorize_id") or "")
        _require_platform_url(authorize_url, "/dsh/authorize")
        if not authorize_id:
            raise LoginError("DeepSeek did not start a sign-in.")
        print("Waiting for you to finish in the browser.")
        try:
            webbrowser.open(authorize_url)
        except Exception:
            print(authorize_url)
        wait = min(int(started.get("expires_in") or 600), 600)
        try:
            code, returned_state = callback.get(timeout=wait)
            got_callback = True
        except queue.Empty:
            _cancel(authorize_id, verifier)
            raise LoginError("Sign-in timed out. Run /login to try again.") from None
        if not code:
            raise LoginError("Sign-in was cancelled in the browser.")
        if returned_state != state:
            _answer(reply, 400, "This sign-in did not match the request from this PC.")
            raise LoginError("The browser returned a sign-in this PC did not start.")
        granted = _platform(
            "/auth-api/v0/dsh/auth_exchange",
            {
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": redirect_uri,
                "device_id": identity,
                "device_model": _device_model(),
                "os_version": platform.platform(),
            },
        )
        token = str(granted.get("token") or "")
        if not token or any(character.isspace() for character in token):
            _answer(reply, 400, "DeepSeek did not finish signing in.")
            raise LoginError("DeepSeek did not finish signing in.")
        _answer(reply, 200, "Signed in. Close this window and return to PC Console.")
        return token, identity
    except LoginError:
        _answer(reply, 400, "Sign-in did not finish. Return to PC Console and try again.")
        raise
    finally:
        if got_callback:
            page_sent.wait(timeout=5)
        server.shutdown()


def pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _pkce() -> tuple[str, str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    state = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    return verifier, pkce_challenge(verifier), state


def _device_model() -> str:
    machine = platform.machine().lower()
    arch = "x64" if machine in {"amd64", "x86_64"} else machine or "unknown"
    system = "win32" if sys.platform == "win32" else sys.platform
    return f"{system}-{arch}"


def _platform(path: str, payload: dict) -> dict:
    request = urllib.request.Request(
        PLATFORM + path,
        data=json.dumps(payload).encode("utf-8"),
        headers=_client_headers(),
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise LoginError(f"DeepSeek sign-in returned HTTP {exc.code}.") from None
    except urllib.error.URLError as exc:
        raise LoginError(f"Could not reach DeepSeek to sign in: {exc.reason}") from None
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        raise LoginError("DeepSeek returned a sign-in response this app could not read.") from None
    if not isinstance(body, dict) or body.get("code") != 0:
        raise LoginError("DeepSeek did not accept the sign-in.")
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    if data.get("biz_code") != 0:
        raise LoginError("DeepSeek did not accept the sign-in.")
    biz = data.get("biz_data")
    if not isinstance(biz, dict):
        raise LoginError("DeepSeek returned an unexpected sign-in response.")
    return biz


def _client_headers() -> dict[str, str]:
    if time.localtime().tm_isdst and time.daylight:
        offset = -time.altzone
    else:
        offset = -time.timezone
    return {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "x-client-platform": "desktop-win" if sys.platform == "win32" else "web",
        "x-client-version": "1.0.0",
        "x-client-locale": "en_US",
        "x-client-utc-offset": str(int(offset)),
        "x-client-bundle-id": "",
    }


def _require_platform_url(url: str, path: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != "platform.deepseek.com":
        raise LoginError("DeepSeek returned an unexpected sign-in page.")
    if parsed.path != path or parsed.username or parsed.password or parsed.fragment:
        raise LoginError("DeepSeek returned an unexpected sign-in page.")


def _cancel(authorize_id: str, verifier: str) -> None:
    try:
        _platform(
            "/auth-api/v0/dsh/auth_cancel",
            {"authorize_id": authorize_id, "code_verifier": verifier},
        )
    except LoginError:
        pass


def _answer(reply: queue.Queue[tuple[int, str]], status: int, page: str) -> None:
    try:
        reply.put_nowait((status, page))
    except queue.Full:
        pass


def _handler(expected_state: str, callback: queue.Queue, reply: queue.Queue, page_sent: threading.Event):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self._handle()

        def _handle(self):
            parsed = urlparse(self.path)
            if parsed.path != "/oauth/callback":
                self._page(404, "Not found.")
                return
            query = parse_qs(parsed.query)
            try:
                if query.get("error"):
                    callback.put(("", ""))
                    self._page(400, "Sign-in was cancelled.")
                    return
                code = (query.get("code") or [""])[0]
                state = (query.get("state") or [""])[0]
                if state != expected_state or not code:
                    callback.put(("", ""))
                    self._page(400, "This sign-in did not match the request from this PC.")
                    return
                callback.put((code, state))
                try:
                    status, page = reply.get(timeout=60)
                except queue.Empty:
                    status, page = 400, "Sign-in did not finish."
                self._page(status, page)
            finally:
                page_sent.set()

        def log_message(self, format, *args):
            return

        def _page(self, status: int, message: str) -> None:
            body = (
                "<!DOCTYPE html><html><body><p>"
                + message.replace("&", "&amp;").replace("<", "&lt;")
                + "</p></body></html>"
            ).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler
