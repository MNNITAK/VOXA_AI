"""Virtual time: run the real engine on a clock that jumps instead of waiting.

:class:`VirtualTimeLoop` is an ordinary asyncio event loop whose selector,
whenever nothing is ready, moves the clock to the next timer instead of
sleeping. A ten-minute call then takes as long as its CPU work, and every
latency it measures is exact and repeatable.

The engine also reads ``time.monotonic()``, ``perf_counter()`` and ``time()``
directly. While a virtual loop is running those three are replaced by functions
that return the loop's clock *to code running on a virtual loop* and the real
clock to everyone else, so other threads and loops are unaffected. They are
restored when the last virtual loop exits.

Real I/O does not move the virtual clock. Executor calls are waited for with
time frozen; anything else that must touch a socket (the test database) goes in
``with real_io():``. Outside it, connecting, sending a datagram or resolving a
name raises :class:`NetworkBlocked`, on the loop and in its executor threads.
Permission belongs to the task that entered ``real_io()`` and what it starts
inside the block, not to the whole loop.

The guard wraps Python's ``socket`` module. It does not see native code with its
own sockets (LiveKit's Rust runtime, gRPC, libpq), subprocesses, threads started
directly with ``threading.Thread``, or sockets connected before the run.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import selectors
import socket
import threading
import time
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Any, TypeVar

T = TypeVar("T")

#: Wall clock at the start of a run unless the caller picks another.
DEFAULT_START = datetime(2026, 1, 5, 6, 0, tzinfo=timezone.utc)
#: Virtual monotonic origin. Not zero: the engine treats 0.0 as "never".
MONOTONIC_ORIGIN = 1_000.0
#: Real seconds a frozen clock waits for outside work before giving up.
STALL_GUARD_S = 30.0

_real_monotonic = time.monotonic
_real_perf_counter = time.perf_counter
_real_time = time.time


class VirtualTimeStalled(RuntimeError):
    """Nothing can ever wake the loop: a deadlock in the code under test."""


class NetworkBlocked(RuntimeError):
    """Simulated code tried to open a connection outside :func:`real_io`."""


class _IoPermit:
    """Open while its ``real_io()`` block runs. Tasks started inside inherit it
    and lose it when the block ends."""

    open = True


_permit: ContextVar[_IoPermit | None] = ContextVar("voxa_sim_io", default=None)
#: ``guarded`` is set in executor threads while they work for a virtual loop.
_thread = threading.local()


def _io_allowed() -> bool:
    permit = _permit.get()
    return permit is not None and permit.open


def _require_io() -> None:
    if (current_virtual_loop() is not None or getattr(_thread, "guarded", False)) and not _io_allowed():
        raise NetworkBlocked("a simulated call tried to use the network; wrap test I/O in real_io()")


class _JumpingSelector(selectors.DefaultSelector):  # type: ignore[misc, valid-type]
    loop: VirtualTimeLoop

    def select(self, timeout: float | None = None) -> list[Any]:
        events = super().select(0)
        if events or (timeout is not None and timeout <= 0):
            return events
        if timeout is None or self.loop._frozen:
            events = super().select(STALL_GUARD_S)
            if not events:
                raise VirtualTimeStalled(
                    f"no timer, no I/O and no progress for {STALL_GUARD_S:.0f}s of real time"
                )
            return events
        self.loop._now += timeout
        return []


class VirtualTimeLoop(asyncio.SelectorEventLoop):
    def __init__(self, start: datetime = DEFAULT_START) -> None:
        if start.tzinfo is None:
            raise ValueError("virtual time needs an aware start datetime")
        self.start = start
        self._now = MONOTONIC_ORIGIN
        #: Outstanding real work; the clock does not move while it is non-zero.
        self._frozen = 0
        selector = _JumpingSelector()
        selector.loop = self
        super().__init__(selector)

    # -- clock -------------------------------------------------------------

    def time(self) -> float:
        return self._now

    @property
    def elapsed_s(self) -> float:
        return self._now - MONOTONIC_ORIGIN

    @property
    def epoch(self) -> float:
        return self.start.timestamp() + self.elapsed_s

    # -- real work ---------------------------------------------------------

    def _thaw(self, _: Any = None) -> None:
        self._frozen -= 1

    def run_in_executor(self, executor: Any, func: Callable[..., T], *args: Any) -> asyncio.Future[T]:
        if not isinstance(executor, concurrent.futures.ProcessPoolExecutor):
            permit = _permit.get()  # run_in_executor does not carry context over
            work = func

            def func(*args: Any) -> T:
                _thread.guarded = True
                token = _permit.set(permit)
                try:
                    return work(*args)
                finally:
                    _permit.reset(token)
                    _thread.guarded = False

        future = super().run_in_executor(executor, func, *args)
        self._frozen += 1
        future.add_done_callback(self._thaw)
        return future

    async def shutdown_default_executor(self, timeout: float | None = None) -> None:
        self._frozen += 1  # joining threads takes real time, not virtual
        try:
            await super().shutdown_default_executor(timeout)
        finally:
            self._frozen -= 1


# --------------------------------------------------------------------------- #
#  The time and socket modules, as seen from a virtual loop
# --------------------------------------------------------------------------- #


def current_virtual_loop() -> VirtualTimeLoop | None:
    loop = asyncio._get_running_loop()
    return loop if isinstance(loop, VirtualTimeLoop) else None


def _monotonic() -> float:
    loop = current_virtual_loop()
    return loop._now if loop is not None else _real_monotonic()


def _perf_counter() -> float:
    loop = current_virtual_loop()
    return loop._now if loop is not None else _real_perf_counter()


def _time() -> float:
    loop = current_virtual_loop()
    return loop.epoch if loop is not None else _real_time()


def _guard(original: Callable[..., Any]) -> Callable[..., Any]:
    def guarded(*args: Any, **kwargs: Any) -> Any:
        _require_io()
        return original(*args, **kwargs)

    return guarded


_SOCKET_METHODS = ("connect", "connect_ex", "sendto", "sendmsg")
_RESOLVERS = ("getaddrinfo", "gethostbyname", "gethostbyname_ex")


def _guard_sockets() -> Callable[[], None]:
    """Wrap the calls that reach another host. Returns the undo."""
    resolvers = {name: getattr(socket, name) for name in _RESOLVERS}
    for name in _SOCKET_METHODS:
        # Inherited from the C type, so removing the wrapper restores it.
        setattr(socket.socket, name, _guard(getattr(socket.socket, name)))
    for name, resolve in resolvers.items():
        setattr(socket, name, _guard(resolve))

    def undo() -> None:
        for name in _SOCKET_METHODS:
            delattr(socket.socket, name)
        for name, resolve in resolvers.items():
            setattr(socket, name, resolve)

    return undo


_patch_lock = threading.Lock()
_patch_depth = 0
_unguard_sockets: Callable[[], None] = lambda: None


@contextmanager
def _virtualised() -> Iterator[None]:
    global _patch_depth, _unguard_sockets
    with _patch_lock:
        _patch_depth += 1
        if _patch_depth == 1:
            time.monotonic, time.perf_counter, time.time = _monotonic, _perf_counter, _time
            _unguard_sockets = _guard_sockets()
    try:
        yield
    finally:
        with _patch_lock:
            _patch_depth -= 1
            if _patch_depth == 0:
                time.monotonic, time.perf_counter, time.time = (
                    _real_monotonic, _real_perf_counter, _real_time,
                )
                _unguard_sockets()


# --------------------------------------------------------------------------- #
#  Entry points
# --------------------------------------------------------------------------- #


def run_virtual(
    main: Callable[[], Coroutine[Any, Any, T]],
    *,
    start: datetime = DEFAULT_START,
    limit_s: float = 7_200.0,
) -> T:
    """Run ``main()`` to completion in virtual time, from synchronous code.

    ``limit_s`` bounds *virtual* time, so a call that never ends fails with
    ``TimeoutError`` instead of spinning.
    """

    async def bounded() -> T:
        async with asyncio.timeout(limit_s):
            return await main()

    with _virtualised(), asyncio.Runner(loop_factory=lambda: VirtualTimeLoop(start)) as runner:
        return runner.run(bounded())


async def in_virtual_time(
    main: Callable[[], Coroutine[Any, Any, T]],
    *,
    start: datetime = DEFAULT_START,
    limit_s: float = 7_200.0,
) -> T:
    """:func:`run_virtual` from a coroutine (a pytest-asyncio test), on its own thread."""
    return await asyncio.to_thread(run_virtual, main, start=start, limit_s=limit_s)


@contextmanager
def real_io() -> Iterator[None]:
    """Let the current task use sockets, with the virtual clock frozen.

    A no-op on an ordinary loop.
    """
    loop = current_virtual_loop()
    if loop is None:
        yield
        return
    permit = _IoPermit()
    token = _permit.set(permit)
    loop._frozen += 1
    try:
        yield
    finally:
        loop._frozen -= 1
        permit.open = False
        _permit.reset(token)


class LoopClock:
    """A :class:`~core.utils.clock.Clock` that reads the running virtual loop."""

    def now(self) -> datetime:
        loop = self._loop()
        return loop.start + timedelta(seconds=loop.elapsed_s)

    def monotonic(self) -> float:
        return self._loop()._now

    @staticmethod
    def _loop() -> VirtualTimeLoop:
        loop = current_virtual_loop()
        if loop is None:
            raise RuntimeError("LoopClock only works inside run_virtual()")
        return loop


async def wait_until(
    predicate: Callable[[], bool], *, timeout_s: float, interval_s: float = 0.02
) -> bool:
    """Poll ``predicate`` on the loop's clock. Returns its final value."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not predicate():
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(interval_s)
    return True


__all__ = [
    "DEFAULT_START",
    "LoopClock",
    "NetworkBlocked",
    "VirtualTimeLoop",
    "VirtualTimeStalled",
    "current_virtual_loop",
    "in_virtual_time",
    "real_io",
    "run_virtual",
    "wait_until",
]
