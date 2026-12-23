import pytest
from fastapi.testclient import TestClient
from test_web import HDR, LOGIN

from flipboard.web.app import create_app


@pytest.mark.parametrize("dev", [False, True])
def test_csrf_secure_except_explicit_local_dev(tmp_path, monkeypatch, dev):
    monkeypatch.setenv("FLIPBOARD_ALLOWED_LOGINS", LOGIN)
    if dev:
        monkeypatch.setenv("FLIPBOARD_DEV", "1")
    else:
        monkeypatch.delenv("FLIPBOARD_DEV", raising=False)
    c = TestClient(create_app(tmp_path / "cookie.db"))
    # Tailscale's HTTPS terminator connects to the app over HTTP.
    response = c.get("/settings", headers=HDR)
    cookie = response.headers["set-cookie"]
    assert ("Secure" in cookie) is (not dev)
    assert "SameSite=strict" in cookie
    assert c.cookies.get("csrf")


@pytest.mark.parametrize("path,headers", [("/settings", HDR), ("/static/board.js", {}), ("/missing", HDR), ("/", {})])
def test_security_headers_cover_pages_assets_and_errors(tmp_path, monkeypatch, path, headers):
    monkeypatch.setenv("FLIPBOARD_ALLOWED_LOGINS", LOGIN)
    c = TestClient(create_app(tmp_path / "headers.db"))
    response = c.get(path, headers=headers)
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Content-Security-Policy"] == "frame-ancestors 'none'"


def test_security_headers_on_unhandled_server_error(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIPBOARD_ALLOWED_LOGINS", LOGIN)
    app = create_app(tmp_path / "error.db")

    @app.get("/crash")
    def crash():
        raise RuntimeError("test")

    c = TestClient(app, raise_server_exceptions=False)
    response = c.get("/crash", headers=HDR)
    assert response.status_code == 500
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Content-Security-Policy"] == "frame-ancestors 'none'"
