import importlib
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile

import pytest


SCRIPTS = Path(__file__).resolve().parents[1] / "backend/skills/ms-word/scripts"


@pytest.fixture
def tracked(tmp_path):
    source = tmp_path / "source.docx"
    with ZipFile(source, "x") as doc:
        doc.writestr("word/document.xml", (
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:body><w:p><w:ins><w:r><w:t>新</w:t></w:r></w:ins></w:p></w:body></w:document>'
        ))
    return source


@pytest.mark.parametrize("timeout", [True, False])
def test_accept_changes_never_claims_success_for_unchanged_copy(monkeypatch, tracked, timeout):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    helper = importlib.import_module("accept_changes")

    def simulate_office(command, **kwargs):
        if timeout:
            raise subprocess.TimeoutExpired(command, 30)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(helper, "_setup_libreoffice_macro", lambda *args: True)
    monkeypatch.setattr(subprocess, "run", simulate_office)
    dest = tracked.with_name("clean.docx")
    _, message = helper.accept_changes(str(tracked), str(dest))
    assert message.startswith("Error")
    assert not dest.exists()
    assert tracked.is_file()


def test_validator_does_not_recommend_blocked_archive_deletion(tracked):
    with ZipFile(tracked, "a") as archive:
        archive.mkdir("word/")
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "office/validate.py"), str(tracked)],
        capture_output=True, text=True,
    )
    assert "folder entry" in result.stdout
    assert "zip -d" not in result.stdout
