"""
AtcoGenie AI Engine — Health Check Endpoint
Reports per-database and per-service connectivity status.
"""

from fastapi import APIRouter, Depends, Request
from app.config import Settings, get_settings
from app.database.resolver import ConfigDataSourceResolver
from app.logging_config import get_logger
import asyncio
from datetime import datetime, timezone

router = APIRouter(prefix="/api/v1", tags=["Health"])
logger = get_logger(__name__)


async def _check_redis(settings: Settings) -> dict:
    try:
        import redis.asyncio as aioredis

        r = aioredis.from_url(
            settings.redis_url,
            decode_responses=True,
            protocol=settings.redis_protocol,
        )
        await r.ping()
        await r.aclose()
        return {"status": "healthy", "latency_ms": 0}
    except Exception as e:
        return {"status": "unhealthy", "error": str(e)}


async def _check_sql_source(settings: Settings, source_name: str) -> dict:
    resolver = ConfigDataSourceResolver(settings)
    source = resolver.resolve(source_name)
    if not source:
        return {"status": "not_configured"}

    try:
        import aioodbc

        conn = await asyncio.wait_for(
            aioodbc.connect(dsn=source.dsn), timeout=5.0
        )
        cursor = await conn.cursor()
        await cursor.execute("SELECT 1")
        await cursor.close()
        await conn.close()
        return {"status": "healthy"}
    except Exception as e:
        return {"status": "unhealthy", "error": str(e)}


@router.get("/health")
async def health_check(
    request: Request,
    settings: Settings = Depends(get_settings)
):
    """
    Comprehensive health check — reports status of every service dependency.
    Probes using app-level connection pools if available.
    """
    # 1. Redis check
    try:
        role_cache = getattr(request.app.state, "role_cache", None)
        if role_cache and role_cache.redis:
            await role_cache.redis.ping()
            redis_status = {"status": "healthy", "latency_ms": 0}
        else:
            redis_status = await _check_redis(settings)
    except Exception as e:
        redis_status = {"status": "unhealthy", "error": str(e)}

    # 2. Database manager checks
    db_manager = getattr(request.app.state, "db_manager", None)

    async def _resilience_meta(name: str) -> dict:
        if not db_manager or not hasattr(db_manager, "get_resilience_snapshot"):
            return {
                "circuit_state": "not_initialized",
                "failure_count": 0,
                "inflight": 0,
                "bulkhead_limit": settings.db_bulkhead_max_inflight_per_source,
                "open_for_seconds": 0.0,
            }
        try:
            return await db_manager.get_resilience_snapshot(name)
        except Exception as e:
            return {"status": "unavailable", "error": str(e)}
    
    async def _probe_pool(name: str) -> dict:
        if db_manager:
            pool = db_manager.get_pool(name)
            if pool:
                try:
                    async with pool.acquire() as conn:
                        async with conn.cursor() as cur:
                            await cur.execute("SELECT 1")
                    return {"status": "healthy"}
                except Exception as e:
                    return {"status": "unhealthy", "error": f"Pool probe failed: {str(e)}"}
        
        # Fallback to manual check
        if name == "pharma":
            return await _check_sql_source(settings, "pharma")
        elif name == "thirdparty":
            return await _check_sql_source(settings, "thirdparty")
        return {"status": "unhealthy", "error": f"Unknown pool or service: {name}"}

    resolver = ConfigDataSourceResolver(settings)
    logical_sources = resolver.list_logical_sources()
    if not logical_sources:
        logical_sources = ["pharma", "thirdparty"]

    probe_tasks = [_probe_pool(name) for name in logical_sources]
    resilience_tasks = [_resilience_meta(name) for name in logical_sources]
    results = await asyncio.gather(*(probe_tasks + resilience_tasks), return_exceptions=True)

    def _safe(result) -> dict:
        if isinstance(result, Exception):
            return {"status": "error", "error": str(result)}
        return result

    services = {"redis": redis_status}
    half = len(logical_sources)
    for idx, source_name in enumerate(logical_sources):
        resolved = resolver.resolve(source_name)
        services[source_name] = {
            **_safe(results[idx]),
            "resolved_source": resolved.physical_name if resolved else "not_configured",
            "resilience": _safe(results[half + idx]),
        }

    all_healthy = all(
        s.get("status") in ("healthy", "not_configured") for s in services.values()
    )

    return {
        "status": "healthy" if all_healthy else "degraded",
        "environment": settings.app_env,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "services": services,
    }
