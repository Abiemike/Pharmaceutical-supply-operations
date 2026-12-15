import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from smartstock.config import settings
from smartstock.dependencies import CurrentUser, DbSession
from smartstock.models import Role, User
from smartstock.schemas import BootstrapAdmin, TokenRead, UserCreate, UserRead
from smartstock.security import create_access_token, hash_password, verify_password

router = APIRouter(prefix="/api/auth", tags=["authentication"])


def user_response(user: User) -> UserRead:
    return UserRead(
        id=user.id,
        email=user.email,
        is_active=user.is_active,
        roles=sorted(role.name for role in user.roles),
        created_at=user.created_at,
    )


def get_role(db: DbSession, name: str) -> Role:
    role = db.scalar(select(Role).where(Role.name == name))
    if role is None:
        raise HTTPException(status_code=500, detail="Required system role is not configured")
    return role


@router.post("/register", response_model=UserRead, status_code=status.HTTP_201_CREATED)
def register(payload: UserCreate, db: DbSession) -> UserRead:
    user = User(email=str(payload.email).lower(), hashed_password=hash_password(payload.password))
    user.roles.append(get_role(db, "viewer"))
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="An account with this email already exists") from None
    db.refresh(user)
    return user_response(user)


@router.post("/bootstrap-admin", response_model=UserRead, status_code=status.HTTP_201_CREATED)
def bootstrap_admin(payload: BootstrapAdmin, db: DbSession) -> UserRead:
    if not settings.bootstrap_token or not hmac.compare_digest(payload.bootstrap_token, settings.bootstrap_token):
        raise HTTPException(status_code=403, detail="Administrator bootstrap is disabled or token is invalid")
    admin_role = get_role(db, "admin")
    if db.scalar(select(User.id).join(User.roles).where(Role.name == "admin").limit(1)) is not None:
        raise HTTPException(status_code=409, detail="An administrator already exists")

    user = User(email=str(payload.email).lower(), hashed_password=hash_password(payload.password))
    user.roles.append(admin_role)
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="An account with this email already exists") from None
    db.refresh(user)
    return user_response(user)


@router.post("/token", response_model=TokenRead)
def login(
    form: Annotated[OAuth2PasswordRequestForm, Depends()],
    db: DbSession,
) -> TokenRead:
    user = db.scalar(select(User).where(User.email == form.username.lower()))
    if user is None or not user.is_active or not verify_password(form.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return TokenRead(access_token=create_access_token(str(user.id)))


@router.get("/me", response_model=UserRead)
def current_user(user: CurrentUser) -> UserRead:
    return user_response(user)
