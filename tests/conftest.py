import os
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, make_url
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateSchema, DropSchema

from app.config import DatabaseSettings, Settings
from app.main import create_app
from tests.google_stub import GoogleStub


@pytest.fixture
def settings():
    database_url = os.getenv("TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Set TEST_DATABASE_URL for PostgreSQL integration tests")
    # Exercise the real migration in a unique schema, without touching existing tables.
    url = make_url(DatabaseSettings(database_url=database_url).database_url)
    schema = "test_" + uuid4().hex
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(CreateSchema(schema))
    try:
        scoped_url = url.update_query_dict({"options": f"-csearch_path={schema}"})
        yield Settings(
            _env_file=None,
            database_url=scoped_url.render_as_string(hide_password=False),
            google_client_id="test-client",
            google_client_secret="test-secret",
            google_redirect_uri="http://testserver/auth/google/callback",
            token_encryption_key=Fernet.generate_key().decode(),
            sync_interval_seconds=1,
        )
    finally:
        with engine.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True))
        engine.dispose()


@pytest.fixture
def sessions(settings):
    """Inspect committed changes independently of the app's async requests."""
    engine = create_engine(settings.database_url)
    try:
        yield sessionmaker(engine)
    finally:
        engine.dispose()


@pytest.fixture
def google():
    return GoogleStub()


@pytest.fixture
def client(settings, google):
    app = create_app(settings, transport=httpx.MockTransport(google), run_worker=False)
    with TestClient(app) as client:
        yield client


@pytest.fixture
def api(client, google):
    google.login(client)
    return client
