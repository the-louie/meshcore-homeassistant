"""The device lookup on Home Assistant with and without `async_get_device_by_identifier`."""

from types import SimpleNamespace

from custom_components.meshcore_homeassistant.const import DOMAIN
from custom_components.meshcore_homeassistant.hub import _device_of


def test_the_new_lookup_is_used_where_it_exists():
    asked = []
    registry = SimpleNamespace(
        async_get_device_by_identifier=lambda identifier, entry_id: asked.append((identifier, entry_id)) or "device",
        async_get_device=lambda **_: (_ for _ in ()).throw(AssertionError("the deprecated call")),
    )
    assert _device_of(registry, "AB", "entry") == "device"
    assert asked == [((DOMAIN, "AB"), "entry")]


def test_an_older_home_assistant_uses_the_old_lookup():
    registry = SimpleNamespace(async_get_device=lambda identifiers: identifiers)
    assert _device_of(registry, "AB", "entry") == {(DOMAIN, "AB")}
