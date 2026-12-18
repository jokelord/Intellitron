"""
编辑块匹配工具 (Edit Block Utilities)

核心 SEARCH/REPLACE 匹配算法，用于精确修改文件内容。
支持多种匹配策略：整行精确/空白归一化 → 省略号展开 → 唯一精确子串 → 模糊匹配。

---
本文件中的核心算法代码源自开源项目 Aider-AI/aider:
  - 仓库: https://github.com/Aider-AI/aider
  - 文件: aider/coders/editblock_coder.py
  - 协议: Apache License 2.0
已根据本项目需求去除 aider 内部依赖（InputOutput, Git, Coder 类等），
仅保留标准库依赖（collections, dataclasses, difflib, math, re, typing）。
---
"""

from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
import math
import re
from typing import Literal

_MAX_PREVIEW_MATCHES = 5
_MAX_PREVIEW_LINE_CHARS = 240
_LOCAL_CONTEXT_CHARS = 60
_MAX_EXACT_OVERLAP_SCAN = 1000


@dataclass(frozen=True)
class MatchPreview:
    """歧义匹配或局部相似片段的单条有界预览。"""

    line: int
    snippet: str


@dataclass(frozen=True)
class EditBlockResult:
    """编辑块匹配结果，区分成功、未找到与歧义多匹配。"""

    content: str | None
    strategy: str | None = None
    error_kind: Literal["not_found", "ambiguous"] | None = None
    match_count: int = 0
    previews: tuple[MatchPreview, ...] = ()


def prep(content):
    """预处理：确保内容以换行结尾，并拆分为行列表"""
    if content and not content.endswith("\n"):
        content += "\n"
    lines = content.splitlines(keepends=True)
    return content, lines


def _clip_line_preview(line: str, max_chars: int = _MAX_PREVIEW_LINE_CHARS) -> str:
    """截断过长的单行预览，避免超长行刷爆错误提示。"""
    cleaned = line.rstrip("\r\n")
    if len(cleaned) <= max_chars:
        return cleaned
    omitted = len(cleaned) - max_chars
    return f"{cleaned[:max_chars]}... (省略 {omitted} 字符)"


def _snippet_around_span(
    text: str,
    start: int,
    end: int,
    *,
    context_chars: int = _LOCAL_CONTEXT_CHARS,
    max_match_chars: int = 120,
) -> MatchPreview:
    """围绕字符区间 [start, end) 构造单行有界局部预览。"""
    line_no = text.count("\n", 0, start) + 1
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", start)
    if line_end == -1:
        line_end = len(text)

    crosses_line = end > line_end
    span_end_on_line = line_end if crosses_line else end
    win_start = max(line_start, start - context_chars)
    if span_end_on_line - start > max_match_chars:
        win_end = start + max_match_chars
        truncated_right = True
    else:
        win_end = min(line_end, span_end_on_line + context_chars)
        truncated_right = win_end < line_end or crosses_line

    fragment = text[win_start:win_end].replace("\r", "")
    prefix = "..." if win_start > line_start else ""
    suffix = "..." if truncated_right else ""
    return MatchPreview(line=line_no, snippet=f"{prefix}{fragment}{suffix}")


def _line_match_previews(
    whole_lines: list[str],
    indices: list[int],
    max_previews: int = _MAX_PREVIEW_MATCHES,
) -> tuple[MatchPreview, ...]:
    return tuple(
        MatchPreview(line=idx + 1, snippet=_clip_line_preview(whole_lines[idx]))
        for idx in indices[:max_previews]
    )


def _find_perfect_matches(whole_lines, part_lines) -> list[int]:
    part_tup = tuple(part_lines)
    part_len = len(part_lines)
    if part_len == 0 or part_len > len(whole_lines):
        return []
    return [
        i
        for i in range(len(whole_lines) - part_len + 1)
        if tuple(whole_lines[i : i + part_len]) == part_tup
    ]


def perfect_replace(whole_lines, part_lines, replace_lines):
    """策略 1：精确整行匹配（仅在唯一命中时替换）"""
    matches = _find_perfect_matches(whole_lines, part_lines)
    if len(matches) != 1:
        return None
    i = matches[0]
    res = whole_lines[:i] + replace_lines + whole_lines[i + len(part_lines) :]
    return "".join(res)


def perfect_or_whitespace(whole_lines, part_lines, replace_lines):
    """依次尝试精确匹配和空白归一化匹配"""
    result = _apply_perfect_or_whitespace(whole_lines, part_lines, replace_lines)
    return result.content if result is not None else None


def match_but_for_leading_whitespace(whole_lines, part_lines):
    """检查两组行是否仅前导空白不同，返回统一的前导空白偏移"""
    num = len(whole_lines)

    if not all(whole_lines[i].lstrip() == part_lines[i].lstrip() for i in range(num)):
        return

    if any(
        whole_lines[i].strip() and len(whole_lines[i]) < len(part_lines[i])
        for i in range(num)
    ):
        return

    add = set(
        whole_lines[i][: len(whole_lines[i]) - len(part_lines[i])]
        for i in range(num)
        if whole_lines[i].strip()
    )

    if len(add) != 1:
        return

    return add.pop()


def _find_leading_whitespace_matches(whole_lines, part_lines, replace_lines):
    leading = [len(p) - len(p.lstrip()) for p in part_lines if p.strip()] + [
        len(p) - len(p.lstrip()) for p in replace_lines if p.strip()
    ]

    norm_part_lines = part_lines
    norm_replace_lines = replace_lines
    if leading and min(leading):
        num_leading = min(leading)
        norm_part_lines = [p[num_leading:] if p.strip() else p for p in part_lines]
        norm_replace_lines = [p[num_leading:] if p.strip() else p for p in replace_lines]

    num_part_lines = len(norm_part_lines)
    if num_part_lines == 0 or num_part_lines > len(whole_lines):
        return [], norm_replace_lines

    matches: list[tuple[int, str]] = []
    for i in range(len(whole_lines) - num_part_lines + 1):
        add_leading = match_but_for_leading_whitespace(
            whole_lines[i : i + num_part_lines], norm_part_lines
        )
        if add_leading is not None:
            matches.append((i, add_leading))
    return matches, norm_replace_lines


def replace_part_with_missing_leading_whitespace(
    whole_lines, part_lines, replace_lines
):
    """策略 2：修复 LLM 常见的前导空白偏差（仅在唯一命中时替换）"""
    matches, norm_replace_lines = _find_leading_whitespace_matches(
        whole_lines, part_lines, replace_lines
    )
    if len(matches) != 1:
        return None

    i, add_leading = matches[0]
    adjusted_replace = [
        add_leading + rline if rline.strip() else rline for rline in norm_replace_lines
    ]
    replaced = whole_lines[:i] + adjusted_replace + whole_lines[i + len(part_lines) :]
    return "".join(replaced)


def _apply_perfect_or_whitespace(
    whole_lines, part_lines, replace_lines
) -> EditBlockResult | None:
    exact_matches = _find_perfect_matches(whole_lines, part_lines)
    if len(exact_matches) == 1:
        i = exact_matches[0]
        content = "".join(
            whole_lines[:i] + replace_lines + whole_lines[i + len(part_lines) :]
        )
        return EditBlockResult(content=content, strategy="exact_lines")
    if len(exact_matches) > 1:
        return EditBlockResult(
            content=None,
            error_kind="ambiguous",
            match_count=len(exact_matches),
            previews=_line_match_previews(whole_lines, exact_matches),
        )

    ws_matches, norm_replace_lines = _find_leading_whitespace_matches(
        whole_lines, part_lines, replace_lines
    )
    if len(ws_matches) == 1:
        i, add_leading = ws_matches[0]
        adjusted_replace = [
            add_leading + rline if rline.strip() else rline
            for rline in norm_replace_lines
        ]
        content = "".join(
            whole_lines[:i] + adjusted_replace + whole_lines[i + len(part_lines) :]
        )
        return EditBlockResult(content=content, strategy="leading_whitespace")
    if len(ws_matches) > 1:
        return EditBlockResult(
            content=None,
            error_kind="ambiguous",
            match_count=len(ws_matches),
            previews=_line_match_previews(whole_lines, [i for i, _ in ws_matches]),
        )

    return None


def _replace_unique_exact_substring(
    whole: str, part: str, replace: str
) -> EditBlockResult | None:
    """策略 3.5：精确子串匹配（支持超长行内或跨行局部精确替换，仅在全局唯一命中时执行）。"""
    if not part:
        return None

    first = whole.find(part)
    if first == -1:
        return None

    second = whole.find(part, first + 1)
    if second == -1:
        updated = whole[:first] + replace + whole[first + len(part) :]
        return EditBlockResult(content=updated, strategy="exact_substring")

    # 存在多处命中（包括重叠匹配，如 "aa" 在 "aaa" 中）——拒绝猜测并生成有界预览
    previews: list[MatchPreview] = [
        _snippet_around_span(whole, first, first + len(part)),
        _snippet_around_span(whole, second, second + len(part)),
    ]
    count = 2
    pos = second
    while count < _MAX_EXACT_OVERLAP_SCAN:
        nxt = whole.find(part, pos + 1)
        if nxt == -1:
            break
        count += 1
        if len(previews) < _MAX_PREVIEW_MATCHES:
            previews.append(_snippet_around_span(whole, nxt, nxt + len(part)))
        pos = nxt
    else:
        count = max(count, whole.count(part))

    return EditBlockResult(
        content=None,
        error_kind="ambiguous",
        match_count=count,
        previews=tuple(previews),
    )


def try_dotdotdots(whole, part, replace):
    """策略 3：处理 ... 省略行，按片段逐一替换"""
    dots_re = re.compile(r"(^\s*\.\.\.\n)", re.MULTILINE | re.DOTALL)

    part_pieces = re.split(dots_re, part)
    replace_pieces = re.split(dots_re, replace)

    if len(part_pieces) != len(replace_pieces):
        raise ValueError("Unpaired ... in SEARCH/REPLACE block")

    if len(part_pieces) == 1:
        return

    all_dots_match = all(
        part_pieces[i] == replace_pieces[i] for i in range(1, len(part_pieces), 2)
    )

    if not all_dots_match:
        raise ValueError("Unmatched ... in SEARCH/REPLACE block")

    part_pieces = [part_pieces[i] for i in range(0, len(part_pieces), 2)]
    replace_pieces = [replace_pieces[i] for i in range(0, len(replace_pieces), 2)]

    pairs = zip(part_pieces, replace_pieces)
    for part_piece, replace_piece in pairs:
        if not part_piece and not replace_piece:
            continue

        if not part_piece and replace_piece:
            if not whole.endswith("\n"):
                whole += "\n"
            whole += replace_piece
            continue

        if whole.count(part_piece) == 0:
            raise ValueError("SEARCH block with ... not found in file")
        if whole.count(part_piece) > 1:
            raise ValueError("SEARCH block with ... matched multiple times")

        whole = whole.replace(part_piece, replace_piece, 1)

    return whole


def _edge_omission_detected(
    whole_line: str,
    part_line: str,
    *,
    check_prefix: bool,
    check_suffix: bool,
) -> bool:
    """检测模糊匹配是否遗漏了原文行首前缀或行尾后缀，防止整行覆盖静默截断内容。"""
    w = whole_line.strip()
    p = part_line.strip()
    if not w or not p:
        return False

    blocks = [
        b
        for b in SequenceMatcher(None, w, p, autojunk=False).get_matching_blocks()
        if b.size > 0
    ]
    if not blocks:
        return True

    if check_prefix:
        first = blocks[0]
        if first.b == 0 and first.a >= 2:
            return True

    if check_suffix:
        last = blocks[-1]
        w_tail = len(w) - (last.a + last.size)
        p_tail = len(p) - (last.b + last.size)
        if p_tail == 0 and w_tail >= 2:
            return True

    return False


def replace_closest_edit_distance(whole_lines, part, part_lines, replace_lines):
    """策略 4：基于 SequenceMatcher 的整行模糊匹配（相似度阈值 0.8，长度容忍 ±10%）"""
    similarity_thresh = 0.8
    if not part_lines or not whole_lines:
        return None

    max_similarity = 0.0
    most_similar_chunk_start = -1
    most_similar_chunk_end = -1
    ambiguous_tie = False

    scale = 0.1
    min_len = max(1, math.floor(len(part_lines) * (1 - scale)))
    max_len = max(min_len + 1, math.ceil(len(part_lines) * (1 + scale)))

    for length in range(min_len, max_len):
        if length > len(whole_lines):
            continue
        for i in range(len(whole_lines) - length + 1):
            chunk = "".join(whole_lines[i : i + length])
            matcher = SequenceMatcher(None, chunk, part, autojunk=False)
            floor_thresh = max(similarity_thresh, max_similarity)
            if (
                matcher.real_quick_ratio() < floor_thresh
                or matcher.quick_ratio() < floor_thresh
            ):
                continue

            similarity = matcher.ratio()
            if similarity < similarity_thresh:
                continue

            if similarity > max_similarity:
                max_similarity = similarity
                most_similar_chunk_start = i
                most_similar_chunk_end = i + length
                ambiguous_tie = False
            elif (
                similarity == max_similarity
                and (i >= most_similar_chunk_end or i + length <= most_similar_chunk_start)
            ):
                ambiguous_tie = True

    if max_similarity < similarity_thresh or ambiguous_tie:
        return None

    # 防护：如果 search_text 明显只是被匹配行的局部片段（缺行首前缀或行尾后缀），
    # 整行模糊替换会静默删掉该行剩余内容，此时应拒绝替换并交给错误提示引导修正。
    if _edge_omission_detected(
        whole_lines[most_similar_chunk_start],
        part_lines[0],
        check_prefix=True,
        check_suffix=(len(part_lines) == 1 and most_similar_chunk_end - most_similar_chunk_start == 1),
    ):
        return None
    if len(part_lines) > 1 and _edge_omission_detected(
        whole_lines[most_similar_chunk_end - 1],
        part_lines[-1],
        check_prefix=False,
        check_suffix=True,
    ):
        return None

    modified_whole = (
        whole_lines[:most_similar_chunk_start]
        + replace_lines
        + whole_lines[most_similar_chunk_end:]
    )
    return "".join(modified_whole)


def apply_edit_block(whole: str, part: str, replace: str) -> EditBlockResult:
    """
    主匹配入口：返回结构化 EditBlockResult（区分成功、歧义多匹配、未找到）。

    依次尝试：
    1. 整行精确匹配 / 前导空白归一化（唯一命中才替换，多命中直接报歧义）
    2. 跳过首行空行后的整行匹配（LLM 常见问题）
    3. 省略号 (...) 展开
    4. 唯一精确子串匹配（支持长行内及跨行局部替换，多命中直接报歧义）
    5. 整行模糊匹配（SequenceMatcher，阈值 0.8，带局部截断防护）
    """
    prepped_whole, whole_lines = prep(whole)
    prepped_part, part_lines = prep(part)
    prepped_replace, replace_lines = prep(replace)

    # 策略 1: 整行精确匹配 + 前导空白归一化
    res = _apply_perfect_or_whitespace(whole_lines, part_lines, replace_lines)
    if res is not None:
        return res

    # 策略 2: 跳过 LLM 偶尔添加的首行空行
    if len(part_lines) > 2 and not part_lines[0].strip():
        skip_blank_line_part_lines = part_lines[1:]
        res = _apply_perfect_or_whitespace(
            whole_lines, skip_blank_line_part_lines, replace_lines
        )
        if res is not None:
            return res

    # 策略 3: 处理 ... 省略行
    try:
        dot_res = try_dotdotdots(prepped_whole, prepped_part, prepped_replace)
        if dot_res is not None:
            return EditBlockResult(content=dot_res, strategy="dotdotdots")
    except ValueError:
        pass

    # 策略 4 (方案 A): 唯一精确子串替换（直接作用于原始 whole，保留换行与行内其他内容）
    sub_res = _replace_unique_exact_substring(whole, part, replace)
    if sub_res is not None:
        return sub_res

    # 策略 5: 整行模糊匹配（带局部截断防护）
    fuzzy_res = replace_closest_edit_distance(
        whole_lines, prepped_part, part_lines, replace_lines
    )
    if fuzzy_res is not None:
        return EditBlockResult(content=fuzzy_res, strategy="fuzzy_lines")

    return EditBlockResult(content=None, error_kind="not_found")


def replace_most_similar_chunk(whole, part, replace):
    """
    兼容入口：尽力在 whole 中找到 part 并替换为 replace。

    Returns:
        替换后的完整内容字符串，或 None（未找到或存在歧义多匹配时）
    """
    return apply_edit_block(whole, part, replace).content


def _find_best_local_window_in_line(
    line: str,
    needle: str,
    needle_counts: Counter[str],
    threshold: float,
) -> tuple[float, int, int] | None:
    """在较长的单行中定位与 needle 最相似的局部字符窗口，返回 (ratio, start, end)。"""
    if not line or not needle:
        return None

    exact_idx = line.find(needle)
    if exact_idx != -1:
        return (1.0, exact_idx, exact_idx + len(needle))

    lower_idx = line.lower().find(needle.lower())
    if lower_idx != -1:
        return (0.99, lower_idx, lower_idx + len(needle))

    # 字符多重集上界快速剪枝，避免在无关超长行上运行 O(M*N) SequenceMatcher
    overlap = sum(min(line.count(ch), cnt) for ch, cnt in needle_counts.items())
    if overlap < threshold * len(needle) * 0.85:
        return None

    matcher = SequenceMatcher(None, line, needle, autojunk=False)
    longest = matcher.find_longest_match(0, len(line), 0, len(needle))
    if longest.size == 0:
        return None

    est_start = max(0, longest.a - longest.b)
    est_end = min(len(line), est_start + len(needle))
    pad = max(8, len(needle) // 5)
    slice_start = max(0, est_start - pad)
    slice_end = min(len(line), est_end + pad)
    window = line[slice_start:slice_end]

    win_matcher = SequenceMatcher(None, window, needle, autojunk=False)
    blocks = [b for b in win_matcher.get_matching_blocks() if b.size > 0]
    if not blocks:
        return None

    tight_start = max(0, blocks[0].a - blocks[0].b)
    tail_missing = len(needle) - (blocks[-1].b + blocks[-1].size)
    tight_end = min(len(window), blocks[-1].a + blocks[-1].size + tail_missing)
    if tight_end <= tight_start:
        return None

    tight_text = window[tight_start:tight_end]
    ratio = SequenceMatcher(None, tight_text, needle, autojunk=False).ratio()
    if ratio < threshold:
        return None
    return (ratio, slice_start + tight_start, slice_start + tight_end)


def _format_bounded_line_span(
    line: str,
    span_start: int,
    span_end: int,
    *,
    needle_len: int = 0,
) -> str:
    """围绕单行内 [span_start, span_end) 构造有界局部片段文本。"""
    win_start = max(0, span_start - _LOCAL_CONTEXT_CHARS)
    max_span = min(600, max(220, needle_len + 40))
    if span_end - span_start > max_span:
        win_end = span_start + max_span
        truncated_right = True
    else:
        win_end = min(len(line), span_end + _LOCAL_CONTEXT_CHARS)
        truncated_right = win_end < len(line)
    prefix = "..." if win_start > 0 else ""
    suffix = "..." if truncated_right else ""
    return f"{prefix}{line[win_start:win_end]}{suffix}"


def find_similar_lines(search_text, content, threshold=0.6):
    """
    当匹配失败时，找到文件中最相似的代码/文本片段用于错误提示。

    - 修复行列表直接传入 SequenceMatcher 导致单行失配恒为 0.0 的问题，改用文本字符级相似度；
    - 当整行相似度不足（如 3000 字超长单行中的局部片段有轻微拼写差异）时，
      在长行内定位局部相似窗口并返回带行号的有界片段，避免整行刷屏。

    Args:
        search_text: 搜索块文本
        content: 文件完整内容
        threshold: 最低相似度阈值

    Returns:
        最相似片段的字符串（含上下文或带行号的局部片段），或空字符串
    """
    search_lines = search_text.splitlines()
    content_lines = content.splitlines()

    if not search_lines or not content_lines:
        return ""

    search_joined = "\n".join(search_lines)
    num_search_lines = len(search_lines)

    best_ratio = 0.0
    best_match_i = -1

    if num_search_lines <= len(content_lines):
        for i in range(len(content_lines) - num_search_lines + 1):
            chunk_joined = "\n".join(content_lines[i : i + num_search_lines])
            matcher = SequenceMatcher(None, search_joined, chunk_joined, autojunk=False)
            floor_thresh = max(threshold, best_ratio)
            if (
                matcher.real_quick_ratio() < floor_thresh
                or matcher.quick_ratio() < floor_thresh
            ):
                continue
            ratio = matcher.ratio()
            if ratio > best_ratio:
                best_ratio = ratio
                best_match_i = i

    if best_ratio >= threshold and best_match_i != -1:
        context = 5
        start = max(0, best_match_i - context)
        end = min(len(content_lines), best_match_i + num_search_lines + context)
        matched_range = range(best_match_i, best_match_i + num_search_lines)
        formatted: list[str] = []
        for idx in range(start, end):
            line = content_lines[idx]
            if idx in matched_range:
                max_matched = min(600, max(400, len(search_joined) + 160))
                if len(line) > max_matched:
                    needle_line = search_lines[idx - best_match_i].strip()
                    hit = (
                        _find_best_local_window_in_line(
                            line, needle_line, Counter(needle_line), threshold=0.3
                        )
                        if needle_line
                        else None
                    )
                    if hit is not None:
                        formatted.append(
                            _format_bounded_line_span(
                                line, hit[1], hit[2], needle_len=len(needle_line)
                            )
                        )
                    else:
                        formatted.append(_clip_line_preview(line, max_chars=max_matched))
                else:
                    formatted.append(line.rstrip("\r\n"))
            else:
                formatted.append(_clip_line_preview(line))
        return "\n".join(formatted)

    # 回退 1：单行搜索在较长行内做局部窗口匹配（覆盖超长单行中的轻微拼写/空格差异）
    if num_search_lines == 1:
        needle = search_lines[0].strip()
        if len(needle) >= 3:
            needle_counts = Counter(needle)
            best_local: tuple[float, int, int, int] | None = None
            for idx, line in enumerate(content_lines):
                if len(line) < len(needle) * threshold:
                    continue
                hit = _find_best_local_window_in_line(
                    line, needle, needle_counts, threshold
                )
                if hit is not None:
                    ratio, span_start, span_end = hit
                    if best_local is None or ratio > best_local[0]:
                        best_local = (ratio, idx, span_start, span_end)
            if best_local is not None:
                _, idx, span_start, span_end = best_local
                snippet = _format_bounded_line_span(
                    content_lines[idx], span_start, span_end, needle_len=len(needle)
                )
                return f"第 {idx + 1} 行 (局部片段): {snippet}"
        return ""

    # 回退 2：多行局部片段跨超长行边界时的首尾截断窗口匹配
    if num_search_lines <= len(content_lines):
        first_budget = len(search_lines[0]) + _LOCAL_CONTEXT_CHARS
        last_budget = len(search_lines[-1]) + _LOCAL_CONTEXT_CHARS
        best_boundary_ratio = 0.0
        best_boundary_i = -1
        best_boundary_lines: list[str] | None = None
        for i in range(len(content_lines) - num_search_lines + 1):
            window_lines = content_lines[i : i + num_search_lines]
            trimmed = list(window_lines)
            if len(trimmed[0]) > first_budget:
                trimmed[0] = trimmed[0][-first_budget:]
            if len(trimmed[-1]) > last_budget:
                trimmed[-1] = trimmed[-1][:last_budget]
            candidate = "\n".join(trimmed)
            matcher = SequenceMatcher(None, search_joined, candidate, autojunk=False)
            floor_thresh = max(threshold, best_boundary_ratio)
            if (
                matcher.real_quick_ratio() < floor_thresh
                or matcher.quick_ratio() < floor_thresh
            ):
                continue
            ratio = matcher.ratio()
            if ratio > best_boundary_ratio:
                best_boundary_ratio = ratio
                best_boundary_i = i
                best_boundary_lines = [
                    ("..." + trimmed[0] if len(window_lines[0]) > first_budget else trimmed[0]),
                    *[_clip_line_preview(mid) for mid in trimmed[1:-1]],
                    (trimmed[-1] + "..." if len(window_lines[-1]) > last_budget else trimmed[-1]),
                ]
        if best_boundary_ratio >= threshold and best_boundary_lines is not None:
            start_no = best_boundary_i + 1
            end_no = best_boundary_i + num_search_lines
            return f"第 {start_no}-{end_no} 行 (局部片段):\n" + "\n".join(best_boundary_lines)

    return ""
