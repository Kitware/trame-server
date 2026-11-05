"""The launch options of agent access (``trame_server.mcp.cli``): the flags,
the application's defaults, and which wins. No server is needed."""

import argparse

import pytest

from trame_server.mcp import cli
from trame_server.mcp.cli import (
    LaunchOptions,
    app_defaults,
    parse_boolean,
    to_launch_options,
)
from trame_server.mcp.core import TRANSPORTS


def new_parser(transports=TRANSPORTS):
    parser = argparse.ArgumentParser()
    cli.add_arguments(parser, transports)
    return parser


def parse(*argv, parser=None):
    return (parser or new_parser()).parse_known_args(list(argv))[0]


def fails(capsys, *argv, parser=None):
    """The error argparse prints for ``argv``."""
    with pytest.raises(SystemExit):
        (parser or new_parser()).parse_known_args(list(argv))
    return capsys.readouterr().err


def test_booleans():
    for value in (True, "1", "true", "Yes", " ON "):
        assert parse_boolean(value) is True
    for value in (False, "0", "false", "No", "off"):
        assert parse_boolean(value) is False
    for value in ("", "maybe", "2", None):
        with pytest.raises(ValueError, match="expected true/false"):
            parse_boolean(value)


def test_the_mcp_flag(capsys):
    def enabled(*argv):
        return to_launch_options(parse(*argv)).enabled

    assert enabled() is None  # the application decides
    assert enabled("--mcp") is True
    for value in ("true", "yes", "on", "1"):
        assert enabled("--mcp", value) is True
    for value in ("false", "no", "off", "0"):
        assert enabled("--mcp", value) is False
    assert enabled("--mcp=no") is False
    assert enabled("--mcp", "--mcp-log") is True  # alone before another flag
    assert "--mcp: expected true/false" in fails(capsys, "--mcp", "data.vti")


def test_the_transport_flag(capsys):
    def transports(*argv):
        return parse(*argv).mcp_transport

    # comma-separated and repeatable
    assert transports("--mcp-transport", "none") == ("none",)
    assert transports("--mcp-transport", "http,http") == ("http",)
    assert transports("--mcp-transport", "http", "--mcp-transport", "http") == ("http",)
    assert transports("--mcp-transport=http") == ("http",)

    # wrong values fail as they are parsed, like any other wrong value
    for argv, error in [
        (["--mcp-transport", "stdoi"], "unknown name 'stdoi' (choose from http"),
        (["--mcp-transport", "none,http"], "none can't be combined with other names"),
        (["--mcp-transport", "http", "--mcp-transport", "none"], "can't be combined"),
    ]:
        assert error in fails(capsys, *argv)


def test_the_caller_names_the_transports(capsys):
    parser = new_parser(("http", "stdio"))
    assert parse("--mcp-transport", "stdio,http", parser=parser).mcp_transport == (
        "stdio",
        "http",
    )
    assert "(choose from http, stdio, none)" in fails(
        capsys, "--mcp-transport", "ws", parser=parser
    )
    help_text = " ".join(parser.format_help().split())
    assert "http, stdio, or none" in help_text


def test_the_permission_flags(capsys):
    options = to_launch_options(
        parse(
            "--mcp-permission-allow",
            "files, net",
            "--mcp-permission-deny",
            "scripts",
            "--mcp-permission-allow",
            "cloud",
        ),
    )
    assert (options.allowed, options.denied) == (
        ("files", "net", "cloud"),
        ("scripts",),
    )
    # a name may be on both lists: server.mcp denies it
    options = to_launch_options(
        parse("--mcp-permission-allow", "a,b", "--mcp-permission-deny", "b")
    )
    assert (options.allowed, options.denied) == (("a", "b"), ("b",))
    assert not capsys.readouterr().err


def test_the_list_sentinels(capsys):
    options = to_launch_options(
        parse(
            "--mcp-permission-allow",
            "none",
            "--mcp-permission-deny",
            "all",
            "--mcp-mutable",
            "none",
        )
    )
    assert (options.allowed, options.denied, options.mutable) == (
        ("none",),
        ("all",),
        (),
    )
    assert to_launch_options(parse("--mcp-mutable=")).mutable == ()  # also empty
    # a sentinel stands alone, whichever comes first
    for argv, error in [
        (["--mcp-permission-allow", "none,files"], "none can't be combined"),
        (
            ["--mcp-permission-allow", "files", "--mcp-permission-allow", "none"],
            "none can't be combined",
        ),
        (["--mcp-permission-deny", "all,files"], "all can't be combined"),
        (["--mcp-mutable", "none,activate"], "none can't be combined"),
    ]:
        assert error in fails(capsys, *argv)
    # all only means something to the deny list, none to the allow list
    options = to_launch_options(parse("--mcp-permission-deny", "none"))
    assert options.denied == ("none",)


def test_the_mutable_flag(capsys):
    def mutable(*argv):
        return parse(*argv).mcp_mutable

    assert mutable() is None
    assert mutable("--mcp-mutable", "activate,permission-deny") == (
        "activate",
        "permission-deny",
    )
    assert mutable(
        "--mcp-mutable", "transport", "--mcp-mutable", "permission-allow"
    ) == (
        "transport",
        "permission-allow",
    )
    assert mutable("--mcp-mutable", "none") == ("none",)  # read as nothing

    # names are explicit: a bare flag or a wrong name fails
    for argv, error in [
        (["--mcp-mutable"], "expected one argument"),
        (["--mcp-mutable", "all"], "unknown name 'all' (choose from activate"),
        (["--mcp-mutable", "deny"], "unknown name 'deny'"),
        (["--mcp-mutable", "secret"], "unknown name 'secret'"),
    ]:
        assert error in fails(capsys, *argv)


def test_nothing_given_leaves_every_choice_to_the_application():
    assert to_launch_options(None) == LaunchOptions()
    assert to_launch_options(parse()) == LaunchOptions()
    assert app_defaults(parse()) == LaunchOptions()
    assert LaunchOptions() == LaunchOptions(
        enabled=None,
        transports=None,
        allowed=(),
        denied=(),
        secret=None,
        secret_file=None,
        hide_secret=None,
        log=None,
        mutable=None,
    )


def test_the_flags():
    args = parse(
        "--mcp",
        "--mcp-transport",
        "http",
        "--mcp-permission-allow",
        "files",
        "--mcp-permission-deny",
        "scripts",
        "--mcp-auth-key",
        "k3y",
        "--mcp-auth-key-file",
        "/run/key",
        "--mcp-hide-secret",
        "--mcp-log",
        "no",
        "--mcp-mutable",
        "activate,permission-deny",
    )
    assert to_launch_options(args) == LaunchOptions(
        enabled=True,
        transports=("http",),
        allowed=("files",),
        denied=("scripts",),
        secret="k3y",
        secret_file="/run/key",
        hide_secret=True,
        log=False,
        mutable=("activate", "permission-deny"),
    )
    help_text = new_parser().format_help()
    assert "--no-mcp" not in help_text
    assert "--mcp-deny" not in help_text


def test_the_application_defaults(capsys):
    parser = new_parser()
    parser.set_defaults(
        mcp=True,
        mcp_transport="none",
        mcp_permission_allow=["files"],
        mcp_permission_deny="net,cloud",
        mcp_mutable=("activate",),
        mcp_auth_key="from-app",
        mcp_log="yes",
    )
    args = parse(parser=parser)
    # defaults, not the choice of the person running the application
    assert app_defaults(args) == LaunchOptions(
        enabled=True,
        transports=(),
        allowed=("files",),
        denied=("net", "cloud"),
        secret="from-app",
        log=True,
        mutable=("activate",),
    )
    assert to_launch_options(args) == LaunchOptions()

    # the command line replaces them, and they no longer count as defaults
    args = parse(
        "--mcp", "no", "--mcp-transport", "http", "--mcp-mutable", "none", parser=parser
    )
    assert to_launch_options(args) == LaunchOptions(
        enabled=False, transports=("http",), mutable=()
    )
    assert app_defaults(args) == LaunchOptions(
        allowed=("files",),
        denied=("net", "cloud"),
        secret="from-app",
        log=True,
    )

    # wrong defaults name themselves
    parser.set_defaults(mcp_transport=["none", "http"])
    with pytest.raises(ValueError, match=r"set_defaults\(mcp_transport=...\): none"):
        app_defaults(parse(parser=parser))
    assert not capsys.readouterr().err


def test_what_the_launch_options_set():
    nothing = LaunchOptions()
    for name in (*cli.MUTABLE_NAMES, "secret"):
        assert not nothing.sets(name)
    assert LaunchOptions(enabled=False).sets("activate")
    assert LaunchOptions(transports=()).sets("transport")
    assert LaunchOptions(allowed=("files",)).sets("permission-allow")
    assert LaunchOptions(denied=("files",)).sets("permission-deny")
    assert LaunchOptions(secret="k3y").sets("secret")
    assert LaunchOptions(secret_file="/run/key").sets("secret")
    with pytest.raises(ValueError, match="Unknown launch option 'enabled'"):
        nothing.sets("enabled")
