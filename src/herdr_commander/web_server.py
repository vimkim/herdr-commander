"""Read-only HTTP server for the `hcmd auto` status website."""

from __future__ import annotations

import argparse
import errno
import json
import os
import re
import signal
import sqlite3
import sys
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path

from .auto_store import AutoStore
from .models import CliError
from .web_auth import (
    AUTH_COOKIE_NAME,
    ensure_web_token,
    is_request_authorized,
    load_web_token,
    resolve_web_token_path,
    sign_auth_cookie,
    verify_token,
)
from .web_openapi import build_openapi_spec
from .web_snapshot import (
    default_web_paths,
    load_web_audit,
    load_web_commands,
    load_web_decisions,
    load_web_events,
    load_web_spaces,
    load_web_status,
)

_DECISION_ACT_RE = re.compile(r"^/api/decisions/(\d+)/act$")
_COMMAND_CANCEL_RE = re.compile(r"^/api/commands/(\d+)/cancel$")
_MAX_POST_BYTES = 65536

# Archify explainers start in 'auto' (system) theme. Serve them in light theme by default.
ARCHIFY_THEME_DEFAULT = "let theme = 'auto';"
ARCHIFY_THEME_LIGHT = "let theme = 'light';"


def light_by_default(page: str) -> str:
    """Force an Archify explainer page to initialize in light theme."""
    return page.replace(ARCHIFY_THEME_DEFAULT, ARCHIFY_THEME_LIGHT, 1)


def _default_architecture_path() -> Path:
    cwd_candidate = Path("docs/architecture.html")
    if cwd_candidate.is_file():
        return cwd_candidate.resolve()
    repo_candidate = Path(__file__).resolve().parents[2] / "docs" / "architecture.html"
    if repo_candidate.is_file():
        return repo_candidate
    return cwd_candidate.resolve()


def _load_asset(name: str) -> str:
    return resources.files("herdr_commander.web_assets").joinpath(name).read_text(encoding="utf-8")


def _parse_int_param(query: dict[str, str], name: str, default: int, *, maximum: int = 500) -> int:
    raw = query.get(name)
    if raw is None or raw == "":
        return default
    try:
        val = int(raw)
    except ValueError as exc:
        raise ValueError(f"invalid integer for {name!r}: {raw!r}") from exc
    if val < 1:
        return 1
    return min(val, maximum)


def _parse_enum_param(
    query: dict[str, str],
    name: str,
    default: str,
    allowed: tuple[str, ...],
) -> str:
    raw = query.get(name)
    if raw is None or raw == "":
        return default
    if raw not in allowed:
        raise ValueError(f"invalid {name!r}: {raw!r}")
    return raw


def make_handler(
    *,
    db_path: Path,
    lock_path: Path | None,
    architecture_path: Path | None,
    index_html: str,
    api_docs_html: str,
    token_path: Path | None = None,
):
    """Build an HTTP request handler serving the `hcmd auto` status UI and API."""
    resolved_token_path = token_path or resolve_web_token_path()

    class Handler(BaseHTTPRequestHandler):
        server_version = "hcmd-web"

        def do_GET(self) -> None:  # noqa: N802
            path, query = self._split()
            try:
                if path == "/":
                    self._send(HTTPStatus.OK, "text/html; charset=utf-8", index_html)
                elif path == "/healthz":
                    self._send(HTTPStatus.OK, "text/plain; charset=utf-8", "ok\n")
                elif path == "/api/status":
                    scope = _parse_enum_param(query, "scope", "live", ("live", "all"))
                    dec_status = _parse_enum_param(
                        query, "decision_status", "open", ("open", "resolved", "all")
                    )
                    dec_scope = _parse_enum_param(query, "decision_scope", "live", ("live", "all"))
                    audit_limit = _parse_int_param(query, "audit_limit", 40)
                    events_limit = _parse_int_param(query, "events_limit", 40)
                    payload = load_web_status(
                        db_path,
                        lock_path,
                        spaces_scope=scope,
                        decision_status=dec_status,
                        decision_scope=dec_scope,
                        audit_limit=audit_limit,
                        events_limit=events_limit,
                    )
                    self._send_json(payload)
                elif path == "/api/decisions":
                    status = _parse_enum_param(query, "status", "open", ("open", "resolved", "all"))
                    category = _parse_enum_param(
                        query,
                        "category",
                        "all",
                        ("all", "blocked", "approval", "decision", "escalation"),
                    )
                    scope = _parse_enum_param(query, "scope", "live", ("live", "all"))
                    workspace = query.get("workspace") or None
                    limit = _parse_int_param(query, "limit", 100)
                    self._send_json(
                        load_web_decisions(
                            db_path,
                            status=status,
                            category=category,
                            workspace_id=workspace,
                            scope=scope,
                            limit=limit,
                        )
                    )
                elif path == "/api/spaces":
                    scope = _parse_enum_param(query, "scope", "live", ("live", "all"))
                    self._send_json(load_web_spaces(db_path, scope=scope))
                elif path == "/api/audit":
                    workspace = query.get("workspace") or None
                    action = query.get("action") or None
                    limit = _parse_int_param(query, "limit", 50)
                    self._send_json(
                        load_web_audit(
                            db_path,
                            workspace_id=workspace,
                            action=action,
                            limit=limit,
                        )
                    )
                elif path == "/api/events":
                    workspace = query.get("workspace") or None
                    limit = _parse_int_param(query, "limit", 50)
                    self._send_json(load_web_events(db_path, workspace_id=workspace, limit=limit))
                elif path == "/api/commands":
                    status = _parse_enum_param(
                        query,
                        "status",
                        "all",
                        ("all", "pending", "dispatched", "failed", "cancelled"),
                    )
                    limit = _parse_int_param(query, "limit", 50)
                    self._send_json(load_web_commands(db_path, status=status, limit=limit))
                elif path == "/api/auth/status":
                    expected = load_web_token(resolved_token_path)
                    self._send_json(
                        {
                            "authenticated": is_request_authorized(self.headers, expected),
                            "token_configured": expected is not None,
                        }
                    )
                elif path == "/openapi.json":
                    host_hdr = self.headers.get("Host")
                    raw_proto = (
                        (self.headers.get("X-Forwarded-Proto") or "")
                        .split(",", 1)[0]
                        .strip()
                        .lower()
                    )
                    scheme = "https" if raw_proto == "https" else "http"
                    server_url = f"{scheme}://{host_hdr}" if host_hdr else None
                    self._send_json(build_openapi_spec(server_url=server_url))
                elif path in ("/api-docs", "/api-docs.html"):
                    self._send(HTTPStatus.OK, "text/html; charset=utf-8", api_docs_html)
                elif (
                    path == "/architecture"
                    and architecture_path is not None
                    and architecture_path.is_file()
                ):
                    page = light_by_default(architecture_path.read_text(encoding="utf-8"))
                    self._send(HTTPStatus.OK, "text/html; charset=utf-8", page)
                else:
                    self._send(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", "not found\n")
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            except (sqlite3.Error, OSError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_HEAD(self) -> None:  # noqa: N802
            path, _query = self._split()
            if path in (
                "/",
                "/healthz",
                "/api/status",
                "/api/decisions",
                "/api/spaces",
                "/api/audit",
                "/api/events",
                "/api/commands",
                "/api/auth/status",
                "/openapi.json",
                "/api-docs",
                "/api-docs.html",
            ) or (
                path == "/architecture"
                and architecture_path is not None
                and architecture_path.is_file()
            ):
                self.send_response(HTTPStatus.OK)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
            else:
                self.send_response(HTTPStatus.NOT_FOUND)
                self.end_headers()

        def _method_not_allowed(self) -> None:
            body = b"method not allowed\n"
            self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
            self.send_header("Allow", "GET, HEAD")
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, object]:
            raw_len = self.headers.get("Content-Length") or "0"
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise ValueError("invalid Content-Length") from exc
            if length < 0 or length > _MAX_POST_BYTES:
                raise ValueError("request body too large")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError("invalid JSON body") from exc
            if not isinstance(parsed, dict):
                raise ValueError("JSON body must be an object")
            return parsed

        def _require_auth(self) -> bool:
            expected = load_web_token(resolved_token_path)
            if expected is None:
                self._send_json(
                    {"error": "write token not configured"},
                    status=HTTPStatus.SERVICE_UNAVAILABLE,
                )
                return False
            if not is_request_authorized(self.headers, expected):
                self._send_json(
                    {"error": "authentication required"},
                    status=HTTPStatus.UNAUTHORIZED,
                )
                return False
            return True

        def do_POST(self) -> None:  # noqa: N802
            path, _query = self._split()
            if path == "/api/auth/login":
                try:
                    body = self._read_json_body()
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return
                expected = load_web_token(resolved_token_path)
                if expected is None:
                    self._send_json(
                        {"error": "write token not configured"},
                        status=HTTPStatus.SERVICE_UNAVAILABLE,
                    )
                    return
                token_raw = body.get("token")
                candidate = str(token_raw) if isinstance(token_raw, str) else None
                if not verify_token(candidate, expected):
                    self._send_json({"error": "invalid token"}, status=HTTPStatus.UNAUTHORIZED)
                    return
                sig = sign_auth_cookie(expected)
                cookie = (
                    f"{AUTH_COOKIE_NAME}={sig}; HttpOnly; SameSite=Strict; Path=/; Max-Age=2592000"
                )
                self._send_json(
                    {"ok": True, "authenticated": True},
                    extra_headers={"Set-Cookie": cookie},
                )
                return

            if path == "/api/auth/logout":
                cookie = f"{AUTH_COOKIE_NAME}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
                self._send_json(
                    {"ok": True, "authenticated": False},
                    extra_headers={"Set-Cookie": cookie},
                )
                return

            act_match = _DECISION_ACT_RE.match(path)
            if act_match:
                if not self._require_auth():
                    return
                dec_id = int(act_match.group(1))
                try:
                    body = self._read_json_body()
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return
                action = body.get("action")
                message = body.get("message")
                if not isinstance(action, str):
                    self._send_json(
                        {"error": "'action' must be a string"},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return
                if message is not None and not isinstance(message, str):
                    self._send_json(
                        {"error": "'message' must be a string"},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return

                if action in ("accept_recommended", "custom_reply") and db_path.is_file():
                    snap = load_web_decisions(db_path, status="all", scope="all", limit=500)
                    match_dec = next(
                        (d for d in snap["decisions"] if int(d["id"]) == dec_id),
                        None,
                    )
                    if match_dec is not None and match_dec["status"] == "open":
                        if not match_dec["live"]:
                            self._send_json(
                                {"error": "target Space is offline; use resolve_only"},
                                status=HTTPStatus.CONFLICT,
                            )
                            return
                        if match_dec["label_mismatch"]:
                            self._send_json(
                                {
                                    "error": (
                                        "Space label changed since decision was recorded; "
                                        "use resolve_only"
                                    )
                                },
                                status=HTTPStatus.CONFLICT,
                            )
                            return

                try:
                    store = AutoStore(db_path)
                    store.ensure_schema()
                    cmd = store.enqueue_operator_command(
                        decision_id=dec_id,
                        action=action,
                        message=message,
                        source="web",
                    )
                except CliError as exc:
                    status_code = HTTPStatus.BAD_REQUEST
                    if exc.code == "DECISION_NOT_FOUND":
                        status_code = HTTPStatus.NOT_FOUND
                    elif exc.code in ("DECISION_NOT_OPEN", "COMMAND_ALREADY_PENDING"):
                        status_code = HTTPStatus.CONFLICT
                    self._send_json(
                        {"error": exc.message, "code": exc.code},
                        status=status_code,
                    )
                    return
                except (sqlite3.Error, OSError) as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                    return
                self._send_json({"ok": True, "command": cmd}, status=HTTPStatus.ACCEPTED)
                return

            cancel_match = _COMMAND_CANCEL_RE.match(path)
            if cancel_match:
                if not self._require_auth():
                    return
                cmd_id = int(cancel_match.group(1))
                try:
                    store = AutoStore(db_path)
                    store.ensure_schema()
                    cmd = store.cancel_operator_command(cmd_id)
                except CliError as exc:
                    status_code = (
                        HTTPStatus.NOT_FOUND
                        if exc.code == "COMMAND_NOT_FOUND"
                        else HTTPStatus.CONFLICT
                    )
                    self._send_json({"error": exc.message, "code": exc.code}, status=status_code)
                    return
                except (sqlite3.Error, OSError) as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                    return
                self._send_json({"ok": True, "command": cmd})
                return

            if path.startswith("/api/"):
                self._send(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", "not found\n")
                return
            self._method_not_allowed()

        def do_PUT(self) -> None:  # noqa: N802
            self._method_not_allowed()

        def do_DELETE(self) -> None:  # noqa: N802
            self._method_not_allowed()

        def do_PATCH(self) -> None:  # noqa: N802
            self._method_not_allowed()

        def _split(self) -> tuple[str, dict[str, str]]:
            parts = urllib.parse.urlsplit(self.path)
            return parts.path, dict(urllib.parse.parse_qsl(parts.query))

        def _send_json(
            self,
            payload: object,
            *,
            status: HTTPStatus = HTTPStatus.OK,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            body = json.dumps(payload, ensure_ascii=False)
            self._send(
                status,
                "application/json; charset=utf-8",
                body,
                extra_headers=extra_headers,
            )

        def _send(
            self,
            status: HTTPStatus,
            content_type: str,
            body: str,
            *,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            sys.stderr.write(f"{self.address_string()} {format % args}\n")

    return Handler


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI flags for `hcmd-web`."""
    parser = argparse.ArgumentParser(prog="hcmd-web", description=__doc__)
    parser.add_argument("--host", default="0.0.0.0", help="bind address (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8776, help="bind port (default: 8776)")
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="path to auto.db (default: $XDG_STATE_HOME/herdr-commander/auto.db)",
    )
    parser.add_argument(
        "--lock",
        type=Path,
        default=None,
        help="path to auto-daemon.lock (default: sibling of --db)",
    )
    parser.add_argument(
        "--architecture",
        type=Path,
        default=None,
        help="archify explainer HTML served at /architecture (default: ./docs/architecture.html)",
    )
    parser.add_argument(
        "--token-file",
        type=Path,
        default=None,
        help="path to write-auth token file (default: ~/.config/herdr-commander/web-token)",
    )
    parser.add_argument(
        "--init-token",
        action="store_true",
        help="ensure the 0o600 write-auth token file exists, print its path, and exit",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Start the `hcmd auto` status HTTP server."""
    args = parse_args(argv)
    token_path = (
        args.token_file.expanduser().resolve()
        if args.token_file is not None
        else resolve_web_token_path()
    )
    _, created = ensure_web_token(token_path)
    if args.init_token:
        state_word = "created" if created else "ready"
        print(f"hcmd-web: write token {state_word} at {token_path} (mode 0600)")
        return 0

    default_db, default_lock = default_web_paths()
    db_path = args.db.expanduser().resolve() if args.db is not None else default_db
    if args.lock is not None:
        lock_path: Path | None = args.lock.expanduser().resolve()
    elif args.db is not None:
        lock_path = db_path.parent / "auto-daemon.lock"
    else:
        lock_path = default_lock
    arch_path = (
        args.architecture.expanduser().resolve()
        if args.architecture is not None
        else _default_architecture_path()
    )

    index_html = _load_asset("index.html")
    api_docs_html = _load_asset("api-docs.html")
    handler_cls = make_handler(
        db_path=db_path,
        lock_path=lock_path,
        architecture_path=arch_path,
        index_html=index_html,
        api_docs_html=api_docs_html,
        token_path=token_path,
    )
    try:
        server = ThreadingHTTPServer((args.host, args.port), handler_cls)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            print(
                f"hcmd-web: {args.host}:{args.port} is already in use. "
                "Run 'just status' or stop the existing server.",
                file=sys.stderr,
            )
        else:
            print(f"hcmd-web: cannot bind {args.host}:{args.port}: {exc.strerror}", file=sys.stderr)
        return 1
    server.daemon_threads = True

    stopping = threading.Event()

    def stop(signum: int, _frame: object) -> None:
        # systemd signals the cgroup and uv forwards SIGTERM, so stop() can run twice.
        # os.write is async-signal-safe; print to a buffered stream is not.
        if stopping.is_set():
            return
        stopping.set()
        os.write(2, f"hcmd-web: received {signal.Signals(signum).name}, stopping\n".encode())
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    print(
        f"hcmd-web: serving hcmd auto status on http://{args.host}:{args.port}/ (db {db_path})",
        file=sys.stderr,
    )
    with server:
        server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
