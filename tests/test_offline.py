"""
The app must run without network access: every page asset is served locally.
"""
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient

from backend.database import Base
from backend.main import app
from tests.conftest import engine

client = TestClient(app)
EXTERNAL_ASSET = re.compile(r'(?:src|href)\s*=\s*["\']https?://', re.IGNORECASE)


@pytest.fixture(autouse=True)
def setup_db():
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


def _local_assets(html):
    return re.findall(r'(?:src|href)=["\'](/static/[^"\']+)', html)


def test_dashboard_has_no_external_assets():
    html = client.get("/").text
    assert not EXTERNAL_ASSET.search(html)


def test_dashboard_assets_are_served():
    assets = _local_assets(client.get("/").text)
    assert assets
    for path in assets:
        assert client.get(path).status_code == 200, path


def test_swagger_docs_served_locally():
    r = client.get("/docs")
    assert r.status_code == 200
    assert not EXTERNAL_ASSET.search(r.text)
    assets = re.findall(r'["\'](/static/vendor/swagger-ui[^"\']+)', r.text)
    assert len(assets) == 2
    for path in assets:
        assert client.get(path).status_code == 200, path


def test_redoc_disabled():
    assert client.get("/redoc").status_code == 404


def test_openapi_schema_available():
    r = client.get("/openapi.json")
    assert r.status_code == 200
    assert "/api/waves" in r.json()["paths"]
