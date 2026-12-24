"""M1 SSC1 canonicalizer strict deterministic tests (stdlib only, no MLT)."""
from __future__ import annotations

import ast
import copy
from decimal import Decimal
import hashlib
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from s6_acceptance_ssc1 import (
    SIGNED_INT64_MIN, SIGNED_INT64_MAX, SSC1CircularDigestError, SSC1DuplicateKeyError, SSC1EncodingError, SSC1Error,
    SSC1EnvelopeDigestMismatch, SSC1IntegerRangeError, SSC1JSONError, SSC1NumberError, SSC1ResourceLimitError, SSC1SurrogateError,
    SSC1UnsupportedTypeError, SSC1WhitespaceError,
    canonical_bytes, canonicalize_bytes, is_canonical_bytes, is_strict_bool, is_strict_int, minimal_body_digest,
    parse_json_bytes, parse_object_bytes, sha256_canonical, source_snapshot_digest, source_snapshot_envelope, source_snapshot_id,
    verify_source_snapshot_envelope,
)


VECTOR1_OBJECT = {"b": 2, "a": ["x", "é", "\n"], "nested": {"z": True, "a": None}}
VECTOR1_TEXT = '{"a":["x","é","\\n"],"b":2,"nested":{"a":null,"z":true}}'
VECTOR1_SHA = "8239b6770acc38636181933d79ff981b71ec59894dc9da27dc876044b84846dd"

VECTOR2_TEXT = ('{"approved_code_commit":"392362ed2e8ad9e6e65a431e6367fa0470ffe327","entries":[{"git_blob":null,'
                '"path":"docs/README.txt","roles":["doc"],"sha256":"' + "0" * 64 + '","size_bytes":0},'
                '{"git_blob":null,"path":"scripts/example.py","roles":["helper"],"sha256":"' + "1" * 64 + '","size_bytes":1}],'
                '"profile_id":"S6-normal-fixed-100ms-v1.1","schema":"mediastudio.stage_s.source_snapshot_body.v1.3-proposal"}')
VECTOR2_SHA = "598c9844941fa88ab74d185bba5c73f3c089bd133a61362d90bc57088b0ec779"
# Independent hand-written expected Python value: never derive this oracle
# from the parser under test.
VECTOR2_OBJECT = {
    "approved_code_commit": "392362ed2e8ad9e6e65a431e6367fa0470ffe327",
    "entries": [
        {"git_blob": None, "path": "docs/README.txt", "roles": ["doc"], "sha256": "0" * 64, "size_bytes": 0},
        {"git_blob": None, "path": "scripts/example.py", "roles": ["helper"], "sha256": "1" * 64, "size_bytes": 1},
    ],
    "profile_id": "S6-normal-fixed-100ms-v1.1",
    "schema": "mediastudio.stage_s.source_snapshot_body.v1.3-proposal",
}


def test_v13_vector1_exact_canonical_bytes_and_sha():
    assert canonical_bytes(VECTOR1_OBJECT) == VECTOR1_TEXT.encode("utf-8")
    assert canonicalize_bytes(VECTOR1_TEXT.encode("utf-8")) == VECTOR1_TEXT.encode("utf-8")
    assert len(VECTOR1_TEXT.encode("utf-8")) == 56
    assert sha256_canonical(VECTOR1_OBJECT) == VECTOR1_SHA
    assert parse_json_bytes(VECTOR1_TEXT.encode("utf-8")) == VECTOR1_OBJECT


def test_v13_vector2_exact_bytes_sha_and_noncircular_snapshot_identity():
    raw = VECTOR2_TEXT.encode("utf-8")
    assert len(raw) == 493
    assert parse_object_bytes(raw) == VECTOR2_OBJECT
    assert canonical_bytes(VECTOR2_OBJECT) == raw
    assert hashlib.sha256(raw).hexdigest() == VECTOR2_SHA
    assert sha256_canonical(VECTOR2_OBJECT) == VECTOR2_SHA == minimal_body_digest(VECTOR2_OBJECT)
    assert source_snapshot_digest(VECTOR2_OBJECT) == VECTOR2_SHA
    assert source_snapshot_id(VECTOR2_OBJECT) == "sha256:" + VECTOR2_SHA
    envelope = source_snapshot_envelope(VECTOR2_OBJECT)
    assert envelope == {"source_snapshot_body": VECTOR2_OBJECT, "source_snapshot_sha256": VECTOR2_SHA,
                        "source_snapshot_id": "sha256:" + VECTOR2_SHA}
    assert verify_source_snapshot_envelope(envelope) == VECTOR2_SHA
    # Attaching envelope fields does not change the digest of the body.
    assert sha256_canonical(envelope["source_snapshot_body"]) == VECTOR2_SHA
    assert len(VECTOR2_SHA) == 64 and VECTOR2_SHA == VECTOR2_SHA.lower()


@pytest.mark.parametrize("digest_key", ["source_snapshot_sha256", "source_snapshot_id"])
def test_snapshot_body_rejects_embedded_digest_fields(digest_key):
    body = dict(VECTOR2_OBJECT); body[digest_key] = "self-reference"
    with pytest.raises(SSC1CircularDigestError):
        source_snapshot_digest(body)
    with pytest.raises(SSC1CircularDigestError):
        source_snapshot_id(body)


@pytest.mark.parametrize("value,expected", [({}, b"{}"), ([], b"[]"), ({"a": {}, "b": [None, True, False, 0]}, b'{"a":{},"b":[null,true,false,0]}'),
                                             ([{"z": 1, "a": [2, {"x": []}]}], b'[{"a":[2,{"x":[]}],"z":1}]')])
def test_empty_and_nested_objects_arrays(value, expected):
    assert canonical_bytes(value) == expected
    assert canonicalize_bytes(expected) == expected
    assert is_canonical_bytes(expected)


def test_integer_unique_shortest_forms_and_signed64_boundaries():
    value = [0, -1, 1, 10, -10, SIGNED_INT64_MIN, SIGNED_INT64_MAX]
    expected = ("[0,-1,1,10,-10," + str(SIGNED_INT64_MIN) + "," + str(SIGNED_INT64_MAX) + "]").encode("ascii")
    assert canonical_bytes(value) == expected
    assert parse_json_bytes(expected) == value
    assert canonicalize_bytes(b"-0") == b"0"  # legal integer zero normalizes to the unique shortest form


@pytest.mark.parametrize("value", [SIGNED_INT64_MIN - 1, SIGNED_INT64_MAX + 1, 10 ** 30, -(10 ** 30)])
def test_integer_outside_signed64_rejected_by_writer_and_parser(value):
    with pytest.raises(SSC1IntegerRangeError):
        canonical_bytes(value)
    with pytest.raises(SSC1IntegerRangeError):
        parse_json_bytes(str(value).encode("ascii"))


def test_bool_and_int_are_not_interchangeable():
    assert is_strict_int(1) and not is_strict_int(True) and not is_strict_int(False) and not is_strict_int(1.0)
    assert is_strict_bool(True) and is_strict_bool(False) and not is_strict_bool(1) and not is_strict_bool(0)
    assert canonical_bytes([True, False, 1, 0]) == b"[true,false,1,0]"
    assert canonical_bytes(True) == b"true" and canonical_bytes(True) != canonical_bytes(1)
    assert canonicalize_bytes(b"true") == b"true" and canonicalize_bytes(b"1") == b"1"


def test_int_bool_float_and_container_subclasses_are_rejected_not_coerced():
    class MyInt(int): pass
    class MyBoolLike: pass
    for value in (MyInt(1), 1.0, float("nan"), float("inf"), Decimal("1"), (1, 2), {1, 2}, MyBoolLike()):
        with pytest.raises(SSC1UnsupportedTypeError):
            canonical_bytes(value)


def test_string_escapes_controls_unicode_nonbmp_and_slash():
    value = 'a"b\\c\b\f\n\r\t\x00\x01\x1f/é😀\x7f'
    expected_text = '"a\\"b\\\\c\\b\\f\\n\\r\\t\\u0000\\u0001\\u001f/é😀\x7f"'
    expected = expected_text.encode("utf-8")
    assert canonical_bytes(value) == expected
    assert b"\\u00e9" not in expected  # é stays literal UTF-8, not an escape
    assert "😀".encode("utf-8") in expected and b"\\ud83d" not in expected.lower()
    assert b"\\/" not in expected
    assert parse_json_bytes(expected) == value
    # A legal escaped slash is decoded and emitted as the canonical literal slash.
    assert canonicalize_bytes(b'{"a":"\\/"}') == b'{"a":"/"}'


@pytest.mark.parametrize("codepoint", list(range(0x20)))
def test_every_json_control_character_uses_the_exact_ssc1_escape(codepoint):
    short = {0x08: "\\b", 0x09: "\\t", 0x0A: "\\n", 0x0C: "\\f", 0x0D: "\\r"}
    escaped = short.get(codepoint, f"\\u{codepoint:04x}")
    assert canonical_bytes(chr(codepoint)) == ('"' + escaped + '"').encode("ascii")
    # Only the escaped form is accepted as JSON input for these controls.
    assert parse_json_bytes(canonical_bytes(chr(codepoint))) == chr(codepoint)
    with pytest.raises((SSC1JSONError, SSC1WhitespaceError)):
        parse_json_bytes(('"' + chr(codepoint) + '"').encode("utf-8"))


def test_no_unicode_normalization_distinct_codepoint_sequences_stay_distinct():
    composed = {"é": "é"}
    decomposed = {"e\u0301": "e\u0301"}
    assert canonical_bytes(composed) != canonical_bytes(decomposed)
    assert sha256_canonical(composed) != sha256_canonical(decomposed)
    assert parse_json_bytes(canonical_bytes(decomposed)) == decomposed


def test_surrogate_pairs_are_valid_but_lone_surrogates_rejected_everywhere():
    assert parse_json_bytes(b'"\\ud83d\\ude00"') == "😀"
    assert canonical_bytes("😀") == b'"\xf0\x9f\x98\x80"'
    for bad in (b'"\\ud800"', b'"\\udc00"', b'"\\ud83d"', b'"\\ude00"'):
        with pytest.raises(SSC1SurrogateError):
            parse_json_bytes(bad)
    with pytest.raises(SSC1SurrogateError):
        canonical_bytes("\ud800")
    with pytest.raises(SSC1SurrogateError):
        canonical_bytes({"\udfff": 1})
    # Raw UTF-8 encoding of a surrogate code point is invalid UTF-8.
    with pytest.raises(SSC1EncodingError):
        parse_json_bytes(b'"\xed\xa0\x80"')


@pytest.mark.parametrize("bad", [
    b'{"a":1,"a":2}', b'{"a":1,"\\u0061":2}', b'{"x":{"b":1,"\\u0062":2}}',
    b'{"\xc3\xa9":1,"\\u00e9":2}', b'{"a":[{"\\u0061":1,"a":2}]}',
])
def test_duplicate_decoded_keys_rejected_at_any_nesting(bad):
    with pytest.raises(SSC1DuplicateKeyError):
        parse_json_bytes(bad)


@pytest.mark.parametrize("bad", [b"1.0", b"1e2", b"1E+2", b"-0.0", b"NaN", b"Infinity", b"-Infinity",
                                 b'{"a":1.5}', b'{"a":1e0}', b'[NaN]'])
def test_float_exponent_nan_infinity_rejected_without_digest(bad):
    with pytest.raises(SSC1NumberError):
        parse_json_bytes(bad)


def test_bom_invalid_utf8_and_encoding_edges_rejected():
    for bad in (b"\xef\xbb\xbf{}", b"\xff", b'{"a":"\xff"}', b'"\xc0\xaf"', b'"\xe2\x82"', b'{"a":"\xed\xa0\x80"}'):
        with pytest.raises(SSC1EncodingError):
            parse_json_bytes(bad)
    with pytest.raises(SSC1EncodingError):
        parse_json_bytes("{ }")  # non-bytes is not silently encoded


def test_whitespace_and_trailing_raise_their_exact_errors():
    for bad in (b"{}\n", b"{} ", b" {}", b'{"a": 1}', b"{\n\"a\":1}"):
        with pytest.raises(SSC1WhitespaceError):
            parse_json_bytes(bad)
    for bad in (b"{}x", b"{}{}", b"[]true"):
        with pytest.raises(SSC1JSONError):
            parse_json_bytes(bad)
    # Whitespace inside a string is data, not insignificant whitespace.
    assert parse_json_bytes(b'{"a":" x\\n "}') == {"a": " x\n "}


@pytest.mark.parametrize("bad", [b'{"a":1,}', b"[1,]", b'// c\n{}', b'{"a":/*x*/1}', b"", b"  ", b"{", b"[1"])
def test_comments_trailing_commas_truncated_or_empty_rejected(bad):
    with pytest.raises((SSC1JSONError, SSC1WhitespaceError)):
        parse_json_bytes(bad)


def test_non_string_keys_direct_writer_rejected():
    with pytest.raises(SSC1UnsupportedTypeError):
        canonical_bytes({1: "x"})


def test_top_level_object_requirement_for_standard_body():
    with pytest.raises(SSC1JSONError):
        parse_object_bytes(b"[]")
    assert canonicalize_bytes(b"[]") == b"[]"  # generic canonicalizer still supports arrays
    assert parse_object_bytes(b"{}") == {}


def test_key_sort_is_utf8_unsigned_lex_and_not_locale_order():
    # "Z"=5A, "a"=61, "é"=C3A9, "😀"=F09F9880; unsigned byte order is fixed.
    obj = {"😀": 4, "é": 3, "a": 2, "Z": 1}
    assert canonical_bytes(obj) == '{"Z":1,"a":2,"é":3,"😀":4}'.encode("utf-8")
    assert list(parse_json_bytes(canonical_bytes(obj))) == ["Z", "a", "é", "😀"]


def test_canonicalization_is_idempotent_for_varied_values():
    values = [VECTOR1_OBJECT, VECTOR2_OBJECT, {}, [], {"nested": [{"b": False, "a": None}]},
              "e\u0301 / é 😀 \x01\n", [-0, 0, SIGNED_INT64_MIN, SIGNED_INT64_MAX]]
    for value in values:
        once = canonical_bytes(value)
        twice = canonicalize_bytes(once)
        assert once == twice and is_canonical_bytes(once)
        assert canonicalize_bytes(twice) == twice


def test_noncanonical_but_legal_compact_json_normalizes_to_canonical_and_digest():
    raw = b'{"z":2,"a":["\\u0065\\u0301","\\/","\\ud83d\\ude00"],"n":-0}'
    canonical = canonicalize_bytes(raw)
    assert canonical == '{"a":["é","/","😀"],"n":0,"z":2}'.encode("utf-8")
    assert not is_canonical_bytes(raw)
    assert is_canonical_bytes(canonical)
    assert sha256_canonical(parse_json_bytes(raw)) == sha256_canonical(parse_json_bytes(canonical))
    assert is_canonical_bytes(b"{}\n") is False and is_canonical_bytes(b"{}") is True
    assert is_canonical_bytes("not bytes") is False  # type: ignore[arg-type]


def test_cross_process_determinism_under_different_hash_seeds():
    script = (
        "import sys; sys.path.insert(0, sys.argv[1]); import s6_acceptance_ssc1 as s; "
        "v={'z':[3,True,None],'a':{'é':'😀','x':['\\n',-0]}}; "
        "print(s.sha256_canonical(v)); print(s.canonical_bytes(v).hex())"
    )
    outputs = []
    for seed in ("1", "987654"):
        env = os.environ.copy(); env["PYTHONHASHSEED"] = seed; env["PYTHONUTF8"] = "1"
        proc = subprocess.run([sys.executable, "-c", script, str(ROOT / "scripts")], check=True, capture_output=True, text=True, env=env)
        outputs.append(proc.stdout.splitlines())
    assert outputs[0] == outputs[1]
    expected_value = {"z": [3, True, None], "a": {"é": "😀", "x": ["\n", 0]}}
    assert outputs[0][0] == sha256_canonical(expected_value)
    assert bytes.fromhex(outputs[0][1]) == canonical_bytes(expected_value)


def test_m1_module_uses_only_stdlib_and_imports_no_production_layers():
    source = (ROOT / "scripts/s6_acceptance_ssc1.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported <= {"__future__", "codecs", "hashlib", "json", "re", "typing"}
    assert not imported.intersection({"mediastudio", "mlt", "PySide6", "PyQt5", "av", "sounddevice"})


def _nested_lists(depth: int) -> list:
    value: object = 0
    for _ in range(depth):
        value = [value]
    return value  # type: ignore[return-value]


def test_deep_nesting_within_decoder_capacity_roundtrips_and_validates_iteratively():
    depth = 256
    raw = b"[" * depth + b"0" + b"]" * depth
    parsed = parse_json_bytes(raw)
    assert canonical_bytes(parsed) == raw
    assert canonicalize_bytes(raw) == raw
    assert is_canonical_bytes(raw)


def test_nesting_beyond_python_decoder_capacity_raises_declared_error_not_recursionerror():
    # 3.11's C decoder overflows just past sys.getrecursionlimit(); 3.12 tracks C recursion
    # separately with a larger capacity (2000 deep still parses), so go beyond both.
    depth = sys.getrecursionlimit() * 4
    raw = b"[" * depth + b"0" + b"]" * depth
    with pytest.raises(SSC1JSONError) as caught:
        parse_json_bytes(raw)
    assert isinstance(caught.value, SSC1Error)
    assert not isinstance(caught.value, RecursionError)


def test_deep_python_value_writer_recursion_fails_explicitly_without_partial_digest():
    deep = _nested_lists(sys.getrecursionlimit() + 500)
    with pytest.raises(SSC1Error) as caught:
        canonical_bytes(deep)
    assert not isinstance(caught.value, RecursionError)
    with pytest.raises(SSC1Error):
        sha256_canonical(deep)


def test_cyclic_list_and_dict_writer_fail_explicitly_not_with_native_recursionerror():
    cyclic_list: list = []
    cyclic_list.append(cyclic_list)
    cyclic_dict: dict = {}
    cyclic_dict["self"] = cyclic_dict
    for cyclic in (cyclic_list, cyclic_dict):
        with pytest.raises(SSC1Error) as caught:
            canonical_bytes(cyclic)
        assert not isinstance(caught.value, RecursionError)
        with pytest.raises(SSC1Error):
            sha256_canonical(cyclic)


def test_optional_caller_input_budget_rejects_before_decode_and_adds_no_protocol_limit():
    raw = VECTOR1_TEXT.encode("utf-8")
    assert parse_json_bytes(raw) == VECTOR1_OBJECT  # default has no protocol hard cap
    assert parse_json_bytes(raw, max_bytes=len(raw)) == VECTOR1_OBJECT
    assert canonicalize_bytes(raw, max_bytes=len(raw)) == raw
    for call in (lambda: parse_json_bytes(raw, max_bytes=len(raw) - 1),
                 lambda: parse_object_bytes(raw, max_bytes=len(raw) - 1),
                 lambda: canonicalize_bytes(raw, max_bytes=len(raw) - 1),
                 lambda: parse_json_bytes(b"0" * 1_000_000, max_bytes=4096)):
        with pytest.raises(SSC1ResourceLimitError):
            call()
    for bad in (True, -1, 1.5, "10"):
        with pytest.raises(SSC1Error):
            parse_json_bytes(raw, max_bytes=bad)  # type: ignore[arg-type]


def test_source_snapshot_envelope_is_independent_of_original_body_mutation():
    source = copy.deepcopy(VECTOR2_OBJECT)
    envelope = source_snapshot_envelope(source)
    assert envelope["source_snapshot_body"] is not source
    assert envelope["source_snapshot_body"]["entries"] is not source["entries"]
    source["profile_id"] = "mutated-original-after-envelope"
    source["entries"][0]["size_bytes"] = 999
    source["entries"][0]["roles"].append("mutated")
    assert verify_source_snapshot_envelope(envelope) == VECTOR2_SHA
    assert envelope["source_snapshot_body"] == VECTOR2_OBJECT


def test_mutated_envelope_body_digest_id_or_shape_is_rejected_on_consumption():
    source = copy.deepcopy(VECTOR2_OBJECT)
    for mutation in ("body", "digest", "id", "missing", "extra", "wrong_type"):
        envelope = source_snapshot_envelope(source)
        if mutation == "body":
            envelope["source_snapshot_body"]["profile_id"] = "tampered"
        elif mutation == "digest":
            envelope["source_snapshot_sha256"] = "0" * 64
        elif mutation == "id":
            envelope["source_snapshot_id"] = "sha256:" + "0" * 64
        elif mutation == "missing":
            del envelope["source_snapshot_id"]
        elif mutation == "extra":
            envelope["extra"] = True
        else:
            envelope["source_snapshot_sha256"] = True
        with pytest.raises(SSC1EnvelopeDigestMismatch):
            verify_source_snapshot_envelope(envelope)


def test_envelope_verifier_rejects_non_lowercase_or_non_hex_digest():
    envelope = source_snapshot_envelope(copy.deepcopy(VECTOR2_OBJECT))
    for bad in (VECTOR2_SHA.upper(), "0" * 63, "g" * 64, VECTOR2_SHA + "\n"):
        envelope["source_snapshot_sha256"] = bad
        with pytest.raises(SSC1EnvelopeDigestMismatch):
            verify_source_snapshot_envelope(envelope)
