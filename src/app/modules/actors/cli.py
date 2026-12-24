"""Trusted local credential provisioning. Write JSON to stdout only after commit."""

import argparse
import asyncio
import sys
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import APISettings
from app.infrastructure.database import create_engine
from app.modules.actors.models import Actor, Role
from app.modules.actors.schemas import EvaluationRequest
from app.modules.actors.service import create_evaluation_actors, credential


async def provision(args: argparse.Namespace) -> str:
    settings = APISettings()
    engine = create_engine(settings)
    try:
        async with async_sessionmaker(engine).begin() as session:
            if args.command == "create-test-actors":
                result = await create_evaluation_actors(
                    session, args.batch, settings.jwt_secret
                )
            else:
                if args.command == "create-admin":
                    actor = Actor(id=uuid4(), role=Role.ADMIN)
                    session.add(actor)
                else:
                    actor = await session.get(Actor, args.actor_id)
                    if actor is None:
                        raise SystemExit("Actor not found.")
                result = credential(actor, settings.jwt_secret)
        return result.model_dump_json()
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("create-admin")
    commands.add_parser(
        "create-test-actors", help="Read the evaluation JSON from stdin"
    )
    commands.add_parser("issue-token").add_argument("actor_id", type=UUID)
    args = parser.parse_args()
    if args.command == "create-test-actors":
        try:
            args.batch = EvaluationRequest.model_validate_json(sys.stdin.read())
        except ValidationError:
            parser.error("Expected a valid evaluation request on stdin.")
    try:
        print(asyncio.run(provision(args)))
    except SQLAlchemyError:
        raise SystemExit(
            "Provisioning failed. Check database availability and migrations."
        ) from None


if __name__ == "__main__":
    main()
