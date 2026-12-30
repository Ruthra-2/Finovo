import os
import tempfile

# Use a throwaway database and fake settings BEFORE importing the app
_tmp = tempfile.mkdtemp()
os.environ["DATABASE_PATH"] = os.path.join(_tmp, "test.db")
os.environ["JWT_SECRET"] = "test-secret-" + "x" * 40
os.environ["GEMINI_API_KEY"] = "test-key"
os.environ["ENVIRONMENT"] = "test"
os.environ["SENTRY_DSN"] = ""

import pytest
from fastapi.testclient import TestClient

import main


@pytest.fixture(autouse=True)
def clean_state():
    main._hits.clear()
    with main.db() as c:
        c.executescript("DELETE FROM budget_plans; DELETE FROM goals; DELETE FROM expenses; DELETE FROM users;")
    yield


@pytest.fixture
def client():
    return TestClient(main.app)


@pytest.fixture
def make_user(client):
    """Create a user and return (headers, user_dict)."""
    def _make(email="ruth@example.com", password="correct-horse", income=30000):
        r = client.post("/auth/signup", json={
            "name": "Ruth", "email": email, "password": password,
            "monthly_income": income, "currency": "INR"})
        assert r.status_code == 200, r.text
        body = r.json()
        return {"Authorization": f"Bearer {body['token']}"}, body["user"]
    return _make
