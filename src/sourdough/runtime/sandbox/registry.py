"""Fail-closed SandboxRuntimeRegistry admitting exclusively kernel-isolated backends."""

from __future__ import annotations

from collections.abc import Callable

from sourdough.foundation.config import SandboxConfig
from sourdough.foundation.contracts.sandbox import SandboxRuntime
from sourdough.foundation.errors import DomainRefused
from sourdough.runtime.sandbox.docker import DockerSandboxRuntime
from sourdough.runtime.sandbox.openshell import OpenShellSandboxRuntime

SandboxFactory = Callable[[SandboxConfig], SandboxRuntime]


class SandboxRuntimeRegistry:
    """Registry strictly rejecting unisolated host backends and failing closed (REQ-SBX-01)."""

    def __init__(self) -> None:
        self._factories: dict[str, SandboxFactory] = {
            "openshell": lambda cfg: OpenShellSandboxRuntime(
                workspace=cfg.openshell.workspace,
                cluster=cfg.openshell.cluster,
                landlock_compatibility=cfg.openshell.landlock_compatibility,
            ),
            "docker": lambda cfg: DockerSandboxRuntime(
                socket_proxy_url=cfg.docker.socket_proxy_url,
                network_name=cfg.docker.network_name,
            ),
        }

    def register(self, name: str, factory: SandboxFactory) -> None:
        self._factories[name] = factory

    def resolve(self, config: SandboxConfig, *, require_available: bool = True) -> SandboxRuntime:
        factory = self._factories.get(config.runtime)
        if factory is None:
            raise DomainRefused(
                f"Unknown or unsupported sandbox runtime '{config.runtime}'.",
                hint="Configure sandbox.runtime to 'openshell' or 'docker'.",
            )
        runtime = factory(config)
        if not runtime.capabilities().kernel_isolated:
            raise DomainRefused(
                f"Sandbox runtime '{runtime.runtime_name}' does not enforce kernel isolation.",
                hint=(
                    "Unisolated host execution backends are prohibited in production (REQ-SBX-01)."
                ),
            )
        if require_available:
            ok, reason = runtime.is_available()
            if not ok:
                raise DomainRefused(
                    f"Configured sandbox runtime '{runtime.runtime_name}' is unavailable: {reason}",
                    hint="Start the sandbox daemon or install the matching optional extra.",
                )
        return runtime


def create_sandbox_runtime(
    config: SandboxConfig, *, require_available: bool = True
) -> SandboxRuntime:
    """Resolve and verify the configured kernel-isolated SandboxRuntime."""
    return SandboxRuntimeRegistry().resolve(config, require_available=require_available)
