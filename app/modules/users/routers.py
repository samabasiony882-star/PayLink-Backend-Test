import uuid
from datetime import datetime, timezone


from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.exc import IntegrityError

from app.core.database import get_db
from app.core.security import (
    AuthConfigurationError,
    InvalidTokenError,
    create_access_token,
    decode_access_token,
)
from app.core.security import (
    get_password_hasher as get_default_password_hasher,
)
from app.modules.wallets.services import WalletService
from app.modules.audit_logs.models import AuditLog
from app.modules.users.exceptions import (
    BlockedAccountError,
    EmailAlreadyRegisteredError,
    InvalidCredentialsError,
    InvalidUserOperationError,
    PasswordHasherNotConfiguredError,
    PhoneAlreadyRegisteredError,
    UserError,
    UserNotFoundError,
)
from app.modules.users.models import (
    DevicePlatform,
    User,
    UserDevice,
    UserRole,
)
from app.modules.users.schemas import (
    TokenResponse,
    UserAccountBlockRequest,
    UserAccountUnblockRequest,
    UserLoginRequest,
    UserProfileUpdateRequest,
    UserRegisterRequest,
    UserResponse,
    UserDeviceRegisterRequest,
    UserDeviceRead,
)
from app.modules.users.services import (
    PasswordHasher,
    UserService,
    is_effectively_blocked,
)

router = APIRouter(prefix="/users", tags=["users"])
_bearer_scheme = HTTPBearer(auto_error=False)


def get_password_hasher() -> PasswordHasher:
    """Provide the configured Argon2 password hasher instance."""
    return get_default_password_hasher()


def get_user_service(
    db: Session = Depends(get_db),
    password_hasher: PasswordHasher = Depends(get_password_hasher),
) -> UserService:
    """Construct a UserService bound to the request database session."""
    return UserService(db, password_hasher=password_hasher)


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    service: UserService = Depends(get_user_service),
) -> User:
    """Authenticate the caller using a verified Bearer JWT access token."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        user_id = decode_access_token(credentials.credentials)
    except AuthConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service is not configured.",
        ) from exc
    except InvalidTokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    try:
        user = service.get_user_by_id(user_id)
    except UserNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials.",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    if is_effectively_blocked(user, now_utc=datetime.now(timezone.utc)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is currently blocked.",
        )

    return user


def require_support_user(
    current_user: User = Depends(get_current_user),
) -> User:
    """Ensure the authenticated caller holds the Support role (FR-21)."""
    if current_user.role != UserRole.SUPPORT.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Support role is required for this action.",
        )
    return current_user


def _snapshot_account_state(user: User) -> dict[str, str | None]:
    return {
        "account_status": user.account_status,
        "blocked_until": (
            user.blocked_until.isoformat() if user.blocked_until is not None else None
        ),
    }


@router.post(
    "/register",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
)
def register_user(
    payload: UserRegisterRequest,
    db: Session = Depends(get_db),
    service: UserService = Depends(get_user_service),
) -> UserResponse:
    """Register a new Customer account (FR-1)."""
    try:
        user = service.register_customer(payload)
        WalletService(db).create_wallet(user.user_id)
        db.commit()
    except (EmailAlreadyRegisteredError, PhoneAlreadyRegisteredError) as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except InvalidUserOperationError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except PasswordHasherNotConfiguredError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service is not configured.",
        ) from exc
    except UserError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to register user.",
        ) from exc
    return UserResponse.model_validate(user)


@router.post(
    "/login",
    response_model=TokenResponse,
    status_code=status.HTTP_200_OK,
)
def login_user(
    payload: UserLoginRequest,
    service: UserService = Depends(get_user_service),
) -> TokenResponse:
    """Authenticate user credentials and return a signed Bearer JWT."""
    try:
        user = service.authenticate(payload.email, payload.password)
        access_token, expires_in = create_access_token(user.user_id)
    except InvalidCredentialsError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
        ) from exc
    except BlockedAccountError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        ) from exc
    except (PasswordHasherNotConfiguredError, AuthConfigurationError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service is not configured.",
        ) from exc
    return TokenResponse(
        access_token=access_token,
        expires_in=expires_in,
        user=UserResponse.model_validate(user),
    )


@router.get(
    "/me",
    response_model=UserResponse,
    status_code=status.HTTP_200_OK,
)
def get_my_profile(
    current_user: User = Depends(get_current_user),
    service: UserService = Depends(get_user_service),
) -> UserResponse:
    """Return the authenticated user's profile."""
    try:
        user = service.get_profile(current_user.user_id)
    except UserNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    return UserResponse.model_validate(user)


@router.patch(
    "/me",
    response_model=UserResponse,
    status_code=status.HTTP_200_OK,
)
def update_my_profile(
    payload: UserProfileUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    service: UserService = Depends(get_user_service),
) -> UserResponse:
    """Update allowed self-service profile fields for the authenticated user."""
    try:
        user = service.update_profile(current_user.user_id, payload)
        db.commit()
    except PhoneAlreadyRegisteredError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except InvalidUserOperationError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except UserNotFoundError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except UserError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to update profile.",
        ) from exc
    return UserResponse.model_validate(user)
@router.get(
    "/me/devices",
    response_model=list[UserDeviceRead],
)
def list_my_devices(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    devices = db.scalars(
        select(UserDevice)
        .where(
            UserDevice.user_id == current_user.user_id,
            UserDevice.is_active.is_(True),
        )
        .order_by(UserDevice.created_at.desc())
    ).all()

    return [UserDeviceRead.model_validate(device) for device in devices]


@router.post(
    "/me/devices",
    response_model=UserDeviceRead,
    status_code=status.HTTP_201_CREATED,
)
def register_my_device(
    payload: UserDeviceRegisterRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    now = datetime.now(timezone.utc)

    try:
        device = db.scalar(
            select(UserDevice)
            .where(
                UserDevice.firebase_installation_id
                == payload.firebase_installation_id
            )
            .with_for_update()
        )

        if device is not None:
            # Reassign the installation to the currently authenticated account.
            device.user_id = current_user.user_id
            device.platform = payload.platform.value
            device.is_active = True
            device.last_seen_at = now
        else:
            device = UserDevice(
                user_id=current_user.user_id,
                firebase_installation_id=payload.firebase_installation_id,
                platform=payload.platform.value,
                is_active=True,
                last_seen_at=now,
            )
            db.add(device)

        db.commit()
        db.refresh(device)

    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Device registration conflict. Please retry.",
        ) from exc

    except Exception:
        db.rollback()
        raise

    return UserDeviceRead.model_validate(device)


@router.delete(
    "/me/devices/{device_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def revoke_my_device(
    device_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    device = db.scalar(
        select(UserDevice)
        .where(
            UserDevice.device_id == device_id,
            UserDevice.user_id == current_user.user_id,
            UserDevice.is_active.is_(True),
        )
        .with_for_update()
    )

    if device is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Device not found.",
        )

    device.is_active = False
    device.last_seen_at = datetime.now(timezone.utc)

    db.commit()

    return Response(status_code=status.HTTP_204_NO_CONTENT)

@router.post(
    "/{user_id}/block",
    response_model=UserResponse,
    status_code=status.HTTP_200_OK,
)
def block_user_account(
    user_id: uuid.UUID,
    payload: UserAccountBlockRequest,
    support_user: User = Depends(require_support_user),
    db: Session = Depends(get_db),
    service: UserService = Depends(get_user_service),
) -> UserResponse:
    """Block a user account and record an audit log entry (FR-21, FR-25)."""
    try:
        target = db.scalar(
            select(User).where(User.user_id == user_id).with_for_update()
        )
        if target is None:
            raise UserNotFoundError("User was not found.")
        old_value = _snapshot_account_state(target)
        updated = service.block_account(user_id, blocked_until=payload.blocked_until)
        db.add(
            AuditLog(
                actor_user_id=support_user.user_id,
                action_type="ACCOUNT_BLOCKED",
                entity_type="user",
                entity_id=updated.user_id,
                old_value=old_value,
                new_value=_snapshot_account_state(updated),
                reason=payload.reason,
            )
        )
        db.commit()
    except UserNotFoundError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except InvalidUserOperationError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except UserError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to block account.",
        ) from exc
    return UserResponse.model_validate(updated)


@router.post(
    "/{user_id}/unblock",
    response_model=UserResponse,
    status_code=status.HTTP_200_OK,
)
def unblock_user_account(
    user_id: uuid.UUID,
    payload: UserAccountUnblockRequest,
    support_user: User = Depends(require_support_user),
    db: Session = Depends(get_db),
    service: UserService = Depends(get_user_service),
) -> UserResponse:
    """Unblock a user account and record an audit log entry (FR-21, FR-25)."""
    try:
        target = db.scalar(
            select(User).where(User.user_id == user_id).with_for_update()
        )
        if target is None:
            raise UserNotFoundError("User was not found.")
        old_value = _snapshot_account_state(target)
        updated = service.unblock_account(user_id)
        db.add(
            AuditLog(
                actor_user_id=support_user.user_id,
                action_type="ACCOUNT_UNBLOCKED",
                entity_type="user",
                entity_id=updated.user_id,
                old_value=old_value,
                new_value=_snapshot_account_state(updated),
                reason=payload.reason,
            )
        )
        db.commit()
    except UserNotFoundError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except InvalidUserOperationError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except UserError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to unblock account.",
        ) from exc
    return UserResponse.model_validate(updated)
