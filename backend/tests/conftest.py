"""Shared fixtures for OtaRisk backend tests."""
import os
from pathlib import Path

import pytest
import requests
from dotenv import load_dotenv

# Load frontend/.env (REACT_APP_BACKEND_URL) relative to the repo root,
# so tests work regardless of where the repo is checked out.
REPO_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(REPO_ROOT / "frontend" / ".env")


def _resolve_base_url() -> str:
    return os.environ.get("REACT_APP_BACKEND_URL", "http://localhost:8000").rstrip("/")


BASE_URL = _resolve_base_url()
LOCAL_URL = os.environ.get("LOCAL_TEST_URL", "http://localhost:8000")


@pytest.fixture(scope="session")
def base_url() -> str:
    return BASE_URL


@pytest.fixture(scope="session")
def local_url() -> str:
    return LOCAL_URL


@pytest.fixture(scope="session")
def api_client() -> requests.Session:
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s
