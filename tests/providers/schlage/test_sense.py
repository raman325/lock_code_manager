"""Verify keypad routing for both Schlage integrations."""

from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.lock_code_manager.model.credentials import (
    Credential,
    CredentialType,
    SlotCredential,
)
from custom_components.lock_code_manager.model.exceptions import CodeRejectedError
from custom_components.lock_code_manager.providers import (
    CONFIG_FLOW_PLATFORMS,
    resolve_provider_class,
)
from custom_components.lock_code_manager.providers.schlage import SchlageLock


def _make_lock(hass: HomeAssistant, domain: str) -> SchlageLock:
    """Build a provider for the registered lock platform."""
    entry = MockConfigEntry(domain=domain)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    entity = registry.async_get_or_create("lock", domain, "sense", config_entry=entry)
    return SchlageLock(hass, dr.async_get(hass), registry, entry, entity)


@pytest.mark.parametrize("domain", ["schlage", "schlage_sense"])
async def test_sense_actions(hass: HomeAssistant, domain: str) -> None:
    """Route all three actions to the entity's integration."""
    assert domain in CONFIG_FLOW_PLATFORMS
    assert resolve_provider_class(domain, None) is SchlageLock
    lock = _make_lock(hass, domain)
    assert lock.domain == domain
    with patch.object(
        SchlageLock, "async_call_service", new_callable=AsyncMock
    ) as service:
        service.return_value = {lock.lock.entity_id: {}}
        assert await lock._async_get_codes() == {}
        await lock._async_add_code("Guest", "0012")
        await lock._async_delete_code("Guest")
    assert [call.args for call in service.await_args_list] == [
        (domain, "get_codes"),
        (domain, "add_code"),
        (domain, "delete_code"),
    ]


@pytest.mark.parametrize(
    ("pin", "name"),
    [
        ("123", "Guest"),
        ("12345", "Guest"),
        ("12a4", "Guest"),
        ("１２３４", "Guest"),
        ("0012", "Guest "),
        ("0012", "Guest\nName"),
        ("0012", "a" * 27),
        ("0012", "é" * 14),
    ],
)
async def test_invalid_sense_replacement(
    hass: HomeAssistant, pin: str, name: str
) -> None:
    """Reject invalid replacements before mutating the existing slot."""
    lock = _make_lock(hass, "schlage_sense")
    credential = Credential(CredentialType.PIN, 1, SlotCredential.unreadable())
    with patch.object(SchlageLock, "async_call_service") as service:
        service.return_value = {"old": {"name": "lcm:1:Existing", "code": "****"}}
        with pytest.raises(CodeRejectedError) as exc:
            await lock.async_set_credential(1, credential, pin, name=name)
    assert exc.value.code_slot == 1
    assert pin not in str(exc.value)
    assert name not in str(exc.value)
    assert [call.args[1] for call in service.await_args_list] == ["get_codes"]


@pytest.mark.parametrize(
    ("domain", "pin", "name"),
    [("schlage_sense", "0012", "é" * 13), ("schlage", "123456", "é" * 14)],
)
async def test_schlage_replacement(
    hass: HomeAssistant, domain: str, pin: str, name: str
) -> None:
    """Allow the Sense byte limit and preserve cloud replacement behavior."""
    lock = _make_lock(hass, domain)
    credential = Credential(CredentialType.PIN, 1, SlotCredential.unreadable())
    with patch.object(SchlageLock, "async_call_service") as service:
        service.return_value = {"old": {"name": f"lcm:1:{name}", "code": "****"}}
        await lock.async_set_credential(1, credential, pin, name=name)
    assert [call.args[1] for call in service.await_args_list] == [
        "get_codes",
        "delete_code",
        "add_code",
    ]
    assert service.await_args_list[-1].kwargs["service_data"]["code"] == pin
