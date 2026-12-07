from __future__ import annotations

import pytest

from openhands.sdk.retrieval.manager import _command_class, _command_excerpt


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("Get-ChildItem -Force | Select-Object Name", "read"),
        ("git --no-pager status --short", "read"),
        ("cat README.md", "read"),
        ("pytest -q", "write"),
        (r".\.venv\Scripts\python.exe -m pytest -q", "write"),
        ("sed -i 's/a/b/' app/main.py", "write"),
        ("npm run build", "write"),
        ("python scripts/check.py", "other"),
        ("", "unknown"),
        (None, "unknown"),
    ],
)
def test_command_class(command: str | None, expected: str) -> None:
    assert _command_class(command) == expected


def test_command_excerpt_collapses_and_bounds() -> None:
    assert _command_excerpt("a\n  b\tc") == "a b c"
    assert _command_excerpt(None) == ""
    assert len(_command_excerpt("x" * 500)) == 120
