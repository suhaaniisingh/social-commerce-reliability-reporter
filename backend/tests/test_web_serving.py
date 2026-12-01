"""Tests for serving the compiled web page from FastAPI.

Uses a fake build folder (pytest's tmp_path) so the tests don't need Node or a
real `npm run build`.
"""

from pathlib import Path

from fastapi.testclient import TestClient

from app.dependencies import get_db_engine, get_rate_limiter
from app.main import create_app
from app.ratelimit import RateLimiter
from tests.conftest import unreachable_engine


def offline_app(**kwargs):  # no database, no network
    app = create_app(**kwargs)
    app.dependency_overrides[get_db_engine] = unreachable_engine
    limiter = RateLimiter()
    app.dependency_overrides[get_rate_limiter] = lambda: limiter
    return app


def make_fake_build(folder: Path) -> Path:
    (folder / "index.html").write_text("<html><title>Reliability Reporter</title></html>")
    return folder


def test_page_is_served_at_root(tmp_path: Path) -> None:
    client = TestClient(offline_app(web_dist=make_fake_build(tmp_path)))

    response = client.get("/")

    assert response.status_code == 200
    assert "Reliability Reporter" in response.text


def test_api_still_works_when_page_is_mounted(tmp_path: Path) -> None:
    # Guards against route-ordering bugs where the "/" mount swallows /api requests.
    client = TestClient(offline_app(web_dist=make_fake_build(tmp_path)))

    response = client.post("/api/checks", json={})  # invalid on purpose: answered by the API, no database needed

    assert response.status_code == 422  # the API's validation error, not the page's 404/405
    assert response.json()["detail"][0]["msg"].endswith("Provide the video's caption, the store link, or both.")


def test_api_works_without_a_web_build(tmp_path: Path) -> None:
    client = TestClient(offline_app(web_dist=tmp_path / "missing"))

    assert client.post("/api/checks", json={}).status_code == 422
    assert client.get("/").status_code == 404


def test_loading_the_app_does_not_load_the_anthropic_sdk() -> None:
    """Cold-start guard: pages and store-link scans shouldn't wait for the SDK to load."""
    import subprocess
    import sys

    code = "import sys, app.main; print('anthropic' in sys.modules)"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)

    assert result.stdout.strip() == "False"


def test_health_says_when_the_database_is_unreachable(tmp_path: Path) -> None:
    client = TestClient(offline_app(web_dist=tmp_path))  # its database points nowhere

    response = client.get("/api/health")

    assert (response.status_code, response.json()) == (503, {"status": "unavailable", "database": "unreachable"})
