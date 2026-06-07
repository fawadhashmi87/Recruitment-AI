"""
AtcoGenie AI Engine — Database Pool Integration Tests
"""
import pytest
from app.database.manager import DatabaseManager
from app.config import Settings
import asyncio

@pytest.fixture
def mock_settings():
    return Settings(
        app_env="testing",
        pharma_db_host="mock_pharma_host",
        thirdparty_db_host="mock_tp_host",
        pharma_db_port=1433,
        pharma_db_name="pharma",
        pharma_db_user="test",
        pharma_db_password="test",
        thirdparty_db_port=1433,
        thirdparty_db_name="tp",
        thirdparty_db_user="test",
        thirdparty_db_password="test",
    )

@pytest.mark.asyncio
async def test_db_manager_initialization_failure_is_caught(mock_settings, monkeypatch):
    """Test that connection failures during async init are caught gracefully."""
    # We don't have a real database at 'mock_pharma_host', so initialization will throw an Exception.
    # The manager should log it rather than crashing the application startup!
    manager = DatabaseManager(mock_settings)
    
    # We patch aioodbc to raise Mock exceptions
    async def mock_fail(*args, **kwargs):
        raise ConnectionError("Mock Connection Failed")
    
    monkeypatch.setattr("aioodbc.create_pool", mock_fail)

    await manager.initialize()
    
    assert manager._is_initialized is True
    # The pools dict should be empty because everything failed
    assert len(manager._pools) == 0
