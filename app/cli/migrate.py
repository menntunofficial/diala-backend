"""Run database migrations (one-off ECS Fargate task per deploy).

    python -m app.cli.migrate                 # upgrade head
    python -m app.cli.migrate downgrade -1    # roll back one revision
    python -m app.cli.migrate current|history

A PostgreSQL advisory lock guarantees only one migrator runs at a time even if
two deploys overlap.
"""
from __future__ import annotations

import os
import sys

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

from app.config import get_settings
from app.logging_config import configure_logging

LOCK_ID = 87_421_001


def alembic_config() -> Config:
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    cfg = Config(os.path.join(root, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(root, "migrations"))
    return cfg


def run(argv: list[str]) -> int:
    configure_logging()
    action = argv[0] if argv else "upgrade"
    target = argv[1] if len(argv) > 1 else ("head" if action == "upgrade" else "-1")
    engine = create_engine(get_settings().sync_database_url)
    cfg = alembic_config()
    with engine.connect() as conn:
        conn.execute(text("SELECT pg_advisory_lock(:id)"), {"id": LOCK_ID})
        try:
            if action == "upgrade":
                command.upgrade(cfg, target)
            elif action == "downgrade":
                command.downgrade(cfg, target)
            elif action == "current":
                command.current(cfg, verbose=True)
            elif action == "history":
                command.history(cfg)
            else:
                print(f"unknown action {action}", file=sys.stderr)
                return 2
        finally:
            conn.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": LOCK_ID})
    print(f"migrate {action} {target}: ok")
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
