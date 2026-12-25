from app.core.config import Settings
from app.infrastructure.enqueue import enqueue
from app.workers import create_queue

__all__ = ["app", "enqueue"]

# Procrastinate CLI entry point. Opening the pool is the CLI's responsibility.
app = create_queue(Settings())
