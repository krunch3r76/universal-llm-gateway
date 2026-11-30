"""Fixture: BIND marker parse, spool append, fold, and read_stance (Shape C stub)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.cursor.bind_stance_fold import fold_session_spool
from scripts.cursor.bind_stance_parse import extract_bind_markers, parse_bind_line
from scripts.cursor.bind_stance_paths import records_dir, spool_dir
from scripts.cursor.bind_stance_read import fold_and_persist, read_stance
from scripts.cursor.bind_stance_spool import append_spool_firing

pytestmark = pytest.mark.offline

_FIXTURE_TEXT = """\
Some prose before markers.
BIND hook-premise: spool not transcript grep
BIND stale: first value
BIND stale: second value
BIND -stale: superseded manually
BIND next: continue on thread 25743
"""


def test_bind_marker_grammar_parse_append_fold_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    session = "sess-marker-fixture-1"

    markers_fire1 = extract_bind_markers(
        "BIND a: one\nBIND b: two\n"
    )
    assert len(markers_fire1) == 2
    legacy = parse_bind_line("BIND: legacy close")
    assert legacy is not None
    assert legacy.kind == "legacy"
    assert legacy.key == "_closing"

    append_spool_firing(session, markers_fire1)
    append_spool_firing(
        session,
        extract_bind_markers(_FIXTURE_TEXT),
    )

    folded = fold_session_spool(session)
    assert folded is not None
    assert folded["kind"] == "stance"
    assert folded["schema"] == 1
    assert folded["session_id"] == session
    assert folded["closed_by"] == "marker"
    assert folded["firings_seen"] == 2
    assert folded["next"] == "continue on thread 25743"
    keys = [b["key"] for b in folded["binds"]]
    assert keys == ["hook-premise", "a", "b"]
    assert folded["superseded_count"] >= 1
    assert any(r["key"] == "stale" for r in folded["retracted"])

    written = fold_and_persist(session)
    assert written is not None
    assert records_dir().joinpath(f"{session}.json").is_file()
    assert spool_dir().joinpath(f"{session}.jsonl").is_file()

    loaded = read_stance(session)
    assert loaded is not None
    assert json.dumps(loaded, sort_keys=True) == json.dumps(written, sort_keys=True)
