"""Permissions: capabilities that the people running an application can
allow or withhold (``mcp.permissions``, ``--mcp-permission-allow`` and
``--mcp-permission-deny``).

The application declares each capability it controls, and names the
permissions that a tool, a method, a property or a constructor needs with
``requires=``:

.. code-block:: python

    server.mcp.permissions.declare("files", "Read files and folders on this computer")
    server.mcp.permissions.declare(
        "scripts", "Run Python code the agent writes", requires="files"
    )


    @mcp.method(requires="files")
    def list_files(self, path: str) -> dict: ...

While a permission is denied, what needs it is left out of what agents are
offered (``tools/list``, ``object_types``), and calls to it are refused
with :class:`PermissionDeniedError`. A client that listed the tools
earlier still has them, and nothing tells it the list changed.
``require()`` checks inside a call, for a need that depends on the
arguments.

``requires`` on a permission means what it means on a tool: the
permission is allowed only while the ones it requires are, typically
because it grants them anyway (a script can read files). Allowing it while
one of them stays denied raises, and denying one denies the ones requiring
it, so no setting holds one without the other.

Two lists decide each permission: it is allowed when it is on the allow list
and not on the deny list, so deny always wins. They start as the layers say,
applied from the lowest. In each, ``none`` given to the allow flag empties the
allow list, and ``all`` given to the deny flag puts every permission on the
deny list; then the permissions the layer names go on the lists it names them
for, which replaces what lower layers said of them. The layers are, from the
lowest:
``server.cli.set_defaults(mcp_permission_allow=..., mcp_permission_deny=...)``,
the application's code before the server starts (``declare(...,
allowed=...)``, assignments), and the launch flags ``--mcp-permission-allow``
and ``--mcp-permission-deny`` (comma-separated, repeatable). A permission no
layer names starts allowed. Before the server starts, the application's
assignments to what a flag names are ignored.

Once the server runs, switching a permission edits the lists, and only the
lists that ``mcp.mutable`` names (``permission-allow``,
``permission-deny``) may change; by default, neither. Allowing a permission
takes it off the deny list and puts it on the allow list. Denying one puts it
on the deny list, or, when only the allow list may change, takes it off that.
A switch that needs an edit that isn't allowed is ignored. ``locked`` tells a
UI which switches to disable: a permission that can't change holds allowed
the ones it requires, and holds denied those requiring it.

A name the application does not declare is reported when the server starts.
Denied, it refuses every agent call: the user meant to withhold something,
and a typo must not leave it allowed. Allowed, it only leaves the agent with
less than meant. Allowing a permission whose requirements stay denied keeps
it denied, and is reported too.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass

from trame_common.obj.mcp import permission_names

from trame_server.mcp.cli import ALL, NONE, PERMISSION_ALLOW, PERMISSION_DENY

logger = logging.getLogger(__name__)

__all__ = ["PermissionDeniedError", "Permissions"]


class PermissionDeniedError(PermissionError):
    """A call needs a permission that is denied (``mcp.permissions``)."""


@dataclass
class _Permission:
    description: str
    requires: tuple[str, ...]
    allowed: bool = False  # what agents get


class Permissions(Mapping):
    """The declared permissions (``mcp.permissions``), as a mapping from each
    name to whether agents are allowed it. Assign ``permissions[name] =
    bool``, or call :meth:`update` to set several at once, at any time."""

    def __init__(self):
        self._declared: dict[str, _Permission] = {}
        # The layers: the launch flags' lists, what the application's code says
        # before the server starts, and its server.cli.set_defaults() lists, known
        # once the server starts
        self._launch_allowed = frozenset()
        self._launch_denied = frozenset()
        self._in_code: dict[str, bool] = {}
        self._default_allowed = frozenset()
        self._default_denied = frozenset()
        # The allow and deny lists, and those mcp.mutable lets change once the
        # server runs
        self._allow = set()
        self._deny = set()
        self._allow_mutable = False
        self._deny_mutable = False
        self._started = False

    def __getitem__(self, name) -> bool:
        return self._get(name).allowed

    def __iter__(self):
        return iter(self._declared)

    def __len__(self):
        return len(self._declared)

    def __setitem__(self, name, allowed):
        self.update({name: allowed})

    def __repr__(self):
        return f"Permissions({dict(self)!r})"

    def declare(self, name, description, *, requires=None, allowed=None):
        """Declare a permission: allowed, unless ``allowed=False``. When ``allowed``
        is left out, ``server.cli.set_defaults()`` may decide; the launch flags win
        over both.

        :param description: what it lets an agent do, in a few words. An agent
            reads it when a call is refused.
        :param requires: the permissions, declared earlier, that must be allowed
            for this one to be, such as those it grants anyway. It starts denied
            when one of them is denied.
        """
        if not isinstance(name, str) or not name:
            msg = f"A permission name is a non-empty string, got {name!r}"
            raise TypeError(msg)
        if name in (NONE, ALL):
            msg = f"{name!r} is reserved: the launch flags use it for every permission"
            raise ValueError(msg)
        if name in self._declared:
            msg = f"The permission {name!r} is already declared"
            raise ValueError(msg)
        requires = permission_names(requires)
        unknown = [n for n in requires if n not in self._declared]
        if unknown:
            msg = f"{name!r} requires {unknown}, which are not declared (declare them first)"
            raise ValueError(msg)
        if allowed is not None:  # its starting value, even once the server runs
            self._in_code[name] = bool(allowed)
        self._declared[name] = _Permission(str(description), requires)
        self._place(name)
        self._refresh()
        if self._started:
            self._report_unmet([name])

    def update(self, values=(), /, **kwargs):
        """Allow (True) or deny (False) several permissions at once, all or
        none.

        A permission is allowed only with those it requires: allowing one
        while one of them stays denied raises ``ValueError``, so allow both
        in the same call. Denying one also denies those requiring it. A
        permission that is ``locked`` keeps its value.
        """
        changes = {**dict(values), **kwargs}
        for name in changes:
            self._get(name)
        # Locked ones are left out: what requires one held denied, and what one
        # held allowed requires, are locked too
        locked = set(self.locked)
        held = {n for n in changes if n in locked}
        changes = {n: bool(v) for n, v in changes.items() if n not in locked}
        allowed = {n for n, v in changes.items() if v}
        deny = self._closure({n for n, v in changes.items() if not v}, self._requiring)

        def ends_allowed(name):
            return name in allowed or (
                self._declared[name].allowed and name not in deny
            )

        missing = {}
        for name in self._ordered(allowed):
            needed = self._closure(self._declared[name].requires, self._required)
            needed = [r for r in self._ordered(needed) if not ends_allowed(r)]
            if needed:
                missing[name] = needed
        if missing:
            needs = "; ".join(
                f"{name!r} requires {', '.join(map(repr, needed))}"
                for name, needed in missing.items()
            )
            msg = (
                f"Cannot allow what requires a denied permission ({needs}); allow "
                f"them in the same update"
            )
            raise ValueError(msg)
        if held:
            logger.info(
                "Not changing %s: %s",
                ", ".join(sorted(held)),
                "it can't change while the server runs (mcp.mutable)"
                if self._started
                else "set at launch (--mcp-permission-allow or --mcp-permission-deny)",
            )
        for name, value in changes.items():
            if not self._started:  # the application's own values
                self._in_code[name] = value
                self._place(name)
            elif value:
                self._deny.discard(name)
                self._allow.add(name)
            elif name in self._allow and name not in self._deny:
                if self._deny_mutable:
                    self._deny.add(name)
                elif self._allow_mutable:
                    self._allow.discard(name)
        self._refresh()

    @property
    def locked(self) -> tuple[str, ...]:
        """The permissions that keep their value whatever is assigned: before the
        server starts, those the launch flags name; once it runs, those whose
        switch needs a list that ``mcp.mutable`` doesn't name (all of them, by
        default). Those requiring one held denied, and those one held allowed
        requires, are locked too."""
        fixed = {n for n in self._declared if not self._changeable(n)}
        off = {n for n in fixed if not self._declared[n].allowed}
        locked = self._closure(off, self._requiring) | self._closure(
            fixed - off, self._required
        )
        return self._ordered(locked)

    @property
    def denied(self) -> tuple[str, ...]:
        """The names of the denied permissions, in declaration order."""
        return tuple(name for name, p in self._declared.items() if not p.allowed)

    def description(self, name) -> str:
        return self._get(name).description

    def allows(self, names) -> bool:
        """Whether every permission in ``names`` is declared and allowed."""
        return all(
            name in self._declared and self._declared[name].allowed for name in names
        )

    def require(self, *names, what="This call"):
        """Raise :class:`PermissionDeniedError` unless every permission in ``names`` is
        allowed. ``what`` names the refused action."""
        for name in names:
            permission = self._declared.get(name)
            if permission is None:
                msg = f'{what}: permission "{name}" was never declared by the app'

                raise PermissionDeniedError(msg)
            if not permission.allowed:
                msg = (
                    f'{what}: permission "{name}" ({permission.description}) is off; '
                    f"only the people running the app can turn it on."
                )
                raise PermissionDeniedError(msg)

    # -------------------------------------------------------------------------
    # Launch options and lifecycle (driven by the MCP)
    # -------------------------------------------------------------------------

    def _at_launch(self, launch):
        """Take the lists of the launch flags (``launch``,
        :class:`~trame_server.mcp.cli.LaunchOptions`)."""
        self._launch_allowed = frozenset(launch.allowed)
        self._launch_denied = frozenset(launch.denied)
        for name in self._declared:
            self._place(name)
        self._refresh()

    def _place(self, name):
        """Put ``name`` on the lists as the layers say, from the lowest: the
        application's ``server.cli.set_defaults()``, its code, the launch flags.
        In each, ``none`` empties the allow list and ``all`` puts every permission
        on the deny list; then a permission the layer names goes on the lists it
        names it for. One no layer speaks of is on the allow list."""
        self._allow.discard(name)
        self._deny.discard(name)
        in_code = (
            {n for n, v in self._in_code.items() if v},
            {n for n, v in self._in_code.items() if not v},
        )
        allowed, denied = True, False
        for allow, deny in (
            (self._default_allowed, self._default_denied),
            in_code,
            (self._launch_allowed, self._launch_denied),
        ):
            if NONE in allow:
                allowed = False
            if ALL in deny:
                denied = True
            if name in allow or name in deny:
                allowed = name in allow
                denied = name in deny or ALL in deny
        if allowed:
            self._allow.add(name)
        if denied:
            self._deny.add(name)

    def _refresh(self):
        """Set what agents get: on the allow list, not on the deny list, and what
        it requires allowed, which comes first."""
        for name, permission in self._declared.items():
            permission.allowed = (
                name in self._allow
                and name not in self._deny
                and all(self._declared[n].allowed for n in permission.requires)
            )

    def _changeable(self, name) -> bool:
        """Whether the application may switch ``name`` now, leaving aside its
        requirements: before the server starts, unless a launch flag names it;
        once it runs, if the list edits the switch needs may change."""
        if not self._started:
            return not (
                name in self._launch_allowed | self._launch_denied
                or NONE in self._launch_allowed
                or ALL in self._launch_denied
            )
        if self._declared[name].allowed:
            return self._deny_mutable or self._allow_mutable
        return (name not in self._deny or self._deny_mutable) and (
            name in self._allow or self._allow_mutable
        )

    def _report_unmet(self, names):
        """Report the permissions in ``names`` that the launch flags allow, which
        stay denied because what they require is denied."""
        for name in names:
            permission = self._declared[name]
            listed = name in self._launch_allowed and not (
                name in self._launch_denied or ALL in self._launch_denied
            )
            if listed and not permission.allowed:
                off = [n for n in permission.requires if not self._declared[n].allowed]
                logger.error(
                    "--mcp-permission-allow %s: it stays denied, since it requires "
                    "%s, which is denied; allow them too",
                    name,
                    ", ".join(off),
                )

    def _start(self, defaults, mutable):
        """Called when the server starts, with the application's defaults from
        ``server.cli.set_defaults()`` (:class:`~trame_server.mcp.cli.LaunchOptions`)
        and what may change from then on (``mcp.mutable``): settle the lists, then
        report what the launch flags allow that stays denied, and the names they
        give that match no permission. From then on, the denied ones refuse every
        agent call."""
        self._default_allowed = frozenset(defaults.allowed)
        self._default_denied = frozenset(defaults.denied)
        self._allow_mutable = PERMISSION_ALLOW in mutable
        self._deny_mutable = PERMISSION_DENY in mutable
        for name in self._declared:
            self._place(name)
        self._refresh()
        self._started = True
        self._report_unmet(self._declared)
        declared = ", ".join(self._declared) or "none"
        unknown = self._unknown_at_launch()
        if unknown:
            logger.error(
                "--mcp-permission-deny names %s, which this application does not "
                "declare (it declares: %s); every agent call is refused",
                ", ".join(unknown),
                declared,
            )
        unknown = sorted(self._launch_allowed - self._declared.keys() - {NONE})
        if unknown:
            logger.error(
                "--mcp-permission-allow names %s, which this application does not "
                "declare (it declares: %s)",
                ", ".join(unknown),
                declared,
            )

    def _unknown_at_launch(self) -> list[str]:
        return sorted(self._launch_denied - self._declared.keys() - {ALL})

    def _check_launch(self):
        """Refuse agent calls while a launch name matches no permission."""
        unknown = self._started and self._unknown_at_launch()
        if unknown:
            msg = (
                f"Agent access is refused: the application was launched denying "
                f"{', '.join(unknown)}, which it does not declare"
            )
            raise PermissionDeniedError(msg)

    # -------------------------------------------------------------------------
    # Helpers
    # -------------------------------------------------------------------------

    def _get(self, name) -> _Permission:
        try:
            return self._declared[name]
        except (KeyError, TypeError):
            msg = (
                f"No permission {name!r} is declared; declared: {list(self._declared)}"
            )
            raise KeyError(msg) from None

    def _ordered(self, names) -> tuple[str, ...]:
        """``names`` in declaration order."""
        return tuple(name for name in self._declared if name in names)

    def _required(self, name):
        return self._declared[name].requires

    def _requiring(self, name):
        return [n for n, p in self._declared.items() if name in p.requires]

    @staticmethod
    def _closure(names, step) -> set[str]:
        found, stack = set(), list(names)
        while stack:
            name = stack.pop()
            if name not in found:
                found.add(name)
                stack.extend(step(name))
        return found
