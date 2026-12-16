"""Read-only HTTP server for the `hcmd auto` status website."""

from __future__ import annotations

import argparse
import errno
import json
import os
import signal
import sqlite3
import sys
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path

from .web_openapi import build_openapi_spec
from .web_snapshot import (
    default_web_paths,
    load_web_audit,
    load_web_decisions,
    load_web_events,
    load_web_spaces,
    load_web_status,
)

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
):
    """Build an HTTP request handler serving the read-only `hcmd auto` status UI and API."""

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
                elif path == "/openapi.json":
                    host_hdr = self.headers.get("Host")
                    server_url = f"http://{host_hdr}" if host_hdr else None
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

        def do_POST(self) -> None:  # noqa: N802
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
        ) -> None:
            body = json.dumps(payload, ensure_ascii=False)
            self._send(status, "application/json; charset=utf-8", body)

        def _send(self, status: HTTPStatus, content_type: str, body: str) -> None:
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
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
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Start the `hcmd auto` read-only status HTTP server."""
    args = parse_args(argv)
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
