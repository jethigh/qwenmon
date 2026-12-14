# 0001. Stdlib-only sysfs/procfs scraping instead of rocm-smi or third-party libraries

- **Date:** 2026-12-13
- **Status:** Accepted

## Context
The monitor runs on a fixed AMD workstation (Radeon RX 7700 XT, ROCm, KDE Neon) and must sample GPU utilization, VRAM, temperature, and fan data continuously with minimal overhead and no fragile external processes. Options were raw sysfs/procfs reads, shelling out to `rocm-smi`, or third-party Python bindings.

## Decision
The daemon reads hardware stats exclusively from sysfs (`/sys/class/drm/card*/device/`) and procfs (`/proc/stat`, `/proc/meminfo`) using the Python standard library, and ships with zero third-party runtime dependencies.

## Alternatives Considered
- **rocm-smi CLI parsing:** rejected — fragile text parsing across ROCm versions and a hard runtime dependency on ROCm tooling being installed.
- **AMDSMI / Python GPU libraries:** rejected — poorly maintained, add dependency weight for marginal gain over sysfs.

## Consequences
- **Positive:** No runtime install friction; daemon keeps working as long as the kernel exposes amdgpu nodes; fully testable with fixture files.
- **Negative / Trade-offs:** Fan percent is not exposed by amdgpu sysfs and must be derived from `fan1_input` RPM against the card's max RPM; sysfs layout is assumed standard and may need path overrides (`--gpu-path`) on unusual kernels.