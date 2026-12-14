import importlib
import json
import os
import re
import shlex
import struct
from uuid import uuid4
from zipfile import ZipFile

import pytest


@pytest.fixture
def renderer():
    return importlib.import_module("backend.skills.ms-word.scripts.render_mermaid")


def test_markdown_mermaid_blocks_keep_order_lines_and_other_fences(renderer):
    source = (
        "# 方案\n\n````text\n```mermaid\nnot a diagram\n```\n````\n\n"
        "```mermaid\nflowchart LR\n A-->B\n```\n正文\n~~~Mermaid\nsequenceDiagram\n A->>B: ok\n~~~\n"
    )
    diagrams = renderer.diagrams(source, markdown=True)
    assert [(d.line, d.source.strip()) for d in diagrams] == [
        (9, "flowchart LR\n A-->B"), (14, "sequenceDiagram\n A->>B: ok"),
    ]
    result = renderer.replace_blocks(source, diagrams, ["figures/a.png", "figures/b.png"])
    assert result == source[:source.index("```mermaid\nflowchart")] + (
        "![Diagram 1](<figures/a.png>)\n正文\n![Diagram 2](<figures/b.png>)\n"
    )


@pytest.mark.parametrize("source", ["text", "```mermaid\n\n```", "```mermaid\nflowchart LR\nA-->B"])
def test_reject_missing_empty_or_unclosed_markdown(renderer, source):
    with pytest.raises(ValueError, match="Mermaid"):
        renderer.diagrams(source, markdown=True)


def test_raw_mermaid_and_page_sizing(renderer):
    assert renderer.diagrams("graph TD\n A-->B", markdown=False)[0].line == 1
    assert renderer.fit(1800, 900, 600, 780) == (600, 300)
    assert renderer.fit(400, 1600, 600, 780) == (195, 780)


@pytest.mark.skipif(os.getenv("RUN_DOCX_MERMAID") != "1", reason="needs local Agent, Chromium, Mermaid and docx-js")
def test_skill_renders_and_embeds_real_mermaid(tmp_path):
    from backend.config import get_config
    from backend.security.capabilities import build_session_capability
    from backend.tools.skill_ops import read_skill
    from backend.tools.sys_ops import exec_command

    skill = read_skill("docx")
    command = next((line for line in skill.splitlines() if line.startswith("python ") and "render_mermaid.py report.md" in line), None)
    assert command, "the loaded skill must supply a Markdown renderer command"
    script = re.search(r"```js\n(.*?)\n```", skill, re.S).group(1)
    cap = build_session_capability(get_config(), session_id=str(uuid4()), mode="tool_calling")

    def run(cmd):
        return exec_command(f"cd {shlex.quote(str(tmp_path))} && {cmd}", session_id=cap.session_id, capability=cap)

    source = "# 方案\n\n```mermaid\nflowchart LR\n A[采集] --> B[分析]\n```\n\n```mermaid\nsequenceDiagram\n A->>B: 发送\n```\n"
    (tmp_path / "report.md").write_text(source)
    result = run(command)
    folder = tmp_path / "figures"
    assert (folder / "manifest.json").is_file(), result
    figures = json.loads((folder / "manifest.json").read_text())
    assert len(figures) == 2
    md = (folder / "rendered.md").read_text()
    assert "mermaid" not in md and "figures/diagram-01.png" in md
    assert (tmp_path / "report.md").read_text() == source
    for figure in figures:
        data = (folder / figure["file"]).read_bytes()
        assert data.startswith(b"\x89PNG") and len(data) > 3000
        assert struct.unpack(">II", data[16:24]) == (3 * figure["width"], 3 * figure["height"])
    assert "already exists" in run(command)
    # Resolve docx-js from the Agent's ordinary build directory.
    js = f"process.chdir({json.dumps(str(tmp_path))});\n" + script
    result = exec_command("node -e " + shlex.quote(js), session_id=cap.session_id, capability=cap)
    output = tmp_path / "report.docx"
    assert output.is_file(), result
    with ZipFile(output) as archive:
        assert archive.read("word/document.xml").count(b"<w:drawing>") == 2
        assert len([p for p in archive.namelist() if p.endswith(".png")]) == 2
    (tmp_path / "bad.mmd").write_text("not a diagram")
    failure = run(command.replace("report.md figures", "bad.mmd broken"))
    assert "bad.mmd:1" in failure and not (tmp_path / "broken").exists()
    example = re.search(r"```mermaid\n(.*?)\n```", skill, re.S).group(1)
    (tmp_path / "中文 示例.mmd").write_text(example)
    result = run(command.replace("report.md figures", "'中文 示例.mmd' single --width 360 --scale 2"))
    data = tmp_path / "single/diagram-01.png"
    assert data.is_file(), result
    assert struct.unpack(">I", data.read_bytes()[16:20])[0] == 720
    assert not (tmp_path / "single/rendered.md").exists()
