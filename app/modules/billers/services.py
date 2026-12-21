from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.modules.billers.exceptions import (
    BillerNotFoundError,
    BillerServiceNotFoundError,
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


class BillerManagementService:
    """Business operations for billers and their service catalog.

    Transaction ownership stays with the caller (normally the API router).
    Methods flush but never commit, so related operations can be atomic.
    """

    def __init__(self, db: Session) -> None:
        self.db = db

    def create_biller(self, payload: BillerCreate) -> Biller:
        code = payload.code.strip().upper()
        self._ensure_code_available(code)
        biller = Biller(
            name=payload.name.strip(),
            code=code,
            protocol_type=payload.protocol_type.value,
        )
        self.db.add(biller)
        self.db.flush()
        return biller

    def get_biller(self, biller_id: UUID, *, include_inactive: bool = False) -> Biller:
        biller = self.db.get(Biller, biller_id)
        if biller is None or (not include_inactive and not biller.is_active):
            raise BillerNotFoundError("Biller not found.")
        return biller

    def list_billers(self, *, include_inactive: bool = False) -> list[Biller]:
        statement = select(Biller).order_by(Biller.name.asc())
        if not include_inactive:
            statement = statement.where(Biller.is_active.is_(True))
        return list(self.db.scalars(statement).all())

    def update_biller(self, biller_id: UUID, payload: BillerUpdate) -> Biller:
        biller = self.get_biller(biller_id, include_inactive=True)
        changes = payload.model_dump(exclude_unset=True)
        if "code" in changes and changes["code"] is not None:
            changes["code"] = changes["code"].strip().upper()
            self._ensure_code_available(changes["code"], exclude_id=biller_id)
        for field, value in changes.items():
            if value is not None:
                setattr(biller, field, value.value if hasattr(value, "value") else value)
        self.db.flush()
        return biller

    def create_service(
        self, biller_id: UUID, payload: BillerServiceCreate
    ) -> BillerService:
        self.get_biller(biller_id, include_inactive=True)
        service = BillerService(
            biller_id=biller_id,
            service_name=payload.service_name.strip(),
            category=payload.category.value,
            required_input_fields=payload.required_input_fields,
            min_amount=payload.min_amount,
            max_amount=payload.max_amount,
            supports_live_inquiry=payload.supports_live_inquiry,
        )
        self.db.add(service)
        self.db.flush()
        return service

    def get_service(
        self, service_id: UUID, *, include_inactive: bool = False
    ) -> BillerService:
        service = self.db.get(BillerService, service_id)
        if service is None or (not include_inactive and not service.is_active):
            raise BillerServiceNotFoundError("Biller service not found.")
        if not include_inactive:
            biller = self.db.get(Biller, service.biller_id)
            if biller is None or not biller.is_active:
                raise BillerServiceNotFoundError("Biller service not found.")
        return service

    def list_services(
        self,
        biller_id: UUID,
        *,
        include_inactive: bool = False,
    ) -> list[BillerService]:
        biller = self.get_biller(biller_id, include_inactive=include_inactive)
        statement = (
            select(BillerService)
            .where(BillerService.biller_id == biller.biller_id)
            .order_by(BillerService.service_name.asc())
        )
        if not include_inactive:
            statement = statement.where(BillerService.is_active.is_(True))
        return list(self.db.scalars(statement).all())

    def update_service(
        self, service_id: UUID, payload: BillerServiceUpdate
    ) -> BillerService:
        service = self.get_service(service_id, include_inactive=True)
        changes = payload.model_dump(exclude_unset=True)
        min_amount = changes.get("min_amount", service.min_amount)
        max_amount = changes.get("max_amount", service.max_amount)
        if min_amount is not None and max_amount is not None and max_amount < min_amount:
            raise InvalidBillerDataError(
                "max_amount must be greater than or equal to min_amount."
            )
        for field, value in changes.items():
            if value is not None:
                setattr(service, field, value.value if hasattr(value, "value") else value)
        self.db.flush()
        return service

    def list_catalog(
        self, *, include_inactive: bool = False
    ) -> list[tuple[Biller, list[BillerService]]]:
        billers = self.list_billers(include_inactive=include_inactive)
        catalog: list[tuple[Biller, list[BillerService]]] = []
        for biller in billers:
            catalog.append(
                (
                    biller,
                    self.list_services(
                        biller.biller_id,
                        include_inactive=include_inactive,
                    ),
                )
            )
        return catalog

    def _ensure_code_available(
        self, code: str, *, exclude_id: UUID | None = None
    ) -> None:
        statement = select(Biller.biller_id).where(
            func.lower(Biller.code) == code.lower()
        )
        if exclude_id is not None:
            statement = statement.where(Biller.biller_id != exclude_id)
        if self.db.scalar(statement) is not None:
            raise DuplicateBillerCodeError("Biller code is already registered.")
