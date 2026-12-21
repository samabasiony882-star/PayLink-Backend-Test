import os
from collections.abc import Generator

import pytest
from pydantic import ValidationError
from sqlalchemy import Engine, create_engine, pool
from sqlalchemy.engine import URL, make_url

from app.core.config import DatabaseSettings

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _database_identity(raw_url: str) -> tuple[str, str | None, int, str | None]:
    """Return a normalized target identity for comparing database URLs."""
    parsed: URL = make_url(raw_url)
    host = parsed.host.lower() if parsed.host else None
    if host in _LOOPBACK_HOSTS:
        host = "localhost"
    port = parsed.port if parsed.port is not None else 5432
    return (parsed.drivername.split("+")[0], host, port, parsed.database)


def _get_configured_dev_database_url() -> str | None:
    """Read DATABASE_URL from env or .env without failing if absent."""
    env_url = os.getenv("DATABASE_URL")
    if env_url:
        return env_url
    try:
        return DatabaseSettings().database_url
    except ValidationError:
        return None


def validate_test_database_url(
    test_url_raw: str,
    dev_url_raw: str | None = None,
) -> str:
    """Validate that TEST_DATABASE_URL targets a dedicated PostgreSQL test DB."""
    if not test_url_raw or not test_url_raw.strip():
        raise ValueError("TEST_DATABASE_URL must not be empty.")

    try:
        parsed_test = make_url(test_url_raw)
    except Exception as exc:
        raise ValueError("TEST_DATABASE_URL is not a valid SQLAlchemy URL.") from exc

    if not parsed_test.drivername.startswith("postgresql"):
        raise ValueError(
            "TEST_DATABASE_URL must use a PostgreSQL driver "
            f"(got {parsed_test.drivername!r})."
        )

    if not parsed_test.database:
        raise ValueError("TEST_DATABASE_URL must specify a database name.")

    if not parsed_test.database.lower().endswith("_test"):
        raise ValueError(
            "TEST_DATABASE_URL must point to a dedicated test database ending in "
            f"'_test' (got {parsed_test.database!r})."
        )

    if dev_url_raw is not None:
        if not dev_url_raw.strip():
            raise ValueError(
                "Configured DATABASE_URL is empty; cannot verify TEST_DATABASE_URL "
                "is separate from the development database."
            )
        try:
            dev_identity = _database_identity(dev_url_raw)
        except Exception as exc:
            raise ValueError(
                "Configured DATABASE_URL is malformed; cannot verify TEST_DATABASE_URL "
                "is separate from the development database."
            ) from exc
        if _database_identity(test_url_raw) == dev_identity:
            safe_url = parsed_test.render_as_string(hide_password=True)
            raise ValueError(
                "Refusing to run integration tests against the development database "
                f"({safe_url}). Point TEST_DATABASE_URL at a separate test database."
            )

    return test_url_raw


@pytest.fixture(scope="session")
def pg_test_engine() -> Generator[Engine, None, None]:
    """Provide a PostgreSQL engine bound strictly to TEST_DATABASE_URL."""
    test_url_raw = os.getenv("TEST_DATABASE_URL")
    if not test_url_raw:
        pytest.skip("Set TEST_DATABASE_URL to run PostgreSQL integration tests.")

    dev_url_raw = _get_configured_dev_database_url()
    try:
        validated_url = validate_test_database_url(test_url_raw, dev_url_raw)
    except ValueError as exc:
        pytest.fail(str(exc), pytrace=False)

    engine = create_engine(validated_url, poolclass=pool.NullPool)
    try:
        yield engine
    finally:
        engine.dispose()
