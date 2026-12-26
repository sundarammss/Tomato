from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID, uuid4

import jwt
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import SecretStr

from app.core.rate_limit import enforce_limit
from app.modules.actors.models import Actor, Role

ALGORITHM = "HS256"
TOKEN_LIFETIME = timedelta(hours=1)
bearer = HTTPBearer(auto_error=False)


def issue_token(actor: Actor, key: SecretStr) -> str:
    now = datetime.now(UTC)
    return jwt.encode(
        {
            "sub": str(actor.id),
            "role": actor.role.value,
            "iat": now,
            "exp": now + TOKEN_LIFETIME,
            "jti": str(uuid4()),
        },
        key.get_secret_value(),
        algorithm=ALGORITHM,
    )


def decode_token(token: str, key: SecretStr) -> tuple[UUID, Role]:
    try:
        claims = jwt.decode(
            token,
            key.get_secret_value(),
            algorithms=[ALGORITHM],
            options={"require": ["sub", "role", "exp"]},
        )
        subject = UUID(claims["sub"])
        if str(subject) != claims["sub"] or type(claims["exp"]) is not int:
            raise ValueError("Invalid claim format")
        return subject, Role(claims["role"])
    except (jwt.InvalidTokenError, ValueError, TypeError, OverflowError):
        raise jwt.InvalidTokenError("Invalid credentials") from None


def unauthorized() -> HTTPException:
    return HTTPException(status_code=401, headers={"WWW-Authenticate": "Bearer"})


async def signed_identity(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> tuple[UUID, Role]:
    if credentials is None or len(request.headers.getlist("authorization")) != 1:
        await enforce_limit(request)
        raise unauthorized()
    state = request.app.state
    try:
        identity = decode_token(credentials.credentials, state.settings.jwt_secret)
    except jwt.InvalidTokenError:
        await enforce_limit(request)
        raise unauthorized() from None
    await enforce_limit(request, identity[0])
    return identity


Identity = Annotated[tuple[UUID, Role], Depends(signed_identity)]


def verified_actor(actor: Actor | None, role: Role) -> Actor:
    if actor is None or actor.role != role:
        raise unauthorized()
    return actor


async def current_actor(request: Request, identity: Identity) -> Actor:
    subject, role = identity
    async with request.app.state.sessions() as session:
        actor = await session.get(Actor, subject)
    return verified_actor(actor, role)


def require_roles(*allowed: Role):
    async def authorize(actor: Annotated[Actor, Depends(current_actor)]) -> Actor:
        if actor.role not in allowed:
            raise HTTPException(status_code=403)
        return actor

    return authorize


def require_self(actor: Actor, actor_id: UUID) -> None:
    if actor.id != actor_id:
        raise HTTPException(status_code=403)
