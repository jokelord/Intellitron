"""
知识库工具 (Skill Operations)

提供静态知识库（Skills）的列表与读取功能。
Skills 存储在 backend/skills/ 目录下，每个 skill 使用 Anthropic 风格的 SKILL.md：
文件头部 YAML frontmatter 用于渐进式披露，正文在 read_skill() 时按需读取。
"""

import json
import re
import shlex
from pathlib import Path
from typing import Any

import yaml


_SKILL_NAME_RE = re.compile(r"^[a-z0-9-]{1,64}$")
_XML_TAG_RE = re.compile(r"<[^>]+>")
_RESERVED_NAME_PARTS = ("anthropic", "claude")
_SHELL_SKILL_ALIAS = r"(?:\$\{skill\}|\$skill)(?=$|[\s/\"'`])"
_SKILL_PLACEHOLDER_RE = re.compile(
    r"(?P<template>\{\{(?:SKILL_DIR|SESSION_ID)\}\})"
    rf"|(?<![\\$]){_SHELL_SKILL_ALIAS}"
)
_SHELL_QUOTED_SEGMENT_RE = re.compile(
    r'''\\[^\r\n]|'[^'\r\n]*'|"(?:\\[^\r\n]|[^"\\\r\n])*"'''
    # Keep recognizing directly quoted aliases at the start of multiline arguments.
    rf'''|(?<![\\$])['"](?={_SHELL_SKILL_ALIAS})[^\r\n]+'''
)


def _get_skills_dir() -> Path:
    """获取 skills 目录路径"""
    return Path(__file__).resolve().parent.parent / "skills"


def _alias_values(value: str) -> set[str]:
    """Return equivalent lookup aliases for hyphen/underscore migration."""
    return {value, value.replace("_", "-"), value.replace("-", "_")}


def _read_frontmatter_block(skill_path: Path) -> str:
    """Read only the leading YAML frontmatter block from SKILL.md."""
    lines: list[str] = []
    with open(skill_path, "r", encoding="utf-8") as f:
        first_line = f.readline()
        if first_line.strip() != "---":
            raise ValueError("missing YAML frontmatter")
        lines.append(first_line)
        for line in f:
            lines.append(line)
            if line.strip() == "---":
                return "".join(lines)
    raise ValueError("unterminated YAML frontmatter")


def _extract_frontmatter(frontmatter_block: str) -> dict[str, Any]:
    """Parse a leading YAML frontmatter block without reading the skill body."""
    lines = frontmatter_block.splitlines()
    if len(lines) < 3 or lines[0].strip() != "---":
        raise ValueError("missing YAML frontmatter")

    end_index = None
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            end_index = index
            break
    if end_index is None:
        raise ValueError("unterminated YAML frontmatter")

    metadata = yaml.safe_load("\n".join(lines[1:end_index])) or {}
    if not isinstance(metadata, dict):
        raise ValueError("YAML frontmatter must be a mapping")
    return metadata


def _validate_skill_metadata(metadata: dict[str, Any]) -> tuple[str, str]:
    """Validate Anthropic-compatible skill metadata."""
    name = metadata.get("name")
    description = metadata.get("description")

    if not isinstance(name, str) or not name:
        raise ValueError("invalid skill name: missing or non-string")
    if not _SKILL_NAME_RE.fullmatch(name):
        raise ValueError(
            "invalid skill name: use lowercase letters, numbers, and hyphens only"
        )
    if any(reserved in name for reserved in _RESERVED_NAME_PARTS):
        raise ValueError("invalid skill name: reserved word")
    if _XML_TAG_RE.search(name):
        raise ValueError("invalid skill name: XML tags are not allowed")

    if not isinstance(description, str) or not description.strip():
        raise ValueError("invalid skill description: missing or non-string")
    if len(description) > 1024:
        raise ValueError("invalid skill description: longer than 1024 characters")
    if _XML_TAG_RE.search(description):
        raise ValueError("invalid skill description: XML tags are not allowed")

    return name, description


def _load_skill_record(skills_dir: Path, skill_dir: Path) -> dict[str, Any] | None:
    """Load one direct skill directory's frontmatter discovery record."""
    if not skill_dir.is_dir() or skill_dir.name.startswith("."):
        return None

    skill_path = skill_dir / "SKILL.md"
    relative_path = str(skill_path.relative_to(skills_dir))
    if not skill_path.exists():
        return {
            "name": skill_dir.name,
            "description": "",
            "path": relative_path,
            "directory": skill_dir.name,
            "error": "missing SKILL.md",
        }

    try:
        metadata = _extract_frontmatter(_read_frontmatter_block(skill_path))
        name, description = _validate_skill_metadata(metadata)
        return {
            "name": name,
            "description": description,
            "path": relative_path,
            "directory": skill_dir.name,
            "error": None,
        }
    except Exception as exc:
        return {
            "name": skill_dir.name,
            "description": "",
            "path": relative_path,
            "directory": skill_dir.name,
            "error": str(exc),
        }


def _iter_skill_records(skills_dir: Path) -> list[dict[str, Any]]:
    """Return discovery records for direct non-hidden skill directories."""
    if not skills_dir.exists():
        return []
    records: list[dict[str, Any]] = []
    for entry in sorted(skills_dir.iterdir()):
        record = _load_skill_record(skills_dir, entry)
        if record is not None:
            records.append(record)
    return records


def _public_skill_record(record: dict[str, Any]) -> dict[str, Any]:
    """Remove internal fields before returning a skill to the agent."""
    public = {
        "name": record["name"],
        "description": record["description"],
        "path": record["path"],
    }
    if record.get("error"):
        public["error"] = record["error"]
    return public


def _list_skills(mcp_server_bindings=()) -> str:
    """Project configured associations only into discovery observations."""
    skills_dir = _get_skills_dir()
    if not skills_dir.exists():
        return json.dumps(
            {"skills": [], "message": "skills 目录不存在"}, ensure_ascii=False
        )
    skills = [_public_skill_record(record) for record in _iter_skill_records(skills_dir)]
    for skill in skills:
        if skill.get("error"):
            continue
        servers = [server for server, names in mcp_server_bindings if skill["name"] in names]
        if servers:
            skill["mcp_servers"] = servers
    return json.dumps({"skills": skills}, ensure_ascii=False, indent=2)


def list_skills_for_context(*, session, profile_name, capability) -> str:
    """Read bindings from the exact admitted profile, never current config."""
    bindings = ()
    snapshot = getattr(session, "tool_configuration_snapshot", None)
    if (session is not None and capability is not None
            and session.capability is capability
            and capability.session_id == session.session_id
            and getattr(session, "current_agent_name", None) == profile_name
            and snapshot is not None
            and getattr(snapshot, "mcp_disclosure_protocol", None) == "progressive_v1"
            and profile_name in {"manager_agent", "basic_agent"}):
        grants = snapshot.mcp_grants_for_profile(profile_name)
        if all(grant in capability.mcp_server_grants for grant in grants):
            bindings = snapshot.mcp_skill_bindings_for_profile(profile_name)
    return _list_skills(bindings)


def list_skills() -> str:
    """
    列出所有可用的 Skills（标准作业程序）。

    遍历 backend/skills/ 目录，解析每个非隐藏子目录 SKILL.md 的 YAML
    frontmatter，返回包含 name/description/path 的 JSON 格式列表。

    Returns:
        JSON 格式的 skill 列表字符串
    """
    return _list_skills()


def _render_skill_placeholders(content: str, skill_dir: Path) -> str:
    """Render known placeholders once and quote shell aliases as literal paths."""
    directory = str(skill_dir)
    session_id = ""
    if "{{SESSION_ID}}" in content:
        try:
            from backend.agent.agent_runner import current_session_context
        except ImportError:
            pass
        else:
            session_id = current_session_context.get() or ""

    quoted_segments = _SHELL_QUOTED_SEGMENT_RE.finditer(content)
    segment = next(quoted_segments, None)

    def replace(match: re.Match[str]) -> str:
        nonlocal segment
        template = match["template"]
        if template == "{{SESSION_ID}}":
            return session_id
        if template == "{{SKILL_DIR}}":
            return directory

        while segment is not None and segment.end() <= match.start():
            segment = next(quoted_segments, None)
        quote = content[segment.start()] if segment and segment.start() < match.start() else None

        if quote == '"':
            if any(char in directory for char in '\\"$`'):
                # Close and reopen the quote around a shell-literal part of the same word.
                return f'"{shlex.quote(directory)}"'
            return directory
        if quote == "'":
            return directory.replace("'", "'\\''")
        return shlex.quote(directory)

    return _SKILL_PLACEHOLDER_RE.sub(replace, content)


def read_skill(skill_name: str) -> str:
    """
    读取指定 Skill 的指令和安装目录。用该目录定位 Skill 附带的脚本和文件。

    Args:
        skill_name: Skill 名称（frontmatter name 或 backend/skills/ 下的子目录名）

    Returns:
        展开路径占位符的完整 SKILL.md 和绝对安装目录，或错误信息
    """
    skills_dir = _get_skills_dir().absolute()
    records = _iter_skill_records(skills_dir)

    declared_matches = [
        record for record in records
        if record["error"] is None and record["name"] == skill_name
    ]
    directory_matches = [record for record in records if record["directory"] == skill_name]
    matches = declared_matches or directory_matches
    if not matches:
        requested_aliases = _alias_values(skill_name)
        matches = [
            record for record in records
            if not requested_aliases.isdisjoint(
                _alias_values(record["directory"]) | _alias_values(record["name"])
            )
        ]

    if not matches:
        available = sorted(
            {
                alias
                for record in records
                for alias in (record["name"], record["directory"])
            }
        )
        return f"Skill '{skill_name}' 不存在。可用的 Skills: {available}"
    if len(matches) > 1:
        directories = sorted(record["directory"] for record in matches)
        return f"Skill '{skill_name}' 匹配多个安装目录 {directories}"

    skill_dir = skills_dir / matches[0]["directory"]
    skill_path = skill_dir / "SKILL.md"
    try:
        content = skill_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return f"Skill '{skill_name}' 目录存在但缺少 SKILL.md 文件"
    except (OSError, UnicodeError) as exc:
        return f"读取 Skill '{skill_name}' 失败: {exc}"

    content = _render_skill_placeholders(content, skill_dir)
    return f"{content}\n\nSkill 安装目录\n{skill_dir}"
