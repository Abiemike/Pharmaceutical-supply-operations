import hmac
import secrets
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Annotated

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.templating import Jinja2Templates

from smartstock.config import settings
from smartstock.database import get_db
from smartstock.inventory_service import (
    adjust_inventory,
    create_reservation,
    dispatch_transfer,
    issue_reservation,
    quarantine_batch,
    recall_batch,
    receive_batch,
    receive_transfer,
    release_batch,
    release_reservation,
)
from smartstock.models import (
    InventoryBalance,
    InventoryTransaction,
    PharmaceuticalBatch,
    Product,
    StockReservation,
    StockReservationItem,
    StockTransfer,
    Supplier,
    User,
    Warehouse,
)
from smartstock.schemas import (
    BatchReceive,
    BatchRelease,
    InventoryAdjustment,
    ProductCreate,
    ProductUpdate,
    ReservationCreate,
    StockTransferCreate,
    SupplierCreate,
    SupplierUpdate,
    WarehouseCreate,
    WarehouseUpdate,
)
from smartstock.security import decode_access_token, verify_password

router = APIRouter(tags=["web interface"])
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
DbSession = Annotated[Session, Depends(get_db)]
AUTH_COOKIE = "smartstock_session"
CSRF_COOKIE = "smartstock_csrf"


@dataclass(frozen=True)
class FieldSpec:
    name: str
    label: str
    input_type: str = "text"
    required: bool = False


@dataclass(frozen=True)
class CatalogSpec:
    name: str
    singular: str
    model: type[Product] | type[Supplier] | type[Warehouse]
    create_schema: type[BaseModel]
    update_schema: type[BaseModel]
    fields: tuple[FieldSpec, ...]
    columns: tuple[FieldSpec, ...]


CATALOGS: dict[str, CatalogSpec] = {
    "products": CatalogSpec(
        name="Products",
        singular="Product",
        model=Product,
        create_schema=ProductCreate,
        update_schema=ProductUpdate,
        fields=(
            FieldSpec("sku", "SKU", required=True),
            FieldSpec("name", "Product name", required=True),
            FieldSpec("generic_name", "Generic name"),
            FieldSpec("brand", "Brand"),
            FieldSpec("strength", "Strength"),
            FieldSpec("dosage_form", "Dosage form"),
            FieldSpec("unit", "Unit", required=True),
            FieldSpec("category", "Category"),
            FieldSpec("manufacturer", "Manufacturer"),
            FieldSpec("registration_number", "Registration number"),
            FieldSpec("controlled", "Controlled product", "checkbox"),
        ),
        columns=(
            FieldSpec("sku", "SKU"),
            FieldSpec("name", "Product"),
            FieldSpec("generic_name", "Generic name"),
            FieldSpec("strength", "Strength"),
            FieldSpec("unit", "Unit"),
        ),
    ),
    "suppliers": CatalogSpec(
        name="Suppliers",
        singular="Supplier",
        model=Supplier,
        create_schema=SupplierCreate,
        update_schema=SupplierUpdate,
        fields=(
            FieldSpec("name", "Supplier name", required=True),
            FieldSpec("license_number", "License number"),
            FieldSpec("email", "Email", "email"),
            FieldSpec("phone", "Phone"),
            FieldSpec("address", "Address"),
        ),
        columns=(
            FieldSpec("name", "Supplier"),
            FieldSpec("license_number", "License"),
            FieldSpec("email", "Email"),
            FieldSpec("phone", "Phone"),
        ),
    ),
    "warehouses": CatalogSpec(
        name="Warehouses",
        singular="Warehouse",
        model=Warehouse,
        create_schema=WarehouseCreate,
        update_schema=WarehouseUpdate,
        fields=(
            FieldSpec("code", "Warehouse code", required=True),
            FieldSpec("name", "Warehouse name", required=True),
            FieldSpec("branch", "Branch"),
            FieldSpec("address", "Address"),
        ),
        columns=(
            FieldSpec("code", "Code"),
            FieldSpec("name", "Warehouse"),
            FieldSpec("branch", "Branch"),
            FieldSpec("address", "Address"),
        ),
    ),
}


def _login_redirect() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_303_SEE_OTHER,
        headers={"Location": "/login"},
    )


def get_web_user(request: Request, db: DbSession) -> User:
    token = request.cookies.get(AUTH_COOKIE)
    if not token:
        raise _login_redirect()
    try:
        payload = decode_access_token(token)
        user_id = int(payload["sub"])
    except (jwt.InvalidTokenError, KeyError, TypeError, ValueError):
        raise _login_redirect() from None
    user = db.scalar(select(User).where(User.id == user_id, User.is_active.is_(True)))
    if user is None:
        raise _login_redirect()
    return user


def _context(request: Request, user: User | None = None, **values: object) -> dict[str, object]:
    csrf_token = request.cookies.get(CSRF_COOKIE, "")
    return {
        "request": request,
        "user": user,
        "csrf_token": csrf_token,
        **values,
    }


def _csrf_is_valid(request: Request, form_token: str | None) -> bool:
    cookie_token = request.cookies.get(CSRF_COOKIE, "")
    return bool(cookie_token and form_token) and hmac.compare_digest(cookie_token, form_token or "")


def _set_csrf_cookie(response: Response, request: Request, token: str) -> None:
    response.set_cookie(
        CSRF_COOKIE,
        token,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
        path="/",
    )


def _catalog(kind: str) -> CatalogSpec:
    spec = CATALOGS.get(kind)
    if spec is None:
        raise HTTPException(status_code=404, detail="Page not found")
    return spec


def _is_admin(user: User) -> bool:
    return any(role.name == "admin" for role in user.roles)


def _render_catalog(
    request: Request,
    user: User,
    spec: CatalogSpec,
    items: list[Product] | list[Supplier] | list[Warehouse],
    *,
    message: str | None = None,
) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="catalog_list.html",
        context=_context(request, user, spec=spec, items=items, message=message),
    )


def _render_form(
    request: Request,
    user: User,
    spec: CatalogSpec,
    *,
    item: Product | Supplier | Warehouse | None = None,
    values: dict[str, object] | None = None,
    errors: list[str] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    field_specs = list(spec.fields)
    if item is not None:
        field_specs.append(FieldSpec("active", "Active", "checkbox"))
    if values is None:
        values = {
            field.name: getattr(item, field.name, None) if item else None
            for field in field_specs
        }
    return templates.TemplateResponse(
        request=request,
        name="catalog_form.html",
        context=_context(
            request,
            user,
            spec=spec,
            item=item,
            fields=field_specs,
            values=values,
            errors=errors or [],
        ),
        status_code=status_code,
    )


def _render_inventory(
    request: Request,
    db: Session,
    user: User,
    *,
    errors: list[str] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    rows = db.execute(
        select(InventoryBalance, PharmaceuticalBatch, Product, Warehouse)
        .join(PharmaceuticalBatch, PharmaceuticalBatch.id == InventoryBalance.batch_id)
        .join(Product, Product.id == PharmaceuticalBatch.product_id)
        .join(Warehouse, Warehouse.id == InventoryBalance.warehouse_id)
        .order_by(PharmaceuticalBatch.expiry_date, Product.name, Warehouse.name)
    ).all()
    balances: list[dict[str, object]] = []
    today = date.today()
    near_expiry: set[int] = set()
    available_total = Decimal("0")
    on_hand_total = Decimal("0")
    for balance, batch, product, warehouse in rows:
        eligible = (
            batch.quality_status == "released"
            and not batch.recalled
            and batch.expiry_date > today
        )
        available = balance.on_hand_quantity - balance.reserved_quantity if eligible else Decimal("0")
        on_hand_total += balance.on_hand_quantity
        available_total += available
        if batch.expiry_date <= today + timedelta(days=90) and balance.on_hand_quantity > 0:
            near_expiry.add(batch.id)
        balances.append(
            {
                "balance": balance,
                "batch": batch,
                "product": product,
                "warehouse": warehouse,
                "available": available,
            }
        )

    reservations = list(
        db.scalars(
            select(StockReservation)
            .order_by(StockReservation.created_at.desc())
            .limit(20)
        )
    )
    reservation_rows: list[dict[str, object]] = []
    for reservation in reservations:
        items = db.execute(
            select(StockReservationItem, PharmaceuticalBatch)
            .join(PharmaceuticalBatch, PharmaceuticalBatch.id == StockReservationItem.batch_id)
            .where(StockReservationItem.reservation_id == reservation.id)
            .order_by(PharmaceuticalBatch.expiry_date)
        ).all()
        reservation_rows.append(
            {
                "reservation": reservation,
                "allocations": [(item, batch) for item, batch in items],
            }
        )

    transfers = list(
        db.scalars(
            select(StockTransfer)
            .where(StockTransfer.status == "in_transit")
            .order_by(StockTransfer.created_at)
        )
    )
    transfer_locations = {
        warehouse.id: warehouse.name
        for warehouse in db.scalars(select(Warehouse))
    }
    context = _context(
        request,
        user,
        balances=balances,
        reservations=reservation_rows,
        transfers=transfers,
        warehouse_names=transfer_locations,
        products=list(db.scalars(select(Product).where(Product.active.is_(True)).order_by(Product.name))),
        warehouses=list(
            db.scalars(
                select(Warehouse).where(Warehouse.active.is_(True)).order_by(Warehouse.name)
            )
        ),
        metrics={
            "on_hand": on_hand_total,
            "available": available_total,
            "batches": len({batch.id for _, batch, _, _ in rows}),
            "near_expiry": len(near_expiry),
        },
        errors=errors or [],
        notice=request.query_params.get("notice"),
        is_admin=_is_admin(user),
        today=today,
    )
    return templates.TemplateResponse(
        request=request,
        name="inventory.html",
        context=context,
        status_code=status_code,
    )


async def _inventory_form_values(request: Request) -> dict[str, object]:
    form = await request.form()
    if not _csrf_is_valid(request, str(form.get("csrf_token", ""))):
        raise HTTPException(status_code=403, detail="Invalid form token. Reload the page and try again.")
    return _normalize_form_values(
        {key: value for key, value in form.multi_items() if key != "csrf_token"}
    )


def _inventory_redirect(notice: str) -> RedirectResponse:
    from urllib.parse import quote

    return RedirectResponse(
        f"/inventory?notice={quote(notice)}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


def _require_inventory_admin(user: User) -> None:
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="Administrator role required")


def _validate_form(
    schema: type[BaseModel],
    values: dict[str, object],
) -> tuple[BaseModel | None, list[str]]:
    try:
        return schema.model_validate(values), []
    except ValidationError as exc:
        return None, [error["msg"] for error in exc.errors()]


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request) -> HTMLResponse:
    csrf_token = request.cookies.get(CSRF_COOKIE) or secrets.token_urlsafe(32)
    response = templates.TemplateResponse(
        request=request,
        name="login.html",
        context=_context(request, error=None, csrf_token=csrf_token),
    )
    if not request.cookies.get(CSRF_COOKIE):
        _set_csrf_cookie(response, request, csrf_token)
    return response


@router.post("/login", response_class=HTMLResponse)
async def login(request: Request, db: DbSession) -> Response:
    form = await request.form()
    if not _csrf_is_valid(request, str(form.get("csrf_token", ""))):
        raise HTTPException(status_code=403, detail="Invalid form token. Reload the page and try again.")

    email = str(form.get("email", "")).strip().lower()
    password = str(form.get("password", ""))
    user = db.scalar(select(User).where(User.email == email))
    if user is None or not user.is_active or not verify_password(password, user.hashed_password):
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context=_context(request, error="Email or password is incorrect."),
            status_code=401,
        )

    from smartstock.security import create_access_token

    response = RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)
    response.set_cookie(
        AUTH_COOKIE,
        create_access_token(str(user.id)),
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
        max_age=settings.access_token_minutes * 60,
        path="/",
    )
    _set_csrf_cookie(response, request, secrets.token_urlsafe(32))
    return response


@router.post("/logout")
async def logout(request: Request, _user: Annotated[User, Depends(get_web_user)]) -> Response:
    form = await request.form()
    if not _csrf_is_valid(request, str(form.get("csrf_token", ""))):
        raise HTTPException(status_code=403, detail="Invalid form token. Reload the page and try again.")
    response = RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(AUTH_COOKIE, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")
    return response


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, db: DbSession, user: Annotated[User, Depends(get_web_user)]) -> HTMLResponse:
    today = date.today()
    metrics = {
        "products": db.scalar(select(func.count()).select_from(Product)) or 0,
        "suppliers": db.scalar(select(func.count()).select_from(Supplier)) or 0,
        "warehouses": db.scalar(select(func.count()).select_from(Warehouse)) or 0,
        "active_products": db.scalar(
            select(func.count()).select_from(Product).where(Product.active.is_(True))
        )
        or 0,
        "available_units": db.scalar(
            select(
                func.sum(
                    InventoryBalance.on_hand_quantity - InventoryBalance.reserved_quantity
                )
            )
            .join(PharmaceuticalBatch, PharmaceuticalBatch.id == InventoryBalance.batch_id)
            .where(
                PharmaceuticalBatch.quality_status == "released",
                PharmaceuticalBatch.recalled.is_(False),
                PharmaceuticalBatch.expiry_date > today,
            )
        )
        or Decimal("0"),
        "near_expiry": db.scalar(
            select(func.count(func.distinct(PharmaceuticalBatch.id)))
            .join(InventoryBalance, InventoryBalance.batch_id == PharmaceuticalBatch.id)
            .where(
                InventoryBalance.on_hand_quantity > 0,
                PharmaceuticalBatch.expiry_date <= today + timedelta(days=90),
            )
        )
        or 0,
    }
    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context=_context(request, user, metrics=metrics),
    )


@router.get("/inventory", response_class=HTMLResponse)
def inventory_page(
    request: Request,
    db: DbSession,
    user: Annotated[User, Depends(get_web_user)],
) -> HTMLResponse:
    return _render_inventory(request, db, user)


@router.post("/inventory/receipts", response_class=HTMLResponse)
async def inventory_receipt(
    request: Request,
    db: DbSession,
    user: Annotated[User, Depends(get_web_user)],
) -> Response:
    _require_inventory_admin(user)
    values = await _inventory_form_values(request)
    payload, errors = _validate_form(BatchReceive, values)
    if not isinstance(payload, BatchReceive):
        return _render_inventory(request, db, user, errors=errors, status_code=422)
    try:
        receive_batch(db, user, payload)
    except HTTPException as exc:
        return _render_inventory(
            request,
            db,
            user,
            errors=[str(exc.detail)],
            status_code=exc.status_code,
        )
    return _inventory_redirect("Batch received into quarantine for quality review.")


@router.post("/inventory/batches/{batch_id}/status", response_class=HTMLResponse)
async def inventory_batch_status(
    batch_id: int,
    request: Request,
    db: DbSession,
    user: Annotated[User, Depends(get_web_user)],
) -> Response:
    _require_inventory_admin(user)
    values = await _inventory_form_values(request)
    action = str(values.pop("action", ""))
    payload, errors = _validate_form(BatchRelease, values)
    if not isinstance(payload, BatchRelease):
        return _render_inventory(request, db, user, errors=errors, status_code=422)
    actions = {
        "release": release_batch,
        "quarantine": quarantine_batch,
        "recall": recall_batch,
    }
    handler = actions.get(action)
    if handler is None:
        return _render_inventory(
            request,
            db,
            user,
            errors=["Choose a valid batch quality action."],
            status_code=422,
        )
    try:
        handler(db, user, batch_id, payload.reason)
    except HTTPException as exc:
        return _render_inventory(
            request,
            db,
            user,
            errors=[str(exc.detail)],
            status_code=exc.status_code,
        )
    return _inventory_redirect(f"Batch {action} action recorded.")


@router.post("/inventory/reservations", response_class=HTMLResponse)
async def inventory_reservation(
    request: Request,
    db: DbSession,
    user: Annotated[User, Depends(get_web_user)],
) -> Response:
    _require_inventory_admin(user)
    values = await _inventory_form_values(request)
    payload, errors = _validate_form(ReservationCreate, values)
    if not isinstance(payload, ReservationCreate):
        return _render_inventory(request, db, user, errors=errors, status_code=422)
    try:
        create_reservation(db, user, payload)
    except HTTPException as exc:
        return _render_inventory(
            request,
            db,
            user,
            errors=[str(exc.detail)],
            status_code=exc.status_code,
        )
    return _inventory_redirect("FEFO reservation created.")


@router.post("/inventory/reservations/{reservation_id}/{action}", response_class=HTMLResponse)
async def inventory_reservation_action(
    reservation_id: int,
    action: str,
    request: Request,
    db: DbSession,
    user: Annotated[User, Depends(get_web_user)],
) -> Response:
    _require_inventory_admin(user)
    await _inventory_form_values(request)
    if action not in {"issue", "release"}:
        raise HTTPException(status_code=404, detail="Inventory action not found")
    handler = issue_reservation if action == "issue" else release_reservation
    try:
        handler(db, user, reservation_id)
    except HTTPException as exc:
        return _render_inventory(
            request,
            db,
            user,
            errors=[str(exc.detail)],
            status_code=exc.status_code,
        )
    return _inventory_redirect(f"Reservation {action} action completed.")


@router.post("/inventory/adjustments", response_class=HTMLResponse)
async def inventory_adjustment(
    request: Request,
    db: DbSession,
    user: Annotated[User, Depends(get_web_user)],
) -> Response:
    _require_inventory_admin(user)
    values = await _inventory_form_values(request)
    values, stock_error = _extract_stock_key(values, "stock_key")
    if stock_error:
        return _render_inventory(request, db, user, errors=[stock_error], status_code=422)
    payload, errors = _validate_form(InventoryAdjustment, values)
    if not isinstance(payload, InventoryAdjustment):
        return _render_inventory(request, db, user, errors=errors, status_code=422)
    try:
        adjust_inventory(db, user, payload)
    except HTTPException as exc:
        return _render_inventory(
            request,
            db,
            user,
            errors=[str(exc.detail)],
            status_code=exc.status_code,
        )
    return _inventory_redirect("Stock adjustment recorded in the inventory ledger.")


@router.post("/inventory/transfers", response_class=HTMLResponse)
async def inventory_transfer(
    request: Request,
    db: DbSession,
    user: Annotated[User, Depends(get_web_user)],
) -> Response:
    _require_inventory_admin(user)
    values = await _inventory_form_values(request)
    values, stock_error = _extract_stock_key(values, "source_stock_key")
    if stock_error:
        return _render_inventory(request, db, user, errors=[stock_error], status_code=422)
    values["source_warehouse_id"] = values.pop("warehouse_id")
    values["items"] = [{"batch_id": values.pop("batch_id", None), "quantity": values.pop("quantity", None)}]
    payload, errors = _validate_form(StockTransferCreate, values)
    if not isinstance(payload, StockTransferCreate):
        return _render_inventory(request, db, user, errors=errors, status_code=422)
    try:
        dispatch_transfer(db, user, payload)
    except HTTPException as exc:
        return _render_inventory(
            request,
            db,
            user,
            errors=[str(exc.detail)],
            status_code=exc.status_code,
        )
    return _inventory_redirect("Transfer dispatched; destination stock will update on receipt.")


@router.post("/inventory/transfers/{transfer_id}/receive", response_class=HTMLResponse)
async def inventory_transfer_receive(
    transfer_id: int,
    request: Request,
    db: DbSession,
    user: Annotated[User, Depends(get_web_user)],
) -> Response:
    _require_inventory_admin(user)
    await _inventory_form_values(request)
    try:
        receive_transfer(db, user, transfer_id)
    except HTTPException as exc:
        return _render_inventory(
            request,
            db,
            user,
            errors=[str(exc.detail)],
            status_code=exc.status_code,
        )
    return _inventory_redirect("Transfer received; destination inventory updated.")


@router.get("/{kind}", response_class=HTMLResponse)
def catalog_list(
    kind: str,
    request: Request,
    db: DbSession,
    user: Annotated[User, Depends(get_web_user)],
) -> HTMLResponse:
    spec = _catalog(kind)
    items = list(db.scalars(select(spec.model).order_by(spec.model.name)))
    return _render_catalog(request, user, spec, items)


@router.get("/{kind}/new", response_class=HTMLResponse)
def new_catalog_item(
    kind: str,
    request: Request,
    user: Annotated[User, Depends(get_web_user)],
) -> HTMLResponse:
    spec = _catalog(kind)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="Administrator role required")
    return _render_form(request, user, spec)


@router.post("/{kind}/new", response_class=HTMLResponse)
async def create_catalog_item(
    kind: str,
    request: Request,
    db: DbSession,
    user: Annotated[User, Depends(get_web_user)],
) -> Response:
    spec = _catalog(kind)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="Administrator role required")
    form = await request.form()
    raw_values = {key: value for key, value in form.multi_items() if key != "csrf_token"}
    if not _csrf_is_valid(request, str(form.get("csrf_token", ""))):
        raise HTTPException(status_code=403, detail="Invalid form token. Reload the page and try again.")
    values = _normalize_form_values(raw_values)
    payload, errors = _validate_form(spec.create_schema, values)
    if payload is None:
        return _render_form(request, user, spec, values=values, errors=errors, status_code=422)
    item = spec.model(**payload.model_dump())
    db.add(item)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return _render_form(
            request,
            user,
            spec,
            values=values,
            errors=["A record with that SKU or code already exists."],
            status_code=409,
        )
    return RedirectResponse(f"/{kind}", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/{kind}/{record_id}/edit", response_class=HTMLResponse)
def edit_catalog_item(
    kind: str,
    record_id: int,
    request: Request,
    db: DbSession,
    user: Annotated[User, Depends(get_web_user)],
) -> HTMLResponse:
    spec = _catalog(kind)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="Administrator role required")
    item = db.get(spec.model, record_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Record not found")
    return _render_form(request, user, spec, item=item)


@router.post("/{kind}/{record_id}/edit", response_class=HTMLResponse)
async def update_catalog_item(
    kind: str,
    record_id: int,
    request: Request,
    db: DbSession,
    user: Annotated[User, Depends(get_web_user)],
) -> Response:
    spec = _catalog(kind)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="Administrator role required")
    item = db.get(spec.model, record_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Record not found")
    form = await request.form()
    raw_values = {key: value for key, value in form.multi_items() if key != "csrf_token"}
    if not _csrf_is_valid(request, str(form.get("csrf_token", ""))):
        raise HTTPException(status_code=403, detail="Invalid form token. Reload the page and try again.")
    values = _normalize_form_values(raw_values)
    payload, errors = _validate_form(spec.update_schema, values)
    if payload is None:
        return _render_form(
            request,
            user,
            spec,
            item=item,
            values=values,
            errors=errors,
            status_code=422,
        )
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(item, field, value)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return _render_form(
            request,
            user,
            spec,
            item=item,
            values=values,
            errors=["A record with that SKU or code already exists."],
            status_code=409,
        )
    return RedirectResponse(f"/{kind}", status_code=status.HTTP_303_SEE_OTHER)


def _normalize_form_values(values: dict[str, object]) -> dict[str, object]:
    normalized: dict[str, object] = {}
    for key, value in values.items():
        text = str(value)
        if key in {"active", "controlled"}:
            normalized[key] = text.lower() in {"true", "1", "on"}
        else:
            normalized[key] = text if text else None
    return normalized


def _extract_stock_key(
    values: dict[str, object],
    key: str,
) -> tuple[dict[str, object], str | None]:
    stock_key = str(values.pop(key, ""))
    batch_text, separator, warehouse_text = stock_key.partition("|")
    if not separator:
        return values, "Select a valid batch and warehouse balance."
    try:
        values["batch_id"] = int(batch_text)
        values["warehouse_id"] = int(warehouse_text)
    except ValueError:
        return values, "Select a valid batch and warehouse balance."
    return values, None
