import uuid
from collections.abc import Generator
from datetime import datetime, timezone

import pytest
from sqlalchemy import (
    JSON,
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
from app.modules.audit_logs.models import AuditLog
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
        tables=[User.__table__, AuditLog.__table__],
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


def _create_user(session: Session, *, role: UserRole = UserRole.ADMIN) -> User:
    token = uuid.uuid4().hex[:8]
    user = User(
        full_name=f"User {token}",
        email=f"user-{token}@example.com",
        phone_number=f"+2010{uuid.uuid4().int % 100_000_000:08d}",
        password_hash="$argon2id$v=19$example-hash",
        role=role,
    )
    session.add(user)
    session.flush()
    return user


def _make_audit_log(actor_user_id: uuid.UUID, **overrides: object) -> AuditLog:
    data: dict[str, object] = {
        "actor_user_id": actor_user_id,
        "action_type": "BILLER_DISABLED",
        "entity_type": "biller",
        "entity_id": uuid.uuid4(),
        "old_value": {"is_active": True},
        "new_value": {"is_active": False},
        "reason": "Scheduled maintenance",
    }
    data.update(overrides)
    return AuditLog(**data)


def test_audit_log_registered_in_base_metadata_with_expected_schema() -> None:
    assert "audit_logs" in Base.metadata.tables

    table = Base.metadata.tables["audit_logs"]
    assert set(table.columns.keys()) == {
        "audit_id",
        "actor_user_id",
        "action_type",
        "entity_type",
        "entity_id",
        "old_value",
        "new_value",
        "reason",
        "created_at",
    }
    assert len(table.columns) == 9
    assert [col.name for col in table.primary_key.columns] == ["audit_id"]

    assert table.c.old_value.nullable is True
    assert table.c.new_value.nullable is True
    for col_name in (
        "audit_id",
        "actor_user_id",
        "action_type",
        "entity_type",
        "entity_id",
        "reason",
        "created_at",
    ):
        assert table.c[col_name].nullable is False

    assert isinstance(table.c.action_type.type, String)
    assert table.c.action_type.type.length == 100
    assert isinstance(table.c.entity_type.type, String)
    assert table.c.entity_type.type.length == 100
    assert isinstance(table.c.old_value.type, JSON)
    assert isinstance(table.c.new_value.type, JSON)
    assert isinstance(table.c.reason.type, Text)

    # No extra uniqueness constraints, check constraints, or indexes invented.
    assert [c for c in table.constraints if isinstance(c, UniqueConstraint)] == []
    assert [c for c in table.constraints if isinstance(c, CheckConstraint)] == []
    assert len(table.indexes) == 0

    fk_names = {
        c.name for c in table.constraints if isinstance(c, ForeignKeyConstraint)
    }
    assert fk_names == {"fk_audit_logs_actor_user_id_users"}


def test_audit_log_postgresql_jsonb_variant_and_ddl_compilation() -> None:
    """Verify PostgreSQL compiles UUID, JSONB, TIMESTAMPTZ, and FK correctly."""
    pg_dialect = postgresql.dialect()
    table = AuditLog.__table__
    assert isinstance(
        table.c.old_value.type.dialect_impl(pg_dialect), postgresql.JSONB
    )
    assert isinstance(
        table.c.new_value.type.dialect_impl(pg_dialect), postgresql.JSONB
    )

    ddl = str(CreateTable(table).compile(dialect=pg_dialect))
    assert "audit_id UUID NOT NULL" in ddl
    assert "actor_user_id UUID NOT NULL" in ddl
    assert "action_type VARCHAR(100) NOT NULL" in ddl
    assert "entity_type VARCHAR(100) NOT NULL" in ddl
    assert "entity_id UUID NOT NULL" in ddl
    assert "old_value JSONB" in ddl
    assert "old_value JSONB NOT NULL" not in ddl
    assert "new_value JSONB" in ddl
    assert "new_value JSONB NOT NULL" not in ddl
    assert "reason TEXT NOT NULL" in ddl
    assert "created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in ddl
    assert "CONSTRAINT pk_audit_logs PRIMARY KEY (audit_id)" in ddl
    assert (
        "CONSTRAINT fk_audit_logs_actor_user_id_users "
        "FOREIGN KEY(actor_user_id) REFERENCES users (user_id)" in ddl
    )


def test_audit_log_uuid_generation_json_roundtrip_and_actor_relationship(
    db_session: Session,
) -> None:
    """SQLite unit test: checks UUID v4, generic JSON round-trip, and actor relationship.

    Note: SQLite uses JSON, not PostgreSQL JSONB; PostgreSQL JSONB behavior must
    still be verified against a live PostgreSQL database.
    """
    admin = _create_user(db_session, role=UserRole.ADMIN)
    target_id = uuid.uuid4()
    old_payload = {"is_active": True, "metadata": {"updated_by": "system"}}
    new_payload = {"is_active": False, "metadata": {"updated_by": "admin"}}

    a1 = _make_audit_log(
        admin.user_id,
        entity_id=target_id,
        old_value=old_payload,
        new_value=new_payload,
    )
    a2 = _make_audit_log(
        admin.user_id,
        action_type="ACCOUNT_BLOCKED",
        entity_type="user",
        old_value=None,
        new_value=None,
        reason="Velocity rule triggered",
    )
    db_session.add_all([a1, a2])
    db_session.commit()

    assert isinstance(a1.audit_id, uuid.UUID)
    assert a1.audit_id.version == 4
    assert isinstance(a2.audit_id, uuid.UUID)
    assert a2.audit_id.version == 4
    assert a1.audit_id != a2.audit_id

    db_session.expire_all()
    loaded1 = db_session.get(AuditLog, a1.audit_id)
    loaded2 = db_session.get(AuditLog, a2.audit_id)

    assert loaded1 is not None
    assert loaded1.entity_id == target_id
    assert loaded1.old_value == old_payload
    assert loaded1.new_value == new_payload
    assert loaded1.actor.user_id == admin.user_id
    assert loaded1.created_at is not None

    assert loaded2 is not None
    assert loaded2.old_value is None
    assert loaded2.new_value is None


def test_audit_log_created_at_utc_default(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SQLite unit test: deterministically verifies UTC created_at default.

    Note: PostgreSQL TIMESTAMPTZ round-trip preservation still requires live
    PostgreSQL verification.
    """
    from app.modules.audit_logs import models as audit_models

    fixed_utc = datetime(2026, 12, 20, 1, 50, 0, tzinfo=timezone.utc)

    class _FakeDateTime:
        @staticmethod
        def now(tz: timezone | None = None) -> datetime:
            return fixed_utc if tz is None else fixed_utc.astimezone(tz)

    monkeypatch.setattr(audit_models, "datetime", _FakeDateTime)

    admin = _create_user(db_session)
    record = _make_audit_log(admin.user_id)
    db_session.add(record)
    db_session.commit()

    assert record.created_at == fixed_utc
    assert record.created_at.tzinfo is timezone.utc


def test_audit_log_enforces_actor_user_fk(db_session: Session) -> None:
    db_session.add(_make_audit_log(uuid.uuid4()))
    with pytest.raises(IntegrityError, match="FOREIGN KEY constraint failed"):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize(
    "missing_field",
    ["actor_user_id", "action_type", "entity_type", "entity_id", "reason"],
)
def test_audit_log_requires_non_nullable_fields(
    db_session: Session, missing_field: str
) -> None:
    admin = _create_user(db_session)
    kwargs: dict[str, object] = {
        "actor_user_id": admin.user_id,
        "action_type": "BILLER_DISABLED",
        "entity_type": "biller",
        "entity_id": uuid.uuid4(),
        "reason": "Administrative action",
    }
    kwargs.pop(missing_field)
    db_session.add(AuditLog(**kwargs))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()
