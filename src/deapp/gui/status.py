"""Send best-effort Windows toast notifications for DEApp status updates."""

import logging
from typing import Literal
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
NOTIFICATION_ICON = PROJECT_ROOT / "src" / "icons" / "sam-ace-logo-256.png"

logger = logging.getLogger(__name__)


def notify_status(
    message: str,
    *,
    title: str = "DEApp",
    outcome: Literal["progress", "success", "failure", "warning"] = "progress",
) -> None:
    """Show a Windows toast without letting notification errors affect a run.

    Windows notifications depend on an interactive user session. DEApp's
    workflow and its file-safety guarantees must continue to work when that
    session is unavailable or Windows rejects a toast.
    """
    try:
        from winotify import Notification, audio

        toast = Notification(
            app_id="DEApp",
            title=title,
            msg=message,
            duration="short" if outcome == "progress" else "long",
            icon=str(NOTIFICATION_ICON),
        )
        # if outcome in {"success", "failure"}:
        toast.set_audio(audio.Default, loop=False)
        toast.show()
    except Exception as error:
        logger.warning(
            "Could not show Windows status notification: outcome=%s "
            "error_type=%s.",
            outcome,
            type(error).__name__,
        )
