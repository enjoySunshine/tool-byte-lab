"""
Acceptance checks for ``examples/tool-feed.py`` -- the recorded run of the
tool-call byte-stream gateway.

The script is executed as a standalone process (the way the gateway record is
consumed on another machine) and its TSV output is compared against the exact
contract from the task: pair's 16 events, cut's six events plus the held
16-character tail, and brace's eight events including ``Decimal('12.50')``.
"""
import importlib.util
import pathlib
import subprocess
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "examples" / "tool-feed.py"


def _run(*args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
    )


def _line(prefix, event, value_repr):
    return f"{prefix}\t{event}\t{value_repr}"


# The exact 31-line record produced by ``tool-feed.py`` with no arguments.
EXPECTED_ALL = [
    # pair: {"id":1,"q":"ab"}
    _line("", "start_map", "None"),
    _line("", "map_key", "'id'"),
    _line("id", "number", "1"),
    _line("", "map_key", "'q'"),
    _line("q", "string", "'ab'"),
    _line("", "end_map", "None"),
    # pair: {"id":2,"q":"cD"} -> string value cD
    _line("", "start_map", "None"),
    _line("", "map_key", "'id'"),
    _line("id", "number", "2"),
    _line("", "map_key", "'q'"),
    _line("q", "string", "'cD'"),
    _line("", "end_map", "None"),
    # pair: [3, true]
    _line("", "start_array", "None"),
    _line("item", "number", "3"),
    _line("item", "boolean", "True"),
    _line("", "end_array", "None"),
    # cut: the first document's six lines again ...
    _line("", "start_map", "None"),
    _line("", "map_key", "'id'"),
    _line("id", "number", "1"),
    _line("", "map_key", "'q'"),
    _line("q", "string", "'ab'"),
    _line("", "end_map", "None"),
    # ... followed by the held, unfinished 16-character tail.  The tail string
    # contains one literal backslash, so its repr contains two.
    "held\t" + repr('{"id":2,"q":"c\\u'),
    # brace: {"arg":"a}b"} -- the brace inside the string is not a boundary
    _line("", "start_map", "None"),
    _line("", "map_key", "'arg'"),
    _line("arg", "string", "'a}b'"),
    _line("", "end_map", "None"),
    # brace: {"n":12.50} -- trailing zero kept via Decimal
    _line("", "start_map", "None"),
    _line("", "map_key", "'n'"),
    _line("n", "number", "Decimal('12.50')"),
    _line("", "end_map", "None"),
]


def _stdout_lines(completed):
    assert completed.returncode == 0, completed.stderr
    assert completed.stderr == "", completed.stderr
    lines = completed.stdout.split("\n")
    assert lines[-1] == ""  # trailing newline
    return lines[:-1]


def test_script_exists_and_is_executable_record():
    assert SCRIPT.is_file()


def test_all_tiers_record_matches_contract():
    lines = _stdout_lines(_run())
    assert lines == EXPECTED_ALL


@pytest.mark.parametrize(
    "tier, expected_prefix, expected_count",
    [
        ("pair", EXPECTED_ALL[0:16], 16),
        ("cut", EXPECTED_ALL[16:23], 7),
        ("brace", EXPECTED_ALL[23:31], 8),
    ],
)
def test_tier_subcommands(tier, expected_prefix, expected_count):
    lines = _stdout_lines(_run(tier))
    assert len(lines) == expected_count
    assert lines == expected_prefix


def test_unknown_tier_exits_nonzero():
    completed = _run("nope")
    assert completed.returncode == 2
    assert "unknown tier" in completed.stderr


def test_output_is_deterministic_across_runs():
    first = _run().stdout
    second = _run().stdout
    assert first == second


def test_toolfeed_chunk_invariance_and_held():
    """Directly exercise the script's session/framer via importlib."""
    spec = importlib.util.spec_from_file_location("tool_feed_example", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    for data, canonical_size, expected_event_count, expected_held in (
        (module.PAIR_BYTES, 1, 16, ""),
        (module.CUT_BYTES, 1, 6, module.CUT_HELD),
        (module.BRACE_BYTES, 3, 8, ""),
    ):
        canonical_events, canonical_held = module.feed_record(data, canonical_size)
        assert len(canonical_events) == expected_event_count
        assert canonical_held == expected_held
        canonical_lines = module.format_record(canonical_events)
        for size in (1, 2, 3, len(data)):
            events, held = module.feed_record(data, size)
            assert module.format_record(events) == canonical_lines
            assert held == canonical_held
