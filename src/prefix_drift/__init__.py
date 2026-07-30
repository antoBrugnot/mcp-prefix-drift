"""mcp-prefix-drift: measure prefix drift and catalog weight of remote MCP servers."""

__version__ = "0.1.0"

# The MCP revision that added `ttlMs` / `cacheScope` to list results and a
# deterministic-ordering requirement. That revision is what makes prefix drift
# measurable, so it is pinned rather than negotiated down.
SPEC_VERSION = "2026-07-28"

USER_AGENT = (
    f"mcp-prefix-drift/{__version__} "
    "(+https://github.com/mcp-prefix-drift/mcp-prefix-drift; read-only discovery only)"
)
