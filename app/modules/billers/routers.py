from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.modules.billers.exceptions import (
    BillerNotFoundError,
    BillerServiceNotFoundError,
    DuplicateBillerCodeError,
    InvalidBillerDataError,
)
from app.modules.billers.schemas import (
    BillerCatalogRead,
    BillerCreate,
    BillerRead,
    BillerServiceCreate,
    BillerServiceRead,
    BillerServiceUpdate,
    BillerUpdate,
)
from app.modules.billers.services import BillerManagementService
from app.modules.users.models import User, UserRole
from app.modules.users.routers import get_current_user

router = APIRouter(prefix="/billers", tags=["billers"])


def get_biller_service(db: Session = Depends(get_db)) -> BillerManagementService:
    return BillerManagementService(db)


def require_admin(current_user: User = Depends(get_current_user)) -> User:
    if current_user.role != UserRole.ADMIN.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator role is required for this action.",
        )
    return current_user



@router.get("", response_model=list[BillerCatalogRead])
def get_biller_catalog(
    _current_user: User = Depends(get_current_user),
    service: BillerManagementService = Depends(get_biller_service),
) -> list[BillerCatalogRead]:
    """Return active billers and active services available to customers."""
    return [
        BillerCatalogRead(
            **BillerRead.model_validate(biller).model_dump(),
            services=[BillerServiceRead.model_validate(item) for item in services],
        )
        for biller, services in service.list_catalog()
    ]


@router.get("/{biller_id}", response_model=BillerCatalogRead)
def get_biller_details(
    biller_id: UUID,
    _current_user: User = Depends(get_current_user),
    service: BillerManagementService = Depends(get_biller_service),
) -> BillerCatalogRead:
    try:
        biller = service.get_biller(biller_id)
        services = service.list_services(biller_id)
    except BillerNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return BillerCatalogRead(
        **BillerRead.model_validate(biller).model_dump(),
        services=[BillerServiceRead.model_validate(item) for item in services],
    )


@router.get("/{biller_id}/services", response_model=list[BillerServiceRead])
def get_biller_services(
    biller_id: UUID,
    _current_user: User = Depends(get_current_user),
    service: BillerManagementService = Depends(get_biller_service),
) -> list[BillerServiceRead]:
    try:
        items = service.list_services(biller_id)
    except BillerNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return [BillerServiceRead.model_validate(item) for item in items]


@router.post("", response_model=BillerRead, status_code=status.HTTP_201_CREATED)
def create_biller(
    payload: BillerCreate,
    db: Session = Depends(get_db),
    service: BillerManagementService = Depends(get_biller_service),
    _admin: User = Depends(require_admin),
) -> BillerRead:
    try:
        biller = service.create_biller(payload)
        db.commit()
        db.refresh(biller)
        return BillerRead.model_validate(biller)
    except DuplicateBillerCodeError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Biller code is already registered.") from exc


@router.patch("/{biller_id}", response_model=BillerRead)
def update_biller(
    biller_id: UUID,
    payload: BillerUpdate,
    db: Session = Depends(get_db),
    service: BillerManagementService = Depends(get_biller_service),
    _admin: User = Depends(require_admin),
) -> BillerRead:
    try:
        biller = service.update_biller(biller_id, payload)
        db.commit()
        db.refresh(biller)
        return BillerRead.model_validate(biller)
    except BillerNotFoundError as exc:
        db.rollback()
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except DuplicateBillerCodeError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Catalog data conflicts with an existing record.") from exc


@router.post(
    "/{biller_id}/services",
    response_model=BillerServiceRead,
    status_code=status.HTTP_201_CREATED,
)
def create_biller_service(
    biller_id: UUID,
    payload: BillerServiceCreate,
    db: Session = Depends(get_db),
    service: BillerManagementService = Depends(get_biller_service),
    _admin: User = Depends(require_admin),
) -> BillerServiceRead:
    try:
        item = service.create_service(biller_id, payload)
        db.commit()
        db.refresh(item)
        return BillerServiceRead.model_validate(item)
    except BillerNotFoundError as exc:
        db.rollback()
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Service data conflicts with an existing record.") from exc


@router.patch("/services/{service_id}", response_model=BillerServiceRead)
def update_biller_service(
    service_id: UUID,
    payload: BillerServiceUpdate,
    db: Session = Depends(get_db),
    service: BillerManagementService = Depends(get_biller_service),
    _admin: User = Depends(require_admin),
) -> BillerServiceRead:
    try:
        item = service.update_service(service_id, payload)
        db.commit()
        db.refresh(item)
        return BillerServiceRead.model_validate(item)
    except BillerServiceNotFoundError as exc:
        db.rollback()
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except InvalidBillerDataError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Service data conflicts with an existing record.") from exc
