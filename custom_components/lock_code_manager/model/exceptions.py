"""Exceptions for lock_code_manager."""

from homeassistant.exceptions import HomeAssistantError


class LockCodeManagerError(HomeAssistantError):
    """Base class for lock_code_manager exceptions."""


class UnclaimedLockError(LockCodeManagerError):
    """
    Raised when no provider recognizes a configured lock entity.

    Deliberately its own type rather than a message on the generic error:
    dropping a lock raises a repair that tells the user their bridge is
    unsupported and to remove the entity, and that diagnosis is only true for
    this one failure. Matching on the text instead would put it on every
    unrelated provider bug that happened to escape setup.

    Not a ``LockCodeManagerProviderError``: there is no provider here to have
    failed. That is the whole condition.
    """


class LockCodeManagerProviderError(LockCodeManagerError):
    """
    Base class for exceptions raised by lock providers.

    Subclasses cover real provider-side failures: communication problems
    (``LockDisconnected``), the lock rejecting a code (``CodeRejectedError``,
    ``DuplicateCodeError``), or the provider declining to implement an
    operation (``ProviderNotImplementedError``).

    Catching this class lets callers ask "did this error come from the
    lock provider?" without enumerating every provider error type.
    """


class LockCannotHoldPins(LockCodeManagerProviderError):
    """
    Raised when the lock's reported capabilities leave no PIN slot to write.

    Not a failed read: the lock (or its integration) answered, and the
    answer says Lock Code Manager has nowhere to put a PIN. Retrying will
    not change it, so callers that skip a lock which could not be asked
    (asleep, unreachable) must not skip this one. The message names the
    remedy, which is on the lock's side, such as a re-interview.
    """


class LockHasNoPinType(LockCannotHoldPins):
    """
    Raised when the lock lists no PIN credential type at all.

    Narrower than its parent, which also covers a PIN type with zero slots
    and a view a re-interview may change. The difference matters after
    setup fails: a lock that has no PIN type holds no codes Lock Code
    Manager could clear, while the others may, and a release has to wait
    for them.
    """


class CodeRejectedError(LockCodeManagerProviderError):
    """Raised when the lock will not accept a PIN on a slot."""

    def __init__(self, code_slot: int, lock_entity_id: str, reason: str | None = None):
        """Initialize the error."""
        self.code_slot = code_slot
        self.lock_entity_id = lock_entity_id
        self.reason = (
            reason
            or "the call to the lock succeeded but the lock appears to reject the code"
        )
        super().__init__(
            f"Lock {lock_entity_id}: cannot set code on slot {code_slot} — "
            f"{self.reason}"
        )


class DuplicateCodeError(CodeRejectedError):
    """Raised when a PIN duplicates a code in another slot on the lock."""

    def __init__(
        self,
        code_slot: int,
        lock_entity_id: str,
        conflicting_slot: int | None = None,
        conflicting_slot_managed: bool = False,
    ):
        """Initialize the error."""
        self.conflicting_slot = conflicting_slot
        self.conflicting_slot_managed = conflicting_slot_managed
        if conflicting_slot is not None:
            managed_str = "managed" if conflicting_slot_managed else "unmanaged"
            reason = f"PIN duplicates {managed_str} slot {conflicting_slot}"
        else:
            reason = "duplicate detected by lock firmware"
        super().__init__(
            code_slot,
            lock_entity_id,
            reason,
        )


class LockOperationError(LockCodeManagerProviderError):
    """
    Base for an operation on the lock that did not complete.

    Either the lock could not be reached (``LockDisconnected``) or it was
    and the operation failed there (``LockOperationFailed``); callers that
    only need to know the operation did not happen catch this.
    """


class LockDisconnected(LockOperationError):
    """Raised when lock can't be communicated with."""


class LockBusy(LockCodeManagerProviderError):
    """
    Raised when a caller's turn at the lock did not come within its wait budget.

    Nothing in the core raises it; a provider may. The adapter treats it as
    no answer, the same as ``LockDisconnected``: the worker tries again on
    its own cadence and a direct action tells the user the lock is busy.
    """


class LockOperationFailed(LockOperationError):
    """
    Raised when the lock is reachable but the operation failed.

    This covers cases like the lock not supporting a requested operation
    or the provider rejecting the command for a lock-side reason. Unlike
    ``LockDisconnected``, the lock is online — the specific operation
    just could not be completed.
    """


class LockOperationBlocked(LockOperationFailed):
    """
    Raised when the operation failed for a cause the message names to the user.

    Retried like its parent -- the cause may pass, or the lock may only have
    failed to answer -- but a slot held after its tries says this, not a
    generic reason followed by the link's counters, which would point away
    from it.
    """


class LockOperationUnsupported(LockOperationFailed):
    """
    Raised when the lock can never complete the operation as specified.

    The distinction from its parent is retryability, and that is the whole
    point of the type: ``LockOperationFailed`` is a transient lock-side
    refusal worth retrying, while this says the request itself is invalid
    for this lock and every retry will fail identically. Configuration has
    to change first — a slot number beyond the lock's capacity, a
    credential type the node rejects outright. Callers that don't
    distinguish keep the retrying behavior, since this is a subclass.
    """


class ProviderNotImplementedError(LockCodeManagerProviderError, NotImplementedError):
    """Raised when a provider method that subclasses must override is called."""

    def __init__(self, provider: object, method_name: str, guidance: str = ""):
        """
        Initialize the error.

        ``provider`` is the provider (``BaseLock``) instance; only its class
        name is used. It is typed ``object`` because this layer must not
        import ``providers``.
        """
        message = f"{provider.__class__.__name__} does not implement {method_name}()."
        if guidance:
            message = f"{message} {guidance}"
        super().__init__(message)
