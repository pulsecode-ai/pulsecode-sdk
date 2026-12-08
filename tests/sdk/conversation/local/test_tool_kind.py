from openhands.sdk.conversation.impl.local_conversation import _tool_kind
from openhands.tools.file_editor.definition import FileEditorAction
from openhands.tools.terminal.definition import TerminalAction


def test_tool_kind_classification() -> None:
    assert _tool_kind("code_search", None) == "lookup"
    assert _tool_kind("read_file", None) == "read"
    assert (
        _tool_kind("terminal", TerminalAction(command="Get-Content README.md"))
        == "read"
    )
    assert (
        _tool_kind("terminal", TerminalAction(command="Select-String foo")) == "lookup"
    )
    assert _tool_kind("terminal", TerminalAction(command="pytest -q")) == "write"
    assert (
        _tool_kind("file_editor", FileEditorAction(command="view", path="x.py"))
        == "read"
    )
    assert (
        _tool_kind(
            "file_editor",
            FileEditorAction(command="create", path="x.py", file_text="x"),
        )
        == "write"
    )
    assert _tool_kind("other", None) == "other"
