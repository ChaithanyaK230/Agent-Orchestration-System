from alembic import context
from sqlalchemy import create_engine

from app.core.config import get_settings


def run_migrations() -> None:
    # Tests pass their own URL; everything else uses the application settings.
    url = context.config.attributes.get("database_url") or get_settings().database_url
    engine = create_engine(url)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=None)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    raise SystemExit("Offline mode is not supported. Run against a database.")
run_migrations()
