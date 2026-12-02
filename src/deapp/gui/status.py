"""Send best-effort Windows toast notifications for DEApp status updates."""

import logging
from pathlib import Path
from typing import Literal

from deapp.utils.paths import get_resource_path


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

        notification_arguments: dict[str, object] = {
            "app_id": "DEApp",
            "title": title,
            "msg": message,
            "duration": "short" if outcome == "progress" else "long",
        }
        notification_icon = get_resource_path(
            Path("icons") / "sam-ace-logo-256.png"
        )
        if notification_icon.is_file():
            notification_arguments["icon"] = str(notification_icon)
        else:
            logger.warning(
                "Windows status notification icon is missing: path=%s.",
                notification_icon,
            )

        toast = Notification(**notification_arguments)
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
