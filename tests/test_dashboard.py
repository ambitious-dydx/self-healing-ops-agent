from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from self_healing_agent.api import create_app
from self_healing_agent.config import Settings


def _client() -> TestClient:
    settings = Settings(_env_file=None, database_path=":memory:", dry_run=True)
    return TestClient(create_app(settings))


def test_root_redirects_to_dashboard() -> None:
    with _client() as client:
        response = client.get("/", follow_redirects=False)
        assert response.status_code == 307
        assert response.headers["location"] == "/dashboard"


def test_dashboard_returns_html_with_expected_mounts() -> None:
    with _client() as client:
        response = client.get("/dashboard")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        assert response.headers["x-content-type-options"] == "nosniff"
        assert "content-security-policy" in response.headers
        html = response.text
        for element_id in (
            "serviceGrid",
            "faultForm",
            "runCycleBtn",
            "causeList",
            "approvalList",
            "actionList",
            "auditBody",
            "apiKey",
        ):
            assert f'id="{element_id}"' in html
        assert "/static/dashboard.css" in html
        assert "/static/dashboard.js" in html


@pytest.mark.parametrize(
    ("path", "content_type", "needle"),
    [
        ("/static/dashboard.css", "text/css", "--accent"),
        ("/static/dashboard.js", "javascript", "refreshDashboard"),
        ("/static/favicon.svg", "image/svg+xml", "<svg"),
    ],
)
def test_static_assets_are_served_from_the_package(
    path: str, content_type: str, needle: str
) -> None:
    with _client() as client:
        response = client.get(path)
        assert response.status_code == 200
        assert content_type in response.headers["content-type"]
        assert needle in response.text
