"""Hypothesis property/fuzz suite for the payment request & webhook parsers.

Named invariants (each test states the invariant it pins):

- INV-STRIPE-SIG    : arbitrary payloads + arbitrary signature headers against the
                      real Stripe verifier -> only 400 (never 5xx, never accepted).
- INV-STRIPE-EVENT  : arbitrary event JSON with a VALID HMAC signature -> only
                      200/400; 200 responses are ``{"received": true}``; replaying
                      the same event id stays 200 (idempotent) and never crashes.
- INV-PAYPAL-BODY   : arbitrary raw bodies with signature verification forced to
                      the verified branch -> only 200/400 with the documented
                      detail strings, never 5xx.
- INV-NETOPIA-ACK   : arbitrary payload bytes that pass signature verification
                      (service edge stubbed) -> always HTTP 200 with a Netopia ACK
                      object {errorType in {0,1,2}, errorCode str, errorMessage str},
                      never 5xx.
- INV-NETOPIA-CRYPTO: with a real RSA keypair, a correctly signed token is
                      accepted iff its ``sub`` equals the SHA-512 digest of the
                      payload; any single-character mutation of the token is
                      rejected with HTTP 400.
- INV-CART-REQUEST  : arbitrary JSON bodies to POST /api/v1/cart/items -> only
                      201/422 (422 carries the FastAPI validation envelope),
                      never 5xx.

Profiles (CI budget vs deep exploration):
- default (CI):    max_examples=50, derandomized -> fast and stable in PR CI.
- deep (local):    HYPOTHESIS_PROFILE=deep pytest backend/tests/test_webhook_fuzz.py
                   runs max_examples=10000 (the documented deep-run receipt).
"""

import asyncio
import base64
import hashlib
import hmac
import json
import os
import time
import uuid
from typing import Any, Dict

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given
from hypothesis import settings as hs
from hypothesis import strategies as st
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.db.base import Base
from app.db.session import get_session
from app.main import app
from app.models.webhook import StripeWebhookEvent
from app.services import email as email_service

hs.register_profile("default", max_examples=50, derandomize=True, deadline=None)
hs.register_profile("deep", max_examples=10000, derandomize=True, deadline=None)
hs.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "default"))

STRIPE_SECRET = "whsec_fuzz_secret"

# Arbitrary JSON values (the parser must cope with anything JSON-encodable).
json_values = st.recursive(
    st.none()
    | st.booleans()
    | st.integers(min_value=-(2**53), max_value=2**53)
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=64),
    lambda children: (
        st.lists(children, max_size=4)
        | st.dictionaries(st.text(max_size=16), children, max_size=4)
    ),
    max_leaves=12,
)

# Text that is usually NOT valid JSON.
raw_text = st.text(max_size=128)

# Header values must be wire-legal ASCII (httpx/starlette reject others client-side).
ascii_text = st.text(
    alphabet=st.characters(min_codepoint=32, max_codepoint=126), max_size=128
)


@pytest.fixture
def fuzz_app() -> Dict[str, object]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    SessionLocal = async_sessionmaker(engine, expire_on_commit=False)

    async def init_models() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    asyncio.run(init_models())

    async def override_get_session():
        async with SessionLocal() as session:
            yield session

    app.dependency_overrides[get_session] = override_get_session
    client = TestClient(app)
    yield {"client": client, "session_factory": SessionLocal}
    client.close()
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _silence_email_senders(monkeypatch: pytest.MonkeyPatch) -> None:
    """Outbound email is not part of the fuzzed surface; keep it inert."""

    async def _ok(*args: Any, **kwargs: Any) -> bool:
        return True

    for name in (
        "send_order_confirmation",
        "send_new_order_notification",
        "send_stripe_dispute_notification",
    ):
        monkeypatch.setattr(email_service, name, _ok)


def stripe_signature(secret: str, payload: bytes, timestamp: int | None = None) -> str:
    ts = int(time.time()) if timestamp is None else timestamp
    signed = f"{ts}.".encode() + payload
    v1 = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return f"t={ts},v1={v1}"


# ---------------------------------------------------------------------------
# INV-STRIPE-SIG: the real Stripe verifier rejects arbitrary junk predictably.
# ---------------------------------------------------------------------------


@hs(suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    payload=st.binary(max_size=256),
    signature=st.one_of(st.none(), ascii_text),
)
def test_inv_stripe_sig_arbitrary_input_never_5xx(
    monkeypatch: pytest.MonkeyPatch,
    fuzz_app: Dict[str, object],
    payload: bytes,
    signature: str | None,
) -> None:
    monkeypatch.setattr(settings, "stripe_webhook_secret", STRIPE_SECRET)
    client: TestClient = fuzz_app["client"]  # type: ignore[assignment]
    headers = {"Stripe-Signature": signature} if signature is not None else {}
    res = client.post("/api/v1/payments/webhook", content=payload, headers=headers)
    assert res.status_code == 400, (res.status_code, payload, signature, res.text)
    assert res.json()["detail"] == "Invalid payload"


# ---------------------------------------------------------------------------
# INV-STRIPE-EVENT: validly signed arbitrary events parse or are rejected —
# never crash; 200s are idempotent on replay.
# ---------------------------------------------------------------------------


@hs(suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(event=json_values)
def test_inv_stripe_event_valid_signature_defined_outcome(
    monkeypatch: pytest.MonkeyPatch,
    fuzz_app: Dict[str, object],
    event: Any,
) -> None:
    monkeypatch.setattr(settings, "stripe_webhook_secret", STRIPE_SECRET)
    client: TestClient = fuzz_app["client"]  # type: ignore[assignment]

    if not isinstance(event, dict):
        event = {"fuzz_wrapper": event}
    event = dict(event)
    event.setdefault("id", f"evt_fuzz_{uuid.uuid4().hex}")
    payload = json.dumps(event).encode()
    headers = {"Stripe-Signature": stripe_signature(STRIPE_SECRET, payload)}

    res = client.post("/api/v1/payments/webhook", content=payload, headers=headers)
    assert res.status_code in (200, 400), (res.status_code, res.text)
    if res.status_code == 200:
        body = res.json()
        assert body["received"] is True
        # Replay with the same event id must stay 200 and not duplicate records.
        replay = client.post(
            "/api/v1/payments/webhook", content=payload, headers=headers
        )
        assert replay.status_code == 200, replay.text

        session_factory = fuzz_app["session_factory"]

        async def count_rows() -> int:
            async with session_factory() as session:  # type: ignore[operator]
                rows = (
                    (await session.execute(select(StripeWebhookEvent))).scalars().all()
                )
                return len([r for r in rows if r.stripe_event_id == event["id"]])

        assert asyncio.run(count_rows()) == 1


# ---------------------------------------------------------------------------
# INV-PAYPAL-BODY: arbitrary bodies on the verified branch stay defined.
# ---------------------------------------------------------------------------


@hs(suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(body=raw_text)
def test_inv_paypal_arbitrary_body_never_5xx(
    monkeypatch: pytest.MonkeyPatch,
    fuzz_app: Dict[str, object],
    body: str,
) -> None:
    client: TestClient = fuzz_app["client"]  # type: ignore[assignment]

    async def _verified(**kwargs: Any) -> bool:
        return True

    monkeypatch.setattr(
        "app.api.v1.payments.paypal_service.verify_webhook_signature", _verified
    )
    res = client.post(
        "/api/v1/payments/paypal/webhook",
        content=body.encode("utf-8", errors="ignore"),
        headers={"Content-Type": "application/json"},
    )
    assert res.status_code in (200, 400), (res.status_code, res.text)
    detail = res.json()["detail"]
    assert detail in (
        "Invalid payload",
        "Missing PayPal event id",
    ), detail


# ---------------------------------------------------------------------------
# INV-NETOPIA-ACK: fully arbitrary bytes past the signature edge always ACK.
# ---------------------------------------------------------------------------


@hs(suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(payload=st.binary(max_size=512))
def test_inv_netopia_arbitrary_payload_always_ack(
    monkeypatch: pytest.MonkeyPatch,
    fuzz_app: Dict[str, object],
    payload: bytes,
) -> None:
    client: TestClient = fuzz_app["client"]  # type: ignore[assignment]
    monkeypatch.setattr(settings, "netopia_enabled", True)

    def _verified(**kwargs: Any) -> Dict[str, Any]:
        return {"sub": "verified"}

    monkeypatch.setattr("app.api.v1.payments.netopia_service.verify_ipn", _verified)
    res = client.post(
        "/api/v1/payments/netopia/webhook",
        content=payload,
        headers={"Verification-token": "fuzz-token"},
    )
    assert res.status_code == 200, (res.status_code, payload, res.text)
    ack = res.json()
    assert set(ack) == {"errorType", "errorCode", "errorMessage"}, ack
    assert ack["errorType"] in (0, 1, 2), ack
    assert isinstance(ack["errorCode"], str) and isinstance(ack["errorMessage"], str)


# ---------------------------------------------------------------------------
# INV-NETOPIA-CRYPTO: real RSA verify_ipn accepts exactly the honest digest.
# ---------------------------------------------------------------------------


def _generate_keypair() -> tuple[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    pub_pem = (
        key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    return priv_pem, pub_pem


@pytest.fixture(scope="module")
def netopia_keys() -> tuple[str, str]:
    return _generate_keypair()


@hs(suppress_health_check=[HealthCheck.function_scoped_fixture], max_examples=25)
@given(
    payload=st.binary(max_size=256), mutate=st.booleans(), tamper_digest=st.booleans()
)
def test_inv_netopia_crypto_digest_binding(
    monkeypatch: pytest.MonkeyPatch,
    netopia_keys: tuple[str, str],
    payload: bytes,
    mutate: bool,
    tamper_digest: bool,
) -> None:
    from fastapi import HTTPException

    from app.services import netopia as netopia_service

    priv_pem, pub_pem = netopia_keys
    monkeypatch.setattr(settings, "netopia_enabled", True)
    monkeypatch.setattr(settings, "netopia_pos_signature", "FUZZ-POS")
    monkeypatch.setattr(settings, "netopia_public_key_pem", pub_pem)
    monkeypatch.setattr(settings, "netopia_public_key_path", "")

    digest = base64.b64encode(hashlib.sha512(payload).digest()).decode()
    if tamper_digest:
        digest = "A" + digest[1:] if digest[0] != "A" else "B" + digest[1:]

    now = int(time.time())
    token = jwt.encode(
        {
            "sub": digest,
            "aud": "FUZZ-POS",
            "iss": "NETOPIA Payments",
            "iat": now,
        },
        priv_pem,
        algorithm="RS512",
    )
    token = token.decode() if isinstance(token, bytes) else token
    if mutate:
        idx = len(token) // 2
        char = token[idx]
        replacement = "A" if char != "A" else "B"
        token = token[:idx] + replacement + token[idx + 1 :]

    try:
        netopia_service.verify_ipn(verification_token=token, payload=payload)
        accepted = True
    except HTTPException as exc:
        accepted = False
        assert exc.status_code == 400, exc.detail

    # Accepted iff token untouched AND digest honest.
    assert accepted == (not mutate and not tamper_digest)


# ---------------------------------------------------------------------------
# INV-CART-REQUEST: the cart request parser never 5xx on arbitrary JSON.
# ---------------------------------------------------------------------------


@hs(suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(body=json_values)
def test_inv_cart_items_arbitrary_body_never_5xx(
    fuzz_app: Dict[str, object], body: Any
) -> None:
    client: TestClient = fuzz_app["client"]  # type: ignore[assignment]
    res = client.post(
        "/api/v1/cart/items",
        json=body,
        headers={"X-Session-Id": f"fuzz-{uuid.uuid4()}"},
    )
    assert res.status_code in (201, 422), (res.status_code, res.text)
    if res.status_code == 422:
        detail = res.json()["detail"]
        assert isinstance(detail, list) and detail, res.text
