"""Brain-scoped writer admission backed by one POSIX advisory lock.

The primitive reserves a critical section for supported Brain mutation work.
It deliberately provides admission only: it does not inspect, create, migrate,
repair, or retry Brain records, metadata, trust bindings, or recovery evidence.
Choosing what to write inside the section remains the caller's responsibility.

Production and legacy anchors
-----------------------------
Supported Brain writes use ``local_brain_write_scope``, which supplies the
administratively provisioned single-host per-effective-UID anchor under
``/var/lib/neuralengine/admission/``. The production adapter validates that
path and fails closed if it is missing or unsafe. This module does not create
the production anchor.

The following auto-creation behavior applies to the legacy primitive when
called without an explicit anchor. Its anchor is ``<resolved state home>/.brain-write.lock``.
The resolved state home is the selected Neural home (``NeuralPaths.HOME``).
The operating-system user home is allowed only as an explicit Neural home
override. The state home must already exist. Admission does not create it and does not
require ``brain/``, Brain metadata, or a trust binding, so it can wrap write paths
that run before
or independently of the Brain Trust lifecycle. The anchor file is created once
with mode ``0600`` and is never unlinked or replaced by this module. First
creation is published atomically: the file is created under a temporary name
in the same directory, fixed to ``0600`` with ``fchmod`` while still private
to that name, and only then linked to the anchor path. The anchor path
therefore never appears with umask-stripped permissions, and concurrent
first-openers that lose the publish race open the already-validated anchor
instead of racing the creator. This module does not change the process-wide
umask, retry a pre-existing unsafe anchor, or repair its permissions; a
pre-existing anchor that fails validation is still rejected. The atomic
publish guarantee covers creators running this code: a mixed-version or
external first creation can still expose a umask-stripped anchor to a
concurrent opener, so operators must pre-create the anchor with mode
``0600`` (or let one corrected process create it) before concurrent first
use. Publication requires a state-home filesystem that supports hard
links; a filesystem that rejects ``link(2)`` is outside the supported
contract, because falling back to a direct ``O_CREAT`` would reintroduce
the permission window. An existing anchor is opened and validated first;
atomic publication runs only when that open reports the anchor absent.
Other open failures are rejected instead of being treated as a missing
anchor. The temporary descriptor remains owned by the creating function
until publication, temporary-name cleanup, and the directory fsync have
all succeeded; only then is it transferred to the caller. If temporary
cleanup fails unexpectedly on the successful path, the descriptor is
closed and the failure propagates without unlinking the published anchor,
so the temporary hard link may remain as an orphan. Abrupt process
termination between creating the temporary name, linking it, and unlinking
it can likewise leave an orphan
``.brain-write.lock.tmp-<pid>-<random>`` file. This module deliberately
does not sweep orphans automatically. Unlinking a stale temporary name
after publication does not affect the anchor directory entry. A stale
anchor is harmless: the advisory lock is tied to the open file description,
not to file age or content.

Safety checks
-------------
Opening uses ``O_NOFOLLOW``, and the descriptor is validated before and after
lock acquisition. A symlink anchor, an unexpected file type, a different owner,
group/other permissions, or an anchor that no longer matches its filesystem
path is rejected. Path aliases that resolve to the same directory anchor the
same lock file.

Timeout
-------
The acquisition timeout bounds lock-contention waiting only. The deadline
is set when polling begins; the initial ``flock`` attempt always runs, even
for a zero timeout, but no later attempt starts at or after the deadline.
The timeout does not bound total filesystem operation latency: anchor
opening, validation and fsync, scheduler delay, and the duration of an
attempt that already started before the deadline can all take time outside
that contention window.

Ownership and lifetime
----------------------
A lease is owned by exactly one process and one thread. Acquisition, nested
joins, verification, and release must run on the constructing thread of the
owning process. Nested admission is an explicit join: it needs the owner-held
lease object and never acquires ``flock`` again. A nested context must be
released before its owner and is validated for owner activity, mode, anchor
identity, and lifetime. An exclusive owner may grant shared and exclusive
joins; a shared owner may grant shared joins only. There is no
shared-to-exclusive upgrade. No module-level token grants admission: possession
of the explicitly created lease is the capability. ``is_active`` is an
ownership-aware, process- and thread-local view: it is true only when the
context has been entered and not released, the caller is in the owning
process and on the owning thread, and, for a join, the owner context is
itself active in that sense. A foreign thread or an inherited
(forked-child) copy therefore reads inactive even though the underlying
lease may still be held elsewhere. ``is_active`` performs no anchor
revalidation and is not a substitute for ``verify_anchor()`` or for full
admission verification.

``fork`` semantics
------------------
Forking while admission is held is unsupported: callers must not fork, for
example with ``os.fork`` or a fork-based multiprocessing start method,
between entering admission and completing its release. ``flock`` belongs to
the open file description, which ``fork`` copies. An inherited descriptor
therefore keeps the parent's lock alive in the child, and ``LOCK_UN`` in
the child would also release the parent's lock. This module detects the
foreign process and refuses to join, verify, or unlock there; a release
attempt in the inherited process only closes the descriptor copy and never
unlocks. Process-death lock release is guaranteed only once every
descriptor referring to the open file description has been closed: the
parent's descriptor plus any copy inherited by a child. Process-death
release guarantees therefore require the absence of inherited descriptor
copies. A child that never touches the lease keeps its inherited descriptor
open until it exits, so it can block contenders for as long as it lives.
The descriptor is ``O_CLOEXEC`` and is not inherited across ``exec``. This
module deliberately registers no descriptor registry and no at-fork
callback. These are advisory locks: kernels and filesystems that do not
honor ``flock`` provide no admission guarantee, and neither does one host's
lock for another host.

Release
-------
Context managers release the lock and descriptor on normal exit and on
exceptions. The module performs no automatic recovery and no mutation retry.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import math
import os
import secrets
import stat
import threading
import time
from pathlib import Path
from types import TracebackType
from typing import Literal, Self

from neural_engine.core.paths import NeuralPaths
from neural_engine.infrastructure.durability import fsync_directory

AdmissionMode = Literal["exclusive", "shared"]

ANCHOR_FILENAME = ".brain-write.lock"
ANCHOR_MODE = 0o600
DEFAULT_ACQUISITION_TIMEOUT = 10.0

_POLL_INITIAL_SECONDS = 0.005
_POLL_MAXIMUM_SECONDS = 0.05
_UNSAFE_MODE_BITS = 0o077
_REQUIRED_OWNER_BITS = 0o600
_LOCK_CONTENTION_ERRNOS = frozenset({errno.EACCES, errno.EAGAIN})
_ANCHOR_PUBLISH_ATTEMPTS = 16


class BrainAdmissionError(Exception):
    """A Brain write admission failure."""


class BrainAdmissionBusy(BrainAdmissionError):
    """Admission was not granted before the bounded deadline."""

    def __init__(self, anchor_path: Path, timeout: float) -> None:
        self.anchor_path = anchor_path
        self.timeout = timeout
        super().__init__(f"Brain write admission was busy for {timeout:g}s at {anchor_path}.")


class BrainAdmissionAnchorError(BrainAdmissionError):
    """The anchor is missing, unsafe, replaced, or of an unexpected type."""


class BrainAdmissionContextError(BrainAdmissionError):
    """An admission context is expired, foreign, incompatible, or misused."""


class BrainAdmissionModeError(BrainAdmissionContextError):
    """An admission mode is invalid or would upgrade shared admission."""


class BrainWriteAdmission:
    """One explicitly held Brain write admission context.

    The object is a context manager. With ``parent`` it is an authorized
    nested join rather than an independent acquisition.
    """

    def __init__(
        self,
        state_home: NeuralPaths | Path,
        *,
        mode: AdmissionMode,
        timeout: float = DEFAULT_ACQUISITION_TIMEOUT,
        parent: BrainWriteAdmission | None = None,
        _anchor_path: Path | None = None,
    ) -> None:
        if mode not in ("exclusive", "shared"):
            raise BrainAdmissionModeError(f"Unsupported admission mode: {mode!r}.")
        self._timeout = _validated_timeout(timeout)
        self._mode = mode
        self._state_home = _resolve_state_home(state_home)
        self._selection = state_home
        self._anchor_path = _anchor_path or self._state_home / ANCHOR_FILENAME
        self._parent = _validated_parent(parent)
        self._owner_pid = os.getpid()
        self._owner_thread = threading.current_thread()
        self._descriptor = -1
        self._token: object | None = None
        self._joins: dict[object, AdmissionMode] = {}
        self._active = False
        self._closed = False
        if self._parent is not None:
            if self._parent._parent is not None:
                raise BrainAdmissionContextError(
                    "Only an owner-held admission context can authorize joins."
                )
            if mode == "exclusive" and self._parent.mode == "shared":
                raise BrainAdmissionModeError(
                    "A shared admission context cannot be joined as exclusive."
                )
            if (
                self._parent.anchor_path != self._anchor_path
                or self._parent.state_home != self._state_home
            ):
                raise BrainAdmissionContextError(
                    "A nested admission must target its owner's exact anchor."
                )

    @property
    def state_home(self) -> Path:
        return self._state_home

    @property
    def anchor_path(self) -> Path:
        return self._anchor_path

    @property
    def mode(self) -> AdmissionMode:
        return self._mode

    @property
    def owner_pid(self) -> int:
        return self._owner_pid

    @property
    def is_active(self) -> bool:
        """Whether this context is active for the calling process and thread.

        True only after entry and before release, when the caller is in the
        owning process on the owning thread, and (for a join) the owner
        context is itself active. This is a local ownership view only: it
        does not revalidate the anchor and is not a substitute for
        ``verify_anchor()`` or full admission verification.
        """
        if not self._active:
            return False
        if os.getpid() != self._owner_pid:
            return False
        if threading.current_thread() is not self._owner_thread:
            return False
        return self._parent is None or self._parent.is_active

    def __enter__(self) -> Self:
        if self._closed:
            raise BrainAdmissionContextError("Admission context is already closed.")
        if self._active:
            raise BrainAdmissionContextError("Admission context is already active.")
        if os.getpid() != self._owner_pid:
            raise BrainAdmissionContextError(
                "Admission context belongs to another process; inherited "
                "descriptors cannot be used."
            )
        self._require_owner_thread("acquire admission")
        if self._parent is None:
            self._descriptor = _acquire_anchor(self._anchor_path, self._mode, self._timeout)
        else:
            self._token = self._parent._authorize_join(self._mode, self._anchor_path)
        self._active = True
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if os.getpid() != self._owner_pid:
            self._abandon_in_inherited_process()
            return
        self._require_owner_thread("release admission")
        if not self._active:
            raise BrainAdmissionContextError("Admission context is not active.")
        live_joins = bool(self._joins)
        self._joins.clear()
        released = True
        try:
            if self._parent is None:
                self._release_anchor()
            else:
                released = self._parent._release_join(self._token)
        finally:
            self._active = False
            self._closed = True
            self._token = None
        if not released and exc_type is None:
            raise BrainAdmissionContextError(
                "Joined admission expired with its owner-held context."
            )
        if live_joins and exc_type is None:
            raise BrainAdmissionContextError(
                "Admission was released while joined contexts were still active."
            )

    def verify_anchor(self) -> None:
        """Revalidate ownership, mode, and path identity of the held anchor."""

        if self._parent is not None:
            if not self._active:
                raise BrainAdmissionContextError(
                    "Cannot verify the admission anchor: the joined context is not active."
                )
            self._parent.verify_anchor()
            return
        self._require_owned_context("verify the admission anchor")
        _assert_anchor_identity(self._descriptor, self._anchor_path)

    def nested(self, mode: AdmissionMode) -> BrainWriteAdmission:
        """Create a join owned by this active lease without reacquiring flock."""

        if self._parent is not None:
            raise BrainAdmissionContextError(
                "Only an owner-held admission context can authorize joins."
            )
        self.verify_anchor()
        return BrainWriteAdmission(
            self._selection,
            mode=mode,
            timeout=self._timeout,
            parent=self,
            _anchor_path=self._anchor_path,
        )

    def _authorize_join(self, mode: AdmissionMode, anchor_path: Path) -> object:
        if self._parent is not None:
            raise BrainAdmissionContextError(
                "Only an owner-held admission context can authorize joins."
            )
        self._require_owned_context("authorize a joined admission")
        _assert_anchor_identity(self._descriptor, self._anchor_path)
        if anchor_path != self._anchor_path:
            raise BrainAdmissionContextError("Joined admission targets a different Brain anchor.")
        if mode == "exclusive" and self._mode == "shared":
            raise BrainAdmissionModeError(
                "A shared admission context cannot be joined as exclusive."
            )
        token = object()
        self._joins[token] = mode
        return token

    def _release_join(self, token: object | None) -> bool:
        if token is None or not self._active or token not in self._joins:
            return False
        del self._joins[token]
        return True

    def _release_anchor(self) -> None:
        descriptor = self._descriptor
        self._descriptor = -1
        if descriptor < 0:
            return
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)

    def _abandon_in_inherited_process(self) -> None:
        # Never unlock here: the descriptor shares the parent's open file
        # description, so LOCK_UN would release the parent's admission too.
        descriptor = self._descriptor
        self._descriptor = -1
        self._active = False
        self._closed = True
        self._token = None
        self._joins.clear()
        if descriptor >= 0:
            with contextlib.suppress(OSError):
                os.close(descriptor)

    def _require_owned_context(self, operation: str) -> None:
        if os.getpid() != self._owner_pid:
            raise BrainAdmissionContextError(
                f"Cannot {operation}: the admission context belongs to "
                f"process {self._owner_pid}, not {os.getpid()}."
            )
        self._require_owner_thread(operation)
        if self._closed or not self._active:
            raise BrainAdmissionContextError(
                f"Cannot {operation}: the admission context is not active."
            )

    def _require_owner_thread(self, operation: str) -> None:
        if threading.current_thread() is not self._owner_thread:
            raise BrainAdmissionContextError(
                f"Cannot {operation}: the admission context is owned by another thread."
            )


def _validated_timeout(timeout: float) -> float:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise TypeError("Admission timeout must be a number of seconds.")
    seconds = float(timeout)
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("Admission timeout must be finite and non-negative.")
    return seconds


def _validated_parent(
    parent: BrainWriteAdmission | None,
) -> BrainWriteAdmission | None:
    if parent is None:
        return None
    if type(parent) is not BrainWriteAdmission:
        raise BrainAdmissionContextError(
            "Nested admission requires an explicit owner-held context."
        )
    return parent


def _resolve_state_home(state_home: NeuralPaths | Path) -> Path:
    home = state_home.HOME if isinstance(state_home, NeuralPaths) else state_home
    if not home.is_absolute():
        raise BrainAdmissionAnchorError("Brain write admission requires an absolute state home.")
    try:
        resolved = Path(os.path.realpath(home, strict=True))
    except OSError as error:
        raise BrainAdmissionAnchorError(
            f"Brain write admission requires an existing state home: {home}."
        ) from error
    if not resolved.is_dir():
        raise BrainAdmissionAnchorError(f"Brain state home is not a directory: {resolved}.")
    try:
        user_home = Path(os.path.realpath(Path.home(), strict=True))
    except OSError:
        user_home = Path.home()
    if resolved == user_home and not (
        isinstance(state_home, NeuralPaths) and state_home.is_override
    ):
        raise BrainAdmissionAnchorError("The operating-system user home is not a Brain state home.")
    return resolved


def _open_anchor(path: Path) -> int:
    flags = os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError as error:
        if path.name != ANCHOR_FILENAME:
            raise _anchor_open_error(path, error) from error
        created_descriptor = _create_anchor_atomically(path, flags)
        if created_descriptor is not None:
            return created_descriptor
        try:
            descriptor = os.open(path, flags)
        except OSError as error:
            raise _anchor_open_error(path, error) from error
    except OSError as error:
        raise _anchor_open_error(path, error) from error
    try:
        _assert_anchor_identity(descriptor, path)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _create_anchor_atomically(path: Path, flags: int) -> int | None:
    """Publish a new anchor at ``path``; return None if it already exists.

    The anchor is built under a temporary name in the same directory and
    fixed to ``0600`` before it is linked into place, so the anchor path
    never exists with umask-stripped permissions. A pre-existing anchor
    (including one that wins a concurrent first-open race) is left untouched
    for the existing-anchor path to validate; it is never repaired.

    The descriptor stays owned by this function until publication,
    temporary-name cleanup, and the directory fsync have all succeeded;
    only then is it transferred to the caller. Every failure path closes
    the owned descriptor exactly once and never unlinks or replaces a
    published anchor as recovery. An unexpected temporary-unlink failure
    on an otherwise successful path therefore propagates after the
    descriptor is closed and may leave the temporary hard link orphaned.
    Abrupt process termination can likewise leave an orphan temporary
    file; this function deliberately introduces no automatic sweep.
    """
    for _attempt in range(_ANCHOR_PUBLISH_ATTEMPTS):
        temporary_path = path.parent / f".{path.name}.tmp-{os.getpid()}-{secrets.token_hex(8)}"
        race_lost = False
        temporary_cleanup_attempted = False
        try:
            descriptor = os.open(temporary_path, flags | os.O_CREAT | os.O_EXCL, ANCHOR_MODE)
        except FileExistsError:
            continue
        except OSError as error:
            raise _anchor_open_error(path, error) from error
        try:
            os.fchmod(descriptor, ANCHOR_MODE)
            os.fsync(descriptor)
            try:
                os.link(temporary_path, path)
            except FileExistsError:
                race_lost = True
            except OSError as error:
                raise _anchor_open_error(path, error) from error
            if not race_lost:
                _assert_anchor_identity(descriptor, path)
            temporary_cleanup_attempted = True
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary_path)
            if race_lost:
                descriptor_to_close = descriptor
                descriptor = -1
                os.close(descriptor_to_close)
                return None
            fsync_directory(path.parent)
        except BaseException as operation_error:
            if not temporary_cleanup_attempted:
                try:
                    os.unlink(temporary_path)
                except FileNotFoundError:
                    pass
                except BaseException as cleanup_error:
                    operation_error.add_note(f"Temporary anchor cleanup failed: {cleanup_error!r}")
            if descriptor >= 0:
                descriptor_to_close = descriptor
                descriptor = -1
                try:
                    os.close(descriptor_to_close)
                except BaseException as close_error:
                    operation_error.add_note(
                        f"Temporary anchor descriptor close failed: {close_error!r}"
                    )
            raise
        return descriptor
    raise BrainAdmissionAnchorError(
        f"Brain write admission anchor {path} cannot be created safely."
    )


def _anchor_open_error(path: Path, error: OSError) -> BrainAdmissionAnchorError:
    if error.errno == errno.ELOOP:
        detail = "is a symbolic link"
    elif error.errno == errno.EISDIR:
        detail = "is not a regular file"
    elif error.errno in (errno.EACCES, errno.EPERM):
        detail = "is not accessible with safe ownership and permissions"
    elif error.errno == errno.ENOENT:
        detail = "disappeared from its state home"
    else:
        detail = f"cannot be opened ({error.strerror or error})"
    return BrainAdmissionAnchorError(f"Brain write admission anchor {path} {detail}.")


def _acquire_anchor(path: Path, mode: AdmissionMode, timeout: float) -> int:
    descriptor = _open_anchor(path)
    try:
        _acquire_lock(descriptor, mode, timeout, path)
        _assert_anchor_identity(descriptor, path)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _acquire_lock(descriptor: int, mode: AdmissionMode, timeout: float, path: Path) -> None:
    """Poll for the lock without starting an attempt at or after the deadline.

    The timeout bounds contention waiting between attempts: the initial
    attempt always runs (even with a zero timeout), but no later attempt is
    started once ``time.monotonic()`` reaches the deadline. It does not bound
    total filesystem operation latency, such as anchor opening or validation,
    or the duration of an attempt that started before the deadline.
    """
    operation = fcntl.LOCK_EX if mode == "exclusive" else fcntl.LOCK_SH
    deadline = time.monotonic() + timeout
    delay = _POLL_INITIAL_SECONDS
    attempts = 0
    while True:
        if attempts and time.monotonic() >= deadline:
            raise BrainAdmissionBusy(path, timeout)
        attempts += 1
        try:
            fcntl.flock(descriptor, operation | fcntl.LOCK_NB)
            return
        except OSError as error:
            if error.errno not in _LOCK_CONTENTION_ERRNOS:
                raise
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise BrainAdmissionBusy(path, timeout)
        time.sleep(min(delay, remaining))
        delay = min(delay * 2, _POLL_MAXIMUM_SECONDS)


def _assert_anchor_identity(descriptor: int, path: Path) -> None:
    try:
        descriptor_stat = os.fstat(descriptor)
    except OSError as error:
        raise BrainAdmissionAnchorError(
            f"Brain write admission anchor {path} is no longer open."
        ) from error
    _validate_anchor_stat(descriptor_stat, path)
    try:
        path_stat = os.stat(path, follow_symlinks=False)
    except OSError as error:
        raise BrainAdmissionAnchorError(
            f"Brain write admission anchor {path} is no longer available."
        ) from error
    if not stat.S_ISREG(path_stat.st_mode):
        raise BrainAdmissionAnchorError(
            f"Brain write admission anchor {path} is no longer a regular file."
        )
    if (path_stat.st_dev, path_stat.st_ino) != (
        descriptor_stat.st_dev,
        descriptor_stat.st_ino,
    ):
        raise BrainAdmissionAnchorError(f"Brain write admission anchor {path} was replaced.")


def _validate_anchor_stat(descriptor_stat: os.stat_result, path: Path) -> None:
    if not stat.S_ISREG(descriptor_stat.st_mode):
        raise BrainAdmissionAnchorError(
            f"Brain write admission anchor {path} is not a regular file."
        )
    if descriptor_stat.st_uid != os.geteuid():
        raise BrainAdmissionAnchorError(
            f"Brain write admission anchor {path} is not owned by the current user."
        )
    mode = stat.S_IMODE(descriptor_stat.st_mode)
    if mode & _UNSAFE_MODE_BITS:
        raise BrainAdmissionAnchorError(
            f"Brain write admission anchor {path} has unsafe permissions "
            f"{mode:04o}; group and other access must be absent."
        )
    if mode & _REQUIRED_OWNER_BITS != _REQUIRED_OWNER_BITS:
        raise BrainAdmissionAnchorError(
            f"Brain write admission anchor {path} has unsafe permissions "
            f"{mode:04o}; owner read and write access is required."
        )
