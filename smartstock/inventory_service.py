from datetime import date, datetime, timezone
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from smartstock.models import (
    InventoryBalance,
    InventoryTransaction,
    PharmaceuticalBatch,
    Product,
    StockReservation,
    StockReservationItem,
    StockTransfer,
    StockTransferItem,
    User,
    Warehouse,
)
from smartstock.schemas import (
    BatchReceive,
    InventoryAdjustment,
    ReservationCreate,
    StockTransferCreate,
)


def _commit(db: Session) -> None:
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="A conflicting inventory record already exists") from None


def _active_product(db: Session, product_id: int) -> Product:
    product = db.scalar(select(Product).where(Product.id == product_id, Product.active.is_(True)))
    if product is None:
        raise HTTPException(status_code=404, detail="Active product not found")
    return product


def _active_warehouse(db: Session, warehouse_id: int) -> Warehouse:
    warehouse = db.scalar(select(Warehouse).where(Warehouse.id == warehouse_id, Warehouse.active.is_(True)))
    if warehouse is None:
        raise HTTPException(status_code=404, detail="Active warehouse not found")
    return warehouse


def _transaction(
    *,
    batch_id: int,
    warehouse_id: int,
    user_id: int,
    transaction_type: str,
    quantity_delta: Decimal = Decimal("0"),
    reference: str | None = None,
    reason: str | None = None,
) -> InventoryTransaction:
    return InventoryTransaction(
        batch_id=batch_id,
        warehouse_id=warehouse_id,
        user_id=user_id,
        transaction_type=transaction_type,
        quantity_delta=quantity_delta,
        reference=reference,
        reason=reason,
    )


def receive_batch(db: Session, user: User, payload: BatchReceive) -> PharmaceuticalBatch:
    _active_product(db, payload.product_id)
    _active_warehouse(db, payload.warehouse_id)
    if payload.expiry_date <= date.today():
        raise HTTPException(status_code=422, detail="Expired stock cannot be received into available inventory")
    if db.scalar(
        select(PharmaceuticalBatch.id).where(
            PharmaceuticalBatch.product_id == payload.product_id,
            PharmaceuticalBatch.batch_number == payload.batch_number,
        )
    ) is not None:
        raise HTTPException(
            status_code=409,
            detail="This product batch already exists; use a purchase receipt to add its stock",
        )

    batch = PharmaceuticalBatch(
        product_id=payload.product_id,
        batch_number=payload.batch_number,
        manufacturing_date=payload.manufacturing_date,
        expiry_date=payload.expiry_date,
        quality_status="quarantined",
    )
    db.add(batch)
    db.flush()
    db.add(
        InventoryBalance(
            batch_id=batch.id,
            warehouse_id=payload.warehouse_id,
            on_hand_quantity=payload.quantity,
            reserved_quantity=Decimal("0"),
        )
    )
    db.add(
        _transaction(
            batch_id=batch.id,
            warehouse_id=payload.warehouse_id,
            user_id=user.id,
            transaction_type="receipt",
            quantity_delta=payload.quantity,
            reference=f"Initial batch receipt: {payload.batch_number}",
        )
    )
    _commit(db)
    db.refresh(batch)
    return batch


def release_batch(db: Session, user: User, batch_id: int, reason: str) -> PharmaceuticalBatch:
    batch = db.get(PharmaceuticalBatch, batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="Batch not found")
    if batch.recalled:
        raise HTTPException(status_code=409, detail="A recalled batch cannot be released")
    if batch.expiry_date <= date.today():
        raise HTTPException(status_code=409, detail="An expired batch cannot be released")
    if batch.quality_status == "released":
        raise HTTPException(status_code=409, detail="Batch is already released")
    released = db.execute(
        update(PharmaceuticalBatch)
        .where(
            PharmaceuticalBatch.id == batch_id,
            PharmaceuticalBatch.recalled.is_(False),
            PharmaceuticalBatch.expiry_date > date.today(),
        )
        .values(quality_status="released")
    )
    if released.rowcount != 1:
        db.rollback()
        raise HTTPException(status_code=409, detail="Batch is no longer eligible for release")
    balances = list(db.scalars(select(InventoryBalance).where(InventoryBalance.batch_id == batch_id)))
    for balance in balances:
        db.add(
            _transaction(
                batch_id=batch_id,
                warehouse_id=balance.warehouse_id,
                user_id=user.id,
                transaction_type="quality_release",
                reference=f"Batch {batch.batch_number}",
                reason=reason,
            )
        )
    _commit(db)
    db.refresh(batch)
    return batch


def quarantine_batch(db: Session, user: User, batch_id: int, reason: str) -> PharmaceuticalBatch:
    batch = db.get(PharmaceuticalBatch, batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="Batch not found")
    if batch.recalled:
        raise HTTPException(status_code=409, detail="A recalled batch cannot be changed to quarantine")
    balances = list(db.scalars(select(InventoryBalance).where(InventoryBalance.batch_id == batch_id)))
    if any(balance.reserved_quantity > 0 for balance in balances):
        raise HTTPException(status_code=409, detail="Release active stock reservations before quarantining this batch")
    quarantined = db.execute(
        update(PharmaceuticalBatch)
        .where(
            PharmaceuticalBatch.id == batch_id,
            PharmaceuticalBatch.recalled.is_(False),
            ~select(InventoryBalance.id)
            .where(
                InventoryBalance.batch_id == batch_id,
                InventoryBalance.reserved_quantity > 0,
            )
            .exists(),
        )
        .values(quality_status="quarantined")
    )
    if quarantined.rowcount != 1:
        db.rollback()
        raise HTTPException(status_code=409, detail="Batch has active reservations or changed quality status")
    for balance in balances:
        db.add(
            _transaction(
                batch_id=batch_id,
                warehouse_id=balance.warehouse_id,
                user_id=user.id,
                transaction_type="quarantine",
                reference=f"Batch {batch.batch_number}",
                reason=reason,
            )
        )
    _commit(db)
    db.refresh(batch)
    return batch


def recall_batch(db: Session, user: User, batch_id: int, reason: str) -> PharmaceuticalBatch:
    batch = db.get(PharmaceuticalBatch, batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="Batch not found")
    if batch.recalled:
        raise HTTPException(status_code=409, detail="Batch is already recalled")
    batch.recalled = True
    balances = list(db.scalars(select(InventoryBalance).where(InventoryBalance.batch_id == batch_id)))
    for balance in balances:
        db.add(
            _transaction(
                batch_id=batch_id,
                warehouse_id=balance.warehouse_id,
                user_id=user.id,
                transaction_type="recall",
                reference=f"Batch {batch.batch_number}",
                reason=reason,
            )
        )
    _commit(db)
    db.refresh(batch)
    return batch


def adjust_inventory(db: Session, user: User, payload: InventoryAdjustment) -> InventoryBalance:
    batch = db.get(PharmaceuticalBatch, payload.batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="Batch not found")
    _active_warehouse(db, payload.warehouse_id)
    balance = db.scalar(
        select(InventoryBalance).where(
            InventoryBalance.batch_id == payload.batch_id,
            InventoryBalance.warehouse_id == payload.warehouse_id,
        )
    )
    if balance is None:
        raise HTTPException(status_code=404, detail="Batch has no balance at this warehouse")

    statement = update(InventoryBalance).where(InventoryBalance.id == balance.id)
    if payload.quantity_delta < 0:
        statement = statement.where(
            InventoryBalance.on_hand_quantity + payload.quantity_delta >= InventoryBalance.reserved_quantity
        )
    result = db.execute(
        statement.values(on_hand_quantity=InventoryBalance.on_hand_quantity + payload.quantity_delta)
    )
    if result.rowcount != 1:
        db.rollback()
        raise HTTPException(status_code=409, detail="Adjustment would consume reserved or unavailable stock")
    db.add(
        _transaction(
            batch_id=batch.id,
            warehouse_id=payload.warehouse_id,
            user_id=user.id,
            transaction_type="adjustment",
            quantity_delta=payload.quantity_delta,
            reason=payload.reason,
        )
    )
    _commit(db)
    db.refresh(balance)
    return balance


def create_reservation(db: Session, user: User, payload: ReservationCreate) -> StockReservation:
    _active_product(db, payload.product_id)
    _active_warehouse(db, payload.warehouse_id)
    candidates = db.execute(
        select(InventoryBalance, PharmaceuticalBatch)
        .join(PharmaceuticalBatch, PharmaceuticalBatch.id == InventoryBalance.batch_id)
        .where(
            InventoryBalance.warehouse_id == payload.warehouse_id,
            PharmaceuticalBatch.product_id == payload.product_id,
            PharmaceuticalBatch.quality_status == "released",
            PharmaceuticalBatch.recalled.is_(False),
            PharmaceuticalBatch.expiry_date > date.today(),
        )
        .order_by(PharmaceuticalBatch.expiry_date, PharmaceuticalBatch.id)
    ).all()

    reservation = StockReservation(
        product_id=payload.product_id,
        warehouse_id=payload.warehouse_id,
        created_by_id=user.id,
        quantity=payload.quantity,
        reference=payload.reference,
        status="reserved",
    )
    db.add(reservation)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="This product already has a reservation with the same reference at this warehouse",
        ) from None
    remaining = payload.quantity
    allocations: list[tuple[InventoryBalance, PharmaceuticalBatch, Decimal]] = []
    for balance, batch in candidates:
        available = balance.on_hand_quantity - balance.reserved_quantity
        if available <= 0:
            continue
        quantity = min(available, remaining)
        eligible_batch = (
            select(PharmaceuticalBatch.id)
            .where(
                PharmaceuticalBatch.id == balance.batch_id,
                PharmaceuticalBatch.quality_status == "released",
                PharmaceuticalBatch.recalled.is_(False),
                PharmaceuticalBatch.expiry_date > date.today(),
            )
            .exists()
        )
        updated = db.execute(
            update(InventoryBalance)
            .where(
                InventoryBalance.id == balance.id,
                InventoryBalance.on_hand_quantity - InventoryBalance.reserved_quantity >= quantity,
                eligible_batch,
            )
            .values(reserved_quantity=InventoryBalance.reserved_quantity + quantity)
        )
        if updated.rowcount != 1:
            db.rollback()
            raise HTTPException(status_code=409, detail="Stock changed during allocation; retry the reservation")
        allocations.append((balance, batch, quantity))
        remaining -= quantity
        if remaining == 0:
            break
    if remaining > 0:
        db.rollback()
        raise HTTPException(status_code=409, detail="Insufficient eligible stock to fulfill this reservation")

    for balance, batch, quantity in allocations:
        db.add(
            StockReservationItem(
                reservation_id=reservation.id,
                batch_id=batch.id,
                quantity=quantity,
            )
        )
        db.add(
            _transaction(
                batch_id=batch.id,
                warehouse_id=payload.warehouse_id,
                user_id=user.id,
                transaction_type="reservation",
                reference=payload.reference,
                reason=f"Reservation {reservation.id}: {quantity}",
            )
        )
    _commit(db)
    db.refresh(reservation)
    return reservation


def _reservation(db: Session, reservation_id: int) -> StockReservation:
    reservation = db.get(StockReservation, reservation_id)
    if reservation is None:
        raise HTTPException(status_code=404, detail="Reservation not found")
    if reservation.status != "reserved":
        raise HTTPException(status_code=409, detail=f"Reservation is already {reservation.status}")
    return reservation


def issue_reservation(db: Session, user: User, reservation_id: int) -> StockReservation:
    reservation = _reservation(db, reservation_id)
    items = list(
        db.scalars(
            select(StockReservationItem).where(
                StockReservationItem.reservation_id == reservation_id
            )
        )
    )
    for item in items:
        batch = db.get(PharmaceuticalBatch, item.batch_id)
        if (
            batch is None
            or batch.quality_status != "released"
            or batch.recalled
            or batch.expiry_date <= date.today()
        ):
            db.rollback()
            raise HTTPException(status_code=409, detail="Reserved stock is no longer eligible to issue")
        eligible_batch = (
            select(PharmaceuticalBatch.id)
            .where(
                PharmaceuticalBatch.id == item.batch_id,
                PharmaceuticalBatch.quality_status == "released",
                PharmaceuticalBatch.recalled.is_(False),
                PharmaceuticalBatch.expiry_date > date.today(),
            )
            .exists()
        )
        updated = db.execute(
            update(InventoryBalance)
            .where(
                InventoryBalance.batch_id == item.batch_id,
                InventoryBalance.warehouse_id == reservation.warehouse_id,
                InventoryBalance.on_hand_quantity >= item.quantity,
                InventoryBalance.reserved_quantity >= item.quantity,
                eligible_batch,
            )
            .values(
                on_hand_quantity=InventoryBalance.on_hand_quantity - item.quantity,
                reserved_quantity=InventoryBalance.reserved_quantity - item.quantity,
            )
        )
        if updated.rowcount != 1:
            db.rollback()
            raise HTTPException(status_code=409, detail="Reserved balance changed; issue was not completed")
        db.add(
            _transaction(
                batch_id=item.batch_id,
                warehouse_id=reservation.warehouse_id,
                user_id=user.id,
                transaction_type="issue",
                quantity_delta=-item.quantity,
                reference=reservation.reference,
                reason=f"Issued from reservation {reservation.id}",
            )
        )
    reservation.status = "issued"
    _commit(db)
    db.refresh(reservation)
    return reservation


def release_reservation(db: Session, user: User, reservation_id: int) -> StockReservation:
    reservation = _reservation(db, reservation_id)
    items = list(
        db.scalars(
            select(StockReservationItem).where(
                StockReservationItem.reservation_id == reservation_id
            )
        )
    )
    for item in items:
        updated = db.execute(
            update(InventoryBalance)
            .where(
                InventoryBalance.batch_id == item.batch_id,
                InventoryBalance.warehouse_id == reservation.warehouse_id,
                InventoryBalance.reserved_quantity >= item.quantity,
            )
            .values(reserved_quantity=InventoryBalance.reserved_quantity - item.quantity)
        )
        if updated.rowcount != 1:
            db.rollback()
            raise HTTPException(status_code=409, detail="Reserved balance changed; release was not completed")
        db.add(
            _transaction(
                batch_id=item.batch_id,
                warehouse_id=reservation.warehouse_id,
                user_id=user.id,
                transaction_type="reservation_release",
                reference=reservation.reference,
                reason=f"Released reservation {reservation.id}",
            )
        )
    reservation.status = "released"
    _commit(db)
    db.refresh(reservation)
    return reservation


def dispatch_transfer(db: Session, user: User, payload: StockTransferCreate) -> StockTransfer:
    source = _active_warehouse(db, payload.source_warehouse_id)
    destination = _active_warehouse(db, payload.destination_warehouse_id)
    if source.id == destination.id:
        raise HTTPException(status_code=422, detail="Source and destination warehouses must differ")

    transfer = StockTransfer(
        source_warehouse_id=source.id,
        destination_warehouse_id=destination.id,
        created_by_id=user.id,
        status="in_transit",
        reference=payload.reference,
    )
    db.add(transfer)
    db.flush()
    for requested in payload.items:
        batch = db.get(PharmaceuticalBatch, requested.batch_id)
        if batch is None:
            db.rollback()
            raise HTTPException(status_code=404, detail="Batch not found")
        if (
            batch.quality_status != "released"
            or batch.recalled
            or batch.expiry_date <= date.today()
        ):
            db.rollback()
            raise HTTPException(status_code=409, detail="Only eligible released batches can be transferred")
        source_balance = db.scalar(
            select(InventoryBalance).where(
                InventoryBalance.batch_id == batch.id,
                InventoryBalance.warehouse_id == source.id,
            )
        )
        if source_balance is None:
            db.rollback()
            raise HTTPException(status_code=404, detail="Batch has no balance at the source warehouse")
        updated = db.execute(
            update(InventoryBalance)
            .where(
                InventoryBalance.id == source_balance.id,
                InventoryBalance.on_hand_quantity - InventoryBalance.reserved_quantity >= requested.quantity,
                select(PharmaceuticalBatch.id)
                .where(
                    PharmaceuticalBatch.id == batch.id,
                    PharmaceuticalBatch.quality_status == "released",
                    PharmaceuticalBatch.recalled.is_(False),
                    PharmaceuticalBatch.expiry_date > date.today(),
                )
                .exists(),
            )
            .values(on_hand_quantity=InventoryBalance.on_hand_quantity - requested.quantity)
        )
        if updated.rowcount != 1:
            db.rollback()
            raise HTTPException(status_code=409, detail="Insufficient unreserved stock for transfer")
        db.add(
            StockTransferItem(
                transfer_id=transfer.id,
                batch_id=batch.id,
                quantity=requested.quantity,
            )
        )
        db.add(
            _transaction(
                batch_id=batch.id,
                warehouse_id=source.id,
                user_id=user.id,
                transaction_type="transfer_out",
                quantity_delta=-requested.quantity,
                reference=payload.reference,
            )
        )
    _commit(db)
    db.refresh(transfer)
    return transfer


def receive_transfer(db: Session, user: User, transfer_id: int) -> StockTransfer:
    transfer = db.get(StockTransfer, transfer_id)
    if transfer is None:
        raise HTTPException(status_code=404, detail="Transfer not found")
    if transfer.status != "in_transit":
        raise HTTPException(status_code=409, detail=f"Transfer is already {transfer.status}")
    items = list(
        db.scalars(select(StockTransferItem).where(StockTransferItem.transfer_id == transfer_id))
    )
    for item in items:
        balance = db.scalar(
            select(InventoryBalance).where(
                InventoryBalance.batch_id == item.batch_id,
                InventoryBalance.warehouse_id == transfer.destination_warehouse_id,
            )
        )
        if balance is None:
            balance = InventoryBalance(
                batch_id=item.batch_id,
                warehouse_id=transfer.destination_warehouse_id,
                on_hand_quantity=Decimal("0"),
                reserved_quantity=Decimal("0"),
            )
            db.add(balance)
            db.flush()
        db.execute(
            update(InventoryBalance)
            .where(InventoryBalance.id == balance.id)
            .values(on_hand_quantity=InventoryBalance.on_hand_quantity + item.quantity)
        )
        db.add(
            _transaction(
                batch_id=item.batch_id,
                warehouse_id=transfer.destination_warehouse_id,
                user_id=user.id,
                transaction_type="transfer_in",
                quantity_delta=item.quantity,
                reference=transfer.reference,
            )
        )
    transfer.status = "received"
    transfer.received_at = datetime.now(timezone.utc)
    _commit(db)
    db.refresh(transfer)
    return transfer
