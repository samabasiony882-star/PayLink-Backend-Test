import uuid
from collections.abc import Generator

import pytest
from sqlalchemy import CheckConstraint, UniqueConstraint, create_engine
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateIndex, CreateTable

from app.core.base import Base
from app.modules.billers.models import Biller, ProtocolType


@pytest.fixture
def db_session() -> Generator[Session, None, None]:
    """Provide an isolated in-memory SQLite session with the billers table."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine, tables=[Biller.__table__])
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


def _make_biller(**overrides: object) -> Biller:
    data: dict[str, object] = {
        "name": "ElectroCo",
        "code": "ELECTROCO",
        "protocol_type": ProtocolType.REST_JSON,
    }
    data.update(overrides)
    return Biller(**data)


def test_biller_registered_in_base_metadata_with_expected_schema() -> None:
    assert "billers" in Base.metadata.tables

    table = Base.metadata.tables["billers"]
    assert set(table.columns.keys()) == {
        "biller_id",
        "name",
        "code",
        "protocol_type",
        "is_active",
        "created_at",
    }
    assert [col.name for col in table.primary_key.columns] == ["biller_id"]
    assert table.c.name.nullable is False
    assert table.c.code.nullable is False
    assert table.c.protocol_type.nullable is False
    assert table.c.is_active.nullable is False
    assert table.c.created_at.nullable is False

    unique_names = {
        c.name for c in table.constraints if isinstance(c, UniqueConstraint)
    }
    assert "uq_billers_code" not in unique_names

    indexes = {idx.name: idx for idx in table.indexes}
    assert "uq_billers_code_lower" in indexes
    assert indexes["uq_billers_code_lower"].unique is True

    check_names = {
        c.name for c in table.constraints if isinstance(c, CheckConstraint)
    }
    assert "ck_billers_protocol_type" in check_names


def test_biller_postgresql_ddl_compilation() -> None:
    ddl = str(CreateTable(Biller.__table__).compile(dialect=postgresql.dialect()))
    assert "biller_id UUID NOT NULL" in ddl
    assert "name VARCHAR(255) NOT NULL" in ddl
    assert "code VARCHAR(50) NOT NULL" in ddl
    assert "protocol_type VARCHAR(20) NOT NULL" in ddl
    assert "is_active BOOLEAN DEFAULT true NOT NULL" in ddl
    assert "created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in ddl
    assert "CONSTRAINT pk_billers PRIMARY KEY (biller_id)" in ddl
    assert "CONSTRAINT uq_billers_code UNIQUE (code)" not in ddl
    assert (
        "CONSTRAINT ck_billers_protocol_type CHECK "
        "(protocol_type IN ('REST_JSON', 'SOAP_XML', 'ASYNC_REST', 'BATCH_CSV'))"
        in ddl
    )

    lower_code_index = next(
        idx for idx in Biller.__table__.indexes if idx.name == "uq_billers_code_lower"
    )
    index_ddl = str(CreateIndex(lower_code_index).compile(dialect=postgresql.dialect()))
    assert index_ddl == "CREATE UNIQUE INDEX uq_billers_code_lower ON billers (lower(code))"


def test_biller_uuid_generation_and_defaults(db_session: Session) -> None:
    biller1 = _make_biller(name="ElectroCo", code="ELECTROCO")
    biller2 = _make_biller(
        name="AquaCo",
        code="AQUACO",
        protocol_type=ProtocolType.SOAP_XML,
    )
    db_session.add_all([biller1, biller2])
    db_session.commit()

    assert isinstance(biller1.biller_id, uuid.UUID)
    assert biller1.biller_id.version == 4
    assert isinstance(biller2.biller_id, uuid.UUID)
    assert biller2.biller_id.version == 4
    assert biller1.biller_id != biller2.biller_id

    assert biller1.is_active is True
    assert biller1.created_at is not None


@pytest.mark.parametrize(
    "missing_field",
    ["name", "code", "protocol_type"],
)
def test_biller_requires_non_nullable_fields(
    db_session: Session, missing_field: str
) -> None:
    kwargs: dict[str, object] = {
        "name": "ElectroCo",
        "code": "ELECTROCO",
        "protocol_type": ProtocolType.REST_JSON,
    }
    kwargs.pop(missing_field)
    db_session.add(Biller(**kwargs))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_biller_code_must_be_unique(db_session: Session) -> None:
    db_session.add(_make_biller(name="ElectroCo", code="ELECTROCO"))
    db_session.commit()

    db_session.add(_make_biller(name="ElectroCo Duplicate", code="ELECTROCO"))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize(
    "conflicting_code",
    ["electroco", "ElectroCo", "eLeCtRoCo"],
)
def test_biller_code_must_be_unique_case_insensitive(
    db_session: Session, conflicting_code: str
) -> None:
    """Verify uq_billers_code_lower rejects case-only duplicate biller codes."""
    db_session.add(_make_biller(name="ElectroCo", code="ELECTROCO"))
    db_session.commit()

    db_session.add(_make_biller(name="ElectroCo Conflict", code=conflicting_code))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


@pytest.mark.parametrize("protocol_type", list(ProtocolType))
def test_biller_accepts_allowed_protocol_types(
    db_session: Session, protocol_type: ProtocolType
) -> None:
    biller = _make_biller(
        name=f"Biller {protocol_type.value}",
        code=f"CODE_{protocol_type.value}",
        protocol_type=protocol_type,
    )
    db_session.add(biller)
    db_session.commit()
    assert biller.protocol_type == protocol_type.value


def test_biller_rejects_disallowed_protocol_type(db_session: Session) -> None:
    db_session.add(_make_biller(protocol_type="GRPC"))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()
