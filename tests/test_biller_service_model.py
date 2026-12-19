import uuid
from collections.abc import Generator
from decimal import Decimal

import pytest
from sqlalchemy import (
    CheckConstraint,
    ForeignKeyConstraint,
    Numeric,
    create_engine,
    event,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateTable

from app.core.base import Base
from app.modules.billers.models import (
    Biller,
    BillerService,
    ProtocolType,
    ServiceCategory,
)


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
        tables=[Biller.__table__, BillerService.__table__],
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


def _create_biller(session: Session, code: str = "ELECTROCO") -> Biller:
    biller = Biller(
        name=f"Biller {code}",
        code=code,
        protocol_type=ProtocolType.REST_JSON,
    )
    session.add(biller)
    session.flush()
    return biller


def _make_service(biller_id: uuid.UUID, **overrides: object) -> BillerService:
    data: dict[str, object] = {
        "biller_id": biller_id,
        "service_name": "Residential Electricity",
        "category": ServiceCategory.ELECTRICITY,
        "required_input_fields": {"meter_number": {"type": "string", "required": True}},
        "min_amount": Decimal("5.00"),
        "max_amount": Decimal("10000.00"),
        "supports_live_inquiry": True,
    }
    data.update(overrides)
    return BillerService(**data)


def test_biller_service_registered_in_base_metadata_with_expected_schema() -> None:
    assert "biller_services" in Base.metadata.tables

    table = Base.metadata.tables["biller_services"]
    assert set(table.columns.keys()) == {
        "service_id",
        "biller_id",
        "service_name",
        "category",
        "required_input_fields",
        "min_amount",
        "max_amount",
        "supports_live_inquiry",
        "is_active",
    }
    assert [col.name for col in table.primary_key.columns] == ["service_id"]

    assert isinstance(table.c.min_amount.type, Numeric)
    assert table.c.min_amount.type.precision == 12
    assert table.c.min_amount.type.scale == 2
    assert table.c.min_amount.type.asdecimal is True

    assert isinstance(table.c.max_amount.type, Numeric)
    assert table.c.max_amount.type.precision == 12
    assert table.c.max_amount.type.scale == 2
    assert table.c.max_amount.type.asdecimal is True

    fk_names = {
        c.name for c in table.constraints if isinstance(c, ForeignKeyConstraint)
    }
    assert "fk_biller_services_biller_id_billers" in fk_names

    check_names = {
        c.name for c in table.constraints if isinstance(c, CheckConstraint)
    }
    assert {
        "ck_biller_services_category",
        "ck_biller_services_min_amount",
        "ck_biller_services_max_amount",
        "ck_biller_services_amount_range",
    } <= check_names


def test_biller_service_postgresql_ddl_compilation() -> None:
    """Verify PostgreSQL DDL uses native JSONB, UUID, NUMERIC(12, 2), and constraints."""
    ddl = str(CreateTable(BillerService.__table__).compile(dialect=postgresql.dialect()))
    assert "service_id UUID NOT NULL" in ddl
    assert "biller_id UUID NOT NULL" in ddl
    assert "service_name VARCHAR(255) NOT NULL" in ddl
    assert "category VARCHAR(20) NOT NULL" in ddl
    assert "required_input_fields JSONB NOT NULL" in ddl
    assert "min_amount NUMERIC(12, 2) NOT NULL" in ddl
    assert "max_amount NUMERIC(12, 2) NOT NULL" in ddl
    assert "supports_live_inquiry BOOLEAN NOT NULL" in ddl
    assert "is_active BOOLEAN DEFAULT true NOT NULL" in ddl
    assert "CONSTRAINT pk_biller_services PRIMARY KEY (service_id)" in ddl
    assert (
        "CONSTRAINT fk_biller_services_biller_id_billers FOREIGN KEY(biller_id) "
        "REFERENCES billers (biller_id)" in ddl
    )
    assert (
        "CONSTRAINT ck_biller_services_category CHECK "
        "(category IN ('Electricity', 'Water', 'Mobile', 'Internet'))" in ddl
    )
    assert "CONSTRAINT ck_biller_services_min_amount CHECK (min_amount >= 0)" in ddl
    assert "CONSTRAINT ck_biller_services_max_amount CHECK (max_amount >= 0)" in ddl
    assert (
        "CONSTRAINT ck_biller_services_amount_range CHECK (max_amount >= min_amount)"
        in ddl
    )


def test_biller_service_uuid_generation_defaults_and_json_roundtrip(
    db_session: Session,
) -> None:
    """SQLite unit test: checks UUID v4, defaults, Decimal, and generic JSON round-trip.

    Note: SQLite uses JSON, not PostgreSQL JSONB; PostgreSQL JSONB behavior must
    still be verified against a live PostgreSQL database.
    """
    biller = _create_biller(db_session)
    fields = {"meter_number": {"type": "string", "min_length": 8, "required": True}}
    s1 = _make_service(biller.biller_id, required_input_fields=fields)
    s2 = _make_service(biller.biller_id, service_name="Commercial Electricity")
    db_session.add_all([s1, s2])
    db_session.commit()

    db_session.expire_all()
    loaded = db_session.get(BillerService, s1.service_id)
    assert loaded is not None
    assert isinstance(loaded.service_id, uuid.UUID)
    assert loaded.service_id.version == 4
    assert s1.service_id != s2.service_id
    assert loaded.is_active is True
    assert loaded.required_input_fields == fields
    assert isinstance(loaded.min_amount, Decimal)
    assert isinstance(loaded.max_amount, Decimal)
    assert loaded.min_amount == Decimal("5.00")
    assert loaded.max_amount == Decimal("10000.00")


def test_biller_service_requires_existing_biller_fk(db_session: Session) -> None:
    db_session.add(_make_service(uuid.uuid4()))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize(
    "missing_field",
    [
        "service_name",
        "category",
        "required_input_fields",
        "min_amount",
        "max_amount",
        "supports_live_inquiry",
    ],
)
def test_biller_service_requires_non_nullable_fields(
    db_session: Session, missing_field: str
) -> None:
    biller = _create_biller(db_session)
    kwargs: dict[str, object] = {
        "biller_id": biller.biller_id,
        "service_name": "Residential Electricity",
        "category": ServiceCategory.ELECTRICITY,
        "required_input_fields": {"meter_number": "string"},
        "min_amount": Decimal("5.00"),
        "max_amount": Decimal("1000.00"),
        "supports_live_inquiry": True,
    }
    kwargs.pop(missing_field)
    db_session.add(BillerService(**kwargs))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize("category", list(ServiceCategory))
def test_biller_service_accepts_allowed_categories(
    db_session: Session, category: ServiceCategory
) -> None:
    biller = _create_biller(db_session, code=f"CODE_{category.value.upper()}")
    service = _make_service(biller.biller_id, category=category)
    db_session.add(service)
    db_session.commit()
    assert service.category == category.value


def test_biller_service_rejects_disallowed_category(db_session: Session) -> None:
    biller = _create_biller(db_session)
    db_session.add(_make_service(biller.biller_id, category="Gas"))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize(
    "min_amount,max_amount",
    [
        (Decimal("-0.01"), Decimal("100.00")),
        (Decimal("10.00"), Decimal("-1.00")),
        (Decimal("200.00"), Decimal("100.00")),
    ],
)
def test_biller_service_rejects_invalid_amounts(
    db_session: Session, min_amount: Decimal, max_amount: Decimal
) -> None:
    biller = _create_biller(db_session)
    db_session.add(
        _make_service(biller.biller_id, min_amount=min_amount, max_amount=max_amount)
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()
