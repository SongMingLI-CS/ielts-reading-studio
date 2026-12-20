"""CSRF protection: token sources, rejection codes and route coverage."""

from __future__ import annotations

import re

import pytest
from fastapi import Response
from fastapi.testclient import TestClient

from app.models import Corpus
from app.security.sessions import SESSION_COOKIE
from app.web.app import create_app
from tests.web.conftest import bootstrap_csrf


def token_from_page(client: TestClient) -> str:
    page = client.get("/")
    match = re.search(r'name="csrf-token" content="([^"]+)"', page.text)
    assert match, "页面必须渲染 CSRF meta 标签"
    return match.group(1)


def test_unsafe_request_without_token_is_rejected(raw_client):
    response = raw_client.post("/practice/vocabulary/mark", data={"word": "conserve"})

    assert response.status_code == 403
    assert response.json()["code"] == "csrf_missing_token"


def test_form_request_with_hidden_field_succeeds(raw_client):
    token = token_from_page(raw_client)

    response = raw_client.post(
        "/practice/vocabulary/mark",
        data={"csrf_token": token, "word": "conserve", "action": "save"},
    )

    assert response.status_code in {200, 303}


def test_form_request_with_header_succeeds(raw_client):
    token = token_from_page(raw_client)

    response = raw_client.post(
        "/practice/vocabulary/mark",
        data={"word": "conserve", "action": "save"},
        headers={"X-CSRF-Token": token},
    )

    assert response.status_code in {200, 303}


def test_json_request_accepts_token_in_the_header(raw_client):
    token = token_from_page(raw_client)

    response = raw_client.post(
        "/api/writing/evaluate",
        json={"task_type": "task_2", "question": "Discuss both views.", "essay": "x " * 40},
        headers={"X-CSRF-Token": token},
    )

    # No provider is configured here, so the request reaches the handler and fails there
    # (502) instead of being rejected by CSRF (403).
    assert response.status_code == 502


def test_json_request_accepts_token_in_the_body(raw_client):
    token = token_from_page(raw_client)

    response = raw_client.post(
        "/api/writing/evaluate",
        json={
            "csrf_token": token,
            "task_type": "task_2",
            "question": "Discuss both views.",
            "essay": "x " * 40,
        },
    )

    assert response.status_code == 502


def test_wrong_token_is_rejected(raw_client):
    token_from_page(raw_client)

    response = raw_client.post(
        "/practice/vocabulary/mark",
        data={"csrf_token": "0" * 64, "word": "conserve"},
    )

    assert response.status_code == 403
    assert response.json()["code"] == "csrf_invalid_token"


def test_token_from_another_session_is_rejected(web_service):
    """A token is bound to one session, so a copied token alone is useless."""

    with TestClient(create_app(config=web_service.config, service=web_service)) as first:
        foreign_token = token_from_page(first)
    with TestClient(create_app(config=web_service.config, service=web_service)) as second:
        second_token = token_from_page(second)

        response = second.post(
            "/practice/vocabulary/mark",
            data={"word": "conserve"},
            headers={"X-CSRF-Token": foreign_token},
        )

    assert foreign_token != second_token
    assert response.status_code == 403
    assert response.json()["code"] == "csrf_invalid_token"


def test_cross_site_origin_is_rejected_even_with_a_valid_token(raw_client):
    token = token_from_page(raw_client)

    response = raw_client.post(
        "/practice/vocabulary/mark",
        data={"word": "conserve"},
        headers={"X-CSRF-Token": token, "Origin": "https://evil.example"},
    )

    assert response.status_code == 403
    assert response.json()["code"] == "csrf_bad_origin"


def test_same_site_origin_is_accepted(raw_client):
    token = token_from_page(raw_client)

    response = raw_client.post(
        "/practice/vocabulary/mark",
        data={"word": "conserve"},
        headers={"X-CSRF-Token": token, "Origin": "http://testserver"},
    )

    assert response.status_code in {200, 303}


def test_read_only_requests_are_unaffected(raw_client):
    for path in ("/", "/practice", "/settings"):
        assert raw_client.get(path).status_code == 200


def test_polling_endpoint_stays_a_read_only_get(web_service, raw_client):
    """The job page polls a GET; CSRF must never block it (this app has no SSE)."""

    web_service.repository.add_corpus(
        Corpus(
            id="corpus-1",
            name="Corpus",
            source_path="source.txt",
            source_hash="hash",
            format="txt",
            chapter_count=1,
            parser_version="1",
        )
    )
    web_service.repository.create_job("job-1", "corpus-1", "queued", {"unit_ids": []})

    response = raw_client.get("/jobs/job-1/units")

    assert response.status_code == 200
    assert response.json()["job_status"] == "queued"


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", "/corpora/import"),
        ("POST", "/corpora/x/rebind"),
        ("POST", "/corpora/x/delete"),
        ("POST", "/corpora/x/boundaries"),
        ("POST", "/corpora/x/jobs"),
        ("POST", "/corpora/x/sample"),
        ("POST", "/corpora/x/approve-sample"),
        ("POST", "/jobs/x/pause"),
        ("POST", "/jobs/x/resume"),
        ("POST", "/jobs/x/retry"),
        ("POST", "/jobs/x/cancel"),
        ("POST", "/novel/import"),
        ("POST", "/novel/estimate"),
        ("POST", "/novel/generate-sample"),
        ("POST", "/novel/generate-batch"),
        ("POST", "/novel/recover/resume"),
        ("POST", "/exports"),
        ("POST", "/review/sample"),
        ("POST", "/review/x/decide"),
        ("POST", "/practice/vocabulary/mark"),
        ("POST", "/settings/test-provider"),
        ("POST", "/api/writing/evaluate"),
        ("POST", "/logout"),
    ],
)
def test_every_unsafe_route_requires_a_token(raw_client, method, path):
    """Coverage check: the middleware runs before routing, so no route can opt out."""

    response = raw_client.request(method, path)

    assert response.status_code == 403, f"{method} {path} must be CSRF protected"
    assert response.json()["code"].startswith("csrf_")


def _logout_and_reopen(client, token):
    """Check the real logout, including the server-side session, before opening a new one."""
    session = client.cookies.get(SESSION_COOKIE)
    assert session and client.app.state.security.sessions.load(session) is not None
    response = client.post("/logout", headers={"X-CSRF-Token": token}, follow_redirects=False)
    assert response.status_code == 303
    assert client.cookies.get(SESSION_COOKIE) is None
    assert client.app.state.security.sessions.load(session) is None
    fresh = token_from_page(client)
    assert fresh != token and client.cookies.get(SESSION_COOKIE) not in (None, session)
    return fresh


async def _accepted_write(scope, receive, send):
    """Record successful routing without invoking models, imports, deletions or jobs."""
    response = Response(status_code=204, headers={"X-Test-Route": scope["route"].path})
    await response(scope, receive, send)


@pytest.mark.parametrize("reverse", [False, True], ids=["registered", "reversed"])
def test_registered_unsafe_routes_accept_a_valid_token(web_service, monkeypatch, reverse):
    """Exercise real routing and CSRF in both orders, with logout at opposite ends."""
    # One sweep deliberately exceeds the normal per-user task allowance.
    web_service.config.web_task_rate_limit = 1000
    web_service.config.web_sensitive_rate_limit = 1000
    application = create_app(config=web_service.config, service=web_service)
    writes = []
    for route in application.routes:
        methods = set(getattr(route, "methods", None) or ()) - {"GET", "HEAD", "OPTIONS", "TRACE"}
        if not methods:
            continue
        if route.path != "/logout":
            monkeypatch.setattr(route, "app", _accepted_write)
        writes.extend((method, route.path) for method in sorted(methods))

    # Guard against silently collecting the top-level logout route alone.
    assert {("POST", "/logout"), ("POST", "/api/writing/evaluate")} <= set(writes)
    if reverse:
        writes.reverse()
    with TestClient(application, follow_redirects=False) as client:
        retired = token_from_page(client)
        current = _logout_and_reopen(client, retired)
        for method, template in writes:
            path = re.sub(r"\{[^}]+\}", "sample-id", template)
            missing = client.request(method, path)
            assert missing.status_code == 403, (method, template)
            assert missing.json()["code"] == "csrf_missing_token", (method, template)
            stale = client.request(method, path, headers={"X-CSRF-Token": retired})
            assert stale.status_code == 403, (method, template)
            assert stale.json()["code"] == "csrf_invalid_token", (method, template)
            if (method, template) == ("POST", "/logout"):
                retired, current = current, _logout_and_reopen(client, current)
            else:
                response = client.request(method, path, headers={"X-CSRF-Token": current})
                assert response.status_code == 204, (method, template)
                assert response.headers["X-Test-Route"] == template


def test_bootstrap_helper_returns_a_usable_token(web_service):
    with TestClient(create_app(config=web_service.config, service=web_service)) as client:
        token = bootstrap_csrf(client)

        assert len(token) == 64
        assert client.headers["X-CSRF-Token"] == token


def test_public_https_site_needs_no_login_but_still_requires_csrf(web_service):
    config = web_service.config
    config.web_username = None
    config.web_password = None
    config.web_public_access = True
    config.web_force_https = True
    app = create_app(config=config, service=web_service)
    with TestClient(app, base_url="https://testserver") as public:
        page = public.get("/practice")
        assert page.status_code == 200
        assert "www-authenticate" not in page.headers
        assert "Secure" in page.headers["set-cookie"]
        missing = public.post("/logout", follow_redirects=False)
        assert missing.status_code == 403
        assert missing.json()["code"] == "csrf_missing_token"
        token = token_from_page(public)
        permitted = public.post(
            "/logout", headers={"X-CSRF-Token": token}, follow_redirects=False
        )
        assert permitted.status_code == 303
    with TestClient(app, base_url="http://testserver") as insecure:
        assert insecure.get("/practice").status_code == 403
