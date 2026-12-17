"""Inverted `SandboxProvider -> SandboxProcess` containment implementations."""

from __future__ import annotations

from sourdough.platform.sandbox.apple_container import AppleContainerSandboxProvider
from sourdough.platform.sandbox.host_os import HostOsSandboxProvider
from sourdough.platform.sandbox.in_container import ContainerSandboxProvider
from sourdough.platform.sandbox.oci import OciSandboxProvider

__all__ = (
    "AppleContainerSandboxProvider",
    "ContainerSandboxProvider",
    "HostOsSandboxProvider",
    "OciSandboxProvider",
)
