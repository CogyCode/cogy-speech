"""Tests run against the installed, running service.

The URL comes from the install config (COGY_BIND_HOST/COGY_PORT); override
with COGY_URL=http://host:port to test another board.
"""

import os
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

DATA = Path(__file__).parent / "data"


@pytest.fixture(scope="session")
def cfg():
    from speech import config

    return config.load()


@pytest.fixture(scope="session")
def base_url(cfg):
    return os.environ.get("COGY_URL", cfg.api_url).rstrip("/")


@pytest.fixture(scope="session")
def client(base_url):
    with httpx.Client(base_url=base_url, timeout=300) as c:
        try:
            c.get("/health", timeout=5)
        except httpx.HTTPError as e:
            pytest.exit(f"Cogy Speech is not reachable at {base_url}: {e}", returncode=2)
        yield c


@pytest.fixture(scope="session")
def jfk_wav():
    return DATA / "jfk.wav"
