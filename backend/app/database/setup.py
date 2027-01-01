"""Create or update every table. Safe to run again:  python -m app.database.setup"""

from pathlib import Path

from alembic import command
from alembic.config import Config

from app.orchestration.checkpoints import open_saver

BACKEND = Path(__file__).resolve().parents[2]


def prepare_database(database_url: str | None = None) -> None:
    config = Config(BACKEND / "alembic.ini")
    config.attributes["database_url"] = database_url
    command.upgrade(config, "head")
    with open_saver(database_url=database_url) as saver:
        saver.setup()  # LangGraph's own checkpoint tables


if __name__ == "__main__":
    prepare_database()
    print("Database is ready.")
