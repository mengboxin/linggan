"""Tests for CORS allowlist (P0-5).

The API previously allowed any origin (``allow_origins=["*"]``), so any
website could call it from a visitor's browser. Only the two production
frontends and local dev servers are allowed now; the list is overridable
through the CORS_ALLOW_ORIGINS environment variable.
"""

from core.config import _default_cors_allow_origins


def test_default_allowlist_is_production_plus_local_dev():
    origins = _default_cors_allow_origins()
    assert origins == [
        "https://image.foxapi.cn",
        "https://image.superadmin.foxapi.cn",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:5174",
        "http://127.0.0.1:5174",
    ]
    assert "*" not in origins


def test_allowlist_overridable_via_env(monkeypatch):
    monkeypatch.setenv(
        "CORS_ALLOW_ORIGINS", "https://example.com, https://other.example.com"
    )
    assert _default_cors_allow_origins() == [
        "https://example.com",
        "https://other.example.com",
    ]


def test_app_middleware_uses_allowlist_not_wildcard():
    from main import app

    cors = [m for m in app.user_middleware if m.cls.__name__ == "CORSMiddleware"]
    assert len(cors) == 1
    origins = cors[0].kwargs["allow_origins"]
    assert "*" not in origins
    assert "https://image.foxapi.cn" in origins
    assert "https://image.superadmin.foxapi.cn" in origins
