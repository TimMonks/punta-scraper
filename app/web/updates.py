"""Build metadata, GitHub release notes and Watchtower update helpers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import html
import json
import logging
import os
import re
import threading
import time
from urllib.parse import urlparse

from markupsafe import Markup
import requests

log = logging.getLogger(__name__)

REPO_SLUG = "TimMonks/punta-scraper"
REPO_WEB_URL = f"https://github.com/{REPO_SLUG}"
RELEASES_API_URL = f"https://api.github.com/repos/{REPO_SLUG}/releases?per_page=30"
DEFAULT_WATCHTOWER_URL = "http://watchtower:8080/v1/update"
DEFAULT_WATCHTOWER_TOKEN_FILE = "/run/secrets/watchtower_token"
HTTP_TIMEOUT_SECONDS = 10
MAX_RELEASES_BYTES = 1024 * 1024  # 1 MiB
RELEASES_CACHE_TTL_SECONDS = 300  # 5 minutes

_NOTE_TOKEN_RE = re.compile(
    r"(?P<url>https://github\.com/TimMonks/punta-scraper/[^\s<>\"'`()\[\]]+)"
    r"|(?<![A-Za-z0-9_&#/])(?P<issue>#(?P<num>\d+))\b"
)


@dataclass(frozen=True)
class WatchtowerResult:
    ok: bool
    category: str
    message: str
    status_code: int | None = None


def build_info() -> dict[str, str]:
    """Return running image version and revision from environment variables."""
    version = (os.environ.get("APP_VERSION") or "").strip() or "dev"
    revision = (os.environ.get("APP_REVISION") or "").strip() or "dev"
    short_revision = revision[:7] if revision != "dev" else "dev"
    return {
        "version": version,
        "revision": revision,
        "short_revision": short_revision,
    }


def _read_secret_file(path: str) -> str:
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except FileNotFoundError:
        return ""
    except OSError as exc:
        log.warning("Could not read secret file %s: %s", path, exc)
        return ""


def read_github_token() -> str:
    """Return optional GitHub API token from GITHUB_TOKEN_FILE or GITHUB_TOKEN."""
    token_file = (os.environ.get("GITHUB_TOKEN_FILE") or "").strip()
    if token_file:
        token = _read_secret_file(token_file)
        if token:
            return token
    return (os.environ.get("GITHUB_TOKEN") or "").strip()


def read_watchtower_token() -> str:
    """Return Watchtower token from WATCHTOWER_TOKEN_FILE (default secret path) or WATCHTOWER_TOKEN."""
    token_file = (os.environ.get("WATCHTOWER_TOKEN_FILE") or "").strip() or DEFAULT_WATCHTOWER_TOKEN_FILE
    token = _read_secret_file(token_file)
    if token:
        return token
    return (os.environ.get("WATCHTOWER_TOKEN") or "").strip()


def watchtower_url() -> str:
    """Return configured Watchtower update endpoint URL."""
    return (os.environ.get("WATCHTOWER_URL") or "").strip() or DEFAULT_WATCHTOWER_URL


def render_release_notes(text: str | None) -> Markup:
    """HTML-escape release notes and link #N references and repository GitHub URLs safely."""
    raw = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        return Markup("")

    parts: list[str] = []
    pos = 0
    for match in _NOTE_TOKEN_RE.finditer(raw):
        parts.append(html.escape(raw[pos:match.start()], quote=True))
        url_match = match.group("url")
        if url_match:
            stripped = url_match.rstrip(".,;:")
            suffix = url_match[len(stripped):]
            safe_url = html.escape(stripped, quote=True)
            parts.append(
                f'<a href="{safe_url}" target="_blank" rel="noopener noreferrer">{safe_url}</a>'
            )
            if suffix:
                parts.append(html.escape(suffix, quote=True))
        else:
            num = match.group("num")
            href = f"{REPO_WEB_URL}/issues/{num}"
            parts.append(
                f'<a href="{href}" target="_blank" rel="noopener noreferrer">#{num}</a>'
            )
        pos = match.end()

    parts.append(html.escape(raw[pos:], quote=True))
    rendered = "".join(parts).replace("\n", "<br>\n")
    return Markup(rendered)


def _safe_repo_url(url: object) -> str:
    if isinstance(url, str) and url.startswith(f"{REPO_WEB_URL}/"):
        return url
    return ""


def _format_published_date(raw_ts: object) -> str:
    if not isinstance(raw_ts, str) or not raw_ts:
        return ""
    return raw_ts[:10]


class Releases:
    """Thread-safe 5-minute TTL cache for published GitHub releases."""

    def __init__(
        self,
        api_url: str = RELEASES_API_URL,
        ttl_seconds: float = RELEASES_CACHE_TTL_SECONDS,
        timeout: float = HTTP_TIMEOUT_SECONDS,
        max_bytes: int = MAX_RELEASES_BYTES,
        http_get=None,
    ):
        self.api_url = api_url
        self.ttl_seconds = ttl_seconds
        self.timeout = timeout
        self.max_bytes = max_bytes
        self._http_get = http_get
        self._lock = threading.Lock()
        self._cached_at: float | None = None
        self._checked_at: str | None = None
        self._releases: list[dict] = []

    def get(self, force: bool = False) -> dict:
        """Return cached or freshly fetched releases."""
        now = time.monotonic()
        with self._lock:
            if (
                not force
                and self._cached_at is not None
                and (now - self._cached_at) < self.ttl_seconds
            ):
                return {
                    "releases": list(self._releases),
                    "error": None,
                    "checked_at": self._checked_at,
                    "cached": True,
                }

        releases, error = self._fetch()
        checked_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        with self._lock:
            if error is None:
                self._releases = releases
                self._cached_at = time.monotonic()
                self._checked_at = checked_at
                return {
                    "releases": list(self._releases),
                    "error": None,
                    "checked_at": self._checked_at,
                    "cached": False,
                }
            return {
                "releases": list(self._releases),
                "error": error,
                "checked_at": self._checked_at,
                "cached": False,
            }

    def _fetch(self) -> tuple[list[dict], str | None]:
        parsed = urlparse(self.api_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return [], "Invalid GitHub releases URL."

        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "punta-scraper",
        }
        token = read_github_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"

        getter = self._http_get or requests.get
        try:
            resp = getter(
                self.api_url,
                headers=headers,
                timeout=self.timeout,
                allow_redirects=False,
                stream=True,
            )
        except requests.Timeout:
            return [], "Timed out contacting GitHub releases API."
        except requests.RequestException as exc:
            log.warning("GitHub releases fetch failed: %s", exc)
            return [], "Could not reach GitHub releases API."

        try:
            if 300 <= resp.status_code < 400:
                return [], f"GitHub releases API returned unexpected redirect (HTTP {resp.status_code})."
            if resp.status_code != 200:
                return [], f"GitHub releases API returned HTTP {resp.status_code}."

            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=16384):
                if not chunk:
                    continue
                total += len(chunk)
                if total > self.max_bytes:
                    return [], "GitHub releases response exceeded the 1 MiB limit."
                chunks.append(chunk)
        finally:
            close = getattr(resp, "close", None)
            if callable(close):
                close()

        try:
            payload = json.loads(b"".join(chunks).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return [], "GitHub releases API returned invalid JSON."

        if not isinstance(payload, list):
            return [], "GitHub releases API returned an unexpected payload."

        items: list[dict] = []
        for entry in payload:
            if not isinstance(entry, dict) or entry.get("draft"):
                continue
            tag_name = str(entry.get("tag_name") or "").strip()
            name = str(entry.get("name") or tag_name).strip()
            items.append({
                "tag_name": tag_name,
                "name": name,
                "published_at": str(entry.get("published_at") or ""),
                "published_date": _format_published_date(entry.get("published_at")),
                "html_url": _safe_repo_url(entry.get("html_url")),
                "prerelease": bool(entry.get("prerelease")),
                "body_html": render_release_notes(entry.get("body")),
            })
        return items, None


def trigger_watchtower(
    token: str | None = None,
    url: str | None = None,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    http_get=None,
) -> WatchtowerResult:
    """Trigger Watchtower's HTTP update endpoint using the configured Bearer token."""
    resolved_token = read_watchtower_token() if token is None else token
    resolved_token = (resolved_token or "").strip()
    if not resolved_token:
        return WatchtowerResult(
            ok=False,
            category="error",
            message=(
                "Watchtower token is missing. Configure WATCHTOWER_TOKEN_FILE "
                "or WATCHTOWER_TOKEN before triggering an update."
            ),
        )

    resolved_url = watchtower_url() if url is None else (url or "").strip()
    parsed = urlparse(resolved_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return WatchtowerResult(
            ok=False,
            category="error",
            message="Invalid Watchtower URL: only http and https URLs are permitted.",
        )

    getter = http_get or requests.get
    try:
        resp = getter(
            resolved_url,
            headers={"Authorization": f"Bearer {resolved_token}"},
            timeout=timeout,
            allow_redirects=False,
        )
    except (requests.Timeout, requests.exceptions.ConnectionError, requests.exceptions.ChunkedEncodingError):
        return WatchtowerResult(
            ok=True,
            category="success",
            message=(
                "Watchtower connection timed out or closed while updating; "
                "an update may already be in progress. Reload shortly to confirm the running version."
            ),
        )
    except requests.RequestException:
        return WatchtowerResult(
            ok=False,
            category="error",
            message="Watchtower request failed.",
        )

    try:
        status = resp.status_code
    finally:
        close = getattr(resp, "close", None)
        if callable(close):
            close()

    if 200 <= status < 300:
        return WatchtowerResult(
            ok=True,
            category="success",
            message="Watchtower update check triggered successfully.",
            status_code=status,
        )
    if 300 <= status < 400:
        return WatchtowerResult(
            ok=False,
            category="error",
            message=f"Watchtower returned an unexpected redirect (HTTP {status}).",
            status_code=status,
        )
    if status in (401, 403):
        return WatchtowerResult(
            ok=False,
            category="error",
            message=f"Watchtower rejected the configured token (HTTP {status}).",
            status_code=status,
        )
    return WatchtowerResult(
        ok=False,
        category="error",
        message=f"Watchtower returned HTTP {status}.",
        status_code=status,
    )
