"""Alembic migration environment (async / asyncpg) — #19.

The URL and target metadata come from the application itself so migrations can
never drift from the models or the runtime connection settings. All model
modules are imported for their side effect of registering tables on
``SQLModel.metadata`` (the same import list as ``app.main``).
"""

import asyncio
from logging.config import fileConfig

from sqlalchemy.ext.asyncio import async_engine_from_config
from sqlalchemy.pool import NullPool
from sqlmodel import SQLModel

from alembic import context
from app.config import settings
from app.database import make_async_url
from app.models import (  # noqa: F401
    assessment,
    audit,
    audit_settings,
    auth_token,
    communication,
    email_settings,
    exercise,
    general_settings,
    improvement,
    inject,
    inject_comment,
    launch_snapshot,
    llm_settings,
    oidc_settings,
    preparation,
    proxy_settings,
    rate_limit,
    report_summary,
    response,
    scenario,
    suggested_inject,
    user,
)

config = context.config
# Settings are the source of truth, but an explicitly configured URL wins — that is how
# a caller migrates a database other than the app's own (the migration tests point this
# at a throwaway one; ``settings`` is bound at import and cannot be redirected).
if not config.get_main_option("sqlalchemy.url", None):
    config.set_main_option("sqlalchemy.url", make_async_url(settings.database_url))

if config.config_file_name is not None:
    # run_migrations() runs Alembic in-process during the app lifespan, so the
    # default disable_existing_loggers=True would silently disable uvicorn's
    # loggers — swallowing the "Application startup failed" traceback and making
    # a startup crash look like a hang.
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = SQLModel.metadata


def include_name(name, type_, parent_names) -> bool:
    """Keep procrastinate's own tables out of autogenerate and ``alembic check``.

    The task queue's schema is owned by the library and installed verbatim by its own
    revision (#213), so it is deliberately absent from ``SQLModel.metadata``. Without
    this filter every autogenerate would propose dropping it, and the ``alembic check``
    that gates CI would fail on a database that is in fact correct.
    """
    if type_ == "table" and name is not None:
        return not name.startswith("procrastinate_")
    return True


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        include_name=include_name,
    )
    with context.begin_transaction():
        context.run_migrations()


# Any 64-bit constant works; this one is arbitrary and only has to stay stable, since
# two processes agree on a lock by using the same number.
_MIGRATION_LOCK_ID = 8_213_100_213


def _do_run_migrations(connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        include_name=include_name,
    )
    with context.begin_transaction():
        # Serialise migrations across replicas (#213). Every replica migrates on startup,
        # so a rollout would otherwise run several `alembic upgrade head` concurrently
        # against one database — two processes creating the same table is a crash loop,
        # not a race you can retry past. Whoever loses the lock waits, then finds the
        # schema already at head and applies nothing.
        #
        # Taken *inside* Alembic's transaction, and an xact lock rather than a session
        # one, for two reasons: it is released automatically however the migration ends,
        # and issuing any statement before this block would autobegin a second
        # transaction that Alembic never commits — silently discarding every migration.
        connection.exec_driver_sql(f"SELECT pg_advisory_xact_lock({_MIGRATION_LOCK_ID})")
        # Only bound lock acquisition after the replicas have serialised. Keep
        # operator limits and allow long-running work once its locks are held.
        if connection.exec_driver_sql("SHOW lock_timeout").scalar_one() == "0":
            connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
        context.run_migrations()


async def run_migrations_online() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(_do_run_migrations)
    await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
