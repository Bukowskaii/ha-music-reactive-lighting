import pytest

# pytest-aiohttp has a fixture with this name too, and which one wins depends on the order of installing. With
# that one, Home Assistant can't load anything that adds a page once a client is connected.
from pytest_homeassistant_custom_component.plugins import aiohttp_client  # noqa: F401


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield
