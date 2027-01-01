"""Regression tests for /about, Watchtower update trigger, and OCI image labels."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

from app.web.app import create_app
from app.web.updates import (
    DEFAULT_WATCHTOWER_URL,
    REPO_WEB_URL,
    Releases,
    build_info,
    read_watchtower_token,
    render_release_notes,
    trigger_watchtower,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


class _StubConfig:
    ha_addon = False

    def __init__(self, secret_key: str = "x" * 64):
        self._secret_key = secret_key

    def get(self, *keys, default=None):
        if keys == ("secret_key",):
            return self._secret_key
        return default

    def get_stations(self):
        return []


class _StubDigiSnow:
    connected = True


class _StubPublisher:
    connected = True
    config_error = None
    _station_cache = {}


class _FakeResponse:
    def __init__(self, status_code: int = 200, body: bytes = b"[]"):
        self.status_code = status_code
        self._body = body
        self.closed = False

    def iter_content(self, chunk_size: int = 16384):
        for offset in range(0, len(self._body), chunk_size):
            yield self._body[offset : offset + chunk_size]

    def close(self):
        self.closed = True


def _make_app(releases: Releases | None = None):
    app = create_app(_StubConfig(), _StubDigiSnow(), _StubPublisher(), None)
    app.config["TESTING"] = True
    if releases is not None:
        app.config["RELEASES"] = releases
    return app


def _login(client):
    with client.session_transaction() as sess:
        sess["authenticated"] = True


# --- Auth, 404, favicon, and navbar visibility ---


def test_about_redirects_anonymous_and_bearer_to_login():
    app = _make_app(Releases(http_get=lambda *a, **kw: _FakeResponse(200, b"[]")))
    client = app.test_client()

    anon = client.get("/about", follow_redirects=False)
    assert anon.status_code == 302
    assert anon.headers["Location"].endswith("/login")

    bearer = client.get(
        "/about",
        headers={"Authorization": "Bearer some-arbitrary-token"},
        follow_redirects=False,
    )
    assert bearer.status_code == 302
    assert bearer.headers["Location"].endswith("/login")

    missing = client.get("/check-app-no-such-page", follow_redirects=False)
    assert missing.status_code == 404


def test_about_post_routes_redirect_anonymous_to_login():
    app = _make_app(Releases(http_get=lambda *a, **kw: _FakeResponse(200, b"[]")))
    client = app.test_client()

    for path in ("/about/check", "/about/update"):
        resp = client.post(
            path,
            headers={"Origin": "http://localhost"},
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/login")


def test_about_nav_link_only_rendered_when_authenticated():
    app = _make_app(Releases(http_get=lambda *a, **kw: _FakeResponse(200, b"[]")))
    client = app.test_client()

    anon_html = client.get("/").get_data(as_text=True)
    assert 'href="/about"' not in anon_html

    _login(client)
    auth_html = client.get("/").get_data(as_text=True)
    assert 'href="/about"' in auth_html


def test_favicon_served_anonymously_as_svg():
    app = _make_app(Releases(http_get=lambda *a, **kw: _FakeResponse(200, b"[]")))
    client = app.test_client()

    resp = client.get("/static/favicon.svg")
    assert resp.status_code == 200
    assert resp.mimetype == "image/svg+xml"
    assert b"<svg" in resp.data


# --- Authenticated /about rendering & HTML escaping ---


def test_about_renders_version_revision_watchtower_and_escaped_releases(monkeypatch):
    monkeypatch.setenv("APP_VERSION", "1.4.0+abc1234")
    monkeypatch.setenv("APP_REVISION", "abc1234def5678901234567890abcdef12345678")
    monkeypatch.delenv("WATCHTOWER_TOKEN", raising=False)
    monkeypatch.setenv("WATCHTOWER_TOKEN_FILE", "/nonexistent/watchtower_token")

    payload = json.dumps([
        {
            "tag_name": "v1.4.0",
            "name": "v1.4.0",
            "published_at": "2026-12-20T10:00:00Z",
            "html_url": f"{REPO_WEB_URL}/releases/tag/v1.4.0",
            "prerelease": False,
            "draft": False,
            "body": (
                "Fixes #36 <script>alert(1)</script>\n"
                f"Details: {REPO_WEB_URL}/pull/37.\n"
                "Do not link javascript:alert(2) or https://evil.example/x"
            ),
        },
        {
            "tag_name": "v1.4.1-draft",
            "draft": True,
            "body": "Hidden draft",
        },
    ]).encode("utf-8")

    app = _make_app(Releases(http_get=lambda *a, **kw: _FakeResponse(200, payload)))
    client = app.test_client()
    _login(client)

    resp = client.get("/about")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)

    assert "1.4.0+abc1234" in body
    assert "abc1234" in body
    assert "Watchtower token missing" in body
    assert 'action="/about/check"' in body
    assert 'action="/about/update"' in body
    assert "v1.4.0" in body
    assert "v1.4.1-draft" not in body
    assert "<script>alert(1)</script>" not in body
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert f'href="{REPO_WEB_URL}/issues/36"' in body
    assert f'href="{REPO_WEB_URL}/pull/37"' in body
    assert 'href="javascript:' not in body
    assert 'href="https://evil.example' not in body


def test_build_info_defaults_to_dev(monkeypatch):
    monkeypatch.delenv("APP_VERSION", raising=False)
    monkeypatch.delenv("APP_REVISION", raising=False)
    assert build_info() == {
        "version": "dev",
        "revision": "dev",
        "short_revision": "dev",
    }


def test_render_release_notes_escapes_html_and_links_only_repo_urls():
    html_out = str(
        render_release_notes(
            '<b>bold</b> #42 &amp; #43 '
            f'{REPO_WEB_URL}/issues/36" onclick="x() '
            "https://example.com/other"
        )
    )
    assert "<b>" not in html_out
    assert "&lt;b&gt;bold&lt;/b&gt;" in html_out
    assert f'<a href="{REPO_WEB_URL}/issues/42"' in html_out
    assert f'<a href="{REPO_WEB_URL}/issues/36"' in html_out
    assert 'onclick="x()"' not in html_out
    assert 'href="https://example.com/other"' not in html_out


# --- Releases cache, redirects, token, and 1 MiB cap ---


def test_releases_caches_and_honours_force_and_token_file(monkeypatch, tmp_path):
    token_file = tmp_path / "gh_token"
    token_file.write_text("ghp_test_secret_token\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_TOKEN_FILE", str(token_file))
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    calls = []

    def fake_get(url, headers=None, timeout=None, allow_redirects=None, stream=None):
        calls.append({
            "url": url,
            "headers": headers,
            "timeout": timeout,
            "allow_redirects": allow_redirects,
            "stream": stream,
        })
        return _FakeResponse(200, b"[]")

    rel = Releases(http_get=fake_get)
    first = rel.get(force=False)
    second = rel.get(force=False)
    third = rel.get(force=True)

    assert len(calls) == 2
    assert first["cached"] is False
    assert second["cached"] is True
    assert third["cached"] is False
    assert calls[0]["allow_redirects"] is False
    assert calls[0]["timeout"] == 10
    assert calls[0]["headers"]["Authorization"] == "Bearer ghp_test_secret_token"


def test_releases_rejects_redirect_and_oversized_body():
    redir = Releases(http_get=lambda *a, **kw: _FakeResponse(302, b""))
    res_redir = redir.get(force=True)
    assert res_redir["error"] is not None
    assert "redirect" in res_redir["error"].lower()

    oversized = Releases(
        max_bytes=64,
        http_get=lambda *a, **kw: _FakeResponse(200, b"[" + b" " * 100 + b"]"),
    )
    res_big = oversized.get(force=True)
    assert res_big["error"] is not None
    assert "1 MiB" in res_big["error"]


# --- Same-origin CSRF checks on POST /about/check and POST /about/update ---


@pytest.mark.parametrize("endpoint", ["/about/check", "/about/update"])
@pytest.mark.parametrize(
    "headers",
    [
        {"Sec-Fetch-Site": "cross-site", "Origin": "http://localhost"},
        {"Sec-Fetch-Site": "cross-origin", "Origin": "http://localhost"},
        {"Origin": "null"},
        {"Origin": "https://evil.example"},
        {"Referer": "https://evil.example/about"},
        {},
    ],
)
def test_about_post_rejects_cross_origin_and_missing_origin(endpoint, headers):
    app = _make_app(Releases(http_get=lambda *a, **kw: _FakeResponse(200, b"[]")))
    client = app.test_client()
    _login(client)

    resp = client.post(endpoint, headers=headers, follow_redirects=False)
    assert resp.status_code == 403


def test_about_check_accepts_same_origin_and_forwarded_proto_host():
    calls = []

    def fake_get(*args, **kwargs):
        calls.append(args[0])
        return _FakeResponse(200, b"[]")

    app = _make_app(Releases(http_get=fake_get))
    client = app.test_client()

    with client.session_transaction(base_url="http://ski.example.test") as sess:
        sess["authenticated"] = True

    resp = client.post(
        "/about/check",
        base_url="http://ski.example.test",
        headers={
            "X-Forwarded-Proto": "https",
            "Origin": "https://ski.example.test",
            "Sec-Fetch-Site": "same-origin",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/about")
    assert len(calls) == 1

    # Also allow matching Referer when Origin is absent, including X-Forwarded-Host with default port
    _login(client)
    resp2 = client.post(
        "/about/check",
        headers={
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "ski.example.test:443",
            "Referer": "https://ski.example.test/about",
        },
        follow_redirects=False,
    )
    assert resp2.status_code == 302
    assert resp2.headers["Location"].endswith("/about")
    assert len(calls) == 2


# --- Watchtower token reading and update trigger ---


def test_read_watchtower_token_prefers_file_then_env(monkeypatch, tmp_path):
    token_file = tmp_path / "watchtower_token"
    token_file.write_text("file-token-value\n", encoding="utf-8")

    monkeypatch.setenv("WATCHTOWER_TOKEN_FILE", str(token_file))
    monkeypatch.setenv("WATCHTOWER_TOKEN", "env-token-value")
    assert read_watchtower_token() == "file-token-value"

    monkeypatch.setenv("WATCHTOWER_TOKEN_FILE", str(tmp_path / "missing"))
    assert read_watchtower_token() == "env-token-value"

    monkeypatch.delenv("WATCHTOWER_TOKEN", raising=False)
    assert read_watchtower_token() == ""


def test_trigger_watchtower_missing_token_and_bad_scheme():
    mock_get = MagicMock()
    res_missing = trigger_watchtower(token="", url=DEFAULT_WATCHTOWER_URL, http_get=mock_get)
    assert res_missing.ok is False
    assert "missing" in res_missing.message.lower()
    mock_get.assert_not_called()

    res_scheme = trigger_watchtower(token="secret", url="file:///etc/passwd", http_get=mock_get)
    assert res_scheme.ok is False
    assert "http" in res_scheme.message.lower()
    mock_get.assert_not_called()


def test_trigger_watchtower_success_timeout_401_and_error():
    seen = {}

    def fake_ok(url, headers=None, timeout=None, allow_redirects=None):
        seen.update(
            url=url,
            headers=headers,
            timeout=timeout,
            allow_redirects=allow_redirects,
        )
        return _FakeResponse(200, b"")

    res_ok = trigger_watchtower(token="wt-secret", url=DEFAULT_WATCHTOWER_URL, http_get=fake_ok)
    assert res_ok.ok is True
    assert res_ok.category == "success"
    assert seen["url"] == DEFAULT_WATCHTOWER_URL
    assert seen["headers"] == {"Authorization": "Bearer wt-secret"}
    assert seen["timeout"] == 10
    assert seen["allow_redirects"] is False

    def fake_timeout(*args, **kwargs):
        raise requests.Timeout("timed out")

    res_timeout = trigger_watchtower(token="wt-secret", url=DEFAULT_WATCHTOWER_URL, http_get=fake_timeout)
    assert res_timeout.ok is True
    assert res_timeout.category == "success"
    assert "in progress" in res_timeout.message.lower()

    def fake_disconnect(*args, **kwargs):
        raise requests.exceptions.ConnectionError("remote closed")

    res_disconnect = trigger_watchtower(token="wt-secret", url=DEFAULT_WATCHTOWER_URL, http_get=fake_disconnect)
    assert res_disconnect.ok is True
    assert res_disconnect.category == "success"

    res_401 = trigger_watchtower(
        token="wt-secret",
        url=DEFAULT_WATCHTOWER_URL,
        http_get=lambda *a, **kw: _FakeResponse(401, b""),
    )
    assert res_401.ok is False
    assert res_401.category == "error"
    assert "401" in res_401.message
    assert "wt-secret" not in res_401.message

    res_500 = trigger_watchtower(
        token="wt-secret",
        url=DEFAULT_WATCHTOWER_URL,
        http_get=lambda *a, **kw: _FakeResponse(500, b""),
    )
    assert res_500.ok is False
    assert "500" in res_500.message

    res_302 = trigger_watchtower(
        token="wt-secret",
        url=DEFAULT_WATCHTOWER_URL,
        http_get=lambda *a, **kw: _FakeResponse(302, b""),
    )
    assert res_302.ok is False
    assert "redirect" in res_302.message.lower()


def test_about_update_route_flashes_result(monkeypatch, tmp_path):
    token_file = tmp_path / "wt"
    token_file.write_text("my-wt-token\n", encoding="utf-8")
    monkeypatch.setenv("WATCHTOWER_TOKEN_FILE", str(token_file))
    monkeypatch.setenv("WATCHTOWER_URL", "http://watchtower:8080/v1/update")

    monkeypatch.setattr(
        "app.web.updates.requests.get",
        lambda *a, **kw: _FakeResponse(200, b""),
    )

    app = _make_app(Releases(http_get=lambda *a, **kw: _FakeResponse(200, b"[]")))
    client = app.test_client()
    _login(client)

    resp = client.post(
        "/about/update",
        headers={"Origin": "http://localhost"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "Watchtower update check triggered successfully." in body
    assert "Watchtower configured" in body
    assert "my-wt-token" not in body


# --- Static checks for Dockerfile, docker-publish.yml, and docker-compose.yml ---


def test_dockerfile_stamps_oci_labels_and_build_args():
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "ARG APP_VERSION=dev" in dockerfile
    assert "ARG APP_REVISION=dev" in dockerfile
    assert "ENV APP_VERSION=${APP_VERSION}" in dockerfile
    assert "ENV APP_REVISION=${APP_REVISION}" in dockerfile
    assert 'org.opencontainers.image.source="https://github.com/TimMonks/punta-scraper"' in dockerfile
    assert 'org.opencontainers.image.version="${APP_VERSION}"' in dockerfile
    assert 'org.opencontainers.image.revision="${APP_REVISION}"' in dockerfile


def test_docker_publish_workflow_oci_labels_tags_and_build_args():
    workflow_text = (REPO_ROOT / ".github" / "workflows" / "docker-publish.yml").read_text(
        encoding="utf-8"
    )
    assert "tags: ['*']" in workflow_text
    assert "branches: [main]" in workflow_text
    assert "runs-on: ubuntu-latest" in workflow_text
    assert "platforms: linux/amd64,linux/arm64" in workflow_text
    assert "type=ref,event=tag" in workflow_text
    assert "type=sha,prefix=" in workflow_text
    assert "org.opencontainers.image.version=${{ steps.version.outputs.app_version }}" in workflow_text
    assert "org.opencontainers.image.revision=${{ github.sha }}" in workflow_text
    assert "APP_VERSION=${{ steps.version.outputs.app_version }}" in workflow_text
    assert "APP_REVISION=${{ steps.version.outputs.app_revision }}" in workflow_text


def test_docker_compose_optional_watchtower_env_without_mandatory_mount():
    compose_text = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "WATCHTOWER_URL=${WATCHTOWER_URL:-}" in compose_text
    assert "WATCHTOWER_TOKEN_FILE=${WATCHTOWER_TOKEN_FILE:-}" in compose_text
    assert "/run/secrets/watchtower_token" not in compose_text
