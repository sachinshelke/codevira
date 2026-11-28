# Security Policy

## Supported Versions

As this project is in early release, security fixes are applied to the latest version only.

| Version | Supported |
|---|---|
| latest (main) | ✅ |
| older commits | ❌ |

## Reporting a Vulnerability

**Please do not report security vulnerabilities through public GitHub issues.**

If you discover a security vulnerability, please report it responsibly by emailing:

**sachin@prayog.io**

Include as much detail as possible:
- Description of the vulnerability
- Steps to reproduce
- Potential impact
- Suggested fix (if any)

You will receive a response within 48 hours. We will work with you to understand and address the issue before any public disclosure.

## Scope

Security concerns relevant to this project include:

- **Arbitrary code execution** via MCP tool inputs
- **Path traversal** in file-reading tools (`get_node`, `query_graph`, `get_impact`)
- **Credential exposure** via session logs, decisions, tags or graph nodes (text is scrubbed for common secret shapes before it is stored, which is best effort, not a guarantee)
- **Malicious graph database entries** that cause unintended behavior when loaded
- **The shared daemon** (`codevira daemon`, opt-in; see below)

## Network exposure

Codevira is local-first. Reading the code (`mcp_server/egress.py`, enforced by `tests/test_egress_boundary.py`):

- **Outbound:** the only module allowed to open outbound connections is `egress.py`, with a host allowlist of `pypi.org` for the optional update check. No decision text, file paths or code are sent. `CODEVIRA_NO_NETWORK=1` disables all outbound calls; `CODEVIRA_NO_UPDATE_CHECK=1` disables the update notice.
- **Default (stdio):** the MCP server talks to your AI tool over stdio and listens on no port.
- **Shared daemon (opt-in, 4.3.0):** `codevira daemon` listens on `127.0.0.1` only (it never binds another address). Every request must pass three checks in `mcp_server/daemon.py`: the `Host` header must be `127.0.0.1`, `localhost` or `[::1]` with the daemon's own port, and any `Origin` must be a localhost origin (otherwise 403, which blocks DNS-rebinding and browser cross-site requests); and it must carry `Authorization: Bearer <token>` (otherwise 401), compared in constant time. The token lives in `~/.codevira/daemon/token` with mode 0600; `codevira daemon rotate-token` replaces it and a running daemon picks it up without a restart. `codevira setup --daemon` writes the token only into user-level tool config files (mode 0600), never into files inside a project. The daemon's own connections to itself (`codevira connect`, health checks) are pinned to `127.0.0.1`. Its project comes from the `X-Codevira-Project` header on each request; a request that names none is refused. Anyone who can read your token file, or run code as your user, can use the daemon: it is a local trust boundary, not protection against another process of the same user.
- **`codevira serve` (HTTP/HTTPS preview):** binds `127.0.0.1` by default. `--host 0.0.0.0` exposes it to your network; for non-loopback binds it requires a Bearer token (`/` health check exempt). Do not expose it to untrusted networks.

## Out of Scope

- Vulnerabilities in third-party dependencies (report those to the dependency maintainer)
- Issues in the user's own project files processed by the indexer
