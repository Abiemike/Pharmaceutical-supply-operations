from datetime import date, timedelta
from decimal import Decimal

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from smartstock.dependencies import AdminUser, CurrentUser, DbSession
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
    Warehouse,
)
from smartstock.schemas import (
    BatchReceive,
    BatchReceiveRead,
    BatchRelease,
    BatchStatusRead,
    InventoryAdjustment,
    InventoryBalanceRead,
    InventoryTransactionRead,
    ReservationCreate,
    ReservationItemRead,
    ReservationRead,
    StockTransferCreate,
    StockTransferRead,
)

router = APIRouter(prefix="/api/inventory", tags=["inventory"])
DbAdmin = AdminUser
DbUser = CurrentUser


def _balance_rows(
    db: Session,
    *,
    warehouse_id: int | None = None,
    product_id: int | None = None,
    expiry_on_or_before: date | None = None,
    only_on_hand: bool = False,
    limit: int | None = None,
    offset: int = 0,
):
    query = (
        select(InventoryBalance, PharmaceuticalBatch, Product, Warehouse)
        .join(PharmaceuticalBatch, PharmaceuticalBatch.id == InventoryBalance.batch_id)
        .join(Product, Product.id == PharmaceuticalBatch.product_id)
        .join(Warehouse, Warehouse.id == InventoryBalance.warehouse_id)
        .order_by(PharmaceuticalBatch.expiry_date, Product.name, Warehouse.name)
    )
    if warehouse_id is not None:
        query = query.where(InventoryBalance.warehouse_id == warehouse_id)
    if product_id is not None:
        query = query.where(PharmaceuticalBatch.product_id == product_id)
    if expiry_on_or_before is not None:
        query = query.where(PharmaceuticalBatch.expiry_date <= expiry_on_or_before)
    if only_on_hand:
        query = query.where(InventoryBalance.on_hand_quantity > 0)
    if limit is not None:
        query = query.limit(limit).offset(offset)
    return db.execute(query).all()


def _balance_read(
    balance: InventoryBalance,
    batch: PharmaceuticalBatch,
    product: Product,
    warehouse: Warehouse,
) -> InventoryBalanceRead:
    physical_available = balance.on_hand_quantity - balance.reserved_quantity
    eligible = (
        batch.quality_status == "released"
        and not batch.recalled
        and batch.expiry_date > date.today()
    )
    return InventoryBalanceRead(
        batch_id=batch.id,
        batch_number=batch.batch_number,
        product_id=product.id,
        product_name=product.name,
        sku=product.sku,
        warehouse_id=warehouse.id,
        warehouse_name=warehouse.name,
        on_hand_quantity=balance.on_hand_quantity,
        reserved_quantity=balance.reserved_quantity,
        available_quantity=physical_available if eligible else Decimal("0"),
        expiry_date=batch.expiry_date,
        quality_status=batch.quality_status,
        recalled=batch.recalled,
    )


def _reservation_read(db: Session, reservation: StockReservation) -> ReservationRead:
    rows = db.execute(
        select(StockReservationItem, PharmaceuticalBatch)
        .join(PharmaceuticalBatch, PharmaceuticalBatch.id == StockReservationItem.batch_id)
        .where(StockReservationItem.reservation_id == reservation.id)
        .order_by(PharmaceuticalBatch.expiry_date)
    ).all()
    return ReservationRead(
        id=reservation.id,
        product_id=reservation.product_id,
        warehouse_id=reservation.warehouse_id,
        quantity=reservation.quantity,
        reference=reservation.reference,
        status=reservation.status,
        allocations=[
            ReservationItemRead(
                batch_id=batch.id,
                batch_number=batch.batch_number,
                expiry_date=batch.expiry_date,
                quantity=item.quantity,
            )
            for item, batch in rows
        ],
    )


def _transfer_read(transfer: StockTransfer) -> StockTransferRead:
    return StockTransferRead(
        id=transfer.id,
        source_warehouse_id=transfer.source_warehouse_id,
        destination_warehouse_id=transfer.destination_warehouse_id,
        status=transfer.status,
        reference=transfer.reference,
        created_at=transfer.created_at,
        received_at=transfer.received_at,
    )


@router.get("/balances", response_model=list[InventoryBalanceRead])
def list_balances(
    db: DbSession,
    _user: DbUser,
    warehouse_id: int | None = None,
    product_id: int | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
) -> list[InventoryBalanceRead]:
    rows = _balance_rows(
        db,
        warehouse_id=warehouse_id,
        product_id=product_id,
        limit=limit,
        offset=offset,
    )
    return [_balance_read(*row) for row in rows]


@router.get("/expiry-alerts", response_model=list[InventoryBalanceRead])
def expiry_alerts(
    db: DbSession,
    _user: DbUser,
    days: int = Query(default=90, ge=0, le=365),
    warehouse_id: int | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
) -> list[InventoryBalanceRead]:
    cutoff = date.today() + timedelta(days=days)
    rows = _balance_rows(
        db,
        warehouse_id=warehouse_id,
        expiry_on_or_before=cutoff,
        only_on_hand=True,
        limit=limit,
    )
    return [_balance_read(*row) for row in rows]


@router.get("/transactions", response_model=list[InventoryTransactionRead])
def list_transactions(
    db: DbSession,
    _user: DbUser,
    batch_id: int | None = None,
    warehouse_id: int | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> list[InventoryTransaction]:
    query = select(InventoryTransaction).order_by(InventoryTransaction.created_at.desc())
    if batch_id is not None:
        query = query.where(InventoryTransaction.batch_id == batch_id)
    if warehouse_id is not None:
        query = query.where(InventoryTransaction.warehouse_id == warehouse_id)
    return list(db.scalars(query.offset(offset).limit(limit)))


@router.post("/receipts", response_model=BatchReceiveRead, status_code=status.HTTP_201_CREATED)
def create_initial_batch(
    payload: BatchReceive,
    db: DbSession,
    user: DbAdmin,
) -> BatchReceiveRead:
    batch = receive_batch(db, user, payload)
    return BatchReceiveRead(
        id=batch.id,
        product_id=batch.product_id,
        batch_number=batch.batch_number,
        manufacturing_date=batch.manufacturing_date,
        expiry_date=batch.expiry_date,
        quality_status=batch.quality_status,
        recalled=batch.recalled,
        warehouse_id=payload.warehouse_id,
        quantity=payload.quantity,
    )


@router.post("/batches/{batch_id}/release", response_model=BatchStatusRead)
def release_quality_hold(
    batch_id: int,
    payload: BatchRelease,
    db: DbSession,
    user: DbAdmin,
) -> PharmaceuticalBatch:
    return release_batch(db, user, batch_id, payload.reason)


@router.post("/batches/{batch_id}/quarantine", response_model=BatchStatusRead)
def quarantine_quality_hold(
    batch_id: int,
    payload: BatchRelease,
    db: DbSession,
    user: DbAdmin,
) -> PharmaceuticalBatch:
    return quarantine_batch(db, user, batch_id, payload.reason)


@router.post("/batches/{batch_id}/recall", response_model=BatchStatusRead)
def recall_product_batch(
    batch_id: int,
    payload: BatchRelease,
    db: DbSession,
    user: DbAdmin,
) -> PharmaceuticalBatch:
    return recall_batch(db, user, batch_id, payload.reason)


@router.post("/adjustments", response_model=InventoryBalanceRead)
def create_adjustment(
    payload: InventoryAdjustment,
    db: DbSession,
    user: DbAdmin,
) -> InventoryBalanceRead:
    balance = adjust_inventory(db, user, payload)
    batch = db.get(PharmaceuticalBatch, balance.batch_id)
    product = db.get(Product, batch.product_id) if batch else None
    warehouse = db.get(Warehouse, balance.warehouse_id)
    if batch is None or product is None or warehouse is None:
        raise HTTPException(status_code=500, detail="Inventory balance references missing master data")
    return _balance_read(balance, batch, product, warehouse)


@router.post("/reservations", response_model=ReservationRead, status_code=status.HTTP_201_CREATED)
def create_stock_reservation(
    payload: ReservationCreate,
    db: DbSession,
    user: DbAdmin,
) -> ReservationRead:
    reservation = create_reservation(db, user, payload)
    return _reservation_read(db, reservation)


@router.post("/reservations/{reservation_id}/issue", response_model=ReservationRead)
def issue_stock_reservation(
    reservation_id: int,
    db: DbSession,
    user: DbAdmin,
) -> ReservationRead:
    return _reservation_read(db, issue_reservation(db, user, reservation_id))


@router.post("/reservations/{reservation_id}/release", response_model=ReservationRead)
def release_stock_reservation(
    reservation_id: int,
    db: DbSession,
    user: DbAdmin,
) -> ReservationRead:
    return _reservation_read(db, release_reservation(db, user, reservation_id))


@router.post("/transfers", response_model=StockTransferRead, status_code=status.HTTP_201_CREATED)
def dispatch_stock_transfer(
    payload: StockTransferCreate,
    db: DbSession,
    user: DbAdmin,
) -> StockTransferRead:
    return _transfer_read(dispatch_transfer(db, user, payload))


@router.post("/transfers/{transfer_id}/receive", response_model=StockTransferRead)
def receive_stock_transfer(
    transfer_id: int,
    db: DbSession,
    user: DbAdmin,
) -> StockTransferRead:
    return _transfer_read(receive_transfer(db, user, transfer_id))
