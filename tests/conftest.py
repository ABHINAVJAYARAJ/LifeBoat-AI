import pytest
from fastapi.testclient import TestClient
from lifeboat_control.app import create_app

TOKEN = "test-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture()
def app(tmp_path):
    return create_app(tmp_path / "lifeboat.sqlite3", TOKEN)


@pytest.fixture()
def client(app):
    with TestClient(app) as c:
        yield c
