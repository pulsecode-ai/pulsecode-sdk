from openhands.sdk.context.prompts.sections.static import VersionControlSection


def test_version_control_prompt_uses_pulsecode_identity_only() -> None:
    body = VersionControlSection.body

    assert "Co-authored-by" not in body
    assert "openhands@all-hands.dev" not in body
    assert '"pulsecode"' in body
    assert '"lntano_031@qq.com"' in body
