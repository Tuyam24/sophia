import os

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test.db"
os.environ["ADMIN_API_KEY"] = "test-key-0123456789"
os.environ["VERIFY_PLIVO_SIGNATURE"] = "false"  # tests/test_safety.py turns it on where needed
os.environ["PLIVO_AUTH_ID"] = "MAXXXXXXXXXXXXXXXXXX"
os.environ["PLIVO_AUTH_TOKEN"] = "plivo-test-token"
os.environ["PUBLIC_BASE_URL"] = "https://example.ngrok.app"
for k in ("OPENAI_API_KEY", "DEEPGRAM_API_KEY", "ELEVENLABS_API_KEY", "SARVAM_API_KEY"):
    os.environ[k] = "test"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture()
def client():
    if os.path.exists("test.db"):
        os.remove("test.db")
    from app.db import init_engine
    from app.main import app

    init_engine(os.environ["DATABASE_URL"])
    with TestClient(app, headers={"x-api-key": "test-key-0123456789"}) as c:
        yield c
    os.remove("test.db")
