from app.config import Settings
from app.database.resolver import ConfigDataSourceResolver


def _settings_with_alias() -> Settings:
    return Settings(
        app_env="testing",
        pharma_db_host="10.10.0.80",
        pharma_db_port=5001,
        pharma_db_name="PharmaCRM",
        pharma_db_user="softronichcms",
        pharma_db_password="secret",
        thirdparty_db_host="10.10.0.80",
        thirdparty_db_port=5001,
        thirdparty_db_name="HCMS",
        thirdparty_db_user="softronichcms",
        thirdparty_db_password="secret",
        datasource_aliases="thirdparty=pharma",
    )


def test_alias_resolution_points_thirdparty_to_pharma():
    resolver = ConfigDataSourceResolver(_settings_with_alias())

    pharma = resolver.resolve("pharma")
    thirdparty = resolver.resolve("thirdparty")

    assert pharma is not None
    assert thirdparty is not None
    assert thirdparty.physical_name == "pharma"
    assert thirdparty.dsn == pharma.dsn


def test_physical_source_list_is_deduplicated_when_aliasing():
    resolver = ConfigDataSourceResolver(_settings_with_alias())
    physical_sources = resolver.list_physical_sources()

    assert len(physical_sources) == 1
    assert physical_sources[0].physical_name == "pharma"

