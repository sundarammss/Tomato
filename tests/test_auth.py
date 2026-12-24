from time import time
from uuid import uuid4

import jwt
import pytest
from pydantic import SecretStr

from app.modules.actors.auth import decode_token, issue_token
from app.modules.actors.models import Actor, Role

KEY = SecretStr("k" * 64)


@pytest.mark.parametrize("role", list(Role))
def test_tokens_have_distinct_ids_and_expire(role):
    actor = Actor(id=uuid4(), role=role)
    token = issue_token(actor, KEY)
    assert issue_token(actor, KEY) != token
    assert decode_token(token, KEY) == (actor.id, role)
    claims = jwt.decode(token, KEY.get_secret_value(), algorithms=["HS256"])
    assert claims["exp"] - claims["iat"] == 3600


@pytest.mark.parametrize(
    "change",
    [
        {"role": "operator"},
        {"role": ["admin"]},
        {"sub": ""},
        {"sub": 123},
        {"exp": int(time()) - 10},
        {"exp": "9999999999"},
        {"exp": []},
        "exp",
        "role",
        "sub",
    ],
)
def test_reject_invalid_or_missing_claims(change):
    claims = {"role": "customer", "sub": str(uuid4()), "exp": int(time()) + 600}
    if isinstance(change, str):
        del claims[change]
    else:
        claims.update(change)
    token = jwt.encode(claims, KEY.get_secret_value(), algorithm="HS256")
    with pytest.raises(jwt.InvalidTokenError):
        decode_token(token, KEY)


def test_reject_unapproved_algorithm_and_wrong_key():
    claims = {"role": "admin", "sub": str(uuid4()), "exp": int(time()) + 600}
    for algorithm, key in [("HS512", KEY.get_secret_value()), ("HS256", "z" * 64)]:
        with pytest.raises(jwt.InvalidTokenError):
            decode_token(jwt.encode(claims, key, algorithm=algorithm), KEY)
