"""
Z-Wave JS lock provider.

Handles push updates via access-control credential node events and operation
notifications for lock/unlock state changes. See AGENTS.md for the
provider's role in the data flow.
"""

from collections.abc import Callable, Collection, Iterator
import contextlib
from dataclasses import dataclass, field
from datetime import timedelta
import logging
import time
from typing import Any, override

from zwave_js_server.client import Client
from zwave_js_server.const import CommandClass, NodeStatus
from zwave_js_server.const.command_class.access_control import UserCredentialType
from zwave_js_server.const.command_class.lock import (
    ATTR_CODE_SLOT,
    ATTR_IN_USE,
    LOCK_USERCODE_PROPERTY,
    LOCK_USERCODE_STATUS_PROPERTY,
    CodeSlotStatus,
)
from zwave_js_server.const.command_class.notification import (
    AccessControlNotificationEvent,
    NotificationType,
)
from zwave_js_server.exceptions import BaseZwaveJSServerError, NotFoundError
from zwave_js_server.model.access_control import CredentialData, UserData
from zwave_js_server.model.node import Node
from zwave_js_server.util.lock import get_code_slot_value, get_usercodes

from homeassistant.components.zwave_js import lock_helpers
from homeassistant.components.zwave_js.const import (
    ATTR_COMMAND_CLASS_NAME,
    ATTR_EVENT,
    ATTR_EVENT_LABEL,
    ATTR_HOME_ID,
    ATTR_NODE_ID,
    ATTR_PARAMETERS,
    ATTR_TYPE,
    DOMAIN as ZWAVE_JS_DOMAIN,
    ZWAVE_JS_NOTIFICATION_EVENT,
)
from homeassistant.components.zwave_js.helpers import async_get_node_from_entity_id
from homeassistant.components.zwave_js.models import ZwaveJSData
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import ATTR_DEVICE_ID
from homeassistant.core import Event, callback
from homeassistant.exceptions import HomeAssistantError

from ..model.credentials import (
    Credential,
    CredentialRef,
    CredentialType,
    CredentialTypeCapability,
    LockCapabilities,
    SetUserResult,
    SlotCredential,
    User,
    WriteResult,
)
from ..model.exceptions import (
    CodeRejectedError,
    DuplicateCodeError,
    LockCannotHoldPins,
    LockCodeManagerProviderError,
    LockDisconnected,
    LockHasNoPinType,
    LockOperationFailed,
    LockOperationUnsupported,
)
from ._base import BaseLock
from ._util import is_masked_code, parse_tag
from ._zwave import (
    ACCESS_CONTROL_PIN_USE_TO_LOCKED,
    access_control_user,
    answers_write_in_flight,
    log_not_a_use,
)

_LOGGER = logging.getLogger(__name__)


@contextlib.contextmanager
def _timed(entity_id: str, slot: int, op: str) -> Iterator[None]:
    """
    Log how long one call to the driver took, and how it ended.

    The result is ``ok``, or the error's translation key (the Supervision
    status HA mapped it to) or its type: never the PIN.
    """
    start = time.monotonic()
    result = "ok"
    try:
        yield
    except BaseException as err:
        result = getattr(err, "translation_key", None) or type(err).__name__
        raise
    finally:
        _LOGGER.debug(
            "%s slot %s: driver %s %s in %.0f ms",
            entity_id,
            slot,
            op,
            result,
            (time.monotonic() - start) * 1000,
        )


# Numeric ``ZWaveErrorCodes`` values from node-zwave-js. zwave-js-server-python
# surfaces the code as a bare int on ``FailedZWaveCommand.zwave_error_code``
# and ships no enum for it, so the names live here. The driver also appends the
# padded form to its message ("... (ZW0322)").
_ZWAVE_ERROR_CC_NOT_SUPPORTED = 302
_ZWAVE_ERROR_CC_NOT_IMPLEMENTED = 303
_ZWAVE_ERROR_CC_NO_API = 304
_ZWAVE_ERROR_ARGUMENT_INVALID = 322

# Codes that mean the request is invalid for this node, so no retry can ever
# succeed: the caller passed an out-of-range slot or user identifier, or asked
# for a command class the node does not implement. Every Argument_Invalid the
# access control API raises is a bounds or shape check on our own arguments
# (slot range, user range, credential type), never a transport symptom.
#
# This is deliberately a list of PERMANENT codes rather than a list of
# transient ones: an unrecognized code -- including any node-zwave-js adds
# later -- falls through to the retry path it has today, so the worst case of
# an incomplete table is the old behavior rather than a wrongly suspended slot.
_PERMANENT_ZWAVE_ERROR_CODES: frozenset[int] = frozenset(
    {
        _ZWAVE_ERROR_CC_NOT_SUPPORTED,
        _ZWAVE_ERROR_CC_NOT_IMPLEMENTED,
        _ZWAVE_ERROR_CC_NO_API,
        _ZWAVE_ERROR_ARGUMENT_INVALID,
    }
)


def _mapped_zwave_error(
    err: BaseZwaveJSServerError, context: str
) -> LockCodeManagerProviderError:
    """
    Classify a zwave-js-server error as permanent or transient.

    Treating every server-side error as transient is what let an
    out-of-range slot present as an unreachable lock: the write failed
    deterministically, the retry path fed the lock circuit breaker, and the
    only thing the user saw was "Update failed 3 consecutive times" while
    reads kept succeeding and resetting the breaker (issue #1398).
    """
    code = getattr(err, "zwave_error_code", None)
    if code in _PERMANENT_ZWAVE_ERROR_CODES:
        return LockOperationUnsupported(f"{context}: {err}")
    return LockDisconnected(f"{context}: {err}")


_PIN_TYPE_STR = lock_helpers.CREDENTIAL_TYPE_MAP[UserCredentialType.PIN_CODE]
_PASSWORD_TYPE_STR = lock_helpers.CREDENTIAL_TYPE_MAP[UserCredentialType.PASSWORD]
# User Credential Command Class. The library has no CommandClass member for it.
_USER_CREDENTIAL_CC_ID = 0x83

# Z-Wave UserCredentialType -> domain CredentialType. The domain vocabulary
# is intentionally narrower than the Z-Wave one: types with no domain
# equivalent (BLE, UWB, DESFIRE, unspecified/eye/hand biometrics) are
# omitted and silently dropped by async_get_users. The base orchestration
# only acts on Personal Identification Number credentials today, but the
# non-PIN types we can represent are surfaced so direct callers (and a
# future expansion past PIN-only) see the full picture without another
# read.
_ZWAVE_TO_DOMAIN_CREDENTIAL_TYPE: dict[UserCredentialType, CredentialType] = {
    UserCredentialType.PIN_CODE: CredentialType.PIN,
    UserCredentialType.PASSWORD: CredentialType.PASSWORD,
    UserCredentialType.RFID_CODE: CredentialType.RFID,
    UserCredentialType.NFC: CredentialType.NFC,
    UserCredentialType.FACE_BIOMETRIC: CredentialType.FACE,
    UserCredentialType.FINGER_BIOMETRIC: CredentialType.FINGERPRINT,
}


@dataclass(repr=False, eq=False)
class ZWaveJSLock(BaseLock):
    """
    Class to represent ZWave JS lock.

    PIN management runs entirely through node-zwave-js's unified
    ``access_control`` API, which dispatches to User Code CC or User
    Credential CC internally. This relies on the driver fixes in
    zwave-js 15.24.3 (spec-compliant interview that defers to User Code
    CC when User Credential CC is inactive, and tolerant masked-code
    write verification) -- guaranteed by the integration's minimum Home
    Assistant version. The legacy User Code CC value-path fallback that
    worked around the pre-15.24.3 capability bug (#1251) has been removed.

    One temporary bridge remains: the User Code CC report shim (grep
    ``_uc_``), which compensates for report-driven User Code CC changes
    emitting no unified credential events on released drivers. See the
    shim section below for details and the removal recipe.
    """

    lock_config_entry: ConfigEntry = field(repr=False)
    # Home Assistant event-bus listeners (separate lifecycle from push
    # subscriptions: registered in ``async_setup``, released in
    # ``async_unload``).
    _listeners: list[Callable[[], None]] = field(init=False, default_factory=list)
    # The slot of a PIN write in flight on a node advertising User Code
    # Command Class, and whether the lock refused it as a duplicate. User
    # Code Command Class has no in-band duplicate result: the lock's only
    # word is Access Control notification 15, which arrives while the driver
    # is still verifying the write -- and a masking version 1 lock's
    # read-back of the OLD code passes that verification.
    _uc_write_slot: int | None = field(init=False, default=None)
    # The credential type the driver files this lock's PINs under, once
    # known; see ``_async_pin_type``. None until the first lookup.
    _pin_type: UserCredentialType | None = field(init=False, default=None)
    _uc_write_refused: bool = field(init=False, default=False)

    @property
    def node(self) -> Node:
        """
        Return ZWave JS node.

        Home Assistant's helper raises a bare ``ValueError`` while the
        zwave_js config entry is still loading (issue #1321); translate it
        to ``LockDisconnected`` so callers route it to the degraded/retry
        path instead of treating it as an unexpected crash.
        """
        try:
            return async_get_node_from_entity_id(
                self.hass, self.lock.entity_id, self.ent_reg
            )
        except ValueError as err:
            raise LockDisconnected(f"Z-Wave JS node unavailable: {err}") from err

    # The plain read is the driver's value cache; only a hard refresh asks the node.
    fresh_read_is_hard_refresh = True
    # A dead node's commands are queued and land whenever it comes back.
    check_available_before_exchange = True

    @property
    @override
    def supports_push(self) -> bool:
        """Return whether this lock supports push-based updates."""
        return True

    @property
    @override
    def connection_check_interval(self) -> timedelta | None:
        """Z-Wave JS exposes config entry state changes, so skip polling."""
        return None

    @property
    @override
    def hard_refresh_interval(self) -> timedelta | None:
        """
        Disable periodic drift detection: Z-Wave is event-driven end to end.

        Both User Code CC and User Credential CC push change notifications, so a
        periodic re-read would only catch out-of-band programming that arrived
        with no event -- and on a masking lock a re-read cannot recover the value
        anyway, so it would not even resolve the slot it claims to protect. LCM
        does not chase silent out-of-band changes, so the hourly poll earned its
        keep for neither readability nor occupancy. Hard refresh is still used on
        demand (initial load, missing/unknown slots) and by the worker's
        read-back after each write -- just not on a timer.
        """
        return None

    @property
    @override
    def supports_native_users(self) -> bool:
        """Return True: this provider implements the credential primitives."""
        return True

    def _pin_state(self, data: str | bytes | None) -> SlotCredential:
        """
        Project Z-Wave credential data to a SlotCredential.

        Universal across both command classes (User Code CC and User
        Credential CC): a present slot whose code we can read becomes
        ``known``; a present slot whose code is withheld becomes
        ``unreadable``. Many locks report the PIN back masked (all
        asterisks) or omit it entirely for security -- those carry no
        comparable value, so they are unreadable, NOT ``known`` of the
        masked string (which would surface a wrong PIN and never
        reconcile against the configured one).
        """
        if not data:
            return SlotCredential.unreadable()
        # CredentialData.data is str | bytes; decode bytes so a Personal
        # Identification Number is the digit string, not "b'1234'".
        code = data if isinstance(data, str) else data.decode()
        if not code or is_masked_code(code):
            return SlotCredential.unreadable()
        return SlotCredential.known(code)

    def _user_code_alias(self, types: Collection[str]) -> bool:
        """
        Return whether the driver lists this lock's codes as passwords only.

        For a lock it drives through User Code Command Class, Z-Wave JS lists
        exactly one credential type over the same slots: PIN when the lock
        says its codes are digits only, password when it says they may hold
        other characters too. Either way they are the slots Lock Code Manager
        writes PINs to, and a numeric PIN is a valid password, so such a lock
        is managed through the password type (issue #1936). A lock with User
        Credential Command Class lists its credential types for real, and a
        password there is not a PIN.
        """
        return (
            _PIN_TYPE_STR not in types
            and _PASSWORD_TYPE_STR in types
            and self._node_advertises_user_code_cc()
            and not any(
                cc.id == _USER_CREDENTIAL_CC_ID for cc in self.node.command_classes
            )
        )

    async def _async_pin_type(self) -> UserCredentialType:
        """
        Return the credential type this lock's PINs are filed under.

        PIN, unless the lock is driven through User Code Command Class and
        the driver lists its codes as passwords (``_user_code_alias``). Read
        from the driver's cached capabilities once per instance: it can only
        change with a re-interview, which reloads the entry.
        """
        if self._pin_type is None:
            caps = await self._async_read_credential_capabilities()
            self._pin_type = (
                UserCredentialType.PASSWORD
                if self._user_code_alias(caps["supported_credential_types"])
                else UserCredentialType.PIN_CODE
            )
        return self._pin_type

    async def _async_read_access_control(
        self,
    ) -> tuple[list[UserData], list[CredentialData]]:
        """Return the driver's cached users and credentials, every type kept."""
        try:
            users = await self.node.access_control.get_users_cached()
            credentials = await self.node.access_control.get_all_credentials_cached()
        except BaseZwaveJSServerError as err:
            raise _mapped_zwave_error(err, "get users failed") from err
        except HomeAssistantError as err:
            raise LockOperationFailed(f"get users failed: {err}") from err
        return users, credentials

    @override
    async def async_get_users(self, slots: Collection[int] | None = None) -> list[User]:
        """
        Read every user and all of their credentials from the lock.

        Returns users carrying every credential type the domain model can
        represent (Personal Identification Number, Radio Frequency
        Identification, Near Field Communication, password, face,
        fingerprint). The base orchestration filters to Personal
        Identification Number at the slot-projection layer via
        ``user.pin_credentials``, so this method does no type-specific
        filtering -- direct callers see the full picture without an
        extra read. Z-Wave credential types with no domain equivalent
        (BLE, UWB, DESFIRE, unspecified/eye/hand biometrics) are
        dropped.

        ``slots`` is ignored: the node read covers every user in one call,
        so narrowing the question would save nothing. The answer may
        therefore name slots outside the scope, which callers filter.

        Uses the unified ``access_control`` API which dispatches to UC
        or U3C internally per node-zwave-js v15.24.3+. A User Code CC
        lock surfaces one user per occupied slot here too, because the
        unified API models each User Code CC slot as an implicit user
        carrying its single PIN credential.
        """
        pin_type = await self._async_pin_type()
        users, credentials = await self._async_read_access_control()
        users_by_id: dict[int, User] = {
            user.user_id: User(
                user_id=user.user_id,
                name=user.user_name,
                active=user.active,
            )
            for user in users
        }
        for cred in credentials:
            domain_type = (
                CredentialType.PIN
                if cred.type is pin_type
                else _ZWAVE_TO_DOMAIN_CREDENTIAL_TYPE.get(cred.type)
            )
            owner = users_by_id.get(cred.user_id)
            if domain_type is None or owner is None:
                continue
            # _pin_state decodes the Personal Identification Number value
            # so the slot-projection sees a comparable string. For other
            # credential types the data is opaque to Lock Code Manager
            # (an RFID tag identifier, a biometric hash, ...), so they
            # surface as unreadable -- "the slot is occupied" without
            # revealing a value the integration would not act on anyway.
            state = (
                self._pin_state(cred.data)
                if cred.type is pin_type
                else SlotCredential.unreadable()
            )
            owner.credentials.append(
                Credential(type=domain_type, slot=cred.slot, state=state)
            )
        return list(users_by_id.values())

    @override
    async def async_get_usercodes(
        self, slots: Collection[int] | None = None
    ) -> dict[int, SlotCredential]:
        """
        Project to slots, then rescue occupied slots the unified read left valueless.

        Deliberately overrides the projection rather than ``async_get_users``:
        the user list also drives the write paths (delete-owner resolution
        and ``async_set_user``'s adoption scan), and an occupancy inferred
        from the value database must not redirect which user a write
        targets. Read-repair belongs to the read.
        """
        codes = await super().async_get_usercodes(slots)
        return self._overlay_uc_occupancy(codes)

    def _overlay_uc_occupancy(
        self, codes: dict[int, SlotCredential]
    ) -> dict[int, SlotCredential]:
        """
        Upgrade empty slots that User Code CC reports occupied to ``unreadable``.

        When a lock reports ``userIdStatus`` occupied while withholding the
        code itself, node-zwave-js's User Code CC adapter drops the
        credential from the unified read rather than returning it with no
        value. The slot then projects to ``empty()``, which tells the sync
        layer the write definitively did not land -- so it rewrites, fails
        to confirm again, and the slot is held after its tries although its
        Personal Identification Number works on the keypad (issue #1397).

        ``userIdStatus`` is the occupancy authority and the credential
        supplies only the value, so an occupied slot with no credential is
        ``unreadable`` -- "something is here, we cannot read it" -- never
        ``empty``. Consequences of that split:

        - A cleared slot reports ``AVAILABLE``, so clears still confirm.
        - Only ``empty`` entries are upgraded; a readable credential always
          outranks the fallback, so a healthy lock is untouched.
        - ``in_use`` is compared against ``True`` explicitly: ``None`` means
          the value database holds no status for the slot, which is absence
          of evidence, not evidence of occupancy.

        Read-only against the driver's value database (no device traffic),
        and only for nodes advertising User Code CC -- a native User
        Credential CC lock reports its own credentials and needs no
        fallback.
        """
        if not self._node_advertises_user_code_cc():
            return codes
        for code_slot in get_usercodes(self.node):
            slot = code_slot[ATTR_CODE_SLOT]
            if code_slot.get(ATTR_IN_USE) is not True:
                continue
            if codes.get(slot, SlotCredential.empty()).is_empty:
                codes[slot] = SlotCredential.unreadable()
        return codes

    @override
    async def async_get_capabilities(self) -> LockCapabilities:
        """
        Report the lock's user/credential capabilities via the unified API.

        Every lock -- U3C or User Code CC -- routes through the unified
        ``access_control`` API, which dispatches to the right command class
        internally (zwave-js 15.24.3+ defers to User Code CC when User
        Credential CC is inactive). Masked-code locks stay correct via the
        universal read projection (``_pin_state`` maps a withheld code to
        ``unreadable``) and tolerant write handling (a driver
        ``ERROR_UNKNOWN`` from the masked read-back verification is treated
        as a completed set in ``async_set_credential``, not a rejection).

        ``num_slots == 0`` while a PIN type is advertised is no longer a
        routing branch -- it means the node interview is incomplete or the
        driver is too old. Before concluding that, a one-shot recovery
        query re-reads the users count from the device (see
        ``_async_recover_user_code_slot_count``); only when the re-read is
        still degenerate do we raise an actionable error (issue #1298).
        """
        caps = await self._async_read_credential_capabilities()
        alias = self._user_code_alias(caps["supported_credential_types"])
        self._pin_type = (
            UserCredentialType.PASSWORD if alias else UserCredentialType.PIN_CODE
        )
        pin_key = _PASSWORD_TYPE_STR if alias else _PIN_TYPE_STR
        pin = caps["supported_credential_types"].get(pin_key)

        # Whether the recovery query failed. It may succeed once the lock is
        # awake, so its failure is no answer about the lock's slots. A lock
        # with no User Code Command Class gets no query: only a re-interview
        # changes what it reports, so waiting will not help it.
        unasked = False
        if (
            pin is not None
            and pin["num_slots"] == 0
            and self._node_advertises_user_code_cc()
        ):
            if await self._async_recover_user_code_slot_count():
                caps = await self._async_read_credential_capabilities()
                pin = caps["supported_credential_types"].get(pin_key)
            else:
                unasked = True

        if pin and pin["num_slots"] > 0:
            return LockCapabilities(
                supports_user_management=caps["supports_user_management"],
                max_users=caps["max_users"],
                credential_types={
                    CredentialType.PIN: CredentialTypeCapability(
                        num_slots=pin["num_slots"],
                        min_length=pin["min_length"],
                        max_length=pin["max_length"],
                        supports_learn=pin["supports_learn"],
                    )
                },
                max_user_name_length=caps.get("max_user_name_length", 0),
            )

        if pin is not None:
            # PIN type advertised but zero usable slots. Re-reading can't
            # conjure the missing slot values: either the node interview is
            # incomplete (it completed while the lock was asleep) or the
            # connected Z-Wave JS driver predates the spec-compliant
            # capability fix (15.24.3). Surface the real remedy rather than
            # the base's misleading "does not advertise PIN credential
            # support" (issue #1298).
            # Unasked, the plain provider error: the same message, but the
            # capacity check skips it like any lock it could not reach,
            # rather than refusing a lock that may only need waking.
            error = LockCodeManagerProviderError if unasked else LockCannotHoldPins
            raise error(
                f"{self.lock.entity_id}: lock reports no usable PIN slots -- "
                "the node interview is likely incomplete or the Z-Wave JS "
                "driver is older than 15.24.3. Re-interview the lock with it "
                "awake and update Z-Wave JS, then reload."
            )

        # No PIN credential type at all. The driver lists no types for a
        # User Credential Command Class lock whose interview never read
        # them, so every PIN read fails in the driver with "out of range"
        # (ZW0322) before reaching the lock: say so (issue #1936). That
        # view a re-interview may change, and the lock may hold PINs, so it
        # is LockCannotHoldPins. A lock listing only other types (cards,
        # fingerprints, or passwords alongside User Credential Command
        # Class) really has no PINs to manage. A User Code Command Class
        # lock whose codes are listed as passwords never gets here: they
        # are its PINs (``_user_code_alias``).
        types = caps["supported_credential_types"]
        if not types:
            raise LockCannotHoldPins(
                f"{self.lock.entity_id}: Z-Wave JS reports no credential "
                "types for this lock -- the node interview is likely "
                "incomplete. Re-interview the lock with it awake, then reload."
            )
        raise LockHasNoPinType(
            f"{self.lock.entity_id}: lock does not advertise PIN credential "
            f"support (Z-Wave JS lists only: {', '.join(sorted(types))})"
        )

    async def _async_read_credential_capabilities(self) -> dict[str, Any]:
        """Read raw credential capabilities, mapping transport errors."""
        try:
            return await lock_helpers.async_get_credential_capabilities(self.node)
        except BaseZwaveJSServerError as err:
            raise _mapped_zwave_error(err, "get capabilities failed") from err
        except HomeAssistantError as err:
            raise LockOperationFailed(f"get capabilities failed: {err}") from err

    async def _async_recover_user_code_slot_count(self) -> bool:
        """
        Re-query the User Code CC users count so the driver caches it.

        The driver derives a User Code CC lock's PIN slot count from the
        cached ``supportedUsers`` value and reports 0 when it is missing
        from the value database -- the state a battery lock lands in when
        its interview completes while asleep (common right after a
        factory-reset re-inclusion, issue #1298). ``refreshValues`` on the
        CC reads that same cached value rather than re-querying it, so the
        only primitive that repopulates it is the CC API ``getUsersCount``
        device query: the solicited UsersNumberReport persists
        ``supportedUsers``, after which the cached capability read serves
        real numbers.

        Returns True when the query completed and a capability re-read is
        worthwhile; False when it failed (the caller falls through to the
        actionable structural error).
        """
        _LOGGER.info(
            "Lock %s reports zero PIN slots; re-querying the User Code CC "
            "users count once before concluding the lock is unusable",
            self.lock.entity_id,
        )
        # .get() rather than subscription: a KeyError from a node model
        # missing its root endpoint would escape past every typed handler
        # and get the lock dropped instead of degraded.
        endpoint = self.node.endpoints.get(0)
        if endpoint is None:
            return False
        try:
            await endpoint.async_invoke_cc_api(CommandClass.USER_CODE, "getUsersCount")
        except BaseZwaveJSServerError as err:
            _LOGGER.debug(
                "Lock %s: users count recovery query failed: %s",
                self.lock.entity_id,
                err,
            )
            return False
        return True

    @override
    async def async_set_user(self, user: User) -> SetUserResult:
        """
        Find-or-create the lock user for the LCM slot encoded in ``user.name``.

        The base seam passes a tagged ``user.name`` (``lcm:<slot>:<display>``)
        whose slot is the LCM-side identity for this credential. The Z-Wave
        lock's own ``user_id`` is whatever Z-Wave happens to allocate; LCM
        treats it as opaque and rediscovers it via the tag on every call:

        1. Scan the lock's current user list for a user whose name carries
           the same ``lcm:<slot>:`` tag.
        2. If found (UPDATE): rename via ``async_set_user`` with the
           existing ``user_id``, return that id.
        3. If not (legacy adoption): scan for an *untagged* user whose
           ``user_id == slot`` that also owns a PIN at ``credential.slot
           == slot``. Pre-PR-C LCM pinned ``user_id`` to the slot, so
           such a user is almost certainly the LCM 2.0 user for this
           slot. Adopting it preserves a single per-slot anchor across
           the upgrade.
        4. Otherwise (CREATE): allocate a fresh ``user_id`` via
           ``async_set_user(user_id=None)`` (Z-Wave finds first free).

        ``user.user_id`` set by the seam is used only as the slot identity
        when ``user.name`` is untagged (defensive fallback; the seam
        always passes a tagged name on this code path).
        """
        slot = self._slot_from_seam_user(user)
        existing_user_id = await self._find_user_index_for_slot(slot)
        write_user_id: int | None = existing_user_id
        try:
            result = await lock_helpers.async_set_user(
                self.node,
                user_id=write_user_id,
                user_name=user.name,
                active=user.active,
            )
        except BaseZwaveJSServerError as err:
            raise _mapped_zwave_error(err, f"set user for slot {slot} failed") from err
        except HomeAssistantError as err:
            raise LockOperationFailed(
                f"set user for slot {slot} failed: {err}"
            ) from err
        return SetUserResult(
            user_id=result["user_id"], created=existing_user_id is None
        )

    async def _find_user_index_for_slot(
        self, slot: int, *, adopt_untagged: bool = True
    ) -> int | None:
        """
        Return the lock ``user_id`` LCM owns for ``slot``, if any.

        Two lookups, in priority order:

        1. **Canonical** -- a user whose name carries the ``lcm:<slot>:``
           tag. This is the post-PR-C identity rule.
        2. **Legacy adoption** -- an *untagged* user whose ``user_id ==
           slot`` AND who owns a Personal Identification Number
           credential at ``credential.slot == slot``. Pre-PR-C LCM pinned
           ``user_id`` to the slot, so a user matching both halves of the
           old invariant is almost certainly the LCM 2.0 user for this
           slot. Adopting it (the subsequent ``async_set_user`` rewrites
           the name to the tagged form) preserves a single identifiable
           user per slot across the upgrade. Without this fallback the
           new model would CREATE a second user every time, silently
           leaving the pre-upgrade Personal Identification Number active
           on the lock.

           The legacy pass MUST skip users whose names already parse to
           ANY LCM slot, so a user tagged for slot A is never adopted as
           slot B's anchor.

        ``adopt_untagged=False`` skips the legacy pass: the release path
        deletes what it finds, so it must never find a user LCM did not tag.

        Both passes read a tag with ``slot_tag``: a bare-digit name is
        LCM's only where LCM would have written one -- a lock whose name
        limit cannot fit ``lcm:<slot>:``. Anywhere else a user named ``3``
        is the homeowner's: the first pass never finds it (#1729), and to
        the legacy pass it is as untagged as any other name.

        Returns ``None`` when neither lookup matches.
        """
        users = await self.async_get_users()
        await self._get_cached_capabilities()  # what ``slot_tag`` weighs
        try:
            return next(
                existing.user_id
                for existing in users
                if self.slot_tag(existing) == slot
            )
        except StopIteration:
            if not adopt_untagged:
                return None
            return next(
                (
                    existing.user_id
                    for existing in users
                    if existing.user_id == slot and self.slot_tag(existing) is None
                    for cred in existing.pin_credentials
                    if cred.slot == slot
                ),
                None,
            )

    @override
    async def async_release_managed_slot(
        self, slot: int, *, written: bool = False
    ) -> None:
        """
        Remove LCM's PIN from its tagged user for ``slot``; clear a User Code slot.

        A User Credential lock keeps a user record per slot, tagged
        ``lcm:<slot>:``, holding the PIN LCM wrote at credential slot
        ``slot``. The user is found by its tag ONLY, never by adoption: an
        untagged user is never touched here (#1518/#1694). Finding no tagged
        user warns only when ``written`` -- LCM's store shows it wrote a PIN
        to this slot -- as LCM's code may still be on the lock under a user
        it can no longer recognize. A slot never turned on had no code of
        LCM's to lose, so that is logged at debug.

        LCM wrote only that PIN, so only that PIN is LCM's to remove. The
        user may also hold credentials someone added in the vendor's app (an
        RFID tag, a fingerprint, another PIN); deleting the user would
        cascade to them. So the user goes only when LCM's PIN is all it
        holds -- one User Delete, whose cascade takes the PIN -- and
        otherwise only the PIN goes and the user stays. The check reads the
        driver's raw credentials, not ``async_get_users``, which drops the
        credential types LCM has no name for (DESFire, BLE, UWB, ...).

        A user kept loses LCM's tag in the same release (``_async_untag``),
        PIN first: it is an ordinary user of the lock's now, and a later use
        of the slot number must not find it as LCM's and write onto it. A
        failed rename still leaves the release done -- LCM's PIN is gone --
        and is logged.

        A User Code lock has no user records -- each slot is an implicit
        user carrying one PIN -- so the base clears the slot, as before.
        """
        if not await self._supports_user_records():
            await super().async_release_managed_slot(slot, written=written)
            return
        user_id = await self._find_user_index_for_slot(slot, adopt_untagged=False)
        if user_id is None:
            # Never fall back to an untagged user: deleting it, or its PIN,
            # would delete a code LCM may never have created.
            if not written:
                _LOGGER.debug(
                    "Lock %s: released slot %s, which LCM never wrote a PIN "
                    "to; no user carries its tag, so nothing was removed",
                    self.lock.entity_id,
                    slot,
                )
                return
            _LOGGER.warning(
                "Lock %s: released slot %s, but no user on the lock carries "
                "LCM's tag for it, so nothing was removed. A code may remain "
                "that LCM cannot identify as its own (for example, if its "
                "user was renamed in the lock vendor's app); remove it there "
                "if it should not open the door",
                self.lock.entity_id,
                slot,
            )
            return
        pin_type = await self._async_pin_type()
        users, credentials = await self._async_read_access_control()
        held = [cred for cred in credentials if cred.user_id == user_id]
        lcm_pin = any(cred.type is pin_type and cred.slot == slot for cred in held)
        if len(held) == int(lcm_pin):
            await self.async_delete_user(user_id)
            return
        if lcm_pin:
            await self._delete_credential(
                CredentialRef(user_id=user_id, type=CredentialType.PIN, slot=slot)
            )
        name = next((u.user_name for u in users if u.user_id == user_id), None)
        await self._async_untag(slot, user_id, name or "")

    async def _async_untag(self, slot: int, user_id: int, name: str) -> None:
        """
        Rename the user LCM tagged for ``slot`` to a name that claims no slot.

        What the user was called before LCM adopted it is not kept anywhere
        (adoption wrote over it), so it keeps the display part of its tagged
        name -- ``Alice`` of ``lcm:2:Alice`` -- or no name at all when that is
        empty or would read as a tag itself (a bare ``3``). Z-Wave allows an
        empty user name. A failure is logged, not raised: LCM's PIN is
        already gone, so the release is done.
        """
        _, display = parse_tag(name)
        neutral = display if parse_tag(display)[0] is None else ""
        try:
            await lock_helpers.async_set_user(
                self.node, user_id=user_id, user_name=neutral
            )
        except (BaseZwaveJSServerError, HomeAssistantError) as err:
            _LOGGER.warning(
                "Lock %s: released slot %s and removed LCM's PIN, but could "
                "not rename user %s, which holds other credentials, to drop "
                "LCM's tag (%s). Until it is renamed, turning slot %s on "
                "again writes onto that user; rename it in the lock vendor's "
                "app",
                self.lock.entity_id,
                slot,
                user_id,
                err,
                slot,
            )

    @override
    async def async_delete_user(self, user_id: int) -> None:
        """Delete the lock user (cascades its credentials)."""
        try:
            await lock_helpers.async_delete_user(self.node, user_id)
        except BaseZwaveJSServerError as err:
            raise _mapped_zwave_error(err, f"delete user {user_id} failed") from err
        except HomeAssistantError as err:
            raise LockOperationFailed(f"delete user {user_id} failed: {err}") from err

    @override
    async def async_set_credential(
        self,
        user_id: int,
        credential: Credential,
        pin: str,
        *,
        name: str | None,
    ) -> WriteResult:
        """
        Write the PIN credential under user_id; map device rejections.

        The write goes through HA's ``lock_helpers.async_set_credential``,
        whose translation-key errors are mapped to LCM's typed exceptions.

        A driver ``ERROR_UNKNOWN`` (HA key ``credential_rejected_unknown``)
        is treated as a COMPLETED-but-unconfirmed set rather than a
        rejection: the driver returns it when its post-write verification
        can't confirm the code, which happens for genuinely write-only or
        masked/withheld locks -- there the write actually succeeded
        (``userIdStatus`` -> Enabled). The seam's verified-credential
        lifecycle records it pending and reconciles it (last-set tracking
        + the masked-as-unreadable read-back) rather than permanently
        disabling an accepted write. (zwave-js 15.24.3 fixed the narrower
        User Code CC v1 case where code obfuscation produced this error
        falsely; this branch now guards the remaining unverifiable writes.)
        Definitive rejections (duplicate, occupied, manufacturer rules,
        validation) still surface as typed errors -- including a duplicate
        a User Code lock refuses by notification alone (see
        ``_uc_write_slot``), whatever the driver answered.
        """
        pin_type = await self._async_pin_type()
        self._uc_write_refused = False
        if self._node_advertises_user_code_cc():
            self._uc_write_slot = credential.slot
        try:
            with _timed(self.lock.entity_id, credential.slot, "set"):
                await lock_helpers.async_set_credential(
                    self.node,
                    user_id,
                    pin_type,
                    pin,
                    credential_slot=credential.slot,
                )
        except BaseZwaveJSServerError as err:
            # Retry a transient command failure (e.g. a sleeping/battery lock);
            # suspend only on a code the node can never accept. _mapped_zwave_error
            # decides which, since the two are indistinguishable from here.
            raise _mapped_zwave_error(
                err, f"set credential slot {credential.slot} failed"
            ) from err
        except HomeAssistantError as err:
            key = getattr(err, "translation_key", None)
            if key == "credential_rejected_unknown" and not self._uc_write_refused:
                _LOGGER.debug(
                    "Lock %s slot %s: driver returned ERROR_UNKNOWN; treating "
                    "as an optimistic (unconfirmed) set -- the lock is "
                    "write-only or reports the code back masked. The seam "
                    "records it pending until a credential event or hard "
                    "refresh confirms it; otherwise it re-syncs: %s",
                    self.lock.entity_id,
                    credential.slot,
                    err,
                )
                # No reconciliation read here: the worker reads every write
                # back with a hard refresh of the slot, so a read here would
                # be pure duplication.
                return WriteResult.OPTIMISTIC
            if key == "credential_rejected_duplicate" or self._uc_write_refused:
                raise DuplicateCodeError(
                    code_slot=credential.slot,
                    lock_entity_id=self.lock.entity_id,
                ) from err
            raise CodeRejectedError(
                code_slot=credential.slot,
                lock_entity_id=self.lock.entity_id,
                reason=str(err),
            ) from err
        finally:
            self._uc_write_slot = None
        # Before 15.25.2 the driver cached nothing of a supervised write and
        # read nothing back after a failed one. The worker reads the slot
        # back after a write that returns -- a fresh get_credential, which
        # puts that cache right. It reads nothing back after a refusal: the
        # lock kept the slot's old code, and so did that driver's cache. A
        # slot turned off for the refusal is read again before its clear.
        if self._uc_write_refused:
            raise DuplicateCodeError(
                code_slot=credential.slot,
                lock_entity_id=self.lock.entity_id,
            )
        # Push what the driver just confirmed, as every push provider does
        # before returning CONFIRMED: the seam records nothing pending for a
        # push provider on the strength of the value being on the coordinator
        # when this returns. A driver event may follow and refine it; none is
        # guaranteed to, so this cannot wait for one.
        self._push_credential_update(credential.slot, SlotCredential.known(pin))
        return WriteResult.CONFIRMED

    @override
    async def async_delete_credential(self, ref: CredentialRef) -> bool:
        """
        Delete the credential addressed by ref.

        The clear goes through HA's ``lock_helpers.async_delete_credential``.
        """
        pin_type = await self._async_pin_type()
        try:
            with _timed(self.lock.entity_id, ref.slot, "clear"):
                await lock_helpers.async_delete_credential(
                    self.node, ref.user_id, pin_type, ref.slot
                )
        except BaseZwaveJSServerError as err:
            raise _mapped_zwave_error(
                err, f"delete credential slot {ref.slot} failed"
            ) from err
        except HomeAssistantError as err:
            # The worker reads the slot back after a failed clear, which
            # also corrects a cache an older driver left stale.
            raise LockOperationFailed(
                f"delete credential slot {ref.slot} failed: {err}"
            ) from err
        return True

    def _get_client_state(self) -> tuple[bool, str]:
        """Return whether the Z-Wave JS client is ready and a retry reason."""
        if self.lock_config_entry.state != ConfigEntryState.LOADED:
            return False, "config entry not loaded"

        runtime_data: ZwaveJSData | None = getattr(
            self.lock_config_entry, "runtime_data", None
        )
        client: Client | None = (
            getattr(runtime_data, "client", None) if runtime_data else None
        )
        if not client:
            return False, "Z-Wave JS client not ready"

        if not client.connected:
            return False, "Z-Wave JS client not connected"

        if client.driver is None:
            return False, "Z-Wave JS driver not ready"

        return True, ""

    @callback
    @override
    def setup_push_subscription(self) -> None:
        """
        Subscribe to credential change events.

        The driver emits ``credential added/modified/deleted`` node events
        from its unified ``access_control`` API for both User Code CC and
        User Credential CC locks. The handlers are self-filtering and
        pushes are idempotent.

        On nodes that advertise User Code CC, also subscribe to raw
        ``value updated`` events for the User Code CC report shim (see
        that section below): released drivers emit no unified events for
        report-driven User Code CC changes, and both listener sets are
        safe together because the handlers self-filter and pushes are
        idempotent.
        """
        if self._push_unsubs:
            return

        ready, reason = self._get_client_state()
        if not ready:
            raise LockDisconnected(reason)

        subscriptions: list[tuple[str, Callable[[dict[str, Any]], None]]] = [
            ("credential added", self._on_credential_changed),
            ("credential modified", self._on_credential_changed),
            ("credential deleted", self._on_credential_deleted),
        ]
        if self._node_advertises_user_code_cc():
            subscriptions.append(("value updated", self._on_uc_value_updated))

        try:
            for name, handler in subscriptions:
                self._register_push_unsub(self.node.on(name, handler))
        except ValueError as err:
            self._clear_push_unsubs()
            raise LockDisconnected(f"node not ready: {err}") from err

    @callback
    def _on_credential_changed(self, event: dict[str, Any]) -> None:
        """
        Handle credential added/modified events from the node.

        The event carries the value when the lock includes it (e.g. an
        out-of-band keypad change), so push the readable state rather
        than always unreadable -- otherwise the slot would be stranded
        as unreadable until the next set/clear or hard refresh.
        """
        args = event["args"]  # CredentialChangedArgs (pre-parsed by the library)
        if args.credential_type != (self._pin_type or UserCredentialType.PIN_CODE):
            return
        # Route through _confirm_slot: a credential event confirms a pending
        # optimistic write (keeping the believed value even when the lock
        # reports it masked); otherwise it is an external change taken as-is.
        self._confirm_slot(args.credential_slot, self._pin_state(args.data))

    @callback
    def _on_credential_deleted(self, event: dict[str, Any]) -> None:
        """Handle credential deleted events from the node."""
        args = event["args"]  # CredentialDeletedArgs (pre-parsed by the library)
        if args.credential_type != (self._pin_type or UserCredentialType.PIN_CODE):
            return
        self._confirm_slot(args.credential_slot, SlotCredential.empty())

    # ------------------------------------------------------------------
    # User Code CC report shim
    #
    # Bridges an upstream gap on released drivers: on locks the driver
    # dispatches to User Code CC (User Code CC-only locks, and dual-CC
    # locks whose User Credential CC advertises zero users), any change
    # that arrives as a *report* -- keypad programming, zwave-js-ui
    # edits, Home Assistant's ``zwave_js.set/clear_lock_usercode``
    # services, and the driver's own post-write verification polls --
    # updates the driver's value database without emitting a unified
    # credential event. LCM disables periodic polling for push
    # providers, so without this shim those changes would never reach
    # the coordinator and sync could not reconcile them.
    #
    # zwave-js/zwave-js#8930 (merged to the v16 branch, unreleased)
    # fixes this by making the access-control API the source of truth
    # for User Code CC. It also makes these User Code CC values
    # internal -- and the driver does not emit value events for
    # internal value IDs -- so once a driver with it ships the value
    # events stop arriving and the unified events we already subscribe
    # to take over: the shim goes dormant on its own, no LCM change
    # needed.
    #
    # A second gap, fixed in driver 15.25.2 (zwave-js/zwave-js#8927):
    # before it, supervised User Code CC writes through the unified API
    # never persisted to (success) or reconciled (failure) the driver's
    # value database. The worker's read-back after a write that returns
    # is a fresh single-slot get_credential, which repairs that cache.
    # A slot forgotten mid-write is not read back, so on such a driver
    # its cache -- and what the views show of it -- can stay at the old
    # code until a full hard refresh.
    #
    # To remove the whole section once the minimum supported driver
    # includes #8930:
    #
    # 1. Delete everything from this comment through
    #    ``_uc_slot_status``.
    # 2. Delete the ``_node_advertises_user_code_cc`` branch in
    #    ``setup_push_subscription`` (and its docstring paragraph).
    # 3. Delete the shim tests in
    #    ``tests/providers/zwave_js/test_events.py`` and
    #    ``tests/providers/zwave_js/test_provider.py`` (grep ``_uc_``)
    #    and restore ``_EXPECTED_PUSH_UNSUB_COUNT`` to 3.
    # ------------------------------------------------------------------

    def _node_advertises_user_code_cc(self) -> bool:
        """Return whether the node's endpoint 0 advertises User Code CC."""
        return any(cc.id == CommandClass.USER_CODE for cc in self.node.command_classes)

    @callback
    def _on_uc_value_updated(self, event: dict[str, Any]) -> None:
        """Handle ``value updated`` node events for User Code CC values."""
        args: dict[str, Any] = event["args"]
        if args.get("commandClass") != CommandClass.USER_CODE:
            return

        property_name = args.get("property")
        if property_name not in (
            LOCK_USERCODE_PROPERTY,
            LOCK_USERCODE_STATUS_PROPERTY,
        ):
            return

        code_slot = int(args["propertyKey"])
        # Slot 0 is not a valid user code slot.
        if code_slot == 0:
            return

        if property_name == LOCK_USERCODE_STATUS_PROPERTY:
            self._handle_uc_status_update(code_slot, args.get("newValue"))
        else:
            self._handle_uc_code_update(code_slot, args.get("newValue"))

    @callback
    def _handle_uc_status_update(self, code_slot: int, status: Any) -> None:
        """Handle a userIdStatus value update for a code slot."""
        if status != CodeSlotStatus.AVAILABLE:
            # Occupied statuses carry no code; the paired userCode update
            # delivers the value.
            return
        # Ignore AVAILABLE when Lock Code Manager expects a PIN on this
        # slot. Some locks send stale AVAILABLE events after a code was
        # set, which would cause infinite sync loops.
        if self._expects_pin(code_slot):
            _LOGGER.debug(
                "Lock %s: ignoring userIdStatus=AVAILABLE for slot %s "
                "(LCM expects PIN on this slot)",
                self.lock.entity_id,
                code_slot,
            )
            return
        self._confirm_slot(code_slot, SlotCredential.empty())

    @callback
    def _handle_uc_code_update(self, code_slot: int, new_value: Any) -> None:
        """Handle a userCode value update for a code slot."""
        # The driver persists the status before the code, so the cached
        # status is this report's. Read it first: it is a cached value
        # lookup, while whether a PIN is wanted asks the coordinator.
        status = self._uc_slot_status(code_slot)
        if status == CodeSlotStatus.AVAILABLE and not self._expects_pin(code_slot):
            # An Available slot holds nothing, whatever the code field
            # carries: a masked placeholder, zeros, or a leftover code
            # (#819). Where a PIN is wanted, Available may be stale (#863),
            # so it does not empty the slot on its own: the code field is
            # read below with the slot not in use, where an empty or
            # all-zeros code reads empty and any other code, a masked one
            # included, reads as that code.
            self._confirm_slot(code_slot, SlotCredential.empty())
            return
        # In use exactly when the status is Enabled, unknown without one:
        # ``get_usercode``'s own rule, applied to the status already read.
        slot_in_use = None if status is None else status == CodeSlotStatus.ENABLED
        if not new_value:
            # No value from a slot the status says is occupied is the lock
            # withholding the code, not a cleared slot -- the same rule the
            # read path's occupancy overlay applies. Taken as empty, it
            # would count against a write the lock in fact kept.
            resolved = (
                SlotCredential.unreadable()
                if slot_in_use is True
                else SlotCredential.empty()
            )
        else:
            value = str(new_value)
            # Asymmetric in_use checks: masked codes count as unreadable
            # even when in_use is None (some firmwares mask before
            # reporting status), but all-zeros only counts as empty when
            # in_use is explicitly False (zeros from a partially-loaded
            # cache must not be misread as cleared).
            if is_masked_code(value) and slot_in_use is not False:
                resolved = SlotCredential.unreadable()
            elif value.strip("0") == "" and slot_in_use is False:
                resolved = SlotCredential.empty()
            else:
                resolved = SlotCredential.known(value)
        # Route through _confirm_slot like the unified handlers: the
        # driver's post-write verification report doubles as the
        # confirming push for a pending optimistic write.
        self._confirm_slot(code_slot, resolved)

    def _uc_slot_status(self, code_slot: int) -> int | None:
        """Return a User Code Command Class slot's cached userIdStatus, or None."""
        try:
            return get_code_slot_value(
                self.node, code_slot, LOCK_USERCODE_STATUS_PROPERTY
            ).value
        except NotFoundError:
            return None

    @callback
    @override
    def teardown_push_subscription(self) -> None:
        """Unsubscribe from credential change events."""
        self._clear_push_unsubs()

    @callback
    def _zwave_js_event_filter(self, event_data: dict[str, Any]) -> bool:
        """Return True if the event belongs to this lock's node."""
        assert self.node.client.driver
        return (
            event_data[ATTR_HOME_ID] == self.node.client.driver.controller.home_id
            and event_data[ATTR_NODE_ID] == self.node.node_id
            and event_data[ATTR_DEVICE_ID] == self.lock.device_id
        )

    @callback
    def _handle_zwave_js_event(self, evt: Event) -> None:
        """Handle Z-Wave JS event."""
        # Only a Notification command class event carries a type; an Entry
        # Control event's data can hold the code typed at the keypad, so no
        # event data is logged.
        if evt.data.get(ATTR_TYPE) != NotificationType.ACCESS_CONTROL:
            _LOGGER.debug(
                "Lock %s ignored a %s notification of type %s",
                self.lock.entity_id,
                evt.data.get(ATTR_COMMAND_CLASS_NAME),
                evt.data.get(ATTR_TYPE),
            )
            return

        named = access_control_user(evt.data.get(ATTR_PARAMETERS))
        event = evt.data[ATTR_EVENT]

        if event == (
            AccessControlNotificationEvent.NEW_USER_CODE_NOT_ADDED_DUE_TO_DUPLICATE_CODE
        ) and answers_write_in_flight(self._uc_write_slot, named):
            self._uc_write_refused = True
            return

        if (
            to_locked := ACCESS_CONTROL_PIN_USE_TO_LOCKED.get(event)
        ) is None or named.user is None:
            log_not_a_use(
                self.lock.entity_id,
                f"{event} ({evt.data.get(ATTR_EVENT_LABEL)})",
                named,
            )
            return

        self.async_fire_code_slot_event(
            code_slot=named.user,
            to_locked=to_locked,
            credential_type=CredentialType.PIN,
        )

    @property
    @override
    def domain(self) -> str:
        """Return integration domain."""
        return ZWAVE_JS_DOMAIN

    def _clear_listeners(self) -> None:
        """Unsubscribe and clear all HA event bus listeners."""
        for listener in self._listeners:
            listener()
        self._listeners.clear()

    @override
    async def async_setup(self, config_entry: ConfigEntry) -> None:
        """
        Set up lock by provider.

        Idempotent: clears existing listeners before re-registering.
        Capability validation runs in the base ``async_setup_internal``.
        """
        self._clear_listeners()
        self._listeners.append(
            self.hass.bus.async_listen(
                ZWAVE_JS_NOTIFICATION_EVENT,
                self._handle_zwave_js_event,
                self._zwave_js_event_filter,
            )
        )

    @override
    async def async_unload(self, remove_permanently: bool) -> None:
        """Unload lock."""
        self._clear_listeners()
        await super().async_unload(remove_permanently)

    @override
    async def async_is_integration_connected(self) -> bool:
        """Return whether the Z-Wave JS client is connected."""
        ready, _reason = self._get_client_state()
        return ready

    @override
    async def async_is_device_available(self) -> bool:
        """Return whether the Z-Wave node is available for commands."""
        try:
            return self.node.status != NodeStatus.DEAD
        except Exception as err:
            _LOGGER.debug(
                "Lock %s: failed to check device availability: %s",
                self.lock.entity_id,
                err,
            )
            return False

    @override
    def describe_link_health(self) -> str | None:
        """
        Report how much of the traffic aimed at this node fails to complete.

        Reports three counters side by side rather than a single ratio,
        because each answers a different question and node-zwave-js counts
        them over different populations. ``commandsTX`` counts only commands
        that were *successfully sent*, so a lock that has drifted out of
        range increments ``commandsDroppedTX`` instead and would otherwise
        report a flawless link at the very moment it is unreachable.
        ``timeoutResponse`` counts only Get-type commands whose reply never
        arrived, so dividing it by every command sent -- Sets included --
        would understate the failure rate on a lock that is mostly written
        to. Quoting the raw numbers sidesteps both distortions.

        The wording states the window ("since Z-Wave JS started or the
        statistics were last reset") because the counters are cumulative and
        resettable: a node that was unreachable last week and is healthy now
        still reads badly, and a reader who assumed the numbers were recent
        would draw the wrong conclusion. Round-trip time is reported as an
        average for the same reason -- node-zwave-js keeps it as an
        exponential moving average, so one old outlier holds it up long
        after the link recovers.

        Descriptive only, so an unresolvable node yields no description
        rather than an error: this runs while a slot is already suspending,
        and the repair matters more than the detail.
        """
        try:
            statistics = self.node.statistics
        except Exception as err:
            _LOGGER.debug(
                "Lock %s: failed to read Z-Wave node statistics: %s",
                self.lock.entity_id,
                err,
            )
            return None
        sent = statistics.commands_tx
        unsendable = statistics.commands_dropped_tx
        if not (sent or unsendable):
            return None
        summary = (
            f"Z-Wave link, counted since Z-Wave JS started or the statistics were "
            f"last reset: {sent} commands reached this lock, {unsendable} could "
            f"not be sent at all, and {statistics.timeout_response} read requests "
            f"went unanswered"
        )
        if (round_trip := statistics.rtt) is not None:
            summary += f"; recent round trips averaged {round_trip:.0f} ms"
        return (
            f"{summary}. Commands that cannot be sent, or that go unanswered, "
            f"point to a Z-Wave range or mesh problem rather than the lock "
            f"refusing the code."
        )

    @override
    async def async_hard_refresh_codes(
        self, slots: Collection[int] | None = None
    ) -> dict[int, SlotCredential]:
        """
        Re-read from the device, then project to slots.

        Unscoped, this re-reads every user and credential: a walk of the
        whole lock, one command per slot on a User Code CC lock. Given
        ``slots`` it re-reads only those, one command each. That is what the
        worker's read-back after a write needs, and on a lock dropping half
        its responses it is the difference between a read that completes
        about half the time and one that essentially never does (issues
        #1397 and #1307). The projection is unscoped either way, so the
        answer still names every managed slot.
        """
        try:
            if slots is None:
                await self.node.access_control.get_users()
                await self.node.access_control.get_all_credentials()
            else:
                pin_type = await self._async_pin_type()
                for slot in slots:
                    await self.node.access_control.get_credential(pin_type, slot)
        except BaseZwaveJSServerError as err:
            raise _mapped_zwave_error(err, "hard refresh failed") from err
        except HomeAssistantError as err:
            raise LockOperationFailed(f"hard refresh failed: {err}") from err
        return await self.async_get_usercodes()
