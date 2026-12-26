"""Config flow tests."""

import asyncio
from collections.abc import Generator
import json
import logging
from pathlib import Path
import re
from typing import Any
from unittest.mock import AsyncMock, PropertyMock, patch

import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_capture_events,
)

from homeassistant.config_entries import (
    SOURCE_IGNORE,
    SOURCE_REAUTH,
    SOURCE_USER,
    ConfigEntries,
    ConfigEntriesFlowManager,
    ConfigEntryDisabler,
    ConfigEntryState,
)
from homeassistant.const import CONF_CONDITION, CONF_ENABLED, CONF_NAME, CONF_PIN
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import (
    EVENT_DATA_ENTRY_FLOW_PROGRESS_UPDATE,
    UnknownFlow,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component

from custom_components.lock_code_manager.config_flow import _SAVING
from custom_components.lock_code_manager.const import (
    CONF_LOCKS,
    CONF_NUM_USERS,
    CONF_SLOT,
    CONF_USERS,
    DOMAIN,
    EXCLUDED_CONDITION_PLATFORMS,
    MAX_SEARCHED_SLOT,
    SUBENTRY_TYPE_USER,
)
from custom_components.lock_code_manager.ha.allocation import (
    LockQuerySkipped,
    build_lock_instance,
)
from custom_components.lock_code_manager.model.credentials import (
    Credential,
    CredentialType,
    CredentialTypeCapability,
    LockCapabilities,
    SlotCredential,
    User,
)
from custom_components.lock_code_manager.model.exceptions import (
    LockCannotHoldPins,
    LockCodeManagerError,
    LockDisconnected,
)
from custom_components.lock_code_manager.model.queries import get_entry_config

from .common import (
    BASE_CONFIG,
    LEAK_MARKER,
    LOCK_1_ENTITY_ID,
    LOCK_2_ENTITY_ID,
    OVERLONG_PIN,
    TURNED_OFF_USERS_PIN,
    UNNUMBERED_USERS_PIN,
    LockFault,
    MockLCMLock,
    async_configure_flow,
    async_configure_options,
    async_discover_unclaimed_mqtt_lock,
    async_run_until_quiet,
    current_entry,
    entry_holding_pins_on,
    entry_users,
    flow_slots,
    flow_users,
    in_sync_entity_id,
    reading_for,
    unnumbered_user_subentry,
    user_subentries,
    when_mock_lock_built,
)
from .providers.zigbee2mqtt.conftest import async_discover_z2m_lock

GET_ALL_CODES_PATCH = (
    "custom_components.lock_code_manager.config_flow._async_query_locks"
)


def _holding(*occupied: int):
    """Patch the lock read so it answers with exactly these slots occupied.

    The scope is honoured, the way a per-index provider honours it, so a test
    that widens the window sees the wider answer.
    """

    async def _read(self, slots=None):
        scope = self.managed_slots if slots is None else slots
        return {
            slot: (
                SlotCredential.known("0000")
                if slot in occupied
                else SlotCredential.empty()
            )
            for slot in scope
        }

    return patch.object(MockLCMLock, "async_get_usercodes", _read)


@pytest.fixture(name="bypass_entry_setup_and_unload", autouse=True)
def bypass_entry_setup_and_unload_fixture():
    """Bypass config entry setup."""
    with (
        patch(
            "custom_components.lock_code_manager.async_setup_entry", return_value=True
        ),
        patch(
            "custom_components.lock_code_manager.async_unload_entry", return_value=True
        ),
    ):
        yield


async def _async_load(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """
    Load the entry, as an entry the user edits normally is.

    Setup is bypassed in this module, so no integration code runs for the
    entry. What this gives the options flow is the loaded state, which
    decides whether a save is applied by the update listener or by a reload.
    """
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.LOADED


async def _start_config_flow(hass: HomeAssistant):
    """Start a config flow."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )

    assert result["type"] == "form"
    assert result["step_id"] == "user"
    flow_id = result["flow_id"]

    result = await async_configure_flow(
        hass, flow_id, {CONF_NAME: "test", CONF_LOCKS: [LOCK_1_ENTITY_ID]}
    )

    assert result["type"] == "menu"
    assert result["step_id"] == "choose_path"

    return flow_id


async def _start_ui_config_flow(hass: HomeAssistant):
    """Start a UI based config flow."""
    flow_id = await _start_config_flow(hass)

    result = await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    assert result["type"] == "form"
    assert result["step_id"] == "ui"

    result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 4})

    assert result["type"] == "form"
    assert result["step_id"] == "code_slot"
    assert not result["last_step"]
    assert result["description_placeholders"]["user_num"] == 1

    return flow_id


async def _start_yaml_config_flow(hass: HomeAssistant):
    """Start a YAML based config flow.

    The yaml path allocates numbers now, so it reads the locks just as the
    guided path does; tests that submit users wrap the call in ``_holding``.
    """
    flow_id = await _start_config_flow(hass)

    result = await async_configure_flow(hass, flow_id, {"next_step_id": "yaml"})

    assert result["type"] == "form"
    assert result["step_id"] == "yaml"

    return flow_id


async def _init_flow_to_user_step(hass: HomeAssistant) -> str:
    """Initialize a config flow and return the flow ID at the user step."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] == "form"
    assert result["step_id"] == "user"
    return result["flow_id"]


def _assert_fields_are_labelled(result, *category: str) -> None:
    """
    Assert a form's fields and its labels name the same set of keys.

    ``ha-form`` falls back to the raw key when a field has no label, so a
    field the strings do not name reaches the user as ``condition`` rather
    than "Condition Entity". Comparing as sets catches the other half of the
    same mistake: a label still filed under the key a rename left behind
    names nothing, and is the only trace that the rename was half-done.

    The schema comes off the form the flow actually returned rather than
    from an import, so a step that builds its schema inline is covered the
    same as one that reuses a module constant.
    """
    strings = json.loads(
        Path("custom_components/lock_code_manager/strings.json").read_text()
    )
    step_id = result["step_id"]
    section = strings
    for key in category:
        section = section[key]
    labelled = set(section["step"][step_id].get("data", {}))
    fields = {str(key.schema) for key in result["data_schema"].schema}
    assert fields == labelled, (
        f"{'.'.join(category)} step {step_id}: fields {sorted(fields)} "
        f"but labels {sorted(labelled)}"
    )


async def test_every_config_flow_field_has_a_label(
    hass: HomeAssistant, mock_lock_config_entry
):
    """Every field the setup flow shows is named by the strings."""
    flow_id = await _init_flow_to_user_step(hass)
    result = await async_configure_flow(hass, flow_id)
    _assert_fields_are_labelled(result, "config")

    result = await async_configure_flow(
        hass, flow_id, {CONF_NAME: "test", CONF_LOCKS: [LOCK_1_ENTITY_ID]}
    )
    result = await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})
    _assert_fields_are_labelled(result, "config")

    result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 1})
    _assert_fields_are_labelled(result, "config")

    # The yaml path is the ui path's sibling, so reaching it takes a second
    # flow -- under a second name, because the first one holds the unique id.
    flow_id = await _init_flow_to_user_step(hass)
    await async_configure_flow(
        hass, flow_id, {CONF_NAME: "test2", CONF_LOCKS: [LOCK_1_ENTITY_ID]}
    )
    result = await async_configure_flow(hass, flow_id, {"next_step_id": "yaml"})
    _assert_fields_are_labelled(result, "config")


async def test_every_options_flow_field_has_a_label(
    hass: HomeAssistant, mock_lock_config_entry
):
    """Every field the options flow shows is named by the strings."""
    entry = MockConfigEntry(domain=DOMAIN, data=BASE_CONFIG, unique_id="Mock Title")
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    _assert_fields_are_labelled(result, "options")


async def test_every_reauth_field_has_a_label(
    hass: HomeAssistant, mock_lock_config_entry, lock_code_manager_config_entry
):
    """Every field the reauth flow shows is named by the strings."""
    lock_code_manager_config_entry.async_start_reauth(
        hass, context={"lock_entity_id": LOCK_1_ENTITY_ID}
    )
    await hass.async_block_till_done()
    [flow] = lock_code_manager_config_entry.async_get_active_flows(
        hass, {SOURCE_REAUTH}
    )
    # The in-progress flow carries no schema, so render the form to get one.
    result = await async_configure_flow(hass, flow["flow_id"])
    _assert_fields_are_labelled(result, "config")


async def test_config_flow_ui(hass: HomeAssistant, mock_lock_config_entry):
    """Test UI based config flow with slot number incrementing correctly."""
    flow_id = await _start_ui_config_flow(hass)

    pins = ["1234", "5678", "9012", "3456"]
    for i, pin in enumerate(pins):
        slot_num = i + 1
        is_last = slot_num == len(pins)

        result = await async_configure_flow(
            hass,
            flow_id,
            {CONF_NAME: f"User {slot_num}", CONF_ENABLED: True, CONF_PIN: pin},
        )

        if is_last:
            assert result["type"] == "create_entry"
        else:
            assert result["type"] == "form"
            assert result["step_id"] == "code_slot"
            assert result["last_step"] == (slot_num == len(pins) - 1)
            assert result["description_placeholders"]["user_num"] == slot_num + 1

    assert result["title"] == "test"
    assert result["data"] == {CONF_LOCKS: [LOCK_1_ENTITY_ID]}
    assert flow_users(result) == {
        "User 1": {CONF_ENABLED: True, CONF_PIN: "1234"},
        "User 2": {CONF_ENABLED: True, CONF_PIN: "5678"},
        "User 3": {CONF_ENABLED: True, CONF_PIN: "9012"},
        "User 4": {CONF_ENABLED: True, CONF_PIN: "3456"},
    }
    # Numbers the user never chose: the lowest free on the lock, which
    # already holds codes at 1 and 2.
    assert flow_slots(result) == {
        "user 1": 3,
        "user 2": 4,
        "user 3": 5,
        "user 4": 6,
    }


async def test_config_flow_ui_error(hass: HomeAssistant, mock_lock_config_entry):
    """Test error in UI based config flow."""
    flow_id = await _start_ui_config_flow(hass)

    result = await async_configure_flow(
        hass, flow_id, {CONF_NAME: "User 1", CONF_ENABLED: True, CONF_PIN: ""}
    )

    assert result["type"] == "form"
    assert result["step_id"] == "code_slot"
    assert not result["last_step"]
    assert result["errors"] == {CONF_PIN: "missing_pin_if_enabled"}


async def test_config_flow_yaml(hass: HomeAssistant, mock_lock_config_entry):
    """Test YAML based config flow."""
    flow_id = await _start_yaml_config_flow(hass)

    with _holding():
        result = await async_configure_flow(
            hass,
            flow_id,
            {
                CONF_USERS: {
                    "User 1": {CONF_ENABLED: True, CONF_PIN: "1234"},
                    "User 2": {CONF_ENABLED: True, CONF_PIN: "5678"},
                }
            },
        )

    assert result["type"] == "create_entry"
    assert result["title"] == "test"
    assert result["data"] == {CONF_LOCKS: [LOCK_1_ENTITY_ID]}
    assert flow_users(result) == {
        "User 1": {CONF_ENABLED: True, CONF_PIN: "1234"},
        "User 2": {CONF_ENABLED: True, CONF_PIN: "5678"},
    }
    # Allocated on the way out, because nobody picked them.
    assert flow_slots(result) == {"user 1": 1, "user 2": 2}


async def test_config_flow_yaml_error(hass: HomeAssistant):
    """Test error handling in YAML based config flow."""
    flow_id = await _start_yaml_config_flow(hass)

    with _holding():
        result = await async_configure_flow(
            hass,
            flow_id,
            {CONF_USERS: {"User 1": {CONF_ENABLED: True, CONF_PIN: ""}}},
        )

    assert result["type"] == "form"
    assert result["step_id"] == "yaml"
    assert result["errors"] == {"base": "invalid_config"}


async def test_config_flow_ui_stores_a_padded_pin_stripped(
    hass: HomeAssistant, mock_lock_config_entry
):
    """
    A PIN typed with surrounding whitespace is persisted without it.

    A submitted code is stripped before it is matched, so padding kept on
    the stored side makes a credential nothing anybody can type will ever
    match -- and the guided form is where a stray space gets typed.
    """
    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})
    result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 1})
    assert result["step_id"] == "code_slot"

    result = await async_configure_flow(
        hass, flow_id, {CONF_NAME: "User 1", CONF_ENABLED: True, CONF_PIN: " 1234 "}
    )

    assert result["type"] == "create_entry"
    assert flow_users(result) == {"User 1": {CONF_ENABLED: True, CONF_PIN: "1234"}}


async def test_config_flow_ui_rejects_a_whitespace_only_pin(
    hass: HomeAssistant, mock_lock_config_entry
):
    """
    An enabled user whose PIN is only whitespace is refused, not stored.

    Stripping happens before the enabled-needs-a-PIN check, so a PIN that
    is empty once stripped fails that check rather than being written as a
    credential no keypad can produce.
    """
    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})
    await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 1})

    result = await async_configure_flow(
        hass, flow_id, {CONF_NAME: "User 1", CONF_ENABLED: True, CONF_PIN: "   "}
    )

    assert result["type"] == "form"
    assert result["step_id"] == "code_slot"
    assert result["errors"] == {CONF_PIN: "missing_pin_if_enabled"}


async def test_config_flow_yaml_stores_a_padded_pin_stripped(
    hass: HomeAssistant, mock_lock_config_entry
):
    """A pasted block's padded PIN is persisted stripped, as the form's is."""
    flow_id = await _start_yaml_config_flow(hass)

    with _holding():
        result = await async_configure_flow(
            hass,
            flow_id,
            {CONF_USERS: {"User 1": {CONF_ENABLED: True, CONF_PIN: " 1234 "}}},
        )

    assert result["type"] == "create_entry"
    assert flow_users(result) == {"User 1": {CONF_ENABLED: True, CONF_PIN: "1234"}}


async def test_config_flow_yaml_rejects_a_whitespace_only_pin(
    hass: HomeAssistant, mock_lock_config_entry
):
    """A pasted block's whitespace-only PIN on an enabled user is refused."""
    flow_id = await _start_yaml_config_flow(hass)

    with _holding():
        result = await async_configure_flow(
            hass,
            flow_id,
            {CONF_USERS: {"User 1": {CONF_ENABLED: True, CONF_PIN: "   "}}},
        )

    assert result["type"] == "form"
    assert result["step_id"] == "yaml"
    assert result["errors"] == {"base": "invalid_config"}


async def test_options_flow_edits_the_locks(
    hass: HomeAssistant, mock_lock_config_entry
):
    """The options flow edits the entry's locks and leaves its users alone."""
    entry = _entry_with_users(
        hass,
        [LOCK_1_ENTITY_ID, LOCK_2_ENTITY_ID],
        {"User 1": {CONF_ENABLED: True, CONF_PIN: "1234"}},
    )
    await _async_load(hass, entry)
    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == "form"
    assert result["step_id"] == "init"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={CONF_LOCKS: [LOCK_1_ENTITY_ID]}
    )

    assert result["type"] == "create_entry"
    assert result["data"] == {CONF_LOCKS: [LOCK_1_ENTITY_ID]}
    assert entry_users(entry) == {"User 1": {CONF_ENABLED: True, CONF_PIN: "1234"}}


async def test_options_flow_refuses_a_lock_that_no_longer_exists(
    hass: HomeAssistant, mock_lock_config_entry
):
    """Saving the entry's own list back, missing lock and all, names that lock."""
    gone = "lock.front_door"
    entry = _entry_with_users(
        hass,
        [LOCK_1_ENTITY_ID, gone],
        {"User 1": {CONF_ENABLED: True, CONF_PIN: "1234"}},
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={CONF_LOCKS: [LOCK_1_ENTITY_ID, gone]}
    )

    assert result["type"] == "form"
    assert result["errors"] == {CONF_LOCKS: "lock_not_found"}
    assert result["description_placeholders"] == {"locks": gone}
    assert get_entry_config(entry).locks == (LOCK_1_ENTITY_ID, gone)


async def test_config_flow_reauth_form_refetch(
    hass: HomeAssistant, mock_lock_config_entry, lock_code_manager_config_entry
):
    """The reauth form renders when re-fetched with no user input.

    The frontend re-invokes the current step with ``user_input=None`` to
    render the form when the user opens the flow, so the step must handle
    ``None`` and seed defaults from the entry's configured locks.
    """
    lock_code_manager_config_entry.async_start_reauth(
        hass, context={"lock_entity_id": LOCK_1_ENTITY_ID}
    )
    await hass.async_block_till_done()
    [flow] = lock_code_manager_config_entry.async_get_active_flows(
        hass, {SOURCE_REAUTH}
    )

    result = await async_configure_flow(hass, flow["flow_id"], None)

    assert result["type"] == "form"
    assert result["step_id"] == "reauth_confirm"
    assert result["data_schema"]({})[CONF_LOCKS] == [
        LOCK_1_ENTITY_ID,
        LOCK_2_ENTITY_ID,
    ]


async def test_reauth_wins_over_stale_options(
    hass: HomeAssistant, mock_lock_config_entry, lock_code_manager_config_entry
):
    """A reauth fix is not reverted by stale options saved while the entry was failed.

    While an entry is failed (e.g. a configured lock entity vanished after a
    Z-Wave exclusion) no update listener is registered, so an options-flow
    save just sits in ``options``. The data→options migration merges
    options-preferred, so a reauth that only wrote into ``data`` would lose
    to the stale options on the next load. The reauth write must therefore
    consume the pending options (options-preferred, its own input winning)
    and clear them.
    """
    entry = lock_code_manager_config_entry
    entry.async_start_reauth(hass, context={"lock_entity_id": LOCK_1_ENTITY_ID})
    await hass.async_block_till_done()

    # An options-flow save the failed entry could never process.
    stale_options = {**BASE_CONFIG, CONF_LOCKS: [LOCK_2_ENTITY_ID]}
    hass.config_entries.async_update_entry(entry, options=stale_options)

    [flow] = entry.async_get_active_flows(hass, {SOURCE_REAUTH})
    with _holding():
        result = await async_configure_flow(
            hass, flow["flow_id"], {CONF_LOCKS: [LOCK_1_ENTITY_ID, LOCK_2_ENTITY_ID]}
        )
    assert result["reason"] == "locks_updated"
    await hass.async_block_till_done()

    # The reauth's lock list won and the stale options were consumed, so the
    # next data→options migration has nothing stale to prefer.
    assert entry.data[CONF_LOCKS] == [LOCK_1_ENTITY_ID, LOCK_2_ENTITY_ID]
    assert not entry.options


async def test_config_flow_slots_already_configured(
    hass: HomeAssistant, mock_lock_config_entry, lock_code_manager_config_entry
):
    """Another entry's numbers are avoided, not reported as a conflict.

    Picking a number another entry manages used to be something the user
    could do and be told off for. Now allocation simply does not issue one.
    """
    flow_id = await _start_yaml_config_flow(hass)

    with _holding():
        result = await async_configure_flow(
            hass,
            flow_id,
            {CONF_USERS: {"User 2": {CONF_ENABLED: False, CONF_PIN: "0123"}}},
        )

    assert result["type"] == "create_entry"
    taken = set(get_entry_config(lock_code_manager_config_entry).slot_numbers)
    assert not set(flow_slots(result).values()) & taken


async def test_config_flow_ui_scheduler_entity_excluded(
    hass: HomeAssistant, mock_lock_config_entry
):
    """Test that scheduler-component entities are rejected during config flow."""
    # Create a mock scheduler entity in registry
    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create(
        "switch",
        "scheduler",  # platform
        "test_schedule",
        suggested_object_id="my_schedule",
    )
    hass.states.async_set("switch.my_schedule", "on")
    await hass.async_block_till_done()

    flow_id = await _start_ui_config_flow(hass)

    # Try to configure slot 1 with a scheduler entity as condition
    result = await async_configure_flow(
        hass,
        flow_id,
        {
            CONF_NAME: "User 1",
            CONF_ENABLED: True,
            CONF_PIN: "1234",
            CONF_CONDITION: "switch.my_schedule",
        },
    )

    # Should show error for excluded platform
    assert result["type"] == "form"
    assert result["step_id"] == "code_slot"
    assert result["errors"] == {CONF_CONDITION: "excluded_platform"}
    # Verify placeholder is set for the error message
    assert result["description_placeholders"].get("integration") == "scheduler"


# --- Existing-codes confirmation step tests ---


async def test_ui_setup_allocates_around_existing_codes(
    hass: HomeAssistant, mock_lock_config_entry
):
    """Setup skips slots that already hold a code instead of asking about them.

    There is no prompt because there is nothing to overwrite: the numbers are
    chosen, not requested, so an occupied one is simply not offered. The
    confirmation the flow used to show existed because the user picked a range
    and might have picked one already in use.
    """
    flow_id = await _init_flow_to_user_step(hass)
    await async_configure_flow(
        hass, flow_id, {CONF_NAME: "test", CONF_LOCKS: [LOCK_1_ENTITY_ID]}
    )
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})
    result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 2})

    # Straight to the first user, with no confirmation in between.
    assert result["type"] == "form"
    assert result["step_id"] == "code_slot"

    await async_configure_flow(
        hass, flow_id, {CONF_NAME: "Raman", CONF_ENABLED: True, CONF_PIN: "1111"}
    )
    result = await async_configure_flow(
        hass, flow_id, {CONF_NAME: "Alice", CONF_ENABLED: True, CONF_PIN: "2222"}
    )

    assert result["type"] == "create_entry"
    # Slots 1 and 2 are taken on the lock, so the users get 3 and 4. Which of
    # them gets which does not follow the order they were entered: numbering
    # is by name, so a caller passing an unordered collection cannot hand the
    # same configuration different credential indices from one run to the next.
    assert flow_slots(result) == {"alice": 3, "raman": 4}


async def test_ui_setup_refuses_when_a_lock_cannot_be_read(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """A lock that did not answer makes occupancy unknown, and setup stops.

    Unreadable is not free. Issuing a number here could put a user's code
    over a credential programmed by hand on a lock that was merely
    unreachable.
    """
    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    with patch.object(
        MockLCMLock,
        "async_get_usercodes",
        AsyncMock(side_effect=LockDisconnected("asleep")),
    ):
        result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 2})

    # Refused before a single name or PIN was collected.
    # A form, not an abort: a lock that is merely asleep must not end setup.
    assert result["type"] == "form"
    assert result["step_id"] == "ui"
    assert result["errors"] == {"base": "occupancy_unknown"}
    assert LOCK_1_ENTITY_ID in result["description_placeholders"]["locks"]


# --- _async_get_all_codes tests ---


# --- Options flow tests ---


async def _start_options_flow(
    hass: HomeAssistant,
    *,
    locks: list[str] | None = None,
    users: dict[str, dict] | None = None,
) -> tuple[str, MockConfigEntry]:
    """
    Create an options flow and return (flow_id, entry).

    Mirrors the existing config-flow test helpers: keeps the entry creation
    and options-flow init in one place so the individual tests stay focused
    on the behavior being checked.
    """
    entry = _entry_with_users(
        hass,
        locks or [LOCK_1_ENTITY_ID],
        users or {"User 1": {CONF_ENABLED: True, CONF_PIN: "1234"}},
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    return result["flow_id"], entry


def _entry_with_users(
    hass: HomeAssistant,
    locks: list[str],
    users: dict[str, dict],
    **kwargs,
) -> MockConfigEntry:
    """Create an entry holding these users, numbered from one, in subentries."""
    kwargs.setdefault("title", "test")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_LOCKS: locks},
        subentries_data=user_subentries(
            {
                slot_num: {CONF_NAME: name, **fields}
                for slot_num, (name, fields) in enumerate(users.items(), start=1)
            }
        ),
        **kwargs,
    )
    entry.add_to_hass(hass)
    return entry


async def _start_user_subentry_flow(
    hass: HomeAssistant, entry: MockConfigEntry, *, path: str = "one"
) -> str:
    """Open the flow that adds users to an entry, and return its flow id.

    Adding opens on a choice of one user or a block of them, so a test that
    wants a form says which it came for.
    """
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_USER), context={"source": SOURCE_USER}
    )
    assert result["type"] == "menu"
    assert result["step_id"] == "user"

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": path}
    )
    assert result["type"] == "form"
    assert result["step_id"] == path
    return result["flow_id"]


async def test_options_flow_no_added_pairs_persists_immediately(
    hass: HomeAssistant, mock_lock_config_entry
):
    """Resubmitting the locks the entry already has saves without complaint."""
    flow_id, entry = await _start_options_flow(hass)
    await _async_load(hass, entry)

    result = await hass.config_entries.options.async_configure(
        flow_id, {CONF_LOCKS: [LOCK_1_ENTITY_ID]}
    )

    assert result["type"] == "create_entry"


async def test_adding_a_user_issues_the_next_free_number(
    hass: HomeAssistant, mock_lock_config_entry
):
    """A newcomer lands on the lowest number nothing else holds."""
    _, entry = await _start_options_flow(hass)
    flow_id = await _start_user_subentry_flow(hass, entry)

    with _holding():
        result = await hass.config_entries.subentries.async_configure(
            flow_id, {CONF_NAME: "User 2", CONF_ENABLED: True, CONF_PIN: "5678"}
        )

    assert result["type"] == "create_entry"
    # "User 1" holds 1, and the lock itself holds nothing.
    assert result["data"] == {CONF_ENABLED: True, CONF_PIN: "5678", CONF_SLOT: 2}


async def test_editing_a_user_who_has_no_number_issues_one(
    hass: HomeAssistant, mock_lock_config_entry
):
    """
    A subentry carrying no number can still be edited.

    Not a state this integration writes -- hand-edited storage or a
    half-finished write leaves one. Reading the number back unguarded made the
    edit dialog raise, so the only record a user might actually need to repair
    was the one record the UI could not touch.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="test",
        data={CONF_LOCKS: [LOCK_1_ENTITY_ID]},
        subentries_data=[unnumbered_user_subentry("Nomad", **{CONF_ENABLED: False})],
        unique_id="unnumbered-edit",
    )
    entry.add_to_hass(hass)
    subentry = next(iter(entry.subentries.values()))

    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_USER),
        context={"source": "reconfigure", "subentry_id": subentry.subentry_id},
    )

    with _holding():
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {CONF_NAME: "Nomad", CONF_ENABLED: True, CONF_PIN: "4242"},
        )

    assert result["type"] == "abort"
    assert entry.subentries[subentry.subentry_id].data[CONF_SLOT] == 1


async def test_repairing_an_unnumbered_user_fits_on_a_lock_with_exactly_enough_room(
    hass: HomeAssistant, mock_lock_config_entry
):
    """
    The repair asks for room for the OTHERS plus this one, not for one extra.

    The user being edited is already in the entry's users, so counting them
    again refuses on a lock with exactly enough room -- naming a user count
    that does not exist -- and the dialog that exists to repair the record
    becomes one that can only fail.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="test",
        data={CONF_LOCKS: [LOCK_1_ENTITY_ID]},
        subentries_data=[
            *user_subentries({1: {CONF_NAME: "Alice", CONF_PIN: "1111"}}),
            unnumbered_user_subentry("Nomad", **{CONF_ENABLED: False}),
        ],
        unique_id="unnumbered-exact-fit",
    )
    entry.add_to_hass(hass)
    subentry = next(s for s in entry.subentries.values() if s.title == "Nomad")

    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_USER),
        context={"source": "reconfigure", "subentry_id": subentry.subentry_id},
    )

    # Two slots on the lock, Alice holds one, and two users all told.
    with (
        patch.object(MockLCMLock, "async_get_max_slot", AsyncMock(return_value=2)),
        _holding(),
    ):
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {CONF_NAME: "Nomad", CONF_ENABLED: True, CONF_PIN: "4242"},
        )

    assert result["type"] == "abort"
    assert entry.subentries[subentry.subentry_id].data[CONF_SLOT] == 2


async def test_repairing_an_unnumbered_user_while_renaming_them_wastes_no_slot(
    hass: HomeAssistant, mock_lock_config_entry
):
    """
    A repair that also renames issues one number, from the bottom.

    Reconciling against a dict that still holds the old name puts the same
    person in twice under two identities, so the new one is numbered around
    the old one and the lowest free position is burned for good.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="test",
        data={CONF_LOCKS: [LOCK_1_ENTITY_ID]},
        subentries_data=[unnumbered_user_subentry("Nomad", **{CONF_ENABLED: False})],
        unique_id="unnumbered-renamed",
    )
    entry.add_to_hass(hass)
    subentry = next(iter(entry.subentries.values()))

    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_USER),
        context={"source": "reconfigure", "subentry_id": subentry.subentry_id},
    )

    with _holding():
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {CONF_NAME: "Zed", CONF_ENABLED: True, CONF_PIN: "4242"},
        )

    assert result["type"] == "abort"
    assert entry.subentries[subentry.subentry_id].title == "Zed"
    assert entry.subentries[subentry.subentry_id].data[CONF_SLOT] == 1


async def test_editing_an_unnumbered_user_refuses_when_the_lock_cannot_be_read(
    hass: HomeAssistant, mock_lock_config_entry
):
    """Issuing a number needs an occupancy read, which can refuse like any other."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="test",
        data={CONF_LOCKS: [LOCK_1_ENTITY_ID]},
        subentries_data=[unnumbered_user_subentry("Nomad", **{CONF_ENABLED: False})],
        unique_id="unnumbered-unreadable",
    )
    entry.add_to_hass(hass)
    subentry = next(iter(entry.subentries.values()))

    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_USER),
        context={"source": "reconfigure", "subentry_id": subentry.subentry_id},
    )

    async def _unreadable(self, slots=None):
        raise LockCodeManagerError("lock is asleep")

    with patch.object(MockLCMLock, "async_get_usercodes", _unreadable):
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {CONF_NAME: "Nomad", CONF_ENABLED: True, CONF_PIN: "4242"},
        )

    assert result["type"] == "form"
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "occupancy_unknown"}
    # Refused, so the record is untouched -- no half-written number.
    assert CONF_SLOT not in entry.subentries[subentry.subentry_id].data


async def test_editing_a_user_keeps_the_number_they_hold(
    hass: HomeAssistant, mock_lock_config_entry
):
    """
    A rename moves nothing.

    The number is what every identifier and every lock's credential index is
    keyed on, so an edit that reissued it would rewrite this user's code on
    every lock and orphan their entities.
    """
    _, entry = await _start_options_flow(hass)
    subentry = next(iter(entry.subentries.values()))

    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_USER),
        context={"source": "reconfigure", "subentry_id": subentry.subentry_id},
    )
    assert result["step_id"] == "reconfigure"

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {CONF_NAME: "Renamed", CONF_ENABLED: True, CONF_PIN: "9999"},
    )

    assert result["type"] == "abort"
    assert entry_users(entry) == {"Renamed": {CONF_ENABLED: True, CONF_PIN: "9999"}}
    assert entry.subentries[subentry.subentry_id].data[CONF_SLOT] == 1


async def test_adding_a_user_refuses_an_enabled_user_with_no_pin(
    hass: HomeAssistant, mock_lock_config_entry
):
    """An invalid submission keeps the form open with the error on the field."""
    _, entry = await _start_options_flow(hass)
    flow_id = await _start_user_subentry_flow(hass, entry)

    result = await hass.config_entries.subentries.async_configure(
        flow_id, {CONF_NAME: "Raman", CONF_ENABLED: True}
    )

    assert result["type"] == "form"
    assert result["errors"] == {CONF_PIN: "missing_pin_if_enabled"}


async def test_adding_a_user_refuses_a_name_somebody_already_has(
    hass: HomeAssistant, mock_lock_config_entry
):
    """Two users under one identity would put both on one credential index."""
    _, entry = await _start_options_flow(hass)
    flow_id = await _start_user_subentry_flow(hass, entry)

    result = await hass.config_entries.subentries.async_configure(
        flow_id, {CONF_NAME: "user 1", CONF_ENABLED: True, CONF_PIN: "5678"}
    )

    assert result["type"] == "form"
    assert result["errors"] == {CONF_NAME: "name_not_unique"}


# Slot capacity validation (issue #1398)


def _capacity_probe(**capabilities_mock_kwargs):
    """
    Decide what the test lock answers when the flow probes its capacity.

    Allocation builds a throwaway provider instance to ask the lock how many
    slots it has; ``auto_setup_mock_lock`` is what makes the test platform
    resolve to MockLCMLock in the first place.
    """
    return patch.object(
        MockLCMLock,
        "async_get_capabilities",
        new_callable=AsyncMock,
        **capabilities_mock_kwargs,
    )


def _capabilities_with_slots(num_slots: int) -> LockCapabilities:
    """Build PIN-capable capabilities advertising ``num_slots`` slots."""
    return LockCapabilities(
        supports_user_management=False,
        max_users=num_slots,
        credential_types={
            CredentialType.PIN: CredentialTypeCapability(
                num_slots=num_slots,
                min_length=4,
                max_length=8,
                supports_learn=False,
            )
        },
    )


async def test_config_flow_yaml_rejects_slot_beyond_lock_capacity(
    hass: HomeAssistant, mock_lock_config_entry
):
    """More users than the lock can hold is caught before the entry exists."""
    flow_id = await _start_yaml_config_flow(hass)

    with _capacity_probe(return_value=_capabilities_with_slots(30)):
        result = await async_configure_flow(
            hass,
            flow_id,
            {
                CONF_USERS: {
                    f"User {n}": {CONF_ENABLED: True, CONF_PIN: f"{2000 + n}"}
                    for n in range(1, 32)
                }
            },
        )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "too_many_users"}
    assert result["description_placeholders"]["num_users"] == "31"
    assert result["description_placeholders"]["num_slots"] == "30"


async def test_config_flow_yaml_accepts_slot_within_capacity(
    hass: HomeAssistant, mock_lock_config_entry
):
    """A slot inside the advertised range still creates the entry."""
    flow_id = await _start_yaml_config_flow(hass)

    with _capacity_probe(return_value=_capabilities_with_slots(30)):
        result = await async_configure_flow(
            hass,
            flow_id,
            {CONF_USERS: {"User 30": {CONF_ENABLED: True, CONF_PIN: "2222"}}},
        )

    assert result["type"] == "create_entry"


async def test_setup_refuses_when_a_lock_has_no_provider(
    hass: HomeAssistant, mock_lock_config_entry
):
    """A lock we cannot build a provider for is unread, not empty.

    Lock Code Manager will still write to it once the entry loads, so
    allocation must not issue numbers it was never able to check against it.
    """
    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    with patch(
        "custom_components.lock_code_manager.ha.allocation.build_lock_instance",
        side_effect=LockQuerySkipped(LOCK_1_ENTITY_ID, managed=True),
    ):
        result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 2})

    # A form, not an abort: a lock that is merely asleep must not end setup.
    assert result["type"] == "form"
    assert result["step_id"] == "ui"
    assert result["errors"] == {"base": "occupancy_unknown"}
    assert LOCK_1_ENTITY_ID in result["description_placeholders"]["locks"]


async def test_setup_ignores_a_lock_on_an_unsupported_platform(
    hass: HomeAssistant, mock_lock_config_entry
):
    """A lock this integration will not write to cannot constrain numbering."""
    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    with patch(
        "custom_components.lock_code_manager.ha.allocation.build_lock_instance",
        side_effect=LockQuerySkipped(LOCK_1_ENTITY_ID, managed=False),
    ):
        result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 2})

    assert result["type"] == "form"
    assert result["step_id"] == "code_slot"


async def test_setup_reads_the_locks_for_no_entry_at_all(
    hass: HomeAssistant, mock_lock_config_entry
):
    """
    The flow that creates an entry has none yet, and its reads say so.

    What allocation makes of a lock -- above all whether one it cannot build
    a provider for is still one credentials get written to -- is settled by
    the owning entry's configuration, so every read has to carry the entry it
    is made for. Setup is the one case where there is honestly nobody to
    name.
    """
    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    with reading_for() as read_for:
        result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 2})

    assert result["step_id"] == "code_slot"
    assert read_for, "allocation issued numbers without reading a lock"
    assert all(entry is None for entry in read_for)


async def test_editing_reads_the_locks_for_the_entry_being_edited(
    hass: HomeAssistant, mock_lock_config_entry
):
    """The editor names the entry whose locks it is reading."""
    _, entry = await _start_options_flow(hass)
    flow_id = await _start_user_subentry_flow(hass, entry)

    with reading_for() as read_for:
        result = await hass.config_entries.subentries.async_configure(
            flow_id, {CONF_NAME: "Newcomer", CONF_ENABLED: True, CONF_PIN: "9999"}
        )

    assert result["type"] == "create_entry"
    assert read_for, "the editor allocated numbers without reading a lock"
    assert all(read is entry for read in read_for)


async def test_reauth_reads_the_locks_for_the_entry_it_is_repairing(
    hass: HomeAssistant, mock_lock_config_entry, lock_code_manager_config_entry
):
    """Swapping a lock is still a read the entry being repaired asked for."""
    lock_code_manager_config_entry.async_start_reauth(
        hass, context={"lock_entity_id": LOCK_1_ENTITY_ID}
    )
    await hass.async_block_till_done()
    [flow] = lock_code_manager_config_entry.async_get_active_flows(
        hass, {SOURCE_REAUTH}
    )
    assert flow["step_id"] == "reauth_confirm"

    with reading_for() as read_for:
        result = await async_configure_flow(
            hass, flow["flow_id"], {CONF_LOCKS: [LOCK_1_ENTITY_ID, LOCK_2_ENTITY_ID]}
        )

    assert result["type"] == "abort"
    assert result["reason"] == "locks_updated"
    assert read_for, "reauth accepted the new locks without reading them"
    assert all(read is lock_code_manager_config_entry for read in read_for)


async def test_setup_reads_only_as_far_as_it_has_to(
    hass: HomeAssistant, mock_lock_config_entry
):
    """The window starts at the number of users and widens by what is in the way.

    Locks that answer one index per round trip make the width of this read
    its cost, so a lock is never walked to its advertised capacity to place a
    handful of users.
    """
    windows: list[list[int]] = []

    async def _read(self, slots=None):
        scope = sorted(self.managed_slots if slots is None else slots)
        windows.append(scope)
        return {
            slot: (
                SlotCredential.known("0000")
                if slot in (1, 2, 3)
                else SlotCredential.empty()
            )
            for slot in scope
        }

    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    with patch.object(MockLCMLock, "async_get_usercodes", _read):
        result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 2})
        for name, pin in (("Raman", "1111"), ("Alice", "2222")):
            result = await async_configure_flow(
                hass, flow_id, {CONF_NAME: name, CONF_ENABLED: True, CONF_PIN: pin}
            )

    assert result["type"] == "create_entry"
    # Slots 1-3 are taken, so the two users land on 4 and 5.
    assert flow_slots(result) == {"alice": 4, "raman": 5}
    # Every number issued was one that was actually read -- not merely one
    # below the highest read, which would let a gap through if the read ever
    # stops being contiguous.
    assert set(flow_slots(result).values()) <= {
        slot for window in windows for slot in window
    }
    # Asked about 1-2, then only 3-4, then only 5: every index once, and
    # never about the lock's whole capacity.
    assert windows == [[1, 2], [3, 4], [5]]


async def test_setup_does_not_widen_when_nothing_is_in_the_way(
    hass: HomeAssistant, mock_lock_config_entry
):
    """An empty lock costs exactly one read of exactly the users asked for."""
    windows: list[list[int]] = []

    async def _read(self, slots=None):
        scope = sorted(self.managed_slots if slots is None else slots)
        windows.append(scope)
        return dict.fromkeys(scope, SlotCredential.empty())

    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    with patch.object(MockLCMLock, "async_get_usercodes", _read):
        await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 3})

    assert windows == [[1, 2, 3]]


async def test_config_flow_ui_rejects_more_users_than_the_lock_holds(
    hass: HomeAssistant, mock_lock_config_entry
):
    """A count the locks cannot hold is refused where it can still be changed.

    Which users get configured does not change which numbers allocation
    issues, so the answer is known as soon as the count is.
    """
    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    probe_capabilities = _capacity_probe(return_value=_capabilities_with_slots(2))
    with probe_capabilities, _holding():
        result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 3})

    # A form, not an abort: the user can lower the count and carry on.
    assert result["type"] == "form"
    assert result["step_id"] == "ui"
    assert result["errors"] == {"base": "too_many_users"}
    assert result["description_placeholders"]["num_users"] == "3"
    assert result["description_placeholders"]["num_slots"] == "2"

    with probe_capabilities, _holding():
        result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 2})

    assert result["type"] == "form"
    assert result["step_id"] == "code_slot"


async def test_a_refused_count_reports_only_what_it_can_stand_behind(
    hass: HomeAssistant, mock_lock_config_entry
):
    """The refusal states the capacity and the count, and promises no maximum.

    It cannot promise one: occupancy is known only as far as the window that
    was read, so any "you may have N" computed from the lock's full capacity
    can be too high -- and the user who follows it is refused again.
    """
    strings = json.loads(
        Path("custom_components/lock_code_manager/strings.json").read_text()
    )
    message = strings["config"]["error"]["numbers_needed_exceed_capacity"]

    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    # Nine of the ten slots are taken, well past the window the count asks for.
    with (
        _capacity_probe(return_value=_capabilities_with_slots(10)),
        _holding(*range(1, 10)),
    ):
        result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 8})

    assert result["errors"] == {"base": "numbers_needed_exceed_capacity"}
    supplied = result["description_placeholders"]
    assert not {
        name for name in re.findall(r"\{(\w+)\}", message) if name not in supplied
    }
    # No count is offered, so there is none to be wrong about.
    assert "room" not in message and "room" not in supplied


async def test_config_flow_capacity_check_skipped_when_lock_unreachable(
    hass: HomeAssistant, mock_lock_config_entry
):
    """
    An unreachable lock must not block configuration.

    Capabilities need the lock awake, so a sleeping battery lock would
    otherwise make the flow unusable. The write-time check still covers it.
    """
    flow_id = await _start_yaml_config_flow(hass)

    with _capacity_probe(side_effect=LockDisconnected("lock asleep")):
        result = await async_configure_flow(
            hass,
            flow_id,
            {CONF_USERS: {"User 50": {CONF_ENABLED: True, CONF_PIN: "2222"}}},
        )

    assert result["type"] == "create_entry"


async def test_config_flow_yaml_says_a_lock_cannot_hold_pins(
    hass: HomeAssistant, mock_lock_config_entry
):
    """
    A lock that answered with no usable PIN slots is refused, with its reason.

    Unlike an unreachable lock, waiting will not fix it. Skipped, it would
    only fail later as a read that "could not read the existing codes"
    (issue #1936).
    """
    flow_id = await _start_yaml_config_flow(hass)

    with _capacity_probe(side_effect=LockCannotHoldPins("re-interview it")):
        result = await async_configure_flow(
            hass,
            flow_id,
            {CONF_USERS: {"User 1": {CONF_ENABLED: True, CONF_PIN: "2222"}}},
        )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "lock_cannot_hold_pins"}
    assert result["description_placeholders"]["reason"] == "re-interview it"


async def test_config_flow_ui_says_a_lock_cannot_hold_pins(
    hass: HomeAssistant, mock_lock_config_entry
):
    """The UI flow's allocation gives the same refusal, not "occupancy unknown"."""
    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    with _capacity_probe(side_effect=LockCannotHoldPins("re-interview it")):
        result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 2})

    assert result["errors"] == {"base": "lock_cannot_hold_pins"}
    assert result["description_placeholders"]["reason"] == "re-interview it"


async def test_config_flow_capacity_check_skipped_when_capacity_unknown(
    hass: HomeAssistant, mock_lock_config_entry
):
    """``num_slots`` of 0 is "unknown", not "no slots", so it cannot reject."""
    flow_id = await _start_yaml_config_flow(hass)

    with _capacity_probe(return_value=_capabilities_with_slots(0)):
        result = await async_configure_flow(
            hass,
            flow_id,
            {CONF_USERS: {"User 50": {CONF_ENABLED: True, CONF_PIN: "2222"}}},
        )

    assert result["type"] == "create_entry"


async def test_config_flow_capacity_check_skipped_when_lock_allocates_index(
    hass: HomeAssistant, mock_lock_config_entry
):
    """
    A provider that allocates its own credential index is not slot-bounded.

    Matter picks the next free index, so a high slot number is legal there and
    the flow must not query capabilities or reject it.
    """
    flow_id = await _start_yaml_config_flow(hass)

    capabilities = AsyncMock(return_value=_capabilities_with_slots(30))
    with (
        patch.object(
            MockLCMLock,
            "credential_index_follows_slot",
            new_callable=PropertyMock,
            return_value=False,
        ),
        patch.object(MockLCMLock, "async_get_capabilities", capabilities),
        patch.object(MockLCMLock, "async_get_users", AsyncMock(return_value=[])),
    ):
        result = await async_configure_flow(
            hass,
            flow_id,
            {CONF_USERS: {"User 50": {CONF_ENABLED: True, CONF_PIN: "2222"}}},
        )

    assert result["type"] == "create_entry"
    # Bailing before the read is the point: the answer would be irrelevant.
    capabilities.assert_not_called()


async def test_config_flow_capacity_check_survives_unexpected_error(
    hass: HomeAssistant, mock_lock_config_entry, caplog: pytest.LogCaptureFixture
):
    """
    An unexpected provider error must not take the config flow down with it.

    Validation is advisory; a provider raising something outside the Lock Code
    Manager hierarchy should degrade to "not checked", not a broken flow.
    """
    flow_id = await _start_yaml_config_flow(hass)

    with _capacity_probe(side_effect=RuntimeError("provider blew up")):
        result = await async_configure_flow(
            hass,
            flow_id,
            {CONF_USERS: {"User 50": {CONF_ENABLED: True, CONF_PIN: "2222"}}},
        )

    assert result["type"] == "create_entry"
    assert "provider blew up" in caplog.text


async def test_config_flow_ui_accepts_a_name_containing_a_pipe(
    hass: HomeAssistant, mock_lock_config_entry
):
    """A "|" in a name is ordinary text now, not a rejected character.

    It was rejected only while entity and device identifiers were keyed by the
    name and delimited by "|". They are keyed by the slot number, so nothing
    parses a name any more and the restriction had no reason left.
    """
    flow_id = await _start_ui_config_flow(hass)

    result = await async_configure_flow(
        hass, flow_id, {CONF_NAME: "Ra|man", CONF_ENABLED: True, CONF_PIN: "1234"}
    )

    assert result["type"] == "form"
    assert not result["errors"]


async def test_config_flow_ui_rejects_a_missing_name(
    hass: HomeAssistant, mock_lock_config_entry
):
    """A slot must be named, because the name is becoming the identity.

    Now the ONLY rule left in this branch: the separator rule that used to
    share it is gone, and removing it left the error path with no test at all.
    """
    flow_id = await _start_ui_config_flow(hass)

    result = await async_configure_flow(
        hass, flow_id, {CONF_NAME: "   ", CONF_ENABLED: True, CONF_PIN: "1234"}
    )

    assert result["type"] == "form"
    assert result["errors"] == {CONF_NAME: "name_required"}


async def test_config_flow_ui_rejects_duplicate_name(
    hass: HomeAssistant, mock_lock_config_entry
):
    """Two slots in one entry cannot share a name, ignoring case."""
    flow_id = await _start_ui_config_flow(hass)

    result = await async_configure_flow(
        hass, flow_id, {CONF_NAME: "Raman", CONF_ENABLED: True, CONF_PIN: "1234"}
    )
    assert result["type"] == "form"
    assert not result["errors"]

    result = await async_configure_flow(
        hass, flow_id, {CONF_NAME: "  raman  ", CONF_ENABLED: True, CONF_PIN: "5678"}
    )

    assert result["type"] == "form"
    assert result["errors"] == {CONF_NAME: "name_not_unique"}


@pytest.mark.parametrize(
    ("users", "expected_error"),
    [
        (
            # Two keys, one person: the editor cannot represent a duplicate
            # name, but it can still represent two spellings of one.
            {
                "Raman": {CONF_ENABLED: True, CONF_PIN: "1234"},
                " raman ": {CONF_ENABLED: True, CONF_PIN: "5678"},
            },
            "name_not_unique",
        ),
        # name_required is test_a_blank_yaml_name_names_the_slot_it_came_from.
    ],
)
async def test_config_flow_yaml_enforces_name_rules(
    hass: HomeAssistant, mock_lock_config_entry, users, expected_error
):
    """The YAML path enforces the same name rules as the single-slot path.

    Without this the migration's repair could be undone by the very next
    submission, and the options flow -- the only way to edit slots after
    setup -- goes through the same validator.
    """
    flow_id = await _start_yaml_config_flow(hass)

    with _holding():
        result = await async_configure_flow(hass, flow_id, {CONF_USERS: users})

    assert result["type"] == "form"
    assert result["errors"] == {"base": expected_error}


async def test_a_slot_keyed_block_is_rejected_not_reinterpreted(
    hass: HomeAssistant, mock_lock_config_entry
):
    """A block still keyed by slot number is rejected, not silently accepted.

    The editor takes users keyed by name. A slot-keyed block submitted by
    hand -- or pasted from a previous release -- is a different shape, and
    accepting it would key users by the digits that used to be slots.
    """
    flow_id = await _start_yaml_config_flow(hass)

    with _holding():
        result = await async_configure_flow(
            hass, flow_id, {CONF_USERS: {1: {CONF_ENABLED: True, CONF_PIN: "1234"}}}
        )

    assert result["type"] == "form"
    # Named for what it is, rather than the generic parse failure: those
    # digits would otherwise coerce into users literally called "1".
    assert result["errors"] == {"base": "users_keyed_by_slot"}


async def test_every_name_error_supplies_what_its_message_asks_for(
    hass: HomeAssistant, mock_lock_config_entry
):
    """A message that names a placeholder must be given one.

    Home Assistant renders these through IntlMessageFormat, which raises on a
    missing argument -- so the user sees a translation error where the
    explanation should be. The user-facing paths have no slot number to give,
    which is why their wording must not ask for one.
    """
    strings = json.loads(
        Path("custom_components/lock_code_manager/strings.json").read_text()
    )

    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})
    with _holding():
        await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 2})

    for user_input in (
        {CONF_NAME: "", CONF_ENABLED: True, CONF_PIN: "1111"},
        {CONF_NAME: "Raman", CONF_ENABLED: True, CONF_PIN: "1111"},
        {CONF_NAME: "raman ", CONF_ENABLED: True, CONF_PIN: "2222"},
    ):
        with _holding():
            result = await async_configure_flow(hass, flow_id, user_input)
        for key in (result.get("errors") or {}).values():
            message = strings["config"]["error"][key]
            supplied = result.get("description_placeholders") or {}
            missing = {
                name
                for name in re.findall(r"\{(\w+)\}", message)
                if name not in supplied
            }
            assert not missing, f"{key} renders {missing} with nothing to fill them"


async def test_an_impossible_count_is_refused_without_asking_a_lock(
    hass: HomeAssistant, mock_lock_config_entry
):
    """A count no lock could hold must not be read for first.

    The window starts at the number of users, so a mistyped 500 would
    otherwise be 500 round trips on a lock that answers one index at a time
    -- each one holding the operation lock -- before the flow says the lock
    has three slots.
    """
    reads: list[int] = []

    async def _read(self, slots=None):
        scope = list(self.managed_slots if slots is None else slots)
        reads.append(max(scope, default=0))
        return dict.fromkeys(scope, SlotCredential.empty())

    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    probe_capabilities = _capacity_probe(return_value=_capabilities_with_slots(3))
    with (
        probe_capabilities,
        patch.object(MockLCMLock, "async_get_usercodes", _read),
    ):
        result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 500})

    assert result["errors"] == {"base": "too_many_users"}
    assert reads == [], "the lock was read before the count was refused"


async def test_claims_above_the_window_do_not_widen_the_read(
    hass: HomeAssistant, mock_lock_config_entry
):
    """Numbers another entry holds far above the window cost nothing to read.

    Occupancy is counted within the window, not across everything known, so
    claims the window never reaches cannot push it wider. Counting them would
    make a lock with a high-numbered neighbour entry read far past what
    placing these users needs.
    """
    windows: list[int] = []

    async def _read(self, slots=None):
        scope = list(self.managed_slots if slots is None else slots)
        windows.append(max(scope, default=0))
        return dict.fromkeys(scope, SlotCredential.empty())

    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    with (
        patch(
            "custom_components.lock_code_manager.ha.allocation.slots_configured_on",
            return_value=set(range(90, 100)),
        ),
        patch.object(MockLCMLock, "async_get_usercodes", _read),
    ):
        result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 3})

    assert result["step_id"] == "code_slot"
    assert windows == [3], "another entry's distant claims widened the read"


async def test_a_lock_that_allocates_its_own_index_skips_what_writing_would_adopt(
    hass: HomeAssistant, mock_lock_config_entry
):
    """
    Allocation skips an index a self-indexing lock would adopt (#1684).

    Writing slot n on such a lock (Matter) adopts an untagged user holding a
    PIN at credential index n, renaming them and writing over their PIN. A
    user tagged as Lock Code Manager's is its own, and is not in the way.
    """

    def _user(user_id: int, name: str, index: int) -> User:
        credential = Credential(CredentialType.PIN, index, SlotCredential.unreadable())
        return User(user_id=user_id, name=name, credentials=[credential])

    users = [_user(1, "Mom", 1), _user(2, "lcm:2:Old", 2)]
    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    with (
        patch.object(
            MockLCMLock,
            "credential_index_follows_slot",
            new_callable=PropertyMock,
            return_value=False,
        ),
        patch.object(MockLCMLock, "async_get_users", AsyncMock(return_value=users)),
    ):
        await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 2})
        for name, pin in (("Raman", "1111"), ("Priya", "2222")):
            result = await async_configure_flow(
                hass, flow_id, {CONF_NAME: name, CONF_ENABLED: True, CONF_PIN: pin}
            )

    assert result["type"] == "create_entry"
    # 1 is Mom's; 2 is free, its tagged user being Lock Code Manager's own.
    assert sorted(flow_slots(result).values()) == [2, 3]


@pytest.mark.parametrize(
    ("target", "boom"),
    [
        ("build_lock_instance", RuntimeError("provider blew up")),
        ("async_get_usercodes", TimeoutError("node asleep")),
    ],
)
async def test_a_lock_that_fails_unexpectedly_is_unknown_not_empty(
    hass: HomeAssistant, mock_lock_config_entry, target: str, boom: Exception
):
    """Any failure to answer has to read as unknown, not as an empty lock.

    Only errors this integration defines are promised; a provider can still
    raise something else. Letting that escape kills the flow, and the one
    reading it must never become "no numbers are taken".
    """
    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    if target == "build_lock_instance":
        patcher = patch(
            "custom_components.lock_code_manager.ha.allocation.build_lock_instance",
            side_effect=boom,
        )
    else:
        patcher = patch.object(MockLCMLock, target, AsyncMock(side_effect=boom))

    with patcher:
        result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 2})

    # A form, not an abort: a lock that is merely asleep must not end setup.
    assert result["type"] == "form"
    assert result["step_id"] == "ui"
    assert result["errors"] == {"base": "occupancy_unknown"}
    assert LOCK_1_ENTITY_ID in result["description_placeholders"]["locks"]


async def test_a_count_that_fits_can_still_need_numbers_that_do_not(
    hass: HomeAssistant, mock_lock_config_entry
):
    """Codes already on the lock push the last user past the capacity.

    Three users fit in four slots, so the bare count is accepted. Widening
    around the two codes already there needs a fifth number, and that is
    where it is refused.
    """
    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    # Three users fit in four slots; slots 1 and 2 are taken, so they would
    # land on 3, 4 and 5 -- and 5 does not exist.
    with _capacity_probe(return_value=_capabilities_with_slots(4)), _holding(1, 2):
        result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 3})

    assert result["errors"] == {"base": "numbers_needed_exceed_capacity"}
    # The count the user chose, and the number their last user would need.
    # Reporting either in the other's place makes the sentence false.
    assert result["description_placeholders"]["num_users"] == "3"
    assert result["description_placeholders"]["needed"] == "5"
    assert result["description_placeholders"]["num_slots"] == "4"


async def test_choosing_the_ui_path_reads_no_lock_on_the_way_in(
    hass: HomeAssistant, mock_lock_config_entry
):
    """Only the path that needs a full read pays for one.

    Picking locks used to read every one of them up front, for the benefit of
    a confirmation only the YAML path shows. The path that chooses numbers
    itself reads what it needs, when it knows how much of the lock that is.
    """
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    flow_id = result["flow_id"]

    result = await async_configure_flow(
        hass, flow_id, {CONF_NAME: "test", CONF_LOCKS: [LOCK_1_ENTITY_ID]}
    )
    assert result["step_id"] == "choose_path"

    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    windows: list[list[int]] = []

    async def _read(self, slots=None):
        scope = sorted(self.managed_slots if slots is None else slots)
        windows.append(scope)
        return {slot: SlotCredential.empty() for slot in scope}

    with patch.object(MockLCMLock, "async_get_usercodes", _read):
        result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 1})

    assert result["step_id"] == "code_slot"
    # Only the numbers it is about to issue were read, not the lock's range.
    assert windows == [[1]]


async def test_a_nearly_full_lock_is_read_once_through(
    hass: HomeAssistant, mock_lock_config_entry
):
    """No index is asked about twice, however many passes it takes.

    Widening from the count re-reading everything each pass costs a lock
    holding codes low down several times its own capacity to place a couple
    of users -- on the providers that answer one index per round trip, that
    is the cost this whole approach exists to avoid.
    """
    asked: list[int] = []
    occupied = set(range(1, 30))

    async def _read(self, slots=None):
        scope = sorted(self.managed_slots if slots is None else slots)
        asked.extend(scope)
        return {
            slot: (
                SlotCredential.known("0000")
                if slot in occupied
                else SlotCredential.empty()
            )
            for slot in scope
        }

    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    with patch.object(MockLCMLock, "async_get_usercodes", _read):
        result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 2})

    assert result["step_id"] == "code_slot"
    # The users land on 30 and 31, so 31 indices are read -- each exactly once.
    assert sorted(asked) == list(range(1, 32))
    assert len(asked) == len(set(asked)), "an index was read more than once"

    for name, pin in (("Raman", "1111"), ("Alice", "2222")):
        result = await async_configure_flow(
            hass, flow_id, {CONF_NAME: name, CONF_ENABLED: True, CONF_PIN: pin}
        )
    assert result["type"] == "create_entry"
    assert set(flow_slots(result).values()) <= set(asked)


async def test_numbers_another_entry_manages_are_stepped_over(
    hass: HomeAssistant, mock_lock_config_entry, lock_code_manager_config_entry
):
    """A slot another entry holds on the same lock is not handed out twice.

    This replaced a loud refusal (`slots_already_configured`) with quietly
    routing around it, so it is the whole of what stops two entries writing
    the same credential index -- and the case that matters is a neighbour
    holding a LOW number the new users have to step over.
    """
    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    # The existing entry manages slots 1 and 2 on this lock; the lock itself
    # holds nothing, so only the neighbour's claim can push the users up.
    with _holding():
        await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 2})
        for name, pin in (("Raman", "1111"), ("Alice", "2222")):
            result = await async_configure_flow(
                hass, flow_id, {CONF_NAME: name, CONF_ENABLED: True, CONF_PIN: pin}
            )

    assert result["type"] == "create_entry"
    assert flow_slots(result) == {"alice": 3, "raman": 4}


async def test_a_blank_yaml_name_names_the_slot_it_came_from(
    hass: HomeAssistant, mock_lock_config_entry
):
    """The YAML path can say which slot failed, and its message does."""
    strings = json.loads(
        Path("custom_components/lock_code_manager/strings.json").read_text()
    )
    flow_id = await _start_yaml_config_flow(hass)

    with _holding():
        result = await async_configure_flow(
            hass,
            flow_id,
            {CONF_USERS: {"   ": {CONF_ENABLED: True, CONF_PIN: "1234"}}},
        )

    assert result["errors"] == {"base": "name_required"}
    assert result["description_placeholders"]["name"] == "   "
    message = strings["config"]["error"]["name_required"]
    assert not {
        name
        for name in re.findall(r"\{(\w+)\}", message)
        if name not in result["description_placeholders"]
    }


async def test_an_empty_lock_numbers_users_from_one(
    hass: HomeAssistant, mock_lock_config_entry
):
    """With nothing in the way, the users take the lowest numbers there are.

    Every other assignment test has codes or a neighbouring entry holding the
    low numbers, so none of them would notice allocation starting from
    somewhere other than 1 -- and starting higher hands out numbers no lock
    was ever read for.
    """
    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    with _holding():
        await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 3})
        for name, pin in (("Raman", "1111"), ("Alice", "2222"), ("Wren", "3333")):
            result = await async_configure_flow(
                hass, flow_id, {CONF_NAME: name, CONF_ENABLED: True, CONF_PIN: pin}
            )

    assert result["type"] == "create_entry"
    assert sorted(flow_slots(result).values()) == [1, 2, 3]


async def test_a_refused_count_comes_back_in_the_box(
    hass: HomeAssistant, mock_lock_config_entry
):
    """The form returns holding what was refused, not its default.

    Otherwise the user who asked for eight is handed the default back and has
    to work out what they typed before they can adjust it.
    """
    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    with _capacity_probe(return_value=_capabilities_with_slots(2)), _holding():
        result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 8})

    assert result["errors"] == {"base": "too_many_users"}
    suggested = [
        key.description["suggested_value"]
        for key in result["data_schema"].schema
        if key == CONF_NUM_USERS and key.description
    ]
    assert suggested == [8]


async def test_the_search_stops_at_the_end_of_the_lock(
    hass: HomeAssistant, mock_lock_config_entry
):
    """A lock cannot hand back a slot it does not have.

    Past its last slot every index answers "occupied" -- there is nothing
    there to report as free -- so a search with no end walks upward forever
    finding nothing. It stops where the lock says its numbers stop.
    """
    highest_asked: list[int] = []

    async def _read(self, slots=None):
        scope = sorted(self.managed_slots if slots is None else slots)
        highest_asked.extend(scope)
        # Ten real slots, all taken; anything beyond simply is not there.
        return {
            slot: (
                SlotCredential.known("0000")
                if slot <= 10
                else SlotCredential.unreadable()
            )
            for slot in scope
        }

    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    with (
        patch.object(MockLCMLock, "async_get_max_slot", AsyncMock(return_value=10)),
        patch.object(MockLCMLock, "async_get_usercodes", _read),
    ):
        result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 2})

    assert result["errors"] == {"base": "numbers_needed_exceed_capacity"}
    # Two users on a lock whose ten slots are all taken: the second would
    # need number 12, and the lock stops at 10.
    assert result["description_placeholders"]["needed"] == "12"
    assert result["description_placeholders"]["num_slots"] == "10"
    assert max(highest_asked) <= 10, "the search read past the end of the lock"


async def test_the_smallest_lock_bounds_the_search(
    hass: HomeAssistant, mock_lock_config_entry
):
    """Every lock in an entry gets the same numbers, so the smallest wins."""
    flow_id = await _init_flow_to_user_step(hass)
    await async_configure_flow(
        hass,
        flow_id,
        {CONF_NAME: "test", CONF_LOCKS: [LOCK_1_ENTITY_ID, LOCK_2_ENTITY_ID]},
    )
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    limits = {LOCK_1_ENTITY_ID: 30, LOCK_2_ENTITY_ID: 4}

    async def _max_slot(self):
        # Keyed by lock rather than call order, so a reordering or an extra
        # call cannot quietly hand back a different bound than the one this
        # test is about.
        return limits[self.lock.entity_id]

    with (
        patch.object(MockLCMLock, "async_get_max_slot", _max_slot),
        _holding(1, 2, 3),
    ):
        result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 2})

    # Three taken means the pair would need numbers 4 and 5, and the smaller
    # lock stops at 4.
    assert result["errors"] == {"base": "numbers_needed_exceed_capacity"}
    assert result["description_placeholders"]["num_slots"] == "4"
    assert result["description_placeholders"]["error_lock"] == LOCK_2_ENTITY_ID


async def test_a_count_past_the_range_is_refused_before_reading(
    hass: HomeAssistant, mock_lock_config_entry
):
    """The count itself is bounded, not only each widening after it.

    A count that already runs past the lock's last slot walks off the end on
    the way in, and on a lock that reads past-end as free it would be handed
    every one of those numbers.
    """
    reads: list[int] = []

    async def _read(self, slots=None):
        scope = sorted(self.managed_slots if slots is None else slots)
        reads.extend(scope)
        return dict.fromkeys(scope, SlotCredential.empty())

    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    with (
        patch.object(MockLCMLock, "async_get_max_slot", AsyncMock(return_value=5)),
        patch.object(MockLCMLock, "async_get_usercodes", _read),
    ):
        result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 20})

    assert result["type"] == "form"
    assert result["errors"] == {"base": "too_many_users"}
    assert result["description_placeholders"]["num_slots"] == "5"
    assert result["description_placeholders"]["error_lock"] == LOCK_1_ENTITY_ID
    assert reads == [], "the lock was read past its own range"


async def test_the_last_number_a_lock_holds_is_usable(
    hass: HomeAssistant, mock_lock_config_entry
):
    """The bound is the highest usable number, not one past it."""
    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    # Four of five slots taken: the one user must land on 5, the last one.
    with (
        patch.object(MockLCMLock, "async_get_max_slot", AsyncMock(return_value=5)),
        _holding(1, 2, 3, 4),
    ):
        await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 1})
        result = await async_configure_flow(
            hass, flow_id, {CONF_NAME: "Raman", CONF_ENABLED: True, CONF_PIN: "1111"}
        )

    assert result["type"] == "create_entry"
    assert flow_slots(result) == {"raman": 5}


async def test_a_lock_that_allocates_its_own_index_does_not_bound_the_search(
    hass: HomeAssistant, mock_lock_config_entry
):
    """What a self-indexing lock holds cannot cap another lock's numbering.

    Without the skip, a Matter lock advertising a handful of credentials
    would silently cap every slot number in the entry.
    """
    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    with (
        patch.object(
            MockLCMLock,
            "credential_index_follows_slot",
            new_callable=PropertyMock,
            return_value=False,
        ),
        patch.object(MockLCMLock, "async_get_max_slot", AsyncMock(return_value=2)),
        patch.object(MockLCMLock, "async_get_users", AsyncMock(return_value=[])),
    ):
        result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 8})

    # Its answer of 2 is not consulted, so eight users are fine.
    assert result["type"] == "form"
    assert result["step_id"] == "code_slot"


async def test_no_lock_that_can_answer_leaves_our_own_limit(
    hass: HomeAssistant, mock_lock_config_entry
):
    """With nothing able to say, the refusal is ours and says so.

    Naming it as a lock's capacity would tell the user to re-interview a lock
    over a number the lock never reported.
    """
    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    # An ordinary lock that simply does not report a range -- the common
    # case, not an exotic one. It must not be named as the source of a limit
    # it never gave, or the user is sent to re-interview it over a number it
    # never reported.
    with patch.object(MockLCMLock, "async_get_max_slot", AsyncMock(return_value=None)):
        result = await async_configure_flow(
            hass, flow_id, {CONF_NUM_USERS: MAX_SEARCHED_SLOT + 1}
        )

    assert result["errors"] == {"base": "search_limit_reached"}
    assert result["description_placeholders"]["max_slot"] == str(MAX_SEARCHED_SLOT)
    assert "error_lock" not in result["description_placeholders"]


async def test_a_lock_that_reports_its_range_is_the_one_named(
    hass: HomeAssistant, mock_lock_config_entry, lock_code_manager_config_entry
):
    """Only a lock that answered is blamed, and only the smallest one.

    Ties are ordinary -- two locks of a kind answer alike -- so the same lock
    has to be named every time rather than whichever came first.
    """
    flow_id = await _init_flow_to_user_step(hass)
    await async_configure_flow(
        hass,
        flow_id,
        {CONF_NAME: "test", CONF_LOCKS: [LOCK_2_ENTITY_ID, LOCK_1_ENTITY_ID]},
    )
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    # Both answer the same, so the name cannot come from iteration order.
    with patch.object(MockLCMLock, "async_get_max_slot", AsyncMock(return_value=4)):
        result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 9})

    assert result["errors"] == {"base": "too_many_users"}
    assert result["description_placeholders"]["num_slots"] == "4"
    assert result["description_placeholders"]["error_lock"] == min(
        [LOCK_1_ENTITY_ID, LOCK_2_ENTITY_ID]
    )


@pytest.mark.parametrize(
    ("reason", "managed"),
    [("not in the entity registry", True), ("an unsupported platform", False)],
)
async def test_a_lock_that_cannot_be_built_says_whether_it_is_ours(
    hass: HomeAssistant, mock_lock_config_entry, reason: str, managed: bool
) -> None:
    """
    Whether Lock Code Manager writes to it decides whether it bounds numbers.

    A lock this integration writes to constrains allocation even when it
    cannot be read; one on a platform it does not support constrains nothing,
    because nothing will ever be written there.
    """
    ent_reg = er.async_get(hass)
    if managed:
        entity_id = "lock.never_registered"
    else:
        entity_id = ent_reg.async_get_or_create(
            "lock", "some_other_integration", "unique"
        ).entity_id

    with pytest.raises(LockQuerySkipped) as raised:
        build_lock_instance(hass, dr.async_get(hass), ent_reg, None, entity_id)

    assert raised.value.managed is managed


async def test_a_skipped_lock_read_names_the_entry_that_asked(
    hass: HomeAssistant,
    mock_lock_config_entry,
    lock_code_manager_config_entry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Giving up on a lock has to say who gave up on it.

    Locks are shared between entries, so the lock alone does not identify
    the read that stopped: whoever reads the log has to be able to tell
    which entry's configuration to go and look at. Setup is the one caller
    with honestly nobody to name.
    """
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    def _asked_by(config_entry) -> str:
        caplog.clear()
        with caplog.at_level(logging.WARNING), pytest.raises(LockQuerySkipped):
            build_lock_instance(
                hass, dev_reg, ent_reg, config_entry, "lock.never_registered"
            )
        [record] = [
            record for record in caplog.records if record.name.endswith("ha.allocation")
        ]
        asked_by, lock_entity_id = record.args
        assert lock_entity_id == "lock.never_registered"
        return asked_by

    assert (
        _asked_by(lock_code_manager_config_entry)
        == lock_code_manager_config_entry.entry_id
    )
    assert _asked_by(None) == "New entry"


async def test_setup_refuses_when_a_lock_cannot_be_read(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """
    An unreadable lock stops allocation rather than being assumed empty.

    Issuing a number a lock never answered about could overwrite a credential
    somebody programmed by hand.
    """
    flow_id = await _start_yaml_config_flow(hass)

    async def _unreadable(self, slots=None):
        raise LockCodeManagerError("lock is asleep")

    with patch.object(MockLCMLock, "async_get_usercodes", _unreadable):
        result = await async_configure_flow(
            hass,
            flow_id,
            {CONF_USERS: {"Raman": {CONF_ENABLED: True, CONF_PIN: "1234"}}},
        )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "occupancy_unknown"}


async def test_editing_refuses_when_a_lock_cannot_be_read(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """The editor answers to the same refusal setup does."""
    _, entry = await _start_options_flow(hass)
    flow_id = await _start_user_subentry_flow(hass, entry)

    async def _unreadable(self, slots=None):
        raise LockCodeManagerError("lock is asleep")

    with patch.object(MockLCMLock, "async_get_usercodes", _unreadable):
        result = await hass.config_entries.subentries.async_configure(
            flow_id, {CONF_NAME: "Newcomer", CONF_ENABLED: True, CONF_PIN: "9999"}
        )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "occupancy_unknown"}


async def test_a_lock_whose_config_entry_is_gone_is_skipped(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """A registry row can outlive the entry that created it."""
    ent_reg = er.async_get(hass)
    orphan = ent_reg.async_get_or_create(
        "lock", "test", "orphaned", config_entry=mock_lock_config_entry
    )
    ent_reg.async_update_entity(orphan.entity_id, config_entry_id=None)

    with pytest.raises(LockQuerySkipped) as raised:
        build_lock_instance(hass, dr.async_get(hass), ent_reg, None, orphan.entity_id)

    # Ours, so it still bounds the numbers even unread.
    assert raised.value.managed is True


async def test_an_entry_may_reuse_a_number_it_just_released(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """
    An entry's own numbers are not a constraint on itself.

    The ones it keeps are held by tenure; the one it is releasing in the very
    same submission is free. Counting them as taken pushed every replacement
    onto a higher number, so an entry edited enough times would run out of
    room on a lock with plenty left.
    """
    _, entry = await _start_options_flow(hass)
    # "User 1" held slot 1 and is gone.
    hass.config_entries.async_remove_subentry(
        entry,
        next(iter(entry.subentries)),
    )
    flow_id = await _start_user_subentry_flow(hass, entry)

    with _holding():
        result = await hass.config_entries.subentries.async_configure(
            flow_id, {CONF_NAME: "Replacement", CONF_ENABLED: True, CONF_PIN: "5555"}
        )

    assert result["data"][CONF_SLOT] == 1


async def test_another_entry_still_holds_its_numbers(
    hass: HomeAssistant, mock_lock_config_entry, lock_code_manager_config_entry
) -> None:
    """Excluding an entry from its own claims must not excuse anyone else's."""
    _, entry = await _start_options_flow(hass, locks=[LOCK_1_ENTITY_ID])
    flow_id = await _start_user_subentry_flow(hass, entry)

    with _holding():
        result = await hass.config_entries.subentries.async_configure(
            flow_id, {CONF_NAME: "Newcomer", CONF_ENABLED: True, CONF_PIN: "5555"}
        )

    taken = get_entry_config(lock_code_manager_config_entry).slot_numbers
    assert result["data"][CONF_SLOT] not in set(taken)


async def test_editing_keeps_what_the_form_never_asked_about(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """
    An entry carries more than this form knows about.

    Building the saved data by hand drops every key the form does not ask
    for, silently, on the first edit.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="test",
        unique_id="carries-extra",
        data={
            CONF_LOCKS: [LOCK_1_ENTITY_ID],
            "written_by_something_else": {"kept": True},
        },
        subentries_data=user_subentries(
            {1: {CONF_NAME: "User 1", CONF_ENABLED: True, CONF_PIN: "1234"}}
        ),
    )
    entry.add_to_hass(hass)
    await _async_load(hass, entry)
    started = await hass.config_entries.options.async_init(entry.entry_id)

    result = await hass.config_entries.options.async_configure(
        started["flow_id"], {CONF_LOCKS: [LOCK_1_ENTITY_ID]}
    )

    assert result["data"]["written_by_something_else"] == {"kept": True}


async def test_the_editor_refuses_a_condition_entity_the_guided_path_would(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """
    One field, one rule, whichever route writes it.

    Some integrations' switches and binary sensors do not describe access at
    all, so the guided path refuses them. An editor that accepted them would
    be a way around that, and the entity would gate a credential on a state
    that means something else entirely.
    """
    ent_reg = er.async_get(hass)
    excluded = ent_reg.async_get_or_create(
        "switch", next(iter(EXCLUDED_CONDITION_PLATFORMS)), "unique"
    )

    flow_id = await _start_yaml_config_flow(hass)
    with _holding():
        result = await async_configure_flow(
            hass,
            flow_id,
            {
                CONF_USERS: {
                    "Raman": {
                        CONF_ENABLED: True,
                        CONF_PIN: "1234",
                        CONF_CONDITION: excluded.entity_id,
                    }
                }
            },
        )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "excluded_platform"}
    assert result["description_placeholders"]["name"] == "Raman"


async def test_reauth_reports_a_lock_too_small_for_the_existing_slots(
    hass: HomeAssistant, mock_lock_config_entry, lock_code_manager_config_entry
) -> None:
    """
    Swapping in a smaller lock is refused, naming it and its capacity.

    Reauth is the one place an already-valid slot set can stop fitting: the
    numbers were checked against the lock they were issued for, and reauth
    moves them onto a different one. Accepting it would leave every slot past
    the new lock's range writing forever against an index it does not have.
    """
    entry = lock_code_manager_config_entry
    entry.async_start_reauth(hass, context={"lock_entity_id": LOCK_1_ENTITY_ID})
    await hass.async_block_till_done()

    [flow] = entry.async_get_active_flows(hass, {SOURCE_REAUTH})
    with _capacity_probe(return_value=_capabilities_with_slots(1)):
        result = await async_configure_flow(
            hass, flow["flow_id"], {CONF_LOCKS: [LOCK_1_ENTITY_ID]}
        )

    assert result["errors"] == {"base": "slot_out_of_range"}
    assert result["description_placeholders"]["num_slots"] == "1"
    assert result["description_placeholders"]["out_of_range_slots"] == "2"


async def test_options_flow_refuses_a_lock_too_small_for_the_existing_slots(
    hass: HomeAssistant, mock_lock_config_entry, lock_code_manager_config_entry
) -> None:
    """
    Adding a lock that cannot hold the entry's numbers is refused here.

    The users are not on this form, but the numbers they hold are what a
    lock added here has to be able to hold. Reauth already checks this when
    it swaps a lock; the options flow lost the check when the users moved
    off it (#1514 review), so a too-small lock was accepted here and then
    refused at write time, one slot at a time, as a connectivity warning.
    """
    entry = lock_code_manager_config_entry
    result = await hass.config_entries.options.async_init(entry.entry_id)

    with _capacity_probe(return_value=_capabilities_with_slots(1)):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_LOCKS: [LOCK_1_ENTITY_ID]}
        )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "slot_out_of_range"}
    assert result["description_placeholders"]["num_slots"] == "1"
    assert result["description_placeholders"]["out_of_range_slots"] == "2"
    _assert_options_error_renders(result)


async def _async_add_lock_2(hass: HomeAssistant) -> dict[str, Any]:
    """Add lock 2 to an entry on lock 1 whose users hold slots 1 and 2."""
    entry = _entry_with_users(
        hass,
        [LOCK_1_ENTITY_ID],
        {
            "User 1": {CONF_ENABLED: True, CONF_PIN: "1234"},
            "User 2": {CONF_ENABLED: True, CONF_PIN: "5678"},
        },
    )
    started = await hass.config_entries.options.async_init(entry.entry_id)
    return await hass.config_entries.options.async_configure(
        started["flow_id"], {CONF_LOCKS: [LOCK_1_ENTITY_ID, LOCK_2_ENTITY_ID]}
    )


async def test_options_flow_refuses_a_lock_holding_codes_in_the_entrys_slots(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """
    Regression for #1684: an added lock's codes are not written over.

    The entry's numbers were issued before the lock joined it, so a code set
    at its keypad in one of them is named, and the lock refused. Lock 1 holds
    the same numbers and is not named: it is already the entry's.
    """
    with _holding(2, 3):
        result = await _async_add_lock_2(hass)

    assert result["type"] == "form"
    assert result["errors"] == {"base": "existing_codes"}
    assert result["description_placeholders"] == {
        "error_lock": LOCK_2_ENTITY_ID,
        "slots": "2",
    }
    _assert_options_error_renders(result)


async def test_options_flow_says_an_added_lock_cannot_hold_pins(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """
    A lock being added with no usable PIN slots is refused, with its reason.

    Lock 1 gives the same answer and is not named: it is already the
    entry's, its setup failure is a repair, and refusing for it would block
    every edit to the entry.
    """
    with _capacity_probe(side_effect=LockCannotHoldPins("lock.x: re-interview it")):
        result = await _async_add_lock_2(hass)

    assert result["type"] == "form"
    assert result["errors"] == {"base": "lock_cannot_hold_pins"}
    assert result["description_placeholders"]["error_lock"] == LOCK_2_ENTITY_ID
    _assert_options_error_renders(result)


async def test_options_flow_adds_a_lock_beside_one_that_cannot_hold_pins(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """
    The entry's own lock without PIN slots does not refuse adding another.

    Lock 1 is already the entry's, and its setup failure is a repair.
    Refusing for it here would leave the entry unable to take any lock.
    """

    async def capabilities(self: MockLCMLock):
        if self.lock.entity_id == LOCK_1_ENTITY_ID:
            raise LockCannotHoldPins("no PIN slots")
        return _capabilities_with_slots(30)

    with (
        patch.object(MockLCMLock, "async_get_capabilities", capabilities),
        _holding(3),
    ):
        result = await _async_add_lock_2(hass)

    assert result["type"] == "create_entry"
    assert result["data"][CONF_LOCKS] == [LOCK_1_ENTITY_ID, LOCK_2_ENTITY_ID]


async def test_options_flow_adds_a_lock_whose_slots_are_free(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """A code outside the entry's numbers does not keep a lock out."""
    with _holding(3):
        result = await _async_add_lock_2(hass)

    assert result["type"] == "create_entry"
    assert result["data"][CONF_LOCKS] == [LOCK_1_ENTITY_ID, LOCK_2_ENTITY_ID]


async def _async_reauth_onto(
    hass: HomeAssistant, locks: list[str]
) -> tuple[MockConfigEntry, dict[str, Any]]:
    """Reauth an entry on lock 1, its users at slots 1 and 2, onto ``locks``."""
    entry = _entry_with_users(
        hass,
        [LOCK_1_ENTITY_ID],
        {
            "User 1": {CONF_ENABLED: True, CONF_PIN: "1234"},
            "User 2": {CONF_ENABLED: True, CONF_PIN: "5678"},
        },
    )
    entry.async_start_reauth(hass, context={"lock_entity_id": LOCK_1_ENTITY_ID})
    await hass.async_block_till_done()
    [flow] = entry.async_get_active_flows(hass, {SOURCE_REAUTH})
    return entry, await async_configure_flow(hass, flow["flow_id"], {CONF_LOCKS: locks})


async def test_reauth_refuses_a_lock_holding_codes_in_the_entrys_slots(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """
    A lock swapped in by reauth is checked as one the options flow adds (#1693).

    Lock 1 holds the same numbers and is not named: it is already the entry's.
    """
    with _holding(2, 3):
        entry, result = await _async_reauth_onto(
            hass, [LOCK_1_ENTITY_ID, LOCK_2_ENTITY_ID]
        )

    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "existing_codes"}
    # The error names the lock it refuses; the description, the missing one.
    assert result["description_placeholders"]["error_lock"] == LOCK_2_ENTITY_ID
    assert result["description_placeholders"]["lock"] == LOCK_1_ENTITY_ID
    assert result["description_placeholders"]["slots"] == "2"
    assert entry.data[CONF_LOCKS] == [LOCK_1_ENTITY_ID]


async def test_reauth_reports_a_slot_another_entry_already_manages(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """
    Swapping a lock can collide an existing slot set with another entry's.

    Reauth moves an entry's numbers onto a different lock, where they may
    already be spoken for. The error names that lock; the description still
    names the one that is missing.
    """
    _entry_with_users(
        hass,
        [LOCK_2_ENTITY_ID],
        {"Someone": {CONF_ENABLED: True, CONF_PIN: "4321"}},
        title="other",
        unique_id="other",
    )

    entry, result = await _async_reauth_onto(hass, [LOCK_2_ENTITY_ID])

    assert result["errors"] == {"base": "slots_already_configured"}
    placeholders = result["description_placeholders"]
    assert placeholders["error_lock"] == LOCK_2_ENTITY_ID
    assert placeholders["entry_title"] == "other"
    assert placeholders["lock"] == LOCK_1_ENTITY_ID
    assert entry.data[CONF_LOCKS] == [LOCK_1_ENTITY_ID]


async def test_reauth_says_when_the_lock_swapped_in_cannot_report(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """#1581: told first that a keypad code in the entry's slots is replaced."""

    def _cannot_tell(lock) -> None:
        lock.codes = {}
        lock.cannot_tell = {1, 2}

    with when_mock_lock_built(_cannot_tell):
        entry, result = await _async_reauth_onto(hass, [LOCK_2_ENTITY_ID])
        assert result["step_id"] == "cannot_report"
        assert result["description_placeholders"]["lock"] == LOCK_2_ENTITY_ID
        assert result["description_placeholders"]["slots"] == "1, 2"
        assert entry.data[CONF_LOCKS] == [LOCK_1_ENTITY_ID]

        result = await async_configure_flow(hass, result["flow_id"], {})

    assert result["type"] == "abort"
    assert result["reason"] == "locks_updated"
    assert entry.data[CONF_LOCKS] == [LOCK_2_ENTITY_ID]


async def test_reauth_swaps_in_a_lock_that_reports_free_slots(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """A lock that can report and holds nothing in the way is saved at once."""
    with _holding(3):
        entry, result = await _async_reauth_onto(hass, [LOCK_2_ENTITY_ID])

    assert result["type"] == "abort"
    assert result["reason"] == "locks_updated"
    assert entry.data[CONF_LOCKS] == [LOCK_2_ENTITY_ID]


async def test_options_flow_refuses_a_lock_it_cannot_read(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """An added lock that cannot be read is refused, as setup refuses it."""
    with when_mock_lock_built(lambda lock: lock.fail("get")):
        result = await _async_add_lock_2(hass)

    assert result["type"] == "form"
    assert result["errors"] == {"base": "occupancy_unknown"}
    assert result["description_placeholders"] == {"locks": LOCK_2_ENTITY_ID}
    _assert_options_error_renders(result)


def _assert_options_error_renders(result) -> None:
    """
    Assert the options form has a sentence for its error, and all it names.

    The options flow reads its errors from its own section of the strings,
    not the setup flow's, so a key spelled out only for setup renders here as
    the bare key. A sentence naming a placeholder the result does not supply
    fails to render at all.
    """
    strings = json.loads(
        Path("custom_components/lock_code_manager/strings.json").read_text()
    )
    supplied = result.get("description_placeholders") or {}
    for key in result["errors"].values():
        message = strings["options"]["error"][key]
        missing = {
            name for name in re.findall(r"\{(\w+)\}", message) if name not in supplied
        }
        assert not missing, f"{key} renders {missing} with nothing to fill them"


async def _async_set_up(hass: HomeAssistant, *entries: MockConfigEntry) -> None:
    """
    Set these entries up as Home Assistant would, and assert they loaded.

    A loaded entry is read from its runtime data rather than rebuilt from
    the stored entry, and that is the path a running system's flows take.
    Setting up the integration sets up every entry it has.
    """
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    assert all(entry.state is ConfigEntryState.LOADED for entry in entries)
    assert all(
        get_entry_config(entry) is entry.runtime_data.config for entry in entries
    )


class TestOptionsFlowOverlapWithLoadedEntries:
    """
    The options flow's slot overlap check, against entries that are set up.

    A running system reads each entry from its runtime data, so these tests
    set the entries up for real instead of bypassing setup.
    """

    @pytest.fixture(name="bypass_entry_setup_and_unload")
    def run_entry_setup_and_unload_fixture(self) -> Generator[None]:
        """Run the real entry setup and unload instead of bypassing them."""
        yield

    async def test_options_flow_refuses_a_lock_whose_slots_another_entry_manages(
        self, hass: HomeAssistant, mock_lock_config_entry
    ) -> None:
        """
        Adding a lock is refused when another entry manages this entry's numbers on it.

        Each slot on a lock belongs to at most one entry. A lock added here
        arrives carrying numbers that were issued without looking at it, so
        nothing else stops two entries writing the same credential on it.
        """
        other = _entry_with_users(
            hass,
            [LOCK_2_ENTITY_ID],
            {
                "Alice": {CONF_ENABLED: True, CONF_PIN: "1111"},
                "Bob": {CONF_ENABLED: True, CONF_PIN: "2222"},
                "Carol": {CONF_ENABLED: True, CONF_PIN: "3333"},
            },
            title="other",
            unique_id="other",
        )
        entry = _entry_with_users(
            hass,
            [LOCK_1_ENTITY_ID],
            {
                "User 1": {CONF_ENABLED: True, CONF_PIN: "1234"},
                "User 2": {CONF_ENABLED: True, CONF_PIN: "5678"},
            },
        )
        await _async_set_up(hass, other, entry)
        started = await hass.config_entries.options.async_init(entry.entry_id)

        result = await hass.config_entries.options.async_configure(
            started["flow_id"], {CONF_LOCKS: [LOCK_1_ENTITY_ID, LOCK_2_ENTITY_ID]}
        )

        assert result["type"] == "form"
        assert result["step_id"] == "init"
        assert result["errors"] == {"base": "slots_already_configured"}
        # Only the users whose places collide: the other entry's third user
        # does not collide with anyone here.
        assert result["description_placeholders"] == {
            "error_lock": LOCK_2_ENTITY_ID,
            "entry_title": "other",
            "other_users": "Alice, Bob",
            "users": "User 1, User 2",
        }
        _assert_options_error_renders(result)
        assert list(get_entry_config(entry).locks) == [LOCK_1_ENTITY_ID]
        assert not entry.options

    async def test_options_flow_refuses_a_lock_whose_slots_a_disabled_entry_holds(
        self, hass: HomeAssistant, mock_lock_config_entry
    ) -> None:
        """
        A disabled entry's numbers on a lock are still taken.

        Its users keep their numbers while it is switched off, and enabling it
        again would put two entries' credentials on the same slots.
        """
        _entry_with_users(
            hass,
            [LOCK_2_ENTITY_ID],
            {"Alice": {CONF_ENABLED: True, CONF_PIN: "1111"}},
            title="other",
            unique_id="other",
            disabled_by=ConfigEntryDisabler.USER,
        )
        entry = _entry_with_users(
            hass,
            [LOCK_1_ENTITY_ID],
            {"User 1": {CONF_ENABLED: True, CONF_PIN: "1234"}},
        )
        await _async_set_up(hass, entry)
        started = await hass.config_entries.options.async_init(entry.entry_id)

        result = await hass.config_entries.options.async_configure(
            started["flow_id"], {CONF_LOCKS: [LOCK_1_ENTITY_ID, LOCK_2_ENTITY_ID]}
        )

        assert result["errors"] == {"base": "slots_already_configured"}
        assert result["description_placeholders"] == {
            "error_lock": LOCK_2_ENTITY_ID,
            "entry_title": "other",
            "other_users": "Alice",
            "users": "User 1",
        }

    async def test_options_flow_accepts_a_shared_lock_when_the_numbers_differ(
        self, hass: HomeAssistant, mock_lock_config_entry
    ) -> None:
        """
        Sharing a lock with another entry is fine; sharing a slot on it is not.

        The same lock is offered to two entries: the one holding the other
        entry's number is refused, the one holding a different number is not.
        """
        other = _entry_with_users(
            hass,
            [LOCK_2_ENTITY_ID],
            {"Someone": {CONF_ENABLED: True, CONF_PIN: "4321"}},
            title="other",
            unique_id="other",
        )
        clashing = _entry_with_users(
            hass,
            [LOCK_1_ENTITY_ID],
            {"User 1": {CONF_ENABLED: True, CONF_PIN: "1234"}},
            unique_id="clashing",
        )
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="test",
            data={CONF_LOCKS: [LOCK_1_ENTITY_ID]},
            subentries_data=user_subentries(
                {2: {CONF_NAME: "User 2", CONF_ENABLED: True, CONF_PIN: "1234"}}
            ),
        )
        entry.add_to_hass(hass)
        await _async_set_up(hass, other, clashing, entry)

        started = await hass.config_entries.options.async_init(clashing.entry_id)
        result = await hass.config_entries.options.async_configure(
            started["flow_id"], {CONF_LOCKS: [LOCK_1_ENTITY_ID, LOCK_2_ENTITY_ID]}
        )

        assert result["errors"] == {"base": "slots_already_configured"}

        started = await hass.config_entries.options.async_init(entry.entry_id)
        # Nothing at the keypad either, which would refuse it on its own.
        with _holding():
            result = await hass.config_entries.options.async_configure(
                started["flow_id"], {CONF_LOCKS: [LOCK_1_ENTITY_ID, LOCK_2_ENTITY_ID]}
            )

        assert result["type"] == "create_entry"
        assert result["data"][CONF_LOCKS] == [LOCK_1_ENTITY_ID, LOCK_2_ENTITY_ID]

    async def test_options_flow_saves_around_an_overlap_the_entry_already_has(
        self, hass: HomeAssistant, mock_lock_config_entry
    ) -> None:
        """
        Only a lock being added is checked against the other entries' numbers.

        An entry can already share numbers with another on a lock it holds, from
        before this form checked for it. Every submission carries the whole lock
        list, so checking all of it would refuse every edit until that conflict
        was resolved somewhere else. A newly added lock is still checked.
        """
        other = _entry_with_users(
            hass,
            [LOCK_1_ENTITY_ID, LOCK_2_ENTITY_ID],
            {"Someone": {CONF_ENABLED: True, CONF_PIN: "4321"}},
            title="other",
            unique_id="other",
        )
        entry = _entry_with_users(
            hass, [LOCK_2_ENTITY_ID], {"User 1": {CONF_ENABLED: True, CONF_PIN: "1234"}}
        )
        await _async_set_up(hass, other, entry)
        started = await hass.config_entries.options.async_init(entry.entry_id)

        result = await hass.config_entries.options.async_configure(
            started["flow_id"], {CONF_LOCKS: [LOCK_2_ENTITY_ID, LOCK_1_ENTITY_ID]}
        )

        assert result["type"] == "form"
        assert result["errors"] == {"base": "slots_already_configured"}
        assert result["description_placeholders"]["error_lock"] == LOCK_1_ENTITY_ID

        result = await hass.config_entries.options.async_configure(
            started["flow_id"], {CONF_LOCKS: [LOCK_2_ENTITY_ID]}
        )

        assert result["type"] == "create_entry"
        assert result["data"][CONF_LOCKS] == [LOCK_2_ENTITY_ID]

    async def test_options_flow_refuses_a_lock_an_unloaded_entry_manages(
        self, hass: HomeAssistant, mock_lock_config_entry
    ) -> None:
        """
        An entry that is not loaded still holds its numbers on its locks.

        An entry waiting to retry setup, or never set up, has no runtime
        data, but it will write its slots once it loads. Its stored config is
        what counts until then.
        """
        entry = _entry_with_users(
            hass, [LOCK_1_ENTITY_ID], {"User 1": {CONF_ENABLED: True, CONF_PIN: "1234"}}
        )
        await _async_set_up(hass, entry)
        other = _entry_with_users(
            hass,
            [LOCK_2_ENTITY_ID],
            {"Someone": {CONF_ENABLED: True, CONF_PIN: "4321"}},
            title="other",
            unique_id="other",
        )
        assert other.state is ConfigEntryState.NOT_LOADED
        assert not hasattr(other, "runtime_data")
        started = await hass.config_entries.options.async_init(entry.entry_id)

        result = await hass.config_entries.options.async_configure(
            started["flow_id"], {CONF_LOCKS: [LOCK_1_ENTITY_ID, LOCK_2_ENTITY_ID]}
        )

        assert result["type"] == "form"
        assert result["errors"] == {"base": "slots_already_configured"}
        assert result["description_placeholders"] == {
            "error_lock": LOCK_2_ENTITY_ID,
            "entry_title": "other",
            "other_users": "Someone",
            "users": "User 1",
        }
        assert list(get_entry_config(entry).locks) == [LOCK_1_ENTITY_ID]


def _suggested_values(result) -> dict[str, object]:
    """Read back what a re-shown form offers the user for each field."""
    return {
        str(key): key.description["suggested_value"]
        for key in result["data_schema"].schema
        if key.description and "suggested_value" in key.description
    }


async def test_user_step_rejects_unclaimed_mqtt_lock(
    hass: HomeAssistant, mock_lock_config_entry, mqtt_mock, mqtt_teardown
) -> None:
    """
    Selecting an mqtt lock no provider claims is refused at submit time.

    The entity selector can only filter by integration, so an mqtt lock from
    an unsupported bridge is offered; nothing but this check stands between
    picking it and a setup that fails after the entry exists.
    """
    unclaimed = await async_discover_unclaimed_mqtt_lock(hass)
    flow_id = await _init_flow_to_user_step(hass)

    result = await async_configure_flow(
        hass,
        flow_id,
        {CONF_NAME: "test", CONF_LOCKS: [LOCK_1_ENTITY_ID, unclaimed.entity_id]},
    )

    assert result["type"] == "form"
    assert result["step_id"] == "user"
    assert result["errors"] == {CONF_LOCKS: "unsupported_mqtt_lock"}
    assert result["description_placeholders"] == {"locks": unclaimed.entity_id}
    # The refusal comes back holding the name, which means the check ran
    # before the step consumed it.
    assert _suggested_values(result) == {
        CONF_NAME: "test",
        CONF_LOCKS: [LOCK_1_ENTITY_ID, unclaimed.entity_id],
    }

    result = await async_configure_flow(
        hass, flow_id, {CONF_NAME: "test", CONF_LOCKS: [LOCK_1_ENTITY_ID]}
    )

    assert result["type"] == "menu"
    assert result["step_id"] == "choose_path"


async def test_user_step_accepts_claimed_mqtt_lock(
    hass: HomeAssistant, mock_lock_config_entry, mqtt_mock, mqtt_teardown
) -> None:
    """A Zigbee2MQTT lock is an mqtt lock a provider does claim, so it passes."""
    z2m_lock = await async_discover_z2m_lock(hass)
    flow_id = await _init_flow_to_user_step(hass)

    result = await async_configure_flow(
        hass, flow_id, {CONF_NAME: "test", CONF_LOCKS: [z2m_lock.entity_id]}
    )

    assert result["type"] == "menu"
    assert result["step_id"] == "choose_path"


async def test_options_flow_rejects_unclaimed_mqtt_lock(
    hass: HomeAssistant, mock_lock_config_entry, mqtt_mock, mqtt_teardown
) -> None:
    """Adding an unclaimed mqtt lock to an existing entry is refused too."""
    unclaimed = await async_discover_unclaimed_mqtt_lock(hass)
    entry = _entry_with_users(
        hass,
        list(BASE_CONFIG[CONF_LOCKS]),
        {"test1": {CONF_PIN: "1234", CONF_ENABLED: True}},
    )
    await _async_load(hass, entry)

    started = await hass.config_entries.options.async_init(entry.entry_id)
    flow_id = started["flow_id"]

    result = await hass.config_entries.options.async_configure(
        flow_id,
        user_input={CONF_LOCKS: [LOCK_1_ENTITY_ID, unclaimed.entity_id]},
    )

    assert result["type"] == "form"
    assert result["step_id"] == "init"
    assert result["errors"] == {CONF_LOCKS: "unsupported_mqtt_lock"}
    assert result["description_placeholders"]["locks"] == unclaimed.entity_id

    result = await hass.config_entries.options.async_configure(
        flow_id, user_input={CONF_LOCKS: [LOCK_1_ENTITY_ID]}
    )

    assert result["type"] == "create_entry"
    assert result["data"][CONF_LOCKS] == [LOCK_1_ENTITY_ID]


async def test_options_flow_saves_around_a_grandfathered_unclaimed_lock(
    hass: HomeAssistant, mock_lock_config_entry, mqtt_mock, mqtt_teardown
) -> None:
    """
    An entry that already holds an unclaimed lock can still be edited.

    Entries configured before selection-time validation existed can be
    carrying one, and the options form re-renders the whole lock list every
    time -- so validating all of it meant the entry could never be saved
    again. Changing a PIN was refused because of a lock the user was not
    touching, with no way out but hand-editing storage.
    """
    unclaimed = await async_discover_unclaimed_mqtt_lock(hass)
    locks = [LOCK_1_ENTITY_ID, unclaimed.entity_id]
    entry = _entry_with_users(
        hass, locks, {"User 1": {CONF_ENABLED: True, CONF_PIN: "1234"}}
    )
    await _async_load(hass, entry)
    started = await hass.config_entries.options.async_init(entry.entry_id)

    result = await hass.config_entries.options.async_configure(
        started["flow_id"], user_input={CONF_LOCKS: locks}
    )

    assert result["type"] == "create_entry"
    assert result["data"][CONF_LOCKS] == locks


async def test_options_flow_still_refuses_a_newly_added_unclaimed_lock(
    hass: HomeAssistant, mock_lock_config_entry, mqtt_mock, mqtt_teardown
) -> None:
    """
    Grandfathering is per lock, not per entry.

    An entry already carrying one unclaimed lock must not become a place
    where any other one can be added unchecked.
    """
    grandfathered = await async_discover_unclaimed_mqtt_lock(hass)
    newcomer = await async_discover_unclaimed_mqtt_lock(hass, suffix="_two")
    entry = _entry_with_users(
        hass,
        [LOCK_1_ENTITY_ID, grandfathered.entity_id],
        {"User 1": {CONF_ENABLED: True, CONF_PIN: "1234"}},
    )
    started = await hass.config_entries.options.async_init(entry.entry_id)

    result = await hass.config_entries.options.async_configure(
        started["flow_id"],
        user_input={
            CONF_LOCKS: [
                LOCK_1_ENTITY_ID,
                grandfathered.entity_id,
                newcomer.entity_id,
            ],
        },
    )

    assert result["type"] == "form"
    assert result["errors"] == {CONF_LOCKS: "unsupported_mqtt_lock"}
    assert result["description_placeholders"]["locks"] == newcomer.entity_id


async def test_reauth_rejects_unclaimed_mqtt_lock(
    hass: HomeAssistant,
    mock_lock_config_entry,
    lock_code_manager_config_entry,
    mqtt_mock,
    mqtt_teardown,
) -> None:
    """Reauth is a lock-selection step too, so it applies the same rule."""
    unclaimed = await async_discover_unclaimed_mqtt_lock(hass)
    entry = lock_code_manager_config_entry
    entry.async_start_reauth(hass, context={"lock_entity_id": LOCK_1_ENTITY_ID})
    await hass.async_block_till_done()

    [flow] = entry.async_get_active_flows(hass, {SOURCE_REAUTH})
    result = await async_configure_flow(
        hass, flow["flow_id"], {CONF_LOCKS: [unclaimed.entity_id]}
    )

    assert result["type"] == "form"
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {CONF_LOCKS: "unsupported_mqtt_lock"}
    assert result["description_placeholders"]["locks"] == unclaimed.entity_id


async def test_reauth_completes_around_a_grandfathered_unclaimed_lock(
    hass: HomeAssistant,
    mock_lock_config_entry,
    mqtt_mock,
    mqtt_teardown,
) -> None:
    """
    Reauth is the recovery path, so an old unclaimed lock must not block it.

    The form is pre-filled with the entry's whole lock list, so re-validating
    all of it meant an entry carrying one unclaimed lock could never finish a
    reauth -- the exact entry most likely to be in reauth, and the swap it is
    asking for is on a different lock entirely.
    """
    unclaimed = await async_discover_unclaimed_mqtt_lock(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            **BASE_CONFIG,
            CONF_LOCKS: [LOCK_1_ENTITY_ID, unclaimed.entity_id],
        },
        unique_id="grandfathered_reauth",
    )
    entry.add_to_hass(hass)
    entry.async_start_reauth(hass, context={"lock_entity_id": LOCK_1_ENTITY_ID})
    await hass.async_block_till_done()

    [flow] = entry.async_get_active_flows(hass, {SOURCE_REAUTH})
    with _holding():
        result = await async_configure_flow(
            hass,
            flow["flow_id"],
            {CONF_LOCKS: [LOCK_2_ENTITY_ID, unclaimed.entity_id]},
        )

    assert result["type"] == "abort"
    assert result["reason"] == "locks_updated"


@pytest.mark.parametrize(
    "category",
    [
        pytest.param(("config", "error"), id="config"),
        pytest.param(("config_subentries", "user", "error"), id="user-subentry"),
    ],
)
def test_every_allocation_refusal_has_a_sentence(category: tuple[str, ...]) -> None:
    """
    Every reason allocation can refuse is spelled out in each flow that allocates.

    Both the setup flow and the subentry flow call `_allocate_for` and render
    whatever `translation_key` comes back as `{"base": key}`. A key with no
    string renders as the key: a user whose lock is full or asleep is shown
    `too_many_users` instead of the sentence saying so.

    Read out of the source rather than listed here -- a list would just be a
    second place to forget.
    """
    source = (
        Path("custom_components/lock_code_manager/ha/allocation.py")
        .read_text()
        .replace("\n", " ")
    )
    raised = set(re.findall(r"SlotAllocationError\(\s*\"([a-z_]+)\"", source))
    assert raised, "found no refusal keys -- this test stopped reading the source"
    # `_allocate_for` adds one refusal of its own: a read that failed in a way
    # nobody foresaw, which would otherwise surface as "Unknown error".
    raised.add("allocation_failed")

    strings = json.loads(
        Path("custom_components/lock_code_manager/strings.json").read_text()
    )
    section = strings
    for key in category:
        section = section[key]

    assert raised <= set(section), (
        f"{'.'.join(category)} is missing a sentence for "
        f"{sorted(raised - set(section))}"
    )


async def test_ui_allocation_runs_as_a_progress_step(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """The count submission shows progress while the locks are read (#1536).

    A lock that answers one index per round trip can take a minute or more;
    the dialog reports the read instead of freezing. The read is held here,
    as a slow lock holds it, so it is still running when the submission is
    answered. The read reports how many locks have answered, and the flow
    moves on once it is done.
    """
    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})
    updates = async_capture_events(hass, EVENT_DATA_ENTRY_FLOW_PROGRESS_UPDATE)

    def _empty_and_slow_to_read(lock: MockLCMLock) -> LockFault:
        lock.codes.clear()
        return lock.hang("get")

    with when_mock_lock_built(_empty_and_slow_to_read) as faults:
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_NUM_USERS: 2}
        )
        assert result["type"] == "progress"
        assert result["step_id"] == "ui"
        assert result["progress_action"] == "allocating"

        # The read runs in the lock's worker, a loop turn or two later.
        await async_run_until_quiet()
        assert sum(fault.held for fault in faults) == 1
        for fault in faults:
            fault.clear()
        await hass.async_block_till_done()
        result = await hass.config_entries.flow.async_configure(flow_id)

    assert result["type"] == "form"
    assert result["step_id"] == "code_slot"
    # One lock, one pass: reported before the lock is asked, once it has
    # answered -- a pass takes half of what is left, since how many passes
    # there will be is not knowable in advance -- and once the whole
    # allocation is done.
    assert [event.data["progress"] for event in updates] == [0.0, 0.5, 1.0]


async def test_adding_a_user_reads_only_numbers_the_entry_does_not_hold(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """Numbers this entry already holds are taken by tenure and are not read (#1536).

    Adding one user to an entry holding 1-3 asks the lock about 4 and nothing
    else; the newcomer is numbered 4 and nobody moves.
    """
    entry = _entry_with_users(
        hass,
        [LOCK_1_ENTITY_ID],
        {
            f"User {n}": {CONF_ENABLED: True, CONF_PIN: f"{n}{n}{n}{n}"}
            for n in (1, 2, 3)
        },
    )
    flow_id = await _start_user_subentry_flow(hass, entry)
    asked: list[frozenset[int]] = []

    async def _read(self, slots=None):
        asked.append(frozenset(self.managed_slots if slots is None else slots))
        return {slot: SlotCredential.empty() for slot in asked[-1]}

    with patch.object(MockLCMLock, "async_get_usercodes", _read):
        result = await hass.config_entries.subentries.async_configure(
            flow_id, {CONF_NAME: "User 4", CONF_ENABLED: True, CONF_PIN: "4444"}
        )

    assert result["type"] == "create_entry"
    assert asked == [frozenset({4})]
    assert result["data"][CONF_SLOT] == 4
    assert {
        subentry.title: subentry.data[CONF_SLOT]
        for subentry in entry.subentries.values()
        if subentry.title != "User 4"
    } == {"User 1": 1, "User 2": 2, "User 3": 3}


async def test_allocation_failing_unexpectedly_comes_back_to_the_form(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """A read that raises something unforeseen is a form error, not "Unknown error"."""
    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    with patch(
        "custom_components.lock_code_manager.config_flow.async_allocate_for",
        AsyncMock(side_effect=RuntimeError("boom")),
    ):
        result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 2})

    assert result["type"] == "form"
    assert result["step_id"] == "ui"
    assert result["errors"] == {"base": "allocation_failed"}


async def test_reentering_the_step_while_the_read_runs_shows_progress_again(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """A poll of the flow while the locks are still being read stays on progress.

    Home Assistant re-enters the step itself when the task finishes; a client
    asking earlier must not restart the read or fall through to the form.
    """
    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})
    let_go = asyncio.Event()
    reads: list[int] = []

    async def _slow_read(self, slots=None):
        reads.append(1)
        await let_go.wait()
        scope = self.managed_slots if slots is None else slots
        return {slot: SlotCredential.empty() for slot in scope}

    with patch.object(MockLCMLock, "async_get_usercodes", _slow_read):
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_NUM_USERS: 2}
        )
        assert result["type"] == "progress"
        result = await hass.config_entries.flow.async_configure(flow_id)
        assert result["type"] == "progress"
        assert result["progress_action"] == "allocating"

        let_go.set()
        await hass.async_block_till_done()
        result = await hass.config_entries.flow.async_configure(flow_id)

    assert result["type"] == "form"
    assert result["step_id"] == "code_slot"
    assert len(reads) == 1


async def test_an_entry_can_still_add_a_user_when_its_own_users_nearly_fill_the_lock(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """Numbers this entry's own users hold must not push the window past the lock.

    Ten users on a twelve-slot lock, adding an eleventh: the ten numbers are
    theirs by tenure, so only slot 11 has to be free. Counting them as though
    a stranger held them reached for twenty-one numbers to place eleven
    people and refused an entry that was merely full of itself (#1536).
    """
    entry = _entry_with_users(
        hass,
        [LOCK_1_ENTITY_ID],
        {f"User {n}": {CONF_ENABLED: True, CONF_PIN: f"{n:04d}"} for n in range(1, 11)},
    )
    flow_id = await _start_user_subentry_flow(hass, entry)

    with _holding(), _capacity_probe(return_value=_capabilities_with_slots(12)):
        result = await hass.config_entries.subentries.async_configure(
            flow_id, {CONF_NAME: "User 11", CONF_ENABLED: True, CONF_PIN: "1111"}
        )

    assert result["type"] == "create_entry"
    assert result["data"][CONF_SLOT] == 11


async def test_progress_only_moves_forward_across_widening_passes(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """A read that widens its window does not send the bar back to the start.

    Slots 1 and 2 are taken, so placing two users reads 1-2, finds them
    occupied and widens to 3-4. How many passes there will be is not knowable
    in advance, so each takes half of what is left; a fraction that restarted
    on every pass would read as a hang, which is the symptom the progress
    exists to remove (#1536).
    """
    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})
    updates = async_capture_events(hass, EVENT_DATA_ENTRY_FLOW_PROGRESS_UPDATE)

    with _holding(1, 2):
        result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 2})

    assert result["step_id"] == "code_slot"
    reported = [event.data["progress"] for event in updates]
    assert len(reported) > 2  # more than one pass was read
    assert reported == sorted(reported)
    assert reported[-1] == 1.0


async def _start_two_lock_ui_flow(hass: HomeAssistant) -> str:
    """Start a config flow over both locks and stop at the count form."""
    flow_id = await _init_flow_to_user_step(hass)
    await async_configure_flow(
        hass,
        flow_id,
        {CONF_NAME: "test", CONF_LOCKS: [LOCK_1_ENTITY_ID, LOCK_2_ENTITY_ID]},
    )
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})
    return flow_id


async def test_every_lock_is_read_at_once(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """Two slow locks are read together, so the wait is the slower one (#1536).

    Read one after another, a bulk add waits for the sum of every lock's read.
    Both reads are held here, as slow locks hold them: both have to be in
    flight before either answers. The second lock answers first, and progress
    counts locks as they answer, in whatever order that is.
    """
    flow_id = await _start_two_lock_ui_flow(hass)
    updates = async_capture_events(hass, EVENT_DATA_ENTRY_FLOW_PROGRESS_UPDATE)

    def _empty_and_slow_to_read(lock: MockLCMLock) -> LockFault:
        lock.codes.clear()
        return lock.hang("get")

    with when_mock_lock_built(_empty_and_slow_to_read) as faults:
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_NUM_USERS: 2}
        )
        assert result["type"] == "progress"

        await async_run_until_quiet()
        held = {fault.lock.lock.entity_id: fault for fault in faults if fault.held}
        assert set(held) == {LOCK_1_ENTITY_ID, LOCK_2_ENTITY_ID}

        held[LOCK_2_ENTITY_ID].clear()
        await async_run_until_quiet()
        # One of two locks has answered: half of the pass's half.
        assert [event.data["progress"] for event in updates] == [0.0, 0.25]

        held[LOCK_1_ENTITY_ID].clear()
        await hass.async_block_till_done()
        result = await hass.config_entries.flow.async_configure(flow_id)

    assert result["type"] == "form"
    assert result["step_id"] == "code_slot"
    assert [event.data["progress"] for event in updates] == [0.0, 0.25, 0.5, 1.0]


async def test_unreadable_locks_are_named_in_the_order_given(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """Locks read together still name the unreadable ones in the entry's order.

    The second lock fails first; the refusal names the first lock first all
    the same, so the same entry gives the same sentence however the reads
    happened to finish.
    """
    flow_id = await _start_two_lock_ui_flow(hass)
    let_go = asyncio.Event()

    async def _unreadable(self, slots=None):
        if self.lock.entity_id == LOCK_1_ENTITY_ID:
            await let_go.wait()
        raise LockCodeManagerError("lock is asleep")

    with patch.object(MockLCMLock, "async_get_usercodes", _unreadable):
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_NUM_USERS: 2}
        )
        assert result["type"] == "progress"
        await async_run_until_quiet()
        let_go.set()
        await hass.async_block_till_done()
        result = await hass.config_entries.flow.async_configure(flow_id)

    assert result["type"] == "form"
    assert result["errors"] == {"base": "occupancy_unknown"}
    assert result["description_placeholders"]["locks"] == (
        f"{LOCK_1_ENTITY_ID}, {LOCK_2_ENTITY_ID}"
    )


async def test_closing_the_dialog_stops_every_lock_read(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """A flow closed while its locks are read leaves no read running unowned.

    Every lock is read in a task of its own; closing the dialog cancels the
    allocation, and with it each read still waiting on its lock, rather than
    leaving them to run on with nobody to hear the answer.
    """
    flow_id = await _start_two_lock_ui_flow(hass)

    def _reads() -> list[asyncio.Task[Any]]:
        return [
            task
            for task in asyncio.all_tasks()
            if "async_read_occupancy" in task.get_coro().__qualname__
        ]

    def _empty_and_slow_to_read(lock: MockLCMLock) -> LockFault:
        lock.codes.clear()
        return lock.hang("get")

    with when_mock_lock_built(_empty_and_slow_to_read) as faults:
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_NUM_USERS: 2}
        )
        assert result["type"] == "progress"
        await async_run_until_quiet()
        assert len(_reads()) == 2

        hass.config_entries.flow.async_abort(flow_id)
        await async_run_until_quiet()
        # Each read gives its hold on the lock back on the way out, which can
        # wait on the lock's worker: what matters is that it was cancelled.
        reads = _reads()
        assert len(reads) == 2
        assert all(read.cancelling() for read in reads)

        for fault in faults:
            fault.clear()
        await hass.async_block_till_done()


async def test_a_second_request_for_an_answered_step_is_not_an_unknown_error(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """A duplicated request reaches a step the first one already took.

    The flow sits on the progress-done step for as long as answering it takes
    -- creating the entry and setting the integration up -- so a second open
    dialog or a client retry lands there. It gets the 404 Home Assistant
    gives any request for a step that is gone, and the request busy creating
    the entry is left alone to finish (#1536).
    """
    flow_id = await _start_yaml_config_flow(hass)
    let_it_read = asyncio.Event()
    saving = asyncio.Event()
    let_it_save = asyncio.Event()
    finish_flow = ConfigEntriesFlowManager.async_finish_flow

    async def _slow_read(self, slots=None):
        await let_it_read.wait()
        scope = self.managed_slots if slots is None else slots
        return {slot: SlotCredential.empty() for slot in scope}

    async def _slow_save(self, flow, result):
        saving.set()
        await let_it_save.wait()
        return await finish_flow(self, flow, result)

    with (
        patch.object(MockLCMLock, "async_get_usercodes", _slow_read),
        patch.object(ConfigEntriesFlowManager, "async_finish_flow", _slow_save),
    ):
        result = await hass.config_entries.flow.async_configure(
            flow_id,
            {CONF_USERS: {"User 1": {CONF_ENABLED: True, CONF_PIN: "1234"}}},
        )
        assert result["type"] == "progress"

        # Once the read finishes Home Assistant parks the flow on the
        # progress-done step; the next request is what runs it. Hold that one
        # inside the save, with the flow still on that step, and send another.
        let_it_read.set()
        await hass.async_block_till_done()
        saved = hass.async_create_task(
            hass.config_entries.flow.async_configure(flow_id)
        )
        await saving.wait()

        with pytest.raises(UnknownFlow):
            await hass.config_entries.flow.async_configure(flow_id)

        let_it_save.set()
        result = await saved

    assert result["type"] == "create_entry"
    assert flow_users(result) == {"User 1": {CONF_ENABLED: True, CONF_PIN: "1234"}}


async def test_a_second_request_while_an_unread_entry_is_saved_is_turned_away(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """A duplicated submission is refused while the first one saves the entry.

    With nothing to wait on, allocation is answered within the request that
    submitted the users, and the flow must not still be on the users form
    while that request saves the entry: a second request carrying the same
    users -- a client retry, a second open dialog -- would pass the form,
    allocate again and save a second entry over the first. It gets the 404 a
    request for a step already answered gets.
    """
    flow_id = await _start_yaml_config_flow(hass)
    users = {CONF_USERS: {"User 1": {CONF_ENABLED: True, CONF_PIN: "1234"}}}
    saving = asyncio.Event()
    let_it_save = asyncio.Event()
    finish_flow = ConfigEntriesFlowManager.async_finish_flow

    async def _slow_first_save(self, flow, result):
        if not saving.is_set():
            saving.set()
            await let_it_save.wait()
        return await finish_flow(self, flow, result)

    result = await hass.config_entries.flow.async_configure(flow_id, users)
    if result["type"] == "progress":
        # The lock is read in its worker, so allocation is answered a turn
        # later; the request that takes its answer is the one that saves.
        await hass.async_block_till_done()
        users_again: dict | None = None
    else:
        users_again = users
    with patch.object(ConfigEntriesFlowManager, "async_finish_flow", _slow_first_save):
        saved = hass.async_create_task(
            hass.config_entries.flow.async_configure(flow_id, users_again)
        )
        await async_run_until_quiet()
        assert saving.is_set(), "the submitting request did not save the entry"

        with pytest.raises(UnknownFlow):
            await hass.config_entries.flow.async_configure(flow_id, users)

        let_it_save.set()
        result = await saved

    assert result["type"] == "create_entry"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_a_refusal_after_a_held_read_comes_back_to_the_users_form(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """A read that runs long and then fails re-shows the users form with why.

    The progress path end to end: the submission shows progress while the
    read is held, the read never answers, and once Home Assistant re-enters
    the step the refusal lands on the form the users were submitted from --
    which takes the same users again once the lock answers.
    """
    flow_id = await _start_yaml_config_flow(hass)
    users = {CONF_USERS: {"User 1": {CONF_ENABLED: True, CONF_PIN: "1234"}}}

    with when_mock_lock_built(lambda lock: lock.drop_reply("get")) as faults:
        result = await hass.config_entries.flow.async_configure(flow_id, users)
        assert result["type"] == "progress"
        assert result["step_id"] == "yaml"

        # The read runs in the lock's worker, a loop turn or two later.
        await async_run_until_quiet()
        assert sum(fault.held for fault in faults) == 1
        for fault in faults:
            fault.clear()
        await hass.async_block_till_done()
        result = await hass.config_entries.flow.async_configure(flow_id)

    assert result["type"] == "form"
    assert result["step_id"] == "yaml"
    assert result["errors"] == {"base": "occupancy_unknown"}

    result = await async_configure_flow(hass, flow_id, users)
    assert result["type"] == "create_entry"


async def test_a_refusal_after_a_held_read_comes_back_to_the_count_form(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """The guided path's refusal after progress lands on the count form.

    The same handoff as the users block takes, through the count step: the
    read is held, so the submission shows progress, the read never answers,
    and the refusal comes back on the form the count was submitted from,
    which takes it again once the lock answers.
    """
    flow_id = await _start_config_flow(hass)
    await async_configure_flow(hass, flow_id, {"next_step_id": "ui"})

    with when_mock_lock_built(lambda lock: lock.drop_reply("get")) as faults:
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_NUM_USERS: 2}
        )
        assert result["type"] == "progress"
        assert result["step_id"] == "ui"

        # The read runs in the lock's worker, a loop turn or two later.
        await async_run_until_quiet()
        assert sum(fault.held for fault in faults) == 1
        for fault in faults:
            fault.clear()
        await hass.async_block_till_done()
        result = await hass.config_entries.flow.async_configure(flow_id)

    assert result["type"] == "form"
    assert result["step_id"] == "ui"
    assert result["errors"] == {"base": "occupancy_unknown"}

    result = await async_configure_flow(hass, flow_id, {CONF_NUM_USERS: 2})
    assert result["type"] == "form"
    assert result["step_id"] == "code_slot"


async def test_a_refusal_answered_at_once_can_be_submitted_again(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """A refusal that needed no wait leaves the form open to another try.

    The refusal comes back on the users form, not on a step that has already
    taken the allocation, so the user correcting it is not turned away.
    """
    flow_id = await _start_yaml_config_flow(hass)
    users = {CONF_USERS: {"User 1": {CONF_ENABLED: True, CONF_PIN: "1234"}}}

    with when_mock_lock_built(lambda lock: lock.fail("get")):
        result = await hass.config_entries.flow.async_configure(flow_id, users)
        if result["type"] == "progress":
            # Read in the lock's worker: answered a turn later, not at once.
            await hass.async_block_till_done()
            result = await hass.config_entries.flow.async_configure(flow_id)
    assert result["type"] == "form"
    assert result["errors"] == {"base": "occupancy_unknown"}

    result = await hass.config_entries.flow.async_configure(flow_id, users)
    if result["type"] == "progress":
        await hass.async_block_till_done()
        result = await hass.config_entries.flow.async_configure(flow_id)
    assert result["type"] == "create_entry"


async def test_every_user_subentry_field_has_a_label(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """Every field either way of adding a user shows is named by the strings."""
    entry = _entry_with_users(
        hass, [LOCK_1_ENTITY_ID], {"User 1": {CONF_ENABLED: True, CONF_PIN: "1234"}}
    )

    for path in ("one", "several"):
        result = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_TYPE_USER), context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {"next_step_id": path}
        )
        _assert_fields_are_labelled(result, "config_subentries", "user")


async def test_adding_several_users_creates_one_subentry_each(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """A pasted block lands as one subentry per user, numbered around the entry.

    The same shape the setup flow's yaml path takes. One lock read covers the
    whole block, and it asks only about the numbers nobody holds: adding
    these one at a time would read once per arrival and settle the entry
    once per arrival.
    """
    entry = _entry_with_users(
        hass, [LOCK_1_ENTITY_ID], {"User 1": {CONF_ENABLED: True, CONF_PIN: "1234"}}
    )
    flow_id = await _start_user_subentry_flow(hass, entry, path="several")
    asked: list[frozenset[int]] = []

    async def _read(self, slots=None):
        asked.append(frozenset(self.managed_slots if slots is None else slots))
        return {slot: SlotCredential.empty() for slot in asked[-1]}

    with patch.object(MockLCMLock, "async_get_usercodes", _read):
        result = await hass.config_entries.subentries.async_configure(
            flow_id,
            {
                CONF_USERS: {
                    "Raman": {CONF_ENABLED: True, CONF_PIN: "5678"},
                    "Zed": {CONF_ENABLED: False},
                }
            },
        )

    assert result["type"] == "abort"
    assert result["reason"] == "users_added"
    assert result["description_placeholders"] == {"num_users": "2"}
    assert entry_users(entry) == {
        "User 1": {CONF_ENABLED: True, CONF_PIN: "1234"},
        "Raman": {CONF_ENABLED: True, CONF_PIN: "5678"},
        "Zed": {CONF_ENABLED: False},
    }
    assert {
        subentry.title: subentry.data[CONF_SLOT]
        for subentry in entry.subentries.values()
    } == {"User 1": 1, "Raman": 2, "Zed": 3}
    # One read for the block, and only the numbers nobody holds.
    assert asked == [frozenset({2, 3})]


async def test_adding_several_users_refuses_a_name_the_entry_already_holds(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """A block naming somebody already here is refused, not merged into them.

    Adding is the only thing this step does. Two keys meaning one person
    collapse into a single key on the way into storage, taking one of their
    credentials with it, whether they arrived together or a week apart.
    """
    entry = _entry_with_users(
        hass, [LOCK_1_ENTITY_ID], {"Raman": {CONF_ENABLED: True, CONF_PIN: "1234"}}
    )
    flow_id = await _start_user_subentry_flow(hass, entry, path="several")

    with _holding():
        result = await hass.config_entries.subentries.async_configure(
            flow_id,
            # Same person: identity is whitespace-normalized and casefolded.
            {CONF_USERS: {"raman ": {CONF_ENABLED: True, CONF_PIN: "9999"}}},
        )

    assert result["type"] == "form"
    assert result["step_id"] == "several"
    assert result["errors"] == {"base": "name_not_unique"}
    assert result["description_placeholders"]["name"] == "raman "
    # Refused, so nobody was rewritten and nobody was added.
    assert entry_users(entry) == {"Raman": {CONF_ENABLED: True, CONF_PIN: "1234"}}


async def test_adding_several_users_counts_the_users_already_here(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """Capacity is about what the entry will hold, not about the block alone.

    Two users here and two pasted needs room for four. Checking the block on
    its own would accept a lock that cannot hold the result, and the refusal
    would arrive slot by slot at write time as a connectivity warning.
    """
    entry = _entry_with_users(
        hass,
        [LOCK_1_ENTITY_ID],
        {
            "User 1": {CONF_ENABLED: True, CONF_PIN: "1111"},
            "User 2": {CONF_ENABLED: True, CONF_PIN: "2222"},
        },
    )
    flow_id = await _start_user_subentry_flow(hass, entry, path="several")

    with _holding(), _capacity_probe(return_value=_capabilities_with_slots(3)):
        result = await hass.config_entries.subentries.async_configure(
            flow_id,
            {
                CONF_USERS: {
                    "Raman": {CONF_ENABLED: True, CONF_PIN: "3333"},
                    "Zed": {CONF_ENABLED: True, CONF_PIN: "4444"},
                }
            },
        )

    assert result["type"] == "form"
    assert result["step_id"] == "several"
    assert result["errors"] == {"base": "too_many_users"}
    assert result["description_placeholders"]["num_users"] == "4"
    assert len(entry.subentries) == 2


async def test_adding_several_users_rejects_a_slot_keyed_block(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """The old slot-numbered shape is refused here the way setup refuses it."""
    entry = _entry_with_users(
        hass, [LOCK_1_ENTITY_ID], {"User 1": {CONF_ENABLED: True, CONF_PIN: "1234"}}
    )
    flow_id = await _start_user_subentry_flow(hass, entry, path="several")

    with _holding():
        result = await hass.config_entries.subentries.async_configure(
            flow_id, {CONF_USERS: {2: {CONF_NAME: "Raman", CONF_PIN: "5678"}}}
        )

    assert result["type"] == "form"
    assert result["step_id"] == "several"
    assert result["errors"] == {"base": "users_keyed_by_slot"}
    assert len(entry.subentries) == 1


async def test_adding_several_users_refuses_when_the_lock_cannot_be_read(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """Numbers for the block need an occupancy read, which can refuse like any other.

    The names and the count were fine; the lock was not reachable. Nothing is
    written, because a number issued without checking may already hold a code.
    """
    entry = _entry_with_users(
        hass, [LOCK_1_ENTITY_ID], {"User 1": {CONF_ENABLED: True, CONF_PIN: "1234"}}
    )
    flow_id = await _start_user_subentry_flow(hass, entry, path="several")

    async def _unreadable(self, slots=None):
        raise LockCodeManagerError("lock is asleep")

    with patch.object(MockLCMLock, "async_get_usercodes", _unreadable):
        result = await hass.config_entries.subentries.async_configure(
            flow_id, {CONF_USERS: {"Raman": {CONF_ENABLED: True, CONF_PIN: "5678"}}}
        )

    assert result["type"] == "form"
    assert result["step_id"] == "several"
    assert result["errors"] == {"base": "occupancy_unknown"}
    # Refused, so nothing was half-written.
    assert len(entry.subentries) == 1


async def _async_fail_the_save(hass: HomeAssistant, flow_id: str) -> None:
    """
    Submit users to the YAML step and have adding the entry fail.

    In a task of its own, as every request is: whether a save is over is
    whether the request making it has ended.
    """
    with (
        _holding(),
        patch.object(
            ConfigEntries, "async_add", side_effect=HomeAssistantError("disk full")
        ),
        pytest.raises(HomeAssistantError),
    ):
        await hass.async_create_task(
            async_configure_flow(
                hass,
                flow_id,
                {CONF_USERS: {"User 1": {CONF_ENABLED: True, CONF_PIN: "1234"}}},
            )
        )


async def test_a_failed_save_after_allocation_lets_the_user_start_over(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """A save that fails once allocation is done leaves setup usable, not stuck in progress."""
    flow_id = await _start_yaml_config_flow(hass)
    await _async_fail_the_save(hass, flow_id)

    # The user starts setup again with the same name.
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await async_configure_flow(
        hass, result["flow_id"], {CONF_NAME: "test", CONF_LOCKS: [LOCK_1_ENTITY_ID]}
    )

    assert result.get("reason") != "already_in_progress"
    assert result["type"] == "menu"
    # The flow that gave way took its saving record with it.
    assert flow_id not in hass.data.get(_SAVING, {})


async def test_retrying_a_setup_whose_save_failed_ends_it(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """A retry of the flow left behind by a failed save ends it, rather than a 404."""
    flow_id = await _start_yaml_config_flow(hass)
    await _async_fail_the_save(hass, flow_id)

    result = await hass.config_entries.flow.async_configure(flow_id)

    assert result["type"] == "abort"
    assert result["reason"] == "unknown"
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert not hass.data.get(_SAVING)


async def test_a_created_entry_leaves_no_saving_record(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """The flow that saved its entry takes its saving record with it."""
    flow_id = await _start_yaml_config_flow(hass)
    with _holding():
        result = await async_configure_flow(
            hass,
            flow_id,
            {CONF_USERS: {"User 1": {CONF_ENABLED: True, CONF_PIN: "1234"}}},
        )

    assert result["type"] == "create_entry"
    assert not hass.data.get(_SAVING)


async def test_a_failed_guided_save_lets_the_user_start_over(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """The guided path's last user saves the entry; a failure there frees the name too."""
    with _holding():
        flow_id = await _start_ui_config_flow(hass)
    for number in range(1, 4):
        await async_configure_flow(
            hass,
            flow_id,
            {
                CONF_NAME: f"User {number}",
                CONF_ENABLED: True,
                CONF_PIN: f"{number}" * 4,
            },
        )

    with (
        patch.object(
            ConfigEntries, "async_add", side_effect=HomeAssistantError("disk full")
        ),
        pytest.raises(HomeAssistantError),
    ):
        await hass.async_create_task(
            async_configure_flow(
                hass,
                flow_id,
                {CONF_NAME: "User 4", CONF_ENABLED: True, CONF_PIN: "4444"},
            )
        )

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await async_configure_flow(
        hass, result["flow_id"], {CONF_NAME: "test", CONF_LOCKS: [LOCK_1_ENTITY_ID]}
    )

    assert result["type"] == "menu"


async def test_a_refused_yaml_setup_is_not_taken_for_a_failed_save(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """A YAML submission refused for room goes back to its form, still in use."""
    flow_id = await _start_yaml_config_flow(hass)
    # Nine of the ten slots are taken, so two users cannot be placed.
    with (
        _capacity_probe(return_value=_capabilities_with_slots(10)),
        _holding(*range(1, 10)),
    ):
        result = await hass.async_create_task(
            async_configure_flow(
                hass,
                flow_id,
                {
                    CONF_USERS: {
                        "User 1": {CONF_ENABLED: True, CONF_PIN: "1234"},
                        "User 2": {CONF_ENABLED: True, CONF_PIN: "5678"},
                    }
                },
            )
        )
    assert result["errors"] == {"base": "numbers_needed_exceed_capacity"}

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await async_configure_flow(
        hass, result["flow_id"], {CONF_NAME: "test", CONF_LOCKS: [LOCK_1_ENTITY_ID]}
    )

    assert result["type"] == "abort"
    assert result["reason"] == "already_in_progress"
    assert hass.config_entries.flow.async_get(flow_id)["step_id"] == "yaml"


async def test_a_setup_still_being_filled_in_is_not_taken_for_a_failed_save(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """
    A second setup of the same name is refused, and the first one goes on.

    The guided path takes its allocation and then asks for the users, so the
    request that took it ends with the flow still in use.
    """
    with _holding():
        flow_id = await hass.async_create_task(_start_ui_config_flow(hass))

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await async_configure_flow(
        hass, result["flow_id"], {CONF_NAME: "test", CONF_LOCKS: [LOCK_1_ENTITY_ID]}
    )

    assert result["type"] == "abort"
    assert result["reason"] == "already_in_progress"
    result = hass.config_entries.flow.async_get(flow_id)
    assert result["step_id"] == "code_slot"


class TestFlowsOnAFailedEntry:
    """Reauth and options on an entry that really failed to set up (a lock gone)."""

    @pytest.fixture(name="bypass_entry_setup_and_unload")
    def run_entry_setup_and_unload_fixture(self) -> Generator[None]:
        """Run the real entry setup and unload instead of bypassing them."""
        yield

    @staticmethod
    async def _async_failed_entry(
        hass: HomeAssistant, options: dict[str, Any] | None = None
    ) -> MockConfigEntry:
        """
        Set up an entry on both locks after lock 2's entity was removed.

        Setup finds the lock missing, starts a reauth naming it, and fails.
        ``options`` is what an older release left saved on the entry. Bounded,
        so a reauth that saves on its own and reloads into the same failure
        fails the test instead of hanging it.
        """
        er.async_get(hass).async_remove(LOCK_2_ENTITY_ID)
        entry = current_entry(
            "Failed Entry", {1: "1234"}, locks=(LOCK_1_ENTITY_ID, LOCK_2_ENTITY_ID)
        )
        entry.add_to_hass(hass)
        if options:
            hass.config_entries.async_update_entry(entry, options=options)
        async with asyncio.timeout(10):
            # Not asserted: this reports whether the entry loaded, and it did not.
            await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
        if entry.state is not ConfigEntryState.SETUP_ERROR:
            pytest.fail(f"setup: the entry is {entry.state}, not failed")
        return entry

    async def test_reauth_renders_then_saves_and_loads(
        self, hass: HomeAssistant, mock_lock_config_entry: MockConfigEntry
    ) -> None:
        """
        Regression for #1348 (PR #1349): the reauth a removed lock starts works.

        The frontend opens the form by calling the step with no input; that
        crashed. Submitted, the reauth saves the locks and the entry loads.
        """
        entry = await self._async_failed_entry(hass)
        [flow] = entry.async_get_active_flows(hass, {SOURCE_REAUTH})

        result = await async_configure_flow(hass, flow["flow_id"], None)
        assert result["step_id"] == "reauth_confirm"
        assert result["description_placeholders"]["lock"] == LOCK_2_ENTITY_ID

        result = await async_configure_flow(
            hass, flow["flow_id"], {CONF_LOCKS: [LOCK_1_ENTITY_ID]}
        )
        await hass.async_block_till_done()

        assert result["reason"] == "locks_updated"
        assert entry.state is ConfigEntryState.LOADED
        assert get_entry_config(entry).locks == (LOCK_1_ENTITY_ID,)
        assert hass.states.get(in_sync_entity_id(hass, entry, 1, LOCK_1_ENTITY_ID))
        assert await hass.config_entries.async_unload(entry.entry_id)

    @pytest.mark.parametrize("flow_kind", ["reauth", "options"])
    async def test_locks_saved_on_a_failed_entry_survive_a_reload(
        self,
        hass: HomeAssistant,
        mock_lock_config_entry: MockConfigEntry,
        flow_kind: str,
    ) -> None:
        """
        Regressions for PRs #1344 and #1346: a fix saved while failed is kept.

        The entry carries options an older release saved while it was down,
        naming the lock that is gone. An entry is read options first, so a
        save that left them in place was overwritten on the next load. Either
        flow's lock list must be what the entry loads with, and loads with
        again after a reload, with no reauth left behind.
        """
        entry = await self._async_failed_entry(
            hass, options={CONF_LOCKS: [LOCK_2_ENTITY_ID]}
        )
        # The stale options are what the entry holds, so lock 1 is one being
        # added, and is read for codes in the way.
        with _holding():
            if flow_kind == "reauth":
                [flow] = entry.async_get_active_flows(hass, {SOURCE_REAUTH})
                result = await async_configure_flow(
                    hass, flow["flow_id"], {CONF_LOCKS: [LOCK_1_ENTITY_ID]}
                )
            else:
                init = await hass.config_entries.options.async_init(entry.entry_id)
                result = await async_configure_options(
                    hass, init["flow_id"], {CONF_LOCKS: [LOCK_1_ENTITY_ID]}
                )
        await hass.async_block_till_done()
        assert result["reason"] == "locks_updated"
        assert entry.state is ConfigEntryState.LOADED

        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.LOADED
        assert get_entry_config(entry).locks == (LOCK_1_ENTITY_ID,)
        assert not list(entry.async_get_active_flows(hass, {SOURCE_REAUTH}))
        assert await hass.config_entries.async_unload(entry.entry_id)


def _entry_holding_three_pins(hass: HomeAssistant) -> MockConfigEntry:
    """
    An entry whose users hold PINs every way one can be held.

    Ann is on, Bob is turned off, and Unplaced has no slot number: each of
    them still holds their PIN.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_LOCKS: [LOCK_1_ENTITY_ID]},
        subentries_data=[
            *user_subentries(
                {
                    1: {CONF_NAME: "Ann", CONF_ENABLED: True, CONF_PIN: "1234"},
                    2: {CONF_NAME: "Bob", CONF_ENABLED: False, CONF_PIN: "5678"},
                }
            ),
            unnumbered_user_subentry(
                "Unplaced", **{CONF_ENABLED: True, CONF_PIN: "9999"}
            ),
        ],
        title="test",
    )
    entry.add_to_hass(hass)
    return entry


async def _async_edit_user(
    hass: HomeAssistant, entry: MockConfigEntry, title: str, user_input: dict
) -> Any:
    """Open the edit dialog for the user titled ``title`` and submit it."""
    subentry = next(s for s in entry.subentries.values() if s.title == title)
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_USER),
        context={"source": "reconfigure", "subentry_id": subentry.subentry_id},
    )
    with _holding():
        return await hass.config_entries.subentries.async_configure(
            result["flow_id"], user_input
        )


@pytest.mark.parametrize(
    "pin",
    [
        pytest.param("1234", id="enabled user"),
        pytest.param(" 1234 ", id="padded"),
        pytest.param("5678", id="turned-off user"),
        pytest.param("9999", id="user with no slot number"),
    ],
)
async def test_adding_a_user_with_another_users_pin_is_refused(
    hass: HomeAssistant, mock_lock_config_entry, pin: str
):
    """Two users sharing a PIN: whoever types it opens the door as either."""
    entry = _entry_holding_three_pins(hass)
    flow_id = await _start_user_subentry_flow(hass, entry)

    with _holding():
        result = await hass.config_entries.subentries.async_configure(
            flow_id, {CONF_NAME: "Cy", CONF_ENABLED: True, CONF_PIN: pin}
        )

    assert result["type"] == "form"
    assert result["errors"] == {CONF_PIN: "pin_not_unique"}
    assert "Cy" not in {s.title for s in entry.subentries.values()}


async def test_adding_a_user_with_a_pin_nobody_has_is_accepted(
    hass: HomeAssistant, mock_lock_config_entry
):
    """The counterpart: a PIN no user holds goes through."""
    entry = _entry_holding_three_pins(hass)
    flow_id = await _start_user_subentry_flow(hass, entry)

    with _holding():
        result = await hass.config_entries.subentries.async_configure(
            flow_id, {CONF_NAME: "Cy", CONF_ENABLED: True, CONF_PIN: "2468"}
        )

    assert result["type"] == "create_entry"
    assert result["data"][CONF_PIN] == "2468"


async def test_the_setup_flow_refuses_a_pin_an_earlier_user_took(
    hass: HomeAssistant, mock_lock_config_entry
):
    """The users collected so far are the entry's users."""
    flow_id = await _start_ui_config_flow(hass)
    await async_configure_flow(
        hass, flow_id, {CONF_NAME: "User 1", CONF_ENABLED: False, CONF_PIN: "1234"}
    )

    result = await async_configure_flow(
        hass, flow_id, {CONF_NAME: "User 2", CONF_ENABLED: True, CONF_PIN: "1234"}
    )

    assert result["step_id"] == "code_slot"
    assert result["errors"] == {CONF_PIN: "pin_not_unique"}
    assert result["description_placeholders"]["user_num"] == 2

    result = await async_configure_flow(
        hass, flow_id, {CONF_NAME: "User 2", CONF_ENABLED: True, CONF_PIN: "5678"}
    )

    assert result["errors"] == {}
    assert result["description_placeholders"]["user_num"] == 3


@pytest.mark.parametrize("stored", ["1234", " 1234"])
async def test_editing_a_user_leaves_a_shared_pin_alone(
    hass: HomeAssistant, mock_lock_config_entry, stored: str
):
    """
    A duplicate saved before the rule is refused only once it changes.

    The edited user's PIN is compared as it is read, stripped: one stored
    with padding is the same PIN submitted without it.
    """
    entry = _entry_with_users(
        hass,
        [LOCK_1_ENTITY_ID],
        {
            "Ann": {CONF_ENABLED: True, CONF_PIN: stored},
            "Bob": {CONF_ENABLED: True, CONF_PIN: "1234"},
        },
        unique_id="shared-pin",
    )

    result = await _async_edit_user(
        hass, entry, "Ann", {CONF_NAME: "Annie", CONF_ENABLED: True, CONF_PIN: "1234"}
    )

    assert result["type"] == "abort"
    assert "Annie" in {s.title for s in entry.subentries.values()}


@pytest.mark.parametrize("pin", ["5678", "9999"])
async def test_editing_a_user_onto_another_users_pin_is_refused(
    hass: HomeAssistant, mock_lock_config_entry, pin: str
):
    """A changed PIN is checked like a new one, against every other user."""
    entry = _entry_holding_three_pins(hass)

    result = await _async_edit_user(
        hass, entry, "Ann", {CONF_NAME: "Ann", CONF_ENABLED: True, CONF_PIN: pin}
    )

    assert result["type"] == "form"
    assert result["errors"] == {CONF_PIN: "pin_not_unique"}


@pytest.mark.parametrize(
    ("block", "who"),
    [
        pytest.param(
            {"A": {CONF_PIN: "2468"}, "B": {CONF_PIN: " 2468 "}}, "B", id="in the block"
        ),
        pytest.param({"A": {CONF_PIN: " 1234 "}}, "A", id="enabled user"),
        pytest.param({"A": {CONF_PIN: "5678"}}, "A", id="turned-off user"),
        pytest.param({"A": {CONF_PIN: "9999"}}, "A", id="user with no slot number"),
        pytest.param(
            {"A": {CONF_ENABLED: False, CONF_PIN: "2468"}, "B": {CONF_PIN: "2468"}},
            "B",
            id="turned-off in the block",
        ),
    ],
)
async def test_pasted_users_with_a_pin_another_user_has_are_refused(
    hass: HomeAssistant, mock_lock_config_entry, block: dict, who: str
):
    """The block clears the users already here as well as its own."""
    entry = _entry_holding_three_pins(hass)
    flow_id = await _start_user_subentry_flow(hass, entry, path="several")

    with _holding():
        result = await hass.config_entries.subentries.async_configure(
            flow_id, {CONF_USERS: block}
        )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "pin_not_unique_in_block"}
    assert result["description_placeholders"] == {"name": who}
    assert len(entry.subentries) == 3


async def test_pasted_users_with_pins_nobody_has_are_added(
    hass: HomeAssistant, mock_lock_config_entry
):
    """
    The counterpart: distinct PINs go through.

    So do several users with no PIN at all: no PIN is not a PIN they share.
    """
    entry = _entry_holding_three_pins(hass)
    flow_id = await _start_user_subentry_flow(hass, entry, path="several")

    with _holding():
        result = await hass.config_entries.subentries.async_configure(
            flow_id,
            {
                CONF_USERS: {
                    "A": {CONF_PIN: "2468"},
                    "B": {CONF_ENABLED: False},
                    "C": {CONF_ENABLED: False, CONF_PIN: "  "},
                    "D": {CONF_PIN: "1357"},
                }
            },
        )

    assert result["type"] == "abort"
    assert result["reason"] == "users_added"


async def test_the_setup_yaml_refuses_users_sharing_a_pin(
    hass: HomeAssistant, mock_lock_config_entry
):
    """Within the block, which is the whole configuration here."""
    flow_id = await _start_yaml_config_flow(hass)

    with _holding():
        result = await async_configure_flow(
            hass,
            flow_id,
            {
                CONF_USERS: {
                    "User 1": {CONF_ENABLED: False, CONF_PIN: "1234"},
                    "User 2": {CONF_ENABLED: True, CONF_PIN: "1234"},
                }
            },
        )

    assert result["step_id"] == "yaml"
    assert result["errors"] == {"base": "pin_not_unique_in_block"}
    assert result["description_placeholders"] == {"name": "User 2"}


@pytest.mark.parametrize("section", ["config", "config_subentries"])
def test_a_pasted_duplicates_message_names_the_user(section: str):
    """Both forms that take a pasted block say whose PIN collided."""
    strings = json.loads(
        Path("custom_components/lock_code_manager/strings.json").read_text()
    )
    errors = (
        strings["config"]["error"]
        if section == "config"
        else strings["config_subentries"]["user"]["error"]
    )

    assert set(re.findall(r"\{(\w+)\}", errors["pin_not_unique_in_block"])) == {"name"}
    assert "pin_not_unique" in errors


async def test_adding_a_user_refuses_a_pin_longer_than_a_state(
    hass: HomeAssistant, mock_lock_config_entry, caplog: pytest.LogCaptureFixture
):
    """Refused on its field, at most Home Assistant's 255-character state."""
    _, entry = await _start_options_flow(hass)
    flow_id = await _start_user_subentry_flow(hass, entry)

    with _holding():
        result = await hass.config_entries.subentries.async_configure(
            flow_id, {CONF_NAME: "User 2", CONF_ENABLED: True, CONF_PIN: OVERLONG_PIN}
        )

    assert result["type"] == "form"
    assert result["errors"] == {CONF_PIN: "invalid_pin"}
    assert LEAK_MARKER not in caplog.text

    with _holding():
        result = await hass.config_entries.subentries.async_configure(
            flow_id, {CONF_NAME: "User 2", CONF_ENABLED: True, CONF_PIN: "1" * 255}
        )

    assert result["type"] == "create_entry"
    assert result["data"][CONF_PIN] == "1" * 255


async def test_editing_a_user_refuses_a_pin_longer_than_a_state(
    hass: HomeAssistant, mock_lock_config_entry
):
    """The edit dialog applies the same limit."""
    entry = _entry_holding_three_pins(hass)

    result = await _async_edit_user(
        hass,
        entry,
        "Ann",
        {CONF_NAME: "Ann", CONF_ENABLED: True, CONF_PIN: OVERLONG_PIN},
    )

    assert result["type"] == "form"
    assert result["errors"] == {CONF_PIN: "invalid_pin"}

    result = await _async_edit_user(
        hass, entry, "Ann", {CONF_NAME: "Ann", CONF_ENABLED: True, CONF_PIN: "1" * 255}
    )

    assert result["type"] == "abort"


async def test_the_setup_flow_refuses_a_pin_longer_than_a_state(
    hass: HomeAssistant, mock_lock_config_entry
):
    """The setup flow's form applies the same limit."""
    flow_id = await _start_ui_config_flow(hass)

    result = await async_configure_flow(
        hass,
        flow_id,
        {CONF_NAME: "User 1", CONF_ENABLED: True, CONF_PIN: OVERLONG_PIN},
    )

    assert result["errors"] == {CONF_PIN: "invalid_pin"}
    assert result["description_placeholders"]["user_num"] == 1

    result = await async_configure_flow(
        hass, flow_id, {CONF_NAME: "User 1", CONF_ENABLED: True, CONF_PIN: "1" * 255}
    )

    assert result["errors"] == {}
    assert result["description_placeholders"]["user_num"] == 2


async def test_pasted_users_refuse_a_pin_longer_than_a_state(
    hass: HomeAssistant, mock_lock_config_entry, caplog: pytest.LogCaptureFixture
):
    """
    The block says which pasted user's PIN is too long, never the PIN.

    Nor does the log carry it.
    """
    entry = _entry_holding_three_pins(hass)
    flow_id = await _start_user_subentry_flow(hass, entry, path="several")

    with _holding():
        result = await hass.config_entries.subentries.async_configure(
            flow_id,
            {CONF_USERS: {"A": {CONF_PIN: "2222"}, "B": {CONF_PIN: OVERLONG_PIN}}},
        )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "pin_too_long_in_block"}
    assert result["description_placeholders"] == {"name": "B"}
    assert LEAK_MARKER not in caplog.text

    with _holding():
        result = await hass.config_entries.subentries.async_configure(
            flow_id, {CONF_USERS: {"A": {CONF_PIN: "1" * 255}}}
        )

    assert result["type"] == "abort"
    assert result["reason"] == "users_added"


async def test_the_setup_yaml_refuses_a_pin_longer_than_a_state(
    hass: HomeAssistant, mock_lock_config_entry, caplog: pytest.LogCaptureFixture
):
    """The setup flow's pasted block applies the same limit."""
    flow_id = await _start_yaml_config_flow(hass)

    with _holding():
        result = await async_configure_flow(
            hass, flow_id, {CONF_USERS: {"User 1": {CONF_PIN: OVERLONG_PIN}}}
        )

    assert result["errors"] == {"base": "pin_too_long_in_block"}
    assert result["description_placeholders"] == {"name": "User 1"}
    assert LEAK_MARKER not in caplog.text

    with _holding():
        result = await async_configure_flow(
            hass, flow_id, {CONF_USERS: {"User 1": {CONF_PIN: "1" * 255}}}
        )

    assert result["type"] == "create_entry"


@pytest.mark.parametrize("section", ["config", "config_subentries"])
def test_an_overlong_pin_has_a_message(section: str):
    """Both sections whose forms take a PIN can say why one was refused."""
    strings = json.loads(
        Path("custom_components/lock_code_manager/strings.json").read_text()
    )
    errors = (
        strings["config"]["error"]
        if section == "config"
        else strings["config_subentries"]["user"]["error"]
    )

    assert "255" in errors["invalid_pin"]
    assert "255" in errors["pin_too_long_in_block"]
    assert set(re.findall(r"\{(\w+)\}", errors["pin_too_long_in_block"])) == {"name"}


async def test_a_pin_stored_as_a_number_is_held(
    hass: HomeAssistant, mock_lock_config_entry
):
    """
    A legacy PIN stored as a number blocks the same PIN typed as text.

    And it is still its own user's: editing them without changing it is not
    refused for a duplicate.
    """
    entry = _entry_with_users(
        hass,
        [LOCK_1_ENTITY_ID],
        {
            "Ann": {CONF_ENABLED: True, CONF_PIN: 1234},
            "Bob": {CONF_ENABLED: True, CONF_PIN: "1234"},
        },
        unique_id="numeric-pin",
    )
    flow_id = await _start_user_subentry_flow(hass, entry)

    with _holding():
        result = await hass.config_entries.subentries.async_configure(
            flow_id, {CONF_NAME: "Cy", CONF_ENABLED: True, CONF_PIN: "1234"}
        )

    assert result["errors"] == {CONF_PIN: "pin_not_unique"}

    result = await _async_edit_user(
        hass, entry, "Ann", {CONF_NAME: "Annie", CONF_ENABLED: True, CONF_PIN: "1234"}
    )

    assert result["type"] == "abort"


# Another entry on the lock this test's entry has, or on a lock it does not.
SHARES_A_LOCK = [
    pytest.param([LOCK_1_ENTITY_ID], True, id="shares a lock"),
    pytest.param([LOCK_2_ENTITY_ID], False, id="no lock in common"),
]


@pytest.mark.parametrize(("other_locks", "refused"), SHARES_A_LOCK)
@pytest.mark.parametrize("pin", [TURNED_OFF_USERS_PIN, UNNUMBERED_USERS_PIN])
async def test_adding_a_user_with_a_pin_held_on_a_shared_lock(
    hass: HomeAssistant,
    mock_lock_config_entry,
    other_locks: list[str],
    refused: bool,
    pin: str,
):
    """Another entry on one of this entry's locks puts its PINs on that keypad."""
    entry_holding_pins_on(other_locks).add_to_hass(hass)
    _, entry = await _start_options_flow(hass)
    flow_id = await _start_user_subentry_flow(hass, entry)

    with _holding():
        result = await hass.config_entries.subentries.async_configure(
            flow_id, {CONF_NAME: "Cy", CONF_ENABLED: True, CONF_PIN: pin}
        )

    if refused:
        assert result["errors"] == {CONF_PIN: "pin_not_unique"}
    else:
        assert result["type"] == "create_entry"


@pytest.mark.parametrize(("other_locks", "refused"), SHARES_A_LOCK)
async def test_editing_a_user_onto_a_pin_held_on_a_shared_lock(
    hass: HomeAssistant, mock_lock_config_entry, other_locks: list[str], refused: bool
):
    """The edit dialog counts the other entry too."""
    entry_holding_pins_on(other_locks).add_to_hass(hass)
    _, entry = await _start_options_flow(hass)

    result = await _async_edit_user(
        hass,
        entry,
        "User 1",
        {CONF_NAME: "User 1", CONF_ENABLED: True, CONF_PIN: TURNED_OFF_USERS_PIN},
    )

    if refused:
        assert result["errors"] == {CONF_PIN: "pin_not_unique"}
    else:
        assert result["type"] == "abort"


@pytest.mark.parametrize(("other_locks", "refused"), SHARES_A_LOCK)
async def test_pasted_users_with_a_pin_held_on_a_shared_lock(
    hass: HomeAssistant, mock_lock_config_entry, other_locks: list[str], refused: bool
):
    """A pasted block counts the other entry, naming the pasted user only."""
    entry_holding_pins_on(other_locks).add_to_hass(hass)
    _, entry = await _start_options_flow(hass)
    flow_id = await _start_user_subentry_flow(hass, entry, path="several")

    with _holding():
        result = await hass.config_entries.subentries.async_configure(
            flow_id, {CONF_USERS: {"A": {CONF_PIN: UNNUMBERED_USERS_PIN}}}
        )

    if refused:
        assert result["errors"] == {"base": "pin_not_unique_in_block"}
        assert result["description_placeholders"] == {"name": "A"}
    else:
        assert result["reason"] == "users_added"


@pytest.mark.parametrize(("other_locks", "refused"), SHARES_A_LOCK)
async def test_the_setup_flow_refuses_a_pin_held_on_a_shared_lock(
    hass: HomeAssistant, mock_lock_config_entry, other_locks: list[str], refused: bool
):
    """The entry being created counts the entries on the locks it takes."""
    entry_holding_pins_on(other_locks).add_to_hass(hass)
    flow_id = await _start_ui_config_flow(hass)

    result = await async_configure_flow(
        hass,
        flow_id,
        {CONF_NAME: "User 1", CONF_ENABLED: True, CONF_PIN: TURNED_OFF_USERS_PIN},
    )

    assert result["errors"] == ({CONF_PIN: "pin_not_unique"} if refused else {})


@pytest.mark.parametrize(("other_locks", "refused"), SHARES_A_LOCK)
async def test_the_setup_yaml_refuses_a_pin_held_on_a_shared_lock(
    hass: HomeAssistant, mock_lock_config_entry, other_locks: list[str], refused: bool
):
    """The setup flow's pasted block counts them too."""
    entry_holding_pins_on(other_locks).add_to_hass(hass)
    flow_id = await _start_yaml_config_flow(hass)

    with _holding():
        result = await async_configure_flow(
            hass, flow_id, {CONF_USERS: {"User 1": {CONF_PIN: UNNUMBERED_USERS_PIN}}}
        )

    if refused:
        assert result["errors"] == {"base": "pin_not_unique_in_block"}
    else:
        assert result["type"] == "create_entry"


async def test_an_ignored_entry_on_the_lock_holds_no_pin(
    hass: HomeAssistant, mock_lock_config_entry
):
    """An entry the user ignored never puts PINs on a lock, so none is refused."""
    entry_holding_pins_on([LOCK_1_ENTITY_ID], source=SOURCE_IGNORE).add_to_hass(hass)
    _, entry = await _start_options_flow(hass)
    flow_id = await _start_user_subentry_flow(hass, entry)

    with _holding():
        result = await hass.config_entries.subentries.async_configure(
            flow_id,
            {CONF_NAME: "Cy", CONF_ENABLED: True, CONF_PIN: TURNED_OFF_USERS_PIN},
        )

    assert result["type"] == "create_entry"


async def _async_add_lock_2_to_users_with(
    hass: HomeAssistant, pin: str
) -> dict[str, Any]:
    """Add lock 2 to an entry on lock 1 whose second user holds ``pin``."""
    entry = _entry_with_users(
        hass,
        [LOCK_1_ENTITY_ID],
        {
            "User 1": {CONF_ENABLED: True, CONF_PIN: "1111"},
            "User 2": {CONF_ENABLED: False, CONF_PIN: pin},
        },
    )
    started = await hass.config_entries.options.async_init(entry.entry_id)
    with _holding():
        return await hass.config_entries.options.async_configure(
            started["flow_id"], {CONF_LOCKS: [LOCK_1_ENTITY_ID, LOCK_2_ENTITY_ID]}
        )


@pytest.mark.parametrize("pin", [TURNED_OFF_USERS_PIN, UNNUMBERED_USERS_PIN])
async def test_options_flow_refuses_a_lock_where_another_entry_has_a_users_pin(
    hass: HomeAssistant, mock_lock_config_entry, pin: str
) -> None:
    """
    Adding a lock puts the entry's PINs on a keypad another entry's PINs are on.

    The refusal names the lock, never the PIN or either user. Turned-off users
    count on both sides.
    """
    entry_holding_pins_on([LOCK_2_ENTITY_ID]).add_to_hass(hass)

    result = await _async_add_lock_2_to_users_with(hass, pin)

    assert result["type"] == "form"
    assert result["errors"] == {"base": "pin_conflict_on_lock"}
    assert result["description_placeholders"] == {"error_lock": LOCK_2_ENTITY_ID}
    _assert_options_error_renders(result)


async def test_options_flow_adds_a_lock_with_no_pin_in_common(
    hass: HomeAssistant, mock_lock_config_entry
) -> None:
    """The counterpart: another entry on the lock with other PINs is no bar."""
    entry_holding_pins_on([LOCK_2_ENTITY_ID]).add_to_hass(hass)

    result = await _async_add_lock_2_to_users_with(hass, "4826")

    assert result["type"] == "create_entry"
    assert result["data"][CONF_LOCKS] == [LOCK_1_ENTITY_ID, LOCK_2_ENTITY_ID]


@pytest.mark.parametrize(
    ("pin", "refused"), [(TURNED_OFF_USERS_PIN, True), ("4826", False)]
)
async def test_reauth_checks_pins_on_a_lock_it_adds(
    hass: HomeAssistant, mock_lock_config_entry, pin: str, refused: bool
) -> None:
    """A lock swapped in by reauth is checked as one the options flow adds."""
    entry_holding_pins_on([LOCK_2_ENTITY_ID]).add_to_hass(hass)
    entry = _entry_with_users(
        hass,
        [LOCK_1_ENTITY_ID],
        {"User 1": {CONF_ENABLED: True, CONF_PIN: pin}},
        unique_id="reauth-pins",
    )
    entry.async_start_reauth(hass, context={"lock_entity_id": LOCK_1_ENTITY_ID})
    await hass.async_block_till_done()
    [flow] = entry.async_get_active_flows(hass, {SOURCE_REAUTH})

    with _holding():
        result = await async_configure_flow(
            hass, flow["flow_id"], {CONF_LOCKS: [LOCK_2_ENTITY_ID]}
        )

    if refused:
        assert result["step_id"] == "reauth_confirm"
        assert result["errors"] == {"base": "pin_conflict_on_lock"}
        # The form still names the lock that disappeared; the error, the lock
        # refused.
        assert result["description_placeholders"]["lock"] == LOCK_1_ENTITY_ID
        assert result["description_placeholders"]["error_lock"] == LOCK_2_ENTITY_ID
    else:
        assert result["type"] == "abort"
        assert result["reason"] == "locks_updated"


@pytest.mark.parametrize("section", ["config", "options"])
def test_a_pin_conflict_on_a_lock_names_only_the_lock(section: str):
    """The reauth and options forms can say which lock, and nothing more."""
    strings = json.loads(
        Path("custom_components/lock_code_manager/strings.json").read_text()
    )

    message = strings[section]["error"]["pin_conflict_on_lock"]

    assert set(re.findall(r"\{(\w+)\}", message)) == {"error_lock"}
