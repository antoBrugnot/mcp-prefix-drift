"""mcp-prefix-drift: measure prefix drift and catalog weight of remote MCP servers."""

__version__ = "0.2.0"

# The MCP revision that added `ttlMs` / `cacheScope` to list results and a
# deterministic-ordering requirement. That revision is what makes prefix drift
# measurable, so it is what every `initialize` asks for.
#
# It is what we ask for, not what we insist on: a server that negotiates down
# gets a second `initialize` on its own version (see McpConnection.open), because
# some bind the session to the version the client asked for and reject every
# later request otherwise. The version actually used is reported on every result.
SPEC_VERSION = "2026-07-28"

USER_AGENT = (
    f"mcp-prefix-drift/{__version__} "
    "(+https://github.com/mcp-prefix-drift/mcp-prefix-drift; read-only discovery only)"
)
