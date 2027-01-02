"""Lightweight HTTP server with SSE for the ghdag Web UI dashboard."""

from __future__ import annotations

import importlib.resources
import ipaddress
import json
import logging
import math
import re
import subprocess
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, urlparse

from ghdag.config.env import RuntimePaths, resolve_runtime_paths
from ghdag.config.language import LanguagePack, get_language_pack
from ghdag.core.exceptions import GhdagError, InputFileNotFoundError
from ghdag.io.audit_query import get_correlation_top_n

from .dashboard import (
    aggregate_cb_firing,
    aggregate_task_status,
    aggregate_token_usage,
    resolve_audit_path,
)
from .monitor import (
    apply_default_monitor_filters,
    build_rows,
    filter_rows,
    relayout_tree_for_visible_rows,
)

logger = logging.getLogger(__name__)

# Resolve static dir via importlib.resources so it works for both editable and
# wheel installs regardless of __file__ location.
_STATIC_DIR: Path = Path(
    importlib.resources.files("ghdag.ui").joinpath("static")  # type: ignore[arg-type]
)


def _get_github_base_url(repo_root: Path) -> str | None:
    """Read GitHub repo base URL from git remote origin. Returns None if unavailable."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if result.returncode != 0:
            return None
        url = result.stdout.strip()
        m = re.match(r"git@github\.com:([^/]+/[^/]+?)(?:\.git)?$", url)
        if m:
            return "https://github.com/" + m.group(1)
        m = re.match(r"https://github\.com/([^/]+/[^/]+?)(?:\.git)?$", url)
        if m:
            return "https://github.com/" + m.group(1)
        return None
    except Exception:
        return None


def _read_static(filename: str) -> bytes:
    path = _STATIC_DIR / filename
    if not path.exists():
        raise InputFileNotFoundError(
            f"Static asset missing: {path}",
            hint="Reinstall from PyPI or a git URL (not an editable install) to get the bundled UI assets.",
        )
    return path.read_bytes()


_ASSISTANT_TEXT_PREVIEW = 200


def _progress_from_event(event: dict) -> dict:
    """Extract tool name, target path and leading assistant text for SSE."""
    out: dict = {}
    event_type = event.get("type")
    if event_type == "assistant":
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            return out
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                name = block.get("name")
                if isinstance(name, str) and name:
                    out["tool"] = name
                inp = block.get("input")
                if isinstance(inp, dict):
                    path = (
                        inp.get("file_path")
                        or inp.get("path")
                        or inp.get("filePath")
                    )
                    if isinstance(path, str) and path:
                        out["path"] = path
            elif block.get("type") == "text":
                text = block.get("text")
                if isinstance(text, str) and text:
                    out["assistant_text"] = text[:_ASSISTANT_TEXT_PREVIEW]
    elif event_type == "result":
        result = event.get("result")
        if isinstance(result, str) and result:
            out["assistant_text"] = result[:_ASSISTANT_TEXT_PREVIEW]
    return out


def _repo_runtime_paths(repo_root: Path) -> RuntimePaths:
    return resolve_runtime_paths(repo_root / "jobs" / "exec.jsonl")


def _latest_progress(repo_root: Path, uuid: str) -> dict | None:
    """Return the latest meaningful progress from events/<uuid>.jsonl."""
    path = _repo_runtime_paths(repo_root).events_dir / f"{uuid}.jsonl"
    if not path.is_file():
        return None
    last: dict | None = None
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                prog = _progress_from_event(obj)
                if prog:
                    last = prog
    except OSError:
        return None
    return last


def _build_snapshot(
    repo_root: Path,
    max_visible: int = 30,
    states: set[str] | None = None,
) -> list[dict]:
    rows, tasks, file_order = build_rows(repo_root)
    if states:
        rows = filter_rows(rows, None, states)
    if not rows:
        return []
    rows, _ = apply_default_monitor_filters(
        rows, tasks, file_order, full=False, max_visible=max_visible,
    )
    rows = relayout_tree_for_visible_rows(rows, tasks, file_order)
    out: list[dict] = []
    for row in rows:
        data = row.to_dict()
        progress = _latest_progress(repo_root, data["uuid"])
        if progress:
            data["progress"] = progress
        out.append(data)
    return out


def _request_cancel(repo_root: Path, uuid: str) -> tuple[bool, str]:
    """Create cancel/<uuid> when running/<uuid>.json exists under the runtime state dir."""
    paths = _repo_runtime_paths(repo_root)
    running_path = paths.running_dir / f"{uuid}.json"
    if not running_path.is_file():
        return False, "No running process found for that UUID"
    cancel_dir = paths.cancel_dir
    try:
        cancel_dir.mkdir(parents=True, exist_ok=True)
        (cancel_dir / uuid).write_text("", encoding="utf-8")
        logger.info("Stop: wrote cancel/%s", uuid)
        return True, ""
    except OSError as e:
        return False, str(e)


def _host_name_from_header(value: str) -> str | None:
    """Return the lowercased host name of a Host header, or None when malformed."""
    value = value.strip()
    if not value:
        return None
    if value.startswith("["):
        end = value.find("]")
        if end < 0:
            return None
        name = value[1:end]
        rest = value[end + 1:]
        if rest:
            if not rest.startswith(":"):
                return None
            port = rest[1:]
            if not (port.isascii() and port.isdigit()):
                return None
        try:
            ipaddress.IPv6Address(name)
        except ValueError:
            return None
        return name.lower()
    if value.count(":") > 1:
        return None
    name, sep, port = value.partition(":")
    if sep and not (port.isascii() and port.isdigit()):
        return None
    if not name or "]" in name:
        return None
    return name.lower()


def _is_allowed_host(name: str, bind_host: str | None) -> bool:
    """True for loopback names and for the configured (non-wildcard) bind host."""
    if name == "localhost":
        return True
    try:
        if ipaddress.ip_address(name).is_loopback:
            return True
    except ValueError:
        pass
    if bind_host is None:
        return False
    configured = bind_host.strip().lower().strip("[]")
    if configured in ("", "0.0.0.0", "::"):
        return False
    return name == configured


class _Handler(BaseHTTPRequestHandler):
    repo_root: Path
    poll_interval: float
    max_visible: int
    github_base_url: str | None
    language_pack: LanguagePack | None = None
    # Host name the server was launched with. None means loopback names only.
    bind_host: str | None = None

    def log_message(self, format, *args):
        logger.debug(format, *args)

    def finish(self):
        try:
            super().finish()
        except (BrokenPipeError, ConnectionResetError) as exc:
            logger.debug("finish: client disconnected: %s", exc)

    def _parse_max_visible(self) -> int:
        qs = parse_qs(urlparse(self.path).query)
        vals = qs.get("max_visible", [])
        if vals:
            try:
                v = int(vals[0])
                if v > 0:
                    return v
            except ValueError:
                pass  # invalid query value: fall back to the default below
        return self.max_visible

    def _parse_states(self) -> set[str] | None:
        """Parse ``?state=`` (repeatable, comma-separated) into filter names."""
        qs = parse_qs(urlparse(self.path).query)
        states = {
            s.strip()
            for v in qs.get("state", [])
            for s in v.split(",")
            if s.strip()
        }
        return states or None

    def _parse_query_float(self, name: str, default: float) -> float:
        qs = parse_qs(urlparse(self.path).query)
        vals = qs.get(name, [])
        if vals:
            try:
                return float(vals[0])
            except ValueError:
                pass  # invalid query value: fall back to the default below
        return default

    def _parse_query_int(self, name: str, default: int | None = None) -> int | None:
        qs = parse_qs(urlparse(self.path).query)
        vals = qs.get(name, [])
        if vals:
            try:
                return int(vals[0])
            except ValueError:
                pass  # invalid query value: fall back to the default below
        return default

    def do_GET(self):
        parsed_path = urlparse(self.path).path
        if parsed_path == "/" or parsed_path == "/index.html":
            self._serve_html()
        elif parsed_path == "/api/rows":
            self._serve_json()
        elif parsed_path == "/api/stream":
            self._serve_sse()
        elif parsed_path == "/api/config":
            self._serve_config()
        elif parsed_path == "/api/dashboard/status":
            self._serve_dashboard_status()
        elif parsed_path == "/api/dashboard/tokens":
            self._serve_dashboard_tokens()
        elif parsed_path == "/api/dashboard/cb-firing":
            self._serve_dashboard_cb_firing()
        elif parsed_path == "/api/correlation-bursts":
            self._serve_correlation_bursts()
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path == "/api/retry":
            if self._reject_unsafe_mutating_post():
                return
            self._handle_retry()
        elif self.path == "/api/stop":
            if self._reject_unsafe_mutating_post():
                return
            self._handle_stop()
        else:
            self.send_error(404)

    def _reject_unsafe_mutating_post(self) -> bool:
        """Return True when the request was rejected (response already sent)."""
        content_type = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if content_type != "application/json":
            self._send_json_response(
                415,
                {"ok": False, "error": "Unsupported Media Type"},
            )
            return True

        host_name = _host_name_from_header(self.headers.get("Host", ""))
        if host_name is None or not _is_allowed_host(host_name, self.bind_host):
            self._send_json_response(403, {"ok": False, "error": "Forbidden"})
            return True

        origin = self.headers.get("Origin")
        if origin:
            host = self.headers.get("Host", "")
            if not host:
                self._send_json_response(403, {"ok": False, "error": "Forbidden"})
                return True
            allowed = {f"http://{host}", f"https://{host}"}
            if origin not in allowed:
                self._send_json_response(403, {"ok": False, "error": "Forbidden"})
                return True
        elif self.headers.get("Sec-Fetch-Site", "").lower() == "cross-site":
            self._send_json_response(403, {"ok": False, "error": "Forbidden"})
            return True
        return False

    def _send_json_response(self, status: int, data: dict) -> None:
        """Send a JSON response, ignoring BrokenPipeError."""
        try:
            resp = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)
        except (BrokenPipeError, ConnectionResetError) as exc:
            logger.debug("response write: client disconnected: %s", exc)

    def _read_body(self) -> bytes | None:
        try:
            content_length = int(self.headers.get("Content-Length", 0))
            return self.rfile.read(content_length)
        except (BrokenPipeError, ConnectionResetError):
            return None

    def _parse_uuid_body(self) -> str | None:
        body = self._read_body()
        if body is None:
            return None
        try:
            data = json.loads(body)
        except (json.JSONDecodeError, ValueError):
            self._send_json_response(400, {"ok": False, "error": "Invalid JSON"})
            return None
        if not isinstance(data, dict):
            self._send_json_response(400, {"ok": False, "error": "Invalid JSON"})
            return None
        uuid_val = data.get("uuid", "")
        if not isinstance(uuid_val, str):
            self._send_json_response(400, {"ok": False, "error": "Invalid UUID"})
            return None
        uuid = uuid_val.strip()
        if not uuid or not all(c in "0123456789abcdefABCDEF-" for c in uuid):
            self._send_json_response(400, {"ok": False, "error": "Invalid UUID"})
            return None
        return uuid

    def _handle_retry(self):
        uuid = self._parse_uuid_body()
        if uuid is None:
            return

        done_file = _repo_runtime_paths(self.repo_root).done_dir / uuid
        if not done_file.is_file():
            self._send_json_response(404, {"ok": False, "error": "No done marker found"})
            return

        try:
            done_file.unlink()
            logger.info("Retry: removed done/%s", uuid)
        except OSError as e:
            self._send_json_response(500, {"ok": False, "error": str(e)})
            return

        self._send_json_response(200, {"ok": True})

    def _handle_stop(self):
        uuid = self._parse_uuid_body()
        if uuid is None:
            return

        ok, err = _request_cancel(self.repo_root, uuid)
        if ok:
            self._send_json_response(200, {"ok": True})
        else:
            self._send_json_response(404, {"ok": False, "error": err})

    def _serve_config(self):
        pack = self.language_pack or get_language_pack()
        data = {
            "github_base_url": self.github_base_url,
            "i18n": {
                "ui": dict(pack.ui),
                "state_labels": dict(pack.state_labels),
            },
        }
        self._send_json_response(200, data)

    def _serve_dashboard_status(self):
        audit_path = resolve_audit_path(self.repo_root)
        since_sec = self._parse_query_float("since", 86400.0)
        data = aggregate_task_status(audit_path, since_sec=since_sec)
        self._send_json_response(200, data)

    def _serve_dashboard_tokens(self):
        metrics_path = (
            _repo_runtime_paths(self.repo_root).state_dir / "metrics.jsonl"
        )
        since_sec = self._parse_query_float("since", 86400.0)
        data = aggregate_token_usage(metrics_path, since_sec=since_sec)
        self._send_json_response(200, data)

    def _serve_dashboard_cb_firing(self):
        audit_path = resolve_audit_path(self.repo_root)
        since_sec = self._parse_query_float("since", 86400.0)
        window = self._parse_query_int("window", 60)
        data = aggregate_cb_firing(
            audit_path,
            since_sec=since_sec,
            window_minutes=window if window is not None else 60,
        )
        self._send_json_response(200, data)

    def _serve_correlation_bursts(self) -> None:
        qs = parse_qs(urlparse(self.path).query)
        try:
            hours = float(qs.get("hours", ["1"])[0])
        except ValueError:
            hours = -1.0
        if not math.isfinite(hours) or hours < 0:
            self._send_json_response(400, {"ok": False, "error": "Invalid hours"})
            return
        try:
            top_n = int(qs.get("top_n", ["20"])[0])
        except ValueError:
            top_n = -1
        if top_n < 0:
            self._send_json_response(400, {"ok": False, "error": "Invalid top_n"})
            return
        audit_path = resolve_audit_path(self.repo_root)
        bursts = get_correlation_top_n(audit_path, since_sec=hours * 3600, top_n=top_n)
        self._send_json_response(200, {"bursts": bursts})

    def _serve_html(self):
        body = _read_static("index.html")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_json(self):
        data = _build_snapshot(
            self.repo_root, self._parse_max_visible(), self._parse_states(),
        )
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        max_visible = self._parse_max_visible()
        prev_json = ""
        try:
            while True:
                data = _build_snapshot(self.repo_root, max_visible)
                cur_json = json.dumps(data, ensure_ascii=False)
                if cur_json != prev_json:
                    msg = f"data: {cur_json}\n\n"
                    self.wfile.write(msg.encode("utf-8"))
                    self.wfile.flush()
                    prev_json = cur_json
                time.sleep(self.poll_interval)
        except (BrokenPipeError, ConnectionResetError) as exc:
            logger.debug("stream: client disconnected: %s", exc)


def run_server(
    repo_root: Path,
    host: str = "127.0.0.1",
    port: int = 8080,
    poll_interval: float = 3.0,
    max_visible: int = 30,
) -> None:
    # Load the language pack once so a bad language pack in .ghdag/ fails at startup
    # (GhdagError) instead of on the first request.
    _Handler.language_pack = get_language_pack()
    _Handler.repo_root = repo_root
    _Handler.poll_interval = poll_interval
    _Handler.max_visible = max_visible
    _Handler.github_base_url = _get_github_base_url(repo_root)
    _Handler.bind_host = host

    class _ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
        daemon_threads = True

        def handle_error(self, request, client_address):
            """Suppress BrokenPipeError/ConnectionResetError from logs."""
            import sys
            exc = sys.exc_info()[1]
            if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
                logger.debug("UI client disconnected: %s", client_address)
                return
            super().handle_error(request, client_address)

    try:
        server = _ThreadingHTTPServer((host, port), _Handler)
    except OSError as exc:
        raise GhdagError(
            f"cannot bind {host}:{port}: {exc.strerror or exc}",
            code="UI_BIND_FAILED",
            hint=f"pass --port with a free port, or stop the process that uses {host}:{port}",
        ) from exc
    logger.info("ghdag ui: http://%s:%d (repo: %s)", host, port, repo_root)
    print(f"ghdag ui: http://{host}:{port}  (repo: {repo_root})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        server.shutdown()
