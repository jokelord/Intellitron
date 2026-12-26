"""Accept all tracked changes in a DOCX file using LibreOffice.

Requires LibreOffice (soffice) to be installed.
"""

import argparse
import os
import tempfile
import zipfile

from defusedxml import ElementTree
import shutil
import subprocess
from pathlib import Path

from office.soffice import get_soffice_env

ACCEPT_CHANGES_MACRO = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE script:module PUBLIC "-//OpenOffice.org//DTD OfficeDocument 1.0//EN" "module.dtd">
<script:module xmlns:script="http://openoffice.org/2000/script" script:name="Module1" script:language="StarBasic">
    Sub AcceptAllTrackedChanges()
        Dim document As Object
        Dim dispatcher As Object

        document = ThisComponent.CurrentController.Frame
        dispatcher = createUnoService("com.sun.star.frame.DispatchHelper")

        dispatcher.executeDispatch(document, ".uno:AcceptAllTrackedChanges", "", 0, Array())
        ThisComponent.store()
        ThisComponent.close(True)
    End Sub
</script:module>"""


def accept_changes(
    input_file: str,
    output_file: str,
) -> tuple[None, str]:
    input_path = Path(input_file)
    output_path = Path(output_file)

    if not input_path.exists():
        return None, f"Error: Input file not found: {input_file}"

    if not input_path.suffix.lower() == ".docx":
        return None, f"Error: Input file is not a DOCX file: {input_file}"

    if output_path.exists() or output_path.is_symlink():
        return None, f"Error: choose a new output path: {output_file}"

    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=output_path.parent) as tmp:
            work = Path(tmp).resolve()
            profile = work / "profile"
            candidate = work / "review.docx"
            shutil.copyfile(input_path, candidate)
            _setup_libreoffice_macro(profile)
            result = subprocess.run(
                [
                    "soffice", "--headless", f"-env:UserInstallation={profile.as_uri()}",
                    "--norestore", str(candidate),
                    "vnd.sun.star.script:Standard.Module1.AcceptAllTrackedChanges?language=Basic&location=application",
                ],
                capture_output=True, text=True, timeout=30, env=get_soffice_env(),
            )
            if result.returncode:
                return None, f"Error: LibreOffice failed: {result.stderr}"
            _verify_clean(candidate)
            # Publish only a validated file, without replacing an existing destination.
            os.link(candidate, output_path)
    except subprocess.TimeoutExpired:
        return None, "Error: LibreOffice timed out while accepting tracked changes"
    except (OSError, KeyError, ValueError, ElementTree.ParseError, zipfile.BadZipFile) as exc:
        return None, f"Error: {exc}"
    return None, f"Successfully accepted all tracked changes: {input_file} -> {output_file}"


def _verify_clean(candidate: Path) -> None:
    namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    revisions = {namespace + tag for tag in (
        "ins", "del", "moveFrom", "moveTo", "rPrChange", "pPrChange",
        "tblPrChange", "trPrChange", "tcPrChange", "sectPrChange",
    )}
    with zipfile.ZipFile(candidate) as archive:
        archive.getinfo("word/document.xml")
        for part in archive.namelist():
            if part.startswith("word/") and part.endswith(".xml"):
                root = ElementTree.fromstring(archive.read(part))
                if any(node.tag in revisions for node in root.iter()):
                    raise ValueError(f"tracked changes remain in {part}")


def _setup_libreoffice_macro(profile: Path) -> None:
    result = subprocess.run(
        ["soffice", "--headless", f"-env:UserInstallation={profile.as_uri()}",
         "--terminate_after_init"],
        capture_output=True, text=True, timeout=10, env=get_soffice_env(),
    )
    if result.returncode:
        raise ValueError(f"LibreOffice profile initialization failed: {result.stderr}")
    macro_dir = profile / "user/basic/Standard"
    macro_dir.mkdir(parents=True, exist_ok=True)
    (macro_dir / "Module1.xba").write_text(ACCEPT_CHANGES_MACRO, encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Accept all tracked changes in a DOCX file"
    )
    parser.add_argument("input_file", help="Input DOCX file with tracked changes")
    parser.add_argument(
        "output_file", help="Output DOCX file (clean, no tracked changes)"
    )
    args = parser.parse_args()

    _, message = accept_changes(args.input_file, args.output_file)
    print(message)

    if message.startswith("Error:"):
        raise SystemExit(1)
