"""Excerpt from the core API's migration manager (migrations/manager.py).

Applies pending migrations across every tenant schema. A migration is recorded
as applied only when it succeeded on ALL schemas — a partial success stays
unrecorded so the next deploy retries it everywhere (migrations are
idempotent). Recording on failure would silently mark a broken migration
"done" and skip it forever.

Trimmed for reading: the surrounding MigrationManager class is omitted, so
this file is not runnable standalone.
"""

    async def migrate_tenants(
        self,
        target_version: str | None = None,
        applied_by: str | None = None,
        specific_schema: str | None = None,
    ) -> dict[str, list[Migration]]:
        """
        Apply pending migrations to all tenant schemas.

        Args:
            target_version: Apply up to this version (inclusive)
            applied_by: Username/identifier for audit
            specific_schema: Only migrate this specific schema

        Returns:
            Dict mapping schema names to list of applied migrations
        """
        pending = await self.get_pending_migrations(MigrationType.TENANT)

        if target_version:
            pending = [m for m in pending if m.version <= target_version]

        if not pending:
            logger.info("No pending tenant migrations")
            return {}

        # Get tenant schemas
        if specific_schema:
            schemas = [specific_schema]
        else:
            schemas = await self._get_tenant_schemas()

        if not schemas:
            logger.warning("No tenant schemas found")
            return {}

        results: dict[str, list[Migration]] = {}

        # Track migrations in main database
        main_conn = await self._get_connection()

        try:
            for schema in schemas:
                logger.info(f"Migrating schema: {schema}")
                results[schema] = []

                try:
                    tenant_conn = await self._get_connection(schema)
                    try:
                        for migration in pending:
                            await self._apply_migration(
                                tenant_conn, migration, schema, applied_by
                            )
                            await tenant_conn.commit()
                            results[schema].append(migration)
                            logger.info(f"  Applied: {migration.full_name}")

                    finally:
                        tenant_conn.close()

                except Exception as e:
                    logger.error(f"Failed to migrate {schema}: {e}")
                    results[schema] = []

            # Record only migrations that succeeded on EVERY schema. The
            # tracking table keys on (version, migration_type) with no per-schema
            # column, so a recorded migration is skipped for all schemas on the
            # next run. If any schema failed, leave the migration unrecorded so
            # the next deploy retries it everywhere (migrations are idempotent,
            # so re-applying an already-migrated schema is a no-op). Recording on
            # failure would silently mark a broken migration "done" and skip it
            # forever.
            for migration in pending:
                if schemas and all(migration in results[schema] for schema in schemas):
                    await self._record_migration(main_conn, migration, applied_by)
            await main_conn.commit()

        finally:
            main_conn.close()

        return results
