"""The MCP server of a trame server: ``server.mcp``."""

from __future__ import annotations

import inspect
import logging
import re
from dataclasses import dataclass, field

from trame_common.obj.mcp import permission_names

from trame_server import auth
from trame_server.mcp import cli
from trame_server.mcp.client import MCPClient
from trame_server.mcp.endpoint import HTTP, HTTPTransport
from trame_server.mcp.objects import OBJECT_TOOLS, ObjectLayer
from trame_server.mcp.permissions import Permissions
from trame_server.mcp.protocol import READ_ONLY_HINT, MCPProtocol
from trame_server.mcp.schema import (
    check_progress,
    docstring,
    function_input_schema,
    parameter_hints,
    type_to_schema,
)
from trame_server.mcp.typeinfo import tool_reference_schema
from trame_server.utils import share

logger = logging.getLogger(__name__)

__all__ = ["MCP", "MCPDisabledError"]

# How agents outside the process can connect (mcp.transports, and the names
# --mcp-transport accepts)
TRANSPORTS = (HTTP,)
DEFAULT_TRANSPORTS = (HTTP,)

# Claude Code rejects a tool whose full name mcp__<server>__<tool> is longer
MAX_FULL_TOOL_NAME = 64
# What the MCP spec allows in a tool name
TOOL_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")

LIVE_APP_INSTRUCTIONS = (
    "A live trame app, shared with its users: they see your changes at once."
)


# What each launch option sets, for the messages
_LAUNCH_OPTIONS = {
    cli.ACTIVATE: "agent access",
    cli.TRANSPORT: "the transports",
    cli.SECRET: "the MCP key",
}


def may_serve_http_at_start(args):
    """Whether agents in other processes may ever connect in a run that starts
    without ``server.mcp``: from the launch flags in ``args``, then
    ``server.cli.set_defaults()``, then trame's defaults."""
    launch, defaults = cli.to_launch_options(args), cli.app_defaults(args)
    return _may_serve_http(
        _first_set(launch.enabled, defaults.enabled, default=False),
        _first_set(launch.transports, defaults.transports, default=DEFAULT_TRANSPORTS),
        _first_set(launch.mutable, defaults.mutable, default=()),
    )


def _first_set(*values, default):
    """The first of ``values`` that isn't None, from the layer that wins."""
    return next((v for v in values if v is not None), default)


def _may_serve_http(enabled, transports, mutable):
    """Whether agents in other processes may ever connect: access and the HTTP
    transport are on, or may be turned on (``mutable``)."""
    return (enabled or cli.ACTIVATE in mutable) and (
        HTTP in transports or cli.TRANSPORT in mutable
    )


def _log_calls():
    """``--mcp-log``: like wslink's ``--debug``, this only sets a level, at INFO
    on the ``trame_server.mcp`` loggers; the handlers are the application's."""
    package = logging.getLogger(__package__)
    if package.getEffectiveLevel() > logging.INFO:
        package.setLevel(logging.INFO)


def _read_secret(options):
    """The key ``options`` give: the file's content, which wins, a random one for
    ``auto``, or the key itself. Read once, as the WebSocket's."""
    secret = auth.resolve_secret(options.secret, options.secret_file)
    if not secret:
        msg = f"The MCP key file {options.secret_file!r} is empty"
        raise ValueError(msg)
    return secret


class MCPDisabledError(PermissionError):
    """Raised for a call made while ``mcp.enabled`` is False."""


@dataclass
class ToolEntry:
    name: str
    description: str
    fn: object
    input_schema: dict | None = None  # None: derived from fn's signature
    annotations: dict | None = None
    concurrent: bool = False  # runs without the call lock
    requires: tuple = ()  # permission names (mcp.permissions)
    cached_schema: tuple = field(default=(None, None), repr=False)


@dataclass
class ResourceEntry:
    uri: str
    name: str
    description: str | None
    mime_type: str | None
    fn: object


@dataclass
class PromptEntry:
    name: str
    description: str | None
    arguments: list
    fn: object


def _tool_annotations(read_only, annotations):
    result = dict(annotations or {})
    if read_only:
        result[READ_ONLY_HINT] = True
    return result or None


def _check_transports(names):
    unknown = [n for n in names if n not in TRANSPORTS]
    if unknown:
        msg = (
            f"Unknown MCP transport {unknown[0]!r}; available: {', '.join(TRANSPORTS)} "
            f"(an empty list serves agents in the process only)"
        )
        raise ValueError(msg)
    return tuple(dict.fromkeys(names))


@dataclass
class _MCPShared:
    """The values every server's MCP sees, shared like ``State``'s status. Values
    that must be the same for a root server and its child servers go here, since
    a plain attribute can't be shared by reference."""

    name: str | None = None
    enabled: bool = False
    transports: tuple[str, ...] = DEFAULT_TRANSPORTS
    concurrent_calls: bool = False
    structured_content: bool = False
    max_response_tokens: int = 8000
    instructions: str | None = None
    # What the person running the application chose (the launch flags)
    launch_options: cli.LaunchOptions = field(default_factory=cli.LaunchOptions)
    # The options the application assigned in its code before the server started,
    # which server.cli.set_defaults() then leaves alone
    assigned: set = field(default_factory=set)
    # What may change once the server runs (--mcp-mutable, through the layers):
    # the application's code's choice before start, and the result after
    mutable_in_code: tuple[str, ...] | None = None
    mutable: tuple[str, ...] = ()
    hide_secret: bool = False  # --mcp-hide-secret
    started: bool = False  # the server bound its port
    ready: bool = False  # the server is ready


class MCP:
    """The MCP server of a trame server, created on first access to
    ``server.mcp``. There is one MCP server per root server: a child server's
    ``server.mcp`` is built on its parent's and shares everything with it, as
    its state and controller do, except its translator. The names it exposes
    objects under go through it, as its state keys do.

    It serves what the application declares: first-class tools, resources
    and prompts (``@server.mcp.tool``, ``server.mcp.resource(uri)``,
    ``@server.mcp.prompt``), and objects through the six ``object_*`` tools.
    Objects are the components and models whose class declares something,
    reached from the names the application exposes, and the ``state`` object.
    Nothing is served until access is on (:attr:`enabled`): in the
    application's code, or at launch with ``--mcp``.

    Agents outside the process connect through ``transports``: HTTP by
    default, on the trame web server's port, with its options on ``http``.
    Agents inside the process, such as an assistant built into the
    application, use ``client()``.

    Every option is a settable attribute, and ``configure()`` sets several at
    once. What the application sets is a default: the launch flags (``--mcp``,
    ``--mcp-transport``, ``--mcp-auth-key``, ``--mcp-permission-allow``, ...)
    win over it, and hold for the whole run,
    except what ``--mcp-mutable`` names, which the application may change once
    the server runs (:attr:`locked`). See :mod:`trame_server.mcp.cli`.
    """

    def __init__(self, server, internal=None):
        """``internal`` is the parent server's MCP, for a child server's, as for
        its ``State`` and ``Controller``."""
        self._server = server.root_server
        self._translator = server.translator
        self._shared = share(internal, "_shared", _MCPShared())
        self._tools: dict[str, ToolEntry] = share(internal, "_tools", {})
        self._resources: dict[str, ResourceEntry] = share(internal, "_resources", {})
        self._prompts: dict[str, PromptEntry] = share(internal, "_prompts", {})
        self._permissions = share(internal, "_permissions", Permissions())
        self._http = share(internal, "_http", HTTPTransport(self))
        self._objects = share(internal, "_objects", ObjectLayer(self))
        self._protocol = share(internal, "_protocol", MCPProtocol(self))
        if internal is not None:
            return

        self._apply_launch_options()
        if self._server._mcp_bound:  # created once the server was already up
            self._start()
            if self._server.running:
                self._on_ready()

    # -------------------------------------------------------------------------
    # Life cycle (driven by the trame server)
    # -------------------------------------------------------------------------

    def _start(self):
        """Called when the server binds its port. The application's defaults from
        ``server.cli.set_defaults()`` apply then, and from then on, the
        application may change only what :attr:`mutable` names."""
        defaults = self._app_defaults()
        self._shared.started = True
        self._permissions._start(defaults, self._shared.mutable)
        self._objects.start()
        for entry in self._tools.values():
            unknown = [n for n in entry.requires if n not in self._permissions]
            if unknown:
                logger.warning(
                    "Tool %s requires undeclared permissions %s; it is never offered",
                    entry.name,
                    unknown,
                )
            self._check_length(entry.name, warn=True)
        self._http._start()

    def _may_serve_http(self):
        """Whether agents in other processes may ever connect in this run: access
        and the HTTP transport are on, or may be turned on."""
        shared = self._shared
        return _may_serve_http(shared.enabled, shared.transports, shared.mutable)

    def _on_ready(self):
        self._shared.ready = True
        self._objects.audit()
        self._http._on_ready()

    # -------------------------------------------------------------------------
    # Launch options
    # -------------------------------------------------------------------------

    @staticmethod
    def add_arguments(parser):
        """Add the launch options of agent access (``--mcp``, ``--mcp-transport``,
        ...) to an argparse ``parser`` (:func:`trame_server.mcp.cli.add_arguments`).
        ``Server.cli`` calls it."""
        cli.add_arguments(parser, TRANSPORTS)

    def _apply_launch_options(self):
        """Apply what the person running the application chose with the launch flags
        (``Server.cli``, see :mod:`trame_server.mcp.cli`):
        ``enabled``, ``transports``, the key agents must send (``http.secret``),
        the permissions, the call log and whether the key is printed. They don't
        depend on when they are read, so they apply as ``server.mcp`` is created:
        what it reports during setup is already what they chose.

        They win over the application's own values, which it assigns in code
        (before the server starts, :attr:`MCP._shared.assigned`), or gives with
        ``server.cli.set_defaults()`` (:meth:`_app_defaults`, when it starts).
        """
        args, _ = self._server.cli.parse_known_args()
        launch = self._shared.launch_options = cli.to_launch_options(args)
        if launch.enabled is not None:
            self._shared.enabled = launch.enabled
        if launch.transports is not None:
            self._shared.transports = _check_transports(launch.transports)
        if launch.sets(cli.SECRET):
            self._http._secret = _read_secret(launch)
        self._shared.hide_secret = bool(launch.hide_secret)
        if launch.log:
            _log_calls()
        self._permissions._at_launch(launch)

    def _app_defaults(self):
        """Apply the application's defaults given with ``server.cli.set_defaults()``,
        read when the server starts so that the application may give them anywhere
        before. They only fill in what neither the launch options nor the
        application's code set, and are returned for the permissions. What may
        change from then on (:attr:`mutable`) is settled too."""
        args, _ = self._server.cli.parse_known_args()
        defaults = cli.app_defaults(args)
        shared = self._shared
        launch = shared.launch_options
        shared.mutable = _first_set(
            launch.mutable, shared.mutable_in_code, defaults.mutable, default=()
        )

        def unset(name):
            return not launch.sets(name) and name not in shared.assigned

        if defaults.enabled is not None and unset(cli.ACTIVATE):
            shared.enabled = defaults.enabled
        if defaults.transports is not None and unset(cli.TRANSPORT):
            shared.transports = _check_transports(defaults.transports)
        if defaults.sets(cli.SECRET) and unset(cli.SECRET):
            self._http._secret = _read_secret(defaults)
        if launch.hide_secret is None and defaults.hide_secret:
            shared.hide_secret = True
        if launch.log is None and defaults.log:
            _log_calls()
        return defaults

    def _app_assigns(self, name, unchanged=False):
        """Whether the application's assignment to ``name`` (``activate``,
        ``transport`` or ``secret``) applies, ``unchanged`` when it is the current
        value. Before the server starts, an assignment gives the application's own
        value, unless a launch flag sets it; ``server.cli.set_defaults()`` leaves it
        alone. Once the server runs, only what :attr:`mutable` names may change,
        whoever set it."""
        shared = self._shared
        what, flag = _LAUNCH_OPTIONS[name], cli.LAUNCH_FLAGS[name]
        if shared.started:
            if name in shared.mutable:
                return not unchanged
            reason = "it can't change while the server runs" + (
                f" (mcp.mutable doesn't name {name})"
                if name in cli.MUTABLE_NAMES
                else ""
            )
        elif shared.launch_options.sets(name):
            reason = f"set at launch ({flag})"
        else:
            shared.assigned.add(name)
            return not unchanged
        if not unchanged:
            logger.info("Ignoring the application's change to %s: %s", what, reason)
        return False

    # -------------------------------------------------------------------------
    # Options
    # -------------------------------------------------------------------------

    def configure(
        self,
        *,
        name=None,
        enabled=None,
        transports=None,
        concurrent_calls=None,
        structured_content=None,
        instructions=None,
        max_response_tokens=None,
        mutable=None,
    ):
        """Set several options at once; an option left as None is unchanged. This
        is the same as assigning the attributes one by one. The HTTP transport's
        options are set with ``http.configure()``."""
        options = {
            "name": name,
            "enabled": enabled,
            "transports": transports,
            "mutable": mutable,
            "concurrent_calls": concurrent_calls,
            "structured_content": structured_content,
            "instructions": instructions,
            "max_response_tokens": max_response_tokens,
        }
        for key, value in options.items():
            if value is not None:
                setattr(self, key, value)

    @property
    def server(self):
        """The trame server this MCP server belongs to (a root server)."""
        return self._server

    @property
    def protocol(self):
        return self._protocol

    @property
    def name(self):
        """The name reported to clients and used in the connection commands
        (default: the trame server's name)."""
        return self._shared.name or self._server.name

    @name.setter
    def name(self, value):
        self._shared.name = value

    @property
    def enabled(self):
        """Whether agents can use what the application declares (default False).

        This is the one switch for agent access, whichever way agents connect.
        While it is False, every call is refused and the HTTP endpoint answers
        503. ``--mcp`` sets it for the whole run; with
        ``--mcp-mutable activate``, the application may change it once the
        server runs (``"activate"`` leaves :attr:`locked`). Without them, it is
        the application's choice at any time.
        """
        return self._shared.enabled

    @enabled.setter
    def enabled(self, value):
        if not self._app_assigns(cli.ACTIVATE, bool(value) == self._shared.enabled):
            return
        self._shared.enabled = bool(value)
        if self._shared.enabled:
            self._http._announce()

    @property
    def locked(self):
        """The names of the options the application cannot change now:
        ``activate`` (:attr:`enabled`), ``transport`` (:attr:`transports`),
        ``permission-allow`` and ``permission-deny`` (the permission lists, see
        ``permissions.locked``). Before the server starts, those a launch flag
        sets; once it runs, those :attr:`mutable` doesn't name. Assignments to a
        locked option are ignored, so a UI should disable its switches."""
        shared = self._shared
        if shared.started:
            return tuple(n for n in cli.MUTABLE_NAMES if n not in shared.mutable)
        launch = shared.launch_options
        return tuple(n for n in cli.MUTABLE_NAMES if launch.sets(n))

    @property
    def mutable(self):
        """What the application may change once the server runs (default
        nothing): names among ``activate`` (:attr:`enabled`), ``transport``
        (:attr:`transports`), ``permission-allow`` and ``permission-deny`` (the
        permission lists). Everything else keeps its value from start, whoever
        set it. ``--mcp-mutable`` wins over this, which wins over
        ``server.cli.set_defaults(mcp_mutable=...)``. It is settled when the
        server starts, and can't change after."""
        shared = self._shared
        if shared.started:
            return shared.mutable
        launch = shared.launch_options
        if launch.mutable is not None:
            return launch.mutable
        return shared.mutable_in_code or ()

    @mutable.setter
    def mutable(self, value):
        if self._shared.started:
            msg = "MCP 'mutable' cannot change once the server has started"
            raise RuntimeError(msg)
        names = cli.mutable_names(value)
        if self._shared.launch_options.mutable is not None:
            logger.info(
                "What may change is set at launch (--mcp-mutable); the "
                "application's value is ignored"
            )
            return
        self._shared.mutable_in_code = names

    @property
    def transports(self):
        """How agents outside the process connect (default ``("http",)``): a tuple
        of transport names, empty when only agents inside the process may connect.

        While ``"http"`` is left out, the HTTP endpoint answers 503.
        ``--mcp-transport`` sets it for the whole run;
        with ``--mcp-mutable transport``, the application may change it once the
        server runs. Without them, it is the application's choice at any time.
        """
        return self._shared.transports

    @transports.setter
    def transports(self, value):
        names = _check_transports((value,) if isinstance(value, str) else value)
        if not self._app_assigns(cli.TRANSPORT, names == self._shared.transports):
            return
        self._shared.transports = names
        if HTTP in names:
            self._http._announce()

    def client(self, name="in-process"):
        """A client for an agent inside the application's process
        (:class:`MCPClient`). It lists and calls what agents may use, without a
        transport but under the same rules (``enabled``, permissions). ``name``
        identifies it in the call log."""
        return MCPClient(self, name)

    @property
    def http(self):
        """The HTTP transport's options (:class:`HTTPTransport`): ``path``,
        ``secret``, ``allowed_origins`` and the read-only ``url``."""
        return self._http

    @property
    def permissions(self):
        """The permissions: capabilities that the people running the application can
        allow or withhold. ``declare()`` each one, then name the permissions that
        a tool, method, property or constructor needs with ``requires=``.
        ``--mcp-permission-allow`` and ``--mcp-permission-deny`` set them for the
        whole run, unless ``--mcp-mutable`` names them (``permissions.locked``)."""
        return self._permissions

    @property
    def concurrent_calls(self):
        """When False (default), agent calls run one at a time, except those
        declared with ``concurrent=True``. When True, every call may run
        while others are in progress."""
        return self._shared.concurrent_calls

    @concurrent_calls.setter
    def concurrent_calls(self, value):
        self._shared.concurrent_calls = bool(value)

    @property
    def structured_content(self):
        """Whether to also send a tool's dict result as ``structuredContent``
        (default False). The result is always sent as compact JSON text too."""
        return self._shared.structured_content

    @structured_content.setter
    def structured_content(self, value):
        self._shared.structured_content = bool(value)

    @property
    def max_response_tokens(self):
        """The maximum size of a reply from the ``object_*`` tools, in tokens of
        about 4 characters (default 8000). A reply cut to fit says how to get the
        rest."""
        return self._shared.max_response_tokens

    @max_response_tokens.setter
    def max_response_tokens(self, value):
        if not isinstance(value, int) or value < 500:
            msg = (
                f"max_response_tokens must be an integer of at least 500, got {value!r}"
            )
            raise ValueError(msg)
        self._shared.max_response_tokens = value

    @property
    def instructions(self):
        """Text sent to agents when they connect, ahead of the overview trame
        generates from what the application exposes (default None)."""
        return self._shared.instructions

    @instructions.setter
    def instructions(self, value):
        self._shared.instructions = value

    def _agent_instructions(self):
        """What clients receive as ``instructions``: the application's own
        text, then a generated overview."""
        lines = [LIVE_APP_INSTRUCTIONS, *self._objects.instructions()]
        denied = self._permissions.denied
        if denied:
            names = ", ".join(
                f"{n} ({self._permissions.description(n)})" for n in denied
            )
            lines.append(
                f"Turned off in this application: {names}. What needs them is not "
                f"offered, and calls to it are refused."
            )
        overview = "\n".join(lines)
        if self.instructions:
            return f"{self.instructions.strip()}\n\n{overview}"
        return overview

    def _check_enabled(self):
        if not self._shared.enabled:
            msg = "MCP access is currently disabled by the application"
            raise MCPDisabledError(msg)
        self._permissions._check_launch()

    # -------------------------------------------------------------------------
    # First-class tools, resources and prompts
    # -------------------------------------------------------------------------

    def tool(
        self,
        fn=None,
        *,
        name=None,
        description=None,
        read_only=False,
        annotations=None,
        concurrent=False,
        requires=None,
    ):
        """Make a function, or a bound method, a tool. Use it as a decorator or call
        it: ``server.mcp.tool(self.screenshot)``.

        The type hints give the input schema. ``Annotated[T, "description",
        {json-schema}]`` adds a description and constraints, and a parameter
        typed with a component or model class takes that object's id or name.
        Results: a ``str`` is sent as text, an ``Image`` as an image (a list of
        them as several), and anything else as compact JSON text (``null`` for
        None).

        :param name: the tool name (default: the function's).
        :param description: the text agents read (default: the docstring).
        :param read_only: True when it changes nothing (``readOnlyHint``).
        :param annotations: extra MCP tool annotations.
        :param concurrent: True to let it run while other agent calls are in
            progress.
        :param requires: the permission, or list of permissions, that a call
            needs.
        """

        def decorate(f):
            self._add_tool(
                f,
                name=name,
                description=description,
                annotations=_tool_annotations(read_only, annotations),
                concurrent=concurrent,
                requires=requires,
            )
            return f

        if fn is None:
            return decorate
        return decorate(fn)

    def resource(self, uri, *, name=None, description=None, mime_type=None):
        """Serve what a function returns as the resource ``uri``. This returns a
        decorator; for a method, call it as
        ``server.mcp.resource(uri)(self.guide)``."""

        def decorate(f):
            self._add_resource(
                f, uri=uri, name=name, description=description, mime_type=mime_type
            )
            return f

        return decorate

    def prompt(self, fn=None, *, name=None, description=None):
        """Make a function, or a bound method, a prompt. Use it as a decorator or
        call it."""

        def decorate(f):
            self._add_prompt(f, name=name, description=description)
            return f

        if fn is None:
            return decorate
        return decorate(fn)

    def _check_length(self, tool_name, warn=False):
        full = f"mcp__{self.name}__{tool_name}"
        if len(full) <= MAX_FULL_TOOL_NAME:
            return
        msg = (
            f"Tool {tool_name!r}: its full name {full!r} has {len(full)} characters; "
            f"clients such as Claude Code reject more than {MAX_FULL_TOOL_NAME}. "
            f"Shorten the tool name or mcp.name"
        )
        if warn:
            logger.warning(msg)
            return
        raise ValueError(msg)

    def _add_tool(
        self,
        fn,
        name=None,
        description=None,
        annotations=None,
        concurrent=False,
        requires=None,
    ):
        tool_name = name or fn.__name__
        if tool_name in OBJECT_TOOLS:
            msg = f"{tool_name!r} is the name of a built-in object tool; choose another"
            raise ValueError(msg)
        if tool_name in self._tools:
            msg = f"A tool named {tool_name!r} is already registered"
            raise ValueError(msg)
        if not isinstance(tool_name, str) or not TOOL_NAME.match(tool_name):
            msg = f"A tool name is 1-128 of A-Z a-z 0-9 _ - (and .), got {tool_name!r}"
            raise ValueError(msg)
        if "." in tool_name:
            logger.warning(
                "Tool %r: OpenAI-style function calling rejects dots in names",
                tool_name,
            )
        self._check_length(tool_name)
        check_progress(fn, f"Tool {tool_name!r}")
        self._tools[tool_name] = ToolEntry(
            name=tool_name,
            description=description or docstring(fn) or "",
            fn=fn,
            annotations=annotations,
            concurrent=bool(concurrent),
            requires=permission_names(requires),
        )

    def _add_builtin_tool(
        self, fn, name, description, annotations=None, concurrent=False
    ):
        """Add a built-in tool, whose input schema comes from ``fn``'s signature."""
        self._tools[name] = ToolEntry(
            name=name,
            description=description,
            fn=fn,
            input_schema=function_input_schema(fn),
            annotations=annotations,
            concurrent=concurrent,
        )

    def _input_schema(self, entry):
        """The tool's input schema. A schema derived from the signature names object
        types, so it is computed again whenever they may have changed."""
        if entry.input_schema is not None:
            return entry.input_schema
        from trame_common.obj.mcp import options_version  # noqa: PLC0415

        version = options_version()
        cached_version, schema = entry.cached_schema
        if cached_version != version:
            schema = function_input_schema(entry.fn, ref=tool_reference_schema)
            entry.cached_schema = (version, schema)
        return schema

    def _add_resource(self, fn, uri, name=None, description=None, mime_type=None):
        if uri in self._resources:
            msg = f"A resource with uri {uri!r} is already registered"
            raise ValueError(msg)
        self._resources[uri] = ResourceEntry(
            uri=uri,
            name=name or fn.__name__,
            description=description or docstring(fn),
            mime_type=mime_type,
            fn=fn,
        )

    def _add_prompt(self, fn, name=None, description=None):
        prompt_name = name or fn.__name__
        if prompt_name in self._prompts:
            msg = f"A prompt named {prompt_name!r} is already registered"
            raise ValueError(msg)

        hints = parameter_hints(fn)
        arguments = []
        for pname, param in inspect.signature(fn).parameters.items():
            if pname == "self" or param.kind in (
                inspect.Parameter.VAR_POSITIONAL,
                inspect.Parameter.VAR_KEYWORD,
            ):
                continue
            argument = {
                "name": pname,
                "required": param.default is inspect.Parameter.empty,
            }
            # Annotated[str, "description"], as for tool parameters
            argument_description = type_to_schema(hints.get(pname)).get("description")
            if argument_description:
                argument["description"] = argument_description
            arguments.append(argument)
        self._prompts[prompt_name] = PromptEntry(
            name=prompt_name,
            description=description or docstring(fn),
            arguments=arguments,
            fn=fn,
        )

    def list_tools(self):
        """The tools offered to agents: those whose permissions are all allowed.
        ``get_tool`` finds the other tools too, so that a call to one of them is
        refused with the reason."""
        return [t for t in self._tools.values() if self._permissions.allows(t.requires)]

    def get_tool(self, name):
        return self._tools.get(name)

    def list_resources(self):
        return list(self._resources.values())

    def get_resource(self, uri):
        return self._resources.get(uri)

    def list_prompts(self):
        return list(self._prompts.values())

    def get_prompt(self, name):
        return self._prompts.get(name)

    # -------------------------------------------------------------------------
    # Objects
    # -------------------------------------------------------------------------

    def expose_object(self, source, name, *, description=None, read_only=False):
        """Expose an object to agents under ``name``.

        :param source: a component or model, or a function that returns one (or
            None). trame calls the function on every agent request, so
            ``lambda: self.active`` follows reassignment. A name holds a
            component weakly and a model strongly.
        :param name: must start with a letter or an underscore, and ``state`` is
            reserved. A name that already exposes something else must be
            withdrawn first, while exposing the same source again updates its
            options. Like a state key, the name goes through the server's
            translator: on a child server with the prefix ``left_``, agents see
            ``left_viewer`` for ``viewer``.
        :param description: what this object is for in the application. Agents
            read it next to the name; the class already says what the type is.
        :param read_only: agents can call only ``read_only`` methods, and write
            no property, of what they reach only this way. Reached by id, an
            object is read-only too, unless a writable name (or a function's
            result under one), or a property of a writable object, also reaches
            it.
        """
        self._objects.expose(source, self._translate(name), description, read_only)

    def unexpose_object(self, name):
        """Withdraw a name given with :meth:`expose_object`."""
        self._objects.unexpose(self._translate(name))

    def _translate(self, name):
        return self._translator.translate_key(name)

    def describe(self, cls):
        """What agents currently see of ``cls``, as ``object_types`` shows it, or
        None when it is hidden. Pass ``"State"`` for the state object."""
        return self._objects.describe_class(cls)

    def _remove_object(self, obj):
        """Withdraw every name exposing ``obj``."""
        self._objects.remove(obj)

    def _add_component_tools(self, component):
        """Add the tools, resources and prompts that a newly built component marks
        (``@mcp.tool``, ``@mcp.resource``, ``@mcp.prompt``): all of them, or none
        when one cannot be added."""
        from trame_common.obj.mcp import (  # noqa: PLC0415
            PROMPT_MARKER,
            RESOURCE_MARKER,
            TOOL_MARKER,
            first_class_members,
        )

        cls = type(component)
        added = []
        try:
            for attr, marker, options in first_class_members(cls):
                fn = getattr(component, attr)
                if marker == TOOL_MARKER:
                    key = options["name"] or attr
                    self._check_free(self._tools, key, "tool", cls)
                    self._add_tool(
                        fn,
                        name=options["name"],
                        description=options["description"],
                        annotations=_tool_annotations(
                            options["read_only"], options["annotations"]
                        ),
                        concurrent=options["concurrent"],
                        requires=options["requires"],
                    )
                    added.append((self._tools, key))
                elif marker == RESOURCE_MARKER:
                    key = options["uri"]
                    self._check_free(self._resources, key, "resource", cls)
                    self._add_resource(fn, **options)
                    added.append((self._resources, key))
                elif marker == PROMPT_MARKER:
                    key = options["name"] or attr
                    self._check_free(self._prompts, key, "prompt", cls)
                    self._add_prompt(fn, **options)
                    added.append((self._prompts, key))
        except Exception:
            for registry, key in added:
                del registry[key]
            raise

    @staticmethod
    def _check_free(registry, key, item_type, cls):
        entry = registry.get(key)
        owner = getattr(getattr(entry, "fn", None), "__self__", None)
        if entry is not None and isinstance(owner, cls):
            msg = (
                f"{cls.__name__} {owner._id} already added the {item_type} {key!r}: "
                f"@mcp.tool, @mcp.resource and @mcp.prompt are for components built "
                f"once. Unbind the first (_unbind_annotated_methods()) before building "
                f"another, or register per-instance tools with server.mcp.tool()"
            )
            raise ValueError(msg)

    def _remove_component_tools(self, component):
        """Remove what an unbound component added."""
        for registry in (self._tools, self._resources, self._prompts):
            for key, entry in list(registry.items()):
                if getattr(entry.fn, "__self__", None) is component:
                    del registry[key]

    def _expose_state(self, key, **options):
        self._objects.expose_state(key, **options)

    def _unexpose_state(self, *keys):
        self._objects.state.unexpose(*keys)

    def _exposes_anything(self):
        return bool(
            self._objects.exposes_anything()
            or self._resources
            or self._prompts
            or any(name not in OBJECT_TOOLS for name in self._tools)
        )
