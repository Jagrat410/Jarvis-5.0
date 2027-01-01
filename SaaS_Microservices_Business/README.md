# JARVIS SaaS Business Pipeline

This package is isolated from the main JARVIS dependency environment. Its
optional tooling is listed in `requirements-business.txt`; install it into a
dedicated environment when needed.

The pipeline scaffolds single-purpose projects under `micro_repos`, stages
marketing drafts under `marketing_campaigns`, and writes verified builds under
`releases`. A project cannot be marked release-ready until both Ruff linting
and its pytest suite pass. Packaging excludes local environments, credentials,
and VCS metadata, then fails closed on detected inline secrets or absolute
personal paths.

GitHub and Supabase MCP presets are isolated in `developer_mcp.json`, disabled
by default, and use environment-variable placeholders. The factory exposes
`developer_mcp_manager()` for configured MCP-backed adapters; schema application
requires an adapter, and publishing can use an MCP remote-initializer callback
or the local `gh` CLI. Repository publishing, database changes, checkout
creation, email, and campaign delivery are external side effects: they must be
requested through JARVIS's `ActionGateway` HUD confirmation. No campaign is
sent by this package without an explicitly registered delivery adapter.
