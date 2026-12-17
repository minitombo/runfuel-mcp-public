import importlib


def test_http_app_builds_with_oauth_metadata(monkeypatch):
    monkeypatch.setenv("RUNFUEL_BASE_URL", "https://runfuel.example")
    monkeypatch.setenv("RUNFUEL_ENCRYPTION_KEY", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
    from runfuel.auth import oauth
    importlib.reload(oauth)
    from runfuel import http_server
    importlib.reload(http_server)
    assert http_server.app is not None
    paths = {route.path for route in http_server.inner.routes}
    assert "/mcp" in paths
    assert "/.well-known/oauth-authorization-server" in paths
    assert "/mfp/cookie/connect" in paths
