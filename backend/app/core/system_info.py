"""Runtime hardware, OS, and GPU inspection utilities."""

from __future__ import annotations

import asyncio
import os
import platform
import shutil
import subprocess
import sys
import time
from typing import Literal

import psutil
from pydantic import BaseModel, Field


class GpuDeviceInfo(BaseModel):
    """Information about a detected NVIDIA GPU device."""

    name: str
    total_vram_mb: int = Field(ge=0)
    free_vram_mb: int = Field(ge=0)


class GpuStatus(BaseModel):
    """GPU detection summary."""

    available: bool
    probe_method: str
    devices: list[GpuDeviceInfo] = Field(default_factory=list)
    error: str | None = None


class MemoryInfo(BaseModel):
    """System RAM metrics in megabytes."""

    total_mb: int = Field(ge=0)
    available_mb: int = Field(ge=0)
    used_percent: float = Field(ge=0.0, le=100.0)


class CpuInfo(BaseModel):
    """CPU topology and architecture information."""

    physical_cores: int | None
    logical_cores: int | None
    architecture: str
    processor: str


class SystemInfo(BaseModel):
    """Real host and runtime environment telemetry."""

    os_name: str
    os_release: str
    os_version: str
    python_version: str
    cpu: CpuInfo
    memory: MemoryInfo
    gpu: GpuStatus
    git_available: bool
    ollama_cli_available: bool
    deployment_mode: Literal["hybrid_local_cloud"] = "hybrid_local_cloud"


def probe_nvidia_gpu(timeout_seconds: float = 2.0) -> GpuStatus:
    """Query nvidia-smi for GPU name and VRAM availability without blocking."""
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi:
        return GpuStatus(
            available=False,
            probe_method="nvidia-smi",
            error="nvidia-smi executable not found on PATH",
        )

    try:
        result = subprocess.run(
            [
                nvidia_smi,
                "--query-gpu=name,memory.total,memory.free",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return GpuStatus(
            available=False,
            probe_method="nvidia-smi",
            error=f"nvidia-smi probe failed: {exc}",
        )

    if result.returncode != 0:
        err = result.stderr.strip() or f"exit code {result.returncode}"
        return GpuStatus(
            available=False,
            probe_method="nvidia-smi",
            error=err,
        )

    devices: list[GpuDeviceInfo] = []
    for raw_line in result.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = [part.strip() for part in line.split(",")]
        if len(parts) != 3:
            continue
        try:
            total_mb = int(float(parts[1]))
            free_mb = int(float(parts[2]))
        except ValueError:
            continue
        devices.append(
            GpuDeviceInfo(
                name=parts[0],
                total_vram_mb=max(total_mb, 0),
                free_vram_mb=max(free_mb, 0),
            )
        )

    if not devices:
        return GpuStatus(
            available=False,
            probe_method="nvidia-smi",
            error="No NVIDIA GPU devices reported",
        )

    return GpuStatus(
        available=True,
        probe_method="nvidia-smi",
        devices=devices,
    )


_GPU_CACHE_TTL_SECONDS = 2.0
_gpu_cache_ts: float = 0.0
_gpu_cache_val: GpuStatus | None = None


async def probe_nvidia_gpu_async(
    timeout_seconds: float = 2.0,
    *,
    use_cache: bool = True,
) -> GpuStatus:
    """Non-blocking async GPU probe with short TTL cache so routing never blocks the event loop."""
    global _gpu_cache_ts, _gpu_cache_val
    now = time.monotonic()
    if use_cache and _gpu_cache_val is not None and (now - _gpu_cache_ts) < _GPU_CACHE_TTL_SECONDS:
        return _gpu_cache_val
    status = await asyncio.to_thread(probe_nvidia_gpu, timeout_seconds)
    _gpu_cache_ts = time.monotonic()
    _gpu_cache_val = status
    return status


def collect_system_info() -> SystemInfo:
    """Gather current host OS, Python, CPU, RAM, GPU, and CLI tool availability."""
    vm = psutil.virtual_memory()
    bytes_per_mb = 1024 * 1024

    cpu_info = CpuInfo(
        physical_cores=psutil.cpu_count(logical=False),
        logical_cores=psutil.cpu_count(logical=True) or os.cpu_count(),
        architecture=platform.machine(),
        processor=platform.processor() or platform.machine(),
    )
    mem_info = MemoryInfo(
        total_mb=int(vm.total // bytes_per_mb),
        available_mb=int(vm.available // bytes_per_mb),
        used_percent=float(vm.percent),
    )

    return SystemInfo(
        os_name=platform.system(),
        os_release=platform.release(),
        os_version=platform.version(),
        python_version=sys.version.split()[0],
        cpu=cpu_info,
        memory=mem_info,
        gpu=probe_nvidia_gpu(),
        git_available=shutil.which("git") is not None,
        ollama_cli_available=shutil.which("ollama") is not None,
    )
