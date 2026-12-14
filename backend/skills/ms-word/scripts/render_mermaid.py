"""Render local Mermaid sources for Word using the project's browser and JS bundle."""

import argparse
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import sys
from urllib.parse import quote


ROOT = Path(__file__).resolve().parents[4]
MERMAID = ROOT / "frontend/node_modules/mermaid/dist/mermaid.min.js"


@dataclass(frozen=True)
class Diagram:
    source: str
    line: int
    end: int


def diagrams(text, *, markdown):
    if not markdown:
        if not text.strip():
            raise ValueError("empty Mermaid source")
        return [Diagram(text, 1, len(text.splitlines()))]

    from markdown_it import MarkdownIt

    lines = text.split("\n")
    result = []
    for token in MarkdownIt("commonmark").parse(text):
        if token.type != "fence" or token.info.strip().lower() != "mermaid":
            continue
        start, end = token.map
        if token.level:
            raise ValueError(f"line {start + 1}: move the Mermaid fence outside lists and quotes")
        if end <= start + 1 or not re.fullmatch(
            rf" {{0,3}}{re.escape(token.markup[0])}{{{len(token.markup)},}}[ \t]*", lines[end - 1]
        ):
            raise ValueError(f"line {start + 1}: unclosed Mermaid fence")
        if not token.content.strip():
            raise ValueError(f"line {start + 1}: empty Mermaid fence")
        result.append(Diagram(token.content, start + 1, end))
    if not result:
        raise ValueError("no Mermaid fences found in Markdown")
    return result


def replace_blocks(text, blocks, paths):
    lines = text.split("\n")
    result = []
    cursor = 0
    for number, (block, path) in enumerate(zip(blocks, paths, strict=True), 1):
        result.extend(lines[cursor:block.line - 1])
        result.append(f"![Diagram {number}](<{quote(path)}>)")
        cursor = block.end
    return "\n".join(result + lines[cursor:])


def fit(width, height, max_width, max_height):
    if not all(math.isfinite(x) and x > 0 for x in (width, height)):
        raise ValueError("Mermaid returned an invalid SVG viewBox")
    factor = min(max_width / width, max_height / height, 1.5)
    return max(1, round(width * factor)), max(1, round(height * factor))


_RENDER = """async source => {
    mermaid.initialize({
        startOnLoad: false, securityLevel: "strict", suppressErrorRendering: true,
        theme: "neutral", fontFamily: '"Noto Sans CJK SC", "Microsoft YaHei", sans-serif',
        flowchart: { htmlLabels: false, wrappingWidth: 160 }
    });
    const { svg } = await mermaid.render("wordFigure", source);
    const box = document.getElementById("figure");
    box.innerHTML = svg;
    await document.fonts.ready;
    const diagram = box.querySelector("svg");
    const { width, height } = diagram.viewBox.baseVal;
    diagram.style.cssText = "display:block;width:100%;height:100%;max-width:none";
    diagram.setAttribute("preserveAspectRatio", "xMidYMid meet");
    return [width, height];
}"""


def render(args, blocks):
    from playwright.sync_api import sync_playwright

    if not MERMAID.is_file():
        raise ValueError("missing local Mermaid bundle, install the project's frontend dependencies")
    with sync_playwright() as runtime:
        try:
            browser = runtime.chromium.launch(headless=True)
        except Exception as error:
            raise ValueError(
                "cannot start local Playwright Chromium. Check the project's browser installation "
                f"and launch permissions. {str(error).splitlines()[0]}"
            ) from error
        context = browser.new_context(offline=True, service_workers="block", device_scale_factor=args.scale)
        context.route("**/*", lambda route: route.abort())
        for number, block in enumerate(blocks, 1):
            # Isolate Mermaid state, styles and IDs between diagrams.
            page = context.new_page()
            try:
                page.set_content(
                    '<style>body{margin:0;background:white}#figure{width:100vw;height:100vh}</style>'
                    '<div id="figure"></div>'
                )
                page.add_script_tag(path=MERMAID)
                size = page.evaluate(_RENDER, block.source)
                width, height = fit(*size, args.width, args.height)
                page.set_viewport_size({"width": width, "height": height})
                data = page.screenshot(animations="disabled", timeout=15000)
                yield {"file": f"diagram-{number:02}.png", "width": width,
                       "height": height, "line": block.line}, data
            except Exception as error:
                raise ValueError(f"{args.source}:{block.line}: diagram {number}: {str(error)[:800]}") from error
            finally:
                page.close()
        browser.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="UTF-8 .mmd, .mermaid or .md file")
    parser.add_argument("output", type=Path, help="new directory for PNGs, manifest and processed Markdown")
    parser.add_argument("--width", type=int, default=600, help="maximum Word display width in px")
    parser.add_argument("--height", type=int, default=780, help="maximum Word display height in px")
    parser.add_argument("--scale", type=int, default=3, choices=(1, 2, 3, 4), help="PNG pixel density multiplier")
    args = parser.parse_args()
    if not 1 <= args.width <= 1200 or not 1 <= args.height <= 1600:
        parser.error("expected width 1..1200 and height 1..1600")
    suffix = args.source.suffix.lower()
    if suffix not in {".md", ".markdown", ".mmd", ".mermaid"}:
        parser.error("expected .md, .markdown, .mmd or .mermaid")
    if args.output.exists() or args.output.is_symlink():
        parser.error(f"{args.output} already exists, choose a fresh output directory")
    markdown = suffix in {".md", ".markdown"}
    text = args.source.read_text(encoding="utf-8-sig")
    blocks = diagrams(text, markdown=markdown)
    # Syntax errors in later diagrams must not leave a partial batch for embedding.
    images = list(render(args, blocks))
    args.output.mkdir(mode=0o700)
    manifest = []
    paths = []
    for entry, data in images:
        path = args.output / entry["file"]
        path.write_bytes(data)
        paths.append(os.path.relpath(path, args.source.parent))
        manifest.append(entry)
        print(f"{path}  {entry['width']} x {entry['height']} px in Word (PNG {args.scale}x)")
    if markdown:
        (args.output / "rendered.md").write_text(replace_blocks(text, blocks, paths), encoding="utf-8")
    (args.output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    # Only this fixed renderer uses the project's Playwright installation.
    # Keep the Agent's environment and ordinary Python commands untouched.
    python = ROOT / ".sglang/bin/python"
    try:
        if Path(sys.prefix).resolve() != python.parent.parent.resolve():
            if not python.is_file() or Path(sys.executable) == python:
                raise ValueError("missing or invalid project .sglang environment for Playwright")
            os.execv(python, [str(python), "-I", str(Path(__file__).resolve()), *sys.argv[1:]])
        main()
    except Exception as exc:
        sys.exit(f"Mermaid rendering failed: {str(exc)[:1200]}")
