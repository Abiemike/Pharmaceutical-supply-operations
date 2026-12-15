from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, model_validator


class UserCreate(BaseModel):
    email: EmailStr
    password: str = Field(min_length=12, max_length=128)


class BootstrapAdmin(UserCreate):
    bootstrap_token: str = Field(min_length=1)


class UserRead(BaseModel):
    id: int
    email: EmailStr
    is_active: bool
    roles: list[str]
    created_at: datetime


class TokenRead(BaseModel):
    access_token: str
    token_type: str = "bearer"


class ProductFields(BaseModel):
    sku: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=200)
    generic_name: str | None = Field(default=None, max_length=200)
    brand: str | None = Field(default=None, max_length=120)
    strength: str | None = Field(default=None, max_length=80)
    dosage_form: str | None = Field(default=None, max_length=80)
    unit: str = Field(min_length=1, max_length=40)
    category: str | None = Field(default=None, max_length=100)
    manufacturer: str | None = Field(default=None, max_length=160)
    registration_number: str | None = Field(default=None, max_length=100)
    controlled: bool = False


class ProductCreate(ProductFields):
    pass


class ProductUpdate(BaseModel):
    sku: str | None = Field(default=None, min_length=1, max_length=64)
    name: str | None = Field(default=None, min_length=1, max_length=200)
    generic_name: str | None = Field(default=None, max_length=200)
    brand: str | None = Field(default=None, max_length=120)
    strength: str | None = Field(default=None, max_length=80)
    dosage_form: str | None = Field(default=None, max_length=80)
    unit: str | None = Field(default=None, min_length=1, max_length=40)
    category: str | None = Field(default=None, max_length=100)
    manufacturer: str | None = Field(default=None, max_length=160)
    registration_number: str | None = Field(default=None, max_length=100)
    controlled: bool | None = None
    active: bool | None = None


class ProductRead(ProductFields):
    id: int
    active: bool
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)


class SupplierFields(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    license_number: str | None = Field(default=None, max_length=100)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=40)
    address: str | None = Field(default=None, max_length=500)


class SupplierCreate(SupplierFields):
    pass


class SupplierUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    license_number: str | None = Field(default=None, max_length=100)
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=40)
    address: str | None = Field(default=None, max_length=500)
    active: bool | None = None


class SupplierRead(SupplierFields):
    id: int
    active: bool
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)


class WarehouseFields(BaseModel):
    code: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=200)
    branch: str | None = Field(default=None, max_length=160)
    address: str | None = Field(default=None, max_length=500)


class WarehouseCreate(WarehouseFields):
    pass


class WarehouseUpdate(BaseModel):
    code: str | None = Field(default=None, min_length=1, max_length=64)
    name: str | None = Field(default=None, min_length=1, max_length=200)
    branch: str | None = Field(default=None, max_length=160)
    address: str | None = Field(default=None, max_length=500)
    active: bool | None = None


class WarehouseRead(WarehouseFields):
    id: int
    active: bool
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)


class BatchReceive(BaseModel):
    product_id: int = Field(gt=0)
    warehouse_id: int = Field(gt=0)
    batch_number: str = Field(min_length=1, max_length=100)
    manufacturing_date: date | None = None
    expiry_date: date
    quantity: Decimal = Field(gt=0, max_digits=18, decimal_places=3)

    @model_validator(mode="after")
    def manufacturing_precedes_expiry(self) -> "BatchReceive":
        if self.manufacturing_date and self.manufacturing_date >= self.expiry_date:
            raise ValueError("Manufacturing date must be before expiry date")
        return self


class BatchRelease(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


class InventoryAdjustment(BaseModel):
    batch_id: int = Field(gt=0)
    warehouse_id: int = Field(gt=0)
    quantity_delta: Decimal = Field(
        allow_inf_nan=False,
        max_digits=18,
        decimal_places=3,
    )
    reason: str = Field(min_length=3, max_length=500)

    @model_validator(mode="after")
    def quantity_must_not_be_zero(self) -> "InventoryAdjustment":
        if self.quantity_delta == 0:
            raise ValueError("Adjustment quantity must not be zero")
        return self


class ReservationCreate(BaseModel):
    product_id: int = Field(gt=0)
    warehouse_id: int = Field(gt=0)
    quantity: Decimal = Field(gt=0, max_digits=18, decimal_places=3)
    reference: str = Field(min_length=1, max_length=120)


class ReservationItemRead(BaseModel):
    batch_id: int
    batch_number: str
    expiry_date: date
    quantity: Decimal


class ReservationRead(BaseModel):
    id: int
    product_id: int
    warehouse_id: int
    quantity: Decimal
    reference: str
    status: str
    allocations: list[ReservationItemRead]


class StockTransferItemCreate(BaseModel):
    batch_id: int = Field(gt=0)
    quantity: Decimal = Field(gt=0, max_digits=18, decimal_places=3)


class StockTransferCreate(BaseModel):
    source_warehouse_id: int = Field(gt=0)
    destination_warehouse_id: int = Field(gt=0)
    reference: str = Field(min_length=1, max_length=120)
    items: list[StockTransferItemCreate] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def validate_transfer(self) -> "StockTransferCreate":
        if self.source_warehouse_id == self.destination_warehouse_id:
            raise ValueError("Source and destination warehouses must differ")
        batch_ids = [item.batch_id for item in self.items]
        if len(batch_ids) != len(set(batch_ids)):
            raise ValueError("Each batch can appear only once in a transfer")
        return self


class InventoryBalanceRead(BaseModel):
    batch_id: int
    batch_number: str
    product_id: int
    product_name: str
    sku: str
    warehouse_id: int
    warehouse_name: str
    on_hand_quantity: Decimal
    reserved_quantity: Decimal
    available_quantity: Decimal
    expiry_date: date
    quality_status: str
    recalled: bool


class BatchReceiveRead(BaseModel):
    id: int
    product_id: int
    batch_number: str
    manufacturing_date: date | None
    expiry_date: date
    quality_status: str
    recalled: bool
    warehouse_id: int
    quantity: Decimal


class BatchStatusRead(BaseModel):
    id: int
    batch_number: str
    quality_status: str
    recalled: bool
    model_config = ConfigDict(from_attributes=True)


class InventoryTransactionRead(BaseModel):
    id: int
    batch_id: int
    warehouse_id: int
    transaction_type: str
    quantity_delta: Decimal
    reference: str | None
    reason: str | None
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)


class StockTransferRead(BaseModel):
    id: int
    source_warehouse_id: int
    destination_warehouse_id: int
    status: str
    reference: str
    created_at: datetime
    received_at: datetime | None
