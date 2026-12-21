from collections.abc import Generator
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.core.base import Base
from app.modules.billers.exceptions import (
    BillerNotFoundError,
    DuplicateBillerCodeError,
    InvalidBillerDataError,
)
from app.modules.billers.models import Biller, BillerService
from app.modules.billers.schemas import (
    BillerCreate,
    BillerServiceCreate,
    BillerServiceUpdate,
    BillerUpdate,
)
from app.modules.billers.services import BillerManagementService


@pytest.fixture
def db_session() -> Generator[Session, None, None]:
    engine = create_engine("sqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(connection, _record) -> None:
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(bind=engine, tables=[Biller.__table__, BillerService.__table__])
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = factory()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _create_biller(service: BillerManagementService, code: str = "ELECTROCO") -> Biller:
    return service.create_biller(
        BillerCreate(name=" ElectroCo ", code=code, protocol_type="REST_JSON")
    )


def test_create_biller_normalizes_name_and_code(db_session: Session) -> None:
    service = BillerManagementService(db_session)
    biller = _create_biller(service, " electroco ")
    db_session.commit()
    assert biller.name == "ElectroCo"
    assert biller.code == "ELECTROCO"
    assert biller.is_active is True


def test_duplicate_biller_code_is_case_insensitive(db_session: Session) -> None:
    service = BillerManagementService(db_session)
    _create_biller(service)
    with pytest.raises(DuplicateBillerCodeError):
        service.create_biller(
            BillerCreate(name="Duplicate", code="electroco", protocol_type="REST_JSON")
        )


def test_update_biller_and_soft_disable(db_session: Session) -> None:
    service = BillerManagementService(db_session)
    biller = _create_biller(service)
    updated = service.update_biller(
        biller.biller_id,
        BillerUpdate(name="ElectroCo Egypt", is_active=False),
    )
    db_session.commit()
    assert updated.name == "ElectroCo Egypt"
    assert updated.is_active is False
    with pytest.raises(BillerNotFoundError):
        service.get_biller(biller.biller_id)
    assert service.get_biller(biller.biller_id, include_inactive=True).is_active is False


def test_create_and_list_only_active_services(db_session: Session) -> None:
    service = BillerManagementService(db_session)
    biller = _create_biller(service)
    item = service.create_service(
        biller.biller_id,
        BillerServiceCreate(
            service_name="Residential Electricity",
            category="Electricity",
            required_input_fields={"meter_number": {"type": "string", "required": True}},
            min_amount=Decimal("5.00"),
            max_amount=Decimal("10000.00"),
            supports_live_inquiry=True,
        ),
    )
    service.update_service(item.service_id, BillerServiceUpdate(is_active=False))
    db_session.commit()
    assert service.list_services(biller.biller_id) == []
    assert len(service.list_services(biller.biller_id, include_inactive=True)) == 1


def test_service_amount_range_cannot_be_inverted_on_update(db_session: Session) -> None:
    service = BillerManagementService(db_session)
    biller = _create_biller(service)
    item = service.create_service(
        biller.biller_id,
        BillerServiceCreate(
            service_name="Water",
            category="Water",
            required_input_fields={"account_number": {"type": "string"}},
            min_amount=Decimal("10.00"),
            max_amount=Decimal("100.00"),
            supports_live_inquiry=False,
        ),
    )
    with pytest.raises(InvalidBillerDataError):
        service.update_service(item.service_id, BillerServiceUpdate(max_amount=Decimal("5.00")))
