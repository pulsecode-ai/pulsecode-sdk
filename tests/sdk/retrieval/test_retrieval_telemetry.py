"""检索遥测记录器的单元测试（状态机 / CSV / 埋点归类）。"""

from __future__ import annotations

import csv
import io
import re
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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


def _start_with_shanghai(telemetry: RetrievalTelemetry) -> dict:
    """优先用 IANA 时区名；本机缺少 tzdata 时改走偏移回退路径。"""
    try:
        ZoneInfo("Asia/Shanghai")
    except ZoneInfoNotFoundError:
        return telemetry.start(utc_offset_minutes=-480)
    return telemetry.start(timezone_name="Asia/Shanghai")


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
    assert len(CSV_HEADER) == 24
    assert "degraded" not in CSV_HEADER
    assert "overhead_ms" in CSV_HEADER
    assert CSV_HEADER.index("overhead_ms") == CSV_HEADER.index("graph_ms") + 1
    assert CSV_HEADER.index("index_state") == 18
    assert CSV_HEADER.index("files_indexed") == 19
    assert CSV_HEADER.index("files_total") == 20
    assert CSV_HEADER.index("channels") == 21
    assert CSV_HEADER.index("embedding_model") == 22
    assert CSV_HEADER.index("error") == 23

    row = rows[1]
    assert row[0] == "1"
    assert row[1] == "/work | demo | conv-1"
    assert row[2] == "agent_tool - evt-1"
    assert row[5] == "where is main"
    assert row[9] == "12"
    assert row[10] == "3"
    assert row[11] == "5"
    assert row[12] == "4"
    # took_ms(12) 恰好等于三路之和，overhead 为 0。
    assert row[13] == "小于1毫秒"
    assert row[14] == "1"
    assert row[15] == "2"
    assert row[16] == "0.5000"
    assert row[17] == "src/main.py"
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
    # 空 mode 下三路通道都不参与，只留 took/overhead。
    assert rows[1][10] == ""
    assert rows[1][11] == ""
    assert rows[1][12] == ""
    assert rows[2][2] == "index_maintenance - /w"
    assert rows[2][1] == "/w | workspace-level | -"
    # 索引维护行用 ``index`` 标识模式，不属于任何召回通道。
    assert rows[2][6] == "index"
    assert rows[2][10] == ""
    assert rows[2][11] == ""
    assert rows[2][12] == ""
    # 索引维护没有召回检索的 query / hits。
    assert rows[2][5] == ""
    assert rows[2][15] == "0"
    assert rows[2][18] == "ready"
    assert rows[2][13] == "7"


def test_index_maintenance_mode_cell_is_index_and_layout_unchanged() -> None:
    telemetry = RetrievalTelemetry()
    telemetry.start()
    telemetry.record_index_maintenance(project_root="/w", took_ms=7)

    rows = _parse_csv(telemetry.stop()["csv"])

    assert rows[0] == CSV_HEADER
    assert len(CSV_HEADER) == 24
    assert len(rows[1]) == 24
    assert rows[1][6] == "index"
    # index 不属于任何通道，三路耗时仍留空。
    assert rows[1][10] == ""
    assert rows[1][11] == ""
    assert rows[1][12] == ""


def test_degraded_reason_is_merged_into_error_column() -> None:
    telemetry = RetrievalTelemetry()
    telemetry.start()
    telemetry.record_search(
        category="agent_tool",
        workspaces="/w",
        degraded="vector: embedder unavailable",
    )
    telemetry.record_search(
        category="agent_tool",
        workspaces="/w",
        degraded="vector: embedder unavailable",
        error="boom",
    )
    rows = _parse_csv(telemetry.stop()["csv"])

    assert rows[1][23] == "degraded: vector: embedder unavailable"
    assert rows[2][23] == "degraded: vector: embedder unavailable; boom"


def test_times_render_in_session_timezone() -> None:
    telemetry = RetrievalTelemetry()
    started = _start_with_shanghai(telemetry)
    assert started["started_at"].endswith("+08:00")
    assert started["deadline_at"].endswith("+08:00")

    telemetry.record_search(
        category="agent_tool",
        workspaces="/w",
        started_at="2026-12-07T07:34:48+00:00",
        finished_at="2026-12-07T07:34:49+00:00",
    )
    result = telemetry.stop()

    assert "+08:00" in result["csv"]
    assert "+00:00" not in result["csv"]
    row = _parse_csv(result["csv"])[1]
    assert row[3] == "2026-12-07T15:34:48+08:00"
    assert row[4] == "2026-12-07T15:34:49+08:00"


def test_timezone_falls_back_to_offset_when_iana_unknown() -> None:
    telemetry = RetrievalTelemetry()
    started = telemetry.start(timezone_name="Not/AZone", utc_offset_minutes=-480)

    assert started["started_at"].endswith("+08:00")
    telemetry.record_search(
        category="agent_tool",
        workspaces="/w",
        started_at="2026-12-07T07:34:48+00:00",
    )
    result = telemetry.stop()
    assert "+08:00" in result["csv"]
    assert "+00:00" not in result["csv"]


def test_invalid_offset_falls_back_to_server_local_timezone() -> None:
    telemetry = RetrievalTelemetry()
    # 超出 timezone() 允许范围（±24h）的偏移不应让 /start 失败。
    started = telemetry.start(utc_offset_minutes=10_000)

    offset = datetime.fromisoformat(started["started_at"]).utcoffset()
    assert offset == datetime.now().astimezone().utcoffset()


def test_durations_under_one_ms_and_overhead() -> None:
    telemetry = RetrievalTelemetry()
    telemetry.start(utc_offset_minutes=-480)
    telemetry.record_search(
        category="agent_tool",
        workspaces="/w",
        mode="hybrid",
        took_ms=20,
        lexical_ms=0,
        vector_ms=1,
        graph_ms=0,
    )
    telemetry.record_search(
        category="agent_tool",
        workspaces="/w",
        mode="lexical",
        took_ms=0,
        lexical_ms=0,
        vector_ms=5,
        graph_ms=5,
    )
    rows = _parse_csv(telemetry.stop()["csv"])

    hybrid = rows[1]
    assert hybrid[9] == "20"
    assert hybrid[10] == "小于1毫秒"
    assert hybrid[11] == "1"
    assert hybrid[12] == "小于1毫秒"
    assert hybrid[13] == "19"

    lexical_only = rows[2]
    assert lexical_only[9] == "小于1毫秒"
    assert lexical_only[10] == "小于1毫秒"
    # vector / graph 未参与 lexical 模式，留空而不是伪造 0。
    assert lexical_only[11] == ""
    assert lexical_only[12] == ""


def test_conversation_titles_backfill_and_index_maintenance_label() -> None:
    telemetry = RetrievalTelemetry()
    telemetry.start()
    telemetry.record_search(
        category="agent_tool",
        workspaces="/w",
        conversation_id="conv-1",
        conversation_title="旧标题",
    )
    telemetry.record_index_maintenance(project_root="/w", took_ms=7)

    assert telemetry.pending_conversation_ids() == {"conv-1"}

    rows = _parse_csv(telemetry.stop(conversation_titles={"conv-1": "新标题"})["csv"])
    assert rows[1][1] == "/w | 新标题 | conv-1"
    assert rows[2][1] == "/w | workspace-level | -"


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
