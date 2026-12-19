import importlib
import os
import sys
from collections.abc import Generator
from types import ModuleType
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.orm import DeclarativeBase

import app.core
from app.core.base import NAMING_CONVENTION, Base
from app.core.config import DatabaseSettings, get_database_settings


@pytest.fixture
def isolated_database_module(
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[ModuleType, None, None]:
    """Import app.core.database with a temporary URL without polluting state."""
    module_name = "app.core.database"
    attr_name = "database"
    had_attr = hasattr(app.core, attr_name)
    previous_attr = getattr(app.core, attr_name, None)
    previous_module = sys.modules.pop(module_name, None)
    if had_attr:
        delattr(app.core, attr_name)

    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+psycopg://test_user:test_pass@localhost:5432/test_db",
    )
    get_database_settings.cache_clear()

    database: ModuleType | None = None
    try:
        database = importlib.import_module(module_name)
        yield database
    finally:
        if database is not None:
            database.engine.dispose()
        get_database_settings.cache_clear()
        sys.modules.pop(module_name, None)
        if previous_module is not None:
            sys.modules[module_name] = previous_module
        if had_attr:
            setattr(app.core, attr_name, previous_attr)
        elif hasattr(app.core, attr_name):
            delattr(app.core, attr_name)


def test_database_settings_reads_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+psycopg://test_user:test_pass@localhost:5432/test_db",
    )
    monkeypatch.setenv("DB_ECHO", "true")
    monkeypatch.setenv("DB_POOL_SIZE", "5")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "10")
    monkeypatch.setenv("DB_POOL_TIMEOUT", "15")
    monkeypatch.setenv("DB_POOL_RECYCLE", "900")

    settings = DatabaseSettings(_env_file=None)

    assert settings.database_url == (
        "postgresql+psycopg://test_user:test_pass@localhost:5432/test_db"
    )
    assert settings.db_echo is True
    assert settings.db_pool_size == 5
    assert settings.db_max_overflow == 10
    assert settings.db_pool_timeout == 15
    assert settings.db_pool_recycle == 900


def test_database_settings_requires_database_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)

    with pytest.raises(ValidationError):
        DatabaseSettings(_env_file=None)


def test_base_model_metadata_and_naming_convention() -> None:
    assert issubclass(Base, DeclarativeBase)
    assert Base.metadata.naming_convention == NAMING_CONVENTION


def test_get_db_closes_session_on_success(
    isolated_database_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_session = MagicMock()
    monkeypatch.setattr(isolated_database_module, "SessionLocal", lambda: mock_session)

    gen = isolated_database_module.get_db()
    yielded = next(gen)
    assert yielded is mock_session

    with pytest.raises(StopIteration):
        next(gen)

    mock_session.rollback.assert_not_called()
    mock_session.close.assert_called_once()


def test_get_db_rolls_back_and_closes_on_error(
    isolated_database_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_session = MagicMock()
    monkeypatch.setattr(isolated_database_module, "SessionLocal", lambda: mock_session)

    gen = isolated_database_module.get_db()
    next(gen)

    with pytest.raises(RuntimeError, match="boom"):
        gen.throw(RuntimeError("boom"))

    mock_session.rollback.assert_called_once()
    mock_session.close.assert_called_once()


def test_database_connection() -> None:
    """Verify connectivity against the configured PostgreSQL database."""
    if not os.getenv("DATABASE_URL") and not os.path.exists(".env"):
        pytest.skip("Set DATABASE_URL (or create .env) to run live PostgreSQL check.")

    from app.core.database import engine

    with engine.connect() as connection:
        result = connection.execute(text("SELECT 1")).scalar_one()

    assert result == 1
