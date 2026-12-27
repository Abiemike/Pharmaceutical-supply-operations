import re
from collections.abc import Generator
from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from smartstock import main as app_module
from smartstock.database import Base, get_db
from smartstock.models import Role, User


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Generator[TestClient, None, None]:
    test_engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSession = sessionmaker(bind=test_engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(app_module, "engine", test_engine)
    monkeypatch.setattr(app_module, "SessionLocal", TestingSession)

    def override_get_db() -> Generator[Session, None, None]:
        with TestingSession() as db:
            yield db

    app_module.app.dependency_overrides[get_db] = override_get_db
    with TestClient(app_module.app) as test_client:
        yield test_client
    app_module.app.dependency_overrides.clear()
    Base.metadata.drop_all(bind=test_engine)
    test_engine.dispose()


def create_admin(client: TestClient) -> str:
    response = client.post(
        "/api/auth/register",
        json={"email": "admin@example.com", "password": "secure-password-123"},
    )
    assert response.status_code == 201

    db_generator = next(iter(app_module.app.dependency_overrides.values()))()
    db = next(db_generator)
    try:
        user = db.scalar(select(User).where(User.email == "admin@example.com"))
        assert user is not None
        role = db.scalar(select(Role).where(Role.name == "admin"))
        assert role is not None
        user.roles.append(role)
        db.commit()
    finally:
        db_generator.close()

    token_response = client.post(
        "/api/auth/token",
        data={"username": "admin@example.com", "password": "secure-password-123"},
    )
    assert token_response.status_code == 200
    return token_response.json()["access_token"]


def login_web(client: TestClient, email: str, password: str) -> None:
    login_page = client.get("/login")
    assert login_page.status_code == 200
    csrf_token = re.search(r'name="csrf_token" value="([^"]+)"', login_page.text)
    assert csrf_token is not None
    response = client.post(
        "/login",
        data={
            "email": email,
            "password": password,
            "csrf_token": csrf_token.group(1),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/"


def test_catalog_requires_login_and_admin_for_writes(client: TestClient) -> None:
    assert client.get("/api/products").status_code == 401

    registration = client.post(
        "/api/auth/register",
        json={"email": "viewer@example.com", "password": "secure-password-123"},
    )
    assert registration.status_code == 201
    viewer_token = client.post(
        "/api/auth/token",
        data={"username": "viewer@example.com", "password": "secure-password-123"},
    ).json()["access_token"]
    response = client.post(
        "/api/products",
        json={"sku": "MED-001", "name": "Example Medicine", "unit": "tablet"},
        headers={"Authorization": f"Bearer {viewer_token}"},
    )
    assert response.status_code == 403


def test_admin_can_create_and_read_catalog_records(client: TestClient) -> None:
    token = create_admin(client)
    headers = {"Authorization": f"Bearer {token}"}
    response = client.post(
        "/api/products",
        json={"sku": "MED-001", "name": "Example Medicine", "unit": "tablet"},
        headers=headers,
    )
    assert response.status_code == 201
    assert response.json()["sku"] == "MED-001"

    duplicate = client.post(
        "/api/products",
        json={"sku": "MED-001", "name": "Duplicate SKU", "unit": "tablet"},
        headers=headers,
    )
    assert duplicate.status_code == 409
    assert client.get("/api/products", headers=headers).json()[0]["name"] == "Example Medicine"


def test_registration_rejects_duplicate_email(client: TestClient) -> None:
    payload = {"email": "same@example.com", "password": "secure-password-123"}
    assert client.post("/api/auth/register", json=payload).status_code == 201
    assert client.post("/api/auth/register", json=payload).status_code == 409


def test_web_dashboard_requires_login_and_renders_after_sign_in(client: TestClient) -> None:
    redirect = client.get("/", follow_redirects=False)
    assert redirect.status_code == 303
    assert redirect.headers["location"] == "/login"

    client.post(
        "/api/auth/register",
        json={"email": "viewer@example.com", "password": "secure-password-123"},
    )
    login_web(client, "viewer@example.com", "secure-password-123")
    dashboard = client.get("/")
    assert dashboard.status_code == 200
    assert "OPERATIONS OVERVIEW" in dashboard.text
    assert "viewer@example.com" in dashboard.text


def test_admin_can_create_product_through_web_form(client: TestClient) -> None:
    create_admin(client)
    login_web(client, "admin@example.com", "secure-password-123")
    csrf_token = client.cookies.get("smartstock_csrf")
    assert csrf_token

    new_page = client.get("/products/new")
    assert new_page.status_code == 200
    assert "Add product" in new_page.text

    response = client.post(
        "/products/new",
        data={
            "csrf_token": csrf_token,
            "sku": "UI-MED-001",
            "name": "Web Form Medicine",
            "unit": "tablet",
            "controlled": "false",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    catalog_page = client.get("/products")
    assert catalog_page.status_code == 200
    assert "Web Form Medicine" in catalog_page.text
    edit_link = re.search(r'href="/products/(\d+)/edit"', catalog_page.text)
    assert edit_link is not None
    edit_page = client.get(f"/products/{edit_link.group(1)}/edit")
    assert edit_page.status_code == 200
    assert "Edit product" in edit_page.text

    update_response = client.post(
        f"/products/{edit_link.group(1)}/edit",
        data={
            "csrf_token": csrf_token,
            "sku": "UI-MED-001",
            "name": "Updated Medicine",
            "unit": "tablet",
        },
        follow_redirects=False,
    )
    assert update_response.status_code == 303
    assert "Updated Medicine" in client.get("/products").text


def test_viewer_cannot_open_catalog_creation_form(client: TestClient) -> None:
    client.post(
        "/api/auth/register",
        json={"email": "viewer@example.com", "password": "secure-password-123"},
    )
    login_web(client, "viewer@example.com", "secure-password-123")
    assert client.get("/products").status_code == 200
    assert client.get("/products/new").status_code == 403


def create_inventory_master_data(client: TestClient) -> tuple[dict[str, str], int, int]:
    token = create_admin(client)
    headers = {"Authorization": f"Bearer {token}"}
    product = client.post(
        "/api/products",
        headers=headers,
        json={"sku": "INV-MED-001", "name": "Inventory Medicine", "unit": "box"},
    )
    warehouse = client.post(
        "/api/warehouses",
        headers=headers,
        json={"code": "INV-WH-001", "name": "Main Warehouse"},
    )
    assert product.status_code == 201
    assert warehouse.status_code == 201
    return headers, product.json()["id"], warehouse.json()["id"]


def receive_inventory_batch(
    client: TestClient,
    headers: dict[str, str],
    product_id: int,
    warehouse_id: int,
    batch_number: str,
    quantity: str,
    expiry_date: date,
) -> int:
    response = client.post(
        "/api/inventory/receipts",
        headers=headers,
        json={
            "product_id": product_id,
            "warehouse_id": warehouse_id,
            "batch_number": batch_number,
            "expiry_date": expiry_date.isoformat(),
            "quantity": quantity,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_inventory_fefo_reservations_issue_in_expiry_order(client: TestClient) -> None:
    headers, product_id, warehouse_id = create_inventory_master_data(client)
    first_batch = receive_inventory_batch(
        client, headers, product_id, warehouse_id, "LOT-EARLY", "10", date.today() + timedelta(days=30)
    )
    second_batch = receive_inventory_batch(
        client, headers, product_id, warehouse_id, "LOT-LATE", "20", date.today() + timedelta(days=90)
    )

    quarantined_reservation = client.post(
        "/api/inventory/reservations",
        headers=headers,
        json={
            "product_id": product_id,
            "warehouse_id": warehouse_id,
            "quantity": "1",
            "reference": "ORDER-BEFORE-QA",
        },
    )
    assert quarantined_reservation.status_code == 409

    for batch_id in (first_batch, second_batch):
        release_response = client.post(
            f"/api/inventory/batches/{batch_id}/release",
            headers=headers,
            json={"reason": "Quality review passed"},
        )
        assert release_response.status_code == 200

    reservation = client.post(
        "/api/inventory/reservations",
        headers=headers,
        json={
            "product_id": product_id,
            "warehouse_id": warehouse_id,
            "quantity": "12",
            "reference": "ORDER-FEFO-001",
        },
    )
    assert reservation.status_code == 201
    allocations = reservation.json()["allocations"]
    assert [(item["batch_number"], Decimal(item["quantity"])) for item in allocations] == [
        ("LOT-EARLY", Decimal("10.000")),
        ("LOT-LATE", Decimal("2.000")),
    ]

    issue_response = client.post(
        f"/api/inventory/reservations/{reservation.json()['id']}/issue",
        headers=headers,
    )
    assert issue_response.status_code == 200
    balances = client.get("/api/inventory/balances", headers=headers).json()
    by_batch = {balance["batch_number"]: balance for balance in balances}
    assert Decimal(str(by_batch["LOT-EARLY"]["on_hand_quantity"])) == 0
    assert Decimal(str(by_batch["LOT-LATE"]["on_hand_quantity"])) == 18


def test_inventory_transfer_changes_destination_only_on_receipt(client: TestClient) -> None:
    headers, product_id, source_id = create_inventory_master_data(client)
    destination_response = client.post(
        "/api/warehouses",
        headers=headers,
        json={"code": "INV-WH-002", "name": "Regional Warehouse"},
    )
    assert destination_response.status_code == 201
    destination_id = destination_response.json()["id"]
    batch_id = receive_inventory_batch(
        client,
        headers,
        product_id,
        source_id,
        "LOT-TRANSFER",
        "15",
        date.today() + timedelta(days=90),
    )
    release_response = client.post(
        f"/api/inventory/batches/{batch_id}/release",
        headers=headers,
        json={"reason": "Quality review passed"},
    )
    assert release_response.status_code == 200

    dispatch = client.post(
        "/api/inventory/transfers",
        headers=headers,
        json={
            "source_warehouse_id": source_id,
            "destination_warehouse_id": destination_id,
            "reference": "TRANSFER-001",
            "items": [{"batch_id": batch_id, "quantity": "6"}],
        },
    )
    assert dispatch.status_code == 201
    assert dispatch.json()["status"] == "in_transit"

    balances = client.get("/api/inventory/balances", headers=headers).json()
    source_balance = next(row for row in balances if row["warehouse_id"] == source_id)
    assert Decimal(str(source_balance["on_hand_quantity"])) == 9
    assert not any(row["warehouse_id"] == destination_id for row in balances)

    receipt = client.post(
        f"/api/inventory/transfers/{dispatch.json()['id']}/receive",
        headers=headers,
    )
    assert receipt.status_code == 200
    assert receipt.json()["status"] == "received"
    balances = client.get("/api/inventory/balances", headers=headers).json()
    destination_balance = next(row for row in balances if row["warehouse_id"] == destination_id)
    assert Decimal(str(destination_balance["on_hand_quantity"])) == 6


def test_inventory_recall_blocks_release_and_adjustment_cannot_create_negative_stock(
    client: TestClient,
) -> None:
    headers, product_id, warehouse_id = create_inventory_master_data(client)
    batch_id = receive_inventory_batch(
        client,
        headers,
        product_id,
        warehouse_id,
        "LOT-RECALL",
        "5",
        date.today() + timedelta(days=60),
    )
    adjustment = client.post(
        "/api/inventory/adjustments",
        headers=headers,
        json={
            "batch_id": batch_id,
            "warehouse_id": warehouse_id,
            "quantity_delta": "-6",
            "reason": "Attempt to reduce below zero",
        },
    )
    assert adjustment.status_code == 409

    recalled = client.post(
        f"/api/inventory/batches/{batch_id}/recall",
        headers=headers,
        json={"reason": "Regulatory recall notice"},
    )
    assert recalled.status_code == 200
    release = client.post(
        f"/api/inventory/batches/{batch_id}/release",
        headers=headers,
        json={"reason": "Try to release recalled batch"},
    )
    assert release.status_code == 409
    reservation = client.post(
        "/api/inventory/reservations",
        headers=headers,
        json={
            "product_id": product_id,
            "warehouse_id": warehouse_id,
            "quantity": "1",
            "reference": "ORDER-RECALLED",
        },
    )
    assert reservation.status_code == 409

    balance = client.get("/api/inventory/balances", headers=headers).json()[0]
    assert balance["recalled"] is True
    assert Decimal(str(balance["on_hand_quantity"])) == 5
    assert Decimal(str(balance["available_quantity"])) == 0
    transactions = client.get("/api/inventory/transactions", headers=headers)
    assert transactions.status_code == 200
    assert {row["transaction_type"] for row in transactions.json()} >= {"receipt", "recall"}


def test_inventory_web_ui_receives_and_releases_a_batch(client: TestClient) -> None:
    headers, product_id, warehouse_id = create_inventory_master_data(client)
    destination = client.post(
        "/api/warehouses",
        headers=headers,
        json={"code": "UI-WH-002", "name": "UI Regional Warehouse"},
    )
    assert destination.status_code == 201
    destination_id = destination.json()["id"]
    login_web(client, "admin@example.com", "secure-password-123")
    page = client.get("/inventory")
    assert page.status_code == 200
    assert "Interactive workflows" in page.text
    assert "Stock by batch and location" in page.text

    csrf_token = client.cookies.get("smartstock_csrf")
    assert csrf_token
    receipt = client.post(
        "/inventory/receipts",
        data={
            "csrf_token": csrf_token,
            "product_id": str(product_id),
            "warehouse_id": str(warehouse_id),
            "batch_number": "LOT-WEB-001",
            "manufacturing_date": "",
            "expiry_date": (date.today() + timedelta(days=120)).isoformat(),
            "quantity": "14",
        },
        follow_redirects=False,
    )
    assert receipt.status_code == 303
    assert "quarantine" in receipt.headers["location"]

    balance = client.get("/api/inventory/balances", headers=headers).json()[0]
    assert balance["quality_status"] == "quarantined"
    assert Decimal(str(balance["available_quantity"])) == 0

    status_change = client.post(
        f"/inventory/batches/{balance['batch_id']}/status",
        data={
            "csrf_token": csrf_token,
            "action": "release",
            "reason": "Quality review passed",
        },
        follow_redirects=False,
    )
    assert status_change.status_code == 303
    inventory_page = client.get("/inventory")
    assert inventory_page.status_code == 200

    reservation = client.post(
        "/inventory/reservations",
        data={
            "csrf_token": csrf_token,
            "product_id": str(product_id),
            "warehouse_id": str(warehouse_id),
            "quantity": "4",
            "reference": "UI-ORDER-001",
        },
        follow_redirects=False,
    )
    assert reservation.status_code == 303
    inventory_page = client.get("/inventory")
    issue_link = re.search(r'action="/inventory/reservations/(\d+)/issue"', inventory_page.text)
    assert issue_link is not None
    issued = client.post(
        f"/inventory/reservations/{issue_link.group(1)}/issue",
        data={"csrf_token": csrf_token},
        follow_redirects=False,
    )
    assert issued.status_code == 303

    stock_key = f"{balance['batch_id']}|{warehouse_id}"
    transfer = client.post(
        "/inventory/transfers",
        data={
            "csrf_token": csrf_token,
            "source_stock_key": stock_key,
            "destination_warehouse_id": str(destination_id),
            "quantity": "3",
            "reference": "UI-TRANSFER-001",
        },
        follow_redirects=False,
    )
    assert transfer.status_code == 303
    inventory_page = client.get("/inventory")
    receive_link = re.search(r'action="/inventory/transfers/(\d+)/receive"', inventory_page.text)
    assert receive_link is not None
    received = client.post(
        f"/inventory/transfers/{receive_link.group(1)}/receive",
        data={"csrf_token": csrf_token},
        follow_redirects=False,
    )
    assert received.status_code == 303
    balances = client.get("/api/inventory/balances", headers=headers).json()
    destination_balance = next(row for row in balances if row["warehouse_id"] == destination_id)
    assert Decimal(str(destination_balance["on_hand_quantity"])) == 3
