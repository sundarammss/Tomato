import hashlib
import hmac
from uuid import uuid4

import pytest
from pydantic import SecretStr, ValidationError

from app.core.errors import DomainError
from app.modules.payments.schemas import PaymentData, PaymentNotification
from app.modules.payments.signature import verify_signature

KEY = SecretStr("local-unit-test")
BODY = b'{"id":"evt_1"}'
NOW = 1700000000
DIGEST = hmac.new(b"local-unit-test", b"1700000000." + BODY, hashlib.sha256).hexdigest()
HEADER = f"t={NOW},v1={DIGEST}"


@pytest.mark.parametrize("delta", [-300, 0, 300])
def test_inclusive_tolerance(delta):
    verify_signature([HEADER], BODY, KEY, now=NOW + delta, tolerance=300)


@pytest.mark.parametrize("delta,tolerance", [(-301, 300), (301, 300), (2, 1), (-1, 0)])
def test_outside_tolerance(delta, tolerance):
    with pytest.raises(DomainError) as exc:
        verify_signature([HEADER], BODY, KEY, now=NOW + delta, tolerance=tolerance)
    assert exc.value.status == 401


@pytest.mark.parametrize(
    "headers",
    [
        [],
        [HEADER, HEADER],
        [HEADER + ",v1=" + DIGEST],
        [HEADER + "\n"],
        [HEADER.replace(",", ", ")],
        [HEADER.replace("t=", "t=0")],
        [f"v1={DIGEST},t={NOW}"],
        [f"t=-{NOW},v1={DIGEST}"],
        [f"t={NOW},v1={'z' * 64}"],
        [HEADER[:-1]],
        [HEADER + "0"],
        [HEADER.replace("v1=", "v2=")],
        [f"t={'1' * 5000},v1={DIGEST}"],
    ],
)
def test_malformed_header(headers):
    with pytest.raises(DomainError) as exc:
        verify_signature(headers, BODY, KEY, now=NOW, tolerance=300)
    assert exc.value.code == "INVALID_SIGNATURE"


@pytest.mark.parametrize("value", ["", " ", "a b", "e" * 256, 123, None])
def test_invalid_event_id(value):
    with pytest.raises(ValidationError):
        PaymentNotification(
            id=value, type="payment.succeeded", data={"amount": 1, "order_id": uuid4()}
        )


@pytest.mark.parametrize(
    "amount", [True, 0, -1, 0.001, "250", float("nan"), float("inf")]
)
def test_invalid_payment_amount(amount):
    with pytest.raises(ValidationError):
        PaymentData(order_id=uuid4(), amount=amount)


def test_untrusted_key_is_rejected():
    with pytest.raises(DomainError) as exc:
        verify_signature([HEADER], BODY, SecretStr("other"), now=NOW, tolerance=300)
    assert exc.value.status == 401
