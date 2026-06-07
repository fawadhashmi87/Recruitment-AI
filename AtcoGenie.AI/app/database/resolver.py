"""
AtcoGenie AI Engine — Data Source Resolver Strategy

Resolves logical source names (e.g. pharma, thirdparty) to physical SQL Server
connections via config-driven aliasing.
"""

from dataclasses import dataclass
from typing import Protocol

from app.config import Settings


@dataclass(frozen=True)
class ResolvedSource:
    logical_name: str
    physical_name: str
    dsn: str
    min_pool_size: int
    max_pool_size: int


class IDataSourceResolver(Protocol):
    def resolve(self, logical_name: str) -> ResolvedSource | None: ...
    def list_logical_sources(self) -> list[str]: ...
    def list_physical_sources(self) -> list[ResolvedSource]: ...


class ConfigDataSourceResolver(IDataSourceResolver):
    def __init__(self, settings: Settings):
        self.settings = settings
        self._aliases = settings.datasource_alias_map
        self._source_map = {
            "pharma": {
                "dsn": settings.pharma_odbc_dsn,
                "min_pool": settings.pharma_pool_min,
                "max_pool": settings.pharma_pool_max,
                "enabled": bool(settings.pharma_db_host),
            },
            "thirdparty": {
                "dsn": settings.thirdparty_odbc_dsn,
                "min_pool": settings.thirdparty_pool_min,
                "max_pool": settings.thirdparty_pool_max,
                "enabled": bool(settings.thirdparty_db_host),
            },
        }

    def resolve(self, logical_name: str) -> ResolvedSource | None:
        logical = logical_name.strip().lower()
        source = self._source_map.get(logical)
        if not source or not source["enabled"]:
            return None

        physical = self._aliases.get(logical, logical)
        physical_source = self._source_map.get(physical)
        if not physical_source or not physical_source["enabled"]:
            return None

        return ResolvedSource(
            logical_name=logical,
            physical_name=physical,
            dsn=physical_source["dsn"],
            min_pool_size=physical_source["min_pool"],
            max_pool_size=physical_source["max_pool"],
        )

    def list_logical_sources(self) -> list[str]:
        return [
            name
            for name, source in self._source_map.items()
            if source["enabled"] and self.resolve(name) is not None
        ]

    def list_physical_sources(self) -> list[ResolvedSource]:
        deduped: dict[str, ResolvedSource] = {}
        for logical in self.list_logical_sources():
            resolved = self.resolve(logical)
            if resolved and resolved.physical_name not in deduped:
                deduped[resolved.physical_name] = resolved
        return list(deduped.values())

