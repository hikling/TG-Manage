"""Subscription status counts survive FastAPI response-model serialization."""

from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.api.routes.config import router
from backend.core.auth import get_current_user


class _RouteService:
    async def get_subscription_settings(self):
        return {
            "primary": {
                "configured": True,
                "status": "ready",
                "imported_count": 4,
                "usable_count": 2,
                "unsupported_count": 3,
            },
            "fallback": {
                "configured": False,
                "imported_count": 0,
                "usable_count": 0,
                "unsupported_count": 0,
            },
            "latency_threshold_ms": 800,
            "route_mode": "primary",
        }

    async def update_subscription_settings(self, _changes):
        return None

    async def refresh_subscriptions(self):
        return set()


def test_subscription_counts_survive_get_put_and_refresh_response_models():
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: object()
    with patch("backend.services.account_routes.get_route_service", return_value=_RouteService()):
        with TestClient(app) as client:
            responses = (
                client.get("/settings/proxy-subscriptions"),
                client.put("/settings/proxy-subscriptions", json={"direct_mode": False, "manual_allow_shared": True}),
                client.post("/settings/proxy-subscriptions/refresh"),
            )
    for response in responses:
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["primary"]["imported_count"] == 4
        assert body["primary"]["usable_count"] == 2
        assert body["primary"]["unsupported_count"] == 3
        assert body["fallback"]["imported_count"] == 0
        assert body["manual"]["configured"] is False
        assert body["direct_mode"] is False
        assert body["manual_allow_shared"] is True


def test_subscription_error_code_is_surfaced_on_400():
    from backend.services.subscription_import import SubscriptionError

    class _FailingRouteService(_RouteService):
        async def update_subscription_settings(self, _changes):
            raise SubscriptionError("SUBSCRIPTION_URL_INVALID")

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: object()
    with patch("backend.services.account_routes.get_route_service", return_value=_FailingRouteService()):
        with TestClient(app) as client:
            res = client.put("/settings/proxy-subscriptions", json={"primary_url": "ftp://bad"})
    assert res.status_code == 400
    assert res.json()["detail"] == "SUBSCRIPTION_URL_INVALID"


def test_account_patch_applies_route_override():
    from unittest.mock import AsyncMock

    from backend.api.routes.accounts import router as accounts_router

    app = FastAPI()
    app.include_router(accounts_router, prefix="/accounts")
    app.dependency_overrides[get_current_user] = lambda: object()

    account_row = {
        "name": "alice",
        "session_file": "/tmp/alice.session",
        "exists": True,
        "size": 100,
        "remark": "r",
        "route_mode": "custom",
        "custom_route_mode": "proxy",
        "custom_proxy_configured": True,
        "custom_proxy_preview": "socks5://127.0.0.1:7890",
    }
    fake_tg = type("TG", (), {"list_accounts": lambda self, force_refresh=False: [account_row]})()
    fake_route = type("Route", (), {"set_account_override": AsyncMock(return_value={})})()

    with patch("backend.api.routes.accounts.get_telegram_service", return_value=fake_tg), \
         patch("backend.utils.tg_session.set_account_profile"), \
         patch("backend.services.account_routes.get_route_service", return_value=fake_route):
        with TestClient(app) as client:
            res = client.patch(
                "/accounts/alice",
                json={"route_override_mode": "proxy", "custom_proxy": "socks5://127.0.0.1:7890"},
            )
    assert res.status_code == 200, res.text
    fake_route.set_account_override.assert_awaited_once_with(
        "alice", mode="proxy", proxy="socks5://127.0.0.1:7890"
    )
    body = res.json()
    assert body["account"]["route_mode"] == "custom"
    assert body["account"]["custom_route_mode"] == "proxy"
    assert body["account"]["custom_proxy_preview"] == "socks5://127.0.0.1:7890"


