from typing import TypeVar

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from smartstock.dependencies import AdminUser, CurrentUser, DbSession
from smartstock.models import Product, Supplier, Warehouse
from smartstock.schemas import (
    ProductCreate,
    ProductRead,
    ProductUpdate,
    SupplierCreate,
    SupplierRead,
    SupplierUpdate,
    WarehouseCreate,
    WarehouseRead,
    WarehouseUpdate,
)

router = APIRouter(prefix="/api", tags=["catalog"])
ModelT = TypeVar("ModelT", Product, Supplier, Warehouse)


def save_new(db: Session, item: ModelT) -> ModelT:
    db.add(item)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="A record with a unique field already exists") from None
    db.refresh(item)
    return item


def update_record(db: Session, item: ModelT, changes: dict[str, object]) -> ModelT:
    for field, value in changes.items():
        setattr(item, field, value)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="A record with a unique field already exists") from None
    db.refresh(item)
    return item


def get_record(db: Session, model: type[ModelT], record_id: int) -> ModelT:
    item = db.get(model, record_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Record not found")
    return item


@router.get("/products", response_model=list[ProductRead])
def list_products(
    db: DbSession,
    _user: CurrentUser,
    active: bool | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> list[Product]:
    query = select(Product).order_by(Product.name).limit(limit).offset(offset)
    if active is not None:
        query = query.where(Product.active.is_(active))
    return list(db.scalars(query))


@router.post("/products", response_model=ProductRead, status_code=status.HTTP_201_CREATED)
def create_product(payload: ProductCreate, db: DbSession, _admin: AdminUser) -> Product:
    return save_new(db, Product(**payload.model_dump()))


@router.get("/products/{record_id}", response_model=ProductRead)
def read_product(record_id: int, db: DbSession, _user: CurrentUser) -> Product:
    return get_record(db, Product, record_id)


@router.patch("/products/{record_id}", response_model=ProductRead)
def update_product(
    record_id: int,
    payload: ProductUpdate,
    db: DbSession,
    _admin: AdminUser,
) -> Product:
    product = get_record(db, Product, record_id)
    return update_record(db, product, payload.model_dump(exclude_unset=True))


@router.get("/suppliers", response_model=list[SupplierRead])
def list_suppliers(
    db: DbSession,
    _user: CurrentUser,
    active: bool | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> list[Supplier]:
    query = select(Supplier).order_by(Supplier.name).limit(limit).offset(offset)
    if active is not None:
        query = query.where(Supplier.active.is_(active))
    return list(db.scalars(query))


@router.post("/suppliers", response_model=SupplierRead, status_code=status.HTTP_201_CREATED)
def create_supplier(payload: SupplierCreate, db: DbSession, _admin: AdminUser) -> Supplier:
    return save_new(db, Supplier(**payload.model_dump()))


@router.get("/suppliers/{record_id}", response_model=SupplierRead)
def read_supplier(record_id: int, db: DbSession, _user: CurrentUser) -> Supplier:
    return get_record(db, Supplier, record_id)


@router.patch("/suppliers/{record_id}", response_model=SupplierRead)
def update_supplier(
    record_id: int,
    payload: SupplierUpdate,
    db: DbSession,
    _admin: AdminUser,
) -> Supplier:
    supplier = get_record(db, Supplier, record_id)
    return update_record(db, supplier, payload.model_dump(exclude_unset=True))


@router.get("/warehouses", response_model=list[WarehouseRead])
def list_warehouses(
    db: DbSession,
    _user: CurrentUser,
    active: bool | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> list[Warehouse]:
    query = select(Warehouse).order_by(Warehouse.name).limit(limit).offset(offset)
    if active is not None:
        query = query.where(Warehouse.active.is_(active))
    return list(db.scalars(query))


@router.post("/warehouses", response_model=WarehouseRead, status_code=status.HTTP_201_CREATED)
def create_warehouse(payload: WarehouseCreate, db: DbSession, _admin: AdminUser) -> Warehouse:
    return save_new(db, Warehouse(**payload.model_dump()))


@router.get("/warehouses/{record_id}", response_model=WarehouseRead)
def read_warehouse(record_id: int, db: DbSession, _user: CurrentUser) -> Warehouse:
    return get_record(db, Warehouse, record_id)


@router.patch("/warehouses/{record_id}", response_model=WarehouseRead)
def update_warehouse(
    record_id: int,
    payload: WarehouseUpdate,
    db: DbSession,
    _admin: AdminUser,
) -> Warehouse:
    warehouse = get_record(db, Warehouse, record_id)
    return update_record(db, warehouse, payload.model_dump(exclude_unset=True))
