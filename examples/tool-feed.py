#!/usr/bin/env python3
"""
tool-feed.py -- record of the tool-call byte-stream gateway.

A tool-call gateway concatenates several complete JSON values into one byte
stream (no separators between documents).  The gateway does not guarantee how
many bytes arrive per read: chunks may be one byte, three bytes, or stop in
the middle of a string or of a ``\\uXXXX`` escape.

This script drives ijson's *existing* push parsing entry point
(``ijson.parse_coro`` with ``multiple_values=True``) with arbitrary chunks and
records the exact, chunk-size-independent result for three tiers:

* ``pair``  -- ``{"id":1,"q":"ab"}{"id":2,"q":"c\\u0044"}[3,true]\\n``
               fed one byte at a time; prints the 16 prefixed events of the
               three concatenated documents as ``prefix\\tevent\\trepr(value)``.
* ``cut``   -- the same stream stopped right after the two characters ``\\u``
               of the second document's ``\\u0044`` escape.  The first
               document's six events are already delivered; the second
               document has produced nothing at the record boundary and the
               16 unfinished bytes are held and printed as the final
               ``held\\t<repr(tail)>`` line.
* ``brace`` -- ``{"arg":"a}b"}{"n":12.50}`` fed three bytes at a time; the
               ``}`` inside ``"a}b"`` stays part of the string and ``12.50``
               stays ``Decimal('12.50')``.

Every tier is additionally re-run with several chunk cuts (1, 2, 3 and the
whole input at once) and the records must be byte-identical.  A half-fed
``cut`` session is also resumed with the missing bytes and must reproduce the
full ``pair`` record.  Finally the single-document contract is checked:
``{"id":1}x`` still raises ``JSONError`` mentioning ``Additional data
found``, while ``{"id":1} `` (one trailing space) still succeeds.

Run:

    python examples/tool-feed.py            # all three tiers, TSV record
    python examples/tool-feed.py pair       # only the pair tier
    python examples/tool-feed.py cut        # only the cut tier
    python examples/tool-feed.py brace      # only the brace tier

The script prints only the TSV record to stdout; all self-checks run first
and a failure exits non-zero without printing a partial record.
"""

from __future__ import annotations

import decimal
import io
import os
import sys

# Allow running straight from a checkout (``python examples/tool-feed.py``)
# even when ijson has not been installed.  When ijson is installed normally the
# import below simply succeeds.
_HERE = os.path.dirname(os.path.abspath(__file__))
_SRC = os.path.normpath(os.path.join(_HERE, os.pardir, "src"))
try:
    import ijson
except ImportError:  # pragma: no cover - exercised on bare checkouts
    if os.path.isdir(_SRC) and _SRC not in sys.path:
        sys.path.insert(0, _SRC)
    import ijson


# ---------------------------------------------------------------------------
# The three recorded byte streams (exactly the bytes from the gateway).
# ---------------------------------------------------------------------------

PAIR_BYTES = b'{"id":1,"q":"ab"}{"id":2,"q":"c\\u0044"}[3,true]\n'
# Stop in the middle of the second document's D escape: only the two
# introducer characters (backslash and 'u') of the escape have arrived.
CUT_BYTES = b'{"id":1,"q":"ab"}{"id":2,"q":"c\\u'
BRACE_BYTES = b'{"arg":"a}b"}{"n":12.50}'

CUT_HELD = '{"id":2,"q":"c\\u'  # 16 characters, the unfinished second value

TIERS = ("pair", "cut", "brace")

# JSON whitespace per RFC 8259 (the python lexer also tolerates \v and \f).
_JSON_WHITESPACE = frozenset(b" \t\n\v\f\r")
_STRUCTURAL = frozenset(b"[]{},")
_SCALAR_EVENTS = frozenset(("null", "boolean", "number", "string"))


# ---------------------------------------------------------------------------
# Minimal structural framer for the *held tail* only.
#
# Event production is 100% delegated to ijson.  This scanner only answers the
# gateway question "which raw bytes belong to the value that is still
# incomplete?" so the record can report the exact retained tail.  It is
# string/escape aware, which is what keeps a '}' inside "a}b" (and a cut inside
# a "\u" escape) from being mistaken for a document boundary.
# ---------------------------------------------------------------------------

def _scan_string_end(data: bytes, start: int):
    """Return the index just after the closing quote of the string at
    ``data[start] == '"'``, or ``None`` if the string is unfinished."""
    n = len(data)
    i = start + 1
    escaped = False
    while i < n:
        ch = data[i]
        if escaped:
            escaped = False
        elif ch == 0x5C:  # backslash
            escaped = True
        elif ch == 0x22:  # double quote
            return i + 1
        i += 1
    return None


def _scan_container_end(data: bytes, start: int):
    """Return the index just after the matching ``]``/``}`` of the container
    starting at ``data[start]``, or ``None`` if it is still open.

    Nesting is tracked with string/escape awareness.  Mismatched closers are
    treated as level decrements for framing only; ijson performs the real
    JSON validation.
    """
    n = len(data)
    depth = 0
    i = start
    in_string = False
    escaped = False
    while i < n:
        ch = data[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == 0x5C:  # backslash
                escaped = True
            elif ch == 0x22:  # double quote
                in_string = False
        else:
            if ch == 0x22:
                in_string = True
            elif ch in (0x7B, 0x5B):  # '{' or '['
                depth += 1
            elif ch in (0x7D, 0x5D):  # '}' or ']'
                depth -= 1
                if depth == 0:
                    return i + 1
        i += 1
    return None


def _scan_scalar_end(data: bytes, start: int):
    """Return the index just after a top-level scalar token.

    A token that is cut off while it could still grow (a prefix of
    true/false/null or a partial number) is reported as unfinished (``None``).
    """
    n = len(data)
    i = start
    while i < n and data[i] not in _JSON_WHITESPACE and data[i] not in _STRUCTURAL:
        i += 1
    token = data[start:i]
    if i == n:
        text = token.decode("ascii", errors="replace")
        for literal in ("true", "false", "null"):
            if literal.startswith(text) and text != literal:
                return None
        # A number cut in a fraction/exponent position can still grow.
        if text and (text[-1:] in ".eE+-" or text.startswith(("-", "+")) and len(text) == 1):
            return None
    return i


def held_tail(data: bytes) -> str:
    """Raw text of the first top-level value not yet completely framed.

    Returns ``''`` when all bytes are complete values plus whitespace.  The
    returned string is the exact unfinished span (including its opening
    brace/quote), never the already delivered documents.
    """
    n = len(data)
    i = 0
    while i < n:
        while i < n and data[i] in _JSON_WHITESPACE:
            i += 1
        if i >= n:
            return ""
        start = i
        first = data[i]
        if first == 0x22:
            end = _scan_string_end(data, i)
        elif first in (0x7B, 0x5B):
            end = _scan_container_end(data, i)
        else:
            end = _scan_scalar_end(data, i)
        if end is None:
            return data[start:].decode("utf-8", errors="replace")
        i = end
    return ""


# ---------------------------------------------------------------------------
# Gateway session built on ijson's existing push parsing entry.
# ---------------------------------------------------------------------------

class ToolFeed:
    """A long-lived incremental multi-document JSON feed.

    ``feed`` may be called with chunks of any size, including one byte at a
    time.  Events are produced by the library pipeline
    ``ijson.parse_coro(..., multiple_values=True)`` (the same coroutine
    pipeline behind ``ijson.parse(..., multiple_values=True)``).

    Completed top-level values are grouped into ``documents`` (each a list of
    ``(prefix, event, value)`` tuples in emission order); events belonging to
    the value still in progress stay out of the recorded documents until that
    value completes.  ``held`` is the raw unfinished tail retained for the next
    chunk.
    """

    def __init__(self, **parse_config):
        self._sink = ijson.utils.sendable_list()
        config = dict(multiple_values=True)
        config.update(parse_config)
        self._parser = ijson.parse_coro(self._sink, **config)
        self._raw = bytearray()
        self._documents = []
        self._open_events = []
        self._held = ""

    def feed(self, chunk) -> list:
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8")
        chunk = bytes(chunk)
        self._raw.extend(chunk)
        # Drive the library's coroutine entry with this chunk.  Any parsing
        # error propagates to the caller exactly as with ijson.parse.
        self._parser.send(chunk)
        produced = list(self._sink)
        self._sink.clear()
        for event_tuple in produced:
            prefix, event_name, _value = event_tuple
            self._open_events.append(event_tuple)
            top_level_end = prefix == "" and (
                event_name in ("end_map", "end_array")
                or event_name in _SCALAR_EVENTS
            )
            if top_level_end:
                self._documents.append(self._open_events)
                self._open_events = []
        self._held = held_tail(bytes(self._raw))
        return produced

    def close(self):
        # Snapshot sessions are often stopped mid-value (the cut tier); the
        # library's close/EOF path then raises IncompleteJSONError, which is
        # expected for a paused stream and irrelevant once the snapshot has
        # been recorded.  Closing explicitly also keeps generator finalization
        # quiet instead of letting it happen at garbage-collection time.
        try:
            self._parser.close()
        except ijson.JSONError:
            pass

    @property
    def documents(self) -> list:
        """Event groups of every completed top-level value, in order."""
        return self._documents

    @property
    def events(self) -> list:
        """All events of completed documents, flattened in emission order."""
        return [event for document in self._documents for event in document]

    @property
    def held(self) -> str:
        """Raw bytes of the value still incomplete (``''`` if none)."""
        return self._held


def feed_record(data: bytes, chunk_size: int) -> tuple:
    """Feed ``data`` in ``chunk_size``-byte slices; return (events, held)."""
    session = ToolFeed()
    try:
        for offset in range(0, len(data), chunk_size):
            session.feed(data[offset:offset + chunk_size])
        return session.events, session.held
    finally:
        session.close()


def format_event(event_tuple) -> str:
    prefix, event_name, value = event_tuple
    return f"{prefix}\t{event_name}\t{repr(value)}"


def format_record(events) -> list:
    return [format_event(event) for event in events]


# ---------------------------------------------------------------------------
# Contract checks.  These run before any stdout is produced.
# ---------------------------------------------------------------------------

def check_single_document_strictness() -> None:
    """A single document with one extra illegal byte still fails; a single
    trailing whitespace byte is still accepted."""
    try:
        list(ijson.parse(io.BytesIO(b'{"id":1}x')))
    except ijson.JSONError as exc:
        assert "Additional data found" in str(exc), (
            "expected 'Additional data found', got: %r" % (exc,)
        )
    else:  # pragma: no cover - failure path
        raise AssertionError('{"id":1}x must raise ijson.JSONError')

    trailing_space = list(ijson.parse(io.BytesIO(b'{"id":1} ')))
    assert [event[1] for event in trailing_space] == (
        ["start_map", "map_key", "number", "end_map"]
    ), trailing_space


def check_cut_resumes(pair_lines: list) -> None:
    """The half-fed cut tail is retained and the stream resumes to the full
    pair record without re-emitting the first document."""
    session = ToolFeed()
    for byte in CUT_BYTES:  # one byte at a time through the cut point
        session.feed(bytes([byte]))
    assert len(session.events) == 6, session.events
    assert session.held == CUT_HELD, repr(session.held)
    assert len(session.held) == 16

    # Continue the very same session with the bytes missing after "\u".
    try:
        for byte in PAIR_BYTES[len(CUT_BYTES):]:
            session.feed(bytes([byte]))
        resumed_lines = format_record(session.events)
        assert resumed_lines == pair_lines, (resumed_lines, pair_lines)
        assert session.held == "", repr(session.held)
        assert len(session.documents) == 3
    finally:
        session.close()


def build_records() -> dict:
    # Canonical feeding cuts mandated by the gateway scenario.
    pair_events, pair_held = feed_record(PAIR_BYTES, 1)
    cut_events, cut_held = feed_record(CUT_BYTES, 1)
    brace_events, brace_held = feed_record(BRACE_BYTES, 3)

    pair_lines = format_record(pair_events)
    cut_lines = format_record(cut_events)
    brace_lines = format_record(brace_events)

    # -- Exact event contracts from the separately parsed documents --------
    expected_pair = [
        ("", "start_map", None),
        ("", "map_key", "id"),
        ("id", "number", 1),
        ("", "map_key", "q"),
        ("q", "string", "ab"),
        ("", "end_map", None),
        ("", "start_map", None),
        ("", "map_key", "id"),
        ("id", "number", 2),
        ("", "map_key", "q"),
        ("q", "string", "cD"),
        ("", "end_map", None),
        ("", "start_array", None),
        ("item", "number", 3),
        ("item", "boolean", True),
        ("", "end_array", None),
    ]
    assert pair_events == expected_pair, pair_events
    assert pair_held == "", repr(pair_held)

    expected_cut = expected_pair[:6]
    assert cut_events == expected_cut, cut_events
    assert cut_held == CUT_HELD, repr(cut_held)

    expected_brace = [
        ("", "start_map", None),
        ("", "map_key", "arg"),
        ("arg", "string", "a}b"),
        ("", "end_map", None),
        ("", "start_map", None),
        ("", "map_key", "n"),
        ("n", "number", decimal.Decimal("12.50")),
        ("", "end_map", None),
    ]
    assert brace_events == expected_brace, brace_events
    assert brace_held == "", repr(brace_held)
    assert isinstance(brace_events[6][2], decimal.Decimal)
    assert repr(brace_events[6][2]) == "Decimal('12.50')"

    # -- Chunk-cut invariance: every cut produces the same record ------------
    for name, data, canonical_lines, canonical_held, canonical_size in (
        ("pair", PAIR_BYTES, pair_lines, pair_held, 1),
        ("cut", CUT_BYTES, cut_lines, cut_held, 1),
        ("brace", BRACE_BYTES, brace_lines, brace_held, 3),
    ):
        for size in (1, 2, 3, len(data)):
            if size == canonical_size:
                continue
            events, held = feed_record(data, size)
            lines = format_record(events)
            assert lines == canonical_lines, (
                f"{name} chunk size {size} changed events:\n{lines}\nvs\n{canonical_lines}"
            )
            assert held == canonical_held, (
                f"{name} chunk size {size} changed held tail: {held!r} != {canonical_held!r}"
            )

    # A three-byte cut on the cut prefix (the prompt's other representative
    # cut) must keep the exact same six lines and 16-char tail.
    cut3_events, cut3_held = feed_record(CUT_BYTES, 3)
    assert format_record(cut3_events) == cut_lines
    assert cut3_held == CUT_HELD

    # The half-stop session must be resumable and then match pair exactly.
    check_cut_resumes(pair_lines)

    # Single-document trailing-byte contract must remain strict.
    check_single_document_strictness()

    cut_record = cut_lines + [f"held\t{repr(cut_held)}"]
    return {
        "pair": pair_lines,
        "cut": cut_record,
        "brace": brace_lines,
    }


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        tier = "all"
    elif args[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    else:
        tier = args[0].lstrip("-")
        if tier not in TIERS and tier != "all":
            print(
                f"tool-feed: unknown tier {args[0]!r}; "
                f"choose one of: all, {', '.join(TIERS)}",
                file=sys.stderr,
            )
            return 2

    record = build_records()
    names = TIERS if tier == "all" else (tier,)
    lines = []
    for name in names:
        lines.extend(record[name])
    sys.stdout.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
