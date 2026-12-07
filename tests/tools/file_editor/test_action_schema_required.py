import pytest
from pydantic import ValidationError

from openhands.tools.file_editor.definition import FileEditorAction


def test_file_editor_action_requires_path() -> None:
    schema = FileEditorAction.model_json_schema()
    assert "path" in schema["required"]


def test_file_editor_action_rejects_missing_path() -> None:
    with pytest.raises(ValidationError) as exc_info:
        FileEditorAction(command="create", file_text="content")

    assert "path" in str(exc_info.value)
