# Sourdough Deployment Assets (`deploy/`)

This directory holds container packaging and self-hosted deployment assets for Sourdough Core.

- **Authoritative Deployment & Portability Specification:** See [Deployment Profiles, Repository Boundaries & Portability](../docs/reference/deployment.md) for the single `sourdough-server` Sovereign Node artifact, local (`sourdough up`) and self-hosted VPS/BYOC embedded SQLite WAL profiles, Six Swappable Infrastructure Ports (including `RemoteTransport` outbound `E2EE` Relay), and the vendor-neutral Dedicated Box & Relay Integration Contract.
- **Migration Note:** Existing manifests in this directory reflect the prior runtime generation and are scheduled for replacement alongside the Core runtime implementation while keeping Core 100% free of cloud-vendor SDKs, commercial login/billing, and multi-tenant SaaS infrastructure.
