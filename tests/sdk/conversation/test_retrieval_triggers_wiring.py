"""T09 接线：工具事件到索引触发、SessionStart 启动与关闭。"""

from pathlib import Path

import pytest

from openhands.sdk.agent import Agent
from openhands.sdk.context.agent_context import AgentContext
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.event import ActionEvent, ObservationEvent
from openhands.sdk.llm import Message, MessageToolCall, TextContent
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool.builtins.finish import FinishObservation
from openhands.sdk.tool.schema import Action


class _WiringFileAction(Action):
    """Minimal path/command-bearing action (stands in for file_editor)."""

    path: str
    command: str = "view"


class _Recorder:
    """Records trigger calls without touching the filesystem index."""

    def __init__(self) -> None:
        self.starts = 0
        self.writes: list[str] = []
        self.terminals = 0
        self.closed = 0

    def start(self) -> None:
        self.starts += 1

    def on_file_write(self, relpath: str) -> None:
        self.writes.append(relpath)

    def on_terminal(self) -> None:
        self.terminals += 1

    def close(self) -> None:
        self.closed += 1


class _RaisingRecorder(_Recorder):
    def on_file_write(self, relpath: str) -> None:
        raise RuntimeError("trigger boom")


@pytest.fixture
def conversation(tmp_path: Path):
    agent = Agent(
        llm=TestLLM.from_messages(
            [Message(role="assistant", content=[TextContent(text="ok")])],
            model="test-model",
        ),
        tools=[],
        include_default_tools=[],
        agent_context=AgentContext(skills=[]),
    )
    conv = LocalConversation(
        agent=agent,
        workspace=tmp_path,
        persistence_dir=tmp_path / "conversation",
        delete_on_close=True,
    )
    recorder = _Recorder()
    original = conv._retrieval_triggers
    conv._retrieval_triggers = recorder  # type: ignore[assignment]
    try:
        yield conv, recorder
    finally:
        conv._retrieval_triggers = original
        conv.close()
        original.close()


def _append_action(
    conv: LocalConversation,
    path: str,
    *,
    command: str,
    tool_name: str = "file_editor",
) -> ActionEvent:
    event = ActionEvent(
        thought=[TextContent(text="touch")],
        action=_WiringFileAction(path=path, command=command),
        tool_name=tool_name,
        tool_call_id="tc1",
        tool_call=MessageToolCall(
            id="tc1", name=tool_name, arguments="{}", origin="completion"
        ),
        llm_response_id="r1",
        source="agent",
    )
    with conv._state:
        conv._on_event(event)
    return event


def _observation(
    event: ActionEvent, *, tool_name: str | None = None
) -> ObservationEvent:
    return ObservationEvent(
        observation=FinishObservation(content=[TextContent(text="tool-result")]),
        action_id=event.id,
        tool_name=tool_name or event.tool_name,
        tool_call_id=event.tool_call_id,
    )


def _emit(conv: LocalConversation, event: ObservationEvent) -> None:
    with conv._state:
        conv._on_event(event)


def _workspace_path(conv: LocalConversation, relpath: str) -> str:
    return str(Path(conv.workspace.working_dir) / relpath)


def test_file_write_triggers_directed_update(conversation) -> None:
    conv, recorder = conversation
    action = _append_action(conv, _workspace_path(conv, "src/app.py"), command="create")

    _emit(conv, _observation(action))

    assert recorder.writes == ["src/app.py"]


def test_read_only_view_does_not_trigger_update(conversation) -> None:
    conv, recorder = conversation
    action = _append_action(conv, _workspace_path(conv, "src/app.py"), command="view")

    _emit(conv, _observation(action))

    assert recorder.writes == []


def test_terminal_observation_triggers_debounced_scan(conversation) -> None:
    conv, recorder = conversation
    action = _append_action(conv, "ls", command="", tool_name="terminal")

    _emit(conv, _observation(action))

    assert recorder.terminals == 1


def test_unrelated_tool_observation_does_not_trigger(conversation) -> None:
    conv, recorder = conversation
    action = _append_action(conv, "x", command="create", tool_name="finish")

    _emit(conv, _observation(action))

    assert recorder.writes == []
    assert recorder.terminals == 0


def test_trigger_failure_does_not_block_event_persistence(conversation) -> None:
    conv, _ = conversation
    conv._retrieval_triggers = _RaisingRecorder()  # type: ignore[assignment]
    action = _append_action(conv, _workspace_path(conv, "src/app.py"), command="create")

    observation = _observation(action)
    _emit(conv, observation)

    assert any(event.id == observation.id for event in conv.state.events)


def test_session_start_and_close_wire_to_controller(conversation) -> None:
    conv, recorder = conversation

    conv._start_retrieval_triggers()
    assert recorder.starts == 1

    conv.close()
    assert recorder.closed == 1
