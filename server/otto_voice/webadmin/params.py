"""Runtime-parameter introspection + secret redaction.

The Control Web Console lets an operator switch *any* `RuntimeConfig`
parameter at runtime (WEB-R30..R39). Rather than hand-maintain a list
of controls, the console derives a flat list of parameter descriptors
straight from the Pydantic model, so a new config field automatically
shows up in the UI. Each descriptor carries enough metadata (type,
enum options, numeric bounds, default, secret flag) for the front end
to render an appropriate input and for the server to keep secrets out
of the read-only `GET /api/config` view.
"""
from __future__ import annotations

import types
from typing import Any, Literal, Union, get_args, get_origin

from pydantic import BaseModel
from pydantic_core import PydanticUndefined

# Both spellings of an optional/union annotation must be recognised:
# ``Optional[T]`` / ``Union[...]`` (origin ``typing.Union``) and the
# PEP 604 ``T | None`` syntax the config uses (origin
# ``types.UnionType``).
_UNION_ORIGINS = (Union, types.UnionType)

# Field names whose values are secrets. They are masked in the
# read-only config view but remain writable (so an operator can rotate
# a key from the console). Matched by leaf field name, which is unique
# enough across the Otto config tree.
SECRET_FIELD_NAMES: frozenset[str] = frozenset(
    {"api_key", "gateway_token", "session_key"}
)

_SCALAR_TYPES: dict[type, str] = {int: "int", float: "float", str: "str", bool: "bool"}

# annotated_types constraint attribute -> descriptor key.
_CONSTRAINTS: tuple[tuple[str, str], ...] = (
    ("ge", "minimum"),
    ("gt", "exclusive_minimum"),
    ("le", "maximum"),
    ("lt", "exclusive_maximum"),
)


def _unwrap_optional(annotation: Any) -> tuple[Any, bool]:
    """Collapse `Optional[T]` / `T | None` to `(T, True)`.

    Non-optional annotations and unions with more than one non-None
    member are returned unchanged as `(annotation, False)`.
    """
    if get_origin(annotation) in _UNION_ORIGINS:
        non_none = [a for a in get_args(annotation) if a is not type(None)]
        if len(non_none) == 1:
            return non_none[0], True
    return annotation, False


def describe_parameters(model_cls: type[BaseModel], *, prefix: str = "") -> list[dict[str, Any]]:
    """Return a flat list of parameter descriptors for `model_cls`.

    Nested Pydantic models are recursed into with a dotted `path`
    prefix (e.g. ``audio.silence.fixed_threshold``); `Literal` fields
    become ``type == "enum"`` with an `options` list; scalar fields
    carry numeric bounds from their Pydantic `Field(...)` constraints
    and a `default` when one is defined.
    """
    out: list[dict[str, Any]] = []
    for name, field in model_cls.model_fields.items():
        path = f"{prefix}{name}"
        annotation, optional = _unwrap_optional(field.annotation)

        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            out.extend(describe_parameters(annotation, prefix=f"{path}."))
            continue

        desc: dict[str, Any] = {
            "path": path,
            "optional": optional,
            "secret": name in SECRET_FIELD_NAMES,
        }
        if get_origin(annotation) is Literal:
            desc["type"] = "enum"
            desc["options"] = list(get_args(annotation))
        else:
            desc["type"] = _SCALAR_TYPES.get(annotation, "str")

        for meta in field.metadata:
            for attr, key in _CONSTRAINTS:
                value = getattr(meta, attr, None)
                if value is not None:
                    desc[key] = value

        if field.default is not PydanticUndefined:
            desc["default"] = field.default

        out.append(desc)
    return out


def redact(value: Any, *, secret_names: frozenset[str] = SECRET_FIELD_NAMES, mask: str = "***") -> Any:
    """Return a deep copy of `value` with secret leaves masked.

    A dict key whose name is in `secret_names` and whose value is
    truthy is replaced with `mask`; empty/unset secrets are left as-is
    so the console can still show that a key is missing.
    """
    if isinstance(value, dict):
        return {
            k: (mask if (k in secret_names and v) else redact(v, secret_names=secret_names, mask=mask))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact(v, secret_names=secret_names, mask=mask) for v in value]
    return value


def nest_path(path: str, value: Any) -> dict[str, Any]:
    """Turn a dotted `path` + `value` into a nested dict.

    ``nest_path("tts.backend", "piper")`` -> ``{"tts": {"backend":
    "piper"}}``. Used by `POST /api/config` so a generic UI can set a
    single leaf parameter without resending the whole config tree.
    """
    parts = path.split(".")
    root: dict[str, Any] = {}
    cursor = root
    for part in parts[:-1]:
        cursor[part] = {}
        cursor = cursor[part]
    cursor[parts[-1]] = value
    return root
