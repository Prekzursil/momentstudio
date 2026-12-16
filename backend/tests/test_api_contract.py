"""Contract tests at the /api/v1 HTTP boundary (both directions).

Direction 1 — server -> client: successful responses for the money-path routes
must validate against the OpenAPI response schema generated from the app itself
(`app.openapi()`), resolved with ``jsonschema`` against the document's
``components.schemas``. This pins the wire contract: if a response_model drifts
from what the route actually serializes, these tests fail.

Direction 2 — client -> server: invalid requests must be rejected with the
documented envelopes — FastAPI's 422 validation envelope (``detail`` as a list
of {loc, msg, type}) or the repo's ``ErrorResponse`` (``detail`` + optional
``code``) for handled errors — and never with an unhandled 5xx.
"""

import asyncio
import uuid
from decimal import Decimal
from typing import Any, Dict

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.db.base import Base
from app.db.session import get_session
from app.main import app
from app.models.catalog import Category, Product
from app.models.user import User, UserRole
from app.core import security

# Money-path routes whose 2xx responses must carry an OpenAPI schema.
MONEY_ROUTES = (
    ("get", "/api/v1/catalog/categories"),
    ("get", "/api/v1/catalog/products"),
    ("get", "/api/v1/catalog/products/{slug}"),
    ("get", "/api/v1/cart"),
    ("post", "/api/v1/cart/items"),
    ("post", "/api/v1/orders"),
    ("get", "/api/v1/orders/me"),
    ("get", "/api/v1/payments/capabilities"),
    ("post", "/api/v1/payments/intent"),
)


@pytest.fixture
def test_app() -> Dict[str, object]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    SessionLocal = async_sessionmaker(engine, expire_on_commit=False)

    async def init_models() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    asyncio.run(init_models())

    async def seed_catalog() -> str:
        async with SessionLocal() as session:
            category = Category(slug="contract-cups", name="Contract Cups")
            session.add(category)
            await session.flush()
            product = Product(
                category_id=category.id,
                slug="contract-cup",
                name="Contract Cup",
                sku="CC-1",
                base_price=Decimal("25.00"),
                currency="RON",
                stock_quantity=10,
                status="published",
                is_active=True,
            )
            session.add(product)
            user = User(
                email="contract@example.com",
                username="contractuser",
                hashed_password=security.hash_password("Password123"),
                name="Contract User",
                role=UserRole.customer,
                email_verified=True,
                preferred_language="en",
            )
            session.add(user)
            await session.commit()
            return str(product.id)

    product_id = asyncio.run(seed_catalog())

    async def override_get_session():
        async with SessionLocal() as session:
            yield session

    app.dependency_overrides[get_session] = override_get_session
    client = TestClient(app)
    yield {"client": client, "session_factory": SessionLocal, "product_id": product_id}
    client.close()
    app.dependency_overrides.clear()


@pytest.fixture(scope="module")
def openapi_schema() -> Dict[str, Any]:
    return app.openapi()


def response_schema_for(openapi_schema: Dict[str, Any], path: str, status_code: int):
    """Return the JSON schema of a route's response media, or None if undeclared.

    A path can serve multiple methods; return the first method that declares
    the requested status code.
    """
    route = openapi_schema["paths"].get(path)
    if not route:
        return None
    for method in ("get", "post", "patch", "put", "delete"):
        op = route.get(method)
        if not op:
            continue
        resp = op.get("responses", {}).get(str(status_code), {})
        schema = resp.get("content", {}).get("application/json", {}).get("schema")
        if schema is not None:
            return schema
    return None


def assert_matches_openapi(
    openapi_schema: Dict[str, Any], path: str, status_code: int, payload: Any
) -> None:
    media_schema = response_schema_for(openapi_schema, path, status_code)
    assert media_schema is not None, (
        f"{path} has no OpenAPI response schema for HTTP {status_code}"
    )
    # Embed the components so #/components/schemas/$ref entries resolve locally.
    doc = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$ref": "#/media-schema",
        "media-schema": media_schema,
        "components": openapi_schema["components"],
    }
    validator = Draft202012Validator(doc)
    errors = sorted(validator.iter_errors(payload), key=lambda e: list(e.path))
    assert not errors, "; ".join(f"{list(e.path)}: {e.message}" for e in errors)


# ---------------------------------------------------------------------------
# Spec-level invariants: the boundary is described, not incidental.
# ---------------------------------------------------------------------------


def test_money_routes_exist_in_openapi(openapi_schema: Dict[str, Any]) -> None:
    for _method, path in MONEY_ROUTES:
        assert path in openapi_schema["paths"], f"{path} missing from OpenAPI spec"


def test_money_routes_declare_response_schemas(openapi_schema: Dict[str, Any]) -> None:
    """Every money-path route must publish a 2xx JSON schema — no opaque dicts."""
    expected_2xx = {
        "/api/v1/catalog/categories": 200,
        "/api/v1/catalog/products": 200,
        "/api/v1/catalog/products/{slug}": 200,
        "/api/v1/cart": 200,
        "/api/v1/cart/items": 201,
        "/api/v1/orders": 201,
        "/api/v1/orders/me": 200,
        "/api/v1/payments/capabilities": 200,
        "/api/v1/payments/intent": 200,
    }
    for path, code in expected_2xx.items():
        assert response_schema_for(openapi_schema, path, code) is not None, (
            f"{path} does not declare a JSON schema for HTTP {code}"
        )


def test_handled_error_response_model_matches_error_envelope(
    openapi_schema: Dict[str, Any],
) -> None:
    schema = openapi_schema["components"]["schemas"]["ErrorResponse"]
    assert set(schema.get("properties", {})) >= {"detail"}
    assert schema["properties"]["detail"]["title"] == "Detail"


# ---------------------------------------------------------------------------
# Direction 1 (server -> client): live responses validate against the spec.
# ---------------------------------------------------------------------------


def test_catalog_categories_response_contract(
    test_app: Dict[str, object], openapi_schema: Dict[str, Any]
) -> None:
    client: TestClient = test_app["client"]  # type: ignore[assignment]
    res = client.get("/api/v1/catalog/categories")
    assert res.status_code == 200, res.text
    assert_matches_openapi(
        openapi_schema, "/api/v1/catalog/categories", 200, res.json()
    )


def test_catalog_products_list_response_contract(
    test_app: Dict[str, object], openapi_schema: Dict[str, Any]
) -> None:
    client: TestClient = test_app["client"]  # type: ignore[assignment]
    res = client.get("/api/v1/catalog/products?sort=newest&page=1&limit=10")
    assert res.status_code == 200, res.text
    body = res.json()
    assert_matches_openapi(openapi_schema, "/api/v1/catalog/products", 200, body)
    assert body["meta"]["total_items"] == 1
    assert body["items"][0]["slug"] == "contract-cup"


def test_catalog_product_detail_response_contract(
    test_app: Dict[str, object], openapi_schema: Dict[str, Any]
) -> None:
    client: TestClient = test_app["client"]  # type: ignore[assignment]
    res = client.get("/api/v1/catalog/products/contract-cup")
    assert res.status_code == 200, res.text
    assert_matches_openapi(
        openapi_schema, "/api/v1/catalog/products/{slug}", 200, res.json()
    )


def test_cart_response_contract(
    test_app: Dict[str, object], openapi_schema: Dict[str, Any]
) -> None:
    client: TestClient = test_app["client"]  # type: ignore[assignment]
    session_id = f"contract-{uuid.uuid4()}"
    res = client.get("/api/v1/cart", headers={"X-Session-Id": session_id})
    assert res.status_code == 200, res.text
    assert_matches_openapi(openapi_schema, "/api/v1/cart", 200, res.json())


def test_cart_add_item_response_contract(
    test_app: Dict[str, object], openapi_schema: Dict[str, Any]
) -> None:
    client: TestClient = test_app["client"]  # type: ignore[assignment]
    product_id: str = test_app["product_id"]  # type: ignore[assignment]
    session_id = f"contract-{uuid.uuid4()}"
    res = client.post(
        "/api/v1/cart/items",
        json={"product_id": product_id, "variant_id": None, "quantity": 1},
        headers={"X-Session-Id": session_id},
    )
    assert res.status_code == 201, res.text
    assert_matches_openapi(openapi_schema, "/api/v1/cart/items", 201, res.json())


def test_payments_capabilities_response_contract(
    monkeypatch: pytest.MonkeyPatch,
    test_app: Dict[str, object],
    openapi_schema: Dict[str, Any],
) -> None:
    monkeypatch.setattr(settings, "payments_provider", "mock")
    client: TestClient = test_app["client"]  # type: ignore[assignment]
    res = client.get("/api/v1/payments/capabilities")
    assert res.status_code == 200, res.text
    body = res.json()
    assert_matches_openapi(openapi_schema, "/api/v1/payments/capabilities", 200, body)
    assert body["payments_provider"] == "mock"


def test_orders_me_response_contract(
    test_app: Dict[str, object], openapi_schema: Dict[str, Any]
) -> None:
    client: TestClient = test_app["client"]  # type: ignore[assignment]

    # Log in through the real boundary to obtain a bearer token.
    login = client.post(
        "/api/v1/auth/login",
        json={"identifier": "contract@example.com", "password": "Password123"},
    )
    assert login.status_code == 200, login.text
    access_token = login.json()["tokens"]["access_token"]

    res = client.get(
        "/api/v1/orders/me",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    assert res.status_code == 200, res.text
    assert_matches_openapi(openapi_schema, "/api/v1/orders/me", 200, res.json())


# ---------------------------------------------------------------------------
# Direction 2 (client -> server): invalid input hits documented envelopes.
# ---------------------------------------------------------------------------


def assert_validation_envelope(res: Any) -> None:
    assert res.status_code == 422, (res.status_code, res.text)
    detail = res.json()["detail"]
    assert isinstance(detail, list) and detail, res.text
    for entry in detail:
        assert set(entry) >= {"loc", "msg", "type"}, entry


def assert_error_envelope(res: Any, status_code: int) -> None:
    assert res.status_code == status_code, (res.status_code, res.text)
    body = res.json()
    assert set(body) <= {"detail", "code"}, body
    assert "detail" in body, body


def test_cart_add_item_rejects_missing_fields(test_app: Dict[str, object]) -> None:
    client: TestClient = test_app["client"]  # type: ignore[assignment]
    res = client.post("/api/v1/cart/items", json={})
    assert_validation_envelope(res)


def test_cart_add_item_rejects_wrong_types(test_app: Dict[str, object]) -> None:
    client: TestClient = test_app["client"]  # type: ignore[assignment]
    res = client.post(
        "/api/v1/cart/items",
        json={"product_id": 12345, "variant_id": None, "quantity": "many"},
    )
    assert_validation_envelope(res)


def test_cart_add_item_rejects_non_positive_quantity(
    test_app: Dict[str, object],
) -> None:
    client: TestClient = test_app["client"]  # type: ignore[assignment]
    res = client.post(
        "/api/v1/cart/items",
        json={"product_id": str(uuid.uuid4()), "variant_id": None, "quantity": 0},
    )
    assert_validation_envelope(res)


def test_catalog_list_rejects_bad_pagination(test_app: Dict[str, object]) -> None:
    client: TestClient = test_app["client"]  # type: ignore[assignment]
    res = client.get("/api/v1/catalog/products?page=not-a-number")
    assert_validation_envelope(res)


def test_orders_me_requires_auth(test_app: Dict[str, object]) -> None:
    client: TestClient = test_app["client"]  # type: ignore[assignment]
    res = client.get("/api/v1/orders/me")
    assert_error_envelope(res, 401)


def test_product_detail_unknown_slug_is_404_envelope(
    test_app: Dict[str, object], openapi_schema: Dict[str, Any]
) -> None:
    client: TestClient = test_app["client"]  # type: ignore[assignment]
    res = client.get("/api/v1/catalog/products/does-not-exist")
    assert_error_envelope(res, 404)
    # The 404 response is also part of the published contract.
    assert (
        response_schema_for(openapi_schema, "/api/v1/catalog/products/{slug}", 404)
        is not None
    )


def test_payment_intent_without_cart_is_defined_error(
    test_app: Dict[str, object],
) -> None:
    client: TestClient = test_app["client"]  # type: ignore[assignment]
    res = client.post(
        "/api/v1/payments/intent",
        headers={"X-Session-Id": f"no-cart-{uuid.uuid4()}"},
    )
    assert_error_envelope(res, 400)
    assert res.json()["detail"] == "Cart not found"


def test_order_create_with_empty_cart_is_defined_error(
    test_app: Dict[str, object],
) -> None:
    client: TestClient = test_app["client"]  # type: ignore[assignment]
    login = client.post(
        "/api/v1/auth/login",
        json={"identifier": "contract@example.com", "password": "Password123"},
    )
    access_token = login.json()["tokens"]["access_token"]
    res = client.post(
        "/api/v1/orders",
        json={},
        headers={"Authorization": f"Bearer {access_token}"},
    )
    assert_error_envelope(res, 400)
    assert res.json()["detail"] == "Cart is empty"
