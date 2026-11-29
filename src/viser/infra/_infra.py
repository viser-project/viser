from __future__ import annotations

import abc
import asyncio
import atexit
import base64
import contextlib
import dataclasses
import gzip
import hashlib
import http
import inspect
import logging
import mimetypes
import queue
import threading
import time
import webbrowser
from asyncio.events import AbstractEventLoop
from collections import Counter
from collections.abc import Coroutine
from pathlib import Path
from typing import Any, Callable, Generator, NewType, TypeVar
from urllib.parse import unquote as _url_unquote

import msgspec.msgpack
import websockets.asyncio.server
import websockets.datastructures
import websockets.exceptions
import zstandard
from typing_extensions import override
from websockets import Headers
from websockets.asyncio.server import ServerConnection
from websockets.http11 import Request, Response
from websockets.typing import Subprotocol

import viser  # Import for version checking.

from ._async_message_buffer import AsyncMessageBuffer, MessageWindow
from ._messages import Message, is_binary_placeholder


@dataclasses.dataclass
class _ClientHandleState:
    # Internal state for ClientConnection objects.
    # message_buffer: asyncio.Queue
    message_buffer: AsyncMessageBuffer
    event_loop: AbstractEventLoop
    broadcast_buffer: AsyncMessageBuffer | None = None


ClientId = NewType("ClientId", int)
TMessage = TypeVar("TMessage", bound=Message)


class StateSerializer:
    """Handle for serializing messages. In Viser, this is used to save the
    scene state so it can be shared/embedded in static webpages."""

    def __init__(
        self, handler: WebsockMessageHandler, filter: Callable[[Message], bool]
    ):
        self._handler = handler
        self._filter = filter
        self._time: float = 0.0
        self._binary_buffers: list[memoryview] = []
        self._messages: list[tuple[float, dict[str, Any]]] = []

    def _insert_message(self, message: Message) -> None:
        """Insert a message into the recorded file."""

        # Exclude messages that are filtered out. In Viser, this is typically
        # GUI messages.
        if not self._filter(message):
            return
        self._messages.append(
            (self._time, message.as_serializable_dict(self._binary_buffers))
        )

    def insert_sleep(self, duration: float) -> None:
        """Insert a sleep into the recorded file. This can be useful for
        dynamic 3D data."""
        assert self in self._handler._record_handles, "serialize() was already called!"
        # A negative sleep would rewind the recording clock, making later
        # messages carry smaller timestamps -- the player assumes ascending
        # order and would apply them late or never (and durationSeconds could
        # fall below a recorded message's time).
        if duration < 0.0:
            raise ValueError(f"insert_sleep duration must be >= 0, got {duration}.")
        self._time += duration

    def serialize(self) -> bytes:
        """Serialize saved messages. Should only be called once. Our convention
        is to write this binary format to a file with a ``.viser`` extension,
        for example via ``pathlib.Path("file.viser").write_bytes(...)``.

        Returns:
            The recording as bytes.
        """
        # Unregister FIRST (under the record lock) so a message queued
        # concurrently from another thread can't land in self._messages /
        # self._binary_buffers while we're encoding below -- a late-arriving
        # buffer would be missing from binaryBufferLengths and dangle.
        with self._handler._record_lock:
            assert self in self._handler._record_handles, (
                "serialize() was already called!"
            )
            self._handler._record_handles.remove(self)

        # Deduplicate identical binary buffers. Recordings often repeat large
        # arrays byte-for-byte: a node removed and re-added mid-recording, the
        # scene snapshot plus later re-sends, unchanged geometry alongside
        # per-frame pose updates. zstd only catches repeats that land within
        # its match window, so deduplicating here shrinks both the file and
        # the decompressed payload the client must hold in memory. The client
        # resolves placeholders through a buffer index, so two placeholders
        # sharing an index need no client-side change (each still gets its own
        # typed-array view). Equal bytes require equal sizes, so buffers whose
        # size is unique in the recording skip hashing entirely.
        size_counts = Counter(buf.nbytes for buf in self._binary_buffers)
        unique_buffers: list[memoryview] = []
        index_remap: list[int] = []
        index_from_digest: dict[bytes, int] = {}
        for buf in self._binary_buffers:
            if size_counts[buf.nbytes] == 1:
                index_remap.append(len(unique_buffers))
                unique_buffers.append(buf)
                continue
            digest = hashlib.sha256(buf).digest()
            if digest not in index_from_digest:
                index_from_digest[digest] = len(unique_buffers)
                unique_buffers.append(buf)
            index_remap.append(index_from_digest[digest])
        if len(unique_buffers) != len(self._binary_buffers):
            for _, message_dict in self._messages:
                _remap_binary_placeholder_indices(message_dict, index_remap)

        # Same hybrid format as the live wire path: msgpack metadata with
        # tagged placeholders for binary arrays, followed by raw aligned
        # binary data.
        msgpack_payload = msgspec.msgpack.encode(
            {
                "durationSeconds": self._time,
                "messages": self._messages,
                "viserVersion": viser.__version__,
                "binaryBufferLengths": tuple(b.nbytes for b in unique_buffers),
            }
        )
        assert isinstance(msgpack_payload, bytes)

        # Uncompressed inner payload layout:
        #   [8 bytes] msgpack length (little-endian uint64)
        #   [N bytes] msgpack payload
        #   [P bytes] padding + aligned binary buffers...
        msgpack_len_header = len(msgpack_payload).to_bytes(8, "little")
        parts: list[bytes | memoryview] = [msgpack_len_header, msgpack_payload]
        _append_aligned_buffers(parts, unique_buffers, 8 + len(msgpack_payload))
        inner_size = sum(memoryview(p).nbytes for p in parts)

        # Compress everything together, streaming the parts through the
        # compressor rather than concatenating them first -- the concatenated
        # copy would briefly double peak memory for large scenes. Recordings
        # aren't latency-sensitive, but threads=-1 (one per core) still helps:
        # level-12 zstd is slow enough to be the bottleneck for big scenes.
        compressor = zstandard.ZstdCompressor(level=12, threads=-1).compressobj(
            size=inner_size
        )
        # Explicit statements (not a starred list display): flush() must not
        # be evaluated until every part has been fed through compress(), and
        # Python 3.8 evaluated `[a, *gen, f()]`'s f() before consuming gen.
        out = [inner_size.to_bytes(8, "little")]
        out.extend(compressor.compress(part) for part in parts)
        out.append(compressor.flush())
        return b"".join(out)

    def as_html(self, dark_mode: bool = False) -> str:
        """Get a standalone HTML string for the serialized scene.

        Returns a self-contained HTML document that can be saved to a file
        or embedded in other contexts.

        Args:
            dark_mode: Use dark color scheme.

        Returns:
            A complete HTML document as a string.
        """
        scene_bytes = self.serialize()
        scene_b64 = base64.b64encode(scene_bytes).decode("ascii")

        # Get client HTML and inject scene data as global variables.
        # The client reads from window.__VISER_EMBED_DATA__ (App.tsx).
        client_html_path = (
            Path(__file__).parent.parent / "client" / "build" / "index.html"
        )
        client_html = client_html_path.read_text()
        dark_mode_str = "true" if dark_mode else "false"
        inject_script = (
            f"<script>"
            f'window.__VISER_EMBED_DATA__="{scene_b64}";'
            f"window.__VISER_EMBED_CONFIG__={{darkMode:{dark_mode_str}}};"
            f"</script>"
        )
        head_end = client_html.index("</head>")
        return client_html[:head_end] + inject_script + client_html[head_end:]

    def show(self, height: int = 400, dark_mode: bool = False) -> None:
        """Display the serialized scene in a Jupyter notebook or web browser.

        In Jupyter notebooks/labs, displays an inline IFrame. When running as a
        script, opens the visualization in the default web browser.

        See also :meth:`viser.ViserServer.show`.

        Args:
            height: Height of the embedded viewer in pixels.
            dark_mode: Use dark color scheme.
        """
        import html as html_module

        modified_html = self.as_html(dark_mode=dark_mode)

        # Display in IPython (Jupyter, Colab, myst-nb, etc.) using srcdoc.
        # This embeds the entire HTML inline, avoiding file serving issues.
        try:
            from IPython.core.getipython import get_ipython  # type: ignore

            ipython = get_ipython()
            if ipython is not None:
                from IPython.display import HTML, display  # type: ignore

                # Escape HTML for srcdoc attribute.
                escaped_html = html_module.escape(modified_html, quote=True)

                # Wrap in div to avoid IPython's "Consider using IFrame" warning.
                display(
                    HTML(
                        f'<div style="border:1px solid #ddd">'
                        f'<iframe srcdoc="{escaped_html}" '
                        f'width="100%" height="{height}" '
                        f'style="border:none;display:block"></iframe>'
                        f"</div>"
                    )
                )
                return
        except ImportError:
            pass

        # Fallback for scripts: write the modified HTML to a temp file.
        import tempfile

        with tempfile.NamedTemporaryFile(
            "w", suffix=".html", delete=False, encoding="utf-8"
        ) as f:
            f.write(modified_html)
            webbrowser.open("file://" + f.name)


class WebsockMessageHandler:
    """Mix-in for adding message handling to a class."""

    def __init__(self) -> None:
        self._incoming_handlers: dict[
            type[Message], list[Callable[[ClientId, Message], None | Coroutine]]
        ] = {}
        self._queued_messages: queue.Queue = queue.Queue()
        self._locked_thread_id = -1

        # List of active serializers recording messages. _record_lock makes
        # "register a serializer + snapshot existing state" atomic against
        # queue_message's "feed serializers + push to buffer": without it, a
        # message queued between registration and the snapshot is recorded
        # TWICE (once live, once from the snapshot). Reentrant so callers can
        # hold it across get_message_serializer(). Ordering: _record_lock is
        # always taken BEFORE the buffer's buffer_lock, never after.
        self._record_handles: list[StateSerializer] = []
        self._record_lock = threading.RLock()

    def get_message_serializer(
        self, filter: Callable[[Message], bool]
    ) -> StateSerializer:
        """Start recording messages that are sent. Sent messages will be
        serialized and can be used for playback."""
        serializer = StateSerializer(self, filter)
        with self._record_lock:
            self._record_handles.append(serializer)
        return serializer

    def register_handler(
        self,
        message_cls: type[TMessage],
        callback: Callable[[ClientId, TMessage], None | Coroutine],
    ) -> None:
        """Register a handler for a particular message type."""
        # setdefault: registration is reachable from multiple threads (e.g.
        # concurrent get_render() calls), and an unsynchronized
        # check-then-create could discard a list another thread just
        # created+appended to, silently dropping its handler.
        self._incoming_handlers.setdefault(message_cls, []).append(callback)  # type: ignore

    def unregister_handler(
        self,
        message_cls: type[TMessage],
        callback: Callable[[ClientId, TMessage], None | Coroutine] | None = None,
    ):
        """Unregister a handler for a particular message type."""
        assert message_cls in self._incoming_handlers, (
            "Tried to unregister a handler that hasn't been registered."
        )
        if callback is None:
            self._incoming_handlers.pop(message_cls)
        else:
            self._incoming_handlers[message_cls].remove(callback)  # type: ignore

    async def _handle_incoming_message(
        self, client_id: ClientId, message: Message
    ) -> None:
        """Handle incoming messages."""
        if type(message) in self._incoming_handlers:
            # Snapshot the list: a handler may unregister itself mid-dispatch
            # (e.g. get_render's response callback), which would otherwise skip
            # the next handler in a live iteration.
            for cb in list(self._incoming_handlers[type(message)]):
                if inspect.iscoroutinefunction(cb):
                    await cb(client_id, message)
                else:
                    cb(client_id, message)

    @abc.abstractmethod
    def get_message_buffer(self) -> AsyncMessageBuffer: ...

    def queue_message(self, message: Message) -> None:
        """Wrapped method for sending messages."""
        # Feed + push under _record_lock so a concurrently-registering
        # serializer either sees this message in its buffer snapshot OR
        # records it live -- never both (duplicate) and never neither (loss).
        with self._record_lock:
            for handle in self._record_handles:
                handle._insert_message(message)

            self.get_message_buffer().push(message)

    @contextlib.contextmanager
    def atomic(self) -> Generator[None, None, None]:
        """Returns a context where: all outgoing messages are grouped and applied by
        clients atomically.

        This should be treated as a soft constraint that's helpful for things
        like animations, or when we want position and orientation updates to
        happen synchronously.

        Returns:
            Context manager.
        """
        # If called multiple times in the same thread, we ignore inner calls.
        #
        # try/finally so an exception raised inside the `with` body still
        # decrements the counter. Otherwise atomic_end() is skipped and the
        # counter stays stuck != 0, stalling message delivery permanently.
        buffer = self.get_message_buffer()
        buffer.atomic_start()
        try:
            yield
        finally:
            buffer.atomic_end()


class WebsockClientConnection(WebsockMessageHandler):
    """Handle for sending messages to and listening to messages from a single
    connected client."""

    def __init__(
        self,
        client_id: int,
        client_state: _ClientHandleState,
    ) -> None:
        self.client_id = client_id
        self._state = client_state
        super().__init__()

    @override
    def get_message_buffer(self) -> AsyncMessageBuffer:
        """Get client message buffer."""
        return self._state.message_buffer

    @override
    def queue_message(self, message: Message) -> None:
        broadcast_buffer = self._state.broadcast_buffer
        # Atomic blocks keep messages from being sent, so don't wait for our own.
        if (
            message.after_broadcasts
            and broadcast_buffer is not None
            and not broadcast_buffer.in_atomic_block()
        ):
            message.after_broadcast_id = broadcast_buffer.message_counter - 1
        super().queue_message(message)


class WebsockServer(WebsockMessageHandler):
    """Websocket server abstraction. Communicates asynchronously with client
    applications.

    By default, all messages are broadcasted to all connected clients.

    To send messages to an individual client, we can use `on_client_connect()` to
    retrieve client handles.

    Args:
        host: Host to bind server to.
        port: Port to bind server to.
        message_class: Base class for message types. Subclasses of the message type
            should have unique names. This argument is optional currently, but will be
            required in the future.
        http_server_root: Path to root for HTTP server.
        verbose: Toggle for print messages.
    """

    def __init__(
        self,
        host: str,
        port: int,
        message_class: type[Message] = Message,
        http_server_root: Path | None = None,
        verbose: bool = True,
        backlog_done_message: Message | None = None,
    ):
        """`backlog_done_message`, when given, is sent to each (re)connecting
        client exactly once, immediately after the broadcast buffer's replay
        backlog -- an explicit end-of-replay marker (never buffered).

        Servers serving viser's stock client build MUST pass viser's
        ``ReplayDoneMessage`` here: the client enters a reconnect/replay phase
        on every (re)connect and leaves it only when this marker arrives, so
        with the ``None`` default it never exits that phase (degraded panel
        behavior). ``ViserServer`` does this automatically; it only needs
        attention when building directly on ``viser.infra.WebsockServer``."""
        super().__init__()

        # Track connected clients.
        self._client_connect_cb: list[
            Callable[[WebsockClientConnection], None | Coroutine]
        ] = []
        self._client_disconnect_cb: list[
            Callable[[WebsockClientConnection], None | Coroutine]
        ] = []

        self._host = host
        self._port = port
        self._message_class = message_class
        self._http_server_root = http_server_root
        self._verbose = verbose
        self._backlog_done_message = backlog_done_message
        self._background_event_loop: asyncio.AbstractEventLoop | None = None

        self._stop_event: asyncio.Event | None = None

        self._client_state_from_id: dict[int, _ClientHandleState] = {}
        # Websocket connections of live clients, and locks for sending on them.
        self._live_connections: dict[int, tuple[ServerConnection, asyncio.Lock]] = {}
        self._server_thread: threading.Thread | None = None

    def disconnect_all_clients(self) -> None:
        """Forcibly close every live client connection. The server keeps
        running; clients auto-reconnect and replay. This is the supported way
        to exercise the reconnect path (e.g. from tests): a network-level drop
        cannot be scripted from the browser side -- Playwright's `set_offline`
        does not close already-established localhost websockets."""
        loop = self._background_event_loop
        if loop is None:
            return
        for connection, send_lock in tuple(self._live_connections.values()):
            asyncio.run_coroutine_threadsafe(
                _close_connection(connection, send_lock, code=1000), loop
            )

    def start(self) -> None:
        """Start the server."""

        # Start server thread.
        ready_sem = threading.Semaphore(value=1)
        ready_sem.acquire()
        self._server_thread = threading.Thread(
            target=lambda: self._background_worker(ready_sem),
            daemon=True,
        )
        self._server_thread.start()

        # Wait for ready signal from the background thread.
        ready_sem.acquire()

        # Exit the server thread when the main process exits. This would happen
        # automatically, but is nice to do explicitly to avoid some nanobind
        # reference leak warnings:
        # https://github.com/viser-project/viser/issues/518
        atexit.register(self.stop)

        # Broadcast buffer should be populated by the background worker.
        assert isinstance(self._broadcast_buffer, AsyncMessageBuffer)

    def stop(self) -> None:
        """Stop the server."""
        assert self._background_event_loop is not None
        assert self._stop_event is not None
        assert self._server_thread is not None

        # Unregister the atexit handler to prevent double-stop.
        atexit.unregister(self.stop)

        # Signal the background thread to stop.
        try:
            self._background_event_loop.call_soon_threadsafe(self._stop_event.set)
        except RuntimeError:
            # Event loop may already be closed during teardown.
            pass

        # Clean up the message buffers. This isn't really necessary, but helps
        # avoid "task destroyed" errors.
        self._broadcast_buffer.set_done()
        for client in list(self._client_state_from_id.values()):
            client.message_buffer.set_done()

        # Wait for the server thread to finish. The thread is daemonic, so an
        # expired timeout never blocks interpreter exit -- but a thread that's
        # still winding down at interpreter shutdown keeps server state and
        # user callbacks referenced from its frozen frames, which surfaces as
        # spurious leak reports from binding frameworks like nanobind. 1s is
        # generous for the wind-down (~0.5s observed under heavy GIL
        # contention) and costs nothing when teardown is fast: join() returns
        # as soon as the thread exits.
        # https://github.com/viser-project/viser/issues/744
        self._server_thread.join(timeout=1.0)

    def on_client_connect(
        self, cb: Callable[[WebsockClientConnection], None | Coroutine]
    ) -> None:
        """Attach a callback to run for newly connected clients."""
        self._client_connect_cb.append(cb)

    def on_client_disconnect(
        self, cb: Callable[[WebsockClientConnection], None | Coroutine]
    ) -> None:
        """Attach a callback to run when clients disconnect."""
        self._client_disconnect_cb.append(cb)

    @override
    def get_message_buffer(self) -> AsyncMessageBuffer:
        """Get the broadcast queue. Message will be sent to all clients."""
        return self._broadcast_buffer

    def flush(self) -> None:
        """Flush the outgoing message buffer for broadcasted messages. Any buffered
        messages will immediately be sent. (by default they are windowed)"""
        self._broadcast_buffer.flush()

    def flush_client(self, client_id: int) -> None:
        """Flush the outgoing message buffer for a particular client. Any buffered
        messages will immediately be sent. (by default they are windowed)"""
        # No-op if client is disconnected.
        client_state = self._client_state_from_id.get(client_id)
        if client_state is not None:
            client_state.message_buffer.flush()

    def _background_worker(self, ready_sem: threading.Semaphore) -> None:
        import rich

        host = self._host
        port = self._port
        message_class = self._message_class
        http_server_root = self._http_server_root

        # Need to make a new event loop for notebook compatbility.
        event_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(event_loop)
        self._stop_event = asyncio.Event()
        self._background_event_loop = event_loop
        self._broadcast_buffer = AsyncMessageBuffer(
            event_loop, persistent_messages=True
        )

        count_lock = asyncio.Lock()
        connection_count = 0
        total_connections = 0

        async def ws_handler(
            connection: websockets.asyncio.server.ServerConnection,
        ) -> None:
            """Handler for websocket connections."""
            async with count_lock:
                nonlocal connection_count
                client_id = ClientId(connection_count)
                connection_count += 1

                nonlocal total_connections
                total_connections += 1

            # Version check to make sure Viser server/client match.
            import viser

            # Extract client version from the selected subprotocol.
            client_version_str = "unknown"
            if connection.subprotocol is not None:
                if connection.subprotocol.startswith("viser-v"):
                    client_version_str = connection.subprotocol[7:].strip()

            if client_version_str != viser.__version__:
                rich.print(
                    f"[bold red](viser)[/bold red] Version mismatch - connection rejected. "
                    f"Client: '{client_version_str}', Server: '{viser.__version__}'"
                )
                await connection.close(
                    1002,
                    f"Version mismatch. Client: {client_version_str}, Server: {viser.__version__}",
                )
                return  # Exit handler to prevent further processing.

            client_state = _ClientHandleState(
                AsyncMessageBuffer(event_loop, persistent_messages=False),
                event_loop,
                self._broadcast_buffer,
            )
            client_connection = WebsockClientConnection(client_id, client_state)
            self._client_state_from_id[client_id] = client_state
            send_lock = asyncio.Lock()
            self._live_connections[client_id] = (connection, send_lock)

            def handle_incoming(message: Message) -> None:
                event_loop.create_task(
                    self._handle_incoming_message(client_id, message)
                )
                event_loop.create_task(
                    client_connection._handle_incoming_message(client_id, message)
                )

            # New connection callbacks.
            for cb in self._client_connect_cb:
                if inspect.iscoroutinefunction(cb):
                    await cb(client_connection)
                else:
                    cb(client_connection)

            if self._verbose:
                rich.print(
                    f"[bold](viser)[/bold] Connection opened ({client_id},"
                    f" {total_connections} total),"
                    f" {len(self._broadcast_buffer.message_from_id)} persistent"
                    " messages"
                )

            # For each client: infinite loop over producers (which send
            # messages) and consumers (which receive messages). Explicit
            # tasks, because gather() does NOT cancel siblings when one
            # raises: the consumer's ConnectionClosed left the broadcast
            # producer parked on message_event.wait() as a zombie -- its
            # window generator's finally (which releases the GC cursor) then
            # ran only when the NEXT broadcast woke it, and on a quiet server
            # the stale cursor pinned the GC deletion floor indefinitely.
            progress = _BroadcastProgress(self._broadcast_buffer, client_id)
            producer_consumer_tasks = [
                asyncio.create_task(coro)
                for coro in (
                    _message_producer(
                        connection,
                        client_state.message_buffer,
                        client_id,
                        send_lock=send_lock,
                        progress=progress,
                    ),
                    _message_producer(
                        connection,
                        self._broadcast_buffer,
                        client_id,
                        # End-of-replay marker: rides the BROADCAST buffer only
                        # (the per-client buffer has no persistent backlog).
                        backlog_done_message=self._backlog_done_message,
                        send_lock=send_lock,
                        progress=progress,
                    ),
                    _message_consumer(connection, handle_incoming, message_class),
                )
            ]
            try:
                await asyncio.gather(*producer_consumer_tasks)
            except (
                websockets.exceptions.ConnectionClosedOK,
                websockets.exceptions.ConnectionClosedError,
            ):
                # Expected disconnects -- swallow. Any other exit (CancelledError
                # on shutdown, an exception from a producer/consumer) still runs
                # the teardown below via `finally`, so client state can't leak
                # and disconnect callbacks always fire.
                pass
            finally:
                # Tear down the surviving siblings NOW (cancellation runs the
                # broadcast window generator's finally, releasing its GC
                # cursor deterministically); await them so no task outlives
                # its connection.
                for task in producer_consumer_tasks:
                    task.cancel()
                await asyncio.gather(*producer_consumer_tasks, return_exceptions=True)
                # We use a sentinel value to signal that the client producer thread
                # should exit.
                #
                # This is partially cosmetic: it allows us to safely finish pending
                # queue get() tasks, which suppresses a "Task was destroyed but it is
                # pending" error.
                client_state.message_buffer.set_done()

                # Remove client state up front, before the disconnect callbacks:
                # a callback that raises (or a CancelledError delivered at an
                # `await` inside this finally) must not be able to skip it and
                # leak the client. `pop(..., None)` keeps this idempotent.
                self._client_state_from_id.pop(client_id, None)
                self._live_connections.pop(client_id, None)
                # Drop this connection's broadcast GC cursor HERE, not only in
                # the generator's own finally: the idle broadcast producer can
                # stay parked (same zombie hazard as the explicit-tasks note
                # above), so its finally may not have run. pop() is idempotent
                # with the generator's own cleanup, whichever runs first.
                self._broadcast_buffer.generator_cursors.pop(client_id, None)
                total_connections -= 1

                # Disconnection callbacks.
                for cb in self._client_disconnect_cb:
                    if inspect.iscoroutinefunction(cb):
                        await cb(client_connection)
                    else:
                        cb(client_connection)
                if self._verbose:
                    rich.print(
                        f"[bold](viser)[/bold] Connection closed ({client_id},"
                        f" {total_connections} total)"
                    )

        # Host client on the same port as the websocket.
        file_cache: dict[Path, bytes] = {}
        file_cache_gzipped: dict[Path, bytes] = {}

        filter_added = False

        def viser_http_server(
            connection: ServerConnection,
            request: Request,
        ) -> Response | None:
            # <Hack>
            # Suppress errors for:
            # - https://github.com/python-websockets/websockets/issues/1513
            #    - (fixed in newer versions of websockets)
            # - https://github.com/python-websockets/websockets/issues/1606
            nonlocal filter_added
            if not filter_added:

                class NoHttpErrors(logging.Filter):
                    def filter(self, record):
                        return record.getMessage() not in (
                            "opening handshake failed",
                            "connection rejected (200 OK)",
                        )

                connection.logger.logger.addFilter(NoHttpErrors())  # type: ignore
                filter_added = True
            # </Hack>

            # Ignore websocket packets.
            if request.headers.get("Upgrade") == "websocket":
                return None

            # Strip out search params, get relative path. URL-decode so
            # percent-encoded traversal sequences (e.g. ``%2e%2e/``)
            # can't slip past the segment check below; normalize
            # backslashes to forward slashes so a Windows-style path
            # like ``foo\..\bar`` is also caught on Linux, where
            # ``pathlib`` would otherwise treat the whole thing as a
            # single literal filename.
            path = request.path
            path = path.partition("?")[0]
            path = _url_unquote(path).replace("\\", "/")

            # Reject path traversal by checking URL segments, not by
            # comparing resolved paths. Under Bazel/uv runfile trees,
            # http_server_root and the files inside it can pass through
            # independent symlinks (e.g. uv hardlinks individual files
            # from a shared cache), so Path.resolve() places a
            # legitimate child outside the resolved root.
            #
            # Skipping the resolved-path check means we no longer
            # validate that symlinks inside http_server_root stay
            # within it. That is fine here: http_server_root is set
            # by the application, not by user input, so the only
            # attacker-controlled component is the URL path.
            segments = [s for s in path.split("/") if s and s != "."]
            if any(s == ".." for s in segments):
                return Response(http.HTTPStatus.NOT_FOUND, "NOT FOUND", Headers())
            relpath = "/".join(segments) if segments else "index.html"
            assert http_server_root is not None
            source_path = http_server_root / relpath
            # ``is_file()`` (not ``exists()``) so a request resolving to a
            # directory returns a clean 404 instead of raising
            # ``IsADirectoryError`` on ``read_bytes()`` below (-> a 500).
            if not source_path.is_file():
                return Response(http.HTTPStatus.NOT_FOUND, "NOT FOUND", Headers())

            use_gzip = "gzip" in request.headers.get("Accept-Encoding", "")

            # First, try some known MIME types. Using guess_type() can cause
            # problems for Javascript on some Windows machines.
            #
            # Some references:
            #     https://github.com/viser-project/viser/issues/256#issuecomment-2369684252
            #     https://bugs.python.org/issue43975
            #     https://github.com/golang/go/issues/32350#issuecomment-525111557
            #
            # We're assuming UTF-8, this is mostly reasonable but might want to revisit.
            mime_type = {
                ".css": "text/css; charset=utf-8",
                ".gif": "image/gif",
                ".htm": "text/html; charset=utf-8",
                ".html": "text/html; charset=utf-8",
                ".jpg": "image/jpeg",
                ".js": "application/javascript",
                ".wasm": "application/wasm",
                ".pdf": "application/pdf",
                ".png": "image/png",
                ".svg": "image/svg+xml",
                ".xml": "text/xml; charset=utf-8",
            }.get(Path(path).suffix.lower(), None)
            if mime_type is None:
                mime_type = mimetypes.guess_type(relpath)[0]
            if mime_type is None:
                mime_type = "application/octet-stream"

            if source_path not in file_cache:
                file_cache[source_path] = source_path.read_bytes()
            if use_gzip:
                if source_path not in file_cache_gzipped:
                    file_cache_gzipped[source_path] = gzip.compress(
                        file_cache[source_path]
                    )
                response_payload = file_cache_gzipped[source_path]
            else:
                response_payload = file_cache[source_path]

            response_headers = {
                "Content-Type": mime_type,
                "Content-Length": str(len(response_payload)),
                "Content-Encoding": "gzip" if use_gzip else "identity",
            }

            # Try to read + send over file.
            return Response(
                http.HTTPStatus.OK,
                "OK",
                websockets.datastructures.Headers(**response_headers),
                response_payload,
            )
            # return (http.HTTPStatus.OK, response_headers, response_payload)

        async def start_server() -> None:
            port_attempt = port
            for _ in range(1000):
                try:
                    async with websockets.asyncio.server.serve(
                        ws_handler,
                        host,
                        port_attempt,
                        # Increase ws message size limit to 50MB to allow large messages.
                        # (e.g. via client.get_render()).
                        max_size=50 * 1024 * 1024,
                        # Compression can be too slow for our use cases.
                        compression=None,
                        process_request=(
                            viser_http_server if http_server_root is not None else None
                        ),
                        # Accept connections with version-based protocol and extract version in handler.
                        subprotocols=None,
                        select_subprotocol=lambda _, subprotocols: next(
                            (
                                Subprotocol(p)
                                for p in subprotocols
                                if p.startswith("viser-v")
                            ),
                            None,
                        ),
                    ) as serve_future:
                        assert serve_future.server is not None
                        # Report the port actually BOUND, not the one
                        # requested: with port=0 the OS assigns an ephemeral
                        # port, and echoing the 0 back made get_port() (and
                        # the printed URLs) useless.
                        bound_sockets = serve_future.server.sockets
                        self._port = (
                            bound_sockets[0].getsockname()[1]
                            if bound_sockets
                            else port_attempt
                        )
                        ready_sem.release()
                        assert self._stop_event is not None
                        await self._stop_event.wait()
                        # Stop listening right away, for servers that are
                        # started on the same port.
                        serve_future.server.close()
                        await asyncio.gather(
                            *(
                                _close_connection(connection, send_lock, code=1001)
                                for connection, send_lock in tuple(
                                    self._live_connections.values()
                                )
                            ),
                            return_exceptions=True,
                        )
                        return
                except OSError:  # Port not available.
                    port_attempt += 1
                    continue

        event_loop.run_until_complete(start_server())
        rich.print("[bold](viser)[/bold] Server stopped")

        # Clean up the event loop to prevent reference leaks.
        event_loop.stop()
        event_loop.close()


def _remap_binary_placeholder_indices(obj: Any, index_remap: list[int]) -> None:
    """Rewrite the ``__binary_index`` of every binary placeholder (see
    ``Message.as_serializable_dict``) through ``index_remap``. Placeholder
    dicts are mutated in place; containers are only traversed, never
    replaced."""
    if isinstance(obj, dict):
        if is_binary_placeholder(obj):
            obj["__binary_index"] = index_remap[obj["__binary_index"]]
        else:
            for value in obj.values():
                _remap_binary_placeholder_indices(value, index_remap)
    elif isinstance(obj, (list, tuple)):
        for value in obj:
            _remap_binary_placeholder_indices(value, index_remap)


# Pre-allocated padding bytes for 8-byte alignment.
_ALIGNMENT_PADDING = tuple(b"\x00" * i for i in range(8))


def _append_aligned_buffers(
    parts: list[bytes | memoryview],
    binary_buffers: list[memoryview],
    current_offset: int,
) -> None:
    """Append binary buffers to `parts` with 8-byte alignment padding."""
    for buf in binary_buffers:
        padding = (8 - (current_offset % 8)) % 8
        if padding:
            parts.append(_ALIGNMENT_PADDING[padding])
            current_offset += padding
        parts.append(buf)
        current_offset += buf.nbytes


_FRAGMENT_BYTES = 1 << 20
"""Payloads are sent as websocket fragments of about this size. Each fragment is
copied into transport buffers, so fragmenting bounds how much memory a large
scene transiently needs, and lets the event loop run between fragments."""

_REPLAY_SPLIT_BYTES = 8 << 20
"""While replaying a connection's backlog, start a new payload after this many
bytes. Big scenes then appear progressively, and the client can free
each payload's memory as the nodes in it are removed."""

_LIVE_SPLIT_BYTES = 64 << 20
"""Same as above, but for live messages. Much larger, since splitting a window
breaks up `atomic()` blocks; it only needs to keep payloads well below browser
limits on message/ArrayBuffer sizes."""


def _encode_payload(
    messages: list[dict[str, Any]],
    binary_buffers: list[memoryview],
    zstd: zstandard.ZstdCompressor,
) -> list[bytes | memoryview]:
    """Encode serialized messages into the parts of a wire payload. See
    :func:`_message_producer` for the format."""
    inner = msgspec.msgpack.encode(
        {
            "messages": messages,
            "timestampSec": time.perf_counter(),
            "binaryBufferLengths": [b.nbytes for b in binary_buffers],
        }
    )
    compressed = zstd.compress(inner)
    parts: list[bytes | memoryview] = [
        len(inner).to_bytes(8, "little"),
        len(compressed).to_bytes(8, "little"),
        compressed,
    ]
    _append_aligned_buffers(parts, binary_buffers, 16 + len(compressed))
    return parts


def _fragments_from_parts(
    parts: list[bytes | memoryview],
) -> Generator[bytes | memoryview, None, None]:
    """Regroup payload parts into fragments: small parts are joined, large ones
    are split, without ever materializing the full payload."""
    pending: list[bytes | memoryview] = []
    pending_size = 0
    for part in parts:
        if pending and pending_size + len(part) > _FRAGMENT_BYTES:
            yield b"".join(pending)
            pending = []
            pending_size = 0
        if len(part) < _FRAGMENT_BYTES:
            pending.append(part)
            pending_size += len(part)
        else:
            view = memoryview(part)
            for start in range(0, len(view), _FRAGMENT_BYTES):
                yield view[start : start + _FRAGMENT_BYTES]
    if pending:
        yield b"".join(pending)


async def _send_parts(
    websocket: ServerConnection,
    parts: list[bytes | memoryview],
    send_lock: asyncio.Lock,
) -> None:
    # A connection has two producers: one for broadcasted messages, and one for
    # its own. websockets makes other sends wait while a fragmented message is
    # being sent, but isn't fair about who goes next. Without this lock, which is
    # first-come first-served, a steady stream of large broadcasts would starve
    # per-client messages.
    async with send_lock:
        if sum(len(p) for p in parts) <= _FRAGMENT_BYTES:
            await websocket.send(b"".join(parts))
        else:
            await websocket.send(_fragments_from_parts(parts))


def _num_inline_bytes(serialized: dict[str, Any]) -> int:
    """Size of values like images, files, and HTML."""
    total = 0
    for value in serialized.values():
        if type(value) is bytes or type(value) is str:
            total += len(value)
        elif type(value) is dict:
            total += _num_inline_bytes(value)
    return total


async def _send_window(
    websocket: ServerConnection,
    buffer: AsyncMessageBuffer,
    window: MessageWindow,
    split_bytes: int,
    zstd: zstandard.ZstdCompressor,
    send_lock: asyncio.Lock,
) -> None:
    """Encode and send a window of messages, as multiple payloads if it contains
    more than `split_bytes` of data."""
    # Clients that are caught up with a stream wake together and see identical
    # windows: only encode those once.
    parts = buffer.get_cached_encoding(window)
    if parts is not None:
        await _send_parts(websocket, parts, send_lock)
        return

    messages: list[dict[str, Any]] = []
    binary_buffers: list[memoryview] = []
    num_bytes = 0
    split = False
    for message in window:
        num_buffers = len(binary_buffers)
        messages.append(message.as_serializable_dict(binary_buffers))
        num_bytes += sum(b.nbytes for b in binary_buffers[num_buffers:])
        num_bytes += _num_inline_bytes(messages[-1])
        if num_bytes >= split_bytes and message is not window[-1]:
            parts = _encode_payload(messages, binary_buffers, zstd)
            await _send_parts(websocket, parts, send_lock)
            messages, binary_buffers = [], []
            num_bytes = 0
            split = True
    parts = _encode_payload(messages, binary_buffers, zstd)
    buffer.cache_encoding(window, None if split else parts)
    await _send_parts(websocket, parts, send_lock)


async def _close_connection(
    websocket: ServerConnection, send_lock: asyncio.Lock, code: int
) -> None:
    # If a connection is closed while a fragmented message is being sent, then
    # it's closed abnormally and the message is lost. The lock isn't released, so
    # there won't be any other ones.
    try:
        await asyncio.wait_for(send_lock.acquire(), timeout=10.0)
    except asyncio.TimeoutError:
        pass
    await websocket.close(code)


class _BroadcastProgress:
    """Tracks which broadcasted messages were sent to a client."""

    def __init__(self, buffer: AsyncMessageBuffer, client_id: int) -> None:
        self.buffer = buffer
        self.client_id = client_id
        self._sending = False
        self._last_sent_id = -1
        self._waiter: asyncio.Future[None] | None = None

    @contextlib.contextmanager
    def sending(self) -> Generator[None, None, None]:
        """Should be used while sending a window from the buffer."""
        last_id = self.buffer.generator_cursors[self.client_id]
        self._sending = True
        yield
        self._sending = False
        self._last_sent_id = last_id
        self._wake()

    def _wake(self) -> None:
        if self._waiter is not None and not self._waiter.done():
            self._waiter.set_result(None)

    async def wait(self, message_id: int) -> None:
        """Wait until all messages up to an ID were sent.

        Atomic blocks keep messages from being sent. We give up on long ones: they
        could be waiting for a response to the message that's waiting for us."""
        loop = asyncio.get_running_loop()
        while self.buffer.atomic_duration() < 0.1:
            last_sent_id = self._last_sent_id
            if not self._sending:
                # Includes messages that were skipped.
                last_sent_id = self.buffer.generator_cursors.get(self.client_id, -1)
            if last_sent_id >= message_id:
                return
            self._waiter = loop.create_future()
            timer = loop.call_later(0.05, self._wake)
            try:
                await self._waiter
            finally:
                timer.cancel()


async def _message_producer(
    websocket: ServerConnection,
    buffer: AsyncMessageBuffer,
    client_id: int,
    send_lock: asyncio.Lock,
    progress: _BroadcastProgress,
    backlog_done_message: Message | None = None,
) -> None:
    """Infinite loop to broadcast windows of messages from a buffer.

    Wire format (hybrid zstd-compressed msgpack + raw binary buffers):
    - Binary arrays (numpy) are extracted from messages and replaced with
      tagged placeholder dicts so msgpack.encode() doesn't walk large arrays.
    - Raw binary data is appended uncompressed after the zstd-compressed
      msgpack, with 8-byte alignment padding.
    - On the JS side, typed array views (Float32Array, etc.) are created
      directly into the WebSocket's ArrayBuffer -- zero-copy for binary data.

    Binary data is left uncompressed because float/int arrays (point clouds,
    meshes) compress poorly, and at 30-60fps the zstd compress+decompress
    cost adds up. Zero-copy is more valuable than modest compression.

    Layout:
      [8 bytes] decompressed size of msgpack (little-endian uint64)
      [8 bytes] compressed size of msgpack (little-endian uint64)
      [N bytes] zstd-compressed msgpack payload
      [P bytes] padding to 8-byte alignment
      [M bytes] concatenated binary buffers (each 8-byte aligned)
    """
    window_generator = buffer.window_generator(
        client_id, backlog_done_message=backlog_done_message
    )
    zstd = zstandard.ZstdCompressor(level=1)
    replaying = backlog_done_message is not None
    try:
        while not buffer.done:
            try:
                outgoing = await window_generator.__anext__()
            except StopAsyncIteration:
                break

            send_args = (
                _REPLAY_SPLIT_BYTES if replaying else _LIVE_SPLIT_BYTES,
                zstd,
                send_lock,
            )
            if buffer is progress.buffer:
                with progress.sending():
                    await _send_window(websocket, buffer, outgoing, *send_args)
            else:
                for i, message in enumerate(outgoing):
                    if message.after_broadcast_id == -1:
                        continue
                    # Other messages are more urgent.
                    before, outgoing = outgoing.split(i)
                    if len(before) > 0:
                        await _send_window(websocket, buffer, before, *send_args)
                    await progress.wait(max(m.after_broadcast_id for m in outgoing))
                    break
                await _send_window(websocket, buffer, outgoing, *send_args)

            # The end-of-replay marker is always last in its window.
            if outgoing[-1] is backlog_done_message:
                replaying = False

            # Don't keep arrays alive while waiting for the next window.
            del outgoing

            # send() only yields to the event loop under backpressure. Let
            # other connections and incoming messages interleave with long
            # replays.
            if replaying:
                await asyncio.sleep(0)
    finally:
        # Close the generator DETERMINISTICALLY. A cancellation delivered at
        # `websocket.send` leaves the generator suspended at its yield --
        # exiting the async-for does NOT close it, so its finallys (the GC
        # cursor pop, the flush-waiter cancel) would otherwise run only at a
        # later garbage-collection pass. aclose() raises GeneratorExit at the
        # yield and runs them now, before this producer task completes.
        await window_generator.aclose()


async def _message_consumer(
    websocket: ServerConnection,
    handle_message: Callable[[Message], None],
    message_class: type[Message],
) -> None:
    """Infinite loop waiting for and then handling incoming messages."""
    while True:
        raw = await websocket.recv()
        assert isinstance(raw, bytes)
        message = message_class.deserialize(raw)
        handle_message(message)


def error_print_wrapper(inner: Callable[[], Any]) -> Callable[[], None]:
    """Wrap a Callable to print error messages when they happen.

    This can be helpful for jobs submitted to ThreadPoolExecutor instances, which, by
    default, will suppress error messages until returned futures are awaited.
    """

    def wrapped() -> None:
        try:
            inner()
        except Exception as e:
            import traceback as tb

            tb.print_exception(type(e), e, e.__traceback__, limit=100)

    return wrapped
