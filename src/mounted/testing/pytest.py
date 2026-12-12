"""Opt in with pytest_plugins = ["mounted.testing.pytest"] in conftest.py."""

import pytest
import pytest_asyncio


@pytest.fixture
def mounted_overrides():
    """Override this fixture to supply per-test replacements."""
    return {}


@pytest.fixture
def mounted_client(mounted_app, mounted_overrides):
    """Provide a mounted_app fixture returning your application."""
    with mounted_app.test(overrides=mounted_overrides) as client:
        yield client


@pytest_asyncio.fixture
async def mounted_async_client(mounted_app, mounted_overrides):
    async with mounted_app.test(overrides=mounted_overrides) as client:
        yield client
