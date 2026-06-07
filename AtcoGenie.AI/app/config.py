"""
AtcoGenie AI Engine — Configuration Module
Loads settings from environment variables with Pydantic validation.
"""

from pydantic_settings import BaseSettings
from pydantic import Field
from functools import lru_cache


class Settings(BaseSettings):
    # --- Application ---
    app_name: str = "HCMSGenie-AI"
    app_env: str = "development"
    app_debug: bool = True
    app_host: str = "0.0.0.0"
    app_port: int = 8100
    app_log_level: str = "DEBUG"
    cors_origins: str = "http://localhost:5173,http://localhost:5356"

    # --- LLM Provider ---
    llm_provider: str = "openai"
    openai_api_key: str = ""
    openai_model: str = "gpt-4.1"
    openai_fallback_model: str = "gpt-4o"
    google_api_key: str = ""
    google_model: str = "gemini-2.5-flash"
    ollama_base_url: str = "http://localhost:11434/v1"
    ollama_model: str = "llama3.2:3b"
    ollama_api_key: str = "ollama"
    ollama_num_ctx: int = 1024
    ollama_num_predict: int = 256
    ollama_timeout_seconds: int = 900

    # --- Primary Recruitment SQL Source (MS SQL / HCMS) ---
    pharma_db_host: str = "10.10.0.80"
    pharma_db_port: int = 5001
    pharma_db_name: str = "HCMS"
    pharma_db_user: str = "softronichcms"
    pharma_db_password: str = "s0ftr0n1c@hcms"
    pharma_db_driver: str = "ODBC Driver 18 for SQL Server"
    pharma_pool_min: int = 2
    pharma_pool_max: int = 10


    # --- Compatibility Alias Source (MS SQL) ---
    thirdparty_db_host: str = "10.10.0.80"
    thirdparty_db_port: int = 5001
    thirdparty_db_name: str = "HCMS"
    thirdparty_db_user: str = "softronichcms"
    thirdparty_db_password: str = "s0ftr0n1c@hcms"
    thirdparty_db_driver: str = "ODBC Driver 18 for SQL Server"
    thirdparty_pool_min: int = 2
    thirdparty_pool_max: int = 10
    datasource_aliases: str = "thirdparty=pharma"

    # --- Redis ---
    redis_url: str = "redis://localhost:6379/0"
    redis_password: str = ""
    redis_protocol: int = 2
    redis_role_cache_ttl: int = 900
    redis_session_ttl: int = 1800

    # --- DB Resilience ---
    db_op_timeout_seconds: int = 65
    db_retry_attempts: int = 2
    db_retry_base_delay_ms: int = 300
    db_circuit_failure_threshold: int = 5
    db_circuit_open_seconds: int = 30
    db_bulkhead_max_inflight_per_source: int = 8

    # --- Active Directory ---
    ad_server: str = "ldap://dc01.atcolab.local"
    ad_base_dn: str = "DC=atcolab,DC=local"
    ad_domain: str = "ATCO"

    # --- JWT ---
    jwt_secret_key: str = "change-this-to-a-secure-random-string"
    jwt_algorithm: str = "HS256"
    jwt_expiry_minutes: int = 480

    # --- Rate Limiting ---
    rate_limit_per_minute: int = 30
    rate_limit_per_hour: int = 300

    # --- Observability ---
    langsmith_api_key: str = ""
    langsmith_project: str = "atcogenie-production"
    langsmith_tracing: bool = False

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",")]

    @property
    def pharma_odbc_dsn(self) -> str:
        return self._sqlserver_odbc_dsn(
            driver=self.pharma_db_driver,
            host=self.pharma_db_host,
            port=self.pharma_db_port,
            database=self.pharma_db_name,
            user=self.pharma_db_user,
            password=self.pharma_db_password,
        )

    @property
    def thirdparty_odbc_dsn(self) -> str:
        return self._sqlserver_odbc_dsn(
            driver=self.thirdparty_db_driver,
            host=self.thirdparty_db_host,
            port=self.thirdparty_db_port,
            database=self.thirdparty_db_name,
            user=self.thirdparty_db_user,
            password=self.thirdparty_db_password,
        )

    @property
    def datasource_alias_map(self) -> dict[str, str]:
        aliases: dict[str, str] = {}
        for item in self.datasource_aliases.split(","):
            pair = item.strip()
            if not pair or "=" not in pair:
                continue
            logical, physical = pair.split("=", 1)
            logical = logical.strip().lower()
            physical = physical.strip().lower()
            if logical and physical and logical != physical:
                aliases[logical] = physical
        return aliases

    def _sqlserver_odbc_dsn(
        self,
        *,
        driver: str,
        host: str,
        port: int,
        database: str,
        user: str,
        password: str,
    ) -> str:
        return (
            f"DRIVER={{{driver}}};"
            f"SERVER={host},{port};"
            f"DATABASE={database};"
            f"UID={user};"
            f"PWD={{{password}}};"
            "Encrypt=no;"
            "TrustServerCertificate=yes;"
        )

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8", "case_sensitive": False, "extra": "ignore"}


@lru_cache
def get_settings() -> Settings:
    return Settings()
