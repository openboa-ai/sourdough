# Sourdough Deployment Assets (`deploy/`)

This directory holds container packaging and self-hosted deployment assets for Sourdough Core.

- **Authoritative Deployment & Portability Specification:** See [Deployment Profiles, Repository Boundaries & Portability](../docs/reference/deployment.md) for the target single-artifact multi-role `sourdough-server` (`--role all | api | worker | coordinator`) packaging, local (`sourdough dev`) and self-hosted PostgreSQL 16+ profiles, Six Swappable Infrastructure Ports, and the vendor-neutral External Host Integration Contract.
- **Migration Note:** Existing manifests in this directory reflect the prior runtime generation and are scheduled for replacement alongside the Core runtime implementation while keeping Core 100% free of cloud-vendor SDKs and commercial host configurations.
