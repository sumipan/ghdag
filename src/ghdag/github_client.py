"""GitHub REST/GraphQL client — urllib-based Layer 1 API.

Used by workflow consumers and other tools that need gh-compatible GitHub access
without the gh CLI. Uses stdlib urllib only (no requests).
"""

from __future__ import annotations

import copy
import hashlib
import http.client
import io
import json
import logging
import math
import os
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from ghdag.config.env import github_token, reject_moved_env
from ghdag.config.project import resolve_settings
from ghdag.core.exceptions import (
    AuthError,
    ConfigError,
    GhdagError,
    GitHubApiError,
    GitHubGraphQLError,
    NetworkError,
    PermissionDeniedError,
    RateLimitError,
)
from ghdag.core.ports.forge import ISSUE_CLOSE_REASONS, ForgePort
from ghdag.io.atomic import atomic_write_bytes

logger = logging.getLogger(__name__)

# rel="next" in the GitHub Link header (observed 2026-09-10):
#   <https://api.github.com/repositories/.../issues?per_page=1&...&page=2>; rel="next"
_LINK_NEXT_RE = re.compile(r'<([^>]+)>\s*;\s*rel="next"', re.IGNORECASE)

API_BASE = "https://api.github.com"
GRAPHQL_URL = "https://api.github.com/graphql"

# Bounded retry for transient failures (a single RemoteDisconnected stopped the pipeline).
# Permanent errors (auth, permission, invalid input, etc.) are not retried.
_TRANSIENT_HTTP_STATUS = frozenset({502, 503, 504})
_TRANSIENT_EXCEPTIONS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
    TimeoutError,
)
_MAX_ATTEMPTS = 3
_UNKNOWN_OUTCOME_HINT = (
    "the request may have been applied on GitHub; check the result "
    "(for example the issue or comment list) before sending it again"
)
_BACKOFF_BASE_SEC = 1.0
_BACKOFF_CAP_SEC = 8.0
_RATE_LIMIT_MAX_WAIT_SEC = 900
# In-memory ETag cache when no disk directory is configured.
_ETAG_MEMORY_MAX_ENTRIES = 2000
# Disk ETag cache directory limits (etag_cache in .ghdag/config.yml / etag_cache_path).
_ETAG_DISK_MAX_BYTES = 256 * 1024 * 1024
_ETAG_ENTRY_MAX_BYTES = 16 * 1024 * 1024
_ETAG_PRUNE_INTERVAL_SEC = 60.0


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin(url: str) -> tuple[str, str, int]:
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    try:
        port = parts.port
    except ValueError:
        port = None
    return (scheme, (parts.hostname or "").lower(), port or _DEFAULT_PORTS.get(scheme, 0))


class _SameOriginAuthRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects but never send Authorization to another origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and _origin(newurl) != _origin(req.full_url):
            new.remove_header("Authorization")
        return new


_OPENER = urllib.request.build_opener(_SameOriginAuthRedirectHandler)


def _urlopen(req: urllib.request.Request, timeout: float) -> Any:
    return _OPENER.open(req, timeout=timeout)


def _is_graphql_mutation(query: str) -> bool:
    rest = query
    while True:
        rest = rest.lstrip()
        if rest.startswith("#"):
            _, _, rest = rest.partition("\n")
            continue
        break
    return re.match(r"mutation\b", rest) is not None


def _backoff_sleep(
    attempt: int,
    retry_after: str | None = None,
    *,
    sleep: Callable[[float], None] | None = None,
) -> None:
    do_sleep = sleep or time.sleep
    if retry_after:
        try:
            do_sleep(min(float(retry_after), 30.0))
            return
        except ValueError:
            pass  # Non-numeric Retry-After falls back to exponential backoff.
    delay = min(_BACKOFF_BASE_SEC * (2**attempt), _BACKOFF_CAP_SEC)
    do_sleep(delay + random.uniform(0, 0.25))


def _rate_limit_wait_seconds(headers: Any, now: float) -> tuple[float, int | None]:
    """Return (wait_seconds, reset_at) from rate-limit response headers."""
    reset_at: int | None = None
    if headers is not None:
        retry_after = headers.get("Retry-After")
        if retry_after is not None:
            try:
                wait = float(retry_after)
                return wait, math.ceil(now + wait)
            except (TypeError, ValueError):
                pass  # Non-numeric Retry-After falls back to X-RateLimit-Reset.
        reset_raw = headers.get("X-RateLimit-Reset")
        if reset_raw is not None:
            try:
                reset_at = int(reset_raw)
                return float(reset_at) - now, reset_at
            except (TypeError, ValueError):
                pass  # Non-numeric X-RateLimit-Reset falls back to no wait.
    return 0.0, reset_at


def _resolve_token(token: str | None = None) -> str:
    value = token or github_token()
    if not value:
        raise AuthError(
            "GITHUB_TOKEN is not set",
            hint="set GITHUB_TOKEN or GH_TOKEN in the environment",
        )
    return value


def _configured_repositories() -> tuple[str, ...]:
    return resolve_settings().repositories


class RepositoryNotConfiguredError(GhdagError, OSError):
    """No repository is configured for the GitHub forge."""

    code = "FORGE_REPO_MISSING"
    exit_code = 1


def _resolve_repos() -> list[tuple[str, str]]:
    """Resolve ``repositories`` in ``.ghdag/config.yml`` (list of owner/repo)."""
    repos: list[tuple[str, str]] = []
    for entry in _configured_repositories():
        owner, repo = (s.strip() for s in entry.split("/", 1))
        if owner and repo:
            repos.append((owner, repo))
    if not repos:
        raise RepositoryNotConfiguredError(
            "repositories in .ghdag/config.yml is required (a list of 'owner/repo')",
            hint="add repositories: [owner/repo] to .ghdag/config.yml",
        )
    return repos


def _parse_link_next(link_header: str | None) -> str | None:
    """Extract the rel=\"next\" URL from the Link response header."""
    if not link_header:
        return None
    for part in link_header.split(","):
        match = _LINK_NEXT_RE.search(part)
        if match:
            return match.group(1)
    return None


def _resolve_repo(repo: str | None = None) -> tuple[str, str]:
    reject_moved_env()
    if repo:
        repo = repo.strip()
        if "/" not in repo:
            raise ConfigError(
                f"Invalid repo format: {repo!r}",
                code="FORGE_REPO_INVALID",
                hint="use owner/name for the GitHub repository",
            )
        owner, name = (p.strip() for p in repo.split("/", 1))
        return owner, name

    configured = _configured_repositories()
    if configured:
        owner, name = (p.strip() for p in configured[0].split("/", 1))
        if owner and name:
            return owner, name

    raise GhdagError(
        "No repository: repositories is not set in .ghdag/config.yml "
        "and no repo was specified.",
        code="FORGE_REPO_MISSING",
        hint=(
            "add repositories: [owner/repo] to .ghdag/config.yml, "
            "or pass repo='owner/repo'"
        ),
    )


def _api_path(path: str, owner: str, repo: str) -> str:
    """Expand :owner/:repo placeholders in gh-style API paths."""
    path = path.lstrip("/")
    path = path.replace(":owner/:repo", f"{owner}/{repo}")
    path = path.replace("{owner}", owner).replace("{repo}", repo)
    if not path.startswith("repos/"):
        path = f"repos/{owner}/{repo}/{path}"
    return f"/{path}"


class GitHubClient:
    """GitHub REST API client backed by urllib.

    Structurally satisfies :class:`~ghdag.core.ports.forge.ForgePort`.
    """

    def __init__(
        self,
        token: str | None = None,
        repo: str | None = None,
        etag_cache_path: Path | None = None,
        rate_limit_max_wait_sec: int | None = None,
        api_base: str | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self._api_base = (api_base or API_BASE).rstrip("/")
        self._graphql_url = f"{self._api_base}/graphql"
        self._sleep = sleep
        self._token = _resolve_token(token)
        if rate_limit_max_wait_sec is None:
            rate_limit_max_wait_sec = _RATE_LIMIT_MAX_WAIT_SEC
        self._rate_limit_max_wait_sec = rate_limit_max_wait_sec
        self._owner, self._repo = _resolve_repo(repo)
        self._repo_full = f"{self._owner}/{self._repo}"
        self._etag_cache: dict[str, tuple[str, Any]] = {}
        self._last_rate_limit: dict[str, int] | None = None
        if etag_cache_path is None:
            cache_setting = resolve_settings().etag_cache
            etag_cache_path = Path(cache_setting) if cache_setting else None
        self._etag_cache_path = etag_cache_path
        self._etag_cache_dir: Path | None = None
        self._etag_last_prune = 0.0
        self._etag_key_prefix = (
            hashlib.sha256(self._token.encode()).hexdigest()[:8] + ":"
        )
        if self._etag_cache_path is not None:
            cache_path = self._etag_cache_path
            try:
                if cache_path.exists() and cache_path.is_file():
                    try:
                        cache_path.unlink()
                    except FileNotFoundError:
                        pass  # The stale cache file is already gone, which is the goal.
                try:
                    cache_path.mkdir(parents=True, exist_ok=True)
                except FileExistsError:
                    if cache_path.is_file():
                        raise OSError(f"{cache_path} is not a directory")
                if not cache_path.is_dir():
                    raise OSError(f"{cache_path} is not a directory")
                self._etag_cache_dir = cache_path
            except OSError as exc:
                logger.warning(
                    "failed to initialize ETag cache directory %s: %s"
                    "; check etag_cache_path and its permissions",
                    cache_path,
                    exc,
                )

    def _wait(self, seconds: float) -> None:
        (self._sleep or time.sleep)(seconds)

    def _etag_disk_key(self, url: str) -> str:
        return self._etag_key_prefix + url

    def _etag_entry_path(self, url: str) -> Path:
        assert self._etag_cache_dir is not None
        key = self._etag_disk_key(url)
        name = hashlib.sha256(key.encode()).hexdigest() + ".json"
        return self._etag_cache_dir / name

    def _load_etag_entry(self, url: str) -> tuple[str, Any] | None:
        if self._etag_cache_dir is None:
            return None
        path = self._etag_entry_path(url)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        if data.get("key") != self._etag_disk_key(url):
            return None
        etag = data.get("etag")
        if not isinstance(etag, str):
            return None
        if "body" not in data:
            return None
        return etag, data["body"]

    def _store_etag_entry(self, url: str, etag: str, body: Any) -> None:
        if self._etag_cache_dir is None:
            return
        key = self._etag_disk_key(url)
        entry = {"key": key, "etag": etag, "body": body}
        try:
            payload = json.dumps(entry).encode("utf-8")
        except (TypeError, ValueError) as exc:
            logger.debug("failed to serialize ETag cache entry: %s", exc)
            return
        path = self._etag_entry_path(url)
        if len(payload) > _ETAG_ENTRY_MAX_BYTES:
            try:
                path.unlink()
            except FileNotFoundError:
                pass  # No cached entry to drop for an oversized body.
            except OSError as exc:
                logger.warning(
                    "failed to remove oversized ETag cache entry %s: %s; remove it by hand",
                    path,
                    exc,
                )
            return
        try:
            atomic_write_bytes(path, payload)
        except (OSError, TypeError, ValueError) as exc:
            logger.warning(
                "failed to write ETag cache %s: %s"
                "; check etag_cache_path permissions and free disk space",
                path,
                exc,
            )
            return
        now = time.time()
        if (
            self._etag_last_prune == 0.0
            or now - self._etag_last_prune >= _ETAG_PRUNE_INTERVAL_SEC
        ):
            self._prune_etag_dir()
            self._etag_last_prune = now

    def _touch_etag_entry(self, url: str) -> None:
        if self._etag_cache_dir is None:
            return
        path = self._etag_entry_path(url)
        try:
            os.utime(path)
        except OSError as exc:
            logger.debug("failed to touch ETag cache entry %s: %s", path, exc)

    def _prune_etag_dir(self) -> None:
        if self._etag_cache_dir is None:
            return
        entries: list[tuple[float, int, Path]] = []
        try:
            with os.scandir(self._etag_cache_dir) as scan:
                for dirent in scan:
                    if not dirent.is_file(follow_symlinks=False):
                        continue
                    try:
                        stat = dirent.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    entries.append((stat.st_mtime, stat.st_size, Path(dirent.path)))
        except OSError:
            return
        total = sum(size for _, size, _ in entries)
        if total <= _ETAG_DISK_MAX_BYTES:
            return
        entries.sort(key=lambda item: item[0])
        for _, size, path in entries:
            if total <= _ETAG_DISK_MAX_BYTES:
                break
            try:
                path.unlink()
                total -= size
            except FileNotFoundError:
                continue
            except OSError:
                continue

    @property
    def repo(self) -> str:
        return self._repo_full

    def _headers(self, accept: str = "application/vnd.github+json") -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Accept": accept,
            "User-Agent": "ghdag-github-client",
        }

    def _store_rate_limit_from_headers(self, headers: Any) -> None:
        if headers is None:
            return
        remaining = headers.get("X-RateLimit-Remaining")
        limit = headers.get("X-RateLimit-Limit")
        reset = headers.get("X-RateLimit-Reset")
        used = headers.get("X-RateLimit-Used")
        if remaining is None or limit is None or reset is None:
            return
        try:
            data: dict[str, int] = {
                "remaining": int(remaining),
                "limit": int(limit),
                "reset": int(reset),
            }
            if used is not None:
                data["used"] = int(used)
            self._last_rate_limit = data
        except (TypeError, ValueError):
            return

    def get_last_rate_limit(self) -> dict[str, int] | None:
        return self._last_rate_limit

    def _request(
        self,
        method: str,
        path: str,
        *,
        repo: str | None = None,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | list[Any] | None = None,
        accept: str = "application/vnd.github+json",
        raw: bool = False,
        return_link_header: bool = False,
        etag: bool | None = None,
        replay_safe: bool | None = None,
    ) -> Any:
        if replay_safe is None:
            replay_safe = method.upper() != "POST"
        if etag is None:
            # Conditional GETs answered with 304 do not count against the rate limit.
            etag = method.upper() == "GET" and not raw
        if repo:
            owner, repo_name = _resolve_repo(repo)
        else:
            owner, repo_name = self._owner, self._repo

        if path.startswith("http"):
            url = path
        elif path.startswith("/"):
            url = f"{self._api_base}{path}"
        else:
            url = f"{self._api_base}{_api_path(path, owner, repo_name)}"

        if params:
            qs = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
            url = f"{url}?{qs}" if qs else url

        data: bytes | None = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")

        use_disk_etag = etag and self._etag_cache_dir is not None
        disk_entry: tuple[str, Any] | None = None
        req_headers = self._headers(accept)
        if use_disk_etag and method.upper() == "GET":
            disk_entry = self._load_etag_entry(url)
            if disk_entry is not None:
                cached_etag, _ = disk_entry
                req_headers["If-None-Match"] = cached_etag
        elif etag and url in self._etag_cache:
            cached_etag, _ = self._etag_cache[url]
            req_headers["If-None-Match"] = cached_etag

        payload: bytes = b""
        link_header: str | None = None
        response_headers: Any = None
        succeeded = False

        for rate_attempt in range(2):
            req = urllib.request.Request(
                url, data=data, method=method.upper(), headers=req_headers
            )
            if data is not None:
                req.add_header("Content-Type", "application/json")

            for attempt in range(_MAX_ATTEMPTS):
                try:
                    with _urlopen(req, timeout=120) as resp:
                        payload = resp.read()
                        response_headers = getattr(resp, "headers", None)
                        link_header = (
                            response_headers.get("Link") if response_headers is not None else None
                        )
                    succeeded = True
                    break
                except urllib.error.HTTPError as exc:
                    if exc.code == 304 and etag:
                        if use_disk_etag and disk_entry is not None:
                            _, cached_body = disk_entry
                            self._touch_etag_entry(url)
                            if return_link_header:
                                link = exc.headers.get("Link") if exc.headers else None
                                return cached_body, link
                            return cached_body
                        if url in self._etag_cache:
                            _, cached_body = self._etag_cache[url]
                            # Callers may mutate the result; never hand out the cached object.
                            cached_body = copy.deepcopy(cached_body)
                            if return_link_header:
                                link = exc.headers.get("Link") if exc.headers else None
                                return cached_body, link
                            return cached_body
                    if (
                        exc.code in _TRANSIENT_HTTP_STATUS
                        and replay_safe
                        and attempt < _MAX_ATTEMPTS - 1
                    ):
                        retry_after = exc.headers.get("Retry-After") if exc.headers else None
                        _backoff_sleep(attempt, retry_after, sleep=self._wait)
                        continue
                    msg = exc.read().decode("utf-8", errors="replace")
                    try:
                        detail = json.loads(msg).get("message", msg)
                    except json.JSONDecodeError:
                        detail = msg or exc.reason
                    error_msg = f"GitHub API {method} {url} failed ({exc.code}): {detail}"
                    if exc.code == 401:
                        raise AuthError(error_msg, status_code=401) from exc
                    if exc.code in (403, 429):
                        remaining = (
                            exc.headers.get("X-RateLimit-Remaining") if exc.headers else None
                        )
                        retry_after_hdr = exc.headers.get("Retry-After") if exc.headers else None
                        if remaining == "0" or retry_after_hdr is not None:
                            wait, reset_at = _rate_limit_wait_seconds(
                                exc.headers, time.time()
                            )
                            if (
                                rate_attempt == 0
                                and wait <= self._rate_limit_max_wait_sec
                            ):
                                if wait > 0:
                                    self._wait(wait)
                                break  # outer rate-limit retry
                            raise RateLimitError(
                                error_msg, status_code=exc.code, reset_at=reset_at
                            ) from exc
                        if exc.code == 403:
                            raise PermissionDeniedError(error_msg, status_code=403) from exc
                    if exc.code in _TRANSIENT_HTTP_STATUS and not replay_safe:
                        raise GitHubApiError(
                            error_msg, status_code=exc.code, hint=_UNKNOWN_OUTCOME_HINT
                        ) from exc
                    raise GitHubApiError(error_msg, status_code=exc.code) from exc
                except _TRANSIENT_EXCEPTIONS as exc:
                    # urlopen may let connection drops through without wrapping them in URLError
                    # (a raw RemoteDisconnected was actually raised)
                    if replay_safe and attempt < _MAX_ATTEMPTS - 1:
                        _backoff_sleep(attempt, sleep=self._wait)
                        continue
                    raise NetworkError(
                        f"Network error: {exc}",
                        hint=None if replay_safe else _UNKNOWN_OUTCOME_HINT,
                    ) from exc
                except urllib.error.URLError as exc:
                    if replay_safe and attempt < _MAX_ATTEMPTS - 1:
                        _backoff_sleep(attempt, sleep=self._wait)
                        continue
                    raise NetworkError(
                        f"Network error: {exc.reason}",
                        hint=None if replay_safe else _UNKNOWN_OUTCOME_HINT,
                    ) from exc
            if succeeded:
                break

        self._store_rate_limit_from_headers(response_headers)

        if raw:
            result: Any = payload.decode("utf-8", errors="replace")
        elif not payload:
            result = None
        else:
            result = json.loads(payload.decode("utf-8"))

        if etag and response_headers is not None:
            etag_value = response_headers.get("ETag")
            if isinstance(etag_value, str) and etag_value:
                if use_disk_etag:
                    self._store_etag_entry(url, etag_value, result)
                else:
                    self._etag_cache.pop(url, None)
                    self._etag_cache[url] = (etag_value, copy.deepcopy(result))
                    if len(self._etag_cache) > _ETAG_MEMORY_MAX_ENTRIES:
                        # Long-lived processes cache every GET; drop the least recently stored.
                        self._etag_cache.pop(next(iter(self._etag_cache)))

        if return_link_header:
            return result, link_header
        return result

    def _paginate(
        self,
        path: str,
        *,
        repo: str | None = None,
        etag: bool | None = None,
        items_key: str | None = None,
        max_items: int | None = None,
    ) -> list[Any]:
        items: list[Any] = []
        url: str | None = path if path.startswith("http") else None
        while True:
            if url:
                chunk, link = self._request(
                    "GET", url, return_link_header=True, etag=etag
                )
            else:
                chunk, link = self._request(
                    "GET", path, repo=repo, return_link_header=True, etag=etag
                )
            if items_key is not None and isinstance(chunk, dict):
                items.extend(chunk.get(items_key) or [])
            elif isinstance(chunk, list):
                items.extend(chunk)
            elif chunk is not None:
                items.append(chunk)
            if max_items is not None and len(items) >= max_items:
                break
            next_url = _parse_link_next(link if isinstance(link, str) else None)
            if not next_url:
                break
            url = next_url
        return items

    def _issue_comments_raw(self, number: int) -> list[dict]:
        return self._paginate(
            f"/repos/{self._owner}/{self._repo}/issues/{number}/comments?per_page=100"
        )

    def issue_get(self, number: int, fields: list[str] | None = None) -> dict:
        raw = self._request("GET", f"/repos/{self._owner}/{self._repo}/issues/{number}")
        if fields is None:
            return cast(dict[str, Any], raw)

        out: dict[str, Any] = {}
        for field in fields:
            if field == "comments":
                out["comments"] = [
                    {
                        "body": c.get("body", ""),
                        "author": {"login": (c.get("user") or {}).get("login", "")},
                        "createdAt": c.get("created_at", ""),
                    }
                    for c in self._issue_comments_raw(number)
                ]
            elif field == "labels":
                out["labels"] = [
                    {"name": label.get("name", "")} for label in raw.get("labels", [])
                ]
            elif field == "milestone":
                ms = raw.get("milestone")
                out["milestone"] = (
                    {
                        "number": ms.get("number"),
                        "title": ms.get("title"),
                    }
                    if ms
                    else None
                )
            elif field == "state":
                out["state"] = raw.get("state", "").upper()
            elif field == "sub_issues_summary":
                summary = raw.get("sub_issues_summary")
                out["sub_issues_summary"] = (
                    summary
                    if isinstance(summary, dict)
                    else {"total": 0, "completed": 0, "percent_completed": 0}
                )
            elif field == "state_reason":
                state = str(raw.get("state", "")).lower()
                if state == "open":
                    out["state_reason"] = None
                else:
                    out["state_reason"] = raw.get("state_reason")
            elif field == "stateReason":
                state = str(raw.get("state", "")).lower()
                if state == "open":
                    out["stateReason"] = None
                else:
                    sr = raw.get("state_reason")
                    out["stateReason"] = str(sr).upper() if sr else None
            elif field == "closed":
                out["closed"] = str(raw.get("state", "")).lower() == "closed"
            elif field == "closedAt":
                out["closedAt"] = raw.get("closed_at")
            elif field == "createdAt":
                out["createdAt"] = raw.get("created_at")
            elif field == "updatedAt":
                out["updatedAt"] = raw.get("updated_at")
            elif field == "author":
                out["author"] = {
                    "login": (raw.get("user") or {}).get("login", ""),
                }
            elif field == "assignees":
                out["assignees"] = [
                    {"login": (a or {}).get("login", "")}
                    for a in raw.get("assignees") or []
                ]
            elif field == "url":
                out["url"] = raw.get("html_url")
            else:
                out[field] = raw.get(field)
        return out

    def pr_update(
        self,
        number: int,
        *,
        title: str | None = None,
        body: str | None = None,
    ) -> None:
        patch: dict[str, Any] = {}
        if title is not None:
            patch["title"] = title
        if body is not None:
            patch["body"] = body
        if patch:
            self._request(
                "PATCH",
                f"/repos/{self._owner}/{self._repo}/pulls/{number}",
                body=patch,
            )

    def issue_update(
        self,
        number: int,
        *,
        title: str | None = None,
        body: str | None = None,
        labels_add: list[str] | None = None,
        labels_remove: list[str] | None = None,
        milestone: int | None = None,
    ) -> None:
        patch: dict[str, Any] = {}
        if title is not None:
            patch["title"] = title
        if body is not None:
            patch["body"] = body
        if milestone is not None:
            patch["milestone"] = milestone
        if patch:
            self._request(
                "PATCH",
                f"/repos/{self._owner}/{self._repo}/issues/{number}",
                body=patch,
            )
        if labels_remove or labels_add:
            self._converge_labels(number, labels_add or [], labels_remove or [])

    def _converge_labels(
        self,
        number: int,
        labels_add: list[str],
        labels_remove: list[str],
        *,
        attempts: int = 2,
    ) -> None:
        """Converge a label transition idempotently.

        POST + DELETE is not atomic. The add is sent first so the Issue briefly carries both
        the old and new labels rather than neither, and a failed POST leaves the old label
        in place. A label listed in both labels_add and labels_remove is never deleted.
        On a lost response (NetworkError) the current labels are re-fetched and only the
        remaining work is re-run. The "applied on the server but the response was not
        received" case is absorbed by the re-fetch. A DELETE 404 (already gone) counts as success.
        """
        add = list(labels_add)
        remove = [label for label in labels_remove if label not in add]
        last_exc: Exception | None = None
        for _ in range(attempts):
            try:
                if add:
                    self._request(
                        "POST",
                        f"/repos/{self._owner}/{self._repo}/issues/{number}/labels",
                        body=add,
                        replay_safe=True,
                    )
                for label in remove:
                    enc = urllib.parse.quote(label, safe="")
                    try:
                        self._request(
                            "DELETE",
                            f"/repos/{self._owner}/{self._repo}/issues/{number}/labels/{enc}",
                        )
                    except GitHubApiError as exc:
                        if exc.status_code == 404:
                            continue
                        raise
                return
            except NetworkError as exc:
                last_exc = exc
                current = {
                    lbl["name"] for lbl in self.issue_get(number, fields=["labels"])["labels"]
                }
                remove = [label for label in remove if label in current]
                add = [label for label in add if label not in current]
                if not remove and not add:
                    return
        assert last_exc is not None
        raise last_exc

    def issue_comment(self, number: int, body: str) -> dict:
        return cast(
            dict[str, Any],
            self._request(
                "POST",
                f"/repos/{self._owner}/{self._repo}/issues/{number}/comments",
                body={"body": body},
            ),
        )

    def issue_comment_update(self, number: int, comment_id: int, body: str) -> dict:
        """Replace the body of comment ``comment_id``.

        GitHub addresses a comment by id alone; ``number`` is accepted for
        ForgePort compatibility and is not sent.
        """
        del number
        return cast(
            dict[str, Any],
            self._request(
                "PATCH",
                f"/repos/{self._owner}/{self._repo}/issues/comments/{comment_id}",
                body={"body": body},
            ),
        )

    def issue_comment_delete(self, number: int, comment_id: int) -> None:
        """Delete comment ``comment_id``.

        GitHub addresses a comment by id alone; ``number`` is accepted for
        ForgePort compatibility and is not sent.
        """
        del number
        self._request(
            "DELETE",
            f"/repos/{self._owner}/{self._repo}/issues/comments/{comment_id}",
        )

    def issue_close(self, number: int, *, reason: str = "completed") -> None:
        if reason not in ISSUE_CLOSE_REASONS:
            raise ConfigError(
                f"invalid issue close reason {reason!r}; "
                f"expected one of {ISSUE_CLOSE_REASONS}",
                code="FORGE_CLOSE_REASON_INVALID",
                hint=f"use one of {sorted(ISSUE_CLOSE_REASONS)}",
            )
        self._request(
            "PATCH",
            f"/repos/{self._owner}/{self._repo}/issues/{number}",
            body={"state": "closed", "state_reason": reason},
        )

    def reopen_issue(self, number: int) -> None:
        self._request(
            "PATCH",
            f"/repos/{self._owner}/{self._repo}/issues/{number}",
            body={"state": "open"},
        )

    def issue_create(
        self,
        title: str,
        body: str,
        *,
        labels: list[str] | None = None,
        milestone: int | None = None,
    ) -> int:
        payload: dict[str, Any] = {"title": title, "body": body}
        if labels:
            payload["labels"] = labels
        if milestone is not None:
            payload["milestone"] = milestone
        result = self._request(
            "POST", f"/repos/{self._owner}/{self._repo}/issues", body=payload
        )
        return int(result["number"])

    def issue_timeline(self, number: int) -> list[dict]:
        return self._paginate(
            f"/repos/{self._owner}/{self._repo}/issues/{number}/timeline"
        )

    def pr_list(
        self,
        *,
        head: str | None = None,
        state: str | None = None,
        search: str | None = None,
        repo: str | None = None,
        limit: int | None = None,
    ) -> list[dict]:
        owner, repo_name = _resolve_repo(repo) if repo else (self._owner, self._repo)
        per_page = min(limit, 100) if limit is not None else 100
        qparams: dict[str, str] = {"per_page": str(per_page), "state": state or "open"}
        if head:
            qparams["head"] = head if ":" in head else f"{owner}:{head}"
        path = f"/repos/{owner}/{repo_name}/pulls?{urllib.parse.urlencode(qparams)}"
        pulls = self._paginate(path, repo=repo, max_items=limit)
        if search:
            q = search.lower()
            pulls = [
                p
                for p in pulls
                if q in (p.get("title") or "").lower()
                or q in (p.get("head", {}).get("ref") or "").lower()
                or q.replace("head:", "") in (p.get("head", {}).get("ref") or "").lower()
            ]
        if limit is not None:
            pulls = pulls[:limit]
        return self._normalize_prs(pulls, owner, repo_name)

    def _normalize_prs(self, pulls: list[dict], owner: str, repo: str) -> list[dict]:
        out = []
        for p in pulls:
            out.append(
                {
                    "number": p.get("number"),
                    "title": p.get("title"),
                    "url": p.get("html_url"),
                    "state": (p.get("state") or "").upper(),
                    "headRefName": (p.get("head") or {}).get("ref"),
                    "mergeStateStatus": p.get("mergeable_state", "").upper()
                    if p.get("mergeable_state")
                    else "UNKNOWN",
                    "mergeable": "MERGEABLE"
                    if p.get("mergeable") is True
                    else ("CONFLICTING" if p.get("mergeable") is False else "UNKNOWN"),
                    "additions": p.get("additions"),
                    "deletions": p.get("deletions"),
                }
            )
        return out

    def pr_get(self, number: int, *, repo: str | None = None) -> dict:
        owner, repo_name = _resolve_repo(repo) if repo else (self._owner, self._repo)
        p = self._request(
            "GET", f"/repos/{owner}/{repo_name}/pulls/{number}", repo=repo
        )
        files = self._paginate(
            f"/repos/{owner}/{repo_name}/pulls/{number}/files?per_page=100", repo=repo
        )

        p_additions = p.get("additions")
        p_deletions = p.get("deletions")
        p_changed_files = p.get("changed_files")

        additions = p_additions if isinstance(p_additions, int) else sum(
            f.get("additions", 0) for f in files
        )
        deletions = p_deletions if isinstance(p_deletions, int) else sum(
            f.get("deletions", 0) for f in files
        )
        changed_files = p_changed_files if isinstance(p_changed_files, int) else len(files)

        if isinstance(p_changed_files, int) and len(files) != p_changed_files:
            logger.warning(
                "pr_get #%s: fetched %d files but changed_files=%d"
                " (files list may be truncated); check the full file list on GitHub",
                number,
                len(files),
                p_changed_files,
            )

        merged_at = p.get("merged_at")
        if merged_at:
            state = "MERGED"
        else:
            state = (p.get("state") or "").upper()

        merge_commit: dict[str, str] | None = None
        if merged_at:
            sha = p.get("merge_commit_sha")
            if sha:
                merge_commit = {"oid": str(sha)}

        merged_by = p.get("merged_by")
        head_obj = p.get("head") if isinstance(p.get("head"), dict) else {}
        base_obj = p.get("base") if isinstance(p.get("base"), dict) else {}

        return {
            "number": p.get("number"),
            "title": p.get("title"),
            "body": p.get("body"),
            "state": state,
            "url": p.get("html_url"),
            "headRefName": head_obj.get("ref"),
            "baseRefName": base_obj.get("ref"),
            "baseRefOid": base_obj.get("sha"),
            "headRefOid": head_obj.get("sha"),
            "isDraft": bool(p.get("draft")),
            "additions": additions,
            "deletions": deletions,
            "changedFiles": changed_files,
            "files": files,
            "mergeStateStatus": (p.get("mergeable_state") or "UNKNOWN").upper(),
            "mergeable": "MERGEABLE"
            if p.get("mergeable") is True
            else ("CONFLICTING" if p.get("mergeable") is False else "UNKNOWN"),
            "mergedAt": merged_at,
            "mergeCommit": merge_commit,
            "mergedBy": (
                {"login": merged_by.get("login", "")}
                if isinstance(merged_by, dict)
                else None
            ),
            "closed": str(p.get("state") or "").lower() == "closed",
            "closedAt": p.get("closed_at"),
            "createdAt": p.get("created_at"),
            "updatedAt": p.get("updated_at"),
            "author": {
                "login": (p.get("user") or {}).get("login", ""),
            },
            "assignees": [
                {"login": (a or {}).get("login", "")}
                for a in p.get("assignees") or []
            ],
            "labels": [
                {"name": lbl.get("name", "")}
                for lbl in p.get("labels") or []
                if isinstance(lbl, dict)
            ],
            "reviewDecision": "",
            "statusCheckRollup": [],
        }

    def pr_diff(self, number: int, *, repo: str | None = None) -> str:
        owner, repo_name = _resolve_repo(repo) if repo else (self._owner, self._repo)
        return cast(
            str,
            self._request(
                "GET",
                f"/repos/{owner}/{repo_name}/pulls/{number}",
                accept="application/vnd.github.diff",
                raw=True,
                repo=repo,
            ),
        )

    def pr_create(
        self,
        base: str,
        head: str,
        title: str,
        body: str,
        *,
        repo: str | None = None,
    ) -> str:
        owner, repo_name = _resolve_repo(repo) if repo else (self._owner, self._repo)
        if ":" not in head:
            head = f"{owner}:{head}"
        result = self._request(
            "POST",
            f"/repos/{owner}/{repo_name}/pulls",
            body={"title": title, "body": body, "head": head, "base": base},
            repo=repo,
        )
        return str(result.get("html_url", ""))

    def pr_merge(
        self,
        number: int,
        *,
        method: str = "merge",
        delete_branch: bool = True,
        repo: str | None = None,
    ) -> None:
        owner, repo_name = _resolve_repo(repo) if repo else (self._owner, self._repo)
        self._request(
            "PUT",
            f"/repos/{owner}/{repo_name}/pulls/{number}/merge",
            body={"merge_method": method},
            repo=repo,
        )
        if delete_branch:
            pr = self._request(
                "GET", f"/repos/{owner}/{repo_name}/pulls/{number}", repo=repo
            )
            head = pr.get("head") or {}
            ref = head.get("ref")
            head_full = (head.get("repo") or {}).get("full_name")
            base_full = f"{owner}/{repo_name}"
            if ref and not (isinstance(head_full, str) and head_full.lower() == base_full.lower()):
                logger.info(
                    "pr_merge #%s: not deleting branch %s: head repository %s is not %s",
                    number,
                    ref,
                    head_full,
                    base_full,
                )
            elif ref:
                try:
                    self._request(
                        "DELETE",
                        f"/repos/{owner}/{repo_name}/git/refs/heads/{ref}",
                        repo=repo,
                    )
                except GitHubApiError as exc:
                    logger.warning(
                        "pr_merge #%s: failed to delete branch %s: %s"
                        "; delete the branch by hand",
                        number,
                        ref,
                        exc,
                    )

    def pr_checks(self, number: int, *, repo: str | None = None) -> list[dict]:
        owner, repo_name = _resolve_repo(repo) if repo else (self._owner, self._repo)
        pr = self._request(
            "GET", f"/repos/{owner}/{repo_name}/pulls/{number}", repo=repo
        )
        sha = pr.get("head", {}).get("sha")
        if not sha:
            return []
        try:
            return cast(
                list[dict[str, Any]],
                self._paginate(
                    f"/repos/{owner}/{repo_name}/commits/{sha}/check-runs?per_page=100",
                    repo=repo,
                    items_key="check_runs",
                ),
            )
        except PermissionDeniedError:
            # Fine-grained access tokens cannot be granted the Checks
            # permission. Fall back to the GitHub Actions runs for the head commit.
            runs = self._paginate(
                f"/repos/{owner}/{repo_name}/actions/runs?head_sha={sha}&per_page=100",
                repo=repo,
                items_key="workflow_runs",
            )
            return [
                {
                    "name": run.get("name"),
                    "status": run.get("status"),
                    "conclusion": run.get("conclusion"),
                    "html_url": run.get("html_url"),
                }
                for run in runs
            ]

    def pr_ready(self, number: int, *, repo: str | None = None) -> None:
        owner, repo_name = _resolve_repo(repo) if repo else (self._owner, self._repo)
        pr = self._request(
            "GET", f"/repos/{owner}/{repo_name}/pulls/{number}", repo=repo
        )
        node_id = pr.get("node_id")
        if not node_id:
            raise GitHubGraphQLError(
                f"PR #{number}: node_id not found",
                code="GITHUB_NODE_ID_MISSING",
                hint=f"check that PR #{number} exists in {owner}/{repo_name} and the token can read it",
            )
        mutation = """
        mutation($id: ID!) {
          markPullRequestReadyForReview(input: {pullRequestId: $id}) {
            pullRequest { isDraft }
          }
        }
        """
        payload = json.dumps({"query": mutation, "variables": {"id": node_id}}).encode()
        req = urllib.request.Request(
            self._graphql_url,
            data=payload,
            method="POST",
            headers={
                **self._headers(),
                "Content-Type": "application/json",
            },
        )
        with _urlopen(req, timeout=60) as resp:
            result = json.loads(resp.read().decode())
        if result.get("errors"):
            raise GitHubGraphQLError(f"GraphQL error: {result['errors']}", status_code=200)

    def graphql(self, query: str, variables: dict | None = None) -> dict:
        """POST a GraphQL query and return its ``data`` dict.

        Shares auth headers, transient retries and rate-limit handling with
        ``_request``. A non-empty ``errors`` field raises ``GitHubApiError``.
        Queries share transient retries and rate-limit handling with ``_request``;
        mutations are not repeated after a failure with an unknown outcome.
        """
        result = self._request(
            "POST",
            self._graphql_url,
            body={"query": query, "variables": variables or {}},
            replay_safe=not _is_graphql_mutation(query),
        )
        if not isinstance(result, dict):
            return {}
        errors = result.get("errors")
        if errors:
            raise GitHubApiError(f"GraphQL error: {errors}", status_code=200)
        data = result.get("data")
        return data if isinstance(data, dict) else {}

    def run_get(self, run_id: int, *, repo: str | None = None) -> dict:
        owner, repo_name = _resolve_repo(repo) if repo else (self._owner, self._repo)
        return cast(
            dict[str, Any],
            self._request(
                "GET",
                f"/repos/{owner}/{repo_name}/actions/runs/{run_id}",
                repo=repo,
            ),
        )

    def run_logs_failed(self, run_id: int, *, repo: str | None = None) -> str:
        owner, repo_name = _resolve_repo(repo) if repo else (self._owner, self._repo)
        jobs = self._paginate(
            f"/repos/{owner}/{repo_name}/actions/runs/{run_id}/jobs?per_page=100",
            repo=repo,
            items_key="jobs",
        )
        failed = [j for j in jobs if j.get("conclusion") == "failure"]
        if not failed:
            return ""

        zip_url = f"{self._api_base}/repos/{owner}/{repo_name}/actions/runs/{run_id}/logs"
        req = urllib.request.Request(zip_url, headers=self._headers())
        with _urlopen(req, timeout=120) as resp:
            zdata = resp.read()

        texts: list[str] = []
        with zipfile.ZipFile(io.BytesIO(zdata)) as zf:
            for job in failed:
                name = job.get("name", "")
                for info in zf.infolist():
                    if name.replace("/", "-") in info.filename or name in info.filename:
                        texts.append(zf.read(info).decode("utf-8", errors="replace"))
        return "\n".join(texts)

    def run_rerun_failed(self, run_id: int, *, repo: str | None = None) -> None:
        owner, repo_name = _resolve_repo(repo) if repo else (self._owner, self._repo)
        self._request(
            "POST",
            f"/repos/{owner}/{repo_name}/actions/runs/{run_id}/rerun-failed-jobs",
            repo=repo,
        )

    def milestone_list(self) -> list[dict]:
        return self._paginate(
            f"/repos/{self._owner}/{self._repo}/milestones?state=all&per_page=100"
        )

    def milestone_create(self, title: str, description: str = "") -> int:
        result = self._request(
            "POST",
            f"/repos/{self._owner}/{self._repo}/milestones",
            body={"title": title, "description": description},
        )
        return int(result["number"])

    def repo_exists(self, repo: str | None = None) -> bool:
        owner, repo_name = _resolve_repo(repo)
        try:
            self._request("GET", f"/repos/{owner}/{repo_name}", repo=repo)
            return True
        except GitHubApiError as exc:
            if exc.status_code == 404:
                return False
            raise

    def api_request(
        self,
        path: str,
        *,
        method: str = "GET",
        fields: dict[str, str] | None = None,
        repo: str | None = None,
        paginate: bool = False,
    ) -> Any:
        owner, repo_name = _resolve_repo(repo) if repo else (self._owner, self._repo)
        api_path = _api_path(path, owner, repo_name)
        if paginate and method.upper() == "GET":
            return self._paginate(api_path)
        body = dict(fields) if fields else None
        return self._request(method, api_path, body=body, repo=repo)

    # --- Sub-issues (REST) ---

    def add_sub_issue(self, parent_number: int, child_id: int) -> dict | None:
        """Link ``child_id`` (Issue ``id``, not ``number``) under ``parent_number``.

        201 → parent issue JSON. 422 (duplicate / already has a parent) is treated
        as idempotent success and returns ``None``. 403 is re-raised with a hint
        that ``child_id`` must be the Issue ``id`` field (passing ``number`` yields
        a misleading GitHub 403).
        """
        path = f"/repos/{self._owner}/{self._repo}/issues/{parent_number}/sub_issues"
        try:
            return cast(
                dict[str, Any],
                self._request("POST", path, body={"sub_issue_id": child_id}),
            )
        except GitHubApiError as exc:
            if exc.status_code == 422:
                return None
            if isinstance(exc, PermissionDeniedError):
                raise PermissionDeniedError(
                    f"{exc}; child_id must be the Issue id field, not number "
                    f"(got child_id={child_id})",
                    status_code=403,
                ) from exc
            raise

    def list_sub_issues(self, parent_number: int) -> list[dict]:
        """Paginated GET ``.../issues/{parent}/sub_issues``."""
        path = f"/repos/{self._owner}/{self._repo}/issues/{parent_number}/sub_issues"
        return cast(list[dict[str, Any]], self._paginate(path))

    def remove_sub_issue(self, parent_number: int, child_id: int) -> dict | None:
        """Unlink sub-issue via DELETE ``.../issues/{parent}/sub_issue`` (singular)."""
        path = f"/repos/{self._owner}/{self._repo}/issues/{parent_number}/sub_issue"
        return cast(
            dict[str, Any] | None,
            self._request("DELETE", path, body={"sub_issue_id": child_id}),
        )

    def sub_issues_summary(self, parent_number: int) -> dict:
        """Extract ``sub_issues_summary`` from the parent issue; zeros if unlinked."""
        raw = self.issue_get(parent_number)
        summary = raw.get("sub_issues_summary")
        if isinstance(summary, dict):
            return {
                "total": int(summary.get("total", 0) or 0),
                "completed": int(summary.get("completed", 0) or 0),
                "percent_completed": int(summary.get("percent_completed", 0) or 0),
            }
        return {"total": 0, "completed": 0, "percent_completed": 0}

    def list_issues(self, label: str, state: str = "open") -> list[dict]:
        qs = urllib.parse.urlencode({"labels": label, "state": state, "per_page": "100"})
        return cast(
            list[dict[str, Any]],
            self._paginate(f"/repos/{self._owner}/{self._repo}/issues?{qs}"),
        )

    def list_all_issues(self, state: str = "open") -> list[dict]:
        qs = urllib.parse.urlencode({"state": state, "per_page": "100"})
        path = f"/repos/{self._owner}/{self._repo}/issues?{qs}"
        return cast(list[dict[str, Any]], self._paginate(path, etag=True))

    def get_issue_comments(self, number: int) -> list[dict]:
        return [
            {
                "id": c.get("id"),
                "author": (c.get("user") or {}).get("login", ""),
                "created_at": c.get("created_at", ""),
                "body": c.get("body", ""),
            }
            for c in self._issue_comments_raw(number)
        ]

    def update_label(self, number: int, remove: str, add: str) -> None:
        self.issue_update(number, labels_remove=[remove], labels_add=[add])

    def remove_label(self, number: int, label: str) -> None:
        self.issue_update(number, labels_remove=[label])

    def dispatch_event(self, event_type: str, payload: dict | None = None) -> None:
        self._request(
            "POST",
            f"/repos/{self._owner}/{self._repo}/dispatches",
            body={"event_type": event_type, "client_payload": payload or {}},
        )

    def get_rate_limit(self) -> dict | None:
        return cast(dict[str, Any], self._request("GET", "/rate_limit"))


def create_github_clients(
    *,
    token: str | None = None,
    rate_limit_max_wait_sec: int | None = None,
) -> list[ForgePort]:
    """Create a list of clients, one per entry of ``repositories`` in ``.ghdag/config.yml``."""
    token_value = _resolve_token(token)
    return [
        GitHubClient(
            token=token_value,
            repo=f"{owner}/{repo}",
            rate_limit_max_wait_sec=rate_limit_max_wait_sec,
        )
        for owner, repo in _resolve_repos()
    ]
