"""Pure path configuration used by pytest bootstrap and its isolation tests."""

from __future__ import annotations

from pathlib import Path


def isolated_test_environment(checkout_root: Path, runtime_root: Path) -> dict[str, str]:
    """Return deterministic runtime overrides without reading dotenv or process env."""
    checkout_root = checkout_root.resolve()
    runtime_root = runtime_root.resolve()
    return {
        "VIOLET_ENV": "development",
        "VIOLET_HOST": "127.0.0.1",
        "VIOLET_CONFIG_DIR": str(checkout_root / "config"),
        "VIOLET_WORKSPACE_DIR": str(runtime_root / "workspace"),
        "VIOLET_LOG_DIR": str(runtime_root / "logs"),
        "VIOLET_DB_PATH": str(runtime_root / "data" / "violet_orchestrator.db"),
        "VIOLET_REQUIRE_API_AUTH": "false",
    }
