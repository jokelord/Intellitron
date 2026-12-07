"""Tests for Skill discovery, installation paths and placeholders."""

import json
import shlex
import sys
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest

from backend.tools.skill_ops import list_skills, read_skill
from backend.agent.agent_runner import current_session_context


@pytest.fixture(autouse=True)
def cleanup_context():
    yield
    current_session_context.clear()


@pytest.fixture
def mock_skill(tmp_path):
    """Create a temporary skill with {{SESSION_ID}} in SKILL.md."""
    skill_dir = tmp_path / "test_skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: test-skill\n"
        "description: Test skill for session template substitution.\n"
        "---\n\n"
        "# Test Skill\n\n"
        "Run: script --session-id {{SESSION_ID}} --files {{SKILL_DIR}}/data",
        encoding="utf-8",
    )
    return tmp_path


def test_shell_aliases_render_literal_paths_without_touching_other_variables(tmp_path):
    skill_dir = tmp_path / "installed skills ' $ data"
    skill_dir.mkdir()
    body = (
        "---\nname: imported-skill\ndescription: An imported skill.\n---\n"
        'python "$skill/scripts/run.py" "${skill}/examples/case.json" "$work"\n'
        "python '$skill/scripts/run.py' ${skill}/examples/case.json $raw\n"
        "cd \"$skill\"\n"
        r"Keep $skill_name, ${skill_dir} and \$skill/scripts/example.py literal."
    )
    skill_file = skill_dir / "SKILL.md"
    skill_file.write_text(body, encoding="utf-8")

    with patch("backend.tools.skill_ops._get_skills_dir", return_value=tmp_path):
        loaded = read_skill("imported-skill")

    first, second, cd, literal = loaded.splitlines()[4:8]
    expected_paths = [str(skill_dir / "scripts/run.py"), str(skill_dir / "examples/case.json")]
    assert shlex.split(first) == ["python", *expected_paths, "$work"]
    assert shlex.split(second) == ["python", *expected_paths, "$raw"]
    assert shlex.split(cd) == ["cd", str(skill_dir)]
    assert literal == body.splitlines()[-1]
    assert skill_file.read_text(encoding="utf-8") == body


@pytest.mark.parametrize("dirname", ["skill with spaces", "skill ' \" $ data"])
def test_shell_aliases_render_inside_quoted_options(tmp_path, monkeypatch, dirname):
    skill_dir = tmp_path / dirname
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: imported-skill\ndescription: An imported skill.\n---\n"
        'tool "--path=$skill/assets/example.txt" '
        "'--config=${skill}/examples/case.json'\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("backend.tools.skill_ops._get_skills_dir", lambda: tmp_path)

    command = read_skill("imported-skill").splitlines()[4]
    assert shlex.split(command) == [
        "tool",
        f"--path={skill_dir / 'assets/example.txt'}",
        f"--config={skill_dir / 'examples/case.json'}",
    ]


@pytest.mark.parametrize(("quote", "alias"), [('"', "$skill"), ("'", "${skill}")])
def test_shell_aliases_render_at_start_of_multiline_quoted_arguments(
    tmp_path, monkeypatch, quote, alias
):
    skill_dir = tmp_path / "installed skill ' \" $ data"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: imported-skill\ndescription: An imported skill.\n---\n"
        f"A quote character in prose {quote}\n"
        f"tool {quote}{alias}/assets/example.txt\nsecond line{quote}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("backend.tools.skill_ops._get_skills_dir", lambda: tmp_path)

    first_line, second_line = read_skill("imported-skill").splitlines()[5:7]
    assert shlex.split(f"{first_line}\n{second_line}") == [
        "tool",
        f"{skill_dir / 'assets/example.txt'}\nsecond line",
    ]


@pytest.mark.parametrize(
    ("packages", "requested", "expected_directory"),
    [
        (
            (("sample-tool", "other-tool"), ("z-package", "sample-tool")),
            "sample-tool",
            "z-package",
        ),
        (
            (("sample-tool", "first-tool"), ("sample_tool", "second-tool")),
            "sample_tool",
            "sample_tool",
        ),
        (
            (("sample-tool", "sample-tool"), ("z-package", "sample-tool")),
            "sample-tool",
            None,
        ),
        (
            (("sample-tool-kit", "first-tool"), ("sample_tool-kit", "second-tool")),
            "sample_tool_kit",
            None,
        ),
    ],
    ids=["declared-name-first", "exact-directory-first", "duplicate-name", "duplicate-alias"],
)
def test_skill_lookup_precedence(tmp_path, monkeypatch, packages, requested, expected_directory):
    for dirname, skill_name in packages:
        skill_dir = tmp_path / dirname
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: {skill_name}\ndescription: A test skill.\n---\n",
            encoding="utf-8",
        )
    monkeypatch.setattr("backend.tools.skill_ops._get_skills_dir", lambda: tmp_path)

    result = read_skill(requested)
    if expected_directory is None:
        assert "匹配多个" in result
        assert "Skill 安装目录\n" not in result
        assert all(dirname in result for dirname, _ in packages)
    else:
        assert result.endswith(f"\n\nSkill 安装目录\n{tmp_path / expected_directory}")


def test_template_free_skill_paths_work_from_the_agent_workdir(tmp_path, monkeypatch):
    from backend.agent.agent_runner import _create_tool_wrapper
    from backend.config import AgentConfig, AppConfig, ReadFileConfig
    from backend.security.capabilities import build_session_capability
    from backend.tools import file_ops, sys_ops
    from backend.tools.read_file.service import ReadFileService

    root = tmp_path / "skills"
    skill_dir = root / "portable-skill"
    references = skill_dir / "references"
    scripts = skill_dir / "scripts"
    work_dir = tmp_path / "work"
    for folder in (references, scripts, work_dir):
        folder.mkdir(parents=True)
    body = (
        "---\nname: portable-skill\ndescription: A skill without placeholders.\n---\n"
        "See [the workflow](references/workflow.md).\n"
    )
    (skill_dir / "SKILL.md").write_text(body, encoding="utf-8")
    (references / "workflow.md").write_text("Run `python ../scripts/run.py`.\n", encoding="utf-8")
    (scripts / "run.py").write_text("print('Portable skill ran')\n", encoding="utf-8")
    monkeypatch.setattr("backend.tools.skill_ops._get_skills_dir", lambda: root)

    config = AppConfig(
        read_file=ReadFileConfig(allowed_roots=[str(tmp_path)]),
        agent=AgentConfig(work_dir=str(work_dir), python_executable=sys.executable),
    )
    capability = build_session_capability(config, session_id=str(uuid4()), mode="tool_calling")
    monkeypatch.setattr(file_ops, "_read_file_service", ReadFileService(config.read_file))
    read_tool = _create_tool_wrapper(file_ops.read_file, "read_file")
    exec_tool = _create_tool_wrapper(sys_ops.exec_command, "exec_command")
    for tool in (read_tool, exec_tool):
        tool._injected_session_id = capability.session_id
        tool._injected_capability = capability

    loaded = _create_tool_wrapper(read_skill, "read_skill").forward(skill_name="portable-skill")
    loaded_body, _, installed = loaded.rpartition("\n\nSkill 安装目录\n")
    assert loaded_body == body
    reference = Path(installed) / "references/workflow.md"
    assert "Run `python ../scripts/run.py`" in read_tool.forward(file_path=str(reference))
    script = (reference.parent / "../scripts/run.py").resolve(strict=True)
    assert exec_tool.forward(command=shlex.join(["python", str(script)])).strip() == "Portable skill ran"


class TestSessionIdTemplate:
    def test_session_id_replaced_when_set(self, mock_skill):
        current_session_context.set("abc-123")
        with patch("backend.tools.skill_ops._get_skills_dir", return_value=mock_skill):
            result = read_skill("test-skill")
        assert "abc-123" in result
        assert "{{SESSION_ID}}" not in result

    def test_session_id_empty_when_not_set(self, mock_skill):
        # No session context set
        with patch("backend.tools.skill_ops._get_skills_dir", return_value=mock_skill):
            result = read_skill("test_skill")
        assert "{{SESSION_ID}}" not in result
        assert "--session-id " in result  # replaced with empty string

    def test_skill_dir_still_replaced(self, mock_skill):
        current_session_context.set("xyz-789")
        with patch("backend.tools.skill_ops._get_skills_dir", return_value=mock_skill):
            result = read_skill("test-skill")
        skill_dir_str = str(mock_skill / "test_skill")
        assert skill_dir_str in result
        assert "{{SKILL_DIR}}" not in result

    def test_read_skill_resolves_directory_name(self, tmp_path):
        skill_dir = tmp_path / "playwright-cli"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            "---\nname: playwright-browser-skill\ndescription: browser test\n---\n\n"
            "# Browser Skill\n\nbrowser tool doc",
            encoding="utf-8",
        )

        with patch("backend.tools.skill_ops._get_skills_dir", return_value=tmp_path):
            result = read_skill("playwright-cli")

        assert "browser tool doc" in result

    def test_read_skill_resolves_frontmatter_name_alias(self, tmp_path):
        skill_dir = tmp_path / "playwright-cli"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            "---\nname: playwright-browser-skill\ndescription: browser test\n---\n\n"
            "# Browser Skill\n\nbrowser tool doc",
            encoding="utf-8",
        )

        with patch("backend.tools.skill_ops._get_skills_dir", return_value=tmp_path):
            result = read_skill("playwright-browser-skill")

        assert "browser tool doc" in result

    def test_read_skill_resolves_underscore_alias_for_hyphenated_name(self, mock_skill):
        with patch("backend.tools.skill_ops._get_skills_dir", return_value=mock_skill):
            result = read_skill("test_skill")

        assert "# Test Skill" in result

    def test_list_skills_returns_frontmatter_name_for_progressive_disclosure(
        self, tmp_path
    ):
        skill_dir = tmp_path / "playwright-cli"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            "---\nname: playwright-browser-skill\ndescription: browser test\n---\n\n"
            "# Browser Skill\n\nbody text that must stay out of list output",
            encoding="utf-8",
        )

        with patch("backend.tools.skill_ops._get_skills_dir", return_value=tmp_path):
            result = list_skills()

        payload = json.loads(result)
        assert payload["skills"] == [
            {
                "name": "playwright-browser-skill",
                "description": "browser test",
                "path": "playwright-cli/SKILL.md",
            }
        ]
        assert "body text that must stay out of list output" not in result

    def test_list_skills_ignores_hidden_directories(self, tmp_path):
        hidden_dir = tmp_path / ".hidden-skill"
        hidden_dir.mkdir()
        (hidden_dir / "SKILL.md").write_text(
            "---\nname: hidden-skill\ndescription: hidden\n---\n\n# Hidden",
            encoding="utf-8",
        )
        visible_dir = tmp_path / "visible-skill"
        visible_dir.mkdir()
        (visible_dir / "SKILL.md").write_text(
            "---\nname: visible-skill\ndescription: visible\n---\n\n# Visible",
            encoding="utf-8",
        )

        with patch("backend.tools.skill_ops._get_skills_dir", return_value=tmp_path):
            result = list_skills()

        payload = json.loads(result)
        assert [skill["name"] for skill in payload["skills"]] == ["visible-skill"]

    def test_list_skills_reports_malformed_frontmatter_without_crashing(self, tmp_path):
        skill_dir = tmp_path / "bad-skill"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            "---\nname: Bad Skill!\ndescription: broken\n---\n\n# Bad",
            encoding="utf-8",
        )

        with patch("backend.tools.skill_ops._get_skills_dir", return_value=tmp_path):
            result = list_skills()

        payload = json.loads(result)
        assert payload["skills"][0]["name"] == "bad-skill"
        assert "invalid" in payload["skills"][0]["error"]

    def test_read_skill_reports_missing_skill_md(self, tmp_path):
        skill_dir = tmp_path / "empty-skill"
        skill_dir.mkdir()

        with patch("backend.tools.skill_ops._get_skills_dir", return_value=tmp_path):
            result = read_skill("empty-skill")

        assert "缺少 SKILL.md" in result
