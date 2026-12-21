import uuid
from collections.abc import Generator
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import (
    CheckConstraint,
    Engine,
    ForeignKeyConstraint,
    Numeric,
    UniqueConstraint,
    create_engine,
    event,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateTable

from app.core.base import Base
from app.modules.users.models import User, UserRole
from app.modules.wallets.models import Wallet


@pytest.fixture
def db_session() -> Generator[Session, None, None]:
    """Provide an isolated in-memory database session with foreign keys enabled."""
    engine = create_engine("sqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def _enable_sqlite_fks(dbapi_connection: object, _record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(bind=engine, tables=[User.__table__, Wallet.__table__])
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


def _create_user(session: Session, suffix: str = "1") -> User:
    user = User(
        full_name=f"User {suffix}",
        email=f"user{suffix}@example.com",
        phone_number=f"+20100000000{suffix}",
        password_hash="$argon2id$v=19$example-hash",
        role=UserRole.CUSTOMER,
    )
    session.add(user)
    session.flush()
    return user


def test_wallet_registered_in_base_metadata_with_expected_schema() -> None:
    assert "wallets" in Base.metadata.tables

    table = Base.metadata.tables["wallets"]
    assert set(table.columns.keys()) == {
        "wallet_id",
        "user_id",
        "currency",
        "available_balance",
        "held_balance",
        "updated_at",
    }
    assert [col.name for col in table.primary_key.columns] == ["wallet_id"]

    assert isinstance(table.c.available_balance.type, Numeric)
    assert table.c.available_balance.type.precision == 12
    assert table.c.available_balance.type.scale == 2
    assert table.c.available_balance.type.asdecimal is True

    assert isinstance(table.c.held_balance.type, Numeric)
    assert table.c.held_balance.type.precision == 12
    assert table.c.held_balance.type.scale == 2
    assert table.c.held_balance.type.asdecimal is True

    unique_names = {
        c.name for c in table.constraints if isinstance(c, UniqueConstraint)
    }
    assert "uq_wallets_user_id" in unique_names

    fk_names = {
        c.name for c in table.constraints if isinstance(c, ForeignKeyConstraint)
    }
    assert "fk_wallets_user_id_users" in fk_names

    check_names = {
        c.name for c in table.constraints if isinstance(c, CheckConstraint)
    }
    assert {
        "ck_wallets_available_balance",
        "ck_wallets_held_balance",
    } <= check_names


def test_wallet_postgresql_ddl_compilation() -> None:
    ddl = str(CreateTable(Wallet.__table__).compile(dialect=postgresql.dialect()))
    assert "wallet_id UUID NOT NULL" in ddl
    assert "user_id UUID NOT NULL" in ddl
    assert "currency VARCHAR(3) DEFAULT 'EGP' NOT NULL" in ddl
    assert "available_balance NUMERIC(12, 2) DEFAULT '0.00' NOT NULL" in ddl
    assert "held_balance NUMERIC(12, 2) DEFAULT '0.00' NOT NULL" in ddl
    assert "updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in ddl
    assert "CONSTRAINT pk_wallets PRIMARY KEY (wallet_id)" in ddl
    assert "CONSTRAINT uq_wallets_user_id UNIQUE (user_id)" in ddl
    assert (
        "CONSTRAINT fk_wallets_user_id_users FOREIGN KEY(user_id) "
        "REFERENCES users (user_id)" in ddl
    )
    assert "CONSTRAINT ck_wallets_available_balance CHECK (available_balance >= 0)" in ddl
    assert "CONSTRAINT ck_wallets_held_balance CHECK (held_balance >= 0)" in ddl


def test_wallet_uuid_generation_and_defaults(db_session: Session) -> None:
    user1 = _create_user(db_session, "1")
    user2 = _create_user(db_session, "2")

    wallet1 = Wallet(user_id=user1.user_id)
    wallet2 = Wallet(user_id=user2.user_id)
    db_session.add_all([wallet1, wallet2])
    db_session.commit()

    assert isinstance(wallet1.wallet_id, uuid.UUID)
    assert wallet1.wallet_id.version == 4
    assert isinstance(wallet2.wallet_id, uuid.UUID)
    assert wallet2.wallet_id.version == 4
    assert wallet1.wallet_id != wallet2.wallet_id

    assert wallet1.currency == "EGP"
    assert isinstance(wallet1.available_balance, Decimal)
    assert isinstance(wallet1.held_balance, Decimal)
    assert wallet1.available_balance == Decimal("0.00")
    assert wallet1.held_balance == Decimal("0.00")
    # Note: expire_on_commit=False keeps the Python-side UTC default in memory;
    # this does NOT prove database timezone round-tripping.
    assert wallet1.updated_at is not None
    assert wallet1.updated_at.tzinfo is not None


def test_wallet_updated_at_reloaded_after_expire_sqlite(db_session: Session) -> None:
    """SQLite unit test: reload after expire drops tzinfo (does not prove PG behavior)."""
    user = _create_user(db_session, "1")
    explicit_utc = datetime(2026, 12, 19, 12, 30, 45, tzinfo=timezone.utc)
    wallet = Wallet(user_id=user.user_id, updated_at=explicit_utc)
    db_session.add(wallet)
    db_session.commit()

    db_session.expire_all()
    loaded = db_session.get(Wallet, wallet.wallet_id)
    assert loaded is not None
    assert isinstance(loaded.updated_at, datetime)
    assert loaded.updated_at.replace(tzinfo=None) == explicit_utc.replace(tzinfo=None)
    # SQLite returns naive datetimes even for DateTime(timezone=True).
    assert loaded.updated_at.tzinfo is None


def test_wallet_preserves_decimal_precision(db_session: Session) -> None:
    user = _create_user(db_session, "1")
    wallet = Wallet(
        user_id=user.user_id,
        available_balance=Decimal("12345.67"),
        held_balance=Decimal("250.50"),
    )
    db_session.add(wallet)
    db_session.commit()

    db_session.expire_all()
    loaded = db_session.get(Wallet, wallet.wallet_id)
    assert loaded is not None
    assert isinstance(loaded.available_balance, Decimal)
    assert isinstance(loaded.held_balance, Decimal)
    assert loaded.available_balance == Decimal("12345.67")
    assert loaded.held_balance == Decimal("250.50")


@pytest.mark.parametrize(
    "field",
    ["available_balance", "held_balance"],
)
def test_wallet_rejects_negative_balances(db_session: Session, field: str) -> None:
    user = _create_user(db_session, "1")
    wallet = Wallet(user_id=user.user_id, **{field: Decimal("-0.01")})
    db_session.add(wallet)
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_wallet_enforces_one_wallet_per_user(db_session: Session) -> None:
    user = _create_user(db_session, "1")
    db_session.add(Wallet(user_id=user.user_id))
    db_session.commit()

    db_session.add(Wallet(user_id=user.user_id))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_wallet_requires_existing_user_fk(db_session: Session) -> None:
    db_session.add(Wallet(user_id=uuid.uuid4()))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_wallet_user_relationship(db_session: Session) -> None:
    user = _create_user(db_session, "1")
    wallet = Wallet(user=user)
    db_session.add(wallet)
    db_session.commit()

    db_session.expire_all()
    loaded = db_session.get(Wallet, wallet.wallet_id)
    assert loaded is not None
    assert loaded.user_id == user.user_id
    assert loaded.user.user_id == user.user_id
    assert loaded.user.email == user.email


@pytest.mark.integration
def test_wallet_updated_at_timezone_roundtrip_postgresql(
    pg_test_engine: Engine,
) -> None:
    """PostgreSQL integration test: TIMESTAMPTZ preserves UTC timezone on reload.

    Runs entirely inside an outer transaction that is rolled back on exit so
    no tables or rows are left behind in TEST_DATABASE_URL.
    """
    explicit_utc = datetime(2026, 12, 19, 12, 30, 45, tzinfo=timezone.utc)

    with pg_test_engine.connect() as connection:
        outer_tx = connection.begin()
        try:
            Base.metadata.create_all(
                bind=connection,
                tables=[User.__table__, Wallet.__table__],
            )
            session = Session(
                bind=connection,
                autoflush=False,
                expire_on_commit=False,
                join_transaction_mode="create_savepoint",
            )
            try:
                unique_token = uuid.uuid4().hex[:8]
                user = User(
                    full_name=f"TZ Test User {unique_token}",
                    email=f"wallet-tz-{unique_token}@example.com",
                    phone_number=f"+2010{uuid.uuid4().int % 100_000_000:08d}",
                    password_hash="$argon2id$v=19$example-hash",
                    role=UserRole.CUSTOMER,
                )
                session.add(user)
                session.flush()
                wallet = Wallet(user_id=user.user_id, updated_at=explicit_utc)
                session.add(wallet)
                session.commit()

                session.expire_all()
                loaded = session.get(Wallet, wallet.wallet_id)
                assert loaded is not None
                assert loaded.updated_at.tzinfo is not None
                assert loaded.updated_at.utcoffset() == timedelta(0)
                assert loaded.updated_at == explicit_utc
            finally:
                session.close()
        finally:
            outer_tx.rollback()
