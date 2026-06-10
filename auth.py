"""
Nudge Audio Processor — Authentication Module
=============================================
Implements OAuth2 for Native Apps (RFC 8252).

On first run (or after token expiry), opens the user's browser to the Nudge
Google login page.  The Spring backend detects the `?client=desktop` query
parameter and redirects back to http://localhost:9876/callback carrying the
JWT and userId in the query string.

A one-shot HTTP server on port 9876 catches that redirect, stores the
credentials to ~/.nudge/credentials.json, and shuts down.

On every subsequent run the credentials are loaded from disk.
If any API call returns HTTP 401, call `ensure_logged_in(force=True)` to
trigger a fresh login.

Public API
----------
    from auth import ensure_logged_in, get_credentials

    ensure_logged_in()          # call once at startup
    token, user_id = get_credentials()
"""

import http.server
import json
import logging
import pathlib
import threading
import webbrowser
from typing import Optional
from urllib.parse import parse_qs, urlparse

import config

logger = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────

LOGIN_URL = (
    f"{config.NUDGE_BACKEND_URL}"
    f"/oauth2/authorization/google?client=desktop"
)
CALLBACK_PATH = "/callback"


# ── One-shot callback server ──────────────────────────────────────────────────

class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    """Handles exactly one GET /callback?token=...&userId=... request."""

    def do_GET(self):
        parsed = urlparse(self.path)
        if not parsed.path.startswith(CALLBACK_PATH):
            self.send_response(404)
            self.end_headers()
            return
        
        self.server.done = True

        params = parse_qs(parsed.query)
        token   = params.get("token",  [None])[0]
        user_id = params.get("userId", [None])[0]

        if token and user_id:
            self.server.token   = token
            self.server.user_id = user_id
            body = (
                b"<html><body style='font-family:sans-serif;text-align:center;margin-top:80px'>"
                b"<h2>&#10003; Login successful!</h2>"
                b"<p>You can close this tab and return to Nudge.</p>"
                b"</body></html>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.server.token   = None
            self.server.user_id = None
            body = b"<html><body>Login failed - missing token or userId.</body></html>"
            self.send_response(400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)

    def log_message(self, *args):
        """Suppress noisy access logs; our own logger handles it."""
        pass


# ── Browser-based login flow ──────────────────────────────────────────────────

def _run_browser_login(timeout: int = 120) -> tuple[str, str]:
    """
    Open browser → Spring login → catch redirect on localhost.

    Returns (token, user_id) or raises RuntimeError on timeout / failure.
    """
    port = config.NUDGE_CALLBACK_PORT
    server = http.server.HTTPServer(("127.0.0.1", port), _CallbackHandler)
    server.token   = None
    server.user_id = None
    server.done    = False

    def serve_until_done():
        while not server.done:
            server.handle_request()

    # Start the server in a background thread
    t = threading.Thread(target=serve_until_done, daemon=True, name="AuthCallback")
    t.start()

    logger.info("[auth] Opening browser for Nudge login: %s", LOGIN_URL)
    webbrowser.open(LOGIN_URL)

    t.join(timeout=timeout)

    # Force thread to exit if timed out by sending a dummy request
    if not server.done:
        server.done = True
        try:
            import urllib.request
            urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1)
        except Exception:
            pass

    if not server.token or not server.user_id:
        raise RuntimeError(
            f"[auth] Login timed out after {timeout}s or the callback did not "
            "carry a token/userId.  Make sure the Spring backend is running and "
            f"accessible at {config.NUDGE_BACKEND_URL}."
        )

    logger.info("[auth] Login successful — userId=%s", server.user_id)
    return server.token, server.user_id


# ── Credentials persistence ───────────────────────────────────────────────────

def _save_credentials(token: str, user_id: str) -> None:
    """Persist JWT and userId to ~/.nudge/credentials.json."""
    path: pathlib.Path = config.NUDGE_CREDENTIALS_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"token": token, "userId": user_id}, indent=2),
        encoding="utf-8",
    )
    logger.info("[auth] Credentials saved to %s", path)


def _load_credentials() -> Optional[tuple[str, str]]:
    """
    Load credentials from disk.
    Returns (token, user_id) or None if the file does not exist.
    """
    path: pathlib.Path = config.NUDGE_CREDENTIALS_PATH
    if not path.exists():
        return None
    try:
        data    = json.loads(path.read_text(encoding="utf-8"))
        token   = data.get("token")
        user_id = data.get("userId")
        if token and user_id:
            logger.info("[auth] Loaded credentials from %s (userId=%s)", path, user_id)
            return token, user_id
    except Exception as e:
        logger.warning("[auth] Could not parse credentials file: %s", e)
    return None


# ── Module-level credential cache ────────────────────────────────────────────

_token:   Optional[str] = None
_user_id: Optional[str] = None


# ── Public API ────────────────────────────────────────────────────────────────

def ensure_logged_in(force: bool = False) -> None:
    """
    Ensure the app has valid credentials.

    If credentials exist on disk (and `force` is False), loads them silently.
    Otherwise opens the browser login flow.

    Call this once at startup from main.py:
        import auth
        auth.ensure_logged_in()

    Args:
        force: If True, ignores cached credentials and forces a fresh login
               (use when a backend call returns HTTP 401).
    """
    global _token, _user_id

    if not force:
        cached = _load_credentials()
        if cached:
            _token, _user_id = cached
            return

    logger.info("[auth] %s — starting browser login flow…",
                "Forced re-login" if force else "No credentials found")
    _token, _user_id = _run_browser_login()
    _save_credentials(_token, _user_id)


def get_credentials() -> tuple[Optional[str], Optional[str]]:
    """
    Return (token, user_id) loaded by ensure_logged_in().

    Returns (None, None) if ensure_logged_in() was never called or failed.
    """
    return _token, _user_id
