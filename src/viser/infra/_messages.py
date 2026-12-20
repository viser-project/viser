"""Message type definitions. For synchronization with the TypeScript definitions, see
`_typescript_interface_gen.py.`"""

from __future__ import annotations

import abc
import dataclasses
import functools
import warnings
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Dict,
    List,
    Optional,
    Tuple,
    Type,
    TypeVar,
    Union,
    cast,
)

import msgspec.msgpack
import numpy as np
from typing_extensions import get_args, get_origin, get_type_hints

if TYPE_CHECKING:
    from ._infra import ClientId
else:
    ClientId = Any


def _prepare_for_deserialization(value: Any, annotation: Type) -> Any:
    # If annotated as a float but we got an integer, cast to float. These
    # are both `number` in Javascript.
    if annotation is float:
        return float(value)
    elif annotation is int:
        return int(value)
    elif get_origin(annotation) is Union:
        # Handle Optional[T] and Union[T1, T2, ...] by finding the best
        # matching inner type. This avoids needing a blanket lists_to_tuple()
        # pass over the entire deserialized message.
        if value is None:
            return None
        args = get_args(annotation)
        for arg in args:
            if arg is type(None):
                continue
            if get_origin(arg) is tuple and isinstance(value, (list, tuple)):
                return _prepare_for_deserialization(value, arg)
            if arg is float and isinstance(value, (int, float)):
                return float(value)
            if arg is int and isinstance(value, int):
                return int(value)
        return value
    elif get_origin(annotation) is tuple:
        out = []
        args = get_args(annotation)
        if len(args) >= 2 and args[1] == ...:
            args = (args[0],) * len(value)
        elif len(value) != len(args):
            warnings.warn(f"[viser] {value} does not match annotation {annotation}")
            return value

        for i, v in enumerate(value):
            out.append(
                # Hack to be OK with wrong type annotations.
                # https://github.com/nerfstudio-project/nerfstudio/pull/1805
                _prepare_for_deserialization(v, args[i]) if i < len(args) else v
            )
        return tuple(out)
    return value


_PASSTHROUGH_TYPES = frozenset({str, int, float, bool, bytes, type(None)})
"""Exact types that msgpack encodes as-is."""


def _prepare_for_serialization(
    value: Any,
    annotation: object,
    binary_buffers: Optional[List[memoryview]] = None,
) -> Any:
    """Prepare any special types for serialization.

    If ``binary_buffers`` is provided, numpy arrays are extracted into it and
    replaced with tagged placeholder dicts (``{"__binary_index": i, "dtype": "<f4"}``).
    This pairs with the hybrid wire format where binary data is appended raw
    after the msgpack payload, enabling zero-copy typed array views on the client.

    If ``binary_buffers`` is None, numpy arrays are inlined as memoryviews
    in the serialized dict itself."""
    # Fast path for the most common types.
    t = type(value)
    if t in _PASSTHROUGH_TYPES and (
        t is annotation
        or not (annotation is float or annotation is int or annotation is bool)
    ):
        return value

    if annotation is Any:
        annotation = type(value)

    # Coerce some scalar types: if we've annotated as float / int but we get an
    # np.float32 / np.int64, for example, we should cast automatically.
    if annotation is float or isinstance(value, np.floating):
        return float(value)
    if annotation is int or isinstance(value, np.integer):
        return int(value)
    # np.bool_ (from mask.any(), arr > 0, np.all(...), etc.) is neither
    # np.floating nor np.integer, and msgpack cannot encode it -- unconverted
    # it raised inside the broadcast producer, tearing down every client's
    # connection (and, being a persistent update, re-crashing on reconnect).
    if annotation is bool or isinstance(value, np.bool_):
        return bool(value)
    # Any OTHER numpy scalar msgpack can't encode -- most importantly np.str_
    # and np.bytes_ from a numpy string array (names[i], labels), which are
    # far more common than bool. .item() returns the python-native
    # equivalent. Closes the same crash class as the branches above; without
    # it a numpy-array-sourced name/label bricked the producer for all
    # clients. (Placed after float/int/bool so the common numeric paths keep
    # their explicit fast conversions.)
    if isinstance(value, np.generic):
        return value.item()

    if dataclasses.is_dataclass(annotation):
        return _prepare_for_serialization(vars(value), dict, binary_buffers)

    # Recursively handle tuples.
    if isinstance(value, tuple):
        out = []
        if get_origin(annotation) is tuple:
            args = get_args(annotation)
            if len(args) >= 2 and args[1] == ...:
                args = (args[0],) * len(value)
            elif len(value) != len(args):
                warnings.warn(f"[viser] {value} does not match annotation {annotation}")
                return value
        else:
            args = [Any] * len(value)

        for i, v in enumerate(value):
            out.append(
                # Hack to be OK with wrong type annotations.
                # https://github.com/nerfstudio-project/nerfstudio/pull/1805
                _prepare_for_serialization(v, args[i], binary_buffers)
                if i < len(args)
                else v
            )
        return tuple(out)

    # Handle numpy arrays: extract or inline depending on mode.
    if isinstance(value, np.ndarray):
        data = value.data if value.flags.c_contiguous else value.copy().data
        if binary_buffers is not None:
            # Extract into separate buffer with tagged placeholder.
            idx = len(binary_buffers)
            binary_buffers.append(data)
            return {"__binary_index": idx, "dtype": value.dtype.str}
        else:
            # Inline as memoryview in the serialized dict.
            return data

    if isinstance(value, list):
        return [_prepare_for_serialization(v, Any, binary_buffers) for v in value]

    if isinstance(value, dict):
        return {
            k: _prepare_for_serialization(v, Any, binary_buffers)
            for k, v in value.items()
        }  # type: ignore

    return value


def is_binary_placeholder(value: Any) -> bool:
    """Detect the tagged placeholder dicts created above for extracted binary
    buffers. Must stay in sync with the client's detection in
    ``BinaryMessageDecode.ts``, which tests for the same two keys."""
    return isinstance(value, dict) and "__binary_index" in value and "dtype" in value


T = TypeVar("T", bound="Message")


@functools.lru_cache(maxsize=None)
def get_type_hints_cached(cls: Type[Any]) -> Dict[str, Any]:
    return get_type_hints(cls)  # type: ignore


@functools.lru_cache(maxsize=None)
def wire_field_names(cls: Type[Any]) -> Tuple[str, ...]:
    """Names of the fields a message type puts on the wire: declared,
    type-hinted dataclass fields, in declaration order. THE single
    definition of the wire field set -- the serializer and the TypeScript
    interface generator must never disagree on it. Declared fields (not
    ``vars()``) so that non-init defaulted fields (e.g. the scene messages'
    owner/virtual stamps) are included even before first assignment."""
    hints = get_type_hints_cached(cls)
    return tuple(f.name for f in dataclasses.fields(cls) if f.name in hints)


@functools.lru_cache(maxsize=None)
def _non_init_field_names(cls: Type[Any]) -> Tuple[str, ...]:
    """Dataclass fields excluded from ``__init__`` (assigned post-construction
    on deserialization). Empty for most message types."""
    return tuple(f.name for f in dataclasses.fields(cls) if not f.init)


class Message(abc.ABC):
    """Base message type for server/client communication."""

    excluded_self_client: Optional[ClientId] = None
    """Don't send this message to a particular client. Useful when a client wants to
    send synchronization information to other clients."""

    # Entity lifecycle markers. Generic at this layer; application-specific
    # literals (e.g. EntityType in viser._messages) narrow these in subclasses
    # via the __init_subclass__ kwargs pattern. The buffer and GC read these
    # via the Message base to coalesce create/remove and purge stale updates
    # uniformly across entity types.
    entity_type: ClassVar[Optional[str]] = None
    lifecycle_phase: ClassVar[Optional[str]] = None
    entity_id_field: ClassVar[Optional[str]] = None
    after_broadcasts: ClassVar[bool] = False
    """For per-client messages that should only be received after messages that were
    broadcasted before them."""
    # Not a field. Set when messages are queued.
    after_broadcast_id = -1

    # Required on every viser Message subclass (enforced in
    # viser._messages.Message.__init_subclass__). Type-only declaration here
    # so infra-level readers (e.g. the state-serializer filter) can access
    # the attribute without static errors.
    include_in_scene_serialization: ClassVar[bool]

    def entity_state_key(self) -> Optional[Tuple[str, str]]:
        """The (entity_type, entity_id) this message carries PER-ENTITY state
        for, or None for messages that carry none: update messages
        (``update_dict``/``update_simple``) key to their declared entity;
        phase-less messages carrying a ``name`` key to ``("scene", name)``
        (name-keyed adjacency exists only for SCENE nodes -- interaction
        bindings etc.; other entity families key by uuid fields that never
        collide with a scene name). The ONE definition of this taxonomy: the
        buffer's entity-state index, the same-name-replacement purge, and the
        connect-time garbage collector's sweep all resolve through it."""
        phase = self.lifecycle_phase
        if phase in ("update_dict", "update_simple"):
            if self.entity_type is not None and self.entity_id_field is not None:
                return (self.entity_type, getattr(self, self.entity_id_field))
            return None
        if phase is None:
            name = getattr(self, "name", None)
            if name is not None:
                return ("scene", name)
        return None

    def targets_entity_state(self, entity_type: str, entity_id: str) -> bool:
        """True when this message carries per-entity state for the given
        entity; the predicate form of :meth:`entity_state_key`."""
        return self.entity_state_key() == (entity_type, entity_id)

    def as_serializable_dict(
        self, binary_buffers: Optional[List[memoryview]] = None
    ) -> Dict[str, Any]:
        """Convert a Python Message object into a serializable dict.

        If ``binary_buffers`` is provided, numpy arrays are extracted into it
        and replaced with tagged placeholder dicts for the hybrid wire format.
        Otherwise, arrays are inlined as memoryviews in the returned dict."""
        message_type = type(self)
        hints = get_type_hints_cached(message_type)
        out = {
            name: _prepare_for_serialization(
                getattr(self, name), hints[name], binary_buffers
            )
            for name in wire_field_names(message_type)
        }
        out["type"] = message_type.__name__
        return out

    @classmethod
    def _from_serializable_dict(cls, mapping: Dict[str, Any]) -> Dict[str, Any]:
        """Convert a dict message back into a Python Message object."""

        hints = get_type_hints_cached(cls)

        mapping = {
            k: _prepare_for_deserialization(v, hints[k]) for k, v in mapping.items()
        }
        return mapping

    @classmethod
    def deserialize(cls, message: bytes) -> Message:
        """Convert bytes into a Python Message object."""
        mapping = msgspec.msgpack.decode(message)

        # List-to-tuple conversion is handled per-field in
        # _prepare_for_deserialization (called from _from_serializable_dict),
        # which uses type annotations to convert only where needed. This avoids
        # a blanket recursive traversal of the entire message tree.
        message_type = cls._subclass_from_type_string()[cast(str, mapping.pop("type"))]
        message_kwargs = message_type._from_serializable_dict(mapping)
        # Non-init fields (e.g. the scene messages' owner/virtual stamps,
        # declared init=False so defaulted fields can follow subclasses'
        # positional ones on Python 3.8) can't be passed to __init__; strip
        # them out and assign after construction so the serialize ->
        # deserialize round trip stays lossless. The per-class name tuple is
        # cached: most message types have none, and this runs per inbound
        # message.
        non_init = {
            k: message_kwargs.pop(k)
            for k in _non_init_field_names(message_type)
            if k in message_kwargs
        }
        decoded = message_type(**message_kwargs)
        for k, v in non_init.items():
            setattr(decoded, k, v)
        return decoded

    @classmethod
    @functools.lru_cache(maxsize=100)
    def _subclass_from_type_string(cls: Type[T]) -> Dict[str, Type[T]]:
        subclasses = cls.get_subclasses()
        return {s.__name__: s for s in subclasses}

    @classmethod
    def get_subclasses(cls: Type[T]) -> List[Type[T]]:
        """Recursively get message subclasses."""

        def _get_subclasses(typ: Type[T]) -> List[Type[T]]:
            out = []
            for sub in typ.__subclasses__():
                if not sub.__name__.startswith("_"):
                    out.append(sub)
                out.extend(_get_subclasses(sub))
            return out

        return _get_subclasses(cls)

    @abc.abstractmethod
    def redundancy_key(self) -> str:
        """Returns a unique key for this message, used for detecting redundant
        messages.

        For example: if we send 1000 "set value" messages for the same GUI element, we
        should only keep the latest message.
        """
