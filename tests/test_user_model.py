import uuid
from collections.abc import Generator

import pytest
from sqlalchemy import CheckConstraint, UniqueConstraint, create_engine
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateIndex, CreateTable

from app.core.base import Base
from app.modules.users.models import AccountStatus, User, UserRole, VerificationLevel


@pytest.fixture
def db_session() -> Generator[Session, None, None]:
    """Provide an isolated in-memory database session with the users table."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine, tables=[User.__table__])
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


def _make_user(**overrides: object) -> User:
    data: dict[str, object] = {
        "full_name": "Ahmed Hassan",
        "email": "ahmed@example.com",
        "phone_number": "+201001234567",
        "password_hash": "$argon2id$v=19$example-hash",
        "role": UserRole.CUSTOMER,
    }
    data.update(overrides)
    return User(**data)


def test_user_registered_in_base_metadata_with_expected_schema() -> None:
    assert "users" in Base.metadata.tables

    table = Base.metadata.tables["users"]
    assert set(table.columns.keys()) == {
        "user_id",
        "full_name",
        "email",
        "phone_number",
        "password_hash",
        "role",
        "verification_level",
        "account_status",
        "blocked_until",
        "created_at",
    }
    assert [col.name for col in table.primary_key.columns] == ["user_id"]
    assert table.c.blocked_until.nullable is True
    assert table.c.email.nullable is False
    assert table.c.phone_number.nullable is False
    assert table.c.password_hash.nullable is False
    assert table.c.role.nullable is False
    assert table.c.created_at.nullable is False

    unique_names = {
        c.name for c in table.constraints if isinstance(c, UniqueConstraint)
    }
    assert {"uq_users_email", "uq_users_phone_number"} <= unique_names

    check_names = {
        c.name for c in table.constraints if isinstance(c, CheckConstraint)
    }
    assert {
        "ck_users_role",
        "ck_users_verification_level",
        "ck_users_account_status",
    } <= check_names

    indexes = {idx.name: idx for idx in table.indexes}
    assert "uq_users_email_lower" in indexes
    assert indexes["uq_users_email_lower"].unique is True


def test_user_postgresql_ddl_compilation() -> None:
    ddl = str(CreateTable(User.__table__).compile(dialect=postgresql.dialect()))
    assert "user_id UUID NOT NULL" in ddl
    assert "blocked_until TIMESTAMP WITH TIME ZONE" in ddl
    assert "created_at TIMESTAMP WITH TIME ZONE" in ddl
    assert "CONSTRAINT pk_users PRIMARY KEY (user_id)" in ddl
    assert "CONSTRAINT uq_users_email UNIQUE (email)" in ddl
    assert "CONSTRAINT uq_users_phone_number UNIQUE (phone_number)" in ddl
    assert "CONSTRAINT ck_users_role CHECK" in ddl
    assert "CONSTRAINT ck_users_verification_level CHECK" in ddl
    assert "CONSTRAINT ck_users_account_status CHECK" in ddl

    lower_email_index = next(
        idx for idx in User.__table__.indexes if idx.name == "uq_users_email_lower"
    )
    index_ddl = str(CreateIndex(lower_email_index).compile(dialect=postgresql.dialect()))
    assert "CREATE UNIQUE INDEX uq_users_email_lower ON users (lower(email))" == index_ddl


def test_user_uuid_generation_and_defaults(db_session: Session) -> None:
    user1 = _make_user(email="one@example.com", phone_number="+201001111111")
    user2 = _make_user(email="two@example.com", phone_number="+201002222222")

    db_session.add_all([user1, user2])
    db_session.commit()

    assert isinstance(user1.user_id, uuid.UUID)
    assert user1.user_id.version == 4
    assert isinstance(user2.user_id, uuid.UUID)
    assert user2.user_id.version == 4
    assert user1.user_id != user2.user_id

    assert user1.verification_level == VerificationLevel.BASIC
    assert user1.account_status == AccountStatus.ACTIVE
    assert user1.blocked_until is None
    assert user1.created_at is not None


def test_user_email_must_be_unique(db_session: Session) -> None:
    db_session.add(_make_user(email="dup@example.com", phone_number="+201001111111"))
    db_session.commit()

    db_session.add(_make_user(email="dup@example.com", phone_number="+201002222222"))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize(
    "conflicting_email",
    [
        "AHMED@EXAMPLE.COM",
        "Ahmed@Example.com",
        "aHmEd@eXaMpLe.CoM",
    ],
)
def test_user_email_must_be_unique_case_insensitive(
    db_session: Session, conflicting_email: str
) -> None:
    """Verify the DB functional unique index rejects case-only email duplicates."""
    db_session.add(_make_user(email="ahmed@example.com", phone_number="+201001111111"))
    db_session.commit()

    db_session.add(
        _make_user(email=conflicting_email, phone_number="+201002222222")
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_user_phone_number_must_be_unique(db_session: Session) -> None:
    db_session.add(_make_user(email="first@example.com", phone_number="+201009999999"))
    db_session.commit()

    db_session.add(_make_user(email="second@example.com", phone_number="+201009999999"))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize("role", list(UserRole))
def test_user_accepts_allowed_roles(db_session: Session, role: UserRole) -> None:
    user = _make_user(
        email=f"{role.value.lower()}@example.com",
        phone_number=f"+20100000000{list(UserRole).index(role)}",
        role=role,
    )
    db_session.add(user)
    db_session.commit()
    assert user.role == role.value


@pytest.mark.parametrize("level", list(VerificationLevel))
def test_user_accepts_allowed_verification_levels(
    db_session: Session, level: VerificationLevel
) -> None:
    user = _make_user(
        email=f"lvl-{level.value.lower()}@example.com",
        phone_number=f"+20101000000{list(VerificationLevel).index(level)}",
        verification_level=level,
    )
    db_session.add(user)
    db_session.commit()
    assert user.verification_level == level.value


@pytest.mark.parametrize("status", list(AccountStatus))
def test_user_accepts_allowed_account_statuses(
    db_session: Session, status: AccountStatus
) -> None:
    user = _make_user(
        email=f"st-{status.value.lower()}@example.com",
        phone_number=f"+20102000000{list(AccountStatus).index(status)}",
        account_status=status,
    )
    db_session.add(user)
    db_session.commit()
    assert user.account_status == status.value


@pytest.mark.parametrize(
    "field,invalid_value",
    [
        ("role", "SuperAdmin"),
        ("verification_level", "Gold"),
        ("account_status", "Suspended"),
    ],
)
def test_user_rejects_disallowed_values(
    db_session: Session, field: str, invalid_value: str
) -> None:
    db_session.add(_make_user(**{field: invalid_value}))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_user_requires_role(db_session: Session) -> None:
    user = User(
        full_name="No Role",
        email="norole@example.com",
        phone_number="+201033333333",
        password_hash="$argon2id$v=19$example-hash",
    )
    db_session.add(user)
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()
