#!/usr/bin/env python3
"""Tests for bookshelf API: session token expiry and book id validation."""

import hashlib
import hmac
import http.client
import importlib.util
import json
import threading
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).with_name("api_server.py")
TEST_SECRET = "unit-test-signing-secret"


def _sign(payload: str) -> str:
    return hmac.new(TEST_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()


def _token(ts: int) -> str:
    ts_str = str(ts)
    return f"{ts_str}.{_sign(ts_str)}"


def _load(monkeypatch, tmp_path):
    monkeypatch.setenv("BOOKSHELF_SECRET", TEST_SECRET)
    monkeypatch.setenv("BOOKSHELF_ADMIN_PW", "unit-test-pw")
    spec = importlib.util.spec_from_file_location("api_server_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    data = tmp_path / "data"
    data.mkdir()
    (data / "books.json").write_text(
        json.dumps(
            {
                "books": [{"id": "albert-camus-kozony", "dg_publish": True}],
                "count": 1,
            }
        )
    )
    covers = tmp_path / "covers"
    covers.mkdir()
    (covers / "albert-camus-kozony.jpg").write_bytes(b"\xff\xd8\xff\xe0jpeg")
    mod.DATA_DIR = str(data)
    mod.COVERS_DIR = str(covers)
    return mod


@pytest.fixture()
def server(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    httpd = mod.http.server.HTTPServer(("127.0.0.1", 0), mod.BookShelfHandler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield mod, port
    finally:
        httpd.shutdown()
        httpd.server_close()


def _get(port, path, cookie=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    headers = {"Cookie": f"bookshelf_auth={cookie}"} if cookie else {}
    conn.request("GET", path, headers=headers)
    resp = conn.getresponse()
    body = resp.read()
    conn.close()
    return resp.status, body


def test_cookie_max_age_matches_token_ttl(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    assert mod.TOKEN_TTL == 30 * 24 * 3600
    assert mod.COOKIE_MAX_AGE == mod.TOKEN_TTL


def test_token_ttl_and_hmac(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    now = int(time.time())
    assert mod.verify_token(_token(now)) is True
    assert mod.verify_token(_token(now - 40 * 24 * 3600)) is False
    assert mod.verify_token(_token(now - mod.TOKEN_TTL - 5)) is False
    # bad signature rejected even when the timestamp is fresh
    assert mod.verify_token(f"{now}.{'0' * 64}") is False
    # malformed tokens rejected
    assert mod.verify_token("") is False
    assert mod.verify_token("nope") is False
    assert mod.verify_token("abc.def") is False


def test_aged_token_is_not_authenticated(server):
    mod, port = server
    old = _token(int(time.time()) - 40 * 24 * 3600)
    status, body = _get(port, "/api/me", cookie=old)
    assert status == 200
    assert json.loads(body)["authenticated"] is False

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("POST", "/api/scan", headers={"Cookie": f"bookshelf_auth={old}"})
    resp = conn.getresponse()
    resp.read()
    conn.close()
    assert resp.status == 401


def test_fresh_token_authenticates(server):
    mod, port = server
    fresh = _token(int(time.time()))
    status, body = _get(port, "/api/me", cookie=fresh)
    assert status == 200
    assert json.loads(body)["authenticated"] is True


@pytest.mark.parametrize(
    "path",
    [
        "/api/covers/..%2f..%2f.gitignore",
        "/api/covers/../assets/complete-shelf-preview",
        "/api/covers/..%2f..%2fassets%2fcomplete-shelf-preview",
        "/api/covers/UPPER",
        "/api/covers/a_b",
        "/api/covers/",
        "/api/books/..%2f..%2f.gitignore",
        "/api/books/../books-private.json",
        "/api/books/UPPER",
        "/api/books/a_b",
    ],
)
def test_bad_ids_rejected(server, path):
    _mod, port = server
    status, body = _get(port, path)
    assert status == 400
    assert "error" in json.loads(body)


def test_valid_book_and_cover_still_served(server):
    _mod, port = server
    status, body = _get(port, "/api/books/albert-camus-kozony")
    assert status == 200
    assert json.loads(body)["id"] == "albert-camus-kozony"

    status, body = _get(port, "/api/covers/albert-camus-kozony")
    assert status == 200
    assert body.startswith(b"\xff\xd8\xff\xe0")


def test_login_cookie_attributes_unchanged(server):
    _mod, port = server
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request(
        "POST",
        "/api/login",
        body=json.dumps({"password": "unit-test-pw"}),
        headers={"Content-Type": "application/json"},
    )
    resp = conn.getresponse()
    resp.read()
    cookies = resp.getheader("Set-Cookie")
    conn.close()
    assert resp.status == 200
    assert "HttpOnly" in cookies
    assert "Secure" in cookies
    assert "SameSite=None" in cookies
    assert "Path=/" in cookies
    assert f"Max-Age={30 * 24 * 3600}" in cookies
