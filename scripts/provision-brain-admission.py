#!/usr/bin/env python3
"""Provision the fixed Linux Brain admission anchor as an administrator."""

import argparse
import ctypes
import errno
import os
import stat
import tempfile
from pathlib import Path

DIRECTORY = Path("/var/lib/neuralengine/admission")


def sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def publish_anchor(temporary: Path, anchor: Path) -> None:
    # Linux renameat2 with RENAME_NOREPLACE moves the single link atomically.
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    if rename is None:
        raise OSError(errno.ENOSYS, "renameat2 is unavailable")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(temporary), -100, os.fsencode(anchor), 1) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), anchor)


def validate_anchor(metadata: os.stat_result, uid: int, anchor: Path) -> None:
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != uid
        or stat.S_IMODE(metadata.st_mode) != 0o600
        or metadata.st_nlink != 1
    ):
        raise ValueError(f"Unsafe existing anchor: {anchor}")


def provision(uid: int) -> Path:
    if os.geteuid() != 0:
        raise PermissionError("Run provisioning as root; no automatic elevation is performed.")
    for directory in (*reversed(DIRECTORY.parents), DIRECTORY):
        managed = directory in (DIRECTORY.parent, DIRECTORY)
        if managed:
            try:
                directory.mkdir(mode=0o755)
            except FileExistsError:
                pass
            else:
                os.chown(directory, 0, 0)
                directory.chmod(0o755)
        metadata = directory.lstat()
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or (metadata.st_uid, metadata.st_gid) != (0, 0)
            or metadata.st_mode & 0o022
            or (directory == DIRECTORY and stat.S_IMODE(metadata.st_mode) != 0o755)
        ):
            raise ValueError(f"Unsafe provisioning directory: {directory}")

        if managed:
            # Also confirm entries left by an interrupted earlier invocation.
            sync_directory(directory)
            sync_directory(directory.parent)

    anchor = DIRECTORY / f"{uid}.lock"
    try:
        metadata = anchor.lstat()
    except FileNotFoundError:
        descriptor, name = tempfile.mkstemp(prefix=f".{uid}.lock.tmp-", dir=DIRECTORY)
        temporary = Path(name)
        published = False
        try:
            os.fchown(descriptor, uid, 0)
            os.fchmod(descriptor, 0o600)
            validate_anchor(os.fstat(descriptor), uid, anchor)
            os.fsync(descriptor)
            try:
                publish_anchor(temporary, anchor)
                published = True
            except FileExistsError:
                validate_anchor(anchor.lstat(), uid, anchor)
        finally:
            os.close(descriptor)
            if not published:
                temporary.unlink(missing_ok=True)
    else:
        validate_anchor(metadata, uid, anchor)
    sync_directory(DIRECTORY)
    return anchor


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uid", required=True, type=int)
    args = parser.parse_args()
    if not 0 <= args.uid < 2**32 - 1:
        parser.error("--uid must be a valid numeric UID")
    try:
        os.umask(0o022)
        print(provision(args.uid))
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
