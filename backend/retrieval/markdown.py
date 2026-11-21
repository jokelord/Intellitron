"""Lossless Markdown fragments bounded by Unicode characters and encoder tokens."""
import bisect
import re
from .config import ChunkingConfig
from .contracts import MemoryChunk


CHUNKING_VERSION = 3


def _fitting_end(start, minimum, maximum, fits):
    if maximum < minimum:
        return None
    if fits(start, maximum):
        return maximum
    rejected = {maximum}
    end = maximum
    while end > minimum:
        end = max(minimum, end - max(1, (end - start) // 10))
        if fits(start, end):
            return end
        rejected.add(end)
    # Token merges can make a longer slice cheaper. Check ends skipped by the
    # coarse shrink before reducing overlap or declaring a character too large.
    return next((end for end in range(maximum - 1, minimum, -1)
                 if end not in rejected and fits(start, end)), None)


def split_markdown(text: str, *, source_path: str, tokenizer, config: ChunkingConfig,
                   document_prefix: str = 'passage: ', max_input_tokens: int | None = None) -> list[MemoryChunk]:
    if not text.strip():
        return []
    token_limit = config.max_tokens if max_input_tokens is None else min(config.max_tokens, max_input_tokens)

    def fits(start, end):
        return len(tokenizer.encode(document_prefix + text[start:end], add_special_tokens=True)) <= token_limit

    line_starts = [0] + [m.end() for m in re.finditer('\n', text)]
    structural = [m.end() for m in re.finditer(r'\n\s*\n|\n(?=#{1,6}\s)|\n(?=```|~~~)', text)]
    heading_positions, heading_values = [], []
    parents = {}
    fence = None
    position = 0
    for line in text.splitlines(keepends=True):
        marker = re.match(r'^ {0,3}(`{3,}|~{3,})', line)
        if marker:
            symbol = marker.group(1)
            if fence is None:
                fence = symbol
            elif symbol[0] == fence[0] and len(symbol) >= len(fence):
                fence = None
        elif fence is None:
            heading = re.match(r'^ {0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*(?:\n|$)', line)
            if heading:
                depth = len(heading.group(1))
                parents = {level: title for level, title in parents.items() if level < depth}
                parents[depth] = heading.group(2)
                heading_positions.append(position)
                heading_values.append(' / '.join(parents[level] for level in sorted(parents)))
        position += len(line)
    chunks = []
    start = 0
    last_end = 0
    while start < len(text):
        minimum = last_end + 1
        maximum = min(len(text), start + config.max_chars)
        end = _fitting_end(start, minimum, maximum, fits)
        if end is None:
            if start == last_end:
                raise ValueError('chunk token budget cannot fit an input character')
            start += 1
            continue
        if end < len(text):
            boundary_index = bisect.bisect_right(structural, end) - 1
            earliest = max(start + (end - start) // 2, minimum)
            if boundary_index >= 0 and structural[boundary_index] >= earliest:
                boundary = structural[boundary_index]
                while boundary < end and boundary >= minimum and not fits(start, boundary):
                    boundary -= 1
                if boundary >= minimum:
                    end = boundary
        begin_line = bisect.bisect_right(line_starts, start)
        end_line = bisect.bisect_right(line_starts, max(start, end - 1))
        heading_index = bisect.bisect_right(heading_positions, start) - 1
        heading = heading_values[heading_index] if heading_index >= 0 else ''
        chunks.append(MemoryChunk(text[start:end], source_path, begin_line, end_line, len(chunks), heading))
        last_end = end
        if end == len(text):
            break
        # Advance by at least half of this block before considering token limits.
        overlap = min(config.overlap_chars, (end - start) // 2)
        start = end - overlap
    return chunks
