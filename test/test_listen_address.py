"""The server answers IPv4 and IPv6 callers, and the application sees an IPv4 caller's plain address."""
from pathlib import Path

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

import main
from api.services.adminAuthService import resolveAdminClientIp


def test_the_server_listens_on_both_families():
    # [::] takes IPv4 too on Linux, 0.0.0.0 never takes IPv6; Railway's private network can be IPv6 only
    assert "--bind=[::]:7860 " in Path("supervisord.conf").read_text(encoding="utf-8")


@pytest.mark.parametrize("address,seen", [
    ("::ffff:10.0.0.8", "198.51.100.44"),  # the trusted proxy: the caller it forwards for
    ("::ffff:203.0.113.9", "203.0.113.9"),
    ("203.0.113.9", "203.0.113.9"),
    ("2001:db8::1", "2001:db8::1"),
])
def test_an_ipv4_caller_keeps_its_plain_address(monkeypatch, address, seen):
    monkeypatch.setenv("ADMIN_TRUSTED_PROXY_IPS", "10.0.0.8")

    async def show(request: Request):
        return resolveAdminClientIp(request)

    main.app.add_api_route("/_test/client-ip", show)
    route = main.app.router.routes[-1]
    try:
        client = TestClient(main.app, client=(address, 50000))
        answer = client.get("/_test/client-ip", headers={"X-Forwarded-For": "198.51.100.44"})
    finally:
        main.app.router.routes.remove(route)
    assert answer.json() == seen
