from copy import deepcopy
from pathlib import Path
import shlex
import shutil
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest

from backend.config import get_config
from backend.security.capabilities import build_session_capability
from backend.security.command_policy import CommandPolicy
from backend.tools import file_ops, sys_ops


def _session(work, *, narrow=True):
    config = deepcopy(get_config())
    config.agent.work_dir = str(work)
    config.agent.python_executable = sys.executable
    if narrow:
        config.agent.file_operation_roots = [str(work)]
    return build_session_capability(config, session_id=str(uuid4()), mode="tool_calling")


@pytest.fixture
def policy(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "escape").symlink_to(tmp_path)
    (work / "page-1.jpg").symlink_to(tmp_path / "outside.jpg")
    (work / "first.png").symlink_to(tmp_path / "outside.png")
    cap = _session(work)
    return sys_ops._build_command_policy(cap.command_runtime_config(), cap)


def test_document_workflow_in_configured_tmp_root():
    with TemporaryDirectory(dir="/tmp") as folder:
        work = Path(folder)
        cap = _session(work, narrow=False)
        context = dict(session_id=cap.session_id, capability=cap)
        with file_ops.use_file_operation_policy(cap.path_policy(), capability=cap):
            result = file_ops.write_file(str(work / "提案.md"), "proposal")
        assert (work / "提案.md").read_text() == "proposal", result
        (work / "提案.docx").touch()
        listing = sys_ops.exec_command(f"sleep 0; ls -la {work}/*.docx", **context)
        assert "提案.docx" in listing
        package = work / "node_modules/docx"
        (package / "build").mkdir(parents=True)
        (package / "build/index.js").write_text("class Document\n")
        search = sys_ops.exec_command(
            f'cd {package} && ls build; grep -rn --include=\'*.js\' "Document$" .',
            **context,
        )
        assert "index.js:1:class Document" in search
        for command in (
            "which pandoc && pandoc --version",
            f"pandoc {work}/提案.md -o {work}/提案.docx",
            "pdftoppm -jpeg -r 80 out.pdf page",
        ):
            assert sys_ops.preflight_exec_command(command, **context) is None


@pytest.mark.parametrize("command", [
    "pandoc --version",
    "pandoc -t markdown 'my file.docx'",
    "pandoc -f markdown --to=docx --reference-doc=style.docx in.md -oout.docx",
    "pandoc --track-changes=accept --wrap=none in.docx --output out.md",
    "env pandoc --from=docx -tplain in.docx",
    "pdftoppm -jpeg -r 80 out.pdf preview",
    "pdftoppm -png -singlefile -f 1 -l 1 in.pdf preview",
])
def test_document_commands_accept_local_conversions(policy, command):
    assert policy.evaluate_shell(command).allowed
    assert policy.evaluate_argv(shlex.split(command)).allowed


@pytest.mark.parametrize("command", [
    "pandoc ../in.md -o out.docx",
    "pandoc in.md -o../out.docx",
    "pandoc in.md --output=escape/out.docx",
    "pandoc --reference-doc ../style.docx in.md -o out.docx",
    "env pandoc -t markdown /etc/passwd",
    "pdftoppm -jpeg ../in.pdf preview",
    "pdftoppm -png in.pdf escape/preview",
    "pdftoppm -jpeg in.pdf page",
    "pdftoppm -singlefile -png in.pdf first",
])
def test_document_paths_cannot_escape_narrow_roots(policy, command):
    assert policy.evaluate_shell(command).reason_code == "command_path_not_allowed"
    assert policy.evaluate_argv(shlex.split(command)).reason_code == "command_path_not_allowed"


@pytest.mark.parametrize("command", [
    "pandoc --filter=rm in.md",
    "pandoc -Fother in.md",
    "env pandoc --lua-filter task.lua in.md",
    "pandoc -t task.lua in.md",
    "pandoc --pdf-engine=other in.md -o out.pdf",
    "pandoc in.md -o out.PDF",
    "pandoc --defaults settings.yaml in.md",
    "pandoc https://example.org/remote.md -o out.docx",
    "pdftoppm -sep / in.pdf preview",
    "zip -d out.docx '*/'",
    "rm -f out.pdf",
    "env rm -f out.pdf",
    "find . -delete",
    "sudo pandoc --version",
])
def test_document_workflow_keeps_high_risk_operations_denied(policy, command):
    assert not policy.evaluate_shell(command).allowed
    assert not policy.evaluate_argv(shlex.split(command)).allowed


def test_partial_config_cannot_grant_unchecked_document_commands(tmp_path):
    policy = CommandPolicy(
        allowed_executables=("pandoc", "pdftoppm"),
        work_dir=str(tmp_path), file_roots=(str(tmp_path),),
    )
    assert policy.evaluate_shell("pandoc -t markdown in.docx").allowed
    assert not policy.evaluate_shell("pandoc --filter other in.md").allowed
    assert not policy.evaluate_argv(["pdftoppm", "-jpeg", "in.pdf", "../preview"]).allowed


def test_shell_keeps_checks_on_every_segment_and_expansion(policy):
    assert policy.evaluate_shell("pandoc --version && rm -f out.pdf").reason_code == "custom_blacklist"
    for command in (
        'grep -rn "$HOME" .', 'grep -rn "$x$" .', "grep -rn foo* .",
        'pdftoppm -jpeg "$HOME/in.pdf" preview', 'pandoc *.md -o out.docx',
    ):
        assert policy.evaluate_shell(command).reason_code == "dynamic_command_path"


@pytest.mark.skipif(not shutil.which("pdftoppm"), reason="requires Poppler")
def test_render_real_pdf_through_exec_command(tmp_path):
    fitz = pytest.importorskip("fitz")
    with fitz.open() as doc:
        doc.new_page().insert_text((40, 40), "Preview")
        doc.save(tmp_path / "out.pdf")
    cap = _session(tmp_path)
    result = sys_ops.exec_command(
        "pdftoppm -jpeg -r 80 out.pdf page", session_id=cap.session_id, capability=cap,
    )
    assert (tmp_path / "page-1.jpg").is_file(), result
    assert (tmp_path / "page-1.jpg").read_bytes().startswith(b"\xff\xd8")
