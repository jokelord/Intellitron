"""Tests for backend.tools.file_ops.

Focus: read_file must robustly handle files in arbitrary text encodings
(UTF-8, UTF-8 BOM, UTF-16, GBK/GB18030, Big5, Shift_JIS, EUC-KR, Latin-1, ...).
The local LLM should not need to know the encoding; the tool must auto-detect
or accept an explicit override.
"""

from __future__ import annotations

import pytest

from backend.tools import file_ops


# ----------------------------- helpers --------------------------------------


def _write_bytes(path, raw: bytes) -> None:
    path.write_bytes(raw)


# A short Chinese paragraph that round-trips cleanly through several encodings.
SAMPLE_CN = "第一行：你好，世界。\n第二行：中文测试 abc 123。\n第三行：再见。\n"


# ----------------------------- backwards-compat -----------------------------


def test_read_file_utf8_still_works(tmp_path):
    """The original UTF-8 path must keep working unchanged (only header changes)."""
    p = tmp_path / "utf8.txt"
    p.write_text("hello\nworld\n", encoding="utf-8")

    out = file_ops.read_file(str(p), start_line=1, end_line=2)

    assert "hello" in out
    assert "world" in out
    assert "1 |" in out
    assert "2 |" in out
    # New behavior: encoding surfaced in header.
    assert "utf-8" in out


def test_read_file_default_range_uses_full_file(tmp_path):
    p = tmp_path / "all.txt"
    p.write_text("a\nb\nc\n", encoding="utf-8")
    out = file_ops.read_file(str(p))
    assert "a" in out and "b" in out and "c" in out


def test_read_file_start_line_offset_is_one_based(tmp_path):
    p = tmp_path / "lines.txt"
    p.write_text("L1\nL2\nL3\nL4\n", encoding="utf-8")
    out = file_ops.read_file(str(p), start_line=2, end_line=3)
    assert "L2" in out
    assert "L3" in out
    assert "L1" not in out.split("\n", 1)[1]  # not in body (header ok)
    assert "L4" not in out


def test_read_file_empty_file(tmp_path):
    p = tmp_path / "empty.txt"
    p.write_bytes(b"")
    out = file_ops.read_file(str(p))
    # Should not crash. Just return a header noting 0 lines.
    assert "0" in out  # total lines = 0
    assert "utf-8" in out  # default encoding for empty content


# ----------------------------- BOM & UTF variants --------------------------


def test_read_file_utf8_bom_is_decoded(tmp_path):
    p = tmp_path / "bom.txt"
    _write_bytes(p, b"\xef\xbb\xbf" + "第一行\n第二行\n".encode("utf-8"))

    out = file_ops.read_file(str(p))

    # BOM character must NOT be visible to LLM (no leading U+FEFF / ZWNBSP).
    assert "第一行" in out
    assert "第二行" in out
    # The tool must have used the utf-8-sig decoder.
    assert "utf-8-sig" in out


def test_read_file_utf16_le_with_bom(tmp_path):
    p = tmp_path / "u16le.txt"
    text = "中文 hello\n第二行\n"
    _write_bytes(p, b"\xff\xfe" + text.encode("utf-16-le"))

    out = file_ops.read_file(str(p))

    assert "中文" in out
    assert "第二行" in out
    assert "utf-16" in out  # utf-16-le


def test_read_file_utf16_be_with_bom(tmp_path):
    p = tmp_path / "u16be.txt"
    text = "中文 hello\n第二行\n"
    _write_bytes(p, b"\xfe\xff" + text.encode("utf-16-be"))

    out = file_ops.read_file(str(p))

    assert "中文" in out
    assert "第二行" in out
    assert "utf-16" in out  # utf-16-be


def test_read_file_utf16_bom_is_stripped_from_text(tmp_path):
    """Python's utf-16-le / utf-16-be codecs do NOT strip the BOM.

    The tool must strip it manually so the LLM never sees a stray
    U+FEFF at the start of a line (it would look like an empty
    line and waste tokens).
    """
    for label, marker, enc in [
        ("u16le", b"\xff\xfe", "utf-16-le"),
        ("u16be", b"\xfe\xff", "utf-16-be"),
    ]:
        p = tmp_path / f"{label}.txt"
        _write_bytes(p, marker + "第一行：你好\n第二行：世界\n".encode(enc))

        out = file_ops.read_file(str(p))

        # The decoded text must not contain the BOM character anywhere.
        assert "\ufeff" not in out, f"{label}: BOM leaked into output: {out!r}"
        # Sanity: real content is still there.
        assert "你好" in out
        assert "世界" in out


# ----------------------------- legacy CJK encodings -------------------------


def test_read_file_gbk_auto_detected(tmp_path):
    p = tmp_path / "gbk.txt"
    _write_bytes(p, SAMPLE_CN.encode("gbk"))

    out = file_ops.read_file(str(p))

    # LLM-visible text must be the natural-language Chinese, not mojibake.
    assert "你好，世界" in out
    assert "中文测试" in out
    assert "再见" in out
    # Encoding must be reported in the header (gb18030 is a superset of GBK
    # and the standard fallback for Chinese).
    assert "gb" in out.lower()


def test_read_file_gb18030_auto_detected(tmp_path):
    p = tmp_path / "gb18030.txt"
    # GB18030 includes characters that pure GBK cannot represent, e.g. some
    # minority scripts. Use a payload that decodes the same in both to keep
    # the test simple and stable.
    text = "简体中文测试 ABC 123\n"
    _write_bytes(p, text.encode("gb18030"))

    out = file_ops.read_file(str(p))

    # The real invariant: the LLM gets back the original natural-language
    # text. The exact encoding name in the header may be "gb18030" (curated
    # fallback path) or some other name from charset_normalizer that
    # happened to decode strictly. Both are acceptable as long as the text
    # round-trips.
    assert "简体中文测试" in out


def test_read_file_big5_auto_detected(tmp_path):
    p = tmp_path / "big5.txt"
    # Big5 is Traditional Chinese only — every character must exist in
    # Big5's repertoire or encoding will fail. Use only Traditional glyphs.
    text = "繁體中文測試 hello\n第二行資料\n"
    _write_bytes(p, text.encode("big5"))

    out = file_ops.read_file(str(p))

    # Text round-trip is the real invariant; encoding name is reported.
    assert "繁體中文測試" in out
    assert "第二行資料" in out
    assert "big5" in out.lower()


def test_read_file_shift_jis_auto_detected(tmp_path):
    p = tmp_path / "sjis.txt"
    text = "日本語のテストです\n二行目です\n"
    _write_bytes(p, text.encode("shift_jis"))

    out = file_ops.read_file(str(p))

    # Real invariant: text round-trips. The encoding name may be reported
    # as ``shift_jis`` (curated fallback), or ``cp932`` (charset_normalizer's
    # preferred Windows alias for Shift_JIS-family), or any other alias
    # that decodes these bytes strictly. We just check the decoded text.
    assert "日本語のテスト" in out
    assert "二行目" in out


# ----------------------------- explicit override ----------------------------


def test_read_file_explicit_encoding_override(tmp_path):
    p = tmp_path / "override.txt"
    _write_bytes(p, SAMPLE_CN.encode("gbk"))

    out = file_ops.read_file(str(p), encoding="gbk")

    assert "你好，世界" in out
    assert "中文测试" in out
    # Override wins over auto-detection.
    assert "gbk" in out


def test_read_file_explicit_override_invalid_name_does_not_crash(tmp_path):
    """Unknown encoding names must fall back to detection, not raise."""
    p = tmp_path / "override_bad.txt"
    p.write_text("hello world\n", encoding="utf-8")

    # Should not raise LookupError; should still return readable text.
    out = file_ops.read_file(str(p), encoding="not-a-real-encoding-xyz")
    assert "hello world" in out


def test_read_file_explicit_override_wrong_encoding_falls_back(tmp_path):
    """If the requested encoding cannot strictly decode the bytes, fall back to detection.

    Note: we use ``ascii`` here (not ``latin-1``) because Latin-1 is a
    1-to-1 byte mapping that silently decodes any byte sequence — it
    would never trigger the fallback path. ASCII on the other hand is
    strict: it raises ``UnicodeDecodeError`` on any byte > 0x7F, which
    is exactly what the fallback path is designed to handle.
    """
    p = tmp_path / "override_wrong.txt"
    _write_bytes(p, SAMPLE_CN.encode("gbk"))

    out = file_ops.read_file(str(p), encoding="ascii")

    # Auto-detect should kick in and still produce the correct Chinese.
    assert "你好，世界" in out


# ----------------------------- line range with non-utf8 --------------------


def test_read_file_line_range_works_with_gbk(tmp_path):
    p = tmp_path / "gbk_lines.txt"
    lines = [f"第{i}行：内容{i}\n" for i in range(1, 11)]
    raw = "".join(lines).encode("gbk")
    _write_bytes(p, raw)

    out = file_ops.read_file(str(p), start_line=3, end_line=5)

    assert "第3行" in out
    assert "第4行" in out
    assert "第5行" in out
    assert "第1行" not in out
    assert "第10行" not in out
    assert "10" in out  # total line count in header


# ----------------------------- error surface --------------------------------


def test_read_file_missing_file_returns_error_string(tmp_path):
    """A missing file should produce a readable error string, not a crash."""
    missing = tmp_path / "does_not_exist.txt"
    out = file_ops.read_file(str(missing))
    # Don't assert exact wording (locale/platform differences), but the
    # tool must return a non-empty string the LLM can act on.
    assert isinstance(out, str)
    assert out  # non-empty
    assert "does_not_exist" in out or "not found" in out.lower() or "errno" in out.lower()


# ----------------------------- edit_file regressions ------------------------


def _make_edit_policy_and_cap(root):
    import sys
    from backend.security.capabilities import OperationCapability
    from backend.security.path_policy import PathPolicy

    policy = PathPolicy(file_operation_roots=[root], max_file_bytes=1024 * 1024)
    root_str = str(policy.file_operation_roots[0])
    session_base = str(policy.session_base_dir)
    capability = OperationCapability(
        session_id="edit-regression-session",
        read_roots=(root_str,),
        search_roots=(root_str,),
        file_operation_roots=tuple(str(item) for item in policy.file_operation_roots),
        image_input_roots=(),
        session_temp_base_dir=session_base,
        command_mode="argv",
        allowed_executables=("python",),
        max_exec_timeout_seconds=60,
        max_output_bytes=4096,
        max_file_bytes=policy.max_file_bytes,
        allow_overwrite_existing=True,
        allow_browser=False,
        exec_timeout=1,
        termination_grace_seconds=0,
        work_dir=root_str,
        python_executable=sys.executable,
        nvm_dir=session_base,
        environment_allowlist=(),
    )
    return policy, capability


def test_edit_file_concurrent_appends_have_zero_lost_updates(tmp_path):
    """20 rounds of concurrent appends to the same file must never drop edits."""
    import threading

    root = tmp_path / "concurrent"
    root.mkdir()
    target = root / "shared.log"
    target.write_text("", encoding="utf-8")
    policy, capability = _make_edit_policy_and_cap(root)

    workers_per_round = 4
    rounds = 20
    expected_lines = []

    for round_idx in range(rounds):
        barrier = threading.Barrier(workers_per_round)
        errors = []

        def worker(worker_idx: int, r: int = round_idx):
            line = f"r{r:02d}-w{worker_idx}\n"
            try:
                barrier.wait(timeout=5)
                with file_ops.use_file_operation_policy(policy, capability=capability):
                    res = file_ops.edit_file(str(target), "", line)
                if "文件已追加" not in res:
                    errors.append(res)
            except BaseException as exc:
                errors.append(repr(exc))

        threads = [
            threading.Thread(target=worker, args=(w,))
            for w in range(workers_per_round)
        ]
        for w in range(workers_per_round):
            expected_lines.append(f"r{round_idx:02d}-w{w}")
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert not errors, f"round {round_idx} errors: {errors}"
        assert all(not t.is_alive() for t in threads)

    actual_lines = target.read_text(encoding="utf-8").splitlines()
    assert len(actual_lines) == rounds * workers_per_round
    assert set(actual_lines) == set(expected_lines)


def test_edit_file_preserves_crlf_line_endings(tmp_path):
    """Both replace and append modes must preserve CRLF bytes on CRLF files."""
    root = tmp_path / "crlf"
    root.mkdir()
    target = root / "windows.txt"
    target.write_bytes(b"line1\r\nline2\r\nline3\r\n")
    policy, capability = _make_edit_policy_and_cap(root)

    with file_ops.use_file_operation_policy(policy, capability=capability):
        res_replace = file_ops.edit_file(str(target), "line2", "LINE2")
    assert "文件已编辑" in res_replace
    assert target.read_bytes() == b"line1\r\nLINE2\r\nline3\r\n"

    with file_ops.use_file_operation_policy(policy, capability=capability):
        res_append = file_ops.edit_file(str(target), "", "line4\r\n")
    assert "文件已追加" in res_append
    assert target.read_bytes() == b"line1\r\nLINE2\r\nline3\r\nline4\r\n"


def test_edit_file_non_utf8_returns_readable_error_without_corrupting(tmp_path):
    root = tmp_path / "binary"
    root.mkdir()
    target = root / "raw.bin"
    raw = b"\xff\xfe\x80\x81invalid-utf8"
    target.write_bytes(raw)
    policy, capability = _make_edit_policy_and_cap(root)

    with file_ops.use_file_operation_policy(policy, capability=capability):
        res = file_ops.edit_file(str(target), "invalid", "fixed")

    assert "编辑失败" in res
    assert "UTF-8" in res
    assert target.read_bytes() == raw


def test_edit_file_append_mode_preserves_literal_escape_sequences(tmp_path):
    """Appending code/regexes containing literal \\n, \\t, \\r must stay verbatim."""
    root = tmp_path / "escapes"
    root.mkdir()
    target = root / "regex.py"
    target.write_text("import re\n", encoding="utf-8")
    policy, capability = _make_edit_policy_and_cap(root)

    payload = r'PATTERN = re.compile(r"\n\t\r")' + "\n"
    with file_ops.use_file_operation_policy(policy, capability=capability):
        res = file_ops.edit_file(str(target), "", payload)

    assert "文件已追加" in res
    assert target.read_text(encoding="utf-8") == "import re\n" + payload


def test_edit_file_and_editblock_allow_replacing_entire_content_with_empty_string(tmp_path):
    from backend.tools.editblock_utils import replace_most_similar_chunk

    assert replace_most_similar_chunk("only line\n", "only line\n", "") == ""
    assert replace_most_similar_chunk("    indented\n", "indented\n", "") == ""

    root = tmp_path / "empty_replace"
    root.mkdir()
    target = root / "clear_me.txt"
    target.write_text("delete everything\n", encoding="utf-8")
    policy, capability = _make_edit_policy_and_cap(root)

    with file_ops.use_file_operation_policy(policy, capability=capability):
        res = file_ops.edit_file(str(target), "delete everything\n", "")

    assert "文件已编辑" in res
    assert target.read_text(encoding="utf-8") == ""


def test_edit_file_pure_crlf_literal_crlf_escape_fallback_does_not_double_cr(tmp_path):
    """Pure-CRLF files edited via literal \\r\\n escape fallback must never emit \\r\\r\\n."""
    root = tmp_path / "crlf_escape"
    root.mkdir()
    target = root / "windows.txt"
    target.write_bytes(b"line1\r\nline2\r\nline3\r\n")
    policy, capability = _make_edit_policy_and_cap(root)

    with file_ops.use_file_operation_policy(policy, capability=capability):
        res = file_ops.edit_file(str(target), r"line1\r\nline2", r"line1\r\nLINE2")

    assert "文件已编辑" in res
    raw = target.read_bytes()
    assert b"\r\r\n" not in raw
    assert raw == b"line1\r\nLINE2\r\nline3\r\n"


def test_edit_file_unique_inline_substring_replaces_without_full_line(tmp_path):
    """Unique exact inline substrings inside long bullet lines should replace in place."""
    root = tmp_path / "inline_sub"
    root.mkdir()
    target = root / "doc.md"
    original = (
        "- **声学与振动测试**：具备半消声实验室建设及工艺产线从0到1引入经验。"
        "熟悉多通道信号采集、阶次跟踪与 FFT/ STFT 频谱分析，覆盖台架到量产全流程。\n"
        "- **数据工程能力**：多年 Python 开发经验。曾针对生产线实际难题，"
        "构建自动化诊断与报表分析工具链。\n"
    )
    target.write_text(original, encoding="utf-8")
    policy, capability = _make_edit_policy_and_cap(root)

    with file_ops.use_file_operation_policy(policy, capability=capability):
        res1 = file_ops.edit_file(
            str(target),
            "具备半消声实验室建设及工艺产线从0到1引入经验。",
            "具备半消声实验台架及转子动平衡产线从0到1引入经验。",
        )
        res2 = file_ops.edit_file(
            str(target),
            "FFT/ STFT",
            "FFT/STFT",
        )
        res3 = file_ops.edit_file(
            str(target),
            "多年 Python 开发经验。曾针对生产线实际难题，",
            "多年 Python 开发经验。早期曾针对生产线实际难题，",
        )

    assert "文件已编辑" in res1
    assert "文件已编辑" in res2
    assert "文件已编辑" in res3
    expected = (
        "- **声学与振动测试**：具备半消声实验台架及转子动平衡产线从0到1引入经验。"
        "熟悉多通道信号采集、阶次跟踪与 FFT/STFT 频谱分析，覆盖台架到量产全流程。\n"
        "- **数据工程能力**：多年 Python 开发经验。早期曾针对生产线实际难题，"
        "构建自动化诊断与报表分析工具链。\n"
    )
    assert target.read_text(encoding="utf-8") == expected


def test_edit_file_unique_substring_inside_3000_char_single_line(tmp_path):
    """Editing a unique fragment inside a 3000+ char single line must not require the full line."""
    root = tmp_path / "long_line"
    root.mkdir()
    target = root / "huge_line.md"
    prefix = "甲" * 1500
    suffix = "乙" * 1500
    original = f"{prefix}核心指标A_OLD_VALUE待更新，后续说明{suffix}"
    target.write_text(original, encoding="utf-8")
    policy, capability = _make_edit_policy_and_cap(root)

    with file_ops.use_file_operation_policy(policy, capability=capability):
        res = file_ops.edit_file(str(target), "核心指标A_OLD_VALUE待更新", "核心指标A_NEW_VALUE已更新")
    assert "文件已编辑" in res
    assert target.read_text(encoding="utf-8") == f"{prefix}核心指标A_NEW_VALUE已更新，后续说明{suffix}"

    # Deleting a unique inline fragment with replace_text="" must leave surrounding text intact.
    with file_ops.use_file_operation_policy(policy, capability=capability):
        res_del = file_ops.edit_file(str(target), "，后续说明", "")
    assert "文件已编辑" in res_del
    assert target.read_text(encoding="utf-8") == f"{prefix}核心指标A_NEW_VALUE已更新{suffix}"


def test_edit_file_unique_multiline_partial_span_across_long_lines(tmp_path):
    """A unique search_text spanning tail of one 3000-char line and head of the next must work."""
    root = tmp_path / "long_multiline"
    root.mkdir()
    target = root / "two_long.txt"
    line1 = "A" * 2980 + "BOUNDARY_TAIL_OLD"
    line2 = "BOUNDARY_HEAD_OLD" + "B" * 2980
    target.write_text(f"{line1}\n{line2}\n", encoding="utf-8")
    policy, capability = _make_edit_policy_and_cap(root)

    with file_ops.use_file_operation_policy(policy, capability=capability):
        res = file_ops.edit_file(
            str(target),
            "BOUNDARY_TAIL_OLD\nBOUNDARY_HEAD_OLD",
            "BOUNDARY_TAIL_NEW\nBOUNDARY_HEAD_NEW",
        )

    assert "文件已编辑" in res
    assert target.read_text(encoding="utf-8") == (
        "A" * 2980 + "BOUNDARY_TAIL_NEW\n" + "BOUNDARY_HEAD_NEW" + "B" * 2980 + "\n"
    )


def test_edit_file_ambiguous_matches_refuse_and_report_bounded_previews(tmp_path):
    """Duplicate inline, whole-line, or overlapping matches must fail without modifying the file."""
    root = tmp_path / "ambiguous"
    root.mkdir()
    policy, capability = _make_edit_policy_and_cap(root)

    # Case 1: two occurrences on the same 3000-char line -> refuse & keep output bounded
    same_long = root / "same_long.txt"
    long_content = ("x" * 1400) + "DUP_TOKEN_HERE" + ("y" * 1400) + "DUP_TOKEN_HERE" + ("z" * 400) + "\n"
    same_long.write_text(long_content, encoding="utf-8")
    with file_ops.use_file_operation_policy(policy, capability=capability):
        res1 = file_ops.edit_file(str(same_long), "DUP_TOKEN_HERE", "REPLACED")
    assert "编辑失败" in res1
    assert "2 处" in res1
    assert "第 1 行" in res1
    assert len(res1) < 1000
    assert same_long.read_text(encoding="utf-8") == long_content

    # Case 2: identical whole line appearing twice -> refuse
    dup_lines = root / "dup_lines.py"
    dup_lines_content = "alpha = 1\nbeta = 2\nalpha = 1\n"
    dup_lines.write_text(dup_lines_content, encoding="utf-8")
    with file_ops.use_file_operation_policy(policy, capability=capability):
        res2 = file_ops.edit_file(str(dup_lines), "alpha = 1", "alpha = 9")
    assert "编辑失败" in res2
    assert "2 处" in res2
    assert "第 1 行" in res2 and "第 3 行" in res2
    assert dup_lines.read_text(encoding="utf-8") == dup_lines_content

    # Case 3: overlapping substring ("aa" in "aaa") -> refuse
    overlap = root / "overlap.txt"
    overlap.write_text("prefix aaa suffix\n", encoding="utf-8")
    with file_ops.use_file_operation_policy(policy, capability=capability):
        res3 = file_ops.edit_file(str(overlap), "aa", "bb")
    assert "编辑失败" in res3
    assert "2 处" in res3
    assert overlap.read_text(encoding="utf-8") == "prefix aaa suffix\n"

    # Case 4: duplicate literal escape string must not fall through to escape-normalized replacement
    dup_esc = root / "dup_esc.py"
    dup_esc_content = 'a = "\\n"\nb = "\\n"\n'
    dup_esc.write_text(dup_esc_content, encoding="utf-8")
    with file_ops.use_file_operation_policy(policy, capability=capability):
        res4 = file_ops.edit_file(str(dup_esc), r'"\n"', r'"\r\n"')
    assert "编辑失败" in res4
    assert "2 处" in res4
    assert dup_esc.read_text(encoding="utf-8") == dup_esc_content


def test_edit_file_fuzzy_match_refuses_partial_line_that_would_truncate_prefix_or_suffix(tmp_path):
    """A high-similarity partial line with a typo must NOT overwrite the whole line and drop prefix/suffix."""
    root = tmp_path / "fuzzy_guard"
    root.mkdir()
    target = root / "guarded.md"
    original = (
        "- **重要前缀**：熟悉多通道信号采集、阶次跟踪与 Matlab/Python 数据分析，擅长 FFT/ STFT 频谱分析。\n"
    )
    target.write_text(original, encoding="utf-8")
    policy, capability = _make_edit_policy_and_cap(root)

    # Omits "- **重要前缀**：" AND has a 1-space typo ("FFT/STFT" vs "FFT/ STFT")
    with file_ops.use_file_operation_policy(policy, capability=capability):
        res = file_ops.edit_file(
            str(target),
            "熟悉多通道信号采集、阶次跟踪与 Matlab/Python 数据分析，擅长 FFT/STFT 频谱分析。",
            "熟悉多通道信号采集、阶次跟踪与 Python/Matlab 数据分析，擅长 FFT/STFT 频谱分析。",
        )

    assert "编辑失败" in res
    assert "FFT/ STFT" in res
    assert target.read_text(encoding="utf-8") == original


def test_find_similar_lines_single_line_typo_and_3000_char_long_line(tmp_path):
    """find_similar_lines must compare text (not list equality) and bound long-line previews."""
    from backend.tools.editblock_utils import find_similar_lines

    # Single-line 1-char typo previously returned "" because SequenceMatcher compared list[str].
    doc_short = "header line\nhello world this is a long test line\nfooter line\n"
    sim_short = find_similar_lines("hello world this is a long test linX", doc_short)
    assert "hello world this is a long test line" in sim_short

    # Short search with 1-char typo inside a 3000-char line must find bounded local snippet.
    long_line = (
        "前" * 1500
        + "熟悉多通道信号采集与 Matlab/Python 数据分析，擅长阶次 FFT/ STFT 分析。"
        + "后" * 1500
    )
    doc_long = f"title\n{long_line}\nend\n"
    typo_search = "熟悉多通道信号采集与 Matlab/Python 数据分析，擅长阶次 FFT/STFT 分析。"
    sim_long = find_similar_lines(typo_search, doc_long)
    assert "FFT/ STFT" in sim_long
    assert "第 2 行" in sim_long
    assert len(sim_long) < 500

    # Completely unrelated search still returns empty string.
    assert find_similar_lines("completely_unrelated_xyz_987654321", doc_long) == ""

    # End-to-end via edit_file on the 3000-char line gives helpful snippet, not "没有找到相似内容".
    root = tmp_path / "sim_e2e"
    root.mkdir()
    target = root / "long.md"
    target.write_text(doc_long, encoding="utf-8")
    policy, capability = _make_edit_policy_and_cap(root)
    with file_ops.use_file_operation_policy(policy, capability=capability):
        res = file_ops.edit_file(str(target), typo_search, "replacement")
    assert "编辑失败" in res
    assert "FFT/ STFT" in res
    assert "没有找到相似内容" not in res
    assert len(res) < 800


def test_edit_file_whole_line_unique_match_beats_unrelated_substring_in_other_line(tmp_path):
    """An exact unique whole line ('pass') must not be blocked by '# bypass check' on another line."""
    root = tmp_path / "whole_vs_sub"
    root.mkdir()
    target = root / "sample.py"
    target.write_text("pass\n# bypass check\n", encoding="utf-8")
    policy, capability = _make_edit_policy_and_cap(root)

    with file_ops.use_file_operation_policy(policy, capability=capability):
        res = file_ops.edit_file(str(target), "pass", "return True")

    assert "文件已编辑" in res
    assert target.read_text(encoding="utf-8") == "return True\n# bypass check\n"


def test_edit_file_pure_crlf_inline_substring_preserves_crlf(tmp_path):
    """Inline substring edit on a pure CRLF file must preserve CRLF everywhere."""
    root = tmp_path / "crlf_inline"
    root.mkdir()
    target = root / "win.md"
    target.write_bytes(b"- item: old_phrase tail\r\n- second line\r\n")
    policy, capability = _make_edit_policy_and_cap(root)

    with file_ops.use_file_operation_policy(policy, capability=capability):
        res = file_ops.edit_file(str(target), "old_phrase", "new_phrase")

    assert "文件已编辑" in res
    assert target.read_bytes() == b"- item: new_phrase tail\r\n- second line\r\n"


def test_edit_file_whole_line_minor_middle_typo_still_supports_fuzzy_match(tmp_path):
    """Legitimate full-line fuzzy match with a minor typo in the middle should still work."""
    root = tmp_path / "fuzzy_ok"
    root.mkdir()
    target = root / "calc.py"
    target.write_text(
        "def compute_spectral_density(signal, sample_rate):\n    return signal * sample_rate\n",
        encoding="utf-8",
    )
    policy, capability = _make_edit_policy_and_cap(root)

    with file_ops.use_file_operation_policy(policy, capability=capability):
        res = file_ops.edit_file(
            str(target),
            "def compute_spectral_densit(signal, sample_rate):",
            "def compute_psd(signal, sample_rate):",
        )

    assert "文件已编辑" in res
    assert target.read_text(encoding="utf-8") == (
        "def compute_psd(signal, sample_rate):\n    return signal * sample_rate\n"
    )
