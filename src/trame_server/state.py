import inspect
import logging
import weakref
from collections import deque
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import Any

from .utils import asynchronous, is_dunder, is_private, share
from .utils.hot_reload import reload
from .utils.namespace import Translator

logger = logging.getLogger(__name__)

__all__ = [
    "State",
]

TRAME_NON_INIT_VALUE = "__trame__: non_init_value_that_is_not_None"


class StateStatus:
    """
    Tracks status flags for a State.
    """

    def __init__(self, flushing: bool = False, ready: bool = False):
        self.flushing = flushing
        self.ready = ready

    def mark_ready(self):
        self.ready = True

    @property
    def skip_flushing(self) -> bool:
        return self.flushing or not self.ready

    @contextmanager
    def flushing_context(self):
        """Context manager for flushing state safely."""
        self.flushing = True
        try:
            yield
        finally:
            self.flushing = False


class _OrderedSet:
    """
    Lightweight ordered set implementation based on dict to preserve insertion order
    without external dependencies.
    """

    def __init__(self, *args: Any) -> None:
        self._data: dict[Any, None] = {}
        for arg in args:
            self.add(arg)

    def __bool__(self) -> bool:
        return bool(self._data)

    def __contains__(self, key: Any) -> bool:
        return key in self._data

    def __iter__(self) -> Iterator[Any]:
        return iter(self._data)

    def add(self, key: Any) -> None:
        self._data[key] = None

    def clear(self) -> None:
        self._data.clear()

    def discard(self, key: Any) -> None:
        self._data.pop(key, None)

    def update(self, iterable: Iterable[Any]) -> None:
        for item in iterable:
            self.add(item)


class StateChangeHandler:
    def __init__(self, listeners):
        self._all_listeners = listeners
        self._currents = _OrderedSet()

    def add(self, key):
        if key in self._all_listeners:
            for callback in self._all_listeners[key]:
                self._currents.add(callback)

    def add_all(self, keys):
        for key in keys:
            self.add(key)

    def clear(self):
        self._currents.clear()

    def __iter__(self):
        return iter(list(self._currents))


class _SuppressListenersChangeStack:
    """
    Helper class to handle change listener keys to suppress and which to trigger.
    """

    def __init__(self):
        self._deque: deque[_OrderedSet] = deque()
        self._suppressed_keys: _OrderedSet | None = None
        self._listener_keys: _OrderedSet = _OrderedSet()

    def on_pending_key_added(self, key: str) -> None:
        if not self._is_suppressed(key):
            self._listener_keys.add(key)

    def on_pending_key_removed(self, key: str) -> None:
        self._listener_keys.discard(key)

    def push(self, *keys: str) -> None:
        self._deque.append(_OrderedSet(*keys))
        self._update_suppressed_keys()

    def pop(self) -> None:
        if not self._deque:
            return

        self._deque.pop()
        self._update_suppressed_keys()

    def clear(self) -> None:
        self._listener_keys = _OrderedSet()

    def get_change_listener_keys(self) -> _OrderedSet:
        return self._listener_keys

    def _is_suppressed(self, key: str) -> bool:
        if self._suppressed_keys is None:
            return False
        if not self._suppressed_keys:
            return True
        return key in self._suppressed_keys

    def _update_suppressed_keys(self) -> None:
        """
        Updates the suppressed keys set.
        If the stack is empty, the suppressed keys will be reset to None.
        If the stack contains one empty set (catch all) the suppressed set will be updated to an empty set (catch all).
        Otherwise, the suppressed keys will represent the union of the stack's sets.
        """
        if not self._deque:
            self._suppressed_keys = None
            return

        self._suppressed_keys = _OrderedSet()
        for d_set in self._deque:
            if not d_set:
                self._suppressed_keys.clear()
                return
            self._suppressed_keys.update(d_set)


class State:
    """
    Flexible dictionary managing a server shared state.
    Variables can be accessed with either the `[]` or `.` notation.

    :examples:

    >>> with state:
    ...     state.a = 1
    ...     state.b = 2
    ... # state is flushed()
    """

    def __init__(
        self,
        translator=None,
        internal=None,
        commit_fn=None,
        hot_reload=False,
        ready=False,
        exception_handler=None,
        get_mcp=None,
    ):
        self._push_state_fn = commit_fn
        # Child states always report to the root state handler
        self._exception_handler = share(
            internal, "_exception_handler", exception_handler
        )
        # Returns the server's MCP; None for a state agents never see
        # (server.context)
        self._get_mcp = get_mcp
        self._hot_reload = hot_reload
        self._translator = translator or Translator()
        self._modified_keys = share(internal, "_modified_keys", set())
        self._change_callbacks = share(internal, "_change_callbacks", {})
        self._pending_update = share(internal, "_pending_update", {})
        self._pushed_state = share(internal, "_pushed_state", {})
        self._suppress_change_stack = share(
            internal, "_suppress_change_stack", _SuppressListenersChangeStack()
        )
        self._state_listeners = share(
            internal, "_state_listeners", StateChangeHandler(self._change_callbacks)
        )
        self._status = share(internal, "_status", StateStatus(ready=ready))
        self._parent_state = internal
        self._children_state = []
        if internal:
            internal._children_state.append(self)

    @property
    def is_ready(self) -> bool:
        """Return True is the instance is ready for synchronization, False otherwise."""
        return self._status.ready

    @property
    def translator(self) -> Translator:
        """Return the translator instance used to namespace the variable names."""
        return self._translator

    def ready(self) -> None:
        """Mark the state as ready for synchronization."""
        if self.is_ready:
            return

        self._status.mark_ready()
        self.flush()

    def __getitem__(self, key):
        key = self._translator.translate_key(key)
        return self._pending_update.get(key, self._pushed_state.get(key))

    def __setitem__(self, key, value):
        key = self._translator.translate_key(key)
        if key in self._pushed_state:
            if value == self._pushed_state[key]:
                self._pending_update.pop(key, None)
                self._suppress_change_stack.on_pending_key_removed(key)
                return

        self._pending_update[key] = value
        self._suppress_change_stack.on_pending_key_added(key)

    def __getattr__(self, key):
        if is_dunder(key):
            # Forward dunder calls to object
            return getattr(object, key)

        if is_private(key):
            return self.__dict__.get(key)

        return self.__getitem__(key)

    def __setattr__(self, key, value):
        if is_private(key):
            self.__dict__[key] = value
        else:
            self.__setitem__(key, value)

    def __contains__(self, key):
        key = self._translator.translate_key(key)
        return key in self._pending_update or key in self._pushed_state

    def client_only(self, *_args):
        """
        Tag a given set of variable name(s) to be client only.
        This means that when they get changed on the client side,
        the server will not be aware of their change and no network
        bandwidth will be used to maintain the server in sync with
        the client state.

        :param *_args: A list a variable name
        :type *_args: str
        """
        _args = self._translator.translate_list(_args)
        change_detected = 0
        full_list = [
            *self._pending_update.get("trame__client_only", []),
            *self._pushed_state.get("trame__client_only", []),
        ]
        for name in _args:
            if name not in full_list:
                full_list.append(name)
                change_detected += 1

        if change_detected:
            self._pending_update["trame__client_only"] = full_list
            self.flush()

    def to_dict(self):
        """
        Flush current state modification and return the resulting
        state state as a python dict.
        """
        self.flush()
        return self._pushed_state

    def has(self, key):
        """Check is a key is currently available in the state"""
        _key = self._translator.translate_key(key)
        result = _key in self._pushed_state or _key in self._pending_update
        logger.info("has(%s => %s) = %s", key, _key, result)
        return result

    def setdefault(self, key, value):
        """
        Set an initial value if the key is not present yet
        :returns the value in the state for the given key
        """
        key = self._translator.translate_key(key)
        if key in self._pushed_state:
            return self._pushed_state[key]

        self._suppress_change_stack.on_pending_key_added(key)
        return self._pending_update.setdefault(key, value)

    def is_dirty(self, *_args):
        """
        Check if any provided key name(s) still has a pending
        changed that will need to be flushed.
        """
        _args = self._translator.translate_list(_args)
        for name in _args:
            if name in self._pending_update:
                return True

        return False

    def is_dirty_all(self, *_args):
        """
        Check if all provided key name(s) has a pending
        changed that will need to be flushed.
        """
        count = 0
        _args = self._translator.translate_list(_args)
        for name in _args:
            if name in self._pending_update:
                count += 1

        return count == len(_args)

    def dirty(self, *_args):
        """
        Mark existing variable name(s) to be modified in a way that
        they will be pushed again at flush time.
        Note that the variable(s) will be unmarked automatically when reset
        to its previous value.
        """
        _args = self._translator.translate_list(_args)
        for key in _args:
            self._pending_update.setdefault(key, self._pushed_state.get(key))
            self._suppress_change_stack.on_pending_key_added(key)

    def clean(self, *_args):
        """
        Save pending variable(s) and unmark them as dirty.
        This will prevent change listener(s) to react or the client
        to be aware of any change.
        """
        self._suppress_change_stack.clear()
        _args = self._translator.translate_list(_args)
        for key in _args:
            if key in self._pending_update:
                self._pushed_state[key] = self._pending_update.pop(key)
                self._suppress_change_stack.on_pending_key_removed(key)

    def update(self, _dict=None, **inline_dict):
        """
        Update the current state dict with the provided one either
        using keyword arguments, a single dict argument or both.
        """
        _dict = {**(_dict or {}), **inline_dict}
        _dict = self._translator.translate_dict(_dict)
        self._pending_update.update(_dict)
        for key in _dict:
            if _dict[key] == self._pushed_state.get(key, TRAME_NON_INIT_VALUE):
                self._pending_update.pop(key, None)
                self._suppress_change_stack.on_pending_key_removed(key)
            else:
                self._suppress_change_stack.on_pending_key_added(key)

    @property
    def modified_keys(self):
        """
        Return the set of state's keys that are modified
        for the current state.change update.

        Usage example:
        --------------

        >>> NAMES = ["a", "b", "c"]
        >>> state.update({"a": 1, "b": 2, "c": 3})

        >>> @state.change(*NAMES)
        ... def on_change(*_):
        ...     for name in state.modified_keys:
        ...         print(f"{name} value updated to {state[name]}")

        >>> with state:
        ...     state.a += 1

        >>> with state:
        ...     state.a += 1
        ...     state.b += 2

        >>>  with state:
        ...    state.a += 1
        ...    state.b += 2
        ...    state.c += 3

        """
        # for child server we may need to run the translator on them
        return self._modified_keys

    def _flush_pending_keys(self) -> set[str]:
        _keys = set(self._pending_update.keys())

        # update modified keys for current update batch
        self._modified_keys.clear()
        self._modified_keys |= _keys

        # Do the flush
        if self._push_state_fn:
            self._push_state_fn(self._pending_update)
        self._pushed_state.update(self._pending_update)
        self._pending_update.clear()

        # Execute state listeners
        self._state_listeners.add_all(
            self._suppress_change_stack.get_change_listener_keys()
        )

        # Clear change keys before triggering listeners as listeners can trigger modifications in chain
        self._suppress_change_stack.clear()

        for fn, translator in self._state_listeners:
            if isinstance(fn, weakref.WeakMethod):
                callback = fn()
                if callback is None:
                    continue
            else:
                callback = fn

            if self._hot_reload:
                if not inspect.iscoroutinefunction(callback):
                    callback = reload(callback)

            reverse_translated_state = translator.reverse_translate_dict(
                self._pushed_state
            )

            try:
                coroutine = callback(**reverse_translated_state)
                if inspect.isawaitable(coroutine):
                    task = asynchronous.get_event_loop().create_task(coroutine)
                    task.add_done_callback(self._on_change_task_done)
            except Exception as e:
                self._report_exception(e)

        self._state_listeners.clear()
        return _keys

    def _report_exception(self, exception):
        """
        Forward an exception raised by a @change callback to the exception
        handler (server.controller.on_exception) when available, but also
        always log it so it does not go unnoticed.
        """
        logger.error(
            "@change callback exception ignored: %s",
            exception,
            exc_info=(type(exception), exception, exception.__traceback__),
        )

        if self._exception_handler is not None:
            try:
                self._exception_handler(exception)
            except Exception:
                logger.exception("Exception handler failed while reporting")

    def _on_change_task_done(self, task):
        if task.cancelled():
            return

        exception = task.exception()
        if exception is not None:
            self._report_exception(exception)

    def flush(self):
        """
        Force pushing modified state and execute any @state.change listener
        if the variable value is different (by value AND reference) from its
        previous value or if `dirty` has been flagged on the variable and it has
        not been unflagged since.
        """
        if self._status.skip_flushing:
            return None

        keys = set()
        with self._status.flushing_context():
            while bool(self._pending_update):
                keys |= self._flush_pending_keys()

        return keys

    @property
    def initial(self):
        """Return the initial state without triggering a flush"""
        self._pushed_state.update(self._pending_update)
        self._pending_update.clear()
        return self._pushed_state

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, exc_traceback):
        self.flush()

    # -------------------------------------------------------------------------
    # Annotations
    # -------------------------------------------------------------------------

    def change(self, *_args, **_kwargs):
        """
        Use as decorator `@server.change(key1, key2, ...)` so the decorated function
        will be called like so `_fn(**state)` when any of the listed key name
        is getting modified from either client or server.

        Can also be used as a function to decorate method functions (see
        2nd example below)

        :param *_args: A list of variable name to monitor
        :type *_args: str
        :examples:
        >>> @state.change("a", "b")  # for functions
        ... def on_change(a, b, **kwargs):
        ...     pass

        >>> state.change("a")(self.on_a_change)  # for methods
        :see-also TrameApp
        """

        def register_change_callback(func):
            for n in _args:
                name = self._translator.translate_key(n)
                if name not in self._change_callbacks:
                    self._change_callbacks[name] = []

                self._change_callbacks[name].append((func, self._translator))
            return func

        return register_change_callback

    # -------------------------------------------------------------------------
    # Agents (MCP)
    # -------------------------------------------------------------------------

    def _mcp(self):
        if self._get_mcp is None:
            msg = (
                "This state cannot be exposed to agents (server.context is "
                "server-only); expose keys of server.state instead"
            )
            raise RuntimeError(msg)
        return self._get_mcp()

    def mcp_expose(
        self, name, *, type=None, schema=None, description=None, read_only=False
    ):
        """
        Expose a state key to agents, as a property of the ``state`` object.
        Writes are checked against ``type`` and ``schema`` and applied inside
        ``with state:``, so ``@state.change`` reactions run and browsers update.
        On a child server the key is translated: agents see the real key.
        Needs the trame-mcp package, as ``server.mcp`` does.

        :param name: the state key
        :param type: Python type of its values, e.g. ``int`` or ``list[float]``
        :param schema: extra JSON Schema keywords (``minimum``, ``enum``, ...)
        :param description: what agents read about it
        :param read_only: agents may read it but not write it
        """
        self._mcp()._expose_state(
            self._translator.translate_key(name),
            type=type,
            schema=schema,
            description=description,
            read_only=read_only,
        )

    def mcp_unexpose(self, *names):
        """Withdraw state keys from agents."""
        self._mcp()._unexpose_state(*self._translator.translate_list(names))

    @contextmanager
    def suppress_change_listeners(self, *keys: str):
        """
        Suppresses input keys from triggering a state.change callback event in the scope of the context manager.
        Suppression only impacts the server and any state changed will be properly sent to the client.

        If called without arguments, suppress_change_listeners will suppress all listener changes in its scope.
        When used in a child state, the input key should be the untranslated state key.
        """

        self._suppress_change_stack.push(
            *[self.translator.translate_key(k) for k in keys]
        )
        try:
            yield
        finally:
            self._suppress_change_stack.pop()
