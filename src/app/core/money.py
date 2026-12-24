import json
from decimal import Decimal, InvalidOperation
from typing import Annotated

from fastapi import Request
from pydantic import BeforeValidator, Field


def numeric_inr(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError("Amount must be a JSON number")  # noqa: TRY004 - Pydantic converts ValueError to 422
    return value


INR = Annotated[
    Decimal,
    Field(
        gt=0,
        max_digits=15,
        decimal_places=2,
        allow_inf_nan=False,
        description="INR as a positive JSON number with up to two decimal places.",
    ),
    BeforeValidator(numeric_inr, json_schema_input_type=int | float),
]


def to_paise(amount: Decimal) -> int:
    """Convert an already validated INR value without rounding."""
    return int(amount * 100)


def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON property")
    return fields


class DecimalRequest(Request):
    async def json(self):
        # Parsing through a float first can round away a fraction of a paisa.
        try:
            return json.loads(
                (await self.body()).decode("utf-8"),
                parse_float=Decimal,
                object_pairs_hook=unique_fields,
            )
        except (ValueError, InvalidOperation, RecursionError):
            raise json.JSONDecodeError("Invalid JSON body", "", 0) from None
