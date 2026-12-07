"""Tests for centralized provider class resolution."""

import subprocess
import sys
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.const import EVENT_COMPONENT_LOADED
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.lock_code_manager.const import DOMAIN
from custom_components.lock_code_manager.ha.allocation import (
    LockQuerySkipped,
    build_lock_instance,
)
from custom_components.lock_code_manager.ha.locks import async_create_lock_instance
from custom_components.lock_code_manager.providers import (
    CONFIG_FLOW_PLATFORMS,
    INTEGRATIONS_CLASS_MAP,
    PROVIDER_MODULES,
    BaseLock,
    Zigbee2MQTTLock,
    ZWaveJSUILock,
    async_load_providers,
    load_provider_class,
    resolve_provider_class,
)
from custom_components.lock_code_manager.providers.zwave_js import ZWaveJSLock
from custom_components.lock_code_manager.providers.zwave_js_ui import (
    parse_zwave_js_ui_identifier,
)

from ..common import async_discover_unclaimed_mqtt_lock


def test_single_provider_platform_ignores_device():
    """Non-mqtt platforms resolve from the map; device entry is irrelevant."""
    assert resolve_provider_class("zwave_js", None) is ZWaveJSLock


def test_unknown_platform_resolves_none():
    """An unrecognized platform resolves to None."""
    assert resolve_provider_class("not_a_platform", None) is None


async def test_mqtt_dispatches_on_identifier(hass: HomeAssistant) -> None:
    """mqtt resolves per-device by identifier prefix; unclaimed devices resolve None."""
    mqtt_entry = MockConfigEntry(domain="mqtt")
    mqtt_entry.add_to_hass(hass)
    mqtt_entry._async_set_state(hass, mqtt_entry.state, None)

    dev_reg = dr.async_get(hass)

    z2m_device = dev_reg.async_get_or_create(
        config_entry_id=mqtt_entry.entry_id,
        connections=set(),
        identifiers={("mqtt", "zigbee2mqtt_0xc0ffee")},
        name="Z2MLock",
    )
    zui_device = dev_reg.async_get_or_create(
        config_entry_id=mqtt_entry.entry_id,
        connections=set(),
        identifiers={("mqtt", "zwavejs2mqtt_0xd4ee5a7a_node20")},
        name="ZUILock",
    )
    unclaimed_device = dev_reg.async_get_or_create(
        config_entry_id=mqtt_entry.entry_id,
        connections=set(),
        identifiers={("mqtt", "somebridge_1")},
        name="UnclaimedLock",
    )

    assert resolve_provider_class("mqtt", z2m_device) is Zigbee2MQTTLock
    assert resolve_provider_class("mqtt", zui_device) is ZWaveJSUILock
    assert resolve_provider_class("mqtt", unclaimed_device) is None
    assert resolve_provider_class("mqtt", None) is None


async def test_mqtt_dispatches_a_custom_zwave_js_ui_prefix(hass: HomeAssistant) -> None:
    """
    A gateway with a renamed UID_DISCOVERY_PREFIX still dispatches to its provider.

    The prefix is an environment variable on the gateway and only defaults to
    ``zwavejs2mqtt_``. An identifier that does not resolve here resolves to no
    provider at all, and the config flow refuses the lock outright.
    """
    mqtt_entry = MockConfigEntry(domain="mqtt")
    mqtt_entry.add_to_hass(hass)
    mqtt_entry._async_set_state(hass, mqtt_entry.state, None)

    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=mqtt_entry.entry_id,
        connections=set(),
        identifiers={("mqtt", "myzwave_0xd4ee5a7a_node20")},
        name="RenamedGatewayLock",
    )

    assert resolve_provider_class("mqtt", device) is ZWaveJSUILock


async def test_mqtt_dispatch_prefers_zigbee2mqtt_over_the_zui_tail(
    hass: HomeAssistant,
) -> None:
    """
    Zigbee2MQTT is checked first, and the order became load-bearing.

    Its prefix is fixed while zwave-js-ui is now recognized by its tail alone,
    so a Zigbee2MQTT address ending in a zwave-js-ui-shaped tail matches both
    rules; only the ordering keeps it with the provider that speaks Zigbee.
    """
    identifier = "zigbee2mqtt_0xd4ee5a7a_node20"
    assert parse_zwave_js_ui_identifier(identifier) is not None

    mqtt_entry = MockConfigEntry(domain="mqtt")
    mqtt_entry.add_to_hass(hass)
    mqtt_entry._async_set_state(hass, mqtt_entry.state, None)

    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=mqtt_entry.entry_id,
        connections=set(),
        identifiers={("mqtt", identifier)},
        name="AmbiguousLock",
    )

    assert resolve_provider_class("mqtt", device) is Zigbee2MQTTLock


async def test_precedence_holds_across_separate_identifiers(
    hass: HomeAssistant,
) -> None:
    """
    The order is over the device, not over one identifier at a time.

    A device can carry both shapes in separate identifiers -- a stale
    registry row left by a re-paired device, or a bridge that publishes more
    than one address. ``identifiers`` is a SET, so testing both rules against
    each entry in turn resolved to whichever the hash happened to yield
    first, and the same device could dispatch differently across restarts.
    Two passes over the whole set is what makes the documented precedence
    mean anything.
    """
    mqtt_entry = MockConfigEntry(domain="mqtt")
    mqtt_entry.add_to_hass(hass)
    mqtt_entry._async_set_state(hass, mqtt_entry.state, None)

    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=mqtt_entry.entry_id,
        connections=set(),
        identifiers={
            ("mqtt", "zwavejs2mqtt_0xd4ee5a7a_node20"),
            ("mqtt", "zigbee2mqtt_0x00124b0021fb1234"),
        },
        name="BothShapesLock",
    )

    assert resolve_provider_class("mqtt", device) is Zigbee2MQTTLock


async def test_mqtt_dispatch_skips_malformed_identifier(hass: HomeAssistant) -> None:
    """A malformed short identifier tuple is skipped, not treated as a crash."""
    mqtt_entry = MockConfigEntry(domain="mqtt")
    mqtt_entry.add_to_hass(hass)
    mqtt_entry._async_set_state(hass, mqtt_entry.state, None)

    dev_reg = dr.async_get(hass)

    device = dev_reg.async_get_or_create(
        config_entry_id=mqtt_entry.entry_id,
        connections=set(),
        identifiers={("mqtt",), ("mqtt", "zwavejs2mqtt_0xd4ee5a7a_node20")},
        name="MalformedIdentifierLock",
    )
    # Identifiers are a set, so the well-formed one may be visited first and
    # never exercise the guard. A device carrying only a malformed tuple has
    # to walk through it -- and that tuple must not collide with the first
    # device's ("mqtt",), or the registry merges the two devices and the
    # well-formed identifier leaks into this one.
    malformed_only = dev_reg.async_get_or_create(
        config_entry_id=mqtt_entry.entry_id,
        connections=set(),
        identifiers={("mqtt_bridge",)},
        name="OnlyMalformedIdentifierLock",
    )

    assert resolve_provider_class("mqtt", device) is ZWaveJSUILock
    assert resolve_provider_class("mqtt", malformed_only) is None


def test_config_flow_platforms():
    """CONFIG_FLOW_PLATFORMS is every shipped provider domain plus mqtt, once each."""
    assert set(CONFIG_FLOW_PLATFORMS) == {*PROVIDER_MODULES, "mqtt"}
    assert len(CONFIG_FLOW_PLATFORMS) == len(set(CONFIG_FLOW_PLATFORMS))


@pytest.mark.parametrize("domain", sorted(PROVIDER_MODULES))
def test_resolve_imports_provider_on_demand(domain: str):
    """Every shipped provider resolves, importing its module the first time."""
    with patch.dict(INTEGRATIONS_CLASS_MAP, clear=True):
        lock_cls = resolve_provider_class(domain, None)
        assert lock_cls is not None
        assert issubclass(lock_cls, BaseLock)
        assert lock_cls.__name__ == PROVIDER_MODULES[domain][1]
        assert {domain: lock_cls} == INTEGRATIONS_CLASS_MAP


def test_import_does_not_import_providers():
    """Importing the integration imports no integration-specific provider."""
    # A fresh interpreter, because this one already imported every provider.
    heavy = [
        "custom_components.lock_code_manager.providers.matter",
        "custom_components.lock_code_manager.providers.zha",
        "custom_components.lock_code_manager.providers.zwave_js",
        "homeassistant.components.matter",
        "homeassistant.components.zha",
        "chip.clusters",
    ]
    code = (
        "import sys\n"
        "import custom_components.lock_code_manager\n"
        f"loaded = [m for m in {heavy!r} if m in sys.modules]\n"
        "assert not loaded, loaded\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


async def test_async_load_providers(hass: HomeAssistant):
    """Providers of integrations in use load at setup, the rest when they load.

    A disabled entry counts as in use: its locks still resolve, and must not
    import in the event loop.
    """
    MockConfigEntry(domain="zha").add_to_hass(hass)
    MockConfigEntry(domain="matter", disabled_by=ConfigEntryDisabler.USER).add_to_hass(
        hass
    )
    hass.config.components.add("schlage")

    with patch.dict(INTEGRATIONS_CLASS_MAP, clear=True):
        await async_load_providers(hass)
        assert set(INTEGRATIONS_CLASS_MAP) == {"matter", "schlage", "zha"}

        hass.bus.async_fire(EVENT_COMPONENT_LOADED, {"component": "zwave_js"})
        hass.bus.async_fire(EVENT_COMPONENT_LOADED, {"component": "light"})
        await hass.async_block_till_done()
        assert set(INTEGRATIONS_CLASS_MAP) == {"matter", "schlage", "zha", "zwave_js"}


async def test_factory_rejects_unclaimed_mqtt_lock(
    hass: HomeAssistant, mqtt_mock, mqtt_teardown
) -> None:
    """The lock factory refuses an mqtt lock no provider claims."""
    lock_entry = await async_discover_unclaimed_mqtt_lock(hass)
    lcm_entry = MockConfigEntry(domain=DOMAIN, unique_id="unclaimed-mqtt")
    lcm_entry.add_to_hass(hass)

    with pytest.raises(
        HomeAssistantError, match="No Lock Code Manager provider claims"
    ):
        async_create_lock_instance(
            hass,
            dr.async_get(hass),
            er.async_get(hass),
            lcm_entry,
            lock_entry.entity_id,
        )


async def test_allocation_skips_unclaimed_mqtt_lock(
    hass: HomeAssistant, mqtt_mock, mqtt_teardown
) -> None:
    """Allocation treats an unclaimed mqtt lock as one it will never write to."""
    lock_entry = await async_discover_unclaimed_mqtt_lock(hass)

    with pytest.raises(LockQuerySkipped) as raised:
        build_lock_instance(
            hass, dr.async_get(hass), er.async_get(hass), None, lock_entry.entity_id
        )

    assert raised.value.managed is False


def test_load_provider_class_rejects_non_provider():
    """A PROVIDER_MODULES entry that names no BaseLock fails loudly."""
    with (
        patch.dict(PROVIDER_MODULES, {"broken": ("const", "LOGGER")}),
        patch.dict(INTEGRATIONS_CLASS_MAP, clear=True),
        pytest.raises(TypeError, match="is not a BaseLock"),
    ):
        load_provider_class("broken")
    assert "broken" not in INTEGRATIONS_CLASS_MAP
