import socket
import sys
from urllib.parse import urlencode

from trame_server.auth import SECRET_PARAM, is_default

SECRET_PLACEHOLDER = "<secret>"


def http_scheme(options):
    """The scheme of the web server's URLs: ``https`` when it serves TLS
    (``--ssl``), else ``http``."""
    return "https" if getattr(options, "ssl", None) else "http"


def _secret_query(server):
    """The query string of the printed URLs, and a note to print after them.

    Any secret but the default is shown, unless --hide-secret: then a
    placeholder takes its place. The default secret adds nothing."""
    params = server.url_query_params
    if not params:
        return "", None
    if getattr(server.server_options, "hide_secret", False):
        query = f"?{SECRET_PARAM}={SECRET_PLACEHOLDER}"
        return query, "The secret is not shown (--hide-secret)."
    return f"?{urlencode(params)}", None


def print_informations(server):
    options = server.server_options
    query, note = _secret_query(server)
    scheme = http_scheme(options)
    local_url = f"{scheme}://{options.host}:{server.port}/{query}"
    print()
    print("App running at:")
    print(f" - Local:   {local_url}")

    try:
        try:
            host_ip = socket.gethostbyname(options.host)
        except Exception:
            host_name = socket.gethostname()
            host_ip = socket.gethostbyname(host_name)
        print(f" - Network: {scheme}://{host_ip}:{server.port}/{query}")
    except socket.gaierror:
        print(f" - Network: {scheme}://{options.host}:{server.port}/{query}")

    if note:
        print()
        print(note)

    print()
    print(
        "Note that for multi-users you need to use and configure a launcher.",
        flush=True,
    )
    sys.stdout.flush()


def print_mcp_informations(mcp):
    """Print how agents connect to ``mcp`` (a server's MCP): its URL, and the
    commands that start a Claude Code or Codex session with this server added.
    With wslink's default key, also a hint: the WebSocket lets anyone drive the
    app, whatever the MCP checks. It takes the MCP rather than the server, since
    it may run while ``server.mcp`` is being created."""
    from trame_server.mcp import claude_command, codex_command  # noqa: PLC0415

    http = mcp.http
    url, name = http.url, mcp.name
    # As the WebSocket secret: shown, unless --mcp-hide-secret
    hidden = mcp._shared.hide_secret
    secret = SECRET_PLACEHOLDER if hidden else http.secret
    print()
    print(f"MCP server available at {url}")
    print(f"  {claude_command(name, url, secret)}")
    print(f"  {codex_command(name, url, secret)}")
    if hidden:
        print("  The MCP key is not shown (--mcp-hide-secret).")
    elif http._secret_generated:
        print(
            "  (key generated for this run: set a fixed one with --mcp-auth-key\n"
            "  or --mcp-auth-key-file)"
        )
    protocol = mcp.server.protocol
    if protocol is not None and is_default(protocol.secret):
        print(
            "  Note: the app's WebSocket accepts wslink's public default key, so any\n"
            "  web page open in your browser, or anyone who can reach this port, can\n"
            "  drive the app through it. Launch with --authKey auto (or --authKeyFile)\n"
            "  to require a secret."
        )
    print(flush=True)
