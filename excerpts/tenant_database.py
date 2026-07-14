"""
Tenant Database Manager - Manages database connections for multi-tenant architecture.
Provides connection pooling and session management for tenant-specific schemas.
"""

import ssl
from typing import AsyncGenerator
from contextlib import asynccontextmanager
from urllib.parse import quote_plus

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    create_async_engine,
    async_sessionmaker,
    AsyncEngine,
)
from sqlalchemy.pool import NullPool

from app.config import get_settings
from app.core.encryption import decrypt_password
from app.models.business import Business

settings = get_settings()


def get_ssl_context():
    """Create SSL context for remote database connections."""
    if settings.DB_SSL_MODE:
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE
        return ssl_ctx
    return None


class TenantDatabaseManager:
    """
    Manages database connections for tenant schemas.

    Maintains a cache of connection engines for each tenant to avoid
    creating new connections on every request.
    """

    def __init__(self):
        self._engines: dict[int, AsyncEngine] = {}
        self._session_factories: dict[int, async_sessionmaker] = {}

    def _build_connection_url(self, business: Business) -> str:
        """Build the database connection URL for a tenant."""
        if not business.db_schema_name or not business.db_user:
            raise ValueError(
                f"Business {business.id} does not have database credentials configured"
            )

        # Decrypt the password and URL-encode it (handles special chars like @, #, etc.)
        password = ""
        if business.db_password_encrypted:
            password = quote_plus(decrypt_password(business.db_password_encrypted))

        host = business.db_host or settings.DB_ADMIN_HOST
        port = business.db_port or settings.DB_ADMIN_PORT

        return (
            f"mysql+aiomysql://{business.db_user}:{password}"
            f"@{host}:{port}/{business.db_schema_name}"
        )

    def get_engine(self, business: Business) -> AsyncEngine:
        """
        Get or create an async engine for a tenant.

        Uses connection pooling for efficiency.
        """
        if business.id not in self._engines:
            connection_url = self._build_connection_url(business)

            # Build connect_args for SSL if needed
            connect_args = {}
            ssl_ctx = get_ssl_context()
            if ssl_ctx:
                connect_args["ssl"] = ssl_ctx

            engine = create_async_engine(
                connection_url,
                echo=settings.DATABASE_ECHO,
                pool_pre_ping=True,
                pool_size=3,
                max_overflow=5,
                pool_recycle=1800,
                connect_args=connect_args,
            )
            self._engines[business.id] = engine

        return self._engines[business.id]

    def get_session_factory(self, business: Business) -> async_sessionmaker:
        """Get or create a session factory for a tenant."""
        if business.id not in self._session_factories:
            engine = self.get_engine(business)
            self._session_factories[business.id] = async_sessionmaker(
                engine, class_=AsyncSession, expire_on_commit=False
            )

        return self._session_factories[business.id]

    @asynccontextmanager
    async def get_tenant_session(
        self, business: Business
    ) -> AsyncGenerator[AsyncSession, None]:
        """
        Get an async session for a specific tenant.

        Usage:
            async with tenant_db.get_tenant_session(business) as session:
                # Use session for tenant-specific operations
                result = await session.execute(...)
        """
        session_factory = self.get_session_factory(business)

        async with session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    async def close_tenant_connection(self, business_id: int) -> None:
        """Close and remove a tenant's connection pool."""
        if business_id in self._engines:
            engine = self._engines.pop(business_id)
            await engine.dispose()

        if business_id in self._session_factories:
            del self._session_factories[business_id]

    async def close_all_connections(self) -> None:
        """Close all tenant connections. Call on application shutdown."""
        for engine in self._engines.values():
            await engine.dispose()
        self._engines.clear()
        self._session_factories.clear()


# Global instance for dependency injection
tenant_db_manager = TenantDatabaseManager()


async def get_tenant_db(business: Business) -> AsyncGenerator[AsyncSession, None]:
    """
    FastAPI dependency for getting a tenant database session.

    Usage in routes:
        @router.get("/tenant-data")
        async def get_data(
            business: Business = Depends(get_current_business),
            tenant_session: AsyncSession = Depends(get_tenant_db)
        ):
            # Use tenant_session for tenant-specific queries
            ...
    """
    async with tenant_db_manager.get_tenant_session(business) as session:
        yield session


def create_tenant_engine_url(
    schema_name: str,
    db_user: str,
    db_password: str,
    db_host: str | None = None,
    db_port: int | None = None,
) -> str:
    """
    Create a database URL for a tenant.

    Useful for one-off connections or testing.
    """
    host = db_host or settings.DB_ADMIN_HOST
    port = db_port or settings.DB_ADMIN_PORT

    return f"mysql+aiomysql://{db_user}:{db_password}@{host}:{port}/{schema_name}"


async def get_tenant_session_from_credentials(
    schema_name: str,
    db_user: str,
    db_password: str,
    db_host: str | None = None,
    db_port: int | None = None,
) -> AsyncGenerator[AsyncSession, None]:
    """
    Get a one-off session using raw credentials.

    Useful for initial setup or migration scripts.
    Does not use connection pooling.
    """
    url = create_tenant_engine_url(
        schema_name, db_user, db_password, db_host, db_port
    )

    # Build connect_args for SSL if needed
    connect_args = {}
    ssl_ctx = get_ssl_context()
    if ssl_ctx:
        connect_args["ssl"] = ssl_ctx

    engine = create_async_engine(url, poolclass=NullPool, connect_args=connect_args)
    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )

    async with session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await engine.dispose()
