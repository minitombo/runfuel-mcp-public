# RunFuel backend package

This directory contains the Garmin Connect and MyFitnessPal provider implementation used by the **single RunFuel product**. It is not a separate product or separately branded service.

- Python package: `runfuel`
- Distribution: `runfuel-mcp`
- Local MCP entry points: `runfuel-mcp` (stdio) and `runfuel-mcp-http` (Streamable HTTP)
- Provider services: Garmin Connect and MyFitnessPal
- Shared API entry point, Android app, OAuth, deployment configuration and account settings live at the repository root.

Start with the [main RunFuel README](../../README.md), [self-hosting guide](../../docs/SELF_HOSTING.md), [Garmin capability implementation](../../docs/GARMIN_CAPABILITY_IMPLEMENTATION.md), and [backend audit](../../docs/RUNFUEL_BACKEND_AUDIT_2026-12-09.md).

## Local package development

From this directory:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[test]"
python -m compileall -q src
python -m pytest -q
```

The tests use mocked provider responses. They do not establish live Garmin or MyFitnessPal acceptance. Run the repository-level suite from the repository root as described in the main README.

## Naming and configuration

All user-facing product, service, package and command names are RunFuel. New deployments should use the `RUNFUEL_*` environment variables in [`.env.example`](.env.example). Existing deployments may continue using the previous environment-variable aliases while they are migrated; do not rotate the encryption key during a rename.

The provider-vault Redis key prefix is deliberately retained internally so already encrypted Garmin and MyFitnessPal sessions, permissions, drafts and ledgers remain readable. It is a frozen persistence identifier, not a product name.
