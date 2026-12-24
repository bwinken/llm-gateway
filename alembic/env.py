from logging.config import fileConfig

from sqlalchemy import engine_from_config, pool

from alembic import context

from app.core.config import DATABASE_URL
from app.models.schema import SQLModel  # noqa: F401 — registers all models

config = context.config

# Override sqlalchemy.url from environment / app config
config.set_main_option("sqlalchemy.url", DATABASE_URL)

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = SQLModel.metadata

# Columns the code no longer knows and the database still has: the release
# before names them in its queries while the instances are restarted one after
# the other, so they are dropped one release later (docs/tech-debt.md). Until
# then `alembic check` and --autogenerate must not take them for drift.
RETIRED_COLUMNS = {
    ("users", "password_hash"),
    ("users", "azure_daily_limit_usd"),
    ("users", "bedrock_daily_limit_usd"),
    ("users", "acts_for_users"),
    ("client_rule_settings", "auto_email"),
    ("client_rule_settings", "email_repeat_days"),
}


def include_object(obj, name, type_, reflected, compare_to) -> bool:
    return not (type_ == "column" and reflected and compare_to is None and (obj.table.name, name) in RETIRED_COLUMNS)


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        include_object=include_object,
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection, target_metadata=target_metadata, include_object=include_object,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
