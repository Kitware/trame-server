"""Agent access (MCP) comes with the trame-mcp package: what a server does
without it, and how it calls the package's hooks (``trame_mcp.hooks``) when
it is installed. trame-mcp's own tests cover the hooks themselves."""

import itertools
from types import SimpleNamespace

import pytest
from trame.app import get_server
from trame_common.decorators import mcp
from trame_common.obj.component import TrameComponent

from trame_server import core

_counter = itertools.count()


def new_server():
    return get_server(f"test_mcp_{next(_counter)}")


async def start(server):
    server.start(
        exec_mode="task",
        port=0,
        open_browser=False,
        show_connection_info=False,
        disable_logging=True,
    )
    await server.ready


@pytest.fixture(autouse=True)
def _no_launch_options(monkeypatch):
    monkeypatch.setenv("TRAME_ARGS", "")


@pytest.fixture
def without_trame_mcp(monkeypatch):
    monkeypatch.setattr(core, "_mcp_installed", lambda: False)


@pytest.fixture
def hooks(monkeypatch):
    """A stand-in for trame_mcp.hooks that records what the server calls."""
    calls = []

    def add_arguments(parser):
        calls.append(("add_arguments",))
        parser.add_argument("--mcp", action="store_true")

    def create(server, internal):
        calls.append(("create", server, internal))
        return SimpleNamespace(server=server)

    fake = SimpleNamespace(
        calls=calls,
        add_arguments=add_arguments,
        create=create,
        bind=lambda server, _wslink_server: calls.append(("bind", server)),
        ready=lambda server: calls.append(("ready", server)),
    )
    monkeypatch.setattr(core, "_mcp_installed", lambda: True)
    monkeypatch.setattr(core, "_mcp_hooks", lambda: fake)
    return fake


class Viewer(TrameComponent):
    """A component that declares what agents may use."""

    @mcp.method
    def reset(self):
        """Reset the camera"""

    @mcp.tool
    def snapshot(self) -> str:
        """A first-class tool"""
        return "png"


# -----------------------------------------------------------------------------
# Without trame-mcp
# -----------------------------------------------------------------------------


@pytest.mark.usefixtures("without_trame_mcp")
def test_no_mcp_attribute():
    server = new_server()
    assert server.mcp_available is False
    with pytest.raises(AttributeError, match=r'pip install "trame\[mcp\]"'):
        server.mcp  # noqa: B018
    assert not hasattr(server, "mcp")
    child = server.create_child_server(prefix="child_")
    assert child.mcp_available is False
    assert not hasattr(child, "mcp")


@pytest.mark.usefixtures("without_trame_mcp")
def test_exposing_state_needs_trame_mcp():
    server = new_server()
    with pytest.raises(AttributeError, match=r'pip install "trame\[mcp\]"'):
        server.state.mcp_expose("resolution", type=int)
    with pytest.raises(AttributeError, match=r'pip install "trame\[mcp\]"'):
        server.state.mcp_unexpose("resolution")


@pytest.mark.usefixtures("without_trame_mcp")
def test_declarations_need_nothing():
    """A class may declare what agents use: without trame-mcp, it works as if
    it declared nothing."""
    server = new_server()
    viewer = Viewer(server)
    viewer._unbind_annotated_methods()
    with pytest.raises(AttributeError, match=r'pip install "trame\[mcp\]"'):
        viewer.mcp_expose("viewer")


@pytest.mark.usefixtures("without_trame_mcp")
@pytest.mark.parametrize("args", ["--mcp", "--no-mcp --mcp", "--mcp data.vtk"])
def test_turning_access_on_needs_trame_mcp(monkeypatch, capsys, args):
    monkeypatch.setenv("TRAME_ARGS", args)
    server = new_server()
    with pytest.raises(SystemExit) as error:
        server.start(exec_mode="task", port=0, open_browser=False)
    assert error.value.code == 2
    assert "--mcp: agent access (MCP) needs the trame-mcp package" in (
        capsys.readouterr().err
    )
    assert not server.running


@pytest.mark.usefixtures("without_trame_mcp")
def test_the_app_turning_access_on_needs_trame_mcp(capsys):
    server = new_server()
    server.cli.set_defaults(mcp=True)
    with pytest.raises(SystemExit):
        server.start(exec_mode="task", port=0, open_browser=False)
    assert "needs the trame-mcp package" in capsys.readouterr().err


@pytest.mark.usefixtures("without_trame_mcp")
@pytest.mark.asyncio
@pytest.mark.parametrize("args", ["", "--no-mcp", "--mcp --no-mcp"])
async def test_access_off_runs_without_trame_mcp(monkeypatch, args):
    monkeypatch.setenv("TRAME_ARGS", args)
    server = new_server()
    await start(server)
    try:
        assert server.running
    finally:
        await server.stop()


@pytest.mark.usefixtures("without_trame_mcp")
def test_the_help_names_the_package():
    help_text = new_server().cli.format_help()
    assert "--mcp, --no-mcp" in help_text
    assert "trame-mcp" in help_text


@pytest.mark.usefixtures("without_trame_mcp")
def test_the_flags_take_no_value():
    """As trame-mcp's: what follows them stays the application's."""
    cli = new_server().cli
    args, rest = cli.parse_known_args(["--mcp", "data.vtk"])
    assert (args.mcp, rest) == (True, ["data.vtk"])
    args, rest = cli.parse_known_args(["--no-mcp", "off"])
    assert (args.mcp, rest) == (False, ["off"])


# -----------------------------------------------------------------------------
# With trame-mcp: the hooks
# -----------------------------------------------------------------------------


def test_the_launch_flags_come_from_trame_mcp(hooks):
    server = new_server()
    assert server.cli.parse_known_args(["--mcp"])[0].mcp is True
    assert hooks.calls == [("add_arguments",)]


def test_server_mcp_is_created_once_and_shared_with_children(hooks):
    server = new_server()
    assert server.mcp_available is True
    assert hooks.calls == []  # nothing until first access, checking included

    mcp_ = server.mcp
    assert server.mcp is mcp_
    assert hooks.calls == [("create", server, None)]

    child = server.create_child_server(prefix="child_")
    assert child.mcp.server is child
    assert hooks.calls[-1] == ("create", child, mcp_)


@pytest.mark.asyncio
async def test_the_server_reports_bind_and_ready(hooks):
    server = new_server()
    await start(server)
    try:
        assert [c for c in hooks.calls if c[0] in ("bind", "ready")] == [
            ("bind", server),
            ("ready", server),
        ]
    finally:
        await server.stop()
