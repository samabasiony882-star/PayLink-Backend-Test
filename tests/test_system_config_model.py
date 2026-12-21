import uuid
from collections.abc import Generator
from datetime import datetime, timezone

import pytest
from sqlalchemy import (
    CheckConstraint,
    ForeignKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateTable

from app.core.base import Base
from app.modules.system_configs.models import ConfigDataType, SystemConfig
from app.modules.users.models import User, UserRole


@pytest.fixture
def db_session() -> Generator[Session, None, None]:
    """Provide an isolated in-memory SQLite session with foreign keys enabled."""
    engine = create_engine("sqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def _enable_sqlite_fks(dbapi_connection: object, _record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(
        bind=engine,
        tables=[User.__table__, SystemConfig.__table__],
    )
    testing_session_local = sessionmaker(
        bind=engine,
        autoflush=False,
        expire_on_commit=False,
    )
    session = testing_session_local()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _create_admin(session: Session) -> User:
    token = uuid.uuid4().hex[:8]
    admin = User(
        full_name=f"Admin {token}",
        email=f"admin-{token}@example.com",
        phone_number=f"+2010{uuid.uuid4().int % 100_000_000:08d}",
        password_hash="$argon2id$v=19$example-hash",
        role=UserRole.ADMIN,
    )
    session.add(admin)
    session.flush()
    return admin


def _make_config(
    updated_by_admin_id: uuid.UUID,
    **overrides: object,
) -> SystemConfig:
    data: dict[str, object] = {
        "config_key": "electricity.fixed_fee",
        "config_value": "2.50",
        "data_type": ConfigDataType.DECIMAL,
        "description": "Fixed fee in EGP for electricity bills.",
        "updated_by_admin_id": updated_by_admin_id,
    }
    data.update(overrides)
    return SystemConfig(**data)


def test_system_config_registered_in_base_metadata_with_expected_schema() -> None:
    assert "system_configs" in Base.metadata.tables

    table = Base.metadata.tables["system_configs"]
    assert set(table.columns.keys()) == {
        "config_key",
        "config_value",
        "data_type",
        "description",
        "updated_by_admin_id",
        "updated_at",
    }
    assert len(table.columns) == 6
    assert [col.name for col in table.primary_key.columns] == ["config_key"]

    assert table.c.description.nullable is True
    for col_name in (
        "config_key",
        "config_value",
        "data_type",
        "updated_by_admin_id",
        "updated_at",
    ):
        assert table.c[col_name].nullable is False

    assert isinstance(table.c.config_key.type, String)
    assert table.c.config_key.type.length == 100
    assert isinstance(table.c.config_value.type, String)
    assert table.c.config_value.type.length == 255
    assert isinstance(table.c.data_type.type, String)
    assert table.c.data_type.type.length == 20
    assert isinstance(table.c.description.type, Text)

    assert [c for c in table.constraints if isinstance(c, UniqueConstraint)] == []
    assert len(table.indexes) == 0

    fk_names = {
        c.name for c in table.constraints if isinstance(c, ForeignKeyConstraint)
    }
    assert fk_names == {"fk_system_configs_updated_by_admin_id_users"}

    check_names = {
        c.name for c in table.constraints if isinstance(c, CheckConstraint)
    }
    assert check_names == {"ck_system_configs_data_type"}


def test_system_config_postgresql_ddl_compilation() -> None:
    ddl = str(CreateTable(SystemConfig.__table__).compile(dialect=postgresql.dialect()))
    assert "config_key VARCHAR(100) NOT NULL" in ddl
    assert "config_value VARCHAR(255) NOT NULL" in ddl
    assert "data_type VARCHAR(20) NOT NULL" in ddl
    assert "description TEXT" in ddl
    assert "description TEXT NOT NULL" not in ddl
    assert "updated_by_admin_id UUID NOT NULL" in ddl
    assert "updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in ddl
    assert "CONSTRAINT pk_system_configs PRIMARY KEY (config_key)" in ddl
    assert (
        "CONSTRAINT ck_system_configs_data_type CHECK "
        "(data_type IN ('Decimal', 'Integer', 'Boolean', 'Date', 'String'))" in ddl
    )
    assert (
        "CONSTRAINT fk_system_configs_updated_by_admin_id_users "
        "FOREIGN KEY(updated_by_admin_id) REFERENCES users (user_id)" in ddl
    )


def test_system_config_string_primary_key_uniqueness(db_session: Session) -> None:
    admin = _create_admin(db_session)
    db_session.add(_make_config(admin.user_id, config_key="limit.min_payment"))
    db_session.commit()

    db_session.add(
        _make_config(
            admin.user_id,
            config_key="limit.min_payment",
            config_value="10.00",
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize(
    "key,value,data_type",
    [
        ("fee.electricity", "2.50", ConfigDataType.DECIMAL),
        ("velocity.max_payments", "5", ConfigDataType.INTEGER),
        ("feature.netco_enabled", "false", ConfigDataType.BOOLEAN),
        ("promo.electroco.start_date", "2026-12-01", ConfigDataType.DATE),
        ("support.channel", "SMS", ConfigDataType.STRING),
    ],
)
def test_system_config_stores_raw_values_and_allowed_data_types(
    db_session: Session,
    key: str,
    value: str,
    data_type: ConfigDataType,
) -> None:
    admin = _create_admin(db_session)
    config = _make_config(
        admin.user_id,
        config_key=key,
        config_value=value,
        data_type=data_type,
        description=None,
    )
    db_session.add(config)
    db_session.commit()

    db_session.expire_all()
    loaded = db_session.get(SystemConfig, key)
    assert loaded is not None
    assert loaded.config_key == key
    assert isinstance(loaded.config_value, str)
    assert loaded.config_value == value
    assert loaded.data_type == data_type.value
    assert loaded.description is None
    assert loaded.updated_by_admin.user_id == admin.user_id


def test_system_config_rejects_disallowed_data_type(db_session: Session) -> None:
    admin = _create_admin(db_session)
    db_session.add(_make_config(admin.user_id, data_type="Float"))
    with pytest.raises(IntegrityError, match="CHECK constraint failed"):
        db_session.commit()
    db_session.rollback()


def test_system_config_enforces_admin_fk(db_session: Session) -> None:
    db_session.add(_make_config(uuid.uuid4()))
    with pytest.raises(IntegrityError, match="FOREIGN KEY constraint failed"):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize(
    "missing_field",
    ["config_key", "config_value", "data_type", "updated_by_admin_id"],
)
def test_system_config_requires_non_nullable_fields(
    db_session: Session, missing_field: str
) -> None:
    admin = _create_admin(db_session)
    kwargs: dict[str, object] = {
        "config_key": "limit.daily_basic",
        "config_value": "5000.00",
        "data_type": ConfigDataType.DECIMAL,
        "updated_by_admin_id": admin.user_id,
    }
    kwargs.pop(missing_field)
    db_session.add(SystemConfig(**kwargs))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_system_config_updated_at_utc_default_and_onupdate(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SQLite unit test: deterministically verifies UTC default and ORM onupdate.

    Note: PostgreSQL TIMESTAMPTZ round-trip preservation still requires live
    PostgreSQL verification.
    """
    from app.modules.system_configs import models as config_models

    t_initial = datetime(2026, 12, 20, 1, 50, 0, tzinfo=timezone.utc)
    t_updated = datetime(2026, 12, 20, 1, 55, 0, tzinfo=timezone.utc)
    current_time = t_initial

    class _FakeDateTime:
        @staticmethod
        def now(tz: timezone | None = None) -> datetime:
            return current_time if tz is None else current_time.astimezone(tz)

    monkeypatch.setattr(config_models, "datetime", _FakeDateTime)

    admin = _create_admin(db_session)
    config = _make_config(admin.user_id)
    db_session.add(config)
    db_session.commit()

    assert config.updated_at == t_initial
    assert config.updated_at.tzinfo is timezone.utc

    current_time = t_updated
    config.config_value = "3.00"
    db_session.commit()

    db_session.expire_all()
    loaded = db_session.get(SystemConfig, config.config_key)
    assert loaded is not None
    assert loaded.updated_at.replace(tzinfo=None) == t_updated.replace(tzinfo=None)
