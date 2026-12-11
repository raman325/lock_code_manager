"""
Lock provider implementations.

The providers for other integrations are imported on first use, not here.
Importing one imports its integration too (Matter brings in the CHIP SDK, ZHA
the Zigbee stack), and Home Assistant imports this package on its single
import executor at startup, so every provider imported here delays startup by
seconds, even for an integration that is not set up.
"""

import importlib

from homeassistant.components.mqtt import DOMAIN as MQTT_DOMAIN
from homeassistant.const import EVENT_COMPONENT_LOADED
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import ATTR_COMPONENT, EventComponentLoaded

from ._base import BaseLock
from .zigbee2mqtt import Z2M_IDENTIFIER_PREFIX, Zigbee2MQTTLock
from .zwave_js_ui import ZWaveJSUILock, parse_zwave_js_ui_identifier

# Integration domain -> (provider module, provider class).
PROVIDER_MODULES: dict[str, tuple[str, str]] = {
    "local_akuvox": ("akuvox", "AkuvoxLock"),
    "matter": ("matter", "MatterLock"),
    "schlage": ("schlage", "SchlageLock"),
    "virtual": ("virtual", "VirtualLock"),
    "yalexs_ble": ("yalexs_ble", "YaleXSBLELock"),
    "zha": ("zha", "ZHALock"),
    "zwave_js": ("zwave_js", "ZWaveJSLock"),
}

# The providers imported so far, by integration domain.
INTEGRATIONS_CLASS_MAP: dict[str, type[BaseLock]] = {}

# Selector allowlist; wider than what resolves, because mqtt is per-device.
CONFIG_FLOW_PLATFORMS: tuple[str, ...] = (*PROVIDER_MODULES, MQTT_DOMAIN)


def load_provider_class(domain: str) -> type[BaseLock] | None:
    """
    Return the provider for ``domain``, importing its module if needed.

    None if no provider ships for ``domain``. In the event loop, call this only
    for a provider ``async_load_providers`` already imported: an import there
    blocks the loop, and Home Assistant reports it.
    """
    if (lock_cls := INTEGRATIONS_CLASS_MAP.get(domain)) is not None:
        return lock_cls
    if (target := PROVIDER_MODULES.get(domain)) is None:
        return None
    module_name, class_name = target
    module = importlib.import_module(f"{__name__}.{module_name}")
    lock_cls = getattr(module, class_name)
    if not (isinstance(lock_cls, type) and issubclass(lock_cls, BaseLock)):
        raise TypeError(f"{module.__name__}.{class_name} is not a BaseLock")
    INTEGRATIONS_CLASS_MAP[domain] = lock_cls
    return lock_cls


def _load_provider_classes(domains: list[str]) -> None:
    """Import the providers for ``domains``; runs in the import executor."""
    for domain in domains:
        load_provider_class(domain)


async def _async_load_provider_classes(hass: HomeAssistant, domains: list[str]) -> None:
    """Import the providers for ``domains`` that are not imported yet."""
    if missing := [d for d in domains if d not in INTEGRATIONS_CLASS_MAP]:
        await hass.async_add_import_executor_job(_load_provider_classes, missing)


async def async_load_providers(hass: HomeAssistant) -> None:
    """
    Import the providers of the integrations in use, off the event loop.

    In use means loaded, or holding a config entry (a disabled entry included:
    its locks can still be configured, and resolving them must not import in
    the event loop). A provider whose integration loads later is imported when
    it loads. Any other provider is imported when ``resolve_provider_class``
    first needs it.
    """

    @callback
    def _needs_provider(event_data: EventComponentLoaded) -> bool:
        domain = event_data[ATTR_COMPONENT]
        return domain in PROVIDER_MODULES and domain not in INTEGRATIONS_CLASS_MAP

    async def _component_loaded(event: Event[EventComponentLoaded]) -> None:
        await _async_load_provider_classes(hass, [event.data[ATTR_COMPONENT]])

    # Listen first: an integration that loads during the import below is
    # caught here. A provider imported twice over is skipped the second time.
    hass.bus.async_listen(
        EVENT_COMPONENT_LOADED, _component_loaded, event_filter=_needs_provider
    )
    await _async_load_provider_classes(
        hass,
        [
            domain
            for domain in PROVIDER_MODULES
            if domain in hass.config.components
            or hass.config_entries.async_entries(domain, include_ignore=False)
        ],
    )


def resolve_provider_class(
    platform: str, device_entry: dr.DeviceEntry | None
) -> type[BaseLock] | None:
    """
    Resolve the provider class for a lock entity's platform and device.

    The mqtt platform is a transport, not a device family: the device
    registry identifier prefix says which bridge published the discovery
    payload, and therefore which provider speaks the device's protocol.
    Unrecognized mqtt devices resolve to None — callers must reject them,
    never fall back to a guessed provider.
    """
    if platform != MQTT_DOMAIN:
        return load_provider_class(platform)
    if device_entry is None:
        return None
    values = [
        str(identifier[1])
        for identifier in device_entry.identifiers
        if len(identifier) >= 2
    ]
    # Zigbee2MQTT is tested first, and has to be: its own prefix is fixed,
    # while the zwave-js-ui identifier is recognized by its tail alone (the
    # head is operator-configurable), so a device whose address happened to
    # end ``0x<hex>_node<n>`` would be claimed by the wrong provider if the
    # order were reversed.
    #
    # Two passes over the whole set, rather than both rules per identifier,
    # because ``identifiers`` is a SET and its iteration order is arbitrary.
    # A device carrying both shapes -- which is what a stale registry row
    # from a re-paired device looks like -- resolved to whichever one the
    # hash happened to yield first, so the same device could dispatch
    # differently across restarts. The precedence has to hold over the
    # device, not over one identifier at a time.
    if any(value.startswith(Z2M_IDENTIFIER_PREFIX) for value in values):
        return Zigbee2MQTTLock
    if any(parse_zwave_js_ui_identifier(value) for value in values):
        return ZWaveJSUILock
    return None


def resolve_provider_class_for_entity(
    dev_reg: dr.DeviceRegistry, lock_entry: er.RegistryEntry
) -> type[BaseLock] | None:
    """Resolve a provider for an entity, looking up its device for mqtt dispatch."""
    device_entry = (
        dev_reg.async_get(lock_entry.device_id) if lock_entry.device_id else None
    )
    return resolve_provider_class(lock_entry.platform, device_entry)
