"""Tests for host system inspection and GPU probing."""

from __future__ import annotations

import subprocess
from unittest.mock import patch

from app.core.system_info import collect_system_info, probe_nvidia_gpu


def test_collect_system_info_returns_valid_metrics() -> None:
    info = collect_system_info()
    assert info.os_name
    assert info.python_version
    assert info.memory.total_mb > 0
    assert info.cpu.logical_cores is not None and info.cpu.logical_cores >= 1


def test_probe_nvidia_gpu_parses_output() -> None:
    completed = subprocess.CompletedProcess(
        args=["nvidia-smi"],
        returncode=0,
        stdout="NVIDIA GeForce RTX 4060 Laptop GPU, 8188, 7500\n",
        stderr="",
    )
    with (
        patch("app.core.system_info.shutil.which", return_value="nvidia-smi"),
        patch("app.core.system_info.subprocess.run", return_value=completed),
    ):
        status = probe_nvidia_gpu()

    assert status.available is True
    assert len(status.devices) == 1
    assert status.devices[0].name == "NVIDIA GeForce RTX 4060 Laptop GPU"
    assert status.devices[0].total_vram_mb == 8188
    assert status.devices[0].free_vram_mb == 7500


def test_probe_nvidia_gpu_handles_missing_binary() -> None:
    with patch("app.core.system_info.shutil.which", return_value=None):
        status = probe_nvidia_gpu()

    assert status.available is False
    assert status.devices == []
    assert status.error is not None
