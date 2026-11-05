"""The launch options of agent access: the flags ``Server.cli`` accepts
(``--mcp``, ``--mcp-transport``, ...).

:func:`add_arguments` adds the flags to an argparse parser. Like trame's other
flags, they come from the command line, or from ``TRAME_ARGS`` or
``--trame-args`` when given instead.

The settings come in layers, each winning over the ones before it:

1. trame's defaults;
2. the application's ``server.cli.set_defaults()`` for these flags
   (:func:`app_defaults`), read when the server starts, so that it can give
   them anywhere before;
3. what the application's code sets on ``server.mcp`` before the server
   starts;
4. the flags given at launch, the choice of the person running the
   application (:func:`to_launch_options`).

The flags don't depend on when they are read, so ``server.mcp`` applies them
as it is created, and the application's assignments to what they set are
ignored. Once the server runs, only what ``--mcp-mutable`` names may change,
whoever set it; by default, nothing. ``--mcp-mutable`` goes through the same
layers. See :class:`trame_server.mcp.core.MCP`.

This module doesn't know which transports exist: the caller passes them to
:func:`add_arguments`, and ``server.mcp`` checks those set otherwise.
"""

from __future__ import annotations

import argparse
from collections.abc import Collection
from dataclasses import dataclass

__all__ = [
    "ACTIVATE",
    "LAUNCH_FLAGS",
    "MUTABLE_NAMES",
    "PERMISSION_ALLOW",
    "PERMISSION_DENY",
    "SECRET",
    "TRANSPORT",
    "LaunchOptions",
    "add_arguments",
    "app_defaults",
    "checked_names",
    "mutable_names",
    "parse_boolean",
    "to_launch_options",
]

# Where argparse stores each flag (its dest), which also names it in
# server.cli.set_defaults()
_MCP = "mcp"
_MCP_TRANSPORT = "mcp_transport"
_MCP_PERMISSION_ALLOW = "mcp_permission_allow"
_MCP_PERMISSION_DENY = "mcp_permission_deny"
_MCP_MUTABLE = "mcp_mutable"
_MCP_AUTH_KEY = "mcp_auth_key"
_MCP_AUTH_KEY_FILE = "mcp_auth_key_file"
_MCP_HIDE_SECRET = "mcp_hide_secret"
_MCP_LOG = "mcp_log"

# The flags, by their dest
_FLAGS = {
    _MCP: "--mcp",
    _MCP_TRANSPORT: "--mcp-transport",
    _MCP_PERMISSION_ALLOW: "--mcp-permission-allow",
    _MCP_PERMISSION_DENY: "--mcp-permission-deny",
    _MCP_MUTABLE: "--mcp-mutable",
    _MCP_AUTH_KEY: "--mcp-auth-key",
    _MCP_AUTH_KEY_FILE: "--mcp-auth-key-file",
    _MCP_HIDE_SECRET: "--mcp-hide-secret",
    _MCP_LOG: "--mcp-log",
}

# The launch options the application may change once the server runs, each
# named after its flag without ``--mcp-`` (``activate`` for ``--mcp``)
ACTIVATE = "activate"
TRANSPORT = "transport"
PERMISSION_ALLOW = "permission-allow"
PERMISSION_DENY = "permission-deny"

#: What ``--mcp-mutable`` can name
MUTABLE_NAMES = (ACTIVATE, TRANSPORT, PERMISSION_ALLOW, PERMISSION_DENY)

#: The MCP key (``--mcp-auth-key`` or ``--mcp-auth-key-file``), which never
#: changes once the server runs
SECRET = "secret"

#: The flag setting each launch option: those of :data:`MUTABLE_NAMES`, and
#: :data:`SECRET`
LAUNCH_FLAGS = {
    ACTIVATE: _FLAGS[_MCP],
    TRANSPORT: _FLAGS[_MCP_TRANSPORT],
    PERMISSION_ALLOW: _FLAGS[_MCP_PERMISSION_ALLOW],
    PERMISSION_DENY: _FLAGS[_MCP_PERMISSION_DENY],
    SECRET: _FLAGS[_MCP_AUTH_KEY],
}

# The values that name no list item: an empty list, or every permission
NONE = "none"
ALL = "all"

# Where argparse records the flags given on the command line
_GIVEN = "_mcp_given"

_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


def parse_boolean(value) -> bool:
    """True for ``1``, ``true``, ``yes`` or ``on``, False for ``0``,
    ``false``, ``no`` or ``off``, in any case; a boolean as it is. Anything
    else raises ``ValueError``."""
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    msg = f"expected true/false, yes/no, on/off or 1/0, got {value!r}"
    raise ValueError(msg)


@dataclass(frozen=True)
class LaunchOptions:
    """The launch options from one source: the person running the application
    (:func:`to_launch_options`), or the application's defaults
    (:func:`app_defaults`). None, or no permission named, leaves the choice to
    the layers below."""

    #: ``--mcp``: agents may use the application (True) or not (False)
    enabled: bool | None = None
    #: ``--mcp-transport``: the transport names, empty for ``none``
    transports: tuple[str, ...] | None = None
    #: ``--mcp-permission-allow``: the permissions put on the allow list, or
    #: ``("none",)`` to empty it
    allowed: tuple[str, ...] = ()
    #: ``--mcp-permission-deny``: the permissions put on the deny list, or
    #: ``("all",)`` to put every permission on it
    denied: tuple[str, ...] = ()
    #: ``--mcp-auth-key``: the key itself, or ``auto`` for a random one
    secret: str | None = None
    #: ``--mcp-auth-key-file``: the path of a file holding the key, which wins
    #: over ``secret`` from the same source
    secret_file: str | None = None
    #: ``--mcp-hide-secret``: print a placeholder instead of the key
    hide_secret: bool | None = None
    #: ``--mcp-log``: log what agents call
    log: bool | None = None
    #: ``--mcp-mutable`` (:data:`MUTABLE_NAMES`)
    mutable: tuple[str, ...] | None = None

    def sets(self, name) -> bool:
        """Whether these options set ``name``: one of :data:`MUTABLE_NAMES`, or
        :data:`SECRET` (by either key flag)."""
        if name == ACTIVATE:
            return self.enabled is not None
        if name == TRANSPORT:
            return self.transports is not None
        if name == PERMISSION_ALLOW:
            return bool(self.allowed)
        if name == PERMISSION_DENY:
            return bool(self.denied)
        if name == SECRET:
            return self.secret is not None or self.secret_file is not None
        msg = f"Unknown launch option {name!r}"
        raise ValueError(msg)


def to_launch_options(args) -> LaunchOptions:
    """What the person running the application chose: the flags given at launch
    (``args``, as parsed by a parser that :func:`add_arguments` set up). ``args``
    None counts as no flag given. The key file is not read here, nor ``auto``
    resolved: ``server.mcp`` does it once."""
    return _options(
        {dest: getattr(args, dest) for dest in _given(args)},
        lambda dest: _FLAGS[dest],
    )


def app_defaults(args) -> LaunchOptions:
    """What the application set with ``server.cli.set_defaults()`` for the
    flags of :func:`add_arguments` that the command line doesn't give. Values
    are taken as the flags take them, or as Python values (a boolean, a list of
    names); a wrong one raises ``ValueError``. ``mutable`` is reported, though
    ``server.mcp`` reads them when the server starts."""
    given = _given(args)
    values = {dest: getattr(args, dest, None) for dest in _FLAGS if dest not in given}
    return _options(
        {dest: value for dest, value in values.items() if value is not None},
        lambda dest: f"server.cli.set_defaults({dest}=...)",
    )


def _given(args) -> set[str]:
    return set(getattr(args, _GIVEN, None) or ())


def _options(values, label) -> LaunchOptions:
    """LaunchOptions from ``values``, raw or parsed by the flags, keyed by the
    flags' attributes. ``label(dest)`` names where a value comes from, for the
    errors."""

    def check(dest, convert):
        try:
            return convert(values[dest])
        except ValueError as e:
            msg = f"{label(dest)}: {e}"
            raise ValueError(msg) from None

    options = {}
    if _MCP in values:
        options["enabled"] = check(_MCP, parse_boolean)
    if _MCP_TRANSPORT in values:
        transports = check(_MCP_TRANSPORT, lambda v: _alone(_names(v), NONE))
        options["transports"] = () if transports == (NONE,) else transports
    for dest, field, sentinel in (
        (_MCP_PERMISSION_ALLOW, "allowed", NONE),
        (_MCP_PERMISSION_DENY, "denied", ALL),
    ):
        if dest in values:
            options[field] = check(dest, lambda v, s=sentinel: _alone(_names(v), s))
    if _MCP_MUTABLE in values:
        options["mutable"] = check(_MCP_MUTABLE, mutable_names)
    for dest, field in (
        (_MCP_AUTH_KEY, "secret"),
        (_MCP_AUTH_KEY_FILE, "secret_file"),
    ):
        if values.get(dest):
            options[field] = str(values[dest])
    for dest, field in ((_MCP_HIDE_SECRET, "hide_secret"), (_MCP_LOG, "log")):
        if dest in values:
            options[field] = check(dest, parse_boolean)
    return LaunchOptions(**options)


def _names(value) -> tuple[str, ...]:
    """Names from a comma-separated string, or from a list of them."""
    parts = value.split(",") if isinstance(value, str) else value
    names = (n.strip() for part in parts for n in str(part).split(","))
    return tuple(dict.fromkeys(n for n in names if n))


def checked_names(value, allowed) -> tuple[str, ...]:
    """Names from a comma-separated string or a list, each one of ``allowed``,
    else ``ValueError``."""
    names = _names(value)
    unknown = [n for n in names if n not in allowed]
    if unknown:
        msg = f"unknown name {unknown[0]!r} (choose from {', '.join(allowed)})"
        raise ValueError(msg)
    return names


def _alone(names, sentinel) -> tuple[str, ...]:
    """``names``, unless they combine ``sentinel`` with others: ValueError."""
    if sentinel in names and len(names) > 1:
        msg = f"{sentinel} can't be combined with other names"
        raise ValueError(msg)
    return names


def mutable_names(value) -> tuple[str, ...]:
    """What ``--mcp-mutable`` takes (:data:`MUTABLE_NAMES`, comma-separated or a
    list), with ``none`` for nothing; else ``ValueError``."""
    names = _alone(checked_names(value, (*MUTABLE_NAMES, NONE)), NONE)
    return () if names == (NONE,) else names


def add_arguments(parser, transports: Collection[str]):
    """Add the launch options of agent access (``--mcp``, ``--mcp-transport``,
    ...) to an argparse ``parser``. ``transports`` are the names
    ``--mcp-transport`` accepts, besides ``none``."""
    _add(
        parser,
        _MCP,
        action=_Boolean,
        help="""Let agents use the application through MCP, or not (no, false,
                off or 0), in other processes and in this one. Without it, the
                application decides.""",
    )
    _add(
        parser,
        _MCP_TRANSPORT,
        action=_Names,
        convert=lambda v: checked_names(_alone(_names(v), NONE), (*transports, NONE)),
        metavar="TRANSPORT",
        help=f"""How agents outside the process connect, instead of the
                application's choice: {", ".join(transports)}, or none for
                agents in the process only. Comma-separated, repeatable.""",
    )
    _add(
        parser,
        _MCP_PERMISSION_ALLOW,
        action=_Names,
        convert=lambda v: _alone(_names(v), NONE),
        metavar="PERMISSION",
        help="""Put these permissions on the allow list, or none to empty it.
                A permission is allowed when it is on the allow list and not on
                the deny list. Comma-separated, repeatable.""",
    )
    _add(
        parser,
        _MCP_PERMISSION_DENY,
        action=_Names,
        convert=lambda v: _alone(_names(v), ALL),
        metavar="PERMISSION",
        help="""Put these permissions on the deny list, or all of them with all.
                Deny wins over --mcp-permission-allow. Comma-separated,
                repeatable.""",
    )
    _add(
        parser,
        _MCP_MUTABLE,
        action=_Names,
        convert=lambda v: _alone(checked_names(v, (*MUTABLE_NAMES, NONE)), NONE),
        metavar="NAME",
        help=f"""What the application may change once it runs:
                {", ".join(MUTABLE_NAMES)} ({ACTIVATE} is --mcp, the others the
                flag of that name), or none. Comma-separated, repeatable.
                Anything else keeps its value from start.""",
    )
    _add(
        parser,
        _MCP_AUTH_KEY,
        action=_Text,
        metavar="KEY",
        help="""Key agents in other processes must send (as a bearer token over
                HTTP). 'auto', or no key at all, generates a random one on every
                start.""",
    )
    _add(
        parser,
        _MCP_AUTH_KEY_FILE,
        action=_Text,
        metavar="PATH",
        help="""Path to a file holding the key agents must send. This takes
                precedence over '--mcp-auth-key'.""",
    )
    _add(
        parser,
        _MCP_HIDE_SECRET,
        action=_Boolean,
        help="""Do not print the MCP key in the console output (in the commands
                that connect agents), e.g. when it is logged""",
    )
    _add(
        parser,
        _MCP_LOG,
        action=_Boolean,
        help="Log what agents call, at INFO on the trame_server.mcp loggers",
    )


def _add(parser, dest, **kwargs):
    parser.add_argument(_FLAGS[dest], dest=dest, **kwargs)


class _Flag(argparse.Action):
    """A flag that records, on the parsed arguments, that it was given at
    launch, so that its value wins over the application's defaults
    (``server.cli.set_defaults()``)."""

    def __init__(self, option_strings, dest, **kwargs):
        kwargs.setdefault("default", None)
        super().__init__(option_strings, dest, **kwargs)

    @staticmethod
    def _given(namespace) -> set[str]:
        given = getattr(namespace, _GIVEN, None)
        if given is None:
            given = set()
            setattr(namespace, _GIVEN, given)
        return given

    def _store(self, namespace, value):
        self._given(namespace).add(self.dest)
        setattr(namespace, self.dest, value)


class _Boolean(_Flag):
    """A boolean flag: alone it means true, else it takes true/false, yes/no,
    on/off or 1/0."""

    def __init__(self, option_strings, dest, **kwargs):
        kwargs.setdefault("metavar", "BOOL")
        super().__init__(option_strings, dest, nargs="?", const=True, **kwargs)

    def __call__(self, parser, namespace, values, option_string=None):
        try:
            self._store(namespace, parse_boolean(values))
        except ValueError as e:
            parser.error(f"{option_string}: {e}")


class _Text(_Flag):
    def __call__(self, _parser, namespace, values, _option_string=None):
        self._store(namespace, values)


class _Names(_Flag):
    """A flag taking names, comma-separated and repeatable: the values given at
    launch add up, and replace any default. ``convert`` checks them as they are
    parsed, so that a wrong one fails like any other wrong value."""

    def __init__(self, option_strings, dest, convert=_names, **kwargs):
        super().__init__(option_strings, dest, **kwargs)
        self.convert = convert

    def __call__(self, parser, namespace, values, option_string=None):
        earlier = (
            getattr(namespace, self.dest) if self.dest in self._given(namespace) else ()
        )
        try:
            names = self.convert([*earlier, values])
        except ValueError as e:
            parser.error(f"{option_string}: {e}")
        self._store(namespace, names)
