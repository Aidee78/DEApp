"""Coordinate DEApp processes with a Windows operating-system file lock."""

from __future__ import annotations

import errno
import logging
import os
from pathlib import Path
from types import TracebackType
from typing import BinaryIO

from deapp.application.exceptions import InstanceAlreadyRunningError, LockError

if os.name == "nt":
    import msvcrt
else:
    # Keep package imports usable elsewhere; acquire() reports Windows is required.
    msvcrt = None


logger = logging.getLogger(__name__)

_LOCK_VIOLATION_WINERROR = 33


class ApplicationLock:
    """Hold one shared lock-file byte for the lifetime of an application run.

    All DEApp entry points that share a lock-file path contend for the same
    operating-system lock. The lock file may remain on disk; ownership comes
    from the Windows lock on byte zero, not from the file's existence. Windows
    releases the lock when the handle closes, including after process exit.
    """

    def __init__(self, lock_file: Path) -> None:
        """Create a lock manager for a path shared by cooperating processes."""
        self.lock_file = Path(lock_file).resolve()
        self._handle: BinaryIO | None = None

    def acquire(self) -> None:
        """Acquire the lock immediately or raise an actionable application error.

        Opening in append/update mode creates the file if needed. The lock is
        then requested on byte zero. Windows permits a locked region to extend
        past end-of-file, so no process needs to write a marker byte first;
        avoiding that write also removes a first-creation race between runs.
        """
        if msvcrt is None:
            raise LockError("DEApp's application lock requires Windows.")
        if self._handle is not None:
            raise LockError("This DEApp lock object already owns the lock.")

        try:
            self.lock_file.parent.mkdir(parents=True, exist_ok=True)
            handle = self.lock_file.open("a+b")
        except OSError as error:
            logger.error(
                "Could not open the DEApp application lock file: path=%s "
                "error_type=%s.",
                self.lock_file,
                type(error).__name__,
            )
            raise LockError(
                f"Could not open the DEApp application lock file: {self.lock_file}"
            ) from error

        try:
            # Every process seeks to the same byte before asking Windows to
            # arbitrate ownership. LK_NBLCK fails immediately when it is held.
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            self._close_after_failed_acquire(handle)
            if _is_lock_contention(error):
                logger.warning(
                    "Another DEApp process owns the application lock: path=%s.",
                    self.lock_file,
                )
                raise InstanceAlreadyRunningError(
                    "Another DEApp instance is already running "
                    f"(lock file: {self.lock_file})."
                ) from error

            logger.error(
                "Could not acquire the DEApp application lock: path=%s "
                "error_type=%s.",
                self.lock_file,
                type(error).__name__,
            )
            raise LockError(
                f"Could not acquire the DEApp application lock: {self.lock_file}"
            ) from error

        self._handle = handle
        logger.info("DEApp application lock acquired: path=%s.", self.lock_file)

    def release(self) -> None:
        """Unlock byte zero and close the owned file handle safely."""
        handle = self._handle
        if handle is None:
            return

        # Clear ownership first so a repeated cleanup call remains harmless.
        self._handle = None
        release_error: OSError | None = None

        try:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError as error:
            release_error = error
        finally:
            try:
                handle.close()
            except OSError as error:
                logger.error(
                    "Could not close the DEApp application lock handle: "
                    "path=%s error_type=%s.",
                    self.lock_file,
                    type(error).__name__,
                )
                if release_error is None:
                    release_error = error

        if release_error is not None:
            logger.error(
                "Could not cleanly release the DEApp application lock: "
                "path=%s error_type=%s.",
                self.lock_file,
                type(release_error).__name__,
            )
            raise LockError(
                f"Could not cleanly release the DEApp application lock: "
                f"{self.lock_file}"
            ) from release_error

        logger.info("DEApp application lock released: path=%s.", self.lock_file)

    def __enter__(self) -> ApplicationLock:
        """Acquire the lock when entering a ``with`` block."""
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool:
        """Release the lock and preserve any exception from the protected run."""
        try:
            self.release()
        except LockError as release_error:
            if exc_value is None:
                raise

            # Do not replace the original processing error with a cleanup error.
            logger.error(
                "Application lock cleanup failed while another error was "
                "propagating: error_type=%s.",
                type(release_error).__name__,
            )
            exc_value.add_note(str(release_error))

        return False

    def _close_after_failed_acquire(self, handle: BinaryIO) -> None:
        """Close a handle when acquisition did not succeed."""
        try:
            handle.close()
        except OSError as error:
            logger.error(
                "Could not close the DEApp lock handle after acquisition "
                "failed: path=%s error_type=%s.",
                self.lock_file,
                type(error).__name__,
            )


def _is_lock_contention(error: OSError) -> bool:
    """Recognize Windows errors that mean the requested byte is already held."""
    return error.errno in {
        errno.EACCES,
        getattr(errno, "EDEADLK", -1),
    } or getattr(error, "winerror", None) == _LOCK_VIOLATION_WINERROR
