"""``server.mcp``: creation, options, first-class tools, resources and
prompts, and the launch options in ``Server.cli``."""

import itertools
import logging
from typing import Annotated

import aiohttp
import pytest
from trame.app import get_server

from trame_server.mcp import MCP, MCPDisabledError
from trame_server.mcp.core import may_serve_http_at_start
from trame_server.mcp.objects import OBJECT_TOOLS

LAUNCH_VARIABLES = ("TRAME_ARGS",)

_counter = itertools.count()


def new_server():
    return get_server(f"test_mcp_core_{next(_counter)}")


@pytest.fixture(autouse=True)
def _no_launch_options(monkeypatch):
    for name in LAUNCH_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    # Launched with agent access on, which the tests may switch once running
    monkeypatch.setenv("TRAME_ARGS", "--mcp --mcp-mutable activate")


@pytest.fixture
def server():
    return new_server()


@pytest.fixture
def mcp(server):
    mcp = server.mcp
    mcp.enabled = True
    return mcp


async def start(server, **kwargs):
    server.start(
        exec_mode="task",
        port=0,
        open_browser=False,
        show_connection_info=False,
        disable_logging=True,
        **kwargs,
    )
    await server.ready


# -----------------------------------------------------------------------------
# Creation
# -----------------------------------------------------------------------------


def test_created_on_first_access_one_per_root_server(server):
    assert server._mcp is None
    mcp = server.mcp
    assert isinstance(mcp, MCP)
    assert server.mcp is mcp
    assert mcp.server is server
    assert mcp.protocol is mcp.protocol

    # A child server's is built on its root's, with its own translator
    child = server.create_child_server(prefix="child_")
    assert isinstance(child.mcp, MCP)
    assert child.mcp is child.mcp
    assert child.mcp is not mcp
    assert child.mcp.server is server
    assert child.mcp.protocol is mcp.protocol


def test_a_child_server_creates_its_root_s():
    root = new_server()
    child = root.create_child_server(prefix="child_")
    mcp = child.mcp
    assert root._mcp is not None
    assert mcp.server is root
    assert mcp.name == root.name

    # Options set through it are the root's
    mcp.max_response_tokens = 5000
    assert root.mcp.max_response_tokens == 5000


def test_a_child_server_s_shares_everything_but_its_translator(monkeypatch):
    """As its state and controller do."""
    monkeypatch.setenv("TRAME_ARGS", "")  # every option the application's
    root = new_server()
    child = root.create_child_server(prefix="child_")
    grandchild = child.create_child_server(prefix="grandchild_")
    mcps = (root.mcp, child.mcp, grandchild.mcp)
    # A plain value can't be shared by reference: it belongs in _MCPShared
    plain = (bool, int, float, str, tuple, type(None))

    for mcp in mcps[1:]:
        assert vars(mcp).keys() == vars(root.mcp).keys()
        for key, value in vars(root.mcp).items():
            if key == "_translator":
                assert vars(mcp)[key] is not value
                continue
            assert vars(mcp)[key] is value, key
            assert not isinstance(value, plain), key

    # Every option, set through any server's MCP, is set for all of them
    values = {
        "name": "renamed",
        "enabled": True,
        "transports": (),
        "concurrent_calls": True,
        "structured_content": True,
        "max_response_tokens": 5000,
        "instructions": "Be brief.",
        "mutable": ("activate", "transport"),
    }
    options = {n for n, a in vars(MCP).items() if isinstance(a, property) and a.fset}
    assert options == values.keys(), "a new option: keep it in _MCPShared, add it here"
    for name, value in values.items():
        setattr(grandchild.mcp, name, value)
        for mcp in mcps:
            assert getattr(mcp, name) == value, name


def test_exposing_state_creates_it(server):
    child = server.create_child_server(prefix="child_")
    child.state.size = 3
    assert server._mcp is None
    child.state.mcp_expose("size", type=int)
    assert server._mcp is not None
    assert server.mcp._exposes_anything()
    child.state.mcp_unexpose("size")
    assert not server.mcp._exposes_anything()


def test_the_context_is_never_exposed(server):
    with pytest.raises(RuntimeError, match="server-only"):
        server.context.mcp_expose("secret")
    assert server._mcp is None


def test_off_by_default(monkeypatch):
    monkeypatch.setenv("TRAME_ARGS", "")
    server = new_server()
    mcp = server.mcp

    @mcp.tool
    def ping() -> str:
        """Ping."""
        return "pong"

    server.state.x = 1
    server.state.mcp_expose("x")
    assert mcp.enabled is False
    assert (mcp.locked, mcp.mutable) == ((), ())
    # nothing is mutable: once the server runs, access can't be turned on
    mcp._start()
    assert mcp.locked == (
        "activate",
        "transport",
        "permission-allow",
        "permission-deny",
    )
    mcp.enabled = True
    assert mcp.enabled is False
    assert issubclass(MCPDisabledError, PermissionError)


def test_the_application_turns_it_on_before_start(monkeypatch):
    monkeypatch.setenv("TRAME_ARGS", "")
    mcp = new_server().mcp
    mcp.enabled = True  # its own value: it holds once the server runs
    mcp._start()
    mcp.enabled = False
    assert mcp.enabled is True


def test_what_may_change_goes_through_the_layers(monkeypatch):
    monkeypatch.setenv("TRAME_ARGS", "")
    server = new_server()
    server.cli.set_defaults(mcp_mutable="activate,transport")
    mcp = server.mcp
    mcp.mutable = "activate"  # the code wins over set_defaults()
    with pytest.raises(ValueError, match="unknown name 'secret'"):
        mcp.mutable = ["secret"]
    mcp._start()
    assert mcp.mutable == ("activate",)
    with pytest.raises(RuntimeError, match="cannot change once the server"):
        mcp.mutable = ["transport"]
    mcp.enabled = True
    mcp.transports = []
    assert (mcp.enabled, mcp.transports) == (True, ("http",))

    # set_defaults() alone, then the launch flag over both
    monkeypatch.setenv("TRAME_ARGS", "--mcp-mutable transport")
    server = new_server()
    server.cli.set_defaults(mcp_mutable="activate")
    mcp = server.mcp
    mcp.mutable = "activate"
    assert mcp.mutable == ("transport",)
    mcp._start()
    assert mcp.mutable == ("transport",)

    monkeypatch.setenv("TRAME_ARGS", "")
    server = new_server()
    server.cli.set_defaults(mcp_mutable="activate")
    mcp = server.mcp
    mcp._start()
    assert mcp.mutable == ("activate",)


def test_mcp_false_keeps_access_off(monkeypatch):
    monkeypatch.setenv("TRAME_ARGS", "--mcp false")
    mcp = new_server().mcp
    assert mcp.locked == ("activate",)
    mcp.enabled = True
    mcp._start()
    mcp.enabled = True
    assert mcp.enabled is False


def test_exposes_anything(server):
    mcp = server.mcp
    assert not mcp._exposes_anything()
    mcp.resource("app://guide")(lambda: "guide")
    assert mcp._exposes_anything()

    mcp = new_server().mcp
    mcp.prompt(lambda: "hi", name="hello")
    assert mcp._exposes_anything()

    mcp = new_server().mcp
    mcp.tool(lambda: "hi", name="hello")
    assert mcp._exposes_anything()


# -----------------------------------------------------------------------------
# Options
# -----------------------------------------------------------------------------


def test_defaults(server):
    mcp = server.mcp
    assert mcp.name == server.name
    assert mcp.enabled is True  # --mcp, as the tests launch
    assert mcp.transports == ("http",)
    assert mcp.http.path == "/mcp"
    assert mcp.http.secret is None  # generated at start
    assert mcp.http.allowed_origins == ()
    assert mcp.concurrent_calls is False
    assert mcp.structured_content is False
    assert mcp.instructions is None
    assert mcp.max_response_tokens == 8000
    assert dict(mcp.permissions) == {}


def test_configure_sets_options_and_none_leaves_them(server):
    mcp = server.mcp
    mcp.configure(
        name="viewer",
        enabled=True,
        transports=[],
        concurrent_calls=True,
        structured_content=True,
        instructions="A viewer.",
        max_response_tokens=1000,
    )
    assert mcp.name == "viewer"
    assert mcp.enabled is True
    assert mcp.transports == ()
    assert mcp.concurrent_calls is True
    assert mcp.structured_content is True
    assert mcp.instructions == "A viewer."
    assert mcp.max_response_tokens == 1000

    mcp.http.configure(
        path="api/mcp",
        secret="s3cret",
        allowed_origins=["https://a.example/", "https://b.example"],
    )
    assert mcp.http.path == "/api/mcp"
    assert mcp.http.secret == "s3cret"
    assert mcp.http.allowed_origins == ("https://a.example", "https://b.example")

    # None leaves options unchanged, False is a value
    mcp.configure(name=None, structured_content=None)
    mcp.http.configure(secret=None)
    assert (mcp.name, mcp.structured_content, mcp.http.secret) == (
        "viewer",
        True,
        "s3cret",
    )
    mcp.configure(structured_content=False)
    mcp.http.configure(secret="")  # back to a generated key
    assert (mcp.structured_content, mcp.http.secret) == (False, None)

    with pytest.raises(TypeError):
        mcp.configure(bogus=1)
    with pytest.raises(TypeError):
        mcp.configure(secret="s3cret")  # the HTTP transport's: mcp.http

    mcp.name = None  # back to the server name
    assert mcp.name == server.name


def test_max_response_tokens(server):
    mcp = server.mcp
    mcp.max_response_tokens = 500
    assert mcp.max_response_tokens == 500
    for bad in (499, 0, -1, "1000", 1000.0, True, None):
        with pytest.raises(
            ValueError, match="max_response_tokens must be an integer of at least 500"
        ):
            mcp.max_response_tokens = bad
    with pytest.raises(ValueError, match="at least 500"):
        mcp.configure(max_response_tokens=100)
    assert mcp.max_response_tokens == 500


def test_allowed_origins_take_one_or_several(server):
    http = server.mcp.http
    http.allowed_origins = "https://a.example/"
    assert http.allowed_origins == ("https://a.example",)
    http.allowed_origins = []
    assert http.allowed_origins == ()


def test_transports(server):
    mcp = server.mcp
    mcp.transports = []  # agents in the process only
    assert mcp.transports == ()
    mcp.transports = "http"
    assert mcp.transports == ("http",)
    mcp.transports = ["http", "http"]
    assert mcp.transports == ("http",)
    for bad in (["stdio"], ["none"], ["http", "HTTP"]):
        with pytest.raises(
            ValueError, match=r"Unknown MCP transport .*available: http"
        ):
            mcp.transports = bad
    assert mcp.transports == ("http",)

    mcp._start()  # its value at start holds: transport isn't mutable
    mcp.transports = []
    assert mcp.transports == ("http",)
    assert "transport" in mcp.locked


# -----------------------------------------------------------------------------
# Tools, resources and prompts
# -----------------------------------------------------------------------------


def test_tool_decorator_bare_and_options(mcp):
    @mcp.tool
    def alpha(x: int) -> int:
        """Add one."""
        return x + 1

    @mcp.tool(name="beta_renamed", description="custom")
    def beta() -> str:
        return "ok"

    assert alpha(1) == 2  # the decorator returns the function
    assert [t.name for t in mcp.list_tools()] == ["alpha", "beta_renamed"]
    assert mcp.get_tool("alpha").description == "Add one."
    assert mcp.get_tool("beta_renamed").description == "custom"
    assert mcp.get_tool("beta") is None
    schema = mcp._input_schema(mcp.get_tool("alpha"))
    assert schema["required"] == ["x"]
    assert schema["properties"] == {"x": {"type": "integer"}}


def test_bound_methods_are_tools_resources_and_prompts(mcp):
    class CoreViewer:
        def screenshot(self, width: int = 300) -> str:
            """Capture the view."""
            return f"{width}px"

        def guide(self) -> str:
            """How to use the viewer."""
            return "# Guide"

        def review_session(self, focus: Annotated[str, "What to review"]) -> str:
            return f"Review {focus}"

    viewer = CoreViewer()
    mcp.tool(viewer.screenshot)
    mcp.resource("viewer://guide", mime_type="text/markdown")(viewer.guide)
    mcp.prompt(viewer.review_session)

    tool = mcp.get_tool("screenshot")
    assert tool.description == "Capture the view."
    assert tool.fn() == "300px"
    assert list(mcp._input_schema(tool)["properties"]) == ["width"]

    resource = mcp.get_resource("viewer://guide")
    assert (resource.name, resource.mime_type) == ("guide", "text/markdown")
    assert resource.description == "How to use the viewer."
    assert mcp.list_resources() == [resource]

    prompt = mcp.get_prompt("review_session")
    assert prompt.arguments == [
        {"name": "focus", "required": True, "description": "What to review"}
    ]
    assert mcp.list_prompts() == [prompt]


def test_prompt_keeps_its_description_apart_from_its_arguments(mcp):
    @mcp.prompt(description="Explore a file.")
    def explore(path: Annotated[str, "File to explore"], depth: int = 1) -> str:
        return path * depth

    @mcp.prompt
    def documented(path: Annotated[str, "File to explore"], *args, **kwargs) -> str:  # noqa: ARG001
        """Explore with the docstring."""
        return path

    explore_entry = mcp.get_prompt("explore")
    assert explore_entry.description == "Explore a file."
    assert explore_entry.arguments == [
        {"name": "path", "required": True, "description": "File to explore"},
        {"name": "depth", "required": False},
    ]
    documented_entry = mcp.get_prompt("documented")
    assert documented_entry.description == "Explore with the docstring."
    assert [a["name"] for a in documented_entry.arguments] == ["path"]


def test_tool_annotations(mcp):
    @mcp.tool(read_only=True)
    def look() -> str:
        return "ok"

    @mcp.tool(annotations={"destructiveHint": True})
    def wipe() -> str:
        return "ok"

    @mcp.tool(read_only=True, annotations={"openWorldHint": False})
    def peek() -> str:
        return "ok"

    @mcp.tool
    def plain() -> str:
        return "ok"

    assert mcp.get_tool("look").annotations == {"readOnlyHint": True}
    assert mcp.get_tool("wipe").annotations == {"destructiveHint": True}
    assert mcp.get_tool("peek").annotations == {
        "openWorldHint": False,
        "readOnlyHint": True,
    }
    assert mcp.get_tool("plain").annotations is None
    assert mcp.get_tool("plain").concurrent is False
    assert mcp.get_tool("plain").requires == ()


def test_duplicate_names_raise(mcp):
    @mcp.tool
    def gamma():
        pass

    with pytest.raises(ValueError, match="A tool named 'gamma' is already registered"):

        @mcp.tool(name="gamma")
        def other():
            pass

    def info():
        return {}

    mcp.resource("app://info")(info)
    with pytest.raises(ValueError, match="'app://info' is already registered"):
        mcp.resource("app://info")(info)

    mcp.prompt(lambda: "", name="intro")
    with pytest.raises(
        ValueError, match="A prompt named 'intro' is already registered"
    ):
        mcp.prompt(lambda: "", name="intro")


RESERVED = (
    "object_list",
    "object_types",
    "object_get",
    "object_update",
    "object_call",
    "object_batch",
)


def test_the_reserved_names_are_the_object_tools():
    assert set(OBJECT_TOOLS) == set(RESERVED)


@pytest.mark.parametrize("name", RESERVED)
def test_the_object_tool_names_are_reserved(mcp, name):
    def fn():
        pass

    with pytest.raises(ValueError, match="is the name of a built-in object tool"):
        mcp.tool(fn, name=name)
    fn.__name__ = name
    with pytest.raises(ValueError, match="is the name of a built-in object tool"):
        mcp.tool(fn)

    # also once the object tools are there
    mcp.server.state.size = 1
    mcp.server.state.mcp_expose("size")
    entry = mcp.get_tool(name)
    with pytest.raises(ValueError, match="is the name of a built-in object tool"):
        mcp.tool(fn)
    assert mcp.get_tool(name) is entry


def test_tool_names_use_the_characters_clients_accept(mcp, caplog):
    def fn():
        pass

    for bad in ("has space", "émoji", "a/b", 3):
        with pytest.raises(ValueError, match="A tool name is 1-128 of"):
            mcp.tool(fn, name=bad)
    mcp.tool(fn, name="with-dash_and_underscore")

    with caplog.at_level(logging.WARNING, logger="trame_server.mcp"):
        mcp.tool(fn, name="with.dot")
    assert "OpenAI-style function calling rejects dots in names" in caplog.text
    assert mcp.get_tool("with.dot") is not None


def test_a_full_tool_name_over_64_characters_raises(mcp):
    def fn():
        pass

    mcp.name = "app"  # mcp__app__<tool>: 10 characters before the tool name
    mcp.tool(fn, name="a" * 54)
    with pytest.raises(ValueError, match="has 65 characters") as error:
        mcp.tool(fn, name="b" * 55)
    assert str(error.value) == (
        f"Tool '{'b' * 55}': its full name 'mcp__app__{'b' * 55}' has 65 characters; "
        "clients such as Claude Code reject more than 64. Shorten the tool name "
        "or mcp.name"
    )
    assert mcp.get_tool("b" * 55) is None

    # the default name is the trame server's, which counts too
    mcp = new_server().mcp
    room = 64 - len(f"mcp__{mcp.name}__")
    mcp.tool(fn, name="c" * room)
    with pytest.raises(ValueError, match="has 65 characters"):
        mcp.tool(fn, name="d" * (room + 1))


def test_a_longer_name_set_later_is_checked_at_start(mcp, caplog):
    @mcp.tool
    def reset():
        pass

    mcp.name = "n" * 60
    with pytest.raises(ValueError, match=r"Shorten the tool name or mcp\.name"):
        mcp.tool(lambda: None, name="other")

    with caplog.at_level(logging.WARNING, logger="trame_server.mcp"):
        mcp._start()
    assert (
        f"Tool 'reset': its full name 'mcp__{'n' * 60}__reset' has 72 characters"
        in caplog.text
    )
    assert mcp.get_tool("reset") is not None  # warned, still served


# -----------------------------------------------------------------------------
# Launch options (Server.cli)
# -----------------------------------------------------------------------------


def test_the_launch_flags_are_part_of_the_server_cli(server):
    cli = server.cli
    args, unknown = cli.parse_known_args(
        [
            "--mcp",
            "no",
            "--mcp-transport",
            "http",
            "--mcp-permission-allow",
            "files,net",
            "--mcp-permission-deny",
            "scripts",
            "--mcp-mutable",
            "activate,permission-deny",
            "--mcp-auth-key",
            "k3y",
            "--mcp-auth-key-file",
            "/run/key",
            "--mcp-hide-secret",
            "--mcp-log",
            "--app-option",
        ]
    )
    assert args.mcp is False
    assert args.mcp_transport == ("http",)
    assert args.mcp_permission_allow == ("files", "net")
    assert args.mcp_permission_deny == ("scripts",)
    assert args.mcp_mutable == ("activate", "permission-deny")
    assert (args.mcp_auth_key, args.mcp_auth_key_file) == ("k3y", "/run/key")
    assert (args.mcp_hide_secret, args.mcp_log) == (True, True)
    assert unknown == ["--app-option"]  # harmless to apps that don't use MCP

    args, unknown = cli.parse_known_args(["--no-mcp", "--mcp-deny", "files"])
    assert {
        k: v for k, v in vars(args).items() if k.startswith("mcp") and v is not None
    } == {}
    assert unknown == ["--no-mcp", "--mcp-deny", "files"]  # no such flags


def test_the_layers(monkeypatch):
    """trame's defaults < server.cli.set_defaults() < the application's code <
    the launch flags."""
    monkeypatch.setenv("TRAME_ARGS", "--mcp-transport http --mcp-auth-key from-cli")
    server = new_server()
    mcp = server.mcp
    # the launch flags apply at once
    assert (mcp.transports, mcp.http.secret) == (("http",), "from-cli")
    assert mcp.locked == ("transport",)

    # server.cli.set_defaults() may come anywhere before start, and apply then,
    # where the code set nothing
    server.cli.set_defaults(
        mcp=True, mcp_transport="none", mcp_auth_key="from-app", mcp_hide_secret=True
    )
    assert mcp.enabled is False
    mcp._start()
    assert mcp.enabled is True  # server.cli.set_defaults()
    assert mcp.transports == ("http",)  # the launch flags'
    assert mcp.http.secret == "from-cli"
    assert mcp._shared.hide_secret is True
    mcp.enabled = False  # nothing is mutable: its value at start holds
    assert mcp.enabled is True


def test_the_code_wins_over_set_defaults(monkeypatch):
    monkeypatch.setenv("TRAME_ARGS", "")
    server = new_server()
    server.cli.set_defaults(mcp=True, mcp_transport="none", mcp_auth_key="from-app")
    mcp = server.mcp
    mcp.enabled = False  # even the value it already has
    mcp.transports = ["http"]
    mcp.http.secret = "from-code"
    mcp._start()
    assert (mcp.enabled, mcp.transports, mcp.http.secret) == (
        False,
        ("http",),
        "from-code",
    )


def test_the_launch_takes_back_what_the_application_made_mutable(monkeypatch):
    # The application lets its switch turn access on: --mcp false only sets the
    # starting value
    monkeypatch.setenv("TRAME_ARGS", "--mcp false")
    server = new_server()
    server.cli.set_defaults(mcp_mutable="activate")
    mcp = server.mcp
    mcp._start()
    mcp.enabled = True
    assert mcp.enabled is True

    # ... unless the launch makes nothing mutable
    monkeypatch.setenv("TRAME_ARGS", "--mcp false --mcp-mutable none")
    server = new_server()
    server.cli.set_defaults(mcp_mutable="activate")
    mcp = server.mcp
    mcp._start()
    mcp.enabled = True
    assert mcp.enabled is False


def test_launch_options_hold_for_the_whole_run(monkeypatch):
    # trame reads TRAME_ARGS instead of sys.argv when running under pytest
    monkeypatch.setenv(
        "TRAME_ARGS",
        "--mcp --mcp-transport none --mcp-permission-deny files "
        "--mcp-auth-key from-cli",
    )
    mcp = new_server().mcp
    mcp.permissions.declare("files", "Read files")
    # before start, what the flags set; once running, everything (nothing is
    # mutable)
    for start, locked in (
        (False, ("activate", "transport", "permission-deny")),
        (True, ("activate", "transport", "permission-allow", "permission-deny")),
    ):
        if start:
            mcp._start()
        mcp.configure(enabled=False, transports=["http"])
        mcp.http.secret = "from-code"
        mcp.permissions["files"] = True
        assert (mcp.enabled, mcp.transports, mcp.http.secret) == (
            True,
            (),
            "from-cli",
        )
        assert mcp.permissions["files"] is False
        assert mcp.locked == locked
        assert mcp.permissions.locked == ("files",)


def test_mutable_launch_options_change_once_running(monkeypatch, caplog):
    monkeypatch.setenv(
        "TRAME_ARGS",
        "--mcp off --mcp-transport none --mcp-permission-deny files "
        "--mcp-auth-key from-cli --mcp-mutable activate,transport,permission-deny",
    )
    mcp = new_server().mcp
    mcp.permissions.declare("files", "Read files")

    # until start, the launch values win
    with caplog.at_level(logging.INFO, logger="trame_server.mcp"):
        mcp.configure(enabled=True, transports=["http"])
    assert (
        "Ignoring the application's change to agent access: set at launch (--mcp)"
    ) in caplog.text
    mcp.permissions["files"] = True
    assert (mcp.enabled, mcp.transports, mcp.permissions["files"]) == (
        False,
        (),
        False,
    )
    assert mcp.locked == ("activate", "transport", "permission-deny")

    mcp._start()
    assert mcp.locked == ("permission-allow",)
    mcp.configure(enabled=True, transports=["http"])
    assert (mcp.enabled, mcp.transports) == (True, ("http",))
    # files is only on the deny list: allowing it needs the allow list too
    assert mcp.permissions.locked == ("files",)
    mcp.permissions["files"] = True
    assert mcp.permissions["files"] is False
    # the key is never mutable
    mcp.http.secret = "from-code"
    assert mcp.http.secret == "from-cli"


def test_the_applications_values_hold_once_running(monkeypatch):
    """What no flag sets is the application's until the server starts; then it
    holds, as everything does unless mutable."""
    monkeypatch.setenv("TRAME_ARGS", "--mcp")
    mcp = new_server().mcp
    assert mcp.locked == ("activate",)
    mcp.permissions.declare("files", "Read files")
    mcp.transports = []
    mcp.http.secret = "from-code"
    mcp.permissions["files"] = False
    assert (mcp.transports, mcp.http.secret, mcp.permissions["files"]) == (
        (),
        "from-code",
        False,
    )
    mcp._start()
    mcp.transports = ["http"]
    mcp.http.secret = "later"
    mcp.permissions["files"] = True
    assert (mcp.transports, mcp.http.secret, mcp.permissions["files"]) == (
        (),
        "from-code",
        False,
    )


@pytest.mark.parametrize(
    ("argv", "defaults", "serves"),
    [
        ("", {}, False),  # off, and nothing may turn it on
        ("--mcp", {}, True),
        ("", {"mcp": True}, True),
        ("--mcp false", {"mcp": True}, False),
        ("", {"mcp_mutable": "activate"}, True),  # the application may turn it on
        ("--mcp-mutable none", {"mcp_mutable": "activate"}, False),
        ("--mcp --mcp-transport none", {}, False),
        ("--mcp --mcp-transport none --mcp-mutable transport", {}, True),
    ],
)
def test_whether_http_may_serve_without_server_mcp(argv, defaults, serves):
    server = new_server()
    server.cli.set_defaults(**defaults)
    args, _ = server.cli.parse_known_args(argv.split())
    assert may_serve_http_at_start(args) is serves


def test_the_key_from_the_launch(monkeypatch):
    monkeypatch.setenv("TRAME_ARGS", "--mcp-auth-key from-cli")
    mcp = new_server().mcp
    assert mcp.http.secret == "from-cli"
    for start in (False, True):  # never mutable
        if start:
            mcp._start()
        mcp.http.secret = "from-code"
        assert mcp.http.secret == "from-cli"


def test_the_key_from_a_file(monkeypatch, tmp_path):
    key_file = tmp_path / "key"
    key_file.write_text("from-file\n")
    # the file wins over the key, as --authKeyFile over --authKey
    monkeypatch.setenv(
        "TRAME_ARGS", f"--mcp-auth-key from-cli --mcp-auth-key-file {key_file}"
    )
    mcp = new_server().mcp
    assert mcp.http.secret == "from-file"
    assert mcp.http._secret_generated is False
    mcp.http.secret = "from-code"  # the file wins until start too
    assert mcp.http.secret == "from-file"

    key_file.write_text("  \n")
    with pytest.raises(ValueError, match="is empty"):
        new_server().mcp  # noqa: B018


def test_an_auto_key_is_random(monkeypatch):
    monkeypatch.setenv("TRAME_ARGS", "--mcp-auth-key auto")
    first, second = new_server().mcp.http.secret, new_server().mcp.http.secret
    assert len(first) >= 32
    assert first != second != "auto"


def test_a_key_is_generated_at_start_when_none_is_set(server):
    mcp = server.mcp
    mcp.http.secret = "mine"
    mcp.http.secret = None  # back to a generated key
    mcp._start()
    generated = mcp.http.secret
    assert len(generated) >= 32
    assert mcp.http._secret_generated is True
    # it can't change once the server runs
    mcp.http.secret = "later"
    assert mcp.http.secret == generated


def test_launch_options_are_read_when_it_is_created(monkeypatch):
    """Server.cli is the server's; the MCP reads it when first accessed."""
    server = new_server()
    assert server.cli is server.cli
    monkeypatch.setenv("TRAME_ARGS", "--mcp")
    assert server.mcp.enabled is True


# -----------------------------------------------------------------------------
# A running server
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_at_launch_turns_access_on(monkeypatch, capsys, caplog):
    monkeypatch.setenv("TRAME_ARGS", "--mcp")
    server = new_server()
    server.mcp.tool(lambda: "pong", name="ping")
    with caplog.at_level(logging.WARNING, logger="trame_server.mcp"):
        await start(server)
    try:
        assert server.mcp.enabled is True
        assert capsys.readouterr().out.count("MCP server available") == 1
        assert "exposes nothing" not in caplog.text
        async with (
            aiohttp.ClientSession() as session,
            session.post(
                server.mcp.http.url,
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                headers={"Authorization": f"Bearer {server.mcp.http.secret}"},
            ) as response,
        ):
            assert response.status == 200
    finally:
        await server.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("create", [False, True])
async def test_mcp_at_launch_with_nothing_exposed_warns(monkeypatch, caplog, create):
    monkeypatch.setenv("TRAME_ARGS", "--mcp")
    server = new_server()
    if create:
        server.mcp  # noqa: B018
    with caplog.at_level(logging.WARNING, logger="trame_server.mcp"):
        await start(server)
    try:
        assert "--mcp is given, but this app exposes nothing to agents" in caplog.text
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_the_url_names_the_bound_host():
    server = new_server()
    mcp = server.mcp
    await start(server, host="127.0.0.1")
    try:
        assert mcp.http.url == f"http://127.0.0.1:{server.port}/mcp"
        assert mcp.http.secret  # loopback too: a key is always required
    finally:
        await server.stop()
