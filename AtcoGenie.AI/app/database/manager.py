"""
AtcoGenie AI Engine â€” Database Connection Manager

Manages lifecycle of parallel connection pools for:
1. Pharma CRM (MS SQL via aioodbc)
2. Third-Party (MS SQL via aioodbc)
3. SAP HANA (sync connections wrapped in threads)
"""

import asyncio
from typing import Dict, Any, Optional
import aioodbc
import pyodbc
from app.config import Settings
from app.database.resolver import (
    IDataSourceResolver,
    ConfigDataSourceResolver,
    ResolvedSource,
)
from app.database.resilience import DatabaseResilienceController
from app.logging_config import get_logger
logger = get_logger(__name__)

class DatabaseManager:
    def __init__(self, settings: Settings, resolver: IDataSourceResolver | None = None):
        self.settings = settings
        self.resolver = resolver or ConfigDataSourceResolver(settings)
        self.resilience = DatabaseResilienceController(settings)
        self._pools: Dict[str, Any] = {}
        self._is_initialized = False

    async def initialize(self):
        """Initialize all configured database pools in parallel."""
        if self._is_initialized:
            return

        logger.info("db_manager_initializing")
        
        tasks = []
        
        # Initialize unique physical pools from resolver strategy.
        for source in self.resolver.list_physical_sources():
            tasks.append(
                self._init_odbc_pool(
                    source.physical_name,
                    source.dsn,
                    source.min_pool_size,
                    source.max_pool_size,
                )
            )
        
        # Run all initializations
        results = await asyncio.gather(*tasks, return_exceptions=True)
        
        for res in results:
            if isinstance(res, Exception):
                logger.error("db_pool_init_failed", error=str(res))

        self._is_initialized = True
        logger.info("db_manager_initialized", active_pools=list(self._pools.keys()))

    async def _init_odbc_pool(self, name: str, dsn: str, min_size: int, max_size: int):
        """Initialize an aioodbc connection pool."""
        try:
            logger.info("init_odbc_pool_start", name=name)
            # aioodbc creates a pool of connections
            pool = await aioodbc.create_pool(
                dsn=dsn,
                minsize=min_size,
                maxsize=max_size,
                autocommit=True
            )
            self._pools[name] = pool
            logger.info("init_odbc_pool_success", name=name)
        except Exception as e:
            logger.error("init_odbc_pool_error", name=name, error=str(e))
            raise

    def get_pool(self, name: str):
        """Get a specific connection pool by name."""
        resolved = self.resolver.resolve(name)
        if not resolved:
            return None
        return self._pools.get(resolved.physical_name)

    def _resolve_source(self, pool_name: str) -> ResolvedSource:
        resolved = self.resolver.resolve(pool_name)
        if not resolved:
            raise ValueError(f"No ODBC source configured for pool '{pool_name}'")
        return resolved

    def _get_pool_for_source(self, pool_name: str) -> tuple[ResolvedSource, Any]:
        resolved = self._resolve_source(pool_name)
        pool = self._pools.get(resolved.physical_name)
        if not pool:
            raise ValueError(f"Database pool '{resolved.physical_name}' is not initialized.")
        return resolved, pool

    async def get_resilience_snapshot(self, pool_name: str) -> dict:
        resolved = self._resolve_source(pool_name)
        return await self.resilience.get_source_snapshot(resolved.physical_name)

    async def close(self):
        """Gracefully close all connection pools."""
        logger.info("db_manager_closing")
        
        for name, pool in self._pools.items():
            try:
                # Close depending on pool type
                if hasattr(pool, 'close'):
                    pool.close()
                    if hasattr(pool, 'wait_closed'):
                        await pool.wait_closed()
                elif hasattr(pool, 'terminate'):
                    await pool.terminate() # aioodbc handles terminate internally? wait
                logger.info("db_pool_closed", name=name)
            except Exception as e:
                logger.error("db_pool_close_error", name=name, error=str(e))
        
        self._pools.clear()
        self._is_initialized = False
        logger.info("db_manager_closed")

    async def execute_sp(self, pool_name: str, sp_name: str, *args) -> list[dict]:
        """
        Executes a stored procedure securely via parameterized inputs.
        Returns a list of dictionaries mapping column name -> value.
        
        Handles multi-result-set SPs by navigating through result sets
        and returning the first one that contains actual row data.
        """
        resolved, pool = self._get_pool_for_source(pool_name)

        async def _op():
            async with pool.acquire() as conn:
                async with conn.cursor() as cur:
                    placeholders = ", ".join(["?"] * len(args))
                    # SET NOCOUNT ON suppresses intermediate row-count messages
                    # that can cause "No results" errors with pyodbc
                    query = f"SET NOCOUNT ON; EXEC {sp_name} {placeholders}"

                    logger.debug("executing_sp", sp=sp_name, args=args)
                    await cur.execute(query, *args)

                    # Navigate through result sets to find one with actual data
                    MAX_ROWS = 100_000  # Safety cap - avoids OOM on 2M+ row queries
                    while True:
                        if cur.description:
                            columns = [column[0] for column in cur.description]
                            rows = await cur.fetchmany(MAX_ROWS)
                            if rows:
                                truncated = len(rows) == MAX_ROWS
                                logger.info(
                                    "sp_result", sp=sp_name,
                                    row_count=len(rows), columns=len(columns),
                                    truncated=truncated
                                )
                                result = [dict(zip(columns, row)) for row in rows]
                                if truncated:
                                    # Append a sentinel so the summarizer can note the cap
                                    result.append({"__truncated__": True, "__cap__": MAX_ROWS})
                                return result

                        # Try next result set
                        has_next = await cur.nextset()
                        if not has_next:
                            break

                    return []

        return await self.resilience.run(
            source=resolved.physical_name,
            op_name=f"execute_sp:{sp_name}",
            operation=_op,
            enable_circuit=True,
            enable_retry=True,
            enable_timeout=True,
            enable_bulkhead=True,
        )

    async def execute_sp_sync(self, pool_name: str, sp_name: str, *args,
                              batch_size: int = 10_000) -> tuple[list[str], list[tuple]]:
        """
        Executes a stored procedure using SYNC pyodbc in a thread.
        Returns (columns, all_rows) as a tuple.

        Uses a two-step approach:
        1. SET NOCOUNT ON (separate execute)
        2. EXEC sp_name args
        This prevents the ODBC driver from hanging on intermediate
        row-count messages generated by INSERT INTO #temp inside SPs.
        """
        resolved = self._resolve_source(pool_name)
        dsn = resolved.dsn

        def _run():
            conn = pyodbc.connect(dsn, timeout=60, autocommit=True)
            try:
                cur = conn.cursor()
                # Step 1: suppress intermediate row-count messages
                cur.execute("SET NOCOUNT ON")
                # Step 2: execute the SP with parameterized values.
                placeholders = ", ".join(["?"] * len(args))
                sql = f"EXEC {sp_name} {placeholders}" if placeholders else f"EXEC {sp_name}"
                logger.info("execute_sp_sync_start", sp=sp_name, sql=sql[:200])
                cur.execute(sql, *args)

                while True:
                    if cur.description:
                        columns = [c[0] for c in cur.description]
                        all_rows = []
                        while True:
                            batch = cur.fetchmany(batch_size)
                            if not batch:
                                break
                            all_rows.extend(batch)
                        if all_rows:
                            logger.info("execute_sp_sync_done", sp=sp_name,
                                        rows=len(all_rows), cols=len(columns))
                            return columns, all_rows

                    if not cur.nextset():
                        break

                return [], []
            finally:
                conn.close()

        async def _op():
            return await asyncio.to_thread(_run)

        return await self.resilience.run(
            source=resolved.physical_name,
            op_name=f"execute_sp_sync:{sp_name}",
            operation=_op,
            enable_circuit=True,
            enable_retry=True,
            enable_timeout=True,
            enable_bulkhead=True,
        )

    async def execute_sp_sync_multi(self, pool_name: str, sp_name: str, *args,
                                    batch_size: int = 10_000) -> list[tuple[list[str], list[tuple]]]:
        """
        Executes a stored procedure using sync pyodbc and returns every tabular
        result set as [(columns, rows), ...].

        This is required for PharmaCRM reports such as SVT and incentive output
        where the stored procedure intentionally emits multiple analytical
        result sets.
        """
        resolved = self._resolve_source(pool_name)
        dsn = resolved.dsn

        def _run():
            conn = pyodbc.connect(dsn, timeout=60, autocommit=True)
            try:
                cur = conn.cursor()
                cur.execute("SET NOCOUNT ON")

                placeholders = ", ".join(["?"] * len(args))
                sql = f"EXEC {sp_name} {placeholders}" if placeholders else f"EXEC {sp_name}"
                logger.info("execute_sp_sync_multi_start", sp=sp_name, sql=sql[:200])
                cur.execute(sql, *args)

                result_sets: list[tuple[list[str], list[tuple]]] = []
                while True:
                    if cur.description:
                        columns = [c[0] for c in cur.description]
                        rows = []
                        while True:
                            batch = cur.fetchmany(batch_size)
                            if not batch:
                                break
                            rows.extend(batch)
                        result_sets.append((columns, rows))

                    if not cur.nextset():
                        break

                logger.info(
                    "execute_sp_sync_multi_done",
                    sp=sp_name,
                    result_sets=len(result_sets),
                    rows=sum(len(rows) for _, rows in result_sets),
                )
                return result_sets
            finally:
                conn.close()

        async def _op():
            return await asyncio.to_thread(_run)

        return await self.resilience.run(
            source=resolved.physical_name,
            op_name=f"execute_sp_sync_multi:{sp_name}",
            operation=_op,
            enable_circuit=True,
            enable_retry=True,
            enable_timeout=True,
            enable_bulkhead=True,
        )

    async def execute_sp_stream(self, pool_name: str, sp_name: str, *args, chunk_size: int = 50000):
        """
        [LEGACY â€” kept for backward compat]
        Executes a stored procedure and yields chunks of data as raw tuples.
        WARNING: may hang on large result sets. Prefer execute_sp_sync.
        """
        resolved, pool = self._get_pool_for_source(pool_name)
        source = resolved.physical_name
        op_name = f"execute_sp_stream:{sp_name}"
        await self.resilience.acquire_bulkhead(source=source, op_name=op_name)
        try:
            async with pool.acquire() as conn:
                async with conn.cursor() as cur:
                    placeholders = ", ".join(["?"] * len(args))
                    query = f"SET NOCOUNT ON; EXEC {sp_name} {placeholders}"

                    logger.debug("executing_sp_stream", sp=sp_name, args=args)
                    await self.resilience.run_with_timeout(
                        source=source,
                        op_name=op_name,
                        awaitable=cur.execute(query, *args),
                    )

                    while True:
                        if cur.description:
                            columns = [column[0] for column in cur.description]
                            while True:
                                rows = await self.resilience.run_with_timeout(
                                    source=source,
                                    op_name=op_name,
                                    awaitable=cur.fetchmany(chunk_size),
                                )
                                if not rows:
                                    break
                                yield columns, rows
                            return

                        has_next = await self.resilience.run_with_timeout(
                            source=source,
                            op_name=op_name,
                            awaitable=cur.nextset(),
                        )
                        if not has_next:
                            break
        finally:
            await self.resilience.release_bulkhead(source=source)

    async def execute_raw(self, pool_name: str, query: str, *args) -> list[dict]:
        """
        Executes a raw parameterized SELECT query.
        Returns a list of dicts mapping column name -> value.
        Used for simple lookups (e.g. product name search) that don't need SP handling.
        """
        resolved, pool = self._get_pool_for_source(pool_name)

        async def _op():
            async with pool.acquire() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(query, *args)
                    if cur.description:
                        columns = [col[0] for col in cur.description]
                        rows = await cur.fetchall()
                        return [dict(zip(columns, row)) for row in rows]
                    return []

        return await self.resilience.run(
            source=resolved.physical_name,
            op_name="execute_raw",
            operation=_op,
            enable_circuit=True,
            enable_retry=True,
            enable_timeout=True,
            enable_bulkhead=True,
        )

# Singleton instance access
_db_manager: Optional[DatabaseManager] = None

def get_db_manager(settings: Settings) -> DatabaseManager:
    global _db_manager
    if _db_manager is None:
        _db_manager = DatabaseManager(settings)
    return _db_manager

