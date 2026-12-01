from __future__ import annotations

import asyncio
import collections
import contextlib
import dataclasses
import sys
import threading
import time
from asyncio.events import AbstractEventLoop
from typing import (
    Any,
    AsyncGenerator,
    Callable,
    Deque,
    Dict,
    Generator,
    List,
    Optional,
    Set,
    Tuple,
)

from ._messages import Message

_MAX_CACHED_ENCODING_BYTES = 4 << 20


class MessageWindow(List[Message]):
    """Messages that are sent together."""

    def __init__(self) -> None:
        super().__init__()
        self.ids: List[int] = []
        """Buffer ids of the messages, excluding the end-of-replay marker."""

    def split(self, index: int) -> Tuple[MessageWindow, MessageWindow]:
        """Split into windows that are before and after an index."""
        before, after = MessageWindow(), MessageWindow()
        before.extend(self[:index])
        before.ids = self.ids[:index]
        after.extend(self[index:])
        after.ids = self.ids[index:]
        return before, after


@dataclasses.dataclass
class AsyncMessageBuffer:
    """Async iterable for keeping a persistent buffer of messages.

    Uses heuristics on message names to automatically cull out redundant messages."""

    event_loop: AbstractEventLoop
    persistent_messages: bool
    message_event: asyncio.Event = dataclasses.field(default_factory=asyncio.Event)
    flush_event: asyncio.Event = dataclasses.field(default_factory=asyncio.Event)

    message_counter: int = 0
    message_from_id: Dict[int, Message] = dataclasses.field(default_factory=dict)
    id_from_redundancy_key: Dict[str, int] = dataclasses.field(default_factory=dict)
    ids_from_entity_state_key: Dict[Tuple[str, str], Set[int]] = dataclasses.field(
        default_factory=dict
    )
    """Buffered per-entity state messages, indexed by
    ``Message.entity_state_key()``. Keeps same-name replacement, remove-time
    update purges, and the GC sweep O(per-entity messages) instead of
    O(buffer). Maintained under ``buffer_lock`` by every path that inserts
    into or deletes from ``message_from_id``."""

    tombstone_ids: Set[int] = dataclasses.field(default_factory=set)
    """Ids of buffered ``lifecycle_phase == "remove"`` messages, so the
    connect-time GC doesn't scan the whole buffer for them. Maintained alongside
    the entity-state index."""

    buffer_lock: threading.Lock = dataclasses.field(default_factory=threading.Lock)
    """Lock to prevent race conditions when pushing messages from different threads."""

    max_window_size: int = 1024
    """Cap on messages per window. This bounds how long the event loop spends
    gathering/encoding one window; array payloads are bounded separately, by
    the producer splitting windows on encoded bytes."""
    window_duration_sec: float = 1.0 / 60.0
    done: bool = False
    atomic_counter: int = 0
    _atomic_start_time: float = 0.0
    _atomic_thread_ids: List[int] = dataclasses.field(default_factory=list)
    _wake_scheduled: bool = False
    """True while a ``_wake`` callback is queued on the event loop. Pushes
    coalesce onto it, since each ``call_soon_threadsafe`` costs a self-pipe write."""

    _wake_scheduled_time: float = 0.0
    _wake_blocked: bool = False
    """True if the last wake was during an atomic block, when nothing can be sent."""

    _warned_push_after_done: bool = False
    """One-shot latch for the dead-connection write warning in push()."""

    _sanctioned_dead_writes: int = 0
    """Nesting depth of ``sanctioned_dead_writes()`` scopes; nonzero
    suppresses the dead-connection write warning."""

    generator_cursors: Dict[int, int] = dataclasses.field(default_factory=dict)
    """Per-active-connection consumption cursors (client id -> last message id
    that connection's window generator has drained). Written by each generator
    as it advances (int dict writes are atomic under the GIL); read under
    ``buffer_lock`` by the garbage collector, which may only delete messages
    that EVERY active generator has consumed -- a shared "any messages
    pending?" event is not a consumption watermark, since a backpressured
    client's cursor can sit arbitrarily far behind it."""

    _encoding_cache: Optional[Tuple[MessageWindow, List[Any]]] = None
    """Most recently encoded window and its wire payload. See
    ``get_cached_encoding()``."""

    def get_cached_encoding(self, window: MessageWindow) -> Optional[List[Any]]:
        """Encoded payload for a window, if another consumer just encoded the
        exact same messages. Event loop only."""
        if self._encoding_cache is None:
            return None
        cached_window, parts = self._encoding_cache
        # By id: messages may be mutated and then pushed again. The marker doesn't
        # have an id, and is always last.
        if (
            cached_window.ids == window.ids
            and len(cached_window) == len(window)
            and cached_window[-1] is window[-1]
        ):
            return parts
        return None

    def cache_encoding(self, window: MessageWindow, parts: Optional[List[Any]]) -> None:
        """Share an encoded window with other consumers. ``None`` clears. Event
        loop only."""
        # Don't pin payloads in memory if there's nobody to share them with, or
        # if they're big: arrays are cheap to re-encode, so there's little to
        # gain from holding on to them.
        if (
            parts is not None
            and len(self.generator_cursors) > 1
            and sum(memoryview(p).nbytes for p in parts) <= _MAX_CACHED_ENCODING_BYTES
        ):
            self._encoding_cache = (window, parts)
        else:
            self._encoding_cache = None

    @contextlib.contextmanager
    def sanctioned_dead_writes(self) -> Generator[None, None, None]:
        """Suppress the dead-connection write warning for pushes inside this
        scope. For cleanup emits that removal paths perform on behalf of the
        user (e.g. the empty interaction-bindings broadcasts in a scene
        node's ``remove()``): on a dead buffer they are benign no-ops, same
        as the removal messages themselves. The depth is adjusted under
        ``buffer_lock`` so concurrent scopes can't lose an update and wedge
        the counter; a concurrent unsanctioned push slipping through
        unwarned is still acceptable for a best-effort diagnostic."""
        with self.buffer_lock:
            self._sanctioned_dead_writes += 1
        try:
            yield
        finally:
            with self.buffer_lock:
                self._sanctioned_dead_writes -= 1

    def pop_message_locked(self, message_id: int) -> Optional[Message]:
        """Delete one message from the buffer and every index that refers to
        it, returning the message (or None if the id is absent). The caller
        must hold ``buffer_lock``: this is THE single deletion primitive, so
        the redundancy and entity-state indices cannot drift from
        ``message_from_id``."""
        message = self.message_from_id.pop(message_id, None)
        if message is None:
            return None
        self.tombstone_ids.discard(message_id)
        # Unmap the redundancy slot only if it still points at THIS message:
        # slots for colliding keys point at the newest holder, and a blind
        # pop here would orphan that newer message's mapping.
        redundancy_key = message.redundancy_key()
        if self.id_from_redundancy_key.get(redundancy_key) == message_id:
            del self.id_from_redundancy_key[redundancy_key]
        entity_key = message.entity_state_key()
        if entity_key is not None:
            ids = self.ids_from_entity_state_key.get(entity_key)
            if ids is not None:
                ids.discard(message_id)
                if not ids:
                    del self.ids_from_entity_state_key[entity_key]
        return message

    def remove_from_buffer(self, match_fn: Callable[[Message], bool]) -> None:
        """Remove messages that match some condition."""

        with self.buffer_lock:
            # Remove messages that match the condition.
            for id in [
                id for id, message in self.message_from_id.items() if match_fn(message)
            ]:
                self.pop_message_locked(id)

    def remove_entity_state_from_buffer(self, entity_type: str, entity_id: str) -> None:
        """Purge every buffered message carrying per-entity state for one
        entity -- exactly the messages ``targets_entity_state`` matches, via
        the entity-state index rather than a full-buffer scan. Used by
        same-name scene node replacement, where a per-add O(buffer) scan
        made re-add loops quadratic in scene size."""
        with self.buffer_lock:
            ids = self.ids_from_entity_state_key.get((entity_type, entity_id))
            if not ids:
                return
            for message_id in tuple(ids):
                self.pop_message_locked(message_id)

    def has_unseen_removal(self, redundancy_key: str) -> bool:
        """True if the buffered message for a redundancy key is a removal that
        some active consumer hasn't reached yet."""
        with self.buffer_lock:
            message_id = self.id_from_redundancy_key.get(redundancy_key)
            return message_id in self.tombstone_ids and any(
                cursor < message_id for cursor in tuple(self.generator_cursors.values())
            )

    def push(self, message: Message) -> None:
        """Push a new message to our buffer, and remove old redundant ones."""

        assert isinstance(message, Message)

        # A done buffer has no producer left to drain it: for a per-client
        # buffer this means the client disconnected, and anything pushed via
        # a stale handle silently accumulates forever. Warn ONCE per buffer
        # so the dead-handle write is diagnosable without spamming loops
        # that keep animating a departed client's elements. Removal messages
        # are exempt: releasing elements of a departed client (e.g. inside
        # on_client_disconnect, which runs after the buffer is closed) is
        # ordinary cleanup, and a remove on a dead connection is a benign
        # no-op rather than a leak in the making.
        if (
            self.done
            and not self._warned_push_after_done
            and message.lifecycle_phase != "remove"
            and self._sanctioned_dead_writes == 0
        ):
            self._warned_push_after_done = True
            import warnings

            warnings.warn(
                f"Queued a {type(message).__name__} on a closed connection "
                "(e.g. via a handle owned by a disconnected client, or after "
                "the server stopped); it will never be delivered.",
                stacklevel=4,
            )

        # Pre-compute per-message keys outside the lock.
        redundancy_key = message.redundancy_key()
        entity_key = message.entity_state_key()
        purge_entity_type: str | None = None
        purge_entity_id: str | None = None
        if (
            message.lifecycle_phase == "remove"
            and message.entity_type is not None
            and message.entity_id_field is not None
        ):
            purge_entity_type = message.entity_type
            purge_entity_id = getattr(message, message.entity_id_field)

        with self.buffer_lock:
            # On Remove, drop pending Updates for the same entity so a
            # removed entity leaves no residue in the buffer. (Create+Remove
            # coalesce via the redundancy key below; Updates use a separate
            # namespace, so they need explicit purging.) Resolved through the
            # entity-state index; the phase-less name-keyed messages that
            # share the bucket are left for remove()'s own explicit
            # empty-binding broadcasts.
            if purge_entity_type is not None:
                assert purge_entity_id is not None
                indexed_ids = self.ids_from_entity_state_key.get(
                    (purge_entity_type, purge_entity_id)
                )
                if indexed_ids:
                    for mid in tuple(indexed_ids):
                        if self.message_from_id[mid].lifecycle_phase is not None:
                            self.pop_message_locked(mid)

            new_message_id = self.message_counter
            self.message_from_id[new_message_id] = message
            self.message_counter += 1
            if message.lifecycle_phase == "remove":
                self.tombstone_ids.add(new_message_id)
            if entity_key is not None:
                ids = self.ids_from_entity_state_key.get(entity_key)
                if ids is None:
                    ids = self.ids_from_entity_state_key[entity_key] = set()
                ids.add(new_message_id)

            # If an existing message with the same key already exists in our buffer, we
            # don't need the old one anymore. :-)
            if redundancy_key is not None:
                old_message_id = self.id_from_redundancy_key.get(redundancy_key)
                if old_message_id is not None:
                    self.pop_message_locked(old_message_id)
                self.id_from_redundancy_key[redundancy_key] = new_message_id

            # Notify consumers that a new message is available. If we're in an
            # atomic block, this will happen when atomic_end() is called.
            if self.atomic_counter == 0:
                self._schedule_wake()
        if self.atomic_counter == 0:
            self._yield_if_starved()

    def _yield_if_starved(self) -> None:
        """Let the event loop run, if it hasn't been able to for a while. Threads
        that push in a tight loop can otherwise keep it waiting for the GIL, or
        always start another atomic block before messages can be sent."""
        now = time.monotonic()
        if (
            self._wake_scheduled
            and now - self._wake_scheduled_time > 0.002
            and not self.done
            and self.event_loop is not asyncio._get_running_loop()
        ):
            self._wake_scheduled_time = now
            # Not zero: the GIL needs to be released for long enough. Sleeps on
            # Windows took ~16 ms before Python 3.11.
            if sys.platform != "win32" or sys.version_info >= (3, 11):
                time.sleep(0.0005)

    def _schedule_wake(self) -> None:
        """Pulse ``message_event`` from the event loop, unless that's already
        scheduled or nobody is listening."""
        # A consumer registers its cursor BEFORE reading message_counter, so if
        # we see no cursors here then any consumer that shows up later will
        # observe the message we just pushed.
        if self._wake_scheduled or not self.generator_cursors:
            return
        try:
            # Set before scheduling: the event loop may run _wake(), which clears
            # the flag, before call_soon_threadsafe() returns.
            self._wake_scheduled = True
            if not self._wake_blocked:
                self._wake_scheduled_time = time.monotonic()
            self.event_loop.call_soon_threadsafe(self._wake)
        except BaseException as e:
            # Includes interrupts: nothing would be delivered again if the flag
            # stayed set. An extra wake is harmless.
            self._wake_scheduled = False
            # Event loop already closed (write after stop()); messages are
            # buffered, and a closed loop has no consumer to wake -- same
            # tolerance as set_done().
            if not isinstance(e, RuntimeError):
                raise

    def _wake(self) -> None:
        # Order matters: a push landing after the flag clears schedules a new
        # wake, and one landing before it is covered by the set() below.
        self._wake_scheduled = False
        self._wake_blocked = self.atomic_counter > 0
        self.message_event.set()

    def atomic_start(self) -> None:
        """Start an atomic block. No new messages/windows should be sent."""
        # Locked: `atomic()` is public and may be entered from multiple threads,
        # and `+=`/`-=` are non-atomic read-modify-writes. A lost update would
        # leave the counter stuck != 0 and stall message delivery permanently.
        with self.buffer_lock:
            if self.atomic_counter == 0:
                self._atomic_start_time = time.monotonic()
            self.atomic_counter += 1
            self._atomic_thread_ids.append(threading.get_ident())

    def atomic_end(self) -> None:
        """End an atomic block."""
        with self.buffer_lock:
            self.atomic_counter -= 1
            if threading.get_ident() in self._atomic_thread_ids:
                self._atomic_thread_ids.remove(threading.get_ident())
            if self.atomic_counter > 0:
                return
            self._atomic_thread_ids.clear()
            if not self.generator_cursors:
                return
        self._schedule_wake()
        # Consumers that woke up during the block have been waiting for longer.
        self._wake_scheduled_time = min(
            self._wake_scheduled_time, self._atomic_start_time
        )
        if self.event_loop is asyncio._get_running_loop():
            # Otherwise, we could miss gaps of a single iteration.
            self._wake()
        else:
            self._yield_if_starved()

    def in_atomic_block(self) -> bool:
        """Whether the current thread is in an atomic block."""
        return threading.get_ident() in self._atomic_thread_ids

    def atomic_duration(self) -> float:
        """Seconds since the current atomic block started, or 0.0 if we're not in
        one."""
        with self.buffer_lock:
            if self.atomic_counter == 0:
                return 0.0
            return time.monotonic() - self._atomic_start_time

    def flush(self) -> None:
        """Flush the message buffer; signals to yield a message window immediately."""
        try:
            self.event_loop.call_soon_threadsafe(self.flush_event.set)
        except RuntimeError:
            # Event loop already closed (teardown); nothing to wake.
            pass

    def set_done(self) -> None:
        """Set the done flag. Kills the generator."""
        self.done = True

        try:
            # Pulse message event to make sure we aren't waiting for a new message.
            self.event_loop.call_soon_threadsafe(self.message_event.set)

            # Pulse flush event to skip any windowing delay.
            self.event_loop.call_soon_threadsafe(self.flush_event.set)
        except RuntimeError:
            # Event loop may already be closed during teardown.
            pass

    def window_generator(
        self, client_id: int, backlog_done_message: Message | None = None
    ) -> AsyncGenerator[MessageWindow, None]:
        """Async iterator over messages. Loops infinitely, and waits when no messages
        are available.

        When `backlog_done_message` is given, it is injected into the stream
        exactly once, immediately after the last message that was already
        buffered when this generator was CREATED -- an explicit end-of-replay
        marker for a (re)connecting client. The boundary is captured eagerly
        here (an async generator's body does not run until first iteration,
        which would fold live messages pushed in between into the backlog and
        let them precede the marker). The marker is never stored in the
        buffer (each connection gets its own), so it has no redundancy/
        coalescing semantics."""
        # The replay boundary: everything at or below this id is backlog the
        # client must consume before the marker; everything above is live.
        # (Captured HERE eagerly; the cursor registration is inside the
        # generator body instead -- a generator that is never iterated, e.g.
        # a producer that observes buffer.done before its first __anext__,
        # never runs its body OR its finally, so an eager registration here
        # would leak. An unstarted generator has consumed nothing and needs
        # no cursor: purging under a not-yet-registered new client is this
        # GC's intended behavior.)
        backlog_last_id = self.message_counter - 1
        return self._window_loop(client_id, backlog_last_id, backlog_done_message)

    async def _window_loop(
        self,
        client_id: int,
        backlog_last_id: int,
        backlog_done_message: Message | None,
    ) -> AsyncGenerator[MessageWindow, None]:
        last_sent_id = -1
        # Ids to visit next, when there's a long gap to cross (see below).
        pending_ids: Deque[int] = collections.deque()
        backlog_done_pending = backlog_done_message is not None
        next_yield_time = 0.0
        flush_wait = self.event_loop.create_task(self.flush_event.wait())
        # Register this connection's consumption cursor (see
        # generator_cursors) for the garbage collector's deletion floor;
        # inside the try so the finally that drops it is guaranteed to pair.
        self.generator_cursors[client_id] = last_sent_id
        try:
            while not self.done:
                window = MessageWindow()
                most_recent_message_id = self.message_counter - 1
                # D51: the end-of-replay marker goes IMMEDIATELY after the
                # connection's captured backlog. Cap the pre-marker windows at
                # the boundary so a live message pushed since connect cannot
                # slip in front of the marker; the live tail drains in the
                # next window.
                if backlog_done_pending:
                    most_recent_message_id = min(
                        most_recent_message_id, backlog_last_id
                    )
                while (
                    last_sent_id < most_recent_message_id
                    and len(window) < self.max_window_size
                    # We should only be polling for new messages if we aren't
                    # in an atomic block.
                    and self.atomic_counter == 0
                ):
                    # Advance to the next id. Ids are never reused, so most of
                    # the range up to message_counter can be holes left by
                    # coalesced updates. When the gap is large, visit only the
                    # ids that are actually buffered instead of walking it.
                    # (Dicts are insertion-ordered and ids are ascending.)
                    if (
                        not pending_ids
                        and most_recent_message_id - last_sent_id > self.max_window_size
                    ):
                        with self.buffer_lock:
                            # From newest to oldest: the cost shouldn't depend
                            # on how much older state there is.
                            for i in reversed(self.message_from_id):
                                if i <= last_sent_id:
                                    break
                                pending_ids.appendleft(i)
                        if not pending_ids:
                            last_sent_id = most_recent_message_id
                            break
                    if pending_ids:
                        if pending_ids[0] > most_recent_message_id:
                            last_sent_id = most_recent_message_id
                            break
                        last_sent_id = pending_ids.popleft()
                    else:
                        last_sent_id += 1

                    if self.persistent_messages:
                        message = self.message_from_id.get(last_sent_id, None)
                    else:
                        # If we're not persisting messages, remove them from
                        # the buffer.
                        with self.buffer_lock:
                            message = self.pop_message_locked(last_sent_id)

                    if (
                        message is not None
                        and message.excluded_self_client != client_id
                    ):
                        window.append(message)
                        window.ids.append(last_sent_id)

                # Advance this connection's consumption cursor: everything at
                # or below last_sent_id is either in `window` (about to be
                # sent) or skipped, so the GC may delete it without this
                # client losing it.
                self.generator_cursors[client_id] = last_sent_id

                if (
                    backlog_done_pending
                    and last_sent_id >= backlog_last_id
                    and self.atomic_counter == 0
                ):
                    # Backlog fully drained (or empty at connect): mark the
                    # end of the replay in-stream, ordered before any live
                    # message that lands after this window.
                    backlog_done_pending = False
                    assert backlog_done_message is not None
                    window.append(backlog_done_message)

                # An atomic block is keeping us from sending messages.
                blocked = len(window) == 0 and (
                    last_sent_id < most_recent_message_id or backlog_done_pending
                )

                if len(window) > 0:
                    # Yield a window!
                    next_yield_time = self.event_loop.time() + self.window_duration_sec
                    yield window
                else:
                    # Wait for a new message to come in, or for an atomic block to
                    # end.
                    await self.message_event.wait()
                    self.message_event.clear()

                # Add a delay if either (a) we failed to yield or (b) there's
                # currently no messages to send. Otherwise, only limit the rate. If
                # an atomic block just ended, a full delay could make us run into
                # the next one, every time.
                if not blocked and (
                    len(window) == 0 or self.message_counter - 1 == last_sent_id
                ):
                    delay = self.window_duration_sec
                elif len(window) < self.max_window_size:
                    delay = next_yield_time - self.event_loop.time()
                else:
                    delay = 0.0
                if delay > 0.0:
                    done, pending = await asyncio.wait([flush_wait], timeout=delay)
                    del pending
                    if flush_wait in done and not self.done:
                        self.flush_event.clear()
                        flush_wait = self.event_loop.create_task(
                            self.flush_event.wait()
                        )
        finally:
            # Drop this connection's GC cursor: a departed client must not
            # hold the deletion floor down forever.
            self.generator_cursors.pop(client_id, None)
            # There may be nobody left to share this with.
            self._encoding_cache = None
            # And reap the CURRENT flush waiter (a plain local, so the latest
            # re-armed task is the one cancelled): an un-awaited Event.wait()
            # task otherwise lingers until a future flush, accumulating one
            # per quiet disconnect.
            flush_wait.cancel()
            try:
                await flush_wait
            except asyncio.CancelledError:
                pass
