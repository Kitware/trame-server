"""Permissions (``mcp.permissions``, ``requires=``, ``--mcp-deny``): powers
the people running an application withhold from agents."""

import itertools
import logging

import pytest
from trame.app import get_server

from trame_server.mcp import PermissionDeniedError
from trame_server.mcp.permissions import Permissions

_counter = itertools.count()

LAUNCH_VARIABLES = ("TRAME_ARGS",)


def rpc(method, params=None):
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}


def off(name, description):
    return (
        f'{name}: permission "{description[0]}" ({description[1]}) is off; '
        f"only the people running the app can turn it on."
    )


@pytest.fixture(autouse=True)
def _no_launch_options(monkeypatch):
    for name in LAUNCH_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    # Launched with agent access on, which the tests may switch once running
    monkeypatch.setenv("TRAME_ARGS", "--mcp --mcp-mutable activate")


@pytest.fixture
def mcp():
    mcp = get_server(f"test_mcp_permissions_{next(_counter)}").mcp
    mcp.enabled = True
    return mcp


@pytest.fixture
def permissions(mcp):
    mcp.permissions.declare("files", "Read files and folders")
    mcp.permissions.declare("scripts", "Run code the agent writes", requires="files")
    return mcp.permissions


# -----------------------------------------------------------------------------
# Declaring and setting
# -----------------------------------------------------------------------------


def test_a_permission_is_allowed_only_with_what_it_requires(permissions):
    assert dict(permissions) == {"files": True, "scripts": True}
    permissions["files"] = False  # a script could read files anyway
    assert permissions.denied == ("files", "scripts")
    refused = r"denied permission \('scripts' requires 'files'\); allow them"
    with pytest.raises(ValueError, match=refused):
        permissions["scripts"] = True  # never brings files back by itself
    assert permissions.denied == ("files", "scripts")
    permissions.update(files=True, scripts=True)
    assert permissions.denied == ()
    permissions["scripts"] = False
    assert permissions.denied == ("scripts",)

    with pytest.raises(ValueError, match=refused):
        permissions.update(scripts=True, files=False)
    assert permissions.denied == ("scripts",)  # all or none
    with pytest.raises(KeyError, match="No permission 'script' is declared"):
        permissions["script"] = False
    with pytest.raises(KeyError, match="No permission 'script' is declared"):
        permissions["script"]

    permissions.update({"scripts": True}, files=True)
    assert permissions.denied == ()


def test_declarations_are_checked(mcp):
    permissions = mcp.permissions
    with pytest.raises(ValueError, match="not declared"):
        permissions.declare("scripts", "Run code", requires="files")
    permissions.declare("files", "Read files", allowed=False)
    permissions.declare("scripts", "Run code", requires=["files"])
    assert permissions["scripts"] is False  # never allowed without what it requires
    with pytest.raises(ValueError, match="already declared"):
        permissions.declare("files", "Read files")
    with pytest.raises(TypeError, match="non-empty string"):
        permissions.declare("", "Nothing")
    with pytest.raises(TypeError, match="requires must be a permission name"):
        permissions.declare("net", "Network", requires=3)

    def ping() -> str:
        return "pong"

    with pytest.raises(TypeError, match="requires must be a permission name"):
        mcp.tool(requires=3)(ping)
    with pytest.raises(TypeError, match="requires must be a permission name"):
        mcp.tool(ping, requires=[""])
    assert mcp.get_tool("ping") is None


def test_what_is_missing_is_named_through_the_chain():
    permissions = Permissions()
    permissions.declare("net", "Use the network", allowed=False)
    permissions.declare("cloud", "Use the cloud", requires="net")
    permissions.declare("backup", "Back up to the cloud", requires="cloud")
    with pytest.raises(ValueError, match="'backup' requires 'net', 'cloud'"):
        permissions["backup"] = True
    permissions.update(net=True, cloud=True, backup=True)
    assert permissions.denied == ()
    permissions["net"] = False
    assert permissions.denied == ("net", "cloud", "backup")


def test_a_mapping_of_what_is_allowed():
    permissions = Permissions()
    assert len(permissions) == 0
    permissions.declare("files", "Read files")
    permissions.declare("net", "Use the network", allowed=False)
    assert list(permissions) == ["files", "net"]
    assert repr(permissions) == "Permissions({'files': True, 'net': False})"
    assert permissions.description("net") == "Use the network"
    assert permissions.allows([])
    assert permissions.allows(["files"])
    assert not permissions.allows(["files", "net"])
    assert not permissions.allows(["undeclared"])


# -----------------------------------------------------------------------------
# Tools
# -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_denied_tool_is_not_offered_and_refused(mcp, permissions):
    @mcp.tool(requires="files")
    def list_files(path: str) -> list:
        return [path]

    @mcp.tool
    def ping() -> str:
        return "pong"

    permissions["files"] = False
    listed = await mcp.protocol.handle(rpc("tools/list"))
    assert [t["name"] for t in listed["result"]["tools"]] == ["ping"]
    assert mcp.list_tools() == [mcp.get_tool("ping")]

    # A client that listed it earlier still calls it
    reply = await mcp.protocol.handle(
        rpc("tools/call", {"name": "list_files", "arguments": {"path": "/"}})
    )
    assert reply["result"]["isError"]
    assert reply["result"]["content"][0]["text"] == off(
        "list_files", ("files", "Read files and folders")
    )

    permissions["files"] = True
    assert await mcp.protocol._execute(mcp.get_tool("list_files"), {"path": "/"}) == [
        "/"
    ]


@pytest.mark.asyncio
async def test_a_tool_needing_several_permissions(mcp, permissions):
    permissions.declare("net", "Use the network")

    @mcp.tool(requires=["files", "net"])
    def upload(path: str) -> str:
        return path

    assert mcp.get_tool("upload").requires == ("files", "net")
    permissions["net"] = False
    assert mcp.list_tools() == []
    with pytest.raises(PermissionDeniedError) as refused:
        await mcp.protocol._execute(mcp.get_tool("upload"), {"path": "/"})
    assert str(refused.value) == off("upload", ("net", "Use the network"))


@pytest.mark.asyncio
async def test_a_call_checks_what_its_arguments_need(mcp, permissions):
    @mcp.tool
    def run(external: bool = False) -> str:
        if external:
            mcp.permissions.require("files", what="run(external)")
        return "ran"

    permissions["files"] = False
    assert await mcp.protocol._execute(mcp.get_tool("run"), {}) == "ran"
    with pytest.raises(PermissionDeniedError) as refused:
        await mcp.protocol._execute(mcp.get_tool("run"), {"external": True})
    assert str(refused.value) == off(
        "run(external)", ("files", "Read files and folders")
    )

    # The agent reads the message as is, without the exception's type
    reply = await mcp.protocol.handle(
        rpc("tools/call", {"name": "run", "arguments": {"external": True}})
    )
    assert reply["result"]["content"][0]["text"] == str(refused.value)


def test_require_names_the_refused_action(permissions):
    permissions.require()  # nothing needed
    permissions.require("files", "scripts")
    permissions["scripts"] = False
    with pytest.raises(
        PermissionDeniedError, match=r'^This call: permission "scripts"'
    ):
        permissions.require("files", "scripts")
    with pytest.raises(
        PermissionDeniedError,
        match=r'^Export: permission "printer" was never declared by the app$',
    ):
        permissions.require("printer", what="Export")


@pytest.mark.asyncio
async def test_a_tool_needing_an_undeclared_permission_is_never_offered(mcp, caplog):
    @mcp.tool(requires="network")
    def fetch() -> str:
        return "fetched"

    assert mcp.list_tools() == []
    with caplog.at_level(logging.WARNING, logger="trame_server.mcp"):
        mcp._start()
    assert (
        "Tool fetch requires undeclared permissions ['network']; it is never offered"
        in caplog.text
    )
    reply = await mcp.protocol.handle(rpc("tools/call", {"name": "fetch"}))
    assert reply["result"]["isError"]
    assert reply["result"]["content"][0]["text"] == (
        'fetch: permission "network" was never declared by the app'
    )


@pytest.mark.asyncio
async def test_the_instructions_say_what_is_turned_off(mcp, permissions):
    async def instructions():
        reply = await mcp.protocol.handle(rpc("initialize"))
        return reply["result"]["instructions"]

    assert "Turned off" not in await instructions()
    permissions["scripts"] = False
    assert (
        "Turned off in this application: scripts (Run code the agent writes). What "
        "needs them is not offered, and calls to it are refused."
    ) in await instructions()


# -----------------------------------------------------------------------------
# Launch
# -----------------------------------------------------------------------------


def _launched(monkeypatch, argv):
    # trame reads TRAME_ARGS instead of sys.argv when running under pytest
    monkeypatch.setenv("TRAME_ARGS", f"--mcp {argv}")
    mcp = get_server(f"test_mcp_permissions_launch_{next(_counter)}").mcp
    mcp.permissions.declare("files", "Read files")
    mcp.permissions.declare("scripts", "Run code", requires="files")
    return mcp


def _declared_off(monkeypatch, argv):
    """Launched with ``argv``, declaring files and scripts off."""
    monkeypatch.setenv("TRAME_ARGS", f"--mcp {argv}")
    mcp = get_server(f"test_mcp_permissions_launch_{next(_counter)}").mcp
    mcp.permissions.declare("files", "Read files", allowed=False)
    mcp.permissions.declare("scripts", "Run code", requires="files", allowed=False)
    return mcp


def test_the_command_line_denies_for_the_whole_run(monkeypatch):
    mcp = _launched(monkeypatch, "--mcp-permission-deny files")
    permissions = mcp.permissions
    assert permissions.denied == permissions.locked == ("files", "scripts")
    permissions["scripts"] = True
    assert permissions.denied == ("files", "scripts")
    mcp._start()
    permissions.update(files=True, scripts=True)  # a UI switch, once running
    assert permissions.denied == ("files", "scripts")

    # Denying scripts leaves files to the application, until the server starts
    mcp = _launched(monkeypatch, "--mcp-permission-deny scripts")
    permissions = mcp.permissions
    assert permissions.locked == ("scripts",)
    permissions["files"] = False
    permissions["scripts"] = True  # locked: nothing changes
    assert permissions.denied == ("files", "scripts")
    mcp._start()
    permissions["files"] = True  # nothing is mutable: its value at start holds
    assert permissions.denied == ("files", "scripts")


def test_the_command_line_allows_for_the_whole_run(monkeypatch):
    mcp = _declared_off(monkeypatch, "--mcp-permission-allow files,scripts")
    permissions = mcp.permissions
    permissions.declare("net", "Use the network", allowed=False)
    assert permissions.denied == ("net",)
    assert permissions.locked == ("files", "scripts")
    mcp._start()
    permissions["files"] = False  # held, and it would deny scripts
    permissions["net"] = True  # nothing is mutable
    assert permissions.denied == ("net",)


def test_an_allowed_permission_holds_what_it_requires(monkeypatch):
    mcp = _launched(monkeypatch, "--mcp-permission-allow scripts")
    permissions = mcp.permissions
    assert permissions.locked == ("files", "scripts")
    mcp._start()
    permissions["files"] = False  # denying files would deny scripts
    assert permissions.denied == ()


def test_allowing_one_whose_requirement_is_denied(monkeypatch, caplog):
    mcp = _declared_off(monkeypatch, "--mcp-permission-allow scripts")
    permissions = mcp.permissions
    assert permissions.denied == ("files", "scripts")
    assert permissions.locked == ("scripts",)  # files is the application's
    with caplog.at_level(logging.ERROR, logger="trame_server.mcp"):
        mcp._start()  # reported when the server starts
    assert (
        "--mcp-permission-allow scripts: it stays denied, since it requires files, "
        "which is denied; allow them too"
    ) in caplog.text


def test_a_permission_declared_later_is_denied_too(monkeypatch):
    mcp = _launched(monkeypatch, "--mcp-permission-deny net")
    mcp.permissions.declare("net", "Use the network")
    mcp.permissions.declare("cloud", "Use the cloud", requires="net")
    assert mcp.permissions.denied == ("net", "cloud")
    assert mcp.permissions.locked == ("net", "cloud")


def test_deny_wins_over_allow(monkeypatch):
    mcp = _launched(
        monkeypatch,
        "--mcp-permission-allow files,scripts --mcp-permission-deny scripts",
    )
    permissions = mcp.permissions
    assert permissions.denied == ("scripts",)
    assert permissions.locked == ("files", "scripts")
    mcp._start()
    permissions["scripts"] = True  # neither list is mutable
    assert permissions.denied == ("scripts",)


def test_a_fixed_allow_list_with_a_mutable_deny_list(monkeypatch):
    """The allow list fixes what agents may use; the application switches off,
    for a while, what it wants through the deny list."""
    mcp = _launched(
        monkeypatch,
        "--mcp-permission-allow files,scripts --mcp-permission-deny scripts "
        "--mcp-mutable permission-deny",
    )
    permissions = mcp.permissions
    permissions.declare("net", "Use the network", allowed=False)
    assert permissions.denied == ("scripts", "net")
    mcp._start()
    # net, which the code denies, isn't on the allow list: allowing it would
    # need that list to change
    assert permissions.locked == ("net",)

    permissions["scripts"] = True  # off the deny list
    assert permissions.denied == ("net",)
    permissions["files"] = False  # on the deny list; scripts requires it
    assert permissions.denied == ("files", "scripts", "net")
    assert mcp.permissions._deny == {"files", "net"}
    permissions.update(files=True, scripts=True)  # off again: still allowed
    assert permissions.denied == ("net",)
    assert mcp.permissions._allow == {"files", "scripts"}  # as launched


def test_a_mutable_allow_list(monkeypatch):
    mcp = _declared_off(
        monkeypatch,
        "--mcp-permission-allow files --mcp-permission-deny scripts "
        "--mcp-mutable permission-allow",
    )
    permissions = mcp.permissions
    assert permissions.denied == ("scripts",)
    mcp._start()
    assert permissions.locked == ("scripts",)  # the deny list holds
    permissions["files"] = False  # off the allow list: the application's value
    assert permissions.denied == ("files", "scripts")
    assert mcp.permissions._allow == set()
    permissions["files"] = True
    assert permissions.denied == ("scripts",)


def test_the_layers_decide_permission_by_permission(monkeypatch):
    """A layer only decides the permissions it names: the deny flag doesn't
    replace the list the application's code gives."""
    mcp = _declared_off(monkeypatch, "--mcp-permission-deny net")
    permissions = mcp.permissions
    permissions.declare("net", "Use the network")
    mcp._start()
    assert permissions.denied == ("files", "scripts", "net")


def _all_declared(monkeypatch, argv):
    """Launched with ``argv``: files, scripts (requiring files), net, and save,
    which the application declares off."""
    monkeypatch.setenv("TRAME_ARGS", f"--mcp {argv}")
    mcp = get_server(f"test_mcp_permissions_launch_{next(_counter)}").mcp
    permissions = mcp.permissions
    permissions.declare("files", "Read files")
    permissions.declare("scripts", "Run code", requires="files")
    permissions.declare("net", "Use the network")
    permissions.declare("save", "Write files", allowed=False)
    return mcp


def test_deny_all_wins_over_an_allowed_name(monkeypatch):
    """Deny always wins: files is on both lists, so it is denied, and lifting
    the denial at runtime allows it."""
    mcp = _all_declared(
        monkeypatch,
        "--mcp-permission-deny all --mcp-permission-allow files "
        "--mcp-mutable permission-deny",
    )
    permissions = mcp.permissions
    assert permissions.denied == ("files", "scripts", "net", "save")
    mcp._start()
    permissions["files"] = True  # off the deny list, and on the allow list
    permissions["net"] = True  # the application puts it on the allow list
    # save is only on the deny list: allowing it needs the allow list too
    assert permissions.locked == ("save",)
    permissions["save"] = True
    assert permissions.denied == ("scripts", "save")
    permissions["scripts"] = True
    assert permissions.denied == ("save",)


def test_deny_all_held(monkeypatch):
    mcp = _all_declared(monkeypatch, "--mcp-permission-deny all")
    permissions = mcp.permissions
    assert permissions.locked == ("files", "scripts", "net", "save")
    permissions["net"] = True  # before start, too
    mcp._start()
    permissions.update(files=True, scripts=True, net=True)
    assert permissions.denied == ("files", "scripts", "net", "save")


def test_allow_none(monkeypatch):
    # nothing on the allow list: everything is denied
    mcp = _all_declared(monkeypatch, "--mcp-permission-allow none")
    assert mcp.permissions.denied == ("files", "scripts", "net", "save")

    # with the allow list mutable, the application may allow what isn't denied
    mcp = _all_declared(
        monkeypatch, "--mcp-permission-allow none --mcp-mutable permission-allow"
    )
    permissions = mcp.permissions
    mcp._start()
    permissions.update(files=True, net=True)
    assert permissions.denied == ("scripts", "save")
    assert permissions.locked == ("save",)  # on the deny list, which is fixed

    # the allow list fixed, nothing can ever be allowed, even if the application
    # lets the deny list change
    monkeypatch.setenv("TRAME_ARGS", "--mcp --mcp-permission-allow none")
    server = get_server(f"test_mcp_permissions_launch_{next(_counter)}")
    server.cli.set_defaults(mcp_mutable="permission-deny")
    permissions = server.mcp.permissions
    permissions.declare("files", "Read files")
    server.mcp._start()
    permissions["files"] = True
    assert permissions.denied == ("files",)


def test_deny_all_as_the_applications_default(monkeypatch):
    """set_defaults(mcp_permission_deny="all") denies what the code doesn't
    declare explicitly, and the launch flags win over both."""
    monkeypatch.setenv("TRAME_ARGS", "--mcp --mcp-permission-allow net")
    server = get_server(f"test_mcp_permissions_launch_{next(_counter)}")
    server.cli.set_defaults(mcp_permission_deny="all")
    permissions = server.mcp.permissions
    permissions.declare("files", "Read files", allowed=True)
    permissions.declare("scripts", "Run code")
    permissions.declare("net", "Use the network")
    server.mcp._start()
    assert permissions.denied == ("scripts",)


def test_none_and_all_are_reserved(permissions):
    for name in ("none", "all"):
        with pytest.raises(ValueError, match="is reserved"):
            permissions.declare(name, "Anything")


def test_the_application_defaults(monkeypatch):
    monkeypatch.setenv(
        "TRAME_ARGS",
        "--mcp --mcp-permission-allow net "
        "--mcp-mutable permission-allow,permission-deny",
    )
    server = get_server(f"test_mcp_permissions_launch_{next(_counter)}")
    mcp = server.mcp
    permissions = mcp.permissions
    permissions.declare("files", "Read files")
    permissions.declare("scripts", "Run code", requires="files")
    permissions.declare("cloud", "Use the cloud", allowed=True)
    permissions.declare("net", "Use the network", allowed=False)
    permissions.declare("disk", "Write to disk")
    permissions["disk"] = True  # the code sets it, even to its value
    # anywhere before start: they apply then
    server.cli.set_defaults(mcp_permission_deny=["files", "cloud", "net", "disk"])
    assert permissions.denied == ()
    mcp._start()
    # files is left to the defaults, and scripts requires it; the code set cloud
    # and disk, and the launch allows net
    assert permissions.denied == ("files", "scripts")
    assert permissions.locked == ()  # both lists are mutable
    permissions["files"] = True
    assert permissions["files"] is True


@pytest.mark.asyncio
async def test_an_unknown_name_to_deny_refuses_every_call(monkeypatch, caplog):
    mcp = _launched(monkeypatch, "--mcp-permission-deny script")

    @mcp.tool
    def ping() -> str:
        return "pong"

    # Until the server starts, the application may still declare it
    assert await mcp.protocol._execute(mcp.get_tool("ping"), {}) == "pong"

    with caplog.at_level(logging.ERROR, logger="trame_server.mcp"):
        mcp._start()
    assert (
        "--mcp-permission-deny names script, which this application does not "
        "declare (it declares: files, scripts); every agent call is refused"
    ) in caplog.text
    with pytest.raises(PermissionDeniedError, match="launched denying script"):
        await mcp.protocol._execute(mcp.get_tool("ping"), {})
    reply = await mcp.protocol.handle(rpc("tools/call", {"name": "ping"}))
    assert reply["result"]["content"][0]["text"] == (
        "Agent access is refused: the application was launched denying script, "
        "which it does not declare"
    )


@pytest.mark.asyncio
async def test_an_unknown_name_to_allow_is_only_reported(monkeypatch, caplog):
    mcp = _launched(monkeypatch, "--mcp-permission-allow script")

    @mcp.tool
    def ping() -> str:
        return "pong"

    with caplog.at_level(logging.ERROR, logger="trame_server.mcp"):
        mcp._start()
    assert (
        "--mcp-permission-allow names script, which this application does not "
        "declare (it declares: files, scripts)"
    ) in caplog.text
    assert await mcp.protocol._execute(mcp.get_tool("ping"), {}) == "pong"
