"""Test the Z-Wave JS lock provider."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from pytest_homeassistant.common import MockConfigEntry
from zwave_js_server.const import NodeStatus
from zwave_js_server.const.command_class.access_control import (
    UserCredentialType,
    UserCredentialUserType,
)
from zwave_js_server.event import Event
from zwave_js_server.exceptions import FailedZWaveCommand
from zwave_js_server.model.access_control import CredentialData, UserData
from zwave_js_server.model.node import Node

from homeassistant.components.zwave_js import lock_helpers
from homeassistant.components.zwave_js.const import DOMAIN as ZWAVE_JS_DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.lock_code_manager.const import (
    CONF_LOCKS,
    DOMAIN,
)
from custom_components.lock_code_manager.ha.adapter import ProviderPort, _Coordinator
from custom_components.lock_code_manager.model.credentials import (
    Credential,
    CredentialRef,
    CredentialType,
    CredentialTypeCapability,
    LockCapabilities,
    SetUserResult,
    SlotCredential,
    User,
    WriteResult,
    credential_from_slot,
)
from custom_components.lock_code_manager.model.exceptions import (
    CodeRejectedError,
    DuplicateCodeError,
    LockCannotHoldPins,
    LockCodeManagerProviderError,
    LockDisconnected,
    LockHasNoPinType,
    LockOperationFailed,
    LockOperationUnsupported,
)
from custom_components.lock_code_manager.providers.zwave_js import (
    _PIN_TYPE_STR,
    ZWaveJSLock,
)
from tests.providers.helpers import ProviderNativeTransportContractTests

from ...common import user_subentries

# Properties tests


class TestNativeTransportContract(ProviderNativeTransportContractTests):
    """Z-Wave JS routes a native ``BaseZwaveJSServerError`` to LockDisconnected.

    The unified ``access_control`` read raises ``zwave_js_server`` errors (e.g.
    ``FailedZWaveCommand``) that are independent of ``HomeAssistantError``; they
    must surface as ``LockDisconnected`` rather than escaping to the sync
    catch-all (issue #1257).
    """

    native_transport_exception = FailedZWaveCommand("cmd", 1, "node gone")

    @pytest.fixture
    def provider_lock(
        self,
        zwave_js_lock: ZWaveJSLock,
        mock_access_control: MagicMock,
        mock_lock_helpers: dict,
    ) -> ZWaveJSLock:
        """A lock on the unified path with empty data and mocked capabilities."""
        mock_access_control.get_users_cached.return_value = []
        mock_access_control.get_all_credentials_cached.return_value = []
        return zwave_js_lock

    def inject_native_transport_error(self, hass, provider_lock):
        """Fail the lowest unified read call (``get_users_cached``)."""
        # ``node.access_control`` is the class-patched mock_access_control.
        provider_lock.node.access_control.get_users_cached.side_effect = (
            self.native_transport_exception
        )
        return


async def test_domain(zwave_js_lock: ZWaveJSLock) -> None:
    """Test domain property returns zwave_js."""
    assert zwave_js_lock.domain == ZWAVE_JS_DOMAIN


async def test_supports_push(zwave_js_lock: ZWaveJSLock) -> None:
    """Test that Z-Wave JS locks support push updates."""
    assert zwave_js_lock.supports_push is True


async def test_connection_check_interval_is_none(zwave_js_lock: ZWaveJSLock) -> None:
    """Test that connection check interval is None (uses config entry state)."""
    assert zwave_js_lock.connection_check_interval is None


async def test_supports_native_users(zwave_js_lock: ZWaveJSLock) -> None:
    """Test that Z-Wave JS lock reports supports_native_users=True."""
    assert zwave_js_lock.supports_native_users is True


def _set_node_statistics(node: Node, **statistics: object) -> None:
    """Push a statistics update through the node's normal event handler."""
    node.handle_statistics_updated(
        Event(
            "statistics updated",
            {
                "source": "node",
                "event": "statistics updated",
                "nodeId": node.node_id,
                "statistics": {
                    "commandsTX": 0,
                    "commandsRX": 0,
                    "commandsDroppedTX": 0,
                    "commandsDroppedRX": 0,
                    "timeoutResponse": 0,
                    **statistics,
                },
            },
        )
    )


async def test_describe_link_health_reports_each_counter(
    zwave_js_lock: ZWaveJSLock,
    lock_schlage_be469: Node,
) -> None:
    """Each counter is quoted on its own rather than folded into a ratio."""
    _set_node_statistics(
        lock_schlage_be469,
        commandsTX=256,
        commandsDroppedTX=4,
        timeoutResponse=126,
        rtt=1072.1,
    )

    description = zwave_js_lock.describe_link_health()

    assert description is not None
    assert "256 commands reached this lock" in description
    assert "4 could not be sent at all" in description
    assert "126 read requests went unanswered" in description
    # An exponential moving average, so it must not read as a single sample.
    assert "recent round trips averaged 1072 ms" in description


async def test_describe_link_health_reports_unsendable_commands_alone(
    zwave_js_lock: ZWaveJSLock,
    lock_schlage_be469: Node,
) -> None:
    """
    A lock that is out of range never increments commandsTX, so keying off it
    alone would stay silent exactly when the link is worst.
    """
    _set_node_statistics(lock_schlage_be469, commandsTX=0, commandsDroppedTX=20)

    description = zwave_js_lock.describe_link_health()

    assert description is not None
    assert "20 could not be sent at all" in description


async def test_describe_link_health_omits_round_trip_when_unknown(
    zwave_js_lock: ZWaveJSLock,
    lock_schlage_be469: Node,
) -> None:
    """A node that has not reported a round trip still describes its counters."""
    _set_node_statistics(lock_schlage_be469, commandsTX=10, timeoutResponse=1)

    description = zwave_js_lock.describe_link_health()

    assert description is not None
    assert "10 commands reached this lock" in description
    assert "round trips" not in description


async def test_describe_link_health_none_without_traffic(
    zwave_js_lock: ZWaveJSLock,
    lock_schlage_be469: Node,
) -> None:
    """No traffic either way means there is nothing truthful to report."""
    _set_node_statistics(lock_schlage_be469, commandsTX=0, commandsDroppedTX=0)

    assert zwave_js_lock.describe_link_health() is None


async def test_describe_link_health_none_when_node_unresolvable(
    zwave_js_lock: ZWaveJSLock,
) -> None:
    """
    An unresolvable node must not abort the suspension it is describing: this
    runs before _suspend_slot, outside the tick's own error handling.
    """
    with patch.object(
        type(zwave_js_lock),
        "node",
        new_callable=PropertyMock,
        side_effect=LockDisconnected("zwave_js entry reloading"),
    ):
        assert zwave_js_lock.describe_link_health() is None


async def test_node_raises_lock_disconnected_when_entry_not_loaded(
    hass: HomeAssistant,
    zwave_js_lock: ZWaveJSLock,
    zwave_integration: MockConfigEntry,
) -> None:
    """Node resolution while the zwave_js entry is down maps to LockDisconnected.

    Home Assistant's async_get_node_from_entity_id raises a raw ValueError
    when the zwave_js config entry is not loaded (issue #1321). The provider
    must translate that into LockDisconnected so the base class routes it to
    the degraded-setup/retry path instead of dropping the lock.
    """
    await hass.config_entries.async_unload(zwave_integration.entry_id)
    await hass.async_block_till_done()

    with pytest.raises(LockDisconnected):
        _ = zwave_js_lock.node


async def test_setup_is_idempotent(
    hass: HomeAssistant,
    zwave_js_lock: ZWaveJSLock,
    lock_code_manager_config_entry: MockConfigEntry,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """Test that async_setup clears old listeners before re-registering."""
    await zwave_js_lock.async_setup(lock_code_manager_config_entry)
    assert len(zwave_js_lock._listeners) >= 1
    count_after_first = len(zwave_js_lock._listeners)

    # Call again -- should not accumulate listeners.
    await zwave_js_lock.async_setup(lock_code_manager_config_entry)
    assert len(zwave_js_lock._listeners) == count_after_first


# Connection tests


async def test_is_integration_connected_when_loaded(
    hass: HomeAssistant,
    zwave_js_lock: ZWaveJSLock,
    zwave_integration: MockConfigEntry,
) -> None:
    """Test connection is up when config entry is loaded and client connected."""
    assert zwave_integration.state == ConfigEntryState.LOADED
    assert await zwave_js_lock.async_is_integration_connected() is True


async def test_is_integration_not_connected_when_not_loaded(
    hass: HomeAssistant,
    zwave_js_lock: ZWaveJSLock,
    zwave_integration: MockConfigEntry,
) -> None:
    """Test connection is down when config entry not loaded."""
    await hass.config_entries.async_unload(zwave_integration.entry_id)
    await hass.async_block_till_done()

    assert zwave_integration.state != ConfigEntryState.LOADED
    assert await zwave_js_lock.async_is_integration_connected() is False


# Setup/unload tests


async def test_setup_registers_event_listener(
    hass: HomeAssistant,
    zwave_js_lock: ZWaveJSLock,
    zwave_integration: MockConfigEntry,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """Test that setup registers an event listener for Z-Wave JS events."""
    lcm_entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_LOCKS: []}, subentries_data=user_subentries({})
    )
    lcm_entry.add_to_hass(hass)

    assert len(zwave_js_lock._listeners) == 0

    await zwave_js_lock.async_setup_internal(
        lcm_entry, _Coordinator(ProviderPort(zwave_js_lock))
    )

    assert len(zwave_js_lock._listeners) == 1

    await zwave_js_lock.async_unload(False)

    assert len(zwave_js_lock._listeners) == 0


async def test_unload_cleans_up_push_subscription(
    hass: HomeAssistant,
    zwave_js_lock: ZWaveJSLock,
    zwave_integration: MockConfigEntry,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """Test that unload cleans up push subscriptions."""
    lcm_entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_LOCKS: []}, subentries_data=user_subentries({})
    )
    lcm_entry.add_to_hass(hass)
    await zwave_js_lock.async_setup_internal(
        lcm_entry, _Coordinator(ProviderPort(zwave_js_lock))
    )

    zwave_js_lock.subscribe_push_updates()
    assert zwave_js_lock._push_unsubs

    await zwave_js_lock.async_unload(False)
    assert not zwave_js_lock._push_unsubs


# Hard refresh tests


async def test_hard_refresh_codes_calls_access_control(
    hass: HomeAssistant,
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    Test that async_hard_refresh_codes refreshes both users and credentials from the lock.

    The non-cached methods (get_users and get_all_credentials) are called to force a
    fresh read from the device, bypassing any cached state. The result is then projected
    through the base class async_get_usercodes which calls the cached reads.
    """
    lcm_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_LOCKS: [zwave_js_lock.lock.entity_id]},
        subentries_data=user_subentries(
            {"1": {CONF_NAME: "User 1"}, "2": {CONF_NAME: "User 2"}}
        ),
    )
    lcm_entry.add_to_hass(hass)

    codes = await zwave_js_lock.async_hard_refresh_codes()

    mock_access_control.get_users.assert_called_once()
    mock_access_control.get_all_credentials.assert_called_once()
    assert isinstance(codes, dict)
    # Managed slots 1 and 2 are present (empty since mock returns no users)
    assert 1 in codes
    assert 2 in codes


async def test_hard_refresh_codes_scoped_reads_only_those_slots(
    hass: HomeAssistant,
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """Given slots, the refresh re-reads one credential per slot and nothing else.

    The projection stays unscoped: every managed slot is still in the
    answer, so the coordinator can replace its data with it (issue #1549).
    Slot 99 is managed but the fixture device knows nothing about it, so
    only the unscoped projection can put it there.
    """
    lcm_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_LOCKS: [zwave_js_lock.lock.entity_id]},
        subentries_data=user_subentries(
            {"1": {CONF_NAME: "User 1"}, "99": {CONF_NAME: "User 99"}}
        ),
    )
    lcm_entry.add_to_hass(hass)

    codes = await zwave_js_lock.async_hard_refresh_codes({3, 5})

    mock_access_control.get_users.assert_not_called()
    mock_access_control.get_all_credentials.assert_not_called()
    assert {
        call.args for call in mock_access_control.get_credential.await_args_list
    } == {(UserCredentialType.PIN_CODE, 3), (UserCredentialType.PIN_CODE, 5)}
    assert 1 in codes
    assert codes[99] == SlotCredential.empty()


async def test_hard_refresh_codes_scoped_maps_transport_error_to_lock_disconnected(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """A single-slot re-read that fails surfaces the same way as the walk."""
    mock_access_control.get_credential.side_effect = FailedZWaveCommand(
        "cmd", 1, "node gone"
    )

    with pytest.raises(LockDisconnected, match="hard refresh failed"):
        await zwave_js_lock.async_hard_refresh_codes({3})


async def test_hard_refresh_codes_maps_transport_error_to_lock_disconnected(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """Z-Wave transport failure during hard refresh surfaces as LockDisconnected."""
    mock_access_control.get_users.side_effect = FailedZWaveCommand(
        "cmd", 1, "node gone"
    )

    with pytest.raises(LockDisconnected, match="hard refresh failed"):
        await zwave_js_lock.async_hard_refresh_codes()


async def test_hard_refresh_codes_maps_ha_error_to_operation_failed(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """A reachable-but-rejected hard refresh surfaces as LockOperationFailed."""
    mock_access_control.get_users.side_effect = HomeAssistantError("rejected")

    with pytest.raises(LockOperationFailed, match="hard refresh failed"):
        await zwave_js_lock.async_hard_refresh_codes()


# Base orchestration integration tests


async def test_async_get_usercodes_overlays_pin_credentials(
    hass: HomeAssistant,
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    Test that async_get_usercodes projects Personal Identification Number credentials onto slot keys.

    When the lock has a user with a PIN credential at slot 1, the result maps slot 1
    to the readable credential value.

    Slot 3 stands in for the unoccupied managed slot because the fixture
    reports it ``userIdStatus=AVAILABLE``; a readable credential on slot 1
    already outranks the User Code CC occupancy fallback.
    """
    lcm_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_LOCKS: [zwave_js_lock.lock.entity_id]},
        subentries_data=user_subentries(
            {"1": {CONF_NAME: "User 1"}, "3": {CONF_NAME: "User 3"}}
        ),
    )
    lcm_entry.add_to_hass(hass)
    mock_access_control.get_users_cached.return_value = [
        UserData(
            user_id=1,
            active=True,
            user_type=UserCredentialUserType.GENERAL,
            user_name="alice",
        ),
    ]
    mock_access_control.get_all_credentials_cached.return_value = [
        CredentialData(
            user_id=1,
            type=UserCredentialType.PIN_CODE,
            slot=1,
            data="9999",
        ),
    ]

    codes = await zwave_js_lock.async_get_usercodes()

    assert codes[1] == SlotCredential.known("9999")
    assert codes[3] == SlotCredential.empty()


async def test_async_get_usercodes_reports_occupied_uc_slot_as_unreadable(
    hass: HomeAssistant,
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    Regression test for issue #1397: an occupied slot must not project to empty.

    When a lock reports ``userIdStatus`` occupied but withholds the code
    value, node-zwave-js's User Code CC adapter omits the credential from
    ``get_all_credentials`` entirely. Projecting that to ``empty()`` tells
    the sync layer the write definitively did not land, which drives a
    non-converging write/verify loop until the circuit breaker suspends the
    slot -- even though the Personal Identification Number works on the
    keypad.

    Occupancy comes from ``userIdStatus``; only the *value* is unknown, so
    the slot must project to ``unreadable()``. The fixture reports slot 2
    ENABLED, and the unified read here returns the user without any
    credential.
    """
    lcm_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_LOCKS: [zwave_js_lock.lock.entity_id]},
        subentries_data=user_subentries(
            {"2": {CONF_NAME: "User 2"}, "3": {CONF_NAME: "User 3"}}
        ),
    )
    lcm_entry.add_to_hass(hass)
    mock_access_control.get_users_cached.return_value = [
        UserData(
            user_id=2,
            active=True,
            user_type=UserCredentialUserType.GENERAL,
            user_name="lcm:2:weshley",
        ),
    ]
    mock_access_control.get_all_credentials_cached.return_value = []

    codes = await zwave_js_lock.async_get_usercodes()

    assert codes[2] == SlotCredential.unreadable()
    # Slot 3 is AVAILABLE on the lock, so a cleared slot still reads empty --
    # otherwise a clear could never confirm.
    assert codes[3] == SlotCredential.empty()


async def test_async_get_usercodes_reports_occupied_slot_with_no_user_as_unreadable(
    hass: HomeAssistant,
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    An occupied User Code CC slot surfaces even when the unified read reports no user.

    The User Code CC adapter can omit the implicit user as well as the
    credential when the value is withheld. The fallback works off the slot
    projection rather than the user list precisely so it does not depend on
    a user surviving that read.
    """
    lcm_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_LOCKS: [zwave_js_lock.lock.entity_id]},
        subentries_data=user_subentries(
            {"1": {CONF_NAME: "User 1"}, "3": {CONF_NAME: "User 3"}}
        ),
    )
    lcm_entry.add_to_hass(hass)
    mock_access_control.get_users_cached.return_value = []
    mock_access_control.get_all_credentials_cached.return_value = []

    codes = await zwave_js_lock.async_get_usercodes()

    assert codes[1] == SlotCredential.unreadable()
    assert codes[3] == SlotCredential.empty()


async def test_async_get_usercodes_readable_credential_outranks_uc_occupancy(
    hass: HomeAssistant,
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    The unified credential wins over the User Code CC occupancy fallback.

    The fallback only fills the gap where no credential of the requested
    type came back. A slot that reports both must keep the readable value,
    or every occupied slot on a healthy lock would regress to unreadable
    and stop reconciling against the configured Personal Identification
    Number.
    """
    lcm_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_LOCKS: [zwave_js_lock.lock.entity_id]},
        subentries_data=user_subentries(
            {"1": {CONF_NAME: "User 1"}, "2": {CONF_NAME: "User 2"}}
        ),
    )
    lcm_entry.add_to_hass(hass)
    mock_access_control.get_users_cached.return_value = [
        UserData(
            user_id=1,
            active=True,
            user_type=UserCredentialUserType.GENERAL,
            user_name="alice",
        ),
        UserData(
            user_id=2,
            active=True,
            user_type=UserCredentialUserType.GENERAL,
            user_name="bob",
        ),
    ]
    mock_access_control.get_all_credentials_cached.return_value = [
        CredentialData(
            user_id=1,
            type=UserCredentialType.PIN_CODE,
            slot=1,
            data="9999",
        ),
        CredentialData(
            user_id=2,
            type=UserCredentialType.PIN_CODE,
            slot=2,
            data="1234",
        ),
    ]

    codes = await zwave_js_lock.async_get_usercodes()

    assert codes[1] == SlotCredential.known("9999")
    assert codes[2] == SlotCredential.known("1234")


async def test_async_get_usercodes_skips_uc_occupancy_without_user_code_cc(
    hass: HomeAssistant,
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    A pure User Credential CC lock never consults the User Code CC value database.

    Such a lock reports its own credentials natively, so an empty slot is
    genuinely empty. Reading occupancy from User Code CC values that the
    node does not even advertise would invent occupancy from stale or
    unrelated cache entries -- despite the fixture reporting slots 1 and 2
    ENABLED, both must stay empty here.
    """
    lcm_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_LOCKS: [zwave_js_lock.lock.entity_id]},
        subentries_data=user_subentries(
            {"1": {CONF_NAME: "User 1"}, "2": {CONF_NAME: "User 2"}}
        ),
    )
    lcm_entry.add_to_hass(hass)
    mock_access_control.get_users_cached.return_value = []
    mock_access_control.get_all_credentials_cached.return_value = []

    with patch.object(ZWaveJSLock, "_node_advertises_user_code_cc", return_value=False):
        codes = await zwave_js_lock.async_get_usercodes()

    assert codes[1] == SlotCredential.empty()
    assert codes[2] == SlotCredential.empty()


async def test_async_set_usercode_calls_primitives(
    hass: HomeAssistant,
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
    zwave_integration: MockConfigEntry,
) -> None:
    """
    Test that async_set_usercode drives the base User->Credential orchestration.

    With supports_native_users=True and the connection up, the base class runs
    async_set_user (to create or update the user) then async_set_credential (to write
    the Personal Identification Number), both delegating to lock_helpers.
    """
    lcm_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_LOCKS: [zwave_js_lock.lock.entity_id]},
        subentries_data=user_subentries({"1": {CONF_NAME: "User 1"}}),
    )
    lcm_entry.add_to_hass(hass)

    # Disable the operation delay so the test does not wait
    zwave_js_lock._min_operation_delay = 0.0
    mock_access_control.get_user_cached.return_value = None

    result = await zwave_js_lock.async_set_usercode(1, "5678", name="alice")

    assert result is WriteResult.CONFIRMED
    mock_lock_helpers["async_set_user"].assert_called_once()
    mock_lock_helpers["async_set_credential"].assert_called_once()
    # Verify the credential call carries the right Personal Identification Number and slot
    call_args = mock_lock_helpers["async_set_credential"].call_args
    assert call_args.args[1] == 1  # user_id from set_user result
    assert call_args.args[2] == UserCredentialType.PIN_CODE
    assert call_args.args[3] == "5678"
    assert call_args.kwargs["credential_slot"] == 1


async def test_async_clear_usercode_calls_delete_primitives(
    hass: HomeAssistant,
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
    zwave_integration: MockConfigEntry,
) -> None:
    """
    Test that async_clear_usercode deletes only the credential.

    With supports_native_users=True the base class resolves the credential
    owner from async_get_users and calls async_delete_credential. The user
    record is now an LCM-managed slot anchor (per the user-tag idempotency
    design) and survives PIN clear cycles -- teardown happens only via
    async_release_managed_slot when the slot itself is removed from LCM.
    """
    lcm_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_LOCKS: [zwave_js_lock.lock.entity_id]},
        subentries_data=user_subentries({"1": {CONF_NAME: "User 1"}}),
    )
    lcm_entry.add_to_hass(hass)

    zwave_js_lock._min_operation_delay = 0.0
    # Seed the lock with LCM's tagged user owning one PIN at slot 1
    mock_access_control.get_users_cached.return_value = [
        UserData(
            user_id=1,
            active=True,
            user_type=UserCredentialUserType.GENERAL,
            user_name="lcm:1:alice",
        ),
    ]
    mock_access_control.get_all_credentials_cached.return_value = [
        CredentialData(
            user_id=1,
            type=UserCredentialType.PIN_CODE,
            slot=1,
            data="5678",
        ),
    ]

    result = await zwave_js_lock.async_clear_usercode(1)

    assert result is True
    mock_lock_helpers["async_delete_credential"].assert_called_once()
    mock_lock_helpers["async_delete_user"].assert_not_called()


# Device availability tests


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (NodeStatus.ALIVE, True),
        (NodeStatus.ASLEEP, True),
        (NodeStatus.UNKNOWN, True),
        (NodeStatus.DEAD, False),
    ],
)
async def test_is_device_available_by_status(
    zwave_js_lock: ZWaveJSLock,
    lock_schlage_be469: Node,
    status: NodeStatus,
    expected: bool,
) -> None:
    """Test async_is_device_available for each node status."""
    with patch.object(
        type(lock_schlage_be469),
        "status",
        new_callable=lambda: property(lambda self: status),
    ):
        assert await zwave_js_lock.async_is_device_available() is expected


async def test_is_device_available_returns_false_on_exception(
    hass: HomeAssistant,
    zwave_js_lock: ZWaveJSLock,
    zwave_integration: MockConfigEntry,
) -> None:
    """Test that async_is_device_available returns False when node access raises."""

    def raise_error(self):
        raise RuntimeError("node gone")

    with patch.object(
        type(zwave_js_lock),
        "node",
        new_callable=lambda: property(raise_error),
    ):
        assert await zwave_js_lock.async_is_device_available() is False


# Credential API tests (Option B: readable PINs via node.access_control)


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ("1234", SlotCredential.known("1234")),
        (b"1234", SlotCredential.known("1234")),
        (None, SlotCredential.unreadable()),
        ("", SlotCredential.unreadable()),
        # Masked/withheld codes carry no usable value -> unreadable, NOT
        # known("****") (which would surface a wrong PIN and never reconcile).
        ("****", SlotCredential.unreadable()),
        ("**********", SlotCredential.unreadable()),
    ],
    ids=["known_str", "known_bytes", "none", "empty", "masked", "masked_long"],
)
async def test_pin_state_projects_masked_codes_as_unreadable(
    zwave_js_lock: ZWaveJSLock,
    data: str | bytes | None,
    expected: SlotCredential,
) -> None:
    """The unified read projection maps masked/withheld codes to unreadable.

    A masked code read through the unified access-control path must not be
    mistaken for a readable PIN (issue #1251 working-capability variant).
    """
    assert zwave_js_lock._pin_state(data) == expected


async def test_async_get_users_returns_all_mappable_credential_types(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    async_get_users returns every credential type the domain represents.

    The base orchestration filters to Personal Identification Number at
    the slot-projection layer via ``user.pin_credentials``, so the
    provider stores RFID/NFC/etc. alongside PINs rather than dropping
    them up front. Readable Personal Identification Number data becomes
    SlotCredential.known; non-PIN data is opaque to the integration so
    those credentials surface as SlotCredential.unreadable.
    """
    mock_access_control.get_users_cached.return_value = [
        UserData(
            user_id=1,
            active=True,
            user_type=UserCredentialUserType.GENERAL,
            user_name="alice",
        ),
        UserData(
            user_id=2,
            active=True,
            user_type=UserCredentialUserType.GENERAL,
            user_name=None,
        ),
        # User with no credentials at all -> projects to an empty list.
        UserData(
            user_id=3,
            active=True,
            user_type=UserCredentialUserType.GENERAL,
            user_name="carol",
        ),
    ]
    mock_access_control.get_all_credentials_cached.return_value = [
        CredentialData(
            user_id=1,
            type=UserCredentialType.PIN_CODE,
            slot=1,
            data="1234",
        ),
        CredentialData(
            user_id=2,
            type=UserCredentialType.PIN_CODE,
            slot=2,
            data=None,
        ),
        # Non-PIN credential — now retained alongside the PIN, surfaced
        # as unreadable so direct callers see it without exposing an
        # opaque tag identifier to the slot-projection layer.
        CredentialData(
            user_id=1,
            type=UserCredentialType.RFID_CODE,
            slot=1,
            data="AABB",
        ),
        # Z-Wave type with no domain equivalent — dropped.
        CredentialData(
            user_id=1,
            type=UserCredentialType.BLE,
            slot=2,
            data="raw",
        ),
    ]

    users = await zwave_js_lock.async_get_users()

    assert len(users) == 3
    user3 = next(u for u in users if u.user_id == 3)
    assert user3.credentials == []

    user1 = next(u for u in users if u.user_id == 1)
    assert user1.name == "alice"
    # PIN_CODE -> CredentialType.PIN (known), RFID_CODE -> CredentialType.RFID
    # (unreadable, opaque tag), BLE dropped.
    assert user1.credentials == [
        Credential(
            type=CredentialType.PIN,
            slot=1,
            state=SlotCredential.known("1234"),
        ),
        Credential(
            type=CredentialType.RFID,
            slot=1,
            state=SlotCredential.unreadable(),
        ),
    ]
    # And pin_credentials still surfaces only the PIN so the base
    # orchestration's slot projection is unaffected.
    assert user1.pin_credentials == [
        Credential(
            type=CredentialType.PIN,
            slot=1,
            state=SlotCredential.known("1234"),
        ),
    ]

    user2 = next(u for u in users if u.user_id == 2)
    assert user2.credentials == [
        Credential(
            type=CredentialType.PIN,
            slot=2,
            state=SlotCredential.unreadable(),
        ),
    ]


async def test_async_get_users_drops_orphan_credentials(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    A credential whose user_id is not in the users list is silently dropped.

    This is the Z-Wave equivalent of a stale credential row that lost its
    owner; surfacing it under a synthetic user would invent state, so the
    safer projection is to ignore it and let the next hard refresh clean
    things up.
    """
    mock_access_control.get_users_cached.return_value = [
        UserData(
            user_id=1,
            active=True,
            user_type=UserCredentialUserType.GENERAL,
            user_name="alice",
        ),
    ]
    mock_access_control.get_all_credentials_cached.return_value = [
        CredentialData(
            user_id=1,
            type=UserCredentialType.PIN_CODE,
            slot=1,
            data="1234",
        ),
        # Orphan: no matching user record.
        CredentialData(
            user_id=99,
            type=UserCredentialType.PIN_CODE,
            slot=2,
            data="9999",
        ),
    ]

    users = await zwave_js_lock.async_get_users()
    assert len(users) == 1
    assert users[0].user_id == 1
    assert len(users[0].credentials) == 1


async def test_async_get_capabilities_maps_lock_helpers_response(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    Test async_get_capabilities maps the lock_helpers response to LockCapabilities.

    The raw dict from async_get_credential_capabilities is projected to the
    domain LockCapabilities type, pulling the Personal Identification Number
    entry from supported_credential_types.
    """
    pin_type_str = lock_helpers.CREDENTIAL_TYPE_MAP[UserCredentialType.PIN_CODE]
    mock_lock_helpers["async_get_credential_capabilities"].return_value = {
        "supports_user_management": True,
        "max_users": 30,
        "supported_user_types": [],
        "max_user_name_length": 10,
        "supported_credential_rules": [],
        "supported_credential_types": {
            pin_type_str: {
                "num_slots": 30,
                "min_length": 4,
                "max_length": 8,
                "supports_learn": False,
            }
        },
    }

    caps = await zwave_js_lock.async_get_capabilities()

    assert caps == LockCapabilities(
        supports_user_management=True,
        max_users=30,
        credential_types={
            CredentialType.PIN: CredentialTypeCapability(
                num_slots=30,
                min_length=4,
                max_length=8,
                supports_learn=False,
            )
        },
        max_user_name_length=10,
    )


def _user_code_caps(num_slots: int) -> dict:
    """
    Return a User Code CC capabilities response with the given slot count.

    ``num_slots=0`` is the degenerate interview-incomplete shape from issue
    #1298; a positive count is the recovered/healthy shape. Everything else
    matches what the driver reports for a User Code CC dispatch (no user
    management, spec-default 4-10 code length).
    """
    pin_type_str = lock_helpers.CREDENTIAL_TYPE_MAP[UserCredentialType.PIN_CODE]
    return {
        "supports_user_management": False,
        "max_users": 0,
        "supported_user_types": [],
        "max_user_name_length": 0,
        "supported_credential_rules": [],
        "supported_credential_types": {
            pin_type_str: {
                "num_slots": num_slots,
                "min_length": 4,
                "max_length": 10,
                "supports_learn": False,
            }
        },
    }


async def test_async_get_capabilities_zero_slots_recovery_query_failure_still_raises(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    A failed recovery query falls through to the actionable structural error.

    The ``getUsersCount`` device query is best-effort: when it fails (node
    unreachable, command error), the provider raises the same actionable error
    without re-reading capabilities.
    """
    mock_lock_helpers[
        "async_get_credential_capabilities"
    ].return_value = _user_code_caps(num_slots=0)
    invoke = AsyncMock(side_effect=FailedZWaveCommand("cmd", 1, "node asleep"))
    with patch.object(zwave_js_lock.node.endpoints[0], "async_invoke_cc_api", invoke):
        with pytest.raises(
            LockCodeManagerProviderError, match="no usable PIN slots"
        ) as raised:
            await zwave_js_lock.async_get_capabilities()

    # The lock went unasked, so it may only need waking: the capacity check
    # must skip it, not refuse it as unable to hold PINs.
    assert not isinstance(raised.value, LockCannotHoldPins)

    assert mock_lock_helpers["async_get_credential_capabilities"].await_count == 1


async def test_async_get_capabilities_zero_slots_after_an_answer_cannot_hold_pins(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    Zero slots after the lock answered the recovery query is final.

    The lock was reached and still reports no slots, so waiting will not
    change it, and the capacity check refuses it with this message.
    """
    mock_lock_helpers[
        "async_get_credential_capabilities"
    ].return_value = _user_code_caps(num_slots=0)
    invoke = AsyncMock()
    with patch.object(zwave_js_lock.node.endpoints[0], "async_invoke_cc_api", invoke):
        with pytest.raises(LockCannotHoldPins, match="no usable PIN slots"):
            await zwave_js_lock.async_get_capabilities()

    invoke.assert_awaited_once()


async def test_recover_user_code_slot_count_returns_false_without_root_endpoint(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
) -> None:
    """The recovery query is skipped (not attempted) when endpoint 0 is missing.

    ``.get()`` is used instead of a direct index lookup specifically so a
    node model missing its root endpoint degrades to "recovery
    unavailable" rather than raising a KeyError that would escape every
    typed handler and get the lock dropped. No device query should be
    attempted in that case.
    """
    original_endpoint = zwave_js_lock.node.endpoints[0]
    invoke = AsyncMock()
    with (
        patch.object(original_endpoint, "async_invoke_cc_api", invoke),
        patch.object(zwave_js_lock.node, "endpoints", {}),
    ):
        result = await zwave_js_lock._async_recover_user_code_slot_count()

    assert result is False
    invoke.assert_not_called()


def _caps_with_types(types: dict) -> dict:
    """Return raw capabilities advertising exactly ``types``."""
    return {
        "supports_user_management": True,
        "max_users": 0,
        "supported_user_types": [],
        "max_user_name_length": 0,
        "supported_credential_rules": [],
        "supported_credential_types": types,
    }


async def test_async_get_capabilities_no_pin_type_says_to_re_interview(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    A lock the driver lists with no PIN type at all is told to re-interview.

    Regression for #1936: the driver lists no credential types for a User
    Credential CC lock whose interview never read them, and then fails
    every PIN read with ZW0322 before reaching the lock. The error has to
    be one the capacity check surfaces, not one it skips like a lock that
    is asleep.
    """
    mock_lock_helpers[
        "async_get_credential_capabilities"
    ].return_value = _caps_with_types({})

    with pytest.raises(LockCannotHoldPins, match="Re-interview the lock") as raised:
        await zwave_js_lock.async_get_capabilities()

    # A re-interview may show PINs it already holds, so a release still waits.
    assert not isinstance(raised.value, LockHasNoPinType)


_PASSWORD_ONLY = {
    lock_helpers.CREDENTIAL_TYPE_MAP[UserCredentialType.PASSWORD]: {
        "num_slots": 250,
        "min_length": 4,
        "max_length": 10,
        "supports_learn": False,
    }
}


async def test_a_user_code_lock_listed_as_passwords_is_managed_as_pins(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    Regression for #1936: a User Code lock's password slots are its PIN slots.

    The driver lists a User Code Command Class lock's one credential type as
    password when the lock reports letters among its characters. Those are
    the slots a PIN goes in, so they are reported as PIN capacity and every
    read and write uses the password type.
    """
    mock_lock_helpers[
        "async_get_credential_capabilities"
    ].return_value = _caps_with_types(_PASSWORD_ONLY)

    caps = await zwave_js_lock.async_get_capabilities()

    assert caps.bounded_slot_count(CredentialType.PIN) == 250
    assert zwave_js_lock._pin_type is UserCredentialType.PASSWORD


async def test_a_fresh_provider_reads_a_password_lock_as_pins(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    A provider that never asked for capabilities still files PINs right.

    Allocation reads a lock through a provider it builds for the read, so
    the type is looked up on first use, not only at setup.
    """
    mock_lock_helpers[
        "async_get_credential_capabilities"
    ].return_value = _caps_with_types(_PASSWORD_ONLY)
    mock_access_control.get_users_cached.return_value = [
        UserData(
            user_id=3,
            active=True,
            user_type=UserCredentialUserType.GENERAL,
            user_name=None,
        )
    ]
    mock_access_control.get_all_credentials_cached.return_value = [
        CredentialData(user_id=3, type=UserCredentialType.PASSWORD, slot=3, data="4321")
    ]

    await zwave_js_lock.async_hard_refresh_codes([3])
    users = await zwave_js_lock.async_get_users()

    mock_access_control.get_credential.assert_awaited_once_with(
        UserCredentialType.PASSWORD, 3
    )
    [credential] = users[0].credentials
    assert credential.type is CredentialType.PIN
    assert credential.state == SlotCredential.known("4321")


async def test_passwords_on_a_user_credential_lock_are_not_pins(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    A lock with User Credential Command Class lists passwords for real.

    There a password is its own credential type, not the driver's label for
    PIN slots, so a lock listing only passwords has no PINs to manage.
    """
    mock_lock_helpers[
        "async_get_credential_capabilities"
    ].return_value = _caps_with_types(_PASSWORD_ONLY)
    user_credential = MagicMock(id=0x83)
    with patch.object(
        type(zwave_js_lock.node),
        "command_classes",
        new_callable=PropertyMock,
        return_value=[*zwave_js_lock.node.command_classes, user_credential],
    ):
        with pytest.raises(LockHasNoPinType, match="password"):
            await zwave_js_lock.async_get_capabilities()


async def test_async_get_capabilities_other_types_only_is_not_told_to_re_interview(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    A lock with cards but no PINs is told so, not sent to re-interview.

    Listing other credential types means the interview read them: nothing
    is missing, the lock just has no PIN to manage.
    """
    mock_lock_helpers[
        "async_get_credential_capabilities"
    ].return_value = _caps_with_types(
        {
            "rfid_code": {
                "num_slots": 30,
                "min_length": 4,
                "max_length": 10,
                "supports_learn": False,
            }
        }
    )

    with pytest.raises(LockHasNoPinType) as raised:
        await zwave_js_lock.async_get_capabilities()

    assert "does not advertise PIN credential support" in str(raised.value)
    assert "rfid_code" in str(raised.value)
    assert "re-interview" not in str(raised.value).lower()


_ZERO_PIN = {
    _PIN_TYPE_STR: {
        "num_slots": 0,
        "min_length": 4,
        "max_length": 10,
        "supports_learn": False,
    }
}


@pytest.mark.parametrize(
    ("types", "recovered", "raised", "pin_unsupported"),
    [
        # Only other credential types: no PINs on the lock, nothing to clear.
        (
            {
                "rfid_code": {
                    "num_slots": 30,
                    "min_length": 4,
                    "max_length": 10,
                    "supports_learn": False,
                }
            },
            True,
            LockHasNoPinType,
            True,
        ),
        # No types listed: the interview is incomplete, it may hold codes.
        ({}, True, LockCannotHoldPins, False),
        # Zero PIN slots after the lock answered: it may hold codes.
        (_ZERO_PIN, True, LockCannotHoldPins, False),
        # Zero PIN slots and the lock unreached: it may hold codes.
        (_ZERO_PIN, False, LockCodeManagerProviderError, False),
    ],
)
async def test_failed_setup_marks_pin_unsupported_only_without_a_pin_type(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
    types: dict,
    recovered: bool,
    raised: type[Exception],
    pin_unsupported: bool,
) -> None:
    """
    Setup sets ``pin_unsupported`` only for a lock that has no PIN type.

    The provider raises for a lock without PINs instead of returning empty
    capabilities, so the base flag is set from the error. Left False there,
    removing a slot would wait on a clear that can never be sent. Set for a
    lock whose view a re-interview may change, it would skip clearing PINs
    the lock may still hold. It starts True to show a stale flag from an
    earlier probe is replaced, not kept.
    """
    mock_lock_helpers[
        "async_get_credential_capabilities"
    ].return_value = _caps_with_types(types)
    zwave_js_lock.pin_unsupported = True

    with (
        patch.object(
            zwave_js_lock,
            "_async_recover_user_code_slot_count",
            AsyncMock(return_value=recovered),
        ),
        pytest.raises(LockCodeManagerProviderError) as error,
    ):
        await zwave_js_lock._run_provider_setup_bounded(MagicMock())

    assert type(error.value) is raised
    assert zwave_js_lock.pin_unsupported is pin_unsupported


async def test_a_cancelled_capability_probe_does_not_keep_a_stale_pin_unsupported(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    Setup's deadline cancelling the probe still clears a stale flag.

    Cancellation is not an ``Exception``, so only resetting the flag before
    the probe covers it. Left True, a release would skip clearing PINs the
    lock may hold.
    """
    mock_lock_helpers[
        "async_get_credential_capabilities"
    ].side_effect = asyncio.CancelledError
    zwave_js_lock.pin_unsupported = True

    with pytest.raises(asyncio.CancelledError):
        await zwave_js_lock._run_provider_setup_bounded(MagicMock())

    assert zwave_js_lock.pin_unsupported is False


# Write primitive tests (Task 2)


async def test_async_set_user_returns_created_when_no_tagged_user_exists(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    ``async_set_user`` reports ``created=True`` and allocates a new user_id.

    With no existing tagged user for slot 5 (and no legacy adoption
    target), the provider delegates to the upstream helper with
    ``user_id=None`` so Z-Wave finds the first free user_id. The
    returned ``user_id`` carries the allocated value.
    """
    mock_access_control.get_users_cached.return_value = []
    mock_access_control.get_all_credentials_cached.return_value = []
    mock_lock_helpers["async_set_user"].return_value = {"user_id": 12}

    user = User(user_id=5, name="lcm:5:alice", active=True)
    result = await zwave_js_lock.async_set_user(user)

    assert result == SetUserResult(user_id=12, created=True)
    mock_lock_helpers["async_set_user"].assert_called_once_with(
        zwave_js_lock.node,
        user_id=None,
        user_name="lcm:5:alice",
        active=True,
    )


async def test_async_set_user_returns_not_created_when_tagged_user_exists(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    ``async_set_user`` reports ``created=False`` when a tagged user already exists.

    Seeds a lock user at ``user_id=17`` whose name carries the
    ``lcm:3:`` tag; the provider must discover it via the tag (NOT via
    ``user_id == slot``) and dispatch an UPDATE to that user_id, not a
    CREATE.
    """
    mock_access_control.get_users_cached.return_value = [
        UserData(
            user_id=17,
            active=True,
            user_type=UserCredentialUserType.GENERAL,
            user_name="lcm:3:bob",
        ),
    ]
    mock_access_control.get_all_credentials_cached.return_value = []
    mock_lock_helpers["async_set_user"].return_value = {"user_id": 17}

    user = User(user_id=3, name="lcm:3:bob", active=True)
    result = await zwave_js_lock.async_set_user(user)

    assert result == SetUserResult(user_id=17, created=False)
    mock_lock_helpers["async_set_user"].assert_called_once_with(
        zwave_js_lock.node,
        user_id=17,
        user_name="lcm:3:bob",
        active=True,
    )


async def test_async_set_user_adopts_legacy_user_at_user_id_equals_slot(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    Pre-PR-C upgrade path: adopt an untagged user at ``user_id == slot``.

    Pre-PR-C LCM pinned ``user_id`` to the LCM slot. On the first
    write after upgrade, the new code must find that legacy user (it
    has no tag, but it sits at the old invariant) and UPDATE it rather
    than CREATE a second user, preserving the existing PIN credential.
    """
    mock_access_control.get_users_cached.return_value = [
        UserData(
            user_id=4,  # legacy user_id == LCM slot
            active=True,
            user_type=UserCredentialUserType.GENERAL,
            user_name="Carol",  # untagged
        ),
    ]
    mock_access_control.get_all_credentials_cached.return_value = [
        CredentialData(
            user_id=4,
            type=UserCredentialType.PIN_CODE,
            slot=4,  # legacy credential.slot == LCM slot
            data="1234",
        ),
    ]
    mock_lock_helpers["async_set_user"].return_value = {"user_id": 4}

    user = User(user_id=4, name="lcm:4:carol", active=True)
    result = await zwave_js_lock.async_set_user(user)

    assert result == SetUserResult(user_id=4, created=False)
    mock_lock_helpers["async_set_user"].assert_called_once_with(
        zwave_js_lock.node,
        user_id=4,
        user_name="lcm:4:carol",
        active=True,
    )


async def test_async_set_user_legacy_pass_skips_users_tagged_for_other_slots(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    Legacy adoption must not steal a user already tagged for a different slot.

    The legacy probe matches ``user_id == slot`` AND a PIN at the same
    slot. A user that happens to satisfy both halves but already
    carries an LCM tag for a *different* slot is NOT the slot's legacy
    anchor; adopting it would re-bind one slot's user as another
    slot's anchor and silently corrupt both slots' state.
    """
    mock_access_control.get_users_cached.return_value = [
        UserData(
            user_id=2,
            active=True,
            user_type=UserCredentialUserType.GENERAL,
            user_name="lcm:9:elsewhere",  # tagged for slot 9, not 2
        ),
    ]
    mock_access_control.get_all_credentials_cached.return_value = [
        CredentialData(
            user_id=2,
            type=UserCredentialType.PIN_CODE,
            slot=2,
            data="0000",
        ),
    ]
    mock_lock_helpers["async_set_user"].return_value = {"user_id": 88}

    user = User(user_id=2, name="lcm:2:newcomer", active=True)
    result = await zwave_js_lock.async_set_user(user)

    # Legacy pass skipped -> CREATE, not adoption.
    assert result == SetUserResult(user_id=88, created=True)
    mock_lock_helpers["async_set_user"].assert_called_once_with(
        zwave_js_lock.node,
        user_id=None,
        user_name="lcm:2:newcomer",
        active=True,
    )


async def test_set_credential_confirmed_pushes_the_value_like_every_push_provider(
    hass: HomeAssistant,
    zwave_js_lock: ZWaveJSLock,
    mock_lock_helpers: dict,
) -> None:
    """A confirmed set leaves the value on the coordinator before it returns.

    Every push provider pushes what it just wrote before returning CONFIRMED,
    and the seam records nothing pending for a push provider on exactly that
    strength; a driver event may follow, but none is guaranteed to.
    """
    mock_coordinator = MagicMock()
    zwave_js_lock.coordinator = mock_coordinator
    mock_lock_helpers["async_set_credential"].return_value = {
        "credential_slot": 2,
        "user_id": 1,
    }
    credential = Credential(
        type=CredentialType.PIN, slot=2, state=SlotCredential.known("5678")
    )

    result = await zwave_js_lock.async_set_credential(
        user_id=1, credential=credential, pin="5678", name="alice"
    )

    assert result is WriteResult.CONFIRMED
    mock_coordinator.push_update.assert_called_once_with(
        {2: SlotCredential.known("5678")}
    )


async def test_async_delete_credential_maps_failed_command_to_lock_disconnected(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """A transient delete failure also routes to the retry path."""
    mock_lock_helpers["async_delete_credential"].side_effect = FailedZWaveCommand(
        "cmd", 1, "lock asleep"
    )
    with pytest.raises(LockDisconnected):
        await zwave_js_lock.async_delete_credential(
            CredentialRef(user_id=4, type=CredentialType.PIN, slot=4)
        )


@pytest.mark.parametrize(
    "zwave_error_code",
    [
        302,  # CC_NotSupported
        303,  # CC_NotImplemented
        304,  # CC_NoAPI
        # 322 (Argument_Invalid, the out-of-range slot from issue #1398) is
        # driven end to end by test_e2e.py::TestSlotBeyondTheLock.
    ],
)
async def test_async_set_credential_maps_permanent_codes_to_unsupported(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
    zwave_error_code: int,
) -> None:
    """
    A deterministic driver rejection must not look like a transport failure.

    These codes mean the request itself is invalid for the node, so the retry
    path would loop forever while the lock circuit breaker logged nothing but
    "Update failed N consecutive times" (issue #1398).
    """
    mock_lock_helpers["async_set_credential"].side_effect = FailedZWaveCommand(
        "cmd", zwave_error_code, "Credential slot 50 is out of range"
    )
    credential = Credential(
        type=CredentialType.PIN, slot=50, state=SlotCredential.known("2222")
    )
    with pytest.raises(LockOperationUnsupported, match="out of range"):
        await zwave_js_lock.async_set_credential(
            user_id=1,
            credential=credential,
            pin="2222",
            name=None,
        )


async def test_async_set_credential_unknown_code_stays_retryable(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    An unlisted error code keeps the retry classification it has today.

    The permanent-code table is a deny-list, so a code node-zwave-js adds
    later degrades to the old behavior rather than wrongly suspending a slot.
    """
    mock_lock_helpers["async_set_credential"].side_effect = FailedZWaveCommand(
        "cmd", 9999, "something new"
    )
    credential = Credential(
        type=CredentialType.PIN, slot=4, state=SlotCredential.known("2222")
    )
    # LockDisconnected and LockOperationUnsupported are siblings, so this
    # raises-check also asserts the code did not land in the permanent bucket.
    with pytest.raises(LockDisconnected):
        await zwave_js_lock.async_set_credential(
            user_id=1,
            credential=credential,
            pin="2222",
            name=None,
        )


async def test_async_set_user_maps_permanent_code_to_unsupported(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """The user write path classifies the same way as the credential write."""
    mock_access_control.get_users.return_value = []
    mock_access_control.get_all_credentials.return_value = []
    mock_lock_helpers["async_set_user"].side_effect = FailedZWaveCommand(
        "cmd", 322, "User ID 50 is out of range"
    )
    with pytest.raises(LockOperationUnsupported, match="out of range"):
        await zwave_js_lock.async_set_user(
            User(user_id=50, name="lcm:50:Guest", active=True)
        )


async def test_hard_refresh_interval_disabled(zwave_js_lock: ZWaveJSLock) -> None:
    """No periodic drift poll: Z-Wave trusts its event stream end to end."""
    assert zwave_js_lock.hard_refresh_interval is None


async def test_async_delete_user_calls_helper(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    Test async_delete_user calls lock_helpers.async_delete_user with correct args.

    The method delegates directly to the helper with the node and user_id.
    """
    await zwave_js_lock.async_delete_user(7)

    mock_lock_helpers["async_delete_user"].assert_called_once_with(
        zwave_js_lock.node, 7
    )


# ── Exception wrapping for read primitives ──────────────────────────


async def test_async_get_users_raises_lock_disconnected_on_zwave_error(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """BaseZwaveJSServerError from access_control reads surfaces as LockDisconnected."""
    mock_access_control.get_users_cached.side_effect = FailedZWaveCommand(
        "cmd", 1, "server error"
    )
    with pytest.raises(LockDisconnected):
        await zwave_js_lock.async_get_users()


async def test_async_get_users_raises_lock_operation_failed_on_ha_error(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """HomeAssistantError from access_control reads surfaces as LockOperationFailed."""
    mock_access_control.get_users_cached.side_effect = HomeAssistantError("boom")
    with pytest.raises(LockOperationFailed):
        await zwave_js_lock.async_get_users()


async def test_async_get_capabilities_raises_lock_disconnected_on_zwave_error(
    zwave_js_lock: ZWaveJSLock,
    mock_lock_helpers: dict,
) -> None:
    """BaseZwaveJSServerError from lock_helpers surfaces as LockDisconnected."""
    mock_lock_helpers[
        "async_get_credential_capabilities"
    ].side_effect = FailedZWaveCommand("cmd", 1, "server error")
    with pytest.raises(LockDisconnected):
        await zwave_js_lock.async_get_capabilities()


async def test_async_get_capabilities_raises_lock_operation_failed_on_ha_error(
    zwave_js_lock: ZWaveJSLock,
    mock_lock_helpers: dict,
) -> None:
    """HomeAssistantError from lock_helpers surfaces as LockOperationFailed."""
    mock_lock_helpers[
        "async_get_credential_capabilities"
    ].side_effect = HomeAssistantError("boom")
    with pytest.raises(LockOperationFailed):
        await zwave_js_lock.async_get_capabilities()


# ── Name length validation in async_set_user ───────────────────────


async def test_set_usercode_user_code_cc_skips_set_user_and_writes_credential_only(
    hass: HomeAssistant,
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    On a User Code CC lock, the seam orchestration skips set_user entirely.

    The unified accessControl API's setUser cannot run before a credential
    exists on a UC lock (the user IS the code), so the base orchestration
    in _set_credential takes the no-user-write path when the capabilities
    report ``max_user_name_length == 0``. async_set_credential creates
    the user implicitly. End-to-end check via async_set_usercode covers
    the gate, the cache, and the provider-level credential write.
    """
    lcm_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_LOCKS: [zwave_js_lock.lock.entity_id]},
        subentries_data=user_subentries({"5": {CONF_NAME: "User 5"}}),
    )
    lcm_entry.add_to_hass(hass)
    # UC-shaped capabilities: real user-record support is hardcoded to
    # True by the driver, but max_user_name_length == 0 signals the user
    # is implicit in the credential.
    pin_type_str = lock_helpers.CREDENTIAL_TYPE_MAP[UserCredentialType.PIN_CODE]
    mock_lock_helpers["async_get_credential_capabilities"].return_value = {
        "supports_user_management": True,
        "max_users": 30,
        "supported_user_types": [],
        "max_user_name_length": 0,
        "supported_credential_rules": [],
        "supported_credential_types": {
            pin_type_str: {
                "num_slots": 30,
                "min_length": 4,
                "max_length": 8,
                "supports_learn": False,
            }
        },
    }

    changed = await zwave_js_lock.async_set_usercode(5, "9999", name="alice")

    assert changed is WriteResult.CONFIRMED
    mock_lock_helpers["async_set_user"].assert_not_called()
    mock_lock_helpers["async_set_credential"].assert_called_once()


async def test_async_set_usercode_builds_tagged_name_within_lock_limit(
    hass: HomeAssistant,
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """End-to-end: ``async_set_usercode`` writes the LCM-tagged user name.

    The base seam builds ``lcm:<slot>:<display>`` via
    ``_build_tagged_user_name``, truncating the display so the full
    tagged name fits the lock's advertised ``max_user_name_length``.
    """
    lcm_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_LOCKS: [zwave_js_lock.lock.entity_id]},
        subentries_data=user_subentries({"1": {CONF_NAME: "User 1"}}),
    )
    lcm_entry.add_to_hass(hass)
    pin_type_str = lock_helpers.CREDENTIAL_TYPE_MAP[UserCredentialType.PIN_CODE]
    mock_lock_helpers["async_get_credential_capabilities"].return_value = {
        "supports_user_management": True,
        "max_users": 30,
        "supported_user_types": [],
        # "lcm:1:" prefix is 6 chars; 10-char limit leaves 4 for the display.
        "max_user_name_length": 10,
        "supported_credential_rules": [],
        "supported_credential_types": {
            pin_type_str: {
                "num_slots": 30,
                "min_length": 4,
                "max_length": 8,
                "supports_learn": False,
            }
        },
    }
    mock_access_control.get_users_cached.return_value = []
    mock_access_control.get_all_credentials_cached.return_value = []
    mock_lock_helpers["async_set_user"].return_value = {"user_id": 1}

    # "alexandra" (9 chars) is the display; only "alex" fits after the
    # tag prefix, so the lock-side name becomes "lcm:1:alex".
    await zwave_js_lock.async_set_usercode(1, "1234", name="alexandra")

    mock_lock_helpers["async_set_user"].assert_called_once_with(
        zwave_js_lock.node,
        user_id=None,
        user_name="lcm:1:alex",
        active=True,
    )


# ── Credential type validation ──────────────────────────────────────


# ── Exception wrapping for write primitives ─────────────────────────


async def test_async_set_user_maps_failed_command_to_lock_disconnected(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """A transient Z-Wave failure during set surfaces as LockDisconnected (retry)."""
    mock_access_control.get_user_cached.return_value = None
    mock_lock_helpers["async_set_user"].side_effect = FailedZWaveCommand(
        "cmd", 1, "lock asleep"
    )
    with pytest.raises(LockDisconnected):
        await zwave_js_lock.async_set_user(User(user_id=1, name="alice", active=True))


async def test_async_set_user_maps_ha_error_to_operation_failed(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """A reachable-lock HomeAssistantError during set surfaces as LockOperationFailed."""
    mock_access_control.get_user_cached.return_value = None
    mock_lock_helpers["async_set_user"].side_effect = HomeAssistantError("nope")
    with pytest.raises(LockOperationFailed):
        await zwave_js_lock.async_set_user(User(user_id=1, name="alice", active=True))


async def test_async_delete_user_maps_failed_command_to_lock_disconnected(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """A transient Z-Wave failure during delete-user surfaces as LockDisconnected."""
    mock_lock_helpers["async_delete_user"].side_effect = FailedZWaveCommand(
        "cmd", 1, "lock asleep"
    )
    with pytest.raises(LockDisconnected):
        await zwave_js_lock.async_delete_user(7)


async def test_async_delete_user_maps_ha_error_to_operation_failed(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """A reachable-lock HomeAssistantError during delete-user surfaces as LockOperationFailed."""
    mock_lock_helpers["async_delete_user"].side_effect = HomeAssistantError("nope")
    with pytest.raises(LockOperationFailed):
        await zwave_js_lock.async_delete_user(7)


# ── Client-readiness gating ─────────────────────────────────────────


async def test_get_client_state_not_ready_when_client_missing(
    zwave_js_lock: ZWaveJSLock,
) -> None:
    """A loaded entry with no client reports not-ready."""
    runtime_data = MagicMock()
    runtime_data.client = None
    with patch.object(zwave_js_lock.lock_config_entry, "runtime_data", runtime_data):
        ready, reason = zwave_js_lock._get_client_state()

    assert ready is False
    assert "not ready" in reason


async def test_get_client_state_not_ready_when_disconnected(
    zwave_js_lock: ZWaveJSLock,
) -> None:
    """A client that is present but disconnected reports not-ready."""
    runtime_data = MagicMock()
    runtime_data.client = MagicMock(connected=False)
    with patch.object(zwave_js_lock.lock_config_entry, "runtime_data", runtime_data):
        ready, reason = zwave_js_lock._get_client_state()

    assert ready is False
    assert "not connected" in reason


async def test_get_client_state_not_ready_when_driver_missing(
    zwave_js_lock: ZWaveJSLock,
) -> None:
    """A connected client with no driver reports not-ready."""
    runtime_data = MagicMock()
    runtime_data.client = MagicMock(connected=True, driver=None)
    with patch.object(zwave_js_lock.lock_config_entry, "runtime_data", runtime_data):
        ready, reason = zwave_js_lock._get_client_state()

    assert ready is False
    assert "driver not ready" in reason


# ---------------------------------------------------------------------------
# Write primitives: how the driver's answers map to typed errors
# ---------------------------------------------------------------------------


def _pin_credential(slot: int, pin: str) -> Credential:
    """Build a PIN credential for the write-primitive tests."""
    return Credential(
        type=CredentialType.PIN, slot=slot, state=SlotCredential.known(pin)
    )


async def test_set_credential_unknown_error_is_optimistic(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """
    ERROR_UNKNOWN is an OPTIMISTIC set, not a rejection.

    The driver answers ERROR_UNKNOWN when its post-write verification cannot
    confirm the code, notably on a lock that reports codes masked, where the
    write succeeded (issue #1251). It must be OPTIMISTIC, not a rejection.
    """
    mock_lock_helpers["async_set_credential"].side_effect = HomeAssistantError(
        translation_key="credential_rejected_unknown"
    )

    result = await zwave_js_lock.async_set_credential(
        user_id=1,
        credential=_pin_credential(2, "5678"),
        pin="5678",
        name=None,
    )

    assert result is WriteResult.OPTIMISTIC


async def test_set_credential_rejection_raises_code_rejected(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """A definitive rejection raises CodeRejectedError for the slot."""
    mock_lock_helpers["async_set_credential"].side_effect = HomeAssistantError(
        translation_key="credential_rejected_manufacturer_rules"
    )

    with pytest.raises(CodeRejectedError) as exc_info:
        await zwave_js_lock.async_set_credential(
            user_id=1,
            credential=_pin_credential(4, "2222"),
            pin="2222",
            name=None,
        )

    assert exc_info.value.code_slot == 4
    assert not isinstance(exc_info.value, DuplicateCodeError)


async def test_set_credential_duplicate_raises_duplicate_code(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """A duplicate rejection raises DuplicateCodeError for the slot."""
    mock_lock_helpers["async_set_credential"].side_effect = HomeAssistantError(
        translation_key="credential_rejected_duplicate"
    )

    with pytest.raises(DuplicateCodeError) as exc_info:
        await zwave_js_lock.async_set_credential(
            user_id=1,
            credential=_pin_credential(3, "1111"),
            pin="1111",
            name=None,
        )

    assert exc_info.value.code_slot == 3
    assert exc_info.value.lock_entity_id == zwave_js_lock.lock.entity_id


async def test_delete_credential_failure_raises_operation_failed(
    zwave_js_lock: ZWaveJSLock,
    mock_access_control: MagicMock,
    mock_lock_helpers: dict,
) -> None:
    """A failed delete raises LockOperationFailed."""
    mock_lock_helpers["async_delete_credential"].side_effect = HomeAssistantError(
        "delete failed"
    )

    with pytest.raises(LockOperationFailed):
        await zwave_js_lock.async_delete_credential(
            CredentialRef(user_id=1, type=CredentialType.PIN, slot=5)
        )


async def test_scoped_read_covers_users_no_entry_manages(
    zwave_js_lock: ZWaveJSLock,
) -> None:
    """The node read spans the whole lock, so a wider scope costs nothing.

    This is the property the per-index providers lack: nothing here filters
    to the slots Lock Code Manager manages, so a code programmed by hand is
    already in the answer.
    """
    users = [
        User(
            user_id=2,
            credentials=[credential_from_slot(2, SlotCredential.known("1111"))],
        ),
        User(
            user_id=8,
            credentials=[credential_from_slot(8, SlotCredential.known("2222"))],
        ),
    ]
    with patch.object(zwave_js_lock, "async_get_users", AsyncMock(return_value=users)):
        codes = await zwave_js_lock.async_get_usercodes(range(1, 6))

    # Slot 8 is outside anything this entry manages, and the read still saw it.
    assert codes[2].is_present
    assert codes[8].is_present


async def test_scoped_read_keeps_the_user_code_occupancy_repair(
    zwave_js_lock: ZWaveJSLock,
) -> None:
    """A wider read still gets the repair that makes the narrow read honest.

    On User Code CC locks the unified read drops a slot the lock reports as
    occupied but whose code it withholds (issue #1397), which is why
    ``_overlay_uc_occupancy`` exists. Occupancy is derived from this read, so
    sourcing it from anywhere the repair does not reach would report an
    occupied slot as free -- the one mistake that overwrites a real
    credential.
    """
    with patch.object(zwave_js_lock, "async_get_users", AsyncMock(return_value=[])):
        codes = await zwave_js_lock.async_get_usercodes(range(1, 6))

    occupied = {slot for slot, credential in codes.items() if credential.is_present}
    # The unified read returned nothing, so anything present here came from
    # the value database via the repair.
    assert occupied
    assert all(codes[slot] is SlotCredential.unreadable() for slot in occupied)
