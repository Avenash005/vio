"""Cross-platform request path syntax checks for workspace authorization."""

from __future__ import annotations

import pytest

from app.api.routes.orchestrator import _is_foreign_absolute_path


@pytest.mark.parametrize(
    ("raw_path", "host_os", "expected"),
    [
        ("C:/Windows/System32", "posix", True),
        (r"C:\Windows\System32", "posix", True),
        (r"\\server\share\workspace", "posix", True),
        ("C:workspace", "nt", True),
        ("/var/tmp/vio-workspace", "nt", True),
        ("C:/vio-workspace", "nt", False),
        (r"C:\vio-workspace", "nt", False),
        ("/srv/vio-workspace", "posix", False),
        ("relative/workspace", "posix", False),
    ],
)
def test_foreign_platform_absolute_paths_are_detected(
    raw_path: str, host_os: str, expected: bool
) -> None:
    assert _is_foreign_absolute_path(raw_path, host_os=host_os) is expected
