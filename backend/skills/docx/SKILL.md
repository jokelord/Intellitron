---
name: docx
description: "Use when creating, reading, editing or converting Word documents (.docx) or templates (.dotx), including Markdown reports with Mermaid diagrams, images, tables, comments, tracked changes and page previews. 适用于 Word 文档、含 Mermaid 流程图、时序图或甘特图的报告、批注和修订。"
license: Complete terms in LICENSE.txt
---

# DOCX creation, editing, and analysis

**Create new Word documents with docx-js** (npm package `docx`), including reports based on Markdown. Write a `build.cjs` script with `write_file`, then run `node build.cjs`. Keep text, tables, headings and equations editable. Render Mermaid diagrams as images before assembling the document.

Use a fresh build directory under an allowed root. Run each command separately. A `cd` lasts one call, so repeat `cd /absolute/build/directory &&` as needed. Keep the original inputs and choose new names for retries.

Check `node -e "require('docx')"` in the script directory. Prefer a directory under the existing Node installation's project or home tree. A script in `/tmp` may miss a home-directory `node_modules` even when the package is installed. Install locally only if needed. A failure to import `docx/package.json` can mean package metadata is private.

| Task | Approach |
|---|---|
| **Create** a new document | Build with docx-js, save, render and inspect the pages |
| **Mermaid** in Markdown or standalone | Render locally first, then embed each PNG where its diagram belongs |
| **Edit** an existing document | unpack → edit `word/document.xml` → package a fresh DOCX (docx-js cannot open existing files) |
| **Read** content | Use `read_file` or, if installed, `pandoc -t markdown file.docx` |

## Mermaid diagrams in Word

Word needs embedded images. Keep the editable sources alongside the document. Use the local renderer with **one** input form. It uses the project's frontend Mermaid bundle and Playwright Chromium in `.sglang`. It needs neither `mmdc` nor a remote rendering service.

- **Markdown** — put each diagram in a top-level fenced block labelled `mermaid`. Keep prose, headings and other code outside those blocks. Run the following command.

```bash
python $skill/scripts/render_mermaid.py report.md figures
```

- **Standalone** — save plain Mermaid in `flow.mmd` without Markdown fences. Run `python $skill/scripts/render_mermaid.py flow.mmd figures`. For example, the entire file can be:

```mermaid
flowchart LR
    A["采集流量 (m³/h)"] --> B{"数据完整？"}
    B -->|是| C["生成报告"]
    B -->|否| D["标记缺失时段"]
```

Wait for success before building Word. A syntax error identifies the file, line and diagram. Fix that source and retry. A successful run creates a new `figures/` directory with ordered PNGs and `manifest.json`. The manifest gives the source line and Word display dimensions. The PNGs have 3× as many pixels per side for printing. The default 600 × 780 px bounding box fits an A4 page with 1-inch margins and room for a caption. Adjust `--width`, `--height` and `--scale` for the actual layout.

**With docx-js** — use this minimal figure document as a starting point. In a report, insert each paragraph at its corresponding source line, preserve surrounding content and supply descriptive alt text. Save the script in the build directory and run `node build.cjs`.

```js
const fs = require("node:fs");
const { AlignmentType, Document, ImageRun, Packer, Paragraph } = require("docx");
const figures = JSON.parse(fs.readFileSync("figures/manifest.json", "utf8"));
function diagram({file, width, height}, title) {
    return new Paragraph({
        alignment: AlignmentType.CENTER,
        children: [new ImageRun({
            type: "png", data: fs.readFileSync("figures/" + file),
            transformation: {width, height},
            altText: {name: file, title, description: title}
        })]
    });
}
const children = figures.map((figure, i) => diagram(figure, "Diagram " + (i + 1)));
const doc = new Document({sections: [{children}]});
Packer.toBuffer(doc).then(data => fs.writeFileSync("report.docx", data, {flag: "wx"}));
```

### Mermaid layout and troubleshooting

- Use short ASCII node IDs and quoted labels for punctuation, Chinese text and units. Use `End` instead of the reserved lowercase `end` as a flowchart ID. Keep each edge on its own line. Prefer real Unicode symbols to LaTeX escapes in labels.
- For portrait A4, start with at most three or four short nodes across. Change wide flows from `LR` to `TD`, shorten labels or split phases. For a tall diagram, leave space for its caption with `--height 640`. Use both dimensions from the manifest unchanged. Increasing `--scale` sharpens printing but cannot make cramped labels larger.
- For a short A4 report with a flowchart above a sequence diagram, try `--width 580 --height 470`. In the tested three-participant example, a 335 px height cap made message labels small. The 470 px cap kept both diagrams and their captions on one page. Check the actual page after changing the prose.
- Embed the PNG bytes in the DOCX. Keep the figure paragraph with the following caption using `keepNext: true` and put spacing on paragraphs. Review the PDF for tiny labels, missing Chinese glyphs, clipped arrows and split captions. Keep source code out of the body unless requested.
- If Chromium cannot launch, check the project's Playwright browser installation. If the bundle is missing, check frontend dependencies. Keep private sources local. When rendering is unavailable, disclose which figures are missing.
- **Optional conversion only** — if the user specifically wants a Pandoc conversion, check `which pandoc && pandoc --version`. For Markdown input run `pandoc figures/rendered.md -o report.docx` from the original Markdown directory. The renderer replaces diagram blocks with image references. Normal document creation uses the docx-js workflow above.

## Fitting a page limit

When a document runs over the page limit the user asked for, cut words. Don't shrink the type, narrow the margins or tighten the spacing to fit — that makes the page harder to read. Keep body text at 11–12 pt and margins at 0.75–1 in, or at the size and margins the user's own file already uses. Cut filler and repetition before facts, and cut no more than the limit needs. Safety warnings, doses, limits, fees and contract terms are an exception: keep their full meaning, with every condition attached, because readers act on them and a dropped condition can cause harm or cost money. If a document can't fit without dropping or weakening one of these items, make the margins, spacing or type slightly smaller (body text no smaller than 10 pt) or let the document run over, and tell the user which change you made and why. Then compare your version with the original and list every fact, name, number or point you removed; don't say everything was kept unless it was. If the user asks for or allows smaller type, narrower margins or tighter spacing, or says not to cut any text, do what they said.

## Creating with docx-js — gotchas

- **Page size defaults to A4.** For US Letter set `page: { size: { width: 12240, height: 15840 } }` (DXA; 1440 = 1″).
- **Landscape:** pass portrait dimensions and `orientation: PageOrientation.LANDSCAPE` — docx-js swaps width/height internally.
- **Tables need dual widths:** set `columnWidths` on the table AND `width` on every cell, both in `WidthType.DXA` (PERCENTAGE breaks in Google Docs). Column widths must sum to the table width.
- **Table shading:** use `ShadingType.CLEAR`, never `SOLID` (renders black).
- **Lists:** never insert `•` literally; use a `numbering` config with `LevelFormat.BULLET`.
- **`ImageRun` requires `type:`** (`"png"`, `"jpg"`, …).
- **`PageBreak` must be inside a `Paragraph`.**
- **Never use `\n`** — use separate `Paragraph` elements.
- **Headings:** style every level you use (`title`, `heading1`, `heading2`…) in `styles.default`: `heading1: { run: { font: "Arial", size: 32, bold: true }, paragraph: { spacing: { before: 240, after: 120 }, keepNext: true } }`. Every level needs its own font (even with a document default), `before` and `after` (even if 0) and `keepNext`: the built-in styles set none of them.
- **TOC:** headings must use built-in `HeadingLevel.*`; custom heading styles need `outlineLevel` set or they won't appear.
- **Don't use a table as a horizontal rule** — use a paragraph bottom border instead.
- **Dot-leader / right-aligned-on-same-line:** use `PositionalTab` (`alignment: PositionalTabAlignment.RIGHT`, `leader: PositionalTabLeader.DOT`) inside a `TextRun`, not literal `.` or space padding.

## Verify the output

Use the actual document name throughout. Check `zipinfo -1 report.docx` for media entries. If folder entries ending in `/` cause compatibility issues, use the fresh packaging procedure below. Check `which soffice pdftoppm` and `python -c "import defusedxml"` before rendering. Use a fresh output name for retries.

```bash
python $skill/scripts/office/soffice.py --headless --convert-to pdf report.docx
pdftoppm -jpeg -r 100 report.pdf page
ls ./page-*.jpg
```

Inspect the rendered images when vision is available. `pdftoppm` zero-pads page numbers to the width of the page count (`page-01.jpg`…`page-12.jpg`). If visual review is unavailable, check the DOCX package and state the limitation. For equations, inspect the `m:t` runs in `word/document.xml` because PDF text extraction may miss them.

## Editing existing documents

Convert legacy `.doc` files first with `python $skill/scripts/office/soffice.py --headless --convert-to docx file.doc`. Extract a DOCX into a new directory with Python's zipfile module to avoid restoring symlinks. Merge runs only when editing text.

```bash
python3 -m zipfile -e doc.docx unpacked
python $skill/scripts/merge_runs.py unpacked/
```

Edit `unpacked/word/document.xml` in place without pretty-printing. Package only files, omitting ZIP directory entries. Choose an unused filename and validate the new archive.

```bash
python3 - <<'PY'
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile
root = Path("unpacked")
with ZipFile("out.docx", "x", compression=ZIP_DEFLATED) as archive:
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink():
            archive.write(path, path.relative_to(root))
PY
```

```bash
python $skill/scripts/office/validate.py out.docx --original doc.docx
```

Word splits text across many `<w:r>` runs (revision ids, spell-check markers), so a phrase you can see in the document often doesn't exist as a contiguous string in the XML. `merge_runs.py` merges adjacent identically-formatted runs in `word/document.xml` without changing content or rendering; it also accepts a `.docx` directly (`python $skill/scripts/merge_runs.py doc.docx -o merged.docx`).

**Tracked changes:** when redlining, validate with `--author "<the name you redlined under>"` (needs `--original`) — it reports any text you changed without a `<w:ins>`/`<w:del>` around it, which is easy to do by accident and invisible in the accepted view. Wrap runs in `<w:ins>`/`<w:del>` with `w:id`, `w:author`, `w:date` attributes. Inside `<w:del>`, the text element is `<w:delText>`, not `<w:t>`. A deleted paragraph mark (`<w:pPr><w:rPr><w:del w:id=".." w:author=".." w:date=".."/></w:rPr></w:pPr>`) means "merge this paragraph into the next" — so deleting a paragraph outright is that plus a `<w:del>` around every run. The `<w:del/>` must come before the rPr's other children; their order is schema-enforced.

To produce a clean copy with all tracked changes accepted: `python $skill/scripts/accept_changes.py in.docx out.docx`.

Accepting a deleted paragraph mark should join that paragraph to the one below it, so a paragraph whose runs are *all* deleted vanishes. Word does this; `accept_changes.py` and `pandoc --track-changes=accept` don't always. Both fail the same way — they strip the deleted text but leave the emptied paragraph behind, which reads as a stray empty bullet when it was auto-numbered:

- `pandoc --track-changes=accept` never joins the paragraphs.
- `accept_changes.py` (LibreOffice) joins them correctly, except when the deleted paragraph is followed by an empty spacer paragraph.

An empty bullet in either view is an artifact of that view, not a defect in the document. Check paragraph deletions in the XML.

## Comments

Comments require six cross-linked files. Use the helper — directory mode when you'll also be editing `document.xml` (saves an unzip/rezip cycle), `.docx`-direct mode otherwise:

```bash
# Against an already-unpacked directory (preferred when also placing markers)
python $skill/scripts/comment.py unpacked/ "Fees & expenses cap is too low"
python $skill/scripts/comment.py unpacked/ "Agreed" --parent 0

# Against a .docx directly
python $skill/scripts/comment.py contract.docx "This cap is too low" -o annotated.docx
```

The script writes `comments.xml`, `commentsExtended.xml`, `commentsIds.xml`, `commentsExtensible.xml`, the relationships, and the content-type overrides. Comment IDs are auto-assigned. It then prints the `<w:commentRangeStart>`/`<w:commentRangeEnd>`/`<w:commentReference>` snippet to add to `word/document.xml` so the comment anchors to specific text — until you place those markers, the comment exists but is not visible.

## Dependencies

Creation uses Node.js and `docx`. Mermaid rendering uses the repository's Mermaid bundle and Playwright Chromium, plus `markdown-it-py` for Markdown. Preview uses LibreOffice and Poppler. The XML helpers need `defusedxml`, and schema validation also needs `lxml`. Check `python -c "import defusedxml, lxml"` before validation. Install missing Python packages only into the Agent environment with `uv pip`.
