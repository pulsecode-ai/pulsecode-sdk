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
    thinking_context,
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


def test_header_is_unified_and_fixed() -> None:
    """统一表头：前三列 + 公共列 + 检索专属列，顺序与列数固定。"""
    assert len(CSV_HEADER) == 30
    assert CSV_HEADER[:3] == [
        "seq",
        "workspace_conversation_title_conversation_id",
        "category_trigger_id",
    ]
    assert CSV_HEADER[3:12] == [
        "started_at",
        "finished_at",
        "duration_ms",
        "step_index",
        "tool",
        "kind",
        "target",
        "status",
        "result_size",
    ]
    assert CSV_HEADER[12:] == [
        "query",
        "mode",
        "top_k",
        "path_filter",
        "lexical_ms",
        "vector_ms",
        "graph_ms",
        "overhead_ms",
        "stale_retries",
        "hits",
        "top_score",
        "top_path",
        "index_state",
        "files_indexed",
        "files_total",
        "channels",
        "embedding_model",
        "error",
    ]
    # 旧的单列名已被统一的公共列取代。
    assert "took_ms" not in CSV_HEADER
    assert "degraded" not in CSV_HEADER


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
    assert len(row) == len(CSV_HEADER)
    assert row[0] == "1"
    assert row[1] == "/work | demo | conv-1"
    assert row[2] == "agent_tool - evt-1"
    # 检索行没有公共 span 的 step/tool/kind/target/result_size。
    assert row[6] == ""
    assert row[7] == ""
    assert row[8] == ""
    assert row[9] == ""
    assert row[10] == "ok"
    assert row[11] == ""
    assert row[12] == "where is main"
    assert row[13] == "hybrid"
    assert row[14] == "10"
    assert row[16] == "3"
    assert row[17] == "5"
    assert row[18] == "4"
    # took_ms(12) 恰好等于三路之和，overhead 为 0。
    assert row[5] == "12"
    assert row[19] == "小于1毫秒"
    assert row[20] == "1"
    assert row[21] == "2"
    assert row[22] == "0.5000"
    assert row[23] == "src/main.py"
    assert row[27] == "lexical:ok,vector:ok"

    # 导出末尾追加四个公共指标汇总行：thinking/lookup/read/write。
    summary = rows[2:6]
    assert [r[8] for r in summary] == ["thinking", "lookup", "read", "write"]
    assert [r[9] for r in summary] == [
        "thinking_total_ms",
        "lookup_total_ms",
        "read_total_ms",
        "write_total_ms",
    ]
    assert [r[5] for r in summary] == ["小于1毫秒"] * 4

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
    # 空 mode 下三路通道都不参与，只留 duration/overhead。
    assert rows[1][16] == ""
    assert rows[1][17] == ""
    assert rows[1][18] == ""
    assert rows[2][2] == "index_maintenance - /w"
    assert rows[2][1] == "/w | workspace-level | -"
    # 索引维护行用 ``index`` 标识模式，不属于任何召回通道。
    assert rows[2][13] == "index"
    assert rows[2][16] == ""
    assert rows[2][17] == ""
    assert rows[2][18] == ""
    # 索引维护没有召回检索的 query / hits。
    assert rows[2][12] == ""
    assert rows[2][21] == "0"
    assert rows[2][24] == "ready"
    assert rows[2][19] == "7"


def test_index_maintenance_mode_cell_is_index_and_layout_unchanged() -> None:
    telemetry = RetrievalTelemetry()
    telemetry.start()
    telemetry.record_index_maintenance(project_root="/w", took_ms=7)

    rows = _parse_csv(telemetry.stop()["csv"])

    assert rows[0] == CSV_HEADER
    assert len(rows[1]) == len(CSV_HEADER)
    assert rows[1][13] == "index"
    # index 不属于任何通道，三路耗时仍留空。
    assert rows[1][16] == ""
    assert rows[1][17] == ""
    assert rows[1][18] == ""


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

    assert rows[1][29] == "degraded: vector: embedder unavailable"
    assert rows[1][10] == "error"
    assert rows[2][29] == "degraded: vector: embedder unavailable; boom"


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
    assert hybrid[5] == "20"
    assert hybrid[16] == "小于1毫秒"
    assert hybrid[17] == "1"
    assert hybrid[18] == "小于1毫秒"
    assert hybrid[19] == "19"

    lexical_only = rows[2]
    assert lexical_only[5] == "小于1毫秒"
    assert lexical_only[16] == "小于1毫秒"
    # vector / graph 未参与 lexical 模式，留空而不是伪造 0。
    assert lexical_only[17] == ""
    assert lexical_only[18] == ""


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
    assert rows[1][12] == 'a,b "quoted"\nline'


def test_get_telemetry_is_process_singleton() -> None:
    from openhands.sdk.retrieval.telemetry import get_telemetry

    assert get_telemetry() is get_telemetry()


def test_thinking_and_tool_spans_fill_common_columns() -> None:
    telemetry = RetrievalTelemetry()
    telemetry.start(utc_offset_minutes=-480)

    assert telemetry.record_thinking(model="gpt-4o", duration_ms=0, status="ok")
    assert telemetry.record_tool(
        tool="terminal",
        duration_ms=2,
        target="ls -la",
        result_size=0,
        status="empty",
        workspaces="/w",
        conversation_id="conv-1",
    )
    assert telemetry.status()["record_count"] == 2

    rows = _parse_csv(telemetry.stop()["csv"])

    thinking = rows[1]
    assert thinking[2] == "thinking - -"
    assert thinking[5] == "小于1毫秒"
    assert thinking[6] == ""
    assert thinking[7] == "llm"
    assert thinking[8] == "thinking"
    assert thinking[9] == "gpt-4o"
    assert thinking[10] == "ok"
    assert thinking[11] == ""
    # thinking 不属于任何检索模式，检索专属列整段留空。
    assert thinking[12:] == [""] * 18

    tool = rows[2]
    assert tool[2] == "tool - -"
    assert tool[5] == "2"
    assert tool[7] == "terminal"
    assert tool[8] == "other"
    assert tool[9] == "ls -la"
    assert tool[10] == "empty"
    assert tool[11] == "0"
    assert tool[12:] == [""] * 18


def test_code_index_off_csv_has_only_public_columns_filled() -> None:
    """关闭态只会有 thinking/tool 行，检索专属列留空而不是缺列。"""
    telemetry = RetrievalTelemetry()
    telemetry.start()
    telemetry.record_thinking(model="gpt-4o", duration_ms=5)
    telemetry.record_tool(
        tool="file_editor", duration_ms=1, status="ok", result_size=12
    )

    rows = _parse_csv(telemetry.stop()["csv"])
    assert len(rows[0]) == len(CSV_HEADER)
    for row in rows[1:]:
        assert len(row) == len(CSV_HEADER)
        # 公共列有值。
        assert row[10]
        # 检索专属列全部为空。
        assert row[12:] == [""] * 18


def test_span_record_failure_is_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    telemetry = RetrievalTelemetry()
    telemetry.start()

    def _raise(**_unused: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(telemetry_module, "TelemetryRecord", _raise)

    # 拼装失败只记日志并返回 False，绝不抛到调用方的主流程。
    assert telemetry.record_thinking(model="gpt-4o") is False
    assert telemetry.record_tool(tool="terminal") is False


def test_public_metric_summary_uses_tool_kinds() -> None:
    telemetry = RetrievalTelemetry()
    telemetry.start()
    telemetry.record_thinking(model="m", duration_ms=7)
    telemetry.record_tool(tool="code_search", duration_ms=11, kind="lookup")
    telemetry.record_tool(tool="read_file", duration_ms=5, kind="read")
    telemetry.record_tool(tool="file_editor", duration_ms=13, kind="write")

    rows = _parse_csv(telemetry.stop()["csv"])
    summary = rows[5:9]

    assert [row[8] for row in summary] == ["thinking", "lookup", "read", "write"]
    assert [row[5] for row in summary] == ["7", "11", "5", "13"]
    assert [row[11] for row in summary] == ["1", "1", "1", "1"]


def test_thinking_span_carries_agent_context() -> None:
    telemetry = RetrievalTelemetry()
    telemetry.start()
    with thinking_context("conv-ctx", "/ws", 3):
        telemetry.record_thinking(model="m", duration_ms=1)

    row = _parse_csv(telemetry.stop()["csv"])[1]
    assert row[1] == "/ws | - | conv-ctx"
    assert row[6] == "3"
