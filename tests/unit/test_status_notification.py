"""Tests for status-toast resource handling."""

from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from deapp.gui import status


class FakeNotification:
    """Capture toast arguments and lifecycle calls without using Windows."""

    def __init__(self, **arguments: object) -> None:
        self.arguments = arguments
        self.shown = False

    def set_audio(self, audio: object, *, loop: bool) -> None:
        """Accept the audio configuration used by the toast helper."""
        assert loop is False

    def show(self) -> None:
        """Record that the mocked toast would have been displayed."""
        self.shown = True


@pytest.mark.parametrize("icon_exists", [True, False])
def test_notification_survives_missing_bundled_icon(
    icon_exists: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Missing image data omits only the icon, not the status notification."""
    icon_path = tmp_path / "icons" / "sam-ace-logo-256.png"
    if icon_exists:
        icon_path.parent.mkdir()
        icon_path.touch()

    notifications: list[FakeNotification] = []

    def create_notification(**arguments: object) -> FakeNotification:
        notification = FakeNotification(**arguments)
        notifications.append(notification)
        return notification

    monkeypatch.setattr(status, "get_resource_path", lambda _: icon_path)
    monkeypatch.setitem(
        sys.modules,
        "winotify",
        SimpleNamespace(
            Notification=create_notification,
            audio=SimpleNamespace(Default=object()),
        ),
    )

    status.notify_status("Run started")

    assert len(notifications) == 1
    assert notifications[0].shown is True
    if icon_exists:
        assert notifications[0].arguments["icon"] == str(icon_path)
    else:
        assert "icon" not in notifications[0].arguments
