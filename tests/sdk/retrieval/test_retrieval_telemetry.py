"""检索遥测记录器的单元测试（状态机 / CSV / 埋点归类）。"""

from __future__ import annotations

import csv
import io
import re

import pytest

from openhands.sdk.retrieval import telemetry as telemetry_module
from openhands.sdk.retrieval.telemetry import (
    CSV_HEADER,
    MAX_DURATION_SECONDS,
    STATE_EXPIRED,
    STATE_IDLE,
    STATE_RECORDING,
    RetrievalTelemetry,
    TelemetryConflict,
)


def _parse_csv(text: str) -> list[list[str]]:
    assert text.startswith("\ufeff"), "CSV 必须以 UTF-8 BOM 开头"
    return list(csv.reader(io.StringIO(text[1:])))


def test_start_stop_roundtrip_writes_header_and_metrics() -> None:
    telemetry = RetrievalTelemetry()
    started = telemetry.start()

    assert started["state"] == STATE_RECORDING
    assert started["max_duration_s"] == MAX_DURATION_SECONDS
    assert started["session_id"]

    telemetry.record_search(
        category="agent_tool",
        workspaces="/work",
        conversation_id="conv-1",
        conversation_title="demo",
        trigger_id="evt-1",
        query="where is main",
        mode="hybrid",
        top_k=10,
        took_ms=12,
        lexical_ms=3,
        vector_ms=5,
        graph_ms=4,
        stale_retries=1,
        hits=2,
        top_score=0.5,
        top_path="src/main.py",
        index_state="ready",
        files_indexed=1,
        files_total=2,
        channels={"lexical": "ok", "vector": "ok"},
        embedding_model="bge-m3",
    )

    result = telemetry.stop()

    assert result["state"] == "stopped"
    assert result["record_count"] == 1
    assert re.fullmatch(r"pulsecode-\d{8}-\d{6}-log\.csv", result["csv_filename"])

    rows = _parse_csv(result["csv"])
    assert rows[0] == CSV_HEADER

    row = rows[1]
    assert row[0] == "1"
    assert row[1] == "/work | demo | conv-1"
    assert row[2] == "agent_tool - evt-1"
    assert row[5] == "where is main"
    assert row[9] == "12"
    assert row[10] == "3"
    assert row[11] == "5"
    assert row[12] == "4"
    assert row[13] == "1"
    assert row[14] == "2"
    assert row[15] == "0.5000"
    assert row[16] == "src/main.py"
    assert row[21] == "lexical:ok,vector:ok"

    # 停止后回到空闲。
    assert telemetry.status()["state"] == STATE_IDLE


def test_repeated_start_conflicts() -> None:
    telemetry = RetrievalTelemetry()
    telemetry.start()
    with pytest.raises(TelemetryConflict):
        telemetry.start()


def test_stop_when_idle_conflicts() -> None:
    telemetry = RetrievalTelemetry()
    with pytest.raises(TelemetryConflict):
        telemetry.stop()


def test_expiry_marks_expired_blocks_start_and_records() -> None:
    telemetry = RetrievalTelemetry()
    telemetry.start()
    assert telemetry._session is not None
    # 把开始时间推回到超过上限之前，触发惰性过期。
    telemetry._session.started_monotonic = telemetry_module._monotonic_now() - (
        MAX_DURATION_SECONDS + 1
    )

    assert telemetry.status()["state"] == STATE_EXPIRED
    assert telemetry.record_search(category="agent_tool", workspaces="/w") is False
    with pytest.raises(TelemetryConflict):
        telemetry.start()

    result = telemetry.stop()
    assert result["state"] == "expired"


def test_record_ignored_when_idle() -> None:
    telemetry = RetrievalTelemetry()
    assert telemetry.record_search(category="agent_tool", workspaces="/w") is False


def test_record_limit_truncates_and_annotates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telemetry_module, "MAX_RECORDS", 2)
    telemetry = RetrievalTelemetry()
    telemetry.start()

    assert telemetry.record_search(category="agent_tool", workspaces="/w", query="q1")
    assert telemetry.record_search(category="agent_tool", workspaces="/w", query="q2")
    assert not telemetry.record_search(
        category="agent_tool", workspaces="/w", query="q3"
    )

    result = telemetry.stop()
    assert result["record_count"] == 2
    rows = _parse_csv(result["csv"])
    assert len(rows[0]) == len(CSV_HEADER)
    assert any("truncated" in cell for cell in rows[-1])
    assert len(rows[-1]) == len(CSV_HEADER)


def test_category_and_trigger_columns_for_each_source() -> None:
    telemetry = RetrievalTelemetry()
    telemetry.start()
    telemetry.record_search(
        category="user_search",
        workspaces="/w",
        conversation_id="conv-9",
        trigger_id="conv-9",
        query="q",
    )
    telemetry.record_index_maintenance(
        project_root="/w",
        took_ms=7,
        state="ready",
        files_indexed=3,
        files_total=3,
        channels={"lexical": "ok"},
    )
    rows = _parse_csv(telemetry.stop()["csv"])

    assert rows[1][2] == "user_search - conv-9"
    assert rows[2][2] == "index_maintenance - /w"
    # 索引维护没有召回检索的 query / hits。
    assert rows[2][5] == ""
    assert rows[2][14] == "0"
    assert rows[2][18] == "ready"


def test_csv_escapes_commas_quotes_and_newlines() -> None:
    telemetry = RetrievalTelemetry()
    telemetry.start()
    telemetry.record_search(
        category="agent_tool",
        workspaces="/w",
        query='a,b "quoted"\nline',
    )
    rows = _parse_csv(telemetry.stop()["csv"])
    assert rows[1][5] == 'a,b "quoted"\nline'


def test_get_telemetry_is_process_singleton() -> None:
    from openhands.sdk.retrieval.telemetry import get_telemetry

    assert get_telemetry() is get_telemetry()
