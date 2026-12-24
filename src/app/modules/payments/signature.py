import hmac
import re

from pydantic import SecretStr

from app.core.errors import DomainError

SIGNATURE = re.compile(r"t=(0|[1-9][0-9]{0,18}),v1=([0-9a-fA-F]{64})")


def verify_signature(
    headers: list[str],
    body: bytes,
    secret: SecretStr | None,
    *,
    now: int,
    tolerance: int,
) -> None:
    if not secret or not secret.get_secret_value().strip():
        raise DomainError(
            503, "PAYMENT_UNAVAILABLE", "Webhook signing is not configured."
        )

    match = SIGNATURE.fullmatch(headers[0]) if len(headers) == 1 else None
    if match and abs(now - int(match[1])) <= tolerance:
        message = match[1].encode("ascii") + b"." + body
        expected = hmac.digest(secret.get_secret_value().encode(), message, "sha256")
        if hmac.compare_digest(expected, bytes.fromhex(match[2])):
            return
    raise DomainError(401, "INVALID_SIGNATURE", "Invalid or expired signature.")
