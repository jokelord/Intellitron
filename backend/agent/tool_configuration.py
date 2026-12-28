"""Validated, immutable Agent business-tool and MCP-server selections.

The composite catalog projects frozen selections into runtime tool names,
prompt guidance, server grants, and public configuration metadata without I/O.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Literal, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from backend.mcp.contracts import MCPServerCatalog, MCPToolDefinition, MCPServerGrant, thaw, freeze
from backend.mcp.config import MCPDisclosureConfig
from backend.mcp.disclosure import GATEWAY_SCHEMAS, MCP_DISCLOSURE_PROTOCOL, DEFAULT_MCP_GATEWAY_INSTRUCTIONS


TOOL_CONFIGURATION_SCHEMA_VERSION = 2

BUSINESS_TOOL_NAMES: tuple[str, ...] = (
    "read_file", "write_file", "edit_file", "glob", "grep",
    "exec_command", "check_process", "list_skills",
    "read_skill", "web_search", "web_fetch", "search_and_fetch",
    "wikipedia_search_and_fetch",
)
SPECIAL_TOOL_NAMES = frozenset({
    "final_answer", "switch_agent", "dispatching_parallel_agent",
    "send_child_message", "send_manager_message",
    "wikipedia_search", "wikipedia_fetch", "wikipedia_summary",
})
PROFILE_NAMES = frozenset({"manager_agent", "basic_agent"})

DEFAULT_PROFILE_TOOLS: dict[str, tuple[str, ...]] = {
    "manager_agent": (
        "read_file", "write_file", "edit_file", "glob", "grep",
        "exec_command", "list_skills", "read_skill", "web_fetch",
        "search_and_fetch",
    ),
    "basic_agent": (
        "read_file", "write_file", "edit_file", "glob", "grep",
        "exec_command", "check_process", "list_skills",
        "read_skill", "web_search", "web_fetch", "search_and_fetch",
    ),
}


class AgentToolConfigurationError(ValueError):
    """Stable domain error mapped to HTTP by the Agent API."""

    def __init__(self, code: Literal[
        "invalid_tool_configuration", "tool_catalog_changed",
        "tool_configuration_locked", "tool_prompt_render_failed",
    ], message: str, *, status_code: int | None = None) -> None:
        self.code = code
        self.status_code = status_code or {
            "invalid_tool_configuration": 422,
            "tool_catalog_changed": 409,
            "tool_configuration_locked": 409,
            "tool_prompt_render_failed": 500,
        }[code]
        self.message = message
        super().__init__(message)


class AgentToolConfigurationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: int
    catalog_revision: str
    manager_agent_tools: list[str]
    basic_agent_tools: list[str]
    manager_agent_mcp_servers: list[str] | None = None
    basic_agent_mcp_servers: list[str] | None = None

    @model_validator(mode="after")
    def _version_shape(self):
        mcp_fields = {"manager_agent_mcp_servers", "basic_agent_mcp_servers"}
        if self.schema_version == 1:
            if self.model_fields_set & mcp_fields:
                raise ValueError("v1 candidates cannot contain MCP selections")
        elif self.schema_version == 2:
            if not mcp_fields <= self.model_fields_set or any(getattr(self, k) is None for k in mcp_fields):
                raise ValueError("v2 requires explicit manager/basic MCP server arrays; refresh the application")
        else:
            raise ValueError("unsupported tool configuration schema version")
        return self

    @field_validator("catalog_revision")
    @classmethod
    def _revision(cls, value: str) -> str:
        if not value or len(value) > 128:
            raise ValueError("catalog_revision must be a non-empty bounded string")
        return value

    @field_validator("manager_agent_tools", "basic_agent_tools", "manager_agent_mcp_servers", "basic_agent_mcp_servers")
    @classmethod
    def _tools(cls, value: list[str]) -> list[str]:
        if value is None:
            return value
        if any(not isinstance(name, str) or not name for name in value):
            raise ValueError("tool names must be non-empty strings")
        if len(value) != len(set(value)):
            raise ValueError("duplicate tool names are not allowed")
        return value


@dataclass(frozen=True, slots=True)
class ProfileToolPromptPlan:
    tool_names: tuple[str, ...]
    business_tool_protocol: str
    tool_modules: tuple[str, ...]
    combination_modules: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AgentToolConfigurationSnapshot:
    schema_version: int
    catalog_revision: str
    manager_agent: ProfileToolPromptPlan
    basic_agent: ProfileToolPromptPlan
    fingerprint: str
    manager_agent_mcp_servers: tuple[str, ...] = ()
    basic_agent_mcp_servers: tuple[str, ...] = ()
    mcp_catalog_revisions: tuple[tuple[str, str], ...] = ()
    mcp_server_grants: tuple[MCPServerGrant, ...] = ()
    mcp_tool_definitions: tuple[MCPToolDefinition, ...] = ()
    # None represents a record frozen before progressive disclosure. Such a
    # record remains readable/cleanable, but cannot begin another inference.
    mcp_disclosure_protocol: str | None = None
    mcp_gateway_schemas: tuple = ()
    mcp_server_skills: tuple[tuple[str, tuple[str, ...]], ...] = ()
    mcp_disclosure: MCPDisclosureConfig = field(default_factory=MCPDisclosureConfig)
    mcp_gateway_instructions: str = ""

    def mcp_tools_for_profile(self, profile_name: str) -> tuple[MCPToolDefinition, ...]:
        selected = (self.manager_agent_mcp_servers if profile_name == "manager_agent" else
                    self.basic_agent_mcp_servers if profile_name == "basic_agent" else ())
        return tuple(tool for tool in self.mcp_tool_definitions if tool.server_name in selected)

    def mcp_grants_for_profile(self, profile_name: str) -> tuple[MCPServerGrant, ...]:
        selected = (self.manager_agent_mcp_servers if profile_name == "manager_agent" else
                    self.basic_agent_mcp_servers if profile_name == "basic_agent" else ())
        return tuple(grant for grant in self.mcp_server_grants if grant.server_name in selected)

    def mcp_skill_bindings_for_profile(self, profile_name: str) -> tuple[tuple[str, tuple[str, ...]], ...]:
        granted = {grant.server_name for grant in self.mcp_grants_for_profile(profile_name)}
        return tuple((server, skills) for server, skills in self.mcp_server_skills if server in granted)

    def public_metadata(self, *, locked: bool = True) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "catalog_revision": self.catalog_revision,
            "manager_agent_tools": list(self.manager_agent.tool_names),
            "basic_agent_tools": list(self.basic_agent.tool_names),
            "locked": bool(locked),
            "fingerprint": self.fingerprint,
            **({"manager_agent_mcp_servers": list(self.manager_agent_mcp_servers),
                "basic_agent_mcp_servers": list(self.basic_agent_mcp_servers),
                "mcp_catalog_revisions": dict(self.mcp_catalog_revisions)} if self.schema_version >= 2 else {}),
        }


def assert_progressive_tool_snapshot(snapshot: AgentToolConfigurationSnapshot) -> None:
    if getattr(snapshot, "mcp_disclosure_protocol", None) != MCP_DISCLOSURE_PROTOCOL:
        raise AgentToolConfigurationError(
            "tool_configuration_locked",
            "This Agent context uses the previous MCP disclosure protocol; create a new context to continue. Existing history and Stop/cleanup remain available.",
        )


def _clean_prompt_value(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AgentToolConfigurationError(
            "invalid_tool_configuration", f"{field_name} must be a non-empty string"
        )
    return value.strip()


def _business_tool_names_in_text(text: str) -> tuple[str, ...]:
    """Find business tool identifiers using the same boundary as rendering."""

    return tuple(
        name
        for name in BUSINESS_TOOL_NAMES
        if re.search(
            rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])",
            text,
        )
    )


class BusinessToolCatalog:
    """Canonical ordered catalog and deterministic prompt compiler."""

    def __init__(
        self,
        *,
        prompt_config: Mapping[str, object] | None = None,
        available_tool_names: Sequence[str] | None = None,
        default_profile_tools: Mapping[str, Sequence[str]] | None = None,
        tool_signatures: Mapping[str, object] | None = None,
        mcp_catalog: MCPServerCatalog | None = None,
        mcp_disclosure: MCPDisclosureConfig | None = None,
    ) -> None:
        if prompt_config is not None and not isinstance(prompt_config, Mapping):
            raise AgentToolConfigurationError(
                "invalid_tool_configuration", "prompt_config must be a mapping"
            )
        raw = {} if prompt_config is None else prompt_config
        available = set(
            BUSINESS_TOOL_NAMES if available_tool_names is None else available_tool_names
        )
        unknown_available = available - set(BUSINESS_TOOL_NAMES)
        if unknown_available:
            raise AgentToolConfigurationError(
                "invalid_tool_configuration",
                f"unavailable business tools: {sorted(unknown_available)}",
            )
        self.available_tool_names = frozenset(available)
        self.tool_signatures = dict(tool_signatures or {})
        self.mcp_catalog = mcp_catalog if mcp_catalog is not None else MCPServerCatalog()
        self.mcp_disclosure = mcp_disclosure if mcp_disclosure is not None else MCPDisclosureConfig()
        self.mcp_gateway_instructions = _clean_prompt_value(
            raw.get("mcp_gateway_instructions", DEFAULT_MCP_GATEWAY_INSTRUCTIONS),
            "mcp_gateway_instructions",
        )
        gateway_leaks = _business_tool_names_in_text(self.mcp_gateway_instructions)
        if gateway_leaks:
            raise AgentToolConfigurationError(
                "invalid_tool_configuration",
                f"mcp_gateway_instructions must not name business tools: {list(gateway_leaks)}",
            )
        raw_defaults = (
            DEFAULT_PROFILE_TOOLS
            if default_profile_tools is None
            else default_profile_tools
        )
        if not isinstance(raw_defaults, Mapping):
            raise AgentToolConfigurationError(
                "invalid_tool_configuration",
                "defaults must be a mapping for manager_agent and basic_agent",
            )
        if set(raw_defaults) != PROFILE_NAMES:
            raise AgentToolConfigurationError("invalid_tool_configuration", "defaults must contain manager_agent and basic_agent")
        normalized_defaults: dict[str, tuple[str, ...]] = {}
        for profile, raw_values in raw_defaults.items():
            if (
                isinstance(raw_values, (str, bytes))
                or not isinstance(raw_values, Sequence)
            ):
                raise AgentToolConfigurationError(
                    "invalid_tool_configuration",
                    f"{profile} defaults must be a list of business tools",
                )
            values = tuple(raw_values)
            normalized_defaults[profile] = values
        self.default_profile_tools = normalized_defaults
        for profile, values in self.default_profile_tools.items():
            if any(not isinstance(name, str) for name in values):
                raise AgentToolConfigurationError(
                    "invalid_tool_configuration",
                    f"{profile} defaults must contain only business tool names",
                )
            if len(values) != len(set(values)):
                raise AgentToolConfigurationError(
                    "invalid_tool_configuration",
                    f"duplicate default tools for {profile}",
                )
            invalid_defaults = [
                name for name in values
                if name not in BUSINESS_TOOL_NAMES
                or name not in self.available_tool_names
            ]
            if invalid_defaults:
                raise AgentToolConfigurationError(
                    "invalid_tool_configuration",
                    f"unknown, unavailable, or special default tools for {profile}: {invalid_defaults}",
                )
        self.business_tool_protocol = _clean_prompt_value(
            raw.get("business_tool_protocol"),
            "business_tool_protocol",
        )
        protocol_leaks = _business_tool_names_in_text(self.business_tool_protocol)
        if protocol_leaks:
            raise AgentToolConfigurationError(
                "invalid_tool_configuration",
                f"business_tool_protocol must not name business tools: {list(protocol_leaks)}",
            )
        for extra_field in ("native_tool_protocol_prompt", "legacy_business_tool_protocol"):
            extra_text = raw.get(extra_field)
            if isinstance(extra_text, str) and extra_text:
                extra_leaks = _business_tool_names_in_text(extra_text)
                if extra_leaks:
                    raise AgentToolConfigurationError(
                        "invalid_tool_configuration",
                        f"{extra_field} must not name business tools: {list(extra_leaks)}",
                    )
        profile_instructions = raw.get("profile_instructions")
        if profile_instructions is not None:
            if not isinstance(profile_instructions, Mapping):
                raise AgentToolConfigurationError(
                    "invalid_tool_configuration",
                    "profile_instructions must be a mapping",
                )
            for profile_name, text in profile_instructions.items():
                if profile_name not in PROFILE_NAMES or not isinstance(text, str) or not text:
                    continue
                profile_leaks = _business_tool_names_in_text(text)
                if profile_leaks:
                    raise AgentToolConfigurationError(
                        "invalid_tool_configuration",
                        f"{profile_name}.instructions must not unconditionally name business tools: {list(profile_leaks)}",
                    )
        modules_raw = raw.get("business_tool_modules", {})
        self.tool_modules: dict[str, dict[str, object]] = {}
        if modules_raw is not None and not isinstance(modules_raw, Mapping):
            raise AgentToolConfigurationError("invalid_tool_configuration", "business_tool_modules must be a mapping")
        for name, item in (modules_raw or {}).items():
            if name not in BUSINESS_TOOL_NAMES or not isinstance(item, Mapping):
                raise AgentToolConfigurationError("invalid_tool_configuration", f"invalid business tool module: {name}")
            order = item.get("order")
            if isinstance(order, bool) or not isinstance(order, int):
                raise AgentToolConfigurationError("invalid_tool_configuration", f"invalid order for {name}")
            module_prompt = _clean_prompt_value(item.get("prompt"), f"{name}.prompt")
            module_description = _clean_prompt_value(
                item.get("description"), f"{name}.description"
            )
            module_text = f"{module_description}\n{module_prompt}"
            module_leaks = tuple(
                leak for leak in _business_tool_names_in_text(module_text)
                if leak != name
            )
            if module_leaks:
                raise AgentToolConfigurationError(
                    "invalid_tool_configuration",
                    f"{name} prompt module names other business tools: {list(module_leaks)}",
                )
            self.tool_modules[name] = {
                "order": order,
                "label": _clean_prompt_value(item.get("label"), f"{name}.label"),
                "description": module_description,
                "prompt": module_prompt,
            }
        active_module_names = set(self.tool_modules)
        if active_module_names != self.available_tool_names:
            missing = sorted(self.available_tool_names - active_module_names)
            extra = sorted(active_module_names - self.available_tool_names)
            raise AgentToolConfigurationError(
                "invalid_tool_configuration",
                f"prompt modules must exactly match active selectable catalog; missing={missing}, extra={extra}",
            )
        combinations_raw = raw.get("tool_prompt_combinations", [])
        if not isinstance(combinations_raw, Sequence) or isinstance(combinations_raw, (str, bytes)):
            raise AgentToolConfigurationError("invalid_tool_configuration", "tool_prompt_combinations must be a list")
        self.combinations: tuple[dict[str, object], ...] = tuple()
        seen_ids: set[str] = set()
        normalized_combinations: list[dict[str, object]] = []
        for item in combinations_raw:
            if not isinstance(item, Mapping):
                raise AgentToolConfigurationError("invalid_tool_configuration", "combination must be a mapping")
            ident = _clean_prompt_value(item.get("id"), "combination.id")
            requires = item.get("requires_all")
            if ident in seen_ids or not isinstance(requires, Sequence) or isinstance(requires, (str, bytes)):
                raise AgentToolConfigurationError("invalid_tool_configuration", f"invalid combination: {ident}")
            req = tuple(requires)
            if (
                not req
                or any(not isinstance(name, str) for name in req)
                or len(req) != len(set(req))
                or any(name not in self.available_tool_names for name in req)
            ):
                raise AgentToolConfigurationError("invalid_tool_configuration", f"invalid requires_all for {ident}")
            combination_prompt = _clean_prompt_value(
                item.get("prompt"), f"{ident}.prompt"
            )
            combination_leaks = tuple(
                name for name in _business_tool_names_in_text(combination_prompt)
                if name not in req
            )
            if combination_leaks:
                raise AgentToolConfigurationError(
                    "invalid_tool_configuration",
                    f"{ident} combination prompt names tools outside requires_all: {list(combination_leaks)}",
                )
            normalized_combinations.append({
                "id": ident,
                "requires_all": req,
                "prompt": combination_prompt,
            })
            seen_ids.add(ident)
        self.combinations = tuple(normalized_combinations)
        self._validate_modules()
        self.catalog_revision = self._compute_revision()

    def _validate_modules(self) -> None:
        orders: set[int] = set()
        for name, item in self.tool_modules.items():
            order = item["order"]
            if order in orders:
                raise AgentToolConfigurationError("invalid_tool_configuration", "tool module orders must be unique")
            orders.add(order)

    def _public_content(self) -> dict[str, object]:
        return {
            "schema_version": TOOL_CONFIGURATION_SCHEMA_VERSION,
            "tools": [
                {"name": name, **self.tool_modules[name]}
                for name in BUSINESS_TOOL_NAMES if name in self.tool_modules
            ],
            "business_tool_protocol": self.business_tool_protocol,
            "combinations": list(self.combinations),
            "mcp_servers": self.mcp_catalog.public_metadata(),
            # Skill associations are discovery metadata, not launch identity or
            # public catalog entries, but still change context compatibility.
            "mcp_server_skills": [(server.name, server.skills) for server in self.mcp_catalog.servers],
            "mcp_disclosure_protocol": MCP_DISCLOSURE_PROTOCOL,
            "mcp_gateway_schemas": thaw(GATEWAY_SCHEMAS),
            "mcp_gateway_instructions": self.mcp_gateway_instructions,
            "mcp_disclosure": asdict(self.mcp_disclosure),
            "available": [name for name in BUSINESS_TOOL_NAMES if name in self.available_tool_names],
            "tool_signatures": {
                name: self.tool_signatures[name]
                for name in BUSINESS_TOOL_NAMES if name in self.tool_signatures
            },
        }

    def _compute_revision(self) -> str:
        raw = json.dumps(self._public_content(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()

    def public_metadata(self) -> dict[str, object]:
        tools = [
            {
                "name": name,
                "order": self.tool_modules[name]["order"],
                "label": self.tool_modules[name]["label"],
                "description": self.tool_modules[name]["description"],
            }
            for name in BUSINESS_TOOL_NAMES
            if name in self.available_tool_names
        ]
        return {
            "schema_version": TOOL_CONFIGURATION_SCHEMA_VERSION,
            "catalog_revision": self.catalog_revision,
            # ``tools`` is retained for older clients; the canonical field is
            # ``business_tool_catalog`` and is deliberately identical.
            "tools": tools,
            "business_tool_catalog": tools,
            "mcp_servers": self.mcp_catalog.public_metadata(),
            "default_profile_mcp_servers": {"manager_agent": [], "basic_agent": []},
            "default_profile_tools": {
                profile: list(names)
                for profile, names in self.default_profile_tools.items()
            },
            "tool_configuration_schema_version": TOOL_CONFIGURATION_SCHEMA_VERSION,
            "tool_catalog_revision": self.catalog_revision,
        }

    def _normalize(self, names: Sequence[str]) -> tuple[str, ...]:
        if not isinstance(names, Sequence) or isinstance(names, (str, bytes)):
            raise AgentToolConfigurationError("invalid_tool_configuration", "tool selection must be a list")
        values = list(names)
        if any(not isinstance(name, str) or not name for name in values):
            raise AgentToolConfigurationError(
                "invalid_tool_configuration",
                "tool selection must contain only non-empty business tool names",
            )
        if len(values) != len(set(values)):
            raise AgentToolConfigurationError("invalid_tool_configuration", "duplicate tool names are not allowed")
        unknown = [name for name in values if name not in self.available_tool_names]
        if unknown:
            raise AgentToolConfigurationError("invalid_tool_configuration", f"unknown or unavailable business tools: {unknown}")
        return tuple(name for name in BUSINESS_TOOL_NAMES if name in values)

    def _plan(self, names: Sequence[str]) -> ProfileToolPromptPlan:
        normalized = self._normalize(names)
        chosen = set(normalized)
        modules = tuple(
            str(self.tool_modules[name]["prompt"])
            for name in BUSINESS_TOOL_NAMES
            if name in chosen and name in self.tool_modules
        )
        combinations = tuple(
            str(item["prompt"])
            for item in self.combinations
            if set(item["requires_all"]).issubset(chosen)
        )
        return ProfileToolPromptPlan(
            tool_names=normalized,
            business_tool_protocol=self.business_tool_protocol if normalized else "",
            tool_modules=modules,
            combination_modules=combinations,
        )

    def resolve_candidate(self, candidate: AgentToolConfigurationRequest | None) -> AgentToolConfigurationSnapshot:
        if candidate is None:
            selections = self.default_profile_tools
        else:
            if (
                candidate.schema_version not in (1, 2)
                or candidate.catalog_revision != self.catalog_revision
            ):
                raise AgentToolConfigurationError("tool_catalog_changed", "Tool catalog has changed; reload configuration.")
            selections = {
                "manager_agent": candidate.manager_agent_tools,
                "basic_agent": candidate.basic_agent_tools,
            }
        def normalize_servers(names):
            names = names or []
            if len(names) != len(set(names)) or any(
                self.mcp_catalog.get_server(name) is None or not self.mcp_catalog.get_server(name).available
                for name in names
            ):
                raise AgentToolConfigurationError("invalid_tool_configuration", "unknown, duplicate or unavailable MCP server selection")
            return tuple(server.name for server in self.mcp_catalog.servers if server.name in names)
        manager_mcp = normalize_servers(candidate.manager_agent_mcp_servers if candidate else [])
        basic_mcp = normalize_servers(candidate.basic_agent_mcp_servers if candidate else [])
        union = tuple(server.name for server in self.mcp_catalog.servers if server.name in {*manager_mcp, *basic_mcp})
        definitions = self.mcp_catalog.tools_for_servers(union)
        grants = self.mcp_catalog.grants_for_servers(union)
        revisions = tuple((name, self.mcp_catalog.get_server(name).revision) for name in union)
        skill_bindings = tuple((name, self.mcp_catalog.get_server(name).skills) for name in union)
        manager = self._plan(selections["manager_agent"])
        basic = self._plan(selections["basic_agent"])
        body = {
            "schema_version": TOOL_CONFIGURATION_SCHEMA_VERSION,
            "catalog_revision": self.catalog_revision,
            "manager": manager,
            "manager_agent_mcp_servers": manager_mcp,
            "basic_agent_mcp_servers": basic_mcp,
            "mcp_catalog_revisions": revisions,
            "mcp_adapter_version": 1,
            "mcp_disclosure_protocol": MCP_DISCLOSURE_PROTOCOL,
            "mcp_gateway_schemas": thaw(GATEWAY_SCHEMAS),
            "mcp_server_skills": skill_bindings,
            "mcp_disclosure": asdict(self.mcp_disclosure),
            "basic": basic,
        }
        raw = json.dumps(
            {**body, "manager": asdict(manager), "basic": asdict(basic)},
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return AgentToolConfigurationSnapshot(
            schema_version=TOOL_CONFIGURATION_SCHEMA_VERSION,
            catalog_revision=self.catalog_revision,
            manager_agent=manager,
            basic_agent=basic,
            fingerprint=hashlib.sha256(raw.encode()).hexdigest(),
            manager_agent_mcp_servers=manager_mcp,
            basic_agent_mcp_servers=basic_mcp,
            mcp_catalog_revisions=revisions,
            mcp_server_grants=grants,
            mcp_tool_definitions=definitions,
            mcp_disclosure_protocol=MCP_DISCLOSURE_PROTOCOL,
            mcp_gateway_schemas=tuple(freeze(schema) for schema in GATEWAY_SCHEMAS),
            mcp_server_skills=skill_bindings,
            mcp_disclosure=self.mcp_disclosure,
            mcp_gateway_instructions=self.mcp_gateway_instructions,
        )

    def assert_compatible(self, snapshot: AgentToolConfigurationSnapshot, candidate: AgentToolConfigurationRequest | None) -> None:
        assert_progressive_tool_snapshot(snapshot)
        if candidate is None:
            return
        if snapshot.schema_version == 1:
            if (candidate.schema_version == 1 and candidate.catalog_revision == snapshot.catalog_revision
                and tuple(candidate.manager_agent_tools) == snapshot.manager_agent.tool_names
                and tuple(candidate.basic_agent_tools) == snapshot.basic_agent.tool_names):
                return
            raise AgentToolConfigurationError("tool_configuration_locked", "Tool configuration is already frozen for this Agent session.")
        candidate_snapshot = self.resolve_candidate(candidate)
        if candidate_snapshot.fingerprint != snapshot.fingerprint:
            raise AgentToolConfigurationError("tool_configuration_locked", "Tool configuration is already frozen for this Agent session.")


def default_candidate(catalog: BusinessToolCatalog) -> AgentToolConfigurationRequest:
    return AgentToolConfigurationRequest(
        schema_version=TOOL_CONFIGURATION_SCHEMA_VERSION,
        catalog_revision=catalog.catalog_revision,
        manager_agent_tools=list(catalog.default_profile_tools["manager_agent"]),
        basic_agent_tools=list(catalog.default_profile_tools["basic_agent"]),
        manager_agent_mcp_servers=[], basic_agent_mcp_servers=[],
    )


def build_business_tool_catalog(config, *, mcp_catalog=None, mcp_disclosure=None) -> BusinessToolCatalog:
    """Build the active catalog from the parsed application config."""

    prompts = getattr(config, "agent_prompts", None)
    legacy_compat = getattr(prompts, "legacy_prompt_compatibility", None)
    legacy_protocol = (
        legacy_compat.get("business_tool_protocol", "")
        if isinstance(legacy_compat, Mapping)
        else ""
    )
    profile_instructions: dict[str, str] = {}
    for profile_name in sorted(PROFILE_NAMES):
        bundle = getattr(prompts, profile_name, None)
        if isinstance(bundle, Mapping):
            text = bundle.get("instructions")
            if isinstance(text, str) and text:
                profile_instructions[profile_name] = text
    return BusinessToolCatalog(
        prompt_config={
            "business_tool_protocol": getattr(prompts, "business_tool_protocol", ""),
            "business_tool_modules": getattr(prompts, "business_tool_modules", {}),
            "tool_prompt_combinations": getattr(prompts, "tool_prompt_combinations", []),
            "mcp_gateway_instructions": getattr(prompts, "mcp_gateway_instructions", DEFAULT_MCP_GATEWAY_INSTRUCTIONS),
            "native_tool_protocol_prompt": getattr(prompts, "native_tool_protocol_prompt", ""),
            "legacy_business_tool_protocol": legacy_protocol,
            "profile_instructions": profile_instructions,
        },
        # The composite Wikipedia tool is selectable even when the legacy
        # web_tools switch is false.  That switch still controls the legacy
        # unfiltered tool builder; session-scoped catalog choice is the source
        # of truth for Agent runtime construction.
        mcp_catalog=mcp_catalog,
        mcp_disclosure=mcp_disclosure,
        available_tool_names=BUSINESS_TOOL_NAMES,
        default_profile_tools=getattr(getattr(config, "agent", None), "default_profile_tools", None),
    )
