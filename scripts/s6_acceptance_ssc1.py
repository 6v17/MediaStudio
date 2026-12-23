"""M1 verification-only SSC1 canonical JSON parser/writer and body digests.

Normative reference: docs/phase1847c3-stage-s-acceptance-standard-v1-3-proposal.md
sections 2.1-2.2. Pure Python standard library; imports no MediaStudio,
MLT, audio, Worker or UI modules.

This is an SSC1 strict-input validator for an SSC1 strict subset of RFC 8259
value grammar: any whitespace outside strings (leading, trailing, or between
tokens) is rejected. It is not a general RFC 8259 parser. Strict UTF-8
without BOM, integers only, and the single SSC1 byte representation apply.
`is_canonical_bytes` additionally requires input already equal to that output.
"""
from __future__ import annotations

import codecs
import hashlib
import json
import re
from typing import Any


SIGNED_INT64_MIN = -(1 << 63)
SIGNED_INT64_MAX = (1 << 63) - 1
SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}\Z")
_INTEGER_RE = re.compile(r"-?(?:0|[1-9][0-9]*)\Z")
_JSON_WHITESPACE = " \t\r\n"
_FORBIDDEN_SNAPSHOT_BODY_DIGEST_KEYS = frozenset({"source_snapshot_sha256", "source_snapshot_id"})


class SSC1Error(ValueError):
    """Base for every rejected input; no canonical bytes/digest is returned."""


class SSC1EncodingError(SSC1Error):
    pass


class SSC1WhitespaceError(SSC1Error):
    pass


class SSC1JSONError(SSC1Error):
    pass


class SSC1DuplicateKeyError(SSC1Error):
    pass


class SSC1SurrogateError(SSC1Error):
    pass


class SSC1NumberError(SSC1Error):
    pass


class SSC1IntegerRangeError(SSC1NumberError):
    pass


class SSC1UnsupportedTypeError(SSC1Error):
    pass


class SSC1CircularDigestError(SSC1Error):
    pass


class SSC1EnvelopeDigestMismatch(SSC1Error):
    pass


class SSC1ResourceLimitError(SSC1Error):
    pass


def is_strict_int(value: Any) -> bool:
    """Protocol integers are exact int; bool and int subclasses are not."""
    return type(value) is int


def is_strict_bool(value: Any) -> bool:
    return type(value) is bool


def _check_scalar_string(value: str, *, where: str) -> None:
    for ch in value:
        cp = ord(ch)
        if 0xD800 <= cp <= 0xDFFF:
            raise SSC1SurrogateError(f"lone surrogate U+{cp:04X} in {where}")


def _validate_strings(value: Any) -> None:
    # Iterative traversal: validation must not consume Python call recursion
    # depth after the decoder has already bounded its own nesting.
    stack: list[Any] = [value]
    while stack:
        current = stack.pop()
        t = type(current)
        if t is str:
            _check_scalar_string(current, where="string")
        elif t is list:
            stack.extend(current)
        elif t is dict:
            for k, v in current.items():
                if type(k) is not str:
                    raise SSC1JSONError("non-string object key")
                _check_scalar_string(k, where="object key")
                stack.append(v)


def _reject_whitespace_outside_strings(text: str) -> None:
    in_string = False
    escaped = False
    for i, ch in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch in _JSON_WHITESPACE:
                raise SSC1WhitespaceError(f"insignificant JSON whitespace at character {i}")


def _object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        # The decoder has already combined valid surrogate pairs. Lone
        # surrogates are rejected after decoding; decoded equal keys such as
        # "a" and "\u0061" collide here.
        if key in result:
            raise SSC1DuplicateKeyError(f"duplicate decoded object key: {key!r}")
        result[key] = value
    return result


def _parse_integer(text: str) -> int:
    if _INTEGER_RE.fullmatch(text) is None:
        raise SSC1NumberError(f"not an SSC1 integer: {text!r}")
    value = int(text)
    if not (SIGNED_INT64_MIN <= value <= SIGNED_INT64_MAX):
        raise SSC1IntegerRangeError(f"integer outside signed 64-bit: {text}")
    return value


def _reject_number(text: str) -> Any:
    raise SSC1NumberError(f"non-integer JSON number is forbidden: {text!r}")


def _reject_constant(text: str) -> Any:
    raise SSC1NumberError(f"NaN/Infinity constant is forbidden: {text!r}")


def _check_input_budget(data: bytes, max_bytes: int | None) -> None:
    if max_bytes is None:
        return
    if type(max_bytes) is not int or max_bytes < 0:
        raise SSC1Error("max_bytes must be a non-negative int or None")
    if len(data) > max_bytes:
        raise SSC1ResourceLimitError(f"input bytes {len(data)} exceed caller budget {max_bytes}")


def parse_json_bytes(data: bytes, *, max_bytes: int | None = None) -> Any:
    """Parse one strict SSC1-input JSON value (not a general RFC 8259 parser).

    BOM, invalid/unpaired UTF-8, insignificant whitespace, comments,
    duplicate decoded keys, floats/exponents, non-finite constants, integer
    overflow, lone surrogate escapes and trailing bytes are rejected with an
    SSC1Error. The top-level value may be any allowed JSON type; standard
    bodies additionally use `parse_object_bytes`. Optional max_bytes is a
    caller resource budget, not a protocol depth/size limit; refusal raises
    SSC1ResourceLimitError before decoding.
    """
    if type(data) is not bytes:
        raise SSC1EncodingError("input must be bytes")
    _check_input_budget(data, max_bytes)
    if data.startswith(codecs.BOM_UTF8):
        raise SSC1EncodingError("UTF-8 BOM is forbidden")
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise SSC1EncodingError(f"invalid UTF-8: {exc}") from exc
    _reject_whitespace_outside_strings(text)
    decoder = json.JSONDecoder(object_pairs_hook=_object_pairs, parse_int=_parse_integer, parse_float=_reject_number,
                               parse_constant=_reject_constant, strict=True)
    try:
        value = decoder.decode(text)
    except SSC1Error:
        raise
    except json.JSONDecodeError as exc:
        raise SSC1JSONError(f"invalid JSON: {exc}") from exc
    except (RecursionError, ValueError) as exc:
        # No silent partial parse: all decoder failures are hard errors.
        raise SSC1JSONError(f"invalid JSON: {exc}") from exc
    _validate_strings(value)
    return value


def parse_object_bytes(data: bytes, *, max_bytes: int | None = None) -> dict[str, Any]:
    value = parse_json_bytes(data, max_bytes=max_bytes)
    if type(value) is not dict:
        raise SSC1JSONError("standard body must be a top-level JSON object")
    return value


def _write_string(value: str, out: list[str]) -> None:
    _check_scalar_string(value, where="output string")
    out.append('"')
    for ch in value:
        cp = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\f":
            out.append("\\f")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif cp < 0x20:
            out.append(f"\\u{cp:04x}")
        else:
            # No normalization, no non-ASCII escaping and no slash escaping.
            out.append(ch)
    out.append('"')


def _emit(value: Any, out: list[str]) -> None:
    t = type(value)
    if value is None:
        out.append("null")
    elif t is bool:
        out.append("true" if value else "false")
    elif t is int:
        if not (SIGNED_INT64_MIN <= value <= SIGNED_INT64_MAX):
            raise SSC1IntegerRangeError(f"integer outside signed 64-bit: {value}")
        out.append(str(value))
    elif t is str:
        _write_string(value, out)
    elif t is list:
        out.append("[")
        for index, item in enumerate(value):
            if index: out.append(",")
            _emit(item, out)
        out.append("]")
    elif t is dict:
        keys: list[tuple[bytes, str]] = []
        for key in value:
            if type(key) is not str:
                raise SSC1UnsupportedTypeError("object keys must be exact str")
            _check_scalar_string(key, where="object key")
            keys.append((key.encode("utf-8"), key))
        keys.sort(key=lambda item: item[0])  # unsigned UTF-8 byte lexicographic order
        out.append("{")
        for index, (_, key) in enumerate(keys):
            if index: out.append(",")
            _write_string(key, out)
            out.append(":")
            _emit(value[key], out)
        out.append("}")
    else:
        # This includes float, Decimal, int/bool subclasses, tuples and sets.
        raise SSC1UnsupportedTypeError(f"not an SSC1 value type: {t.__module__}.{t.__qualname__}")


def canonical_bytes(value: Any) -> bytes:
    """Return the unique SSC1 bytes for an already-parsed Python value.

    Raises SSC1Error for any non-protocol type/value; never coerces bool to
    int, float to int, tuples to arrays, or subclasses to builtins.
    """
    out: list[str] = []
    try:
        _emit(value, out)
        text = "".join(out)
        return text.encode("utf-8", errors="strict")
    except SSC1Error:
        raise
    except (UnicodeEncodeError, RecursionError) as exc:
        raise SSC1Error(f"cannot encode SSC1 value: {exc}") from exc


def canonicalize_bytes(data: bytes, *, max_bytes: int | None = None) -> bytes:
    """Strictly parse compact JSON input and return SSC1 canonical bytes."""
    return canonical_bytes(parse_json_bytes(data, max_bytes=max_bytes))


def is_canonical_bytes(data: bytes) -> bool:
    """True only if input already equals its own canonical SSC1 bytes."""
    if type(data) is not bytes:
        return False
    try:
        return canonicalize_bytes(data) == data
    except SSC1Error:
        return False


def sha256_canonical(value: Any) -> str:
    """Lowercase SHA-256 hex over SSC1 bytes; rejects any invalid value."""
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def minimal_body_digest(body: dict[str, Any]) -> str:
    """Digest a top-level body object without adding digest/id fields."""
    if type(body) is not dict:
        raise SSC1UnsupportedTypeError("body must be an exact dict")
    return sha256_canonical(body)


def source_snapshot_digest(source_snapshot_body: dict[str, Any]) -> str:
    """Non-circular source snapshot body digest per standard SSC1 section 2.1."""
    if type(source_snapshot_body) is not dict:
        raise SSC1UnsupportedTypeError("source_snapshot_body must be an exact dict")
    present = _FORBIDDEN_SNAPSHOT_BODY_DIGEST_KEYS.intersection(source_snapshot_body)
    if present:
        raise SSC1CircularDigestError(
            "source_snapshot_body must not contain digest/id fields: " + ", ".join(sorted(present))
        )
    return minimal_body_digest(source_snapshot_body)


def source_snapshot_id(source_snapshot_body: dict[str, Any]) -> str:
    return "sha256:" + source_snapshot_digest(source_snapshot_body)


def source_snapshot_envelope(source_snapshot_body: dict[str, Any]) -> dict[str, Any]:
    """Return an envelope with an independent plain copy of the hashed body.

    Copying from canonical bytes detaches the envelope from later mutation of
    the caller's nested lists/dicts. Consumers must still verify the envelope
    before use because the returned structure itself is mutable.
    """
    # source_snapshot_digest rejects circular digest/id fields and non-types.
    source_snapshot_digest(source_snapshot_body)
    canonical = canonical_bytes(source_snapshot_body)
    digest = hashlib.sha256(canonical).hexdigest()
    frozen_body = parse_json_bytes(canonical)
    if type(frozen_body) is not dict:
        raise SSC1UnsupportedTypeError("source_snapshot_body must be an exact dict")
    return {"source_snapshot_body": frozen_body,
            "source_snapshot_sha256": digest,
            "source_snapshot_id": "sha256:" + digest}


def verify_source_snapshot_envelope(envelope: dict[str, Any]) -> str:
    """Recompute and verify envelope body/digest/id binding; return digest.

    Raises SSC1EnvelopeDigestMismatch for missing/extra fields, wrong types,
    malformed digest/id, body mutation, or mismatch. A valid envelope is
    required at every consumption; construction alone does not freeze it.
    """
    if type(envelope) is not dict:
        raise SSC1EnvelopeDigestMismatch("envelope must be an exact object")
    expected_keys = {"source_snapshot_body", "source_snapshot_sha256", "source_snapshot_id"}
    if set(envelope) != expected_keys:
        raise SSC1EnvelopeDigestMismatch("envelope fields missing or unknown")
    body = envelope["source_snapshot_body"]
    stored_digest = envelope["source_snapshot_sha256"]
    stored_id = envelope["source_snapshot_id"]
    if type(body) is not dict or type(stored_digest) is not str or type(stored_id) is not str:
        raise SSC1EnvelopeDigestMismatch("envelope body/digest/id types invalid")
    if SHA256_HEX_RE.fullmatch(stored_digest) is None:
        raise SSC1EnvelopeDigestMismatch("source_snapshot_sha256 is not lowercase SHA-256 hex")
    try:
        actual_digest = source_snapshot_digest(body)
    except SSC1Error as exc:
        raise SSC1EnvelopeDigestMismatch(f"envelope body cannot be digested: {exc}") from exc
    if stored_digest != actual_digest:
        raise SSC1EnvelopeDigestMismatch("envelope body no longer matches stored source_snapshot_sha256")
    if stored_id != "sha256:" + actual_digest:
        raise SSC1EnvelopeDigestMismatch("source_snapshot_id is not bound to recomputed digest")
    return actual_digest


__all__ = [
    "SIGNED_INT64_MIN", "SIGNED_INT64_MAX", "SHA256_HEX_RE",
    "SSC1Error", "SSC1EncodingError", "SSC1WhitespaceError", "SSC1JSONError", "SSC1DuplicateKeyError",
    "SSC1SurrogateError", "SSC1NumberError", "SSC1IntegerRangeError", "SSC1UnsupportedTypeError", "SSC1CircularDigestError",
    "SSC1EnvelopeDigestMismatch", "SSC1ResourceLimitError",
    "is_strict_int", "is_strict_bool", "parse_json_bytes", "parse_object_bytes", "canonical_bytes",
    "canonicalize_bytes", "is_canonical_bytes", "sha256_canonical", "minimal_body_digest",
    "source_snapshot_digest", "source_snapshot_id", "source_snapshot_envelope", "verify_source_snapshot_envelope",
]
