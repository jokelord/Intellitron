"""
Agent 调度与会话管理 (Agent Runner)

负责构建 smolagents Agent、管理 Session 生命周期、
以及将 Agent 步骤转换为 SSE 事件流。
"""

import asyncio
import contextvars

from backend.agent.mcp_tools import MCPGatewayTool, MCPCallTool, build_mcp_gateway_tools
import hashlib
import inspect
import json
import math
import os
import re
import stat
import threading
import time
import uuid
from collections.abc import Callable, Collection, Sequence
from contextlib import aclosing
from copy import copy, deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from PIL.Image import Image as PILImage
from types import SimpleNamespace
from typing import Any, AsyncGenerator, Literal

from .session_hub import AgentSessionHub
from .computer_use_history import AUTO_PROJECTION, computer_use_history_stage_for_request, projected_action_observation, restage_computer_use_history_for_same_blocks
from .canonical_messages import (CanonicalToolResult, call_to_dict, canonicalize_model_messages, clone_message, build_switch_agent_schema)
from .qwen_tool_protocol import native_control_prose
from .text_tool_protocol import (
    TextToolCall,
    TextToolProtocolError,
    format_tool_call_sequence,
    has_malformed_control_attempt,
    reconstruct_split_fenced_tool_call,
    starts_textual_tool_call_attempt,
)

from ..session_hub_runtime import (
    SessionHubConflict,
    SessionHubEntry,
    SessionHubRuntime,
    subscribe_session_hub,
)

from ..vision.contracts import (
    AgentRequestAdmissionStage,
    VisionAutomationTransportMetadata,
)
from ..vision.history_omission import (
    cancel_agent_vision_automation_cleanup,
    commit_agent_history_image_omission,
    finalize_agent_history_image_omission,
    rollback_committed_agent_history_image_omission,
    register_agent_vision_automation_cleanup,
    stage_agent_history_image_omission,
)
from ..vision.image_processing import (
    flatten_transparency,
    orient_image,
    resize_to_max_dimension,
)
from ..vision.validation import (
    VisionRequestValidationError,
    decode_image_bytes,
    redact_data_urls,
    supported_image_formats,
)
from ..security.capabilities import (
    CapabilityError,
    OperationCapability,
    build_session_capability,
    derive_child_capability,
    require_capability,
    validate_child_id,
)
from ..security.environment_builder import EnvironmentBuilder
from ..security.path_policy import PathPolicy, PathPolicyError
from .tool_configuration import (
    AgentToolConfigurationError,
    AgentToolConfigurationRequest,
    AgentToolConfigurationSnapshot,
    BUSINESS_TOOL_NAMES,
    BusinessToolCatalog,
    _business_tool_names_in_text,
    build_business_tool_catalog,
    DEFAULT_PROFILE_TOOLS,
    DEFAULT_MCP_GATEWAY_INSTRUCTIONS,
    assert_progressive_tool_snapshot,
)


class SessionAbortManager:
    """全局会话中止管理器

    用于在会话中止时向正在执行的工具发送中止信号。
    支持:
    - 为每个 session_id 注册独立的 threading.Event
    - 工具执行时检查中止信号并提前返回
    - 清理已结束的会话事件
    """

    def __init__(self):
        self._events: dict[str, threading.Event] = {}
        self._pending_aborts: set[str] = set()
        self._lock = threading.Lock()

    def get_event(self, session_id: str) -> threading.Event:
        """获取或创建会话的中止事件"""
        with self._lock:
            if session_id not in self._events:
                self._events[session_id] = threading.Event()
            if session_id in self._pending_aborts:
                self._events[session_id].set()
            return self._events[session_id]

    def abort(self, session_id: str) -> bool:
        """触发会话中止

        Returns:
            bool: 是否成功触发（会话存在）
        """
        with self._lock:
            self._pending_aborts.add(session_id)
            if session_id in self._events:
                self._events[session_id].set()
            return True

    def is_aborted(self, session_id: str) -> bool:
        """检查会话是否已中止"""
        with self._lock:
            event = self._events.get(session_id)
            if event:
                return event.is_set()
            return session_id in self._pending_aborts

    def clear(self, session_id: str):
        """清除会话中止状态（可选，用于重用）"""
        with self._lock:
            if session_id in self._events:
                self._events[session_id].clear()
            self._pending_aborts.discard(session_id)

    def cleanup(self, session_id: str):
        """清理会话事件"""
        with self._lock:
            self._events.pop(session_id, None)
            self._pending_aborts.discard(session_id)


abort_manager = SessionAbortManager()
run_abort_manager = SessionAbortManager()


class SessionRequestManager:
    """Tracks the active underlying request_id for each agent session."""

    def __init__(self):
        self._request_ids: dict[str, str] = {}
        self._lock = threading.Lock()

    def set(self, session_id: str, request_id: str) -> None:
        with self._lock:
            self._request_ids[session_id] = request_id

    def get(self, session_id: str) -> str | None:
        with self._lock:
            return self._request_ids.get(session_id)

    def clear(self, session_id: str, request_id: str | None = None) -> None:
        with self._lock:
            current = self._request_ids.get(session_id)
            if request_id is None or current == request_id:
                self._request_ids.pop(session_id, None)

    def cleanup(self, session_id: str) -> None:
        self.clear(session_id)


class SessionBusyError(RuntimeError):
    """Raised when a new turn is started while the session already has an active run."""

    def __init__(self, session_id: str):
        super().__init__(f"Session {session_id} already has an active run")
        self.session_id = session_id


class SessionAdmissionError(RuntimeError):
    """Raised when a safe legacy session token attempts to create new state."""

    def __init__(self, code: str = "legacy_session_not_found"):
        super().__init__(code)
        self.code = code


class SessionDisposalError(RuntimeError):
    """Bounded diagnostic for a session that could not be safely disposed."""

    def __init__(
        self,
        code: str,
        *,
        pending_scope_count: int = 0,
        pending_child_count: int = 0,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.pending_scope_count = pending_scope_count
        self.pending_child_count = pending_child_count

    def as_detail(self) -> dict[str, int | str]:
        return {
            "code": self.code,
            "pending_scope_count": self.pending_scope_count,
            "pending_child_count": self.pending_child_count,
        }


session_request_manager = SessionRequestManager()


@dataclass(frozen=True)
class RawToolCallDebug:
    """Transient UI-only copy of actual model text or provider call data."""

    raw_tool_call: str
    source: Literal["model_text", "provider_payload"] = "model_text"


@dataclass
class SecondaryHandoffRequest:
    target_agent: str
    task: str | None = None
    additional_args: dict[str, Any] | None = None

# ── 线程→会话ID 映射 ──────────────────────────────────────
# 用 plain dict + thread ident 作为主要机制，避免 threading.local() 在 exec'd 代码中的潜在问题
_thread_session_map: dict[int, str] = {}
_thread_abort_scope_map: dict[int, str] = {}
_thread_session_lock = threading.Lock()


class _CurrentSessionContext:
    """线程局部存储：记录当前正在处理的 session_id

    工具执行时可通过此类查询当前 session 是否已被中止。
    同时维护 _thread_session_map 作为备份机制。
    """

    def __init__(self):
        self._storage = threading.local()

    def set(self, session_id: str, abort_scope_id: str | None = None):
        self._storage.session_id = session_id
        self._storage.abort_scope_id = abort_scope_id
        # 同时写入 plain dict
        with _thread_session_lock:
            _thread_session_map[threading.current_thread().ident] = session_id
            if abort_scope_id is None:
                _thread_abort_scope_map.pop(threading.current_thread().ident, None)
            else:
                _thread_abort_scope_map[threading.current_thread().ident] = abort_scope_id

    def get(self) -> str | None:
        # 先尝试 thread-local，失败则查 plain dict
        val = getattr(self._storage, "session_id", None)
        if val is None:
            with _thread_session_lock:
                val = _thread_session_map.get(threading.current_thread().ident)
        return val

    def get_abort_scope(self) -> str | None:
        val = getattr(self._storage, "abort_scope_id", None)
        if val is None:
            with _thread_session_lock:
                val = _thread_abort_scope_map.get(threading.current_thread().ident)
        return val

    def clear(self):
        if hasattr(self._storage, "session_id"):
            del self._storage.session_id
        if hasattr(self._storage, "abort_scope_id"):
            del self._storage.abort_scope_id
        with _thread_session_lock:
            _thread_session_map.pop(threading.current_thread().ident, None)
            _thread_abort_scope_map.pop(threading.current_thread().ident, None)


current_session_context = _CurrentSessionContext()


class _CurrentToolCallContext:
    def __init__(self):
        self._storage = threading.local()

    def set(self, call_id: str, turn_dispatch_id: str | None) -> None:
        self._storage.call_id = call_id
        self._storage.turn_dispatch_id = turn_dispatch_id

    def get_call_id(self) -> str | None:
        return getattr(self._storage, "call_id", None)

    def get_turn_dispatch_id(self) -> str | None:
        return getattr(self._storage, "turn_dispatch_id", None)

    def clear(self) -> None:
        for name in ("call_id", "turn_dispatch_id"):
            if hasattr(self._storage, name):
                delattr(self._storage, name)


current_tool_call_context = _CurrentToolCallContext()


def _validated_session_images_dir(session_id: str, policy: PathPolicy) -> Path | None:
    try:
        directory = Path(policy.validate_session_dir(session_id))
    except PathPolicyError as error:
        logger.warning("Rejected tool-image session directory: %s", error)
        return None
    try:
        if directory.exists() and (directory.is_symlink() or not directory.is_dir()):
            logger.warning("Rejected unsafe tool-image session directory: %s", directory)
            return None
    except OSError as error:
        logger.warning("Could not inspect tool-image session directory: %s", error)
        return None
    return directory


def _read_and_consume_tool_images(
    session_id: str | None,
    *,
    capability: OperationCapability | None,
) -> list:
    """从文件 IPC 读取并消费工具加载的图片。

    读取 /tmp/agent_images/<session_id>/*.json，解码 base64 为 PIL Image
    （带 _pre_encoded_b64/_pre_encoded_mime 属性），删除已消费的 JSON 文件，
    清理空目录。

    Args:
        session_id: 会话 ID，为 None 时返回空列表

    Returns:
        PIL Image 对象列表
    """
    if not session_id:
        return []
    try:
        PathPolicy.validate_session_id(session_id)
        bound = require_capability(capability, "session", session_id)
    except (CapabilityError, PathPolicyError) as error:
        logger.warning("Rejected tool-image consumption: %s", error)
        return []

    import base64 as _b64
    import io as _io
    from PIL import Image as _PILImage

    images_dir = _validated_session_images_dir(session_id, bound.path_policy())
    if images_dir is None:
        return []
    if not images_dir.exists():
        return []

    tool_images = []
    consumed_files = []

    for json_file in sorted(images_dir.glob("*.json")):
        descriptor: int | None = None
        try:
            metadata = os.lstat(json_file)
            if not stat.S_ISREG(metadata.st_mode):
                logger.warning("Skipping non-regular tool-image IPC entry: %s", json_file)
                continue
            descriptor = os.open(
                json_file,
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0),
            )
        except OSError as error:
            logger.warning("Skipping unsafe tool-image IPC entry: %s -> %s", json_file, error)
            continue
        try:
            with os.fdopen(descriptor, "r", encoding="utf-8", closefd=True) as payload:
                descriptor = None
                data = json.loads(payload.read())
            for img_data in data.get("images", []):
                b64_str = img_data["base64"]
                mime = img_data.get("mime", "image/jpeg")
                raw_bytes = _b64.b64decode(b64_str)
                pil_img = _PILImage.open(_io.BytesIO(raw_bytes))
                pil_img.load()
                pil_img._pre_encoded_b64 = b64_str  # type: ignore[attr-defined]
                pil_img._pre_encoded_mime = mime  # type: ignore[attr-defined]
                tool_images.append(pil_img)
            consumed_files.append(json_file)
        except Exception as e:
            logger.warning(f"读取图片 JSON 失败: {json_file} -> {e}")
            consumed_files.append(json_file)
        finally:
            if descriptor is not None:
                os.close(descriptor)

    for f in consumed_files:
        try:
            f.unlink()
        except OSError:
            pass

    try:
        if images_dir.exists() and not any(images_dir.iterdir()):
            images_dir.rmdir()
    except OSError:
        pass

    return tool_images


def _cleanup_session_images(
    session_id: str,
    *,
    capability: OperationCapability | None,
) -> bool:
    """清理会话的图片 IPC 文件目录。"""
    try:
        PathPolicy.validate_session_id(session_id)
        bound = require_capability(capability, "session", session_id)
    except (CapabilityError, PathPolicyError) as error:
        logger.warning("Rejected tool-image cleanup: %s", error)
        return False
    try:
        policy = bound.path_policy()
        removed = policy.cleanup_session_dir(session_id)
        if removed:
            logger.info("已清理会话图片目录: %s", policy.validate_session_dir(session_id))
        return True
    except (OSError, PathPolicyError) as error:
        logger.warning("清理会话图片目录失败: %s -> %s", session_id, error)
        return False


from smolagents import (
    Tool,
    ToolCallingAgent,
    tool,
)
from smolagents.agents import (
    ActionOutput,
    EMPTY_PROMPT_TEMPLATES,
    FinalAnswerStep,
    MultiStepAgent,
    populate_template,
)
from smolagents.memory import ActionStep, TaskStep
from smolagents.models import (
    ChatMessage,
    ChatMessageStreamDelta,
    ChatMessageToolCall,
    ChatMessageToolCallFunction,
    MessageRole,
)
from smolagents.monitoring import LogLevel, TokenUsage, Timing

from backend.agent.agent_mailbox import (
    AgentMailbox,
    Capacity,
    Endpoint,
    Envelope,
    Reservation,
    SendReceipt,
)
from backend.agent.agent_messages import (
    AgentMessageStep,
    format_final_answer_blocked_mailbox_message,
    format_notification,
    format_receipt,
    format_send_receipt,
    message_timeline_event,
    projected_agent_message,
)
from backend.agent.async_tool_manager import (
    AsyncToolJob,
    AsyncToolManager,
    AsyncToolResultStep,
    format_async_completed_message,
    format_async_started_message,
    format_final_answer_blocked_message,
    format_timeout_seconds,
)
from backend.agent.run_inbox import ReadyItem, RunInbox
from backend.agent.local_llm_model import LocalLLMModel, AssistantControlResolution
from backend.config import AgentMailboxConfig, AppConfig, normalize_agent_mode
from backend.agent.tool_feedback_omission import (
    BOUNDARY_REASON as TOOL_FEEDBACK_OMISSION_REASON,
    commit_historical_tool_feedback,
    projected_async_result_content,
    projected_observations,
    projected_tool_results,
)
from backend.llm_service import LLMService
from backend.turn_context import ReceiptClock, capture_receipt, render_turn_context
from backend.tools.file_ops import (
    edit_file,
    read_file,
    use_file_operation_policy,
    write_file,
)
from backend.tools.search_ops import glob_files, grep_search
from backend.tools.skill_ops import list_skills, read_skill
from backend.tools.sys_ops import (
    _looks_like_vision_desktop_command,
    check_process,
    exec_command,
    preflight_exec_command,
)
from backend.tools.web_tools import WebCookieStore, use_web_cookies, web_search, web_fetch
from backend.tools.search_and_fetch import search_and_fetch_impl
from backend.tools.wikipedia_search_and_fetch import wikipedia_search_and_fetch_impl
from backend.utils.logger import get_logger


logger = get_logger(__name__)


LOCAL_MEMORY_OMISSION_REASON = "local_memory_historical_omission"


@dataclass
class _LocalMemoryTurn:
    session: "AgentSession"
    run_scope_id: str
    raw_content: str
    model_content: str
    event: dict[str, Any] | None
    historical_clears: tuple[tuple[TaskStep, str], ...] = ()
    accepted: bool = False
    emitted: bool = False
    historical_committed: bool = False

    def _can_accept_under_lock(self) -> bool:
        return (not self.session.aborted and self.run_scope_id in self.session.active_run_scope_ids
                and not run_abort_manager.is_aborted(self.run_scope_id))

    def pending_historical_projections(self) -> dict[int, str]:
        if self.historical_committed or not self.historical_clears:
            return {}
        return {id(step): cleared_text for step, cleared_text in self.historical_clears}

    def commit_historical_clears(self) -> int:
        if self.historical_committed or not self.historical_clears:
            return 0
        omitted = 0
        for step, cleared_text in self.historical_clears:
            if getattr(step, "task", None) != cleared_text:
                step.task = cleared_text
                omitted += 1
            if hasattr(step, "_local_memory_cleared_task"):
                delattr(step, "_local_memory_cleared_task")
        self.historical_committed = True
        if omitted:
            session = self.session
            session.last_compactable_llm_messages = None
            session.last_compactable_llm_tools = None
            session.last_compactable_memory_steps = None
            session.last_compactable_agent_name = None
            boundaries = list(session.behavior_records.get("prefix_boundaries") or ())
            boundaries.append({
                "reason": LOCAL_MEMORY_OMISSION_REASON,
                "omitted_step_count": omitted,
            })
            session.behavior_records["prefix_boundaries"] = boundaries[-32:]
            logger.info(
                "[prefix-boundary] reason=%s session_id=%s omitted_steps=%s",
                LOCAL_MEMORY_OMISSION_REASON,
                session.session_id,
                omitted,
            )
        return omitted

    def accept(self, commit: Callable[[], None], *, provider_accepted=False) -> bool:
        session = self.session
        with session._run_lock:
            can_commit = (self.run_scope_id in session.active_run_scope_ids
                          if provider_accepted else self._can_accept_under_lock())
            if not can_commit:
                return False
            self.commit_historical_clears()
            commit()
            if not self.accepted:
                self.accepted = True
                if self.event is not None:
                    session.timeline_events.append(self.event)
            return True

    def take_event(self) -> dict[str, Any] | None:
        if self.accepted and not self.emitted and self.event is not None:
            self.emitted = True
            return {"type": "timeline_event", "event": self.event}
        return None


_local_memory_turn: contextvars.ContextVar[_LocalMemoryTurn | None] = contextvars.ContextVar(
    "_local_memory_turn", default=None,
)


# ============================================================
# 工具包装器：为 base tools 添加 session-aware abort 支持
# ============================================================


_CAPABILITY_BOUND_TOOLS = frozenset(
    {
        "read_file",
        "glob",
        "grep",
        "check_process",
        "write_file",
        "edit_file",
        "exec_command",
        "load_local_images",
        "load_images_to_ipc",
    }
)
_FILE_OPERATION_TOOLS = frozenset({"write_file", "edit_file"})


def _capability_denial(error: CapabilityError) -> str:
    return f"操作被安全策略阻断 [{error.code}]: {error.message}"


def _invoke_capability_bound_tool(
    tool_obj,
    base_func,
    tool_name: str,
    call_kwargs: dict[str, Any],
    extra_kwargs: dict[str, Any],
    resolved_session_id: str | None,
    *,
    has_session_id: bool,
    has_runtime_config: bool,
    has_capability: bool,
    fallback_runtime_config=None,
):
    """Invoke one wrapper with internal authority hidden from model inputs."""
    internal_overrides = {
        "session_id",
        "capability",
        "runtime_config",
        "check_abort",
        "request_id",
        "crop_id",
        "binding_id",
    }.intersection(extra_kwargs)
    if internal_overrides:
        return _capability_denial(
            CapabilityError(
                "internal_argument_override",
                "model-supplied internal identity or authority is not allowed",
            )
        )

    capability = getattr(tool_obj, "_injected_capability", None)
    if tool_name in _CAPABILITY_BOUND_TOOLS:
        try:
            capability = require_capability(capability, tool_name)
            if resolved_session_id not in {None, capability.session_id}:
                raise CapabilityError(
                    "capability_session_mismatch",
                    "bound session identity does not match its capability",
                )
        except CapabilityError as error:
            return _capability_denial(error)

    if has_session_id:
        call_kwargs["session_id"] = (
            capability.session_id
            if isinstance(capability, OperationCapability)
            else resolved_session_id
        )
    if has_runtime_config:
        call_kwargs["runtime_config"] = (
            capability.command_runtime_config()
            if isinstance(capability, OperationCapability)
            else fallback_runtime_config
        )
    if has_capability:
        call_kwargs["capability"] = capability

    if tool_name == "list_skills":
        from backend.tools.skill_ops import list_skills_for_context
        return list_skills_for_context(
            session=getattr(tool_obj, "_injected_agent_session", None),
            profile_name=getattr(tool_obj, "_injected_profile_name", None),
            capability=capability,
        )

    if tool_name == "search_and_fetch":
        with use_web_cookies(getattr(tool_obj, "_injected_agent_session", None), resolved_session_id):
            return base_func(**call_kwargs)

    if tool_name in _FILE_OPERATION_TOOLS:
        assert isinstance(capability, OperationCapability)
        with use_file_operation_policy(
            capability.path_policy(), capability=capability
        ):
            return base_func(**call_kwargs)
    return base_func(**call_kwargs)


def _make_session_aware_wrapper(base_func, tool_name: str):
    """创建带 session-aware abort 支持的工具包装器

    生成的 forward() 方法会：
    - 从原始可执行函数签名继承默认值，兼容输入定义中的 schema-only default
    - 接受 **_kwargs 以容忍 LLM 传入的多余参数
    - 在执行前检查 session 是否已中止
    - 向原始函数传递 check_abort 回调
    """
    from smolagents import Tool
    import inspect

    if isinstance(base_func, Tool):
        original_forward = base_func.forward
        original_inputs = deepcopy(base_func.inputs)
        original_signature = inspect.signature(original_forward)
        # Decorated tools may omit default metadata; the executable signature
        # is authoritative. Preserve schema-only defaults for generic wrappers.
        for parameter_name, prop in original_inputs.items():
            parameter = original_signature.parameters.get(parameter_name)
            if parameter is not None and parameter.default is not inspect.Parameter.empty:
                prop["default"] = parameter.default

        # 过滤掉内部参数
        input_params = [
            p
            for p in original_inputs.keys()
            if p not in ("check_abort", "use_fallback")
        ]

        type_map = {
            "string": "str",
            "integer": "int",
            "number": "float",
            "boolean": "bool",
            "array": "list",
            "object": "dict",
        }

        # 只对支持 start_line/end_line/timeout 的工具添加这些参数
        for p in ("timeout", "start_line", "end_line"):
            if p not in input_params:
                # 只有当原始工具有这个参数时才添加
                if p in original_inputs:
                    input_params.append(p)

        # 构建带默认值的参数列表
        param_list = ["self"]
        for p in input_params:
            prop = original_inputs.get(p, {})
            json_type = prop.get("type", "any")
            py_type = type_map.get(json_type, json_type)

            # 从 inputs 的 default 字段提取默认值
            has_default = "default" in prop
            default_val = prop.get("default")

            if prop.get("nullable"):
                # nullable 参数：若有 default 则继承，否则默认 None
                if has_default:
                    param_list.append(f"{p}: {py_type} | None = {repr(default_val)}")
                else:
                    param_list.append(f"{p}: {py_type} | None = None")
            elif json_type in type_map:
                if has_default:
                    param_list.append(f"{p}: {py_type} = {repr(default_val)}")
                else:
                    param_list.append(f"{p}: {py_type}")
            else:
                if has_default:
                    param_list.append(f"{p} = {repr(default_val)}")
                else:
                    param_list.append(f"{p}")

        # 添加 **_kwargs 以容忍 LLM 传入的多余参数（如 timeout 给不支持的工具）
        param_list.append("**_kwargs")

        # 构建参数字典
        args_dict_parts = [f"'{p}': {p}" for p in input_params]
        args_dict_str = "{" + ", ".join(args_dict_parts) + "}"

        # 检查原始函数是否支持 timeout 参数
        _has_timeout = "timeout" in original_inputs

        forward_code = f"""def forward({", ".join(param_list)}) -> str:
    import threading as _thr
    session_id = (
        _get_attr(self, '_injected_session_id', None)
        or current_session_context.get()
        or _thread_map.get(_thr.current_thread().ident)
    )
    abort_scope_id = (
        _get_attr(self, '_injected_abort_scope_id', None)
        or current_session_context.get_abort_scope()
        or _abort_scope_map.get(_thr.current_thread().ident)
    )
    if abort_scope_id and run_abort_manager.is_aborted(abort_scope_id):
        return f'{tool_name} 已被用户中止'
    def check_abort():
        if abort_scope_id and run_abort_manager.is_aborted(abort_scope_id):
            return True
        return False
    args_dict = {args_dict_str}
    args_dict['check_abort'] = check_abort
    # 仅当原始函数支持 timeout 参数时才添加
    if 'timeout' not in args_dict and {_has_timeout}:
        args_dict['timeout'] = 60
    with _use_web_cookies(_get_attr(self, '_injected_agent_session', None), session_id):
        return original_forward(**args_dict)"""
        forward_ns = {
            "current_session_context": current_session_context,
            "run_abort_manager": run_abort_manager,
            "original_forward": original_forward,
            "_use_web_cookies": use_web_cookies,
            "_get_attr": getattr,
            "_thread_map": _thread_session_map,
            "_abort_scope_map": _thread_abort_scope_map,
        }
        exec(forward_code, forward_ns)
        forward_method = forward_ns["forward"]

        class WrappedTool(Tool):
            # 跳过签名校验：forward 含 **_kwargs 以容忍 LLM 传入的多余参数
            skip_forward_signature_validation = True
            name = base_func.name
            description = base_func.description
            # 过滤掉内部参数
            inputs = {
                k: v.copy()
                for k, v in original_inputs.items()
                if k not in ("check_abort", "use_fallback")
            }
            # 仅当原始函数支持 timeout 参数时才添加（保留原描述及已有 default，不编造默认值）
            if "timeout" in original_inputs:
                if "timeout" not in inputs:
                    inputs["timeout"] = original_inputs["timeout"].copy()
            # 只对支持 start_line/end_line 的工具添加这些参数（如 read_file）
            if "start_line" in original_inputs:
                if "start_line" not in inputs:
                    inputs["start_line"] = original_inputs["start_line"].copy()
            if "end_line" in original_inputs:
                if "end_line" not in inputs:
                    inputs["end_line"] = original_inputs["end_line"].copy()
            output_type = base_func.output_type
            forward = forward_method
            _is_wrapped_web_fetch = tool_name == "web_fetch"
            _is_wrapped_web_search = tool_name == "web_search"

        return WrappedTool()


def _create_tool_wrapper(base_func, tool_name: str, *, runtime_config=None):
    """创建工具包装器（用于需要传递额外参数的函数）

    生成的 forward() 方法会：
    - 从原始函数签名中继承默认值（解决 nullable 参数缺省值丢失的 TypeError）
    - 接受 **_kwargs 以容忍 LLM 传入的多余参数（如 timeout 给不支持的工具）
    - 以关键字参数形式调用原始函数，避免位置参数错位
    - 若原始函数支持 check_abort，自动注入 session-aware 中止回调
    """
    import functools
    import inspect
    from smolagents._function_type_hints_utils import get_json_schema

    sig = inspect.signature(base_func)

    @functools.wraps(base_func)
    def forward_func(*args, **kwargs):
        return base_func(*args, **kwargs)

    forward_func.__name__ = tool_name

    # Strip internal-only parameters from both annotations and signature
    # before schema generation.  smolagents' get_json_schema cannot parse
    # types like Callable, and these params are filtered from tool inputs
    # later anyway.  We must also update __signature__ so inspect.signature
    # does not see the original parameters, and delete __wrapped__ so
    # inspect does not follow it back to the original function.
    _internal_params = (
        "check_abort",
        "use_fallback",
        "session_id",
        "runtime_config",
        "capability",
    )
    if hasattr(forward_func, "__annotations__"):
        for _ip in _internal_params:
            forward_func.__annotations__.pop(_ip, None)
    new_params = [
        p for name, p in sig.parameters.items() if name not in _internal_params
    ]
    forward_func.__signature__ = sig.replace(parameters=new_params)
    if hasattr(forward_func, "__wrapped__"):
        del forward_func.__wrapped__

    tool_json_schema = get_json_schema(forward_func)["function"]

    for prop_name, prop_info in tool_json_schema["parameters"]["properties"].items():
        if prop_info.get("type") == "null":
            del prop_info["type"]
            prop_info["nullable"] = True

    type_map = {
        "string": "str",
        "integer": "int",
        "number": "float",
        "boolean": "bool",
        "array": "list",
        "object": "dict",
    }

    # 过滤掉内部参数，不暴露给 LLM
    original_params = set(tool_json_schema["parameters"]["properties"].keys())
    input_params = [
        p
        for p in tool_json_schema["parameters"]["properties"].keys()
        if p
        not in (
            "check_abort",
            "use_fallback",
            "session_id",
            "runtime_config",
            "capability",
        )
    ]
    # 只对支持 start_line/end_line/timeout 的工具添加这些参数到 forward
    for p in ("timeout", "start_line", "end_line"):
        if p not in input_params:
            # 只有当原始工具有这个参数时才添加
            if p in original_params:
                input_params.append(p)

    # 构建带默认值的参数列表
    param_list = ["self"]
    for p in input_params:
        # 优先使用原始 schema 中的参数信息
        prop = tool_json_schema["parameters"]["properties"].get(p, {"type": "any"})
        json_type = prop.get("type", "any")
        py_type = type_map.get(json_type, json_type)

        # 从原始函数签名中提取默认值
        has_default = (
            p in sig.parameters
            and sig.parameters[p].default is not inspect.Parameter.empty
        )
        default_val = sig.parameters[p].default if has_default else None

        if prop.get("nullable"):
            # nullable 参数：若原始函数有默认值则继承，否则默认 None
            if has_default:
                param_list.append(f"{p}: {py_type} | None = {repr(default_val)}")
            else:
                param_list.append(f"{p}: {py_type} | None = None")
        elif json_type in type_map:
            if has_default:
                param_list.append(f"{p}: {py_type} = {repr(default_val)}")
            else:
                param_list.append(f"{p}: {py_type}")
        else:
            if has_default:
                param_list.append(f"{p} = {repr(default_val)}")
            else:
                param_list.append(f"{p}")

    # 添加 **_kwargs 以容忍 LLM 传入的多余参数（如 timeout 给 read_file）
    param_list.append("**_kwargs")

    args_dict_parts = [f"'{p}': {p}" for p in input_params]
    args_dict_str = "{" + ", ".join(args_dict_parts) + "}"

    # 检查原始函数是否支持内部注入参数
    has_check_abort = "check_abort" in sig.parameters
    has_session_id = "session_id" in sig.parameters
    has_runtime_config = "runtime_config" in sig.parameters
    has_capability = "capability" in sig.parameters

    forward_code = (
        f"def forward({', '.join(param_list)}) -> str:\n"
        f"    import threading as _thr\n"
        f"    _session_id = (\n"
        f"        _get_attr(self, '_injected_session_id', None)\n"
        f"        or current_session_context.get()\n"
        f"        or _thread_map.get(_thr.current_thread().ident)\n"
        f"    )\n"
        f"    _abort_scope_id = (\n"
        f"        _get_attr(self, '_injected_abort_scope_id', None)\n"
        f"        or current_session_context.get_abort_scope()\n"
        f"        or _abort_scope_map.get(_thr.current_thread().ident)\n"
        f"    )\n"
        f"    if _abort_scope_id and run_abort_manager.is_aborted(_abort_scope_id):\n"
        f"        return '{tool_name} 已被用户中止'\n"
        f"    def _check_abort():\n"
        f"        return bool(_abort_scope_id and run_abort_manager.is_aborted(_abort_scope_id))\n"
        f"    _call_kwargs = {args_dict_str}\n"
        f"    if _has_check_abort:\n"
        f"        _call_kwargs['check_abort'] = _check_abort\n"
        f"    return _invoke(self, forward_func, _tool_name, _call_kwargs, _kwargs, _session_id, has_session_id=_has_session_id, has_runtime_config=_has_runtime_config, has_capability=_has_capability, fallback_runtime_config=_runtime_config)"
    )
    forward_ns = {
        "forward_func": forward_func,
        "current_session_context": current_session_context,
        "run_abort_manager": run_abort_manager,
        "_get_attr": getattr,
        "_thread_map": _thread_session_map,
        "_abort_scope_map": _thread_abort_scope_map,
        "_runtime_config": runtime_config,
        "_invoke": _invoke_capability_bound_tool,
        "_tool_name": tool_name,
        "_has_check_abort": has_check_abort,
        "_has_session_id": has_session_id,
        "_has_runtime_config": has_runtime_config,
        "_has_capability": has_capability,
    }

    exec(forward_code, forward_ns)
    forward_method = forward_ns["forward"]

    class WrappedTool(Tool):
        # 跳过签名校验：forward 含 **_kwargs 以容忍 LLM 传入的多余参数
        skip_forward_signature_validation = True
        name = tool_json_schema["name"]
        description = tool_json_schema["description"]
        # 过滤掉内部参数
        inputs = {
            k: v.copy()
            for k, v in tool_json_schema["parameters"]["properties"].items()
            if k
            not in (
                "check_abort",
                "use_fallback",
                "session_id",
                "runtime_config",
                "capability",
            )
        }
        # 仅当原始函数支持 timeout 参数时才添加（保留原描述及已有 default，不编造默认值）
        if "timeout" in tool_json_schema["parameters"]["properties"]:
            if "timeout" not in inputs:
                inputs["timeout"] = tool_json_schema["parameters"]["properties"][
                    "timeout"
                ].copy()
        # 只对支持 start_line/end_line 的工具添加这些参数
        if "start_line" in tool_json_schema["parameters"]["properties"]:
            if "start_line" not in inputs:
                inputs["start_line"] = tool_json_schema["parameters"]["properties"][
                    "start_line"
                ].copy()
        if "end_line" in tool_json_schema["parameters"]["properties"]:
            if "end_line" not in inputs:
                inputs["end_line"] = tool_json_schema["parameters"]["properties"][
                    "end_line"
                ].copy()
        output_type = tool_json_schema["return"]["type"]
        forward = forward_method
        _fallback_runtime_config = runtime_config
        _is_wrapped_exec_command = tool_name == "exec_command"

    return WrappedTool()


# ============================================================
# 收集所有可用工具
# ============================================================


def _get_tools(
    mcp_servers: list | None = None,
    enable_wikipedia: bool = True,
    command_runtime_config=None,
) -> list:
    """构建工具列表

    Args:
        mcp_servers: MCP 服务器配置列表
        enable_wikipedia: 是否启用 Wikipedia 搜索
    """
    read_file_tool = _create_tool_wrapper(read_file, "read_file")
    write_file_tool = _create_tool_wrapper(write_file, "write_file")
    edit_file_tool = _create_tool_wrapper(edit_file, "edit_file")
    glob_tool = _create_tool_wrapper(glob_files, "glob")
    grep_tool = _create_tool_wrapper(grep_search, "grep")
    exec_command_tool = _create_tool_wrapper(
        exec_command,
        "exec_command",
        runtime_config=command_runtime_config,
    )
    check_process_tool = _create_tool_wrapper(check_process, "check_process")
    list_skills_tool = _create_tool_wrapper(list_skills, "list_skills")
    read_skill_tool = _create_tool_wrapper(read_skill, "read_skill")
    web_search_tool = _make_session_aware_wrapper(web_search, "web_search")
    web_fetch_tool = _make_session_aware_wrapper(web_fetch, "web_fetch")
    search_and_fetch_tool = _create_tool_wrapper(
        search_and_fetch_impl, "search_and_fetch"
    )

    tools = [
        read_file_tool,
        write_file_tool,
        edit_file_tool,
        glob_tool,
        grep_tool,
        exec_command_tool,
        check_process_tool,
        list_skills_tool,
        read_skill_tool,
        web_search_tool,
        web_fetch_tool,
        search_and_fetch_tool,
    ]

    if enable_wikipedia:
        wikipedia_search_and_fetch_tool = _create_tool_wrapper(
            wikipedia_search_and_fetch_impl, "wikipedia_search_and_fetch"
        )
        tools.append(wikipedia_search_and_fetch_tool)

    if mcp_servers:
        raise ValueError("Unmanaged MCP discovery is disabled; use an admitted MCP catalog selection")

    return tools


def get_tools_from_config(
    config: AppConfig,
    *,
    enable_selectable_wikipedia: bool = False,
) -> list:
    """从 AppConfig 构建工具列表"""
    from backend.security.environment_builder import CommandRuntimeConfig

    if enable_selectable_wikipedia:
        enable_wikipedia = True
    elif config.web_tools:
        enable_wikipedia = config.web_tools.enable_wikipedia
    else:
        enable_wikipedia = True

    return _get_tools(
        enable_wikipedia=enable_wikipedia,
        command_runtime_config=CommandRuntimeConfig.from_agent_config(config.agent),
    )


ALL_TOOLS = _get_tools()

PROFILE_TOOL_ALLOWLIST: dict[str, set[str] | None] = {
    "coordinator_1": set(),
    "coordinator_2": set(),
    "manager_agent": {
        "read_file",
        "search_and_fetch",
        "web_fetch",
        "grep",
        "glob",
        "list_skills",
        "read_skill",
        "dispatching_parallel_agent",
        "send_child_message",
    },
    "basic_agent": None,
    "explorer_agent": set(),
    "auditor_agent": set(),
}

LEGACY_RUNTIME_PROFILE_NAME = "basic_agent"
COORDINATOR_ROUTER_PROFILE_NAMES = {"coordinator_1"}
RUNTIME_COORDINATOR_ROUTER_NAMES = COORDINATOR_ROUTER_PROFILE_NAMES | {"coordinator_agent"}
COORDINATOR_CLI_SUPPRESSED_SOURCES = {"coordinator_1", "coordinator_agent"}


# Bound only inside the worker running a top-level task. smolagents appends
# its TaskStep before entering SmartToolCallingAgent._run_stream.
_task_context_block: contextvars.ContextVar[str] = contextvars.ContextVar(
    "_task_context_block", default="",
)


def _with_context(task: str, block: str) -> str:
    if not block:
        return task
    return task + "\n\n" + block if task else block


# ============================================================
# SmartToolCallingAgent — 智能工具调用 Agent
# ============================================================


class NativeCompactSourceError(ValueError):
    """Canonical native compact source cannot safely reconcile committed memory."""


def _native_prompt_execution_conflict(text: str) -> bool:
    """Check framework-owned instructions only, never canonical conversation data."""
    return any(marker in text for marker in (
        "<<TOOL_CALL>>", "<<END_TOOL_CALL>>", "<<SWITCH_AGENT>>", "Calling tools:", "调用工具:",
    )) or re.search(r"<tool_call>\s*\{", text) is not None


EXPLICIT_FINAL_ANSWER_PROFILES = frozenset({"manager_agent", "basic_agent"})


class SmartToolCallingAgent(ToolCallingAgent):
    """
    增强版 ToolCallingAgent：

    1. 对 manager_agent / basic_agent 暴露 final_answer 工具，要求显式调用 final_answer 才提交最终回复
    2. 当显式 final_answer 模式下的 Agent 未调用任何工具时，停留在最后一个 agentic step（不自动升级为 final_answer，也不空转重试）
    3. 系统提示与 API schema 按需过滤隐藏工具（如内部维基子工具，以及路由/直聊 profile 的 final_answer）
    """

    # 始终不暴露给 LLM 的内部工具名称集合。
    _BASE_HIDDEN_TOOL_NAMES = frozenset({
        "wikipedia_search",
        "wikipedia_fetch",
        "wikipedia_summary",
    })

    @property
    def _PROMPT_HIDDEN_TOOL_NAMES(self) -> frozenset[str]:
        if getattr(self, "_require_explicit_final_answer", True):
            return self._BASE_HIDDEN_TOOL_NAMES
        return self._BASE_HIDDEN_TOOL_NAMES | {"final_answer"}

    @property
    def _SCHEMA_HIDDEN_TOOL_NAMES(self) -> frozenset[str]:
        if getattr(self, "_require_explicit_final_answer", True):
            return self._BASE_HIDDEN_TOOL_NAMES
        return self._BASE_HIDDEN_TOOL_NAMES | {"final_answer"}

    def __init__(self, *args, **kwargs):
        self._tool_protocol = kwargs.pop("tool_protocol", "legacy_text")
        self._native_tool_protocol_prompt = kwargs.pop("native_tool_protocol_prompt", "")
        self._allowed_switch_targets = frozenset(kwargs.pop("allowed_switch_targets", ()))
        self._require_explicit_final_answer = bool(
            kwargs.pop("require_explicit_final_answer", True)
        )
        self._agent_python_executable = kwargs.pop("agent_python_executable", None)
        self._manager_agent_max_parallel_children = kwargs.pop(
            "manager_agent_max_parallel_children", None
        )
        self._cli_stream_source = kwargs.pop("cli_stream_source", "basic_agent")
        self._should_emit_cli_stream_chunk = kwargs.pop(
            "should_emit_cli_stream_chunk", None
        )
        self._tool_prompt_plan = kwargs.pop("tool_prompt_plan", None)
        self._mcp_gateway_instructions = kwargs.pop("mcp_gateway_instructions", DEFAULT_MCP_GATEWAY_INSTRUCTIONS)
        self._async_tool_enabled = bool(kwargs.pop("async_tool_enabled", True))
        self._async_tool_timeout_threshold_seconds = float(
            kwargs.pop("async_tool_timeout_threshold_seconds", 120.0)
        )
        mailbox_config = kwargs.pop("mailbox_config", None)
        self._mailbox_config = (
            mailbox_config
            if isinstance(mailbox_config, AgentMailboxConfig)
            else AgentMailboxConfig()
        )
        self._agent_runner = kwargs.pop("agent_runner", None)
        super().__init__(*args, **kwargs)
        from backend.agent.orchestrator import ToolOrchestrator

        self.orchestrator = ToolOrchestrator()
        # Per-run Rich Live handle, set by _run_basic_stream before agent.run()
        # and consumed by _step_stream. _step_stream must not create a local
        # fallback Live when this is None, otherwise Rich freezes one rendered
        # snapshot per step and duplicates terminal output.
        self._cli_live = None
        self._wrap_handoff_as_final_answer = False
        self._active_async_tool_manager: AsyncToolManager | None = None
        self._active_mailbox: AgentMailbox | None = None
        self._active_mailbox_endpoint: Endpoint | None = None
        self._assignments_pending_receipt: set[str] = set()
        self._assignment_receipt_recorded: set[str] = set()
        self._assignment_progress: dict[str, tuple[Any, str]] = {}
        self._dispatch_groups: dict[str, dict[str, Any]] = {}
        self._active_child_workers: dict[str, Any] = {}
        self._run_step_baseline: int = 0

    def _is_run_aborted(self) -> bool:
        if getattr(self, "interrupt_switch", False):
            return True
        mailbox = getattr(self, "_active_mailbox", None)
        if mailbox is not None and mailbox.closed_for_stop:
            return True
        session = getattr(self, "_agent_session", None)
        if session is not None:
            check_aborted = getattr(session, "check_aborted", None)
            if callable(check_aborted) and check_aborted():
                return True
            check_answer_now = getattr(session, "check_answer_now", None)
            if callable(check_answer_now) and check_answer_now():
                return True
            session_id = getattr(session, "session_id", None)
            if session_id and abort_manager.is_aborted(session_id):
                return True
        abort_scope_id = current_session_context.get_abort_scope()
        if abort_scope_id and run_abort_manager.is_aborted(abort_scope_id):
            return True
        async_manager = getattr(self, "_active_async_tool_manager", None)
        manager_scope_id = (
            getattr(async_manager, "abort_scope_id", None)
            if async_manager is not None
            else None
        )
        if manager_scope_id and run_abort_manager.is_aborted(manager_scope_id):
            return True
        return False

    def _resolve_async_tool_timeout(
        self,
        tool_name: str,
        tool_obj: Any,
        arguments: Any,
    ) -> float | None:
        if not getattr(self, "_async_tool_enabled", False):
            return None
        if not getattr(self, "_require_explicit_final_answer", False):
            return None
        if getattr(self, "_active_async_tool_manager", None) is None:
            return None
        if tool_obj is None:
            return None
        if tool_name in {
            "final_answer",
            "dispatching_parallel_agent",
            "send_child_message",
            "send_manager_message",
            "basic_agent",
            "switch_agent",
        }:
            return None
        if isinstance(tool_obj, MCPGatewayTool):
            return None
        tool_inputs = getattr(tool_obj, "inputs", None)
        if not isinstance(tool_inputs, dict) or "timeout" not in tool_inputs:
            return None
        if not isinstance(arguments, dict):
            return None
        if tool_name == "exec_command" and _looks_like_vision_desktop_command(
            arguments.get("command")
        ):
            return None

        raw_timeout = arguments.get("timeout")
        if raw_timeout is None:
            if tool_name == "exec_command":
                capability = getattr(tool_obj, "_injected_capability", None)
                if isinstance(capability, OperationCapability):
                    raw_timeout = capability.command_runtime_config().exec_timeout
                else:
                    fallback_cfg = getattr(tool_obj, "_fallback_runtime_config", None)
                    raw_timeout = (
                        getattr(fallback_cfg, "exec_timeout", None)
                        if fallback_cfg is not None
                        else None
                    )
                    if raw_timeout is None:
                        raw_timeout = 60
            else:
                timeout_spec = tool_inputs.get("timeout")
                raw_timeout = (
                    timeout_spec.get("default")
                    if isinstance(timeout_spec, dict)
                    else None
                )

        if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
            return None
        try:
            resolved = float(raw_timeout)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(resolved) or resolved <= 0:
            return None

        if getattr(tool_obj, "_is_wrapped_web_fetch", False) or getattr(
            tool_obj, "_is_wrapped_web_search", False
        ):
            resolved = max(1.0, min(120.0, resolved))

        threshold = float(
            getattr(self, "_async_tool_timeout_threshold_seconds", 120.0)
        )
        return resolved if resolved >= threshold else None

    def _preflight_async_tool_call(
        self,
        tool_name: str,
        tool_obj: Any,
        arguments: dict[str, Any],
    ) -> str | None:
        del tool_name
        internal_overrides = {
            "session_id",
            "capability",
            "runtime_config",
            "check_abort",
            "request_id",
            "crop_id",
            "binding_id",
        }.intersection(arguments)
        if internal_overrides:
            return _capability_denial(
                CapabilityError(
                    "internal_argument_override",
                    "model-supplied internal identity or authority is not allowed",
                )
            )

        if getattr(tool_obj, "_is_wrapped_exec_command", False):
            session_id = (
                getattr(tool_obj, "_injected_session_id", None)
                or current_session_context.get()
                or _thread_session_map.get(threading.current_thread().ident)
            )
            abort_scope_id = (
                getattr(tool_obj, "_injected_abort_scope_id", None)
                or current_session_context.get_abort_scope()
                or _thread_abort_scope_map.get(threading.current_thread().ident)
            )
            if abort_scope_id and run_abort_manager.is_aborted(abort_scope_id):
                return "exec_command 已被用户中止"
            capability = getattr(tool_obj, "_injected_capability", None)
            try:
                capability = require_capability(capability, "exec_command")
                if session_id not in {None, capability.session_id}:
                    raise CapabilityError(
                        "capability_session_mismatch",
                        "bound session identity does not match its capability",
                    )
            except CapabilityError as error:
                return _capability_denial(error)
            runtime_cfg = (
                capability.command_runtime_config()
                if isinstance(capability, OperationCapability)
                else getattr(tool_obj, "_fallback_runtime_config", None)
            )
            return preflight_exec_command(
                command=arguments.get("command"),
                timeout=arguments.get("timeout"),
                check_abort=lambda: bool(
                    abort_scope_id and run_abort_manager.is_aborted(abort_scope_id)
                ),
                session_id=(
                    capability.session_id
                    if isinstance(capability, OperationCapability)
                    else session_id
                ),
                runtime_config=runtime_cfg,
                capability=capability,
            )

        if getattr(tool_obj, "_is_wrapped_web_fetch", False):
            from backend.tools.web_tools import (
                _check_fetch_target_static_ssrf,
                _is_private_network_fetch_allowed,
            )

            try:
                _check_fetch_target_static_ssrf(
                    arguments.get("url"),
                    allow_private_network=_is_private_network_fetch_allowed(),
                )
            except Exception as exc:
                return f"Failed to fetch webpage: {str(exc)}"

        return None

    def _start_async_tool_call(self, call, tool_obj, timeout_seconds, turn_dispatch_id):
        error = self._preflight_async_tool_call(
            call.function.name, tool_obj, call.function.arguments
        )
        if error is not None:
            return None, error
        assert self._active_async_tool_manager is not None
        try:
            job = self._active_async_tool_manager.submit(
                call_id=call.id,
                tool_name=call.function.name,
                tool_obj=tool_obj,
                arguments=call.function.arguments,
                timeout_seconds=timeout_seconds,
                turn_dispatch_id=turn_dispatch_id,
            )
        except Exception as exc:
            return None, f"Failed to start background tool {call.function.name}: {exc}"
        return job, format_async_started_message(job)

    def _make_async_result_step(self, job: AsyncToolJob) -> AsyncToolResultStep:
        return AsyncToolResultStep(
            job_id=job.job_id,
            call_id=job.call_id,
            tool_name=job.tool_name,
            status=job.status,
            elapsed_seconds=job.elapsed_seconds,
            timeout_seconds=job.timeout_seconds,
            raw_observation=(
                "" if job.raw_observation is None else str(job.raw_observation)
            ),
            content=format_async_completed_message(job),
            timing=Timing(
                start_time=job.wall_started_at,
                end_time=job.wall_completed_at or time.time(),
            ),
        )

    def _reconcile_async_job_progress(
        self,
        job: AsyncToolJob,
        outputs: list[object],
    ) -> None:
        progress = job.orchestration
        job.orchestration = None
        if progress is not None:
            progress.statuses[job.call_id] = job.status
            outputs.append(
                progress.event(
                    "orchestration_update",
                    call_id=job.call_id,
                    status=job.status,
                    result_preview=job.raw_observation,
                    error=job.error,
                    duration_ms=job.elapsed_seconds * 1000,
                )
            )
            outputs.extend(progress.done_if_settled())

    def _commit_async_results(self, jobs: list[AsyncToolJob]) -> list:
        # Commit the whole drain before yielding. A Stop between two deliveries
        # must retain each terminal result in canonical history.
        baseline = getattr(self, "_run_step_baseline", 0)
        committed_job_keys = {
            (step.job_id, step.call_id)
            for step in self.memory.steps[baseline:]
            if isinstance(step, AsyncToolResultStep)
        }
        outputs = []
        for job in jobs:
            if not job.receipt_recorded:
                continue
            job_key = (job.job_id, job.call_id)
            if job_key in committed_job_keys:
                self._reconcile_async_job_progress(job, outputs)
                continue
            result_step = self._make_async_result_step(job)
            self.memory.steps.append(result_step)
            committed_job_keys.add(job_key)
            self._reconcile_async_job_progress(job, outputs)
            outputs.append(result_step)
        return outputs

    def _get_active_inbox(self) -> RunInbox | None:
        endpoint = getattr(self, "_active_mailbox_endpoint", None)
        if endpoint is not None:
            return endpoint.inbox
        async_manager = getattr(self, "_active_async_tool_manager", None)
        if async_manager is not None:
            return async_manager.inbox
        return None

    def _is_assignment_receipt_recorded(self, assignment_id: str | None) -> bool:
        if not assignment_id:
            return True
        recorded = getattr(self, "_assignment_receipt_recorded", None)
        if recorded and assignment_id in recorded:
            return True
        pending = getattr(self, "_assignments_pending_receipt", None)
        if pending and assignment_id in pending:
            return False
        workers = getattr(self, "_active_child_workers", None)
        if workers and assignment_id in workers:
            return False
        return True

    def _reconcile_manager_result_settlement(
        self,
        envelope: Envelope,
        outputs: list[object],
    ) -> None:
        """Update originating OrchestrationProgress and dispatch group once per assignment."""
        terminal_status = envelope.status or "failed"
        progress_entry = self._assignment_progress.pop(envelope.assignment_id, None)
        if progress_entry is not None:
            progress, orig_call_id = progress_entry
            progress.statuses[orig_call_id] = terminal_status
            update_fields: dict[str, Any] = {
                "call_id": orig_call_id,
                "status": terminal_status,
            }
            if terminal_status == "completed":
                update_fields["result_preview"] = envelope.body
            elif envelope.error:
                update_fields["error"] = envelope.error
            outputs.append(progress.event("orchestration_update", **update_fields))
            outputs.extend(progress.done_if_settled())

        dispatch_id = envelope.dispatch_id
        if dispatch_id:
            group = self._dispatch_groups.get(dispatch_id)
            if group is not None and envelope.assignment_id in group["pending_assignments"]:
                group["pending_assignments"].discard(envelope.assignment_id)
                group["status_counts"][terminal_status] = (
                    group["status_counts"].get(terminal_status, 0) + 1
                )
                if not group["pending_assignments"] and not group["completed_emitted"]:
                    group["completed_emitted"] = True
                    self._dispatch_groups.pop(dispatch_id, None)
                    dispatch_runner = group.get("dispatch_runner")
                    manager_session = group.get("manager_session")
                    if dispatch_runner is not None and manager_session is not None:
                        try:
                            dispatch_runner._append_manager_dispatch_timeline_event(
                                manager_session,
                                "manager_dispatch_completed",
                                dispatch_id=dispatch_id,
                                child_count=group["accepted_count"],
                                status_counts=dict(group["status_counts"]),
                            )
                        except Exception as exc:
                            logger.warning(
                                "manager_dispatch_completed projection failed dispatch_id=%s: %s",
                                dispatch_id,
                                exc,
                            )

    def _resolve_mailbox_message_context(
        self,
        mailbox: AgentMailbox,
        assignment_id: str,
    ) -> tuple[Any, "AgentSession | None", "ChildAgentRun | None", str, str, str]:
        """Resolve (runner, manager_session, child_run, child_run_id, child_name, orchestration_id)."""
        runner = getattr(self, "_agent_runner", None)
        info = mailbox.get_assignment_info(assignment_id)
        child_run = (
            info.child_run
            if info is not None and isinstance(info.child_run, ChildAgentRun)
            else None
        )
        if child_run is None:
            endpoint = getattr(self, "_active_mailbox_endpoint", None)
            if (
                endpoint is not None
                and isinstance(endpoint.owner, ChildAgentRun)
                and endpoint.assignment_id == assignment_id
            ):
                child_run = endpoint.owner
        if child_run is None:
            worker = getattr(self, "_active_child_workers", {}).get(assignment_id)
            if worker is not None and isinstance(
                getattr(worker, "child_run", None), ChildAgentRun
            ):
                child_run = worker.child_run

        manager_session: AgentSession | None = None
        if isinstance(mailbox.manager.owner, AgentSession):
            manager_session = mailbox.manager.owner
        elif (
            child_run is not None
            and runner is not None
            and hasattr(runner, "sessions")
        ):
            manager_session = runner.sessions.get(child_run.manager_session_id)
        elif (
            getattr(self, "_agent_session", None) is not None
            and not getattr(self._agent_session, "is_child_context", False)
        ):
            manager_session = self._agent_session

        child_run_id = child_run.child_run_id if child_run is not None else ""
        child_name = (
            child_run.child_name
            if child_run is not None
            else (info.child_id if info is not None else "")
        )
        orchestration_id = ""
        if child_run is not None and child_run.orchestration_id:
            orchestration_id = child_run.orchestration_id
        else:
            progress_entry = getattr(self, "_assignment_progress", {}).get(assignment_id)
            if progress_entry is not None:
                orchestration_id = str(
                    getattr(progress_entry[0], "orchestration_id", "") or ""
                )
        return (
            runner,
            manager_session,
            child_run,
            child_run_id,
            child_name,
            orchestration_id,
        )

    def _publish_committed_envelope_timeline(
        self,
        envelope: Envelope,
        *,
        is_manager: bool,
        endpoint: Endpoint | None,
        mailbox: AgentMailbox | None,
    ) -> None:
        """Publish point-to-point agent_message timeline updates after commit and ack."""
        if mailbox is None or endpoint is None:
            return
        if envelope.kind == "result":
            # Terminal reports stay on manager_child_agent_update & child terminal records.
            return

        if is_manager and envelope.kind in {"progress", "question"}:
            (
                runner,
                manager_session,
                _child_run,
                child_run_id,
                child_name,
                orchestration_id,
            ) = self._resolve_mailbox_message_context(mailbox, envelope.assignment_id)
            if runner is not None and manager_session is not None:
                runner._publish_manager_agent_message_event(
                    manager_session,
                    envelope,
                    delivery_state="delivered",
                    child_run_id=child_run_id,
                    child_name=child_name,
                    orchestration_id=orchestration_id,
                )
            return

        if (
            not is_manager
            and endpoint.role == "child"
            and envelope.kind in {"instruction", "reply"}
        ):
            (
                runner,
                manager_session,
                child_run,
                child_run_id,
                child_name,
                orchestration_id,
            ) = self._resolve_mailbox_message_context(mailbox, envelope.assignment_id)
            if runner is not None and child_run is not None:
                # Published on the child's own thread so it precedes child terminalization.
                runner._publish_child_agent_message_event(
                    child_run,
                    envelope,
                    delivery_state="delivered",
                    orchestration_id=orchestration_id,
                )
            if runner is not None and manager_session is not None:
                runner._publish_manager_agent_message_event(
                    manager_session,
                    envelope,
                    delivery_state="delivered",
                    child_run_id=child_run_id,
                    child_name=child_name,
                    orchestration_id=orchestration_id,
                )
            return

        if is_manager and envelope.kind == "delivery_failed":
            (
                runner,
                manager_session,
                _child_run,
                child_run_id,
                child_name,
                orchestration_id,
            ) = self._resolve_mailbox_message_context(mailbox, envelope.assignment_id)
            if runner is not None and manager_session is not None:
                for failed_id in envelope.failed_message_ids:
                    orig_env = mailbox.get_envelope(failed_id)
                    if orig_env is None:
                        continue
                    runner._publish_manager_agent_message_event(
                        manager_session,
                        orig_env,
                        delivery_state="delivery_failed",
                        child_run_id=child_run_id,
                        child_name=child_name,
                        orchestration_id=orchestration_id,
                        failure_reason=envelope.failure_reason,
                        failed_message_ids=envelope.failed_message_ids,
                    )

    def _commit_ready_items(
        self,
        items: tuple[ReadyItem, ...],
        *,
        terminal_only: bool = False,
    ) -> list[object]:
        """Commit claimed inbox items in exact receive seq order before yielding."""
        if not items:
            return []
        inbox = self._get_active_inbox()
        endpoint = getattr(self, "_active_mailbox_endpoint", None)
        mailbox = getattr(self, "_active_mailbox", None)
        is_manager = bool(
            endpoint is not None
            and mailbox is not None
            and endpoint.role == "manager"
        )

        # Reconcile BEFORE appending so retries after append-then-fault are
        # idempotent for both mailbox messages and async tool results.
        baseline = getattr(self, "_run_step_baseline", 0)
        committed_message_keys = {
            (step.envelope.assignment_id, step.envelope.message_id)
            for step in self.memory.steps[baseline:]
            if isinstance(step, AgentMessageStep)
        }
        committed_job_keys = {
            (step.job_id, step.call_id)
            for step in self.memory.steps[baseline:]
            if isinstance(step, AsyncToolResultStep)
        }

        last_manager_envelope_item: ReadyItem | None = None
        if is_manager:
            for item in items:
                payload = item.payload
                if not isinstance(payload, Envelope):
                    continue
                if terminal_only and payload.kind not in {"result", "delivery_failed"}:
                    continue
                if not self._is_assignment_receipt_recorded(payload.assignment_id):
                    continue
                if (payload.assignment_id, payload.message_id) in committed_message_keys:
                    continue
                last_manager_envelope_item = item

        outputs: list[object] = []
        for item in items:
            if item.kind == "tool_result" and isinstance(item.payload, AsyncToolJob):
                job = item.payload
                if not job.receipt_recorded:
                    continue
                job_key = (job.job_id, job.call_id)
                if job_key not in committed_job_keys:
                    outputs.extend(self._commit_async_results([job]))
                    committed_job_keys.add(job_key)
                else:
                    self._reconcile_async_job_progress(job, outputs)
                if inbox is not None:
                    inbox.ack(item.seq)
                continue

            if isinstance(item.payload, Envelope):
                envelope = item.payload
                if terminal_only and envelope.kind not in {"result", "delivery_failed"}:
                    if inbox is not None:
                        inbox.ack(item.seq)
                    continue
                if is_manager and not self._is_assignment_receipt_recorded(
                    envelope.assignment_id
                ):
                    continue
                msg_key = (envelope.assignment_id, envelope.message_id)
                if msg_key not in committed_message_keys:
                    cap = (
                        mailbox.snapshot()
                        if (
                            is_manager
                            and mailbox is not None
                            and item is last_manager_envelope_item
                        )
                        else None
                    )
                    text = format_notification(envelope, cap)
                    now = time.time()
                    msg_step = AgentMessageStep(
                        envelope=envelope,
                        content=text,
                        timing=Timing(start_time=now, end_time=now),
                        capacity_snapshot=cap,
                    )
                    self.memory.steps.append(msg_step)
                    committed_message_keys.add(msg_key)
                    if is_manager and envelope.kind == "result":
                        self._reconcile_manager_result_settlement(envelope, outputs)
                    outputs.append(msg_step)
                elif is_manager and envelope.kind == "result":
                    self._reconcile_manager_result_settlement(envelope, outputs)
                if inbox is not None:
                    inbox.ack(item.seq)
                self._publish_committed_envelope_timeline(
                    envelope,
                    is_manager=is_manager,
                    endpoint=endpoint,
                    mailbox=mailbox,
                )
                continue

            if inbox is not None:
                inbox.ack(item.seq)

        return outputs

    def _collect_ready(self, *, paused: bool, can_infer: bool) -> list[object]:
        inbox = self._get_active_inbox()
        if inbox is None:
            return []
        outputs = self._commit_ready_items(inbox.take_ready())
        if (
            paused
            and not outputs
            and can_infer
            and not self._is_run_aborted()
            and inbox.has_active_work()
        ):
            inbox.wait(check_abort=self._is_run_aborted)
            if self._is_run_aborted():
                return outputs
            outputs = self._commit_ready_items(inbox.take_ready())
        return outputs

    def _close_owned_mailbox(
        self,
        mailbox: AgentMailbox,
        *,
        cancel: bool = True,
    ) -> None:
        runner = getattr(self, "_agent_runner", None)
        if runner is not None and hasattr(runner, "_close_mailbox_run"):
            runner._close_mailbox_run(
                mailbox,
                workers=self._active_child_workers,
                cancel=cancel,
            )
            return
        mailbox.close_for_stop()
        for worker in list(self._active_child_workers.values()):
            worker.release_start_gate()
        for view in mailbox.active_assignments_snapshot():
            if view.phase == "reserved" and view.assignment_id not in self._active_child_workers:
                mailbox.rollback(view.assignment_id, count_as_rejected=False)
        current = threading.current_thread()
        for worker in list(self._active_child_workers.values()):
            thread = getattr(worker, "thread", None)
            if thread is not None and thread is not current and thread.is_alive():
                thread.join()

    def _run_stream(
        self,
        task: str,
        max_steps: int,
        images=None,
    ):
        from rich.text import Text
        from smolagents.agent_types import handle_agent_output_types
        from smolagents.agents import AgentGenerationError
        from smolagents.memory import PlanningStep
        from smolagents.monitoring import YELLOW_HEX
        from smolagents.utils import AgentError

        # Keep raw tasks intact for bootstrap matching, display and memory
        # retrieval. The block follows this step through handoff, Stop and
        # memory clearing, and is discarded with the step on rollback.
        block = _task_context_block.get()
        if block and self.memory.steps and isinstance(self.memory.steps[-1], TaskStep):
            self.memory.steps[-1]._turn_context_block = block

        session = getattr(self, "_agent_session", None)
        previous = getattr(self, "_wrap_handoff_as_final_answer", False)
        previous_async_manager = getattr(self, "_active_async_tool_manager", None)
        previous_mailbox = getattr(self, "_active_mailbox", None)
        previous_mailbox_endpoint = getattr(self, "_active_mailbox_endpoint", None)
        previous_session_mailbox = (
            getattr(session, "_active_mailbox", None) if session is not None else None
        )
        previous_assignments_pending = getattr(self, "_assignments_pending_receipt", set())
        previous_assignment_receipts = getattr(self, "_assignment_receipt_recorded", set())
        previous_assignment_progress = getattr(self, "_assignment_progress", {})
        previous_dispatch_groups = getattr(self, "_dispatch_groups", {})
        previous_child_workers = getattr(self, "_active_child_workers", {})
        previous_run_step_baseline = getattr(self, "_run_step_baseline", 0)

        self._wrap_handoff_as_final_answer = True
        self._assignments_pending_receipt = set()
        self._assignment_receipt_recorded = set()
        self._assignment_progress = {}
        self._dispatch_groups = {}
        self._active_child_workers = {}
        self._run_step_baseline = len(self.memory.steps)

        session_id = (
            getattr(session, "session_id", None)
            or current_session_context.get()
        )
        abort_scope_id = current_session_context.get_abort_scope()

        is_manager = (
            isinstance(self.tools, dict) and "dispatching_parallel_agent" in self.tools
        ) or (
            not isinstance(self.tools, dict)
            and any(
                getattr(tool, "name", None) == "dispatching_parallel_agent"
                for tool in self.tools
            )
        )
        child_endpoint = (
            getattr(session, "_active_child_mailbox_endpoint", None)
            if session is not None
            else None
        )

        owned_mailbox: AgentMailbox | None = None
        active_mailbox: AgentMailbox | None = None
        active_endpoint: Endpoint | None = None
        if is_manager:
            limit = self._manager_agent_max_parallel_children
            if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
                limit = 4
            owned_mailbox = AgentMailbox(
                owner=session if session is not None else self,
                run_id=abort_scope_id or uuid.uuid4().hex,
                limit=limit,
                config=self._mailbox_config,
            )
            active_mailbox = owned_mailbox
            active_endpoint = owned_mailbox.manager
            if session is not None:
                session._active_mailbox = owned_mailbox
        elif isinstance(child_endpoint, Endpoint):
            active_endpoint = child_endpoint
            active_mailbox = child_endpoint._mailbox

        self._active_mailbox = active_mailbox
        self._active_mailbox_endpoint = active_endpoint

        async_manager: AsyncToolManager | None = None
        if getattr(self, "_async_tool_enabled", False) and getattr(
            self, "_require_explicit_final_answer", False
        ):
            async_manager = AsyncToolManager(
                session_id=session_id,
                abort_scope_id=abort_scope_id,
                inbox=(active_endpoint.inbox if active_endpoint is not None else None),
            )
        self._active_async_tool_manager = async_manager
        try:
            self.step_number = 1
            returned_final_answer = False
            paused_without_tool_call = False
            final_answer = None
            action_step = None
            while (
                not returned_final_answer
                and not paused_without_tool_call
                and self.step_number <= max_steps
            ):
                if self.interrupt_switch or (
                    (async_manager is not None or active_endpoint is not None)
                    and self._is_run_aborted()
                ):
                    raise AgentError("Agent interrupted.", self.logger)

                if active_endpoint is not None or async_manager is not None:
                    pre_step_outputs = self._collect_ready(paused=False, can_infer=True)
                    if self._is_run_aborted():
                        self.interrupt_switch = True
                        raise AgentError("Agent interrupted.", self.logger)
                    if pre_step_outputs:
                        yield from pre_step_outputs

                if self.planning_interval is not None and (
                    self.step_number == 1
                    or (self.step_number - 1) % self.planning_interval == 0
                ):
                    planning_start_time = time.time()
                    planning_step = None
                    for element in self._generate_planning_step(
                        task,
                        is_first_step=len(self.memory.steps) == 1,
                        step=self.step_number,
                    ):
                        yield element
                        planning_step = element
                    assert isinstance(planning_step, PlanningStep)
                    planning_step.timing = Timing(
                        start_time=planning_start_time,
                        end_time=time.time(),
                    )
                    self._finalize_step(planning_step)
                    self.memory.steps.append(planning_step)

                action_step_start_time = time.time()
                action_step = ActionStep(
                    step_number=self.step_number,
                    timing=Timing(start_time=action_step_start_time),
                    observations_images=images,
                )
                self.logger.log_rule(f"Step {self.step_number}", level=LogLevel.INFO)
                validating_final_answer = False
                try:
                    for output in self._step_stream(action_step):
                        yield output
                        if isinstance(output, ActionOutput) and output.is_final_answer:
                            final_answer = output.output
                            self.logger.log(
                                Text(
                                    f"Final answer: {final_answer}",
                                    style=f"bold {YELLOW_HEX}",
                                ),
                                level=LogLevel.INFO,
                            )
                            if self.final_answer_checks:
                                validating_final_answer = True
                                self._validate_final_answer(final_answer)
                                validating_final_answer = False
                            returned_final_answer = True
                            action_step.is_final_answer = True
                    if getattr(action_step, "_paused_without_tool_call", False):
                        paused_without_tool_call = True
                except AgentGenerationError as e:
                    raise e
                except AgentError as e:
                    is_child_final_accepted = False
                    if (
                        active_endpoint is not None
                        and active_mailbox is not None
                        and active_endpoint.role == "child"
                        and active_endpoint.assignment_id is not None
                    ):
                        info = active_mailbox.get_assignment_info(
                            active_endpoint.assignment_id
                        )
                        is_child_final_accepted = bool(
                            info is not None and info.final_accepted
                        )
                    if is_child_final_accepted:
                        action_step.error = e
                        action_step.is_final_answer = False
                        returned_final_answer = False
                        raise
                    if validating_final_answer:
                        if (
                            active_endpoint is not None
                            and active_mailbox is not None
                            and active_endpoint.role == "manager"
                        ):
                            active_mailbox.reopen_after_final_failure(active_endpoint)
                        validation_msg = f"Final answer validation failed: {e}"
                        action_step.error = e
                        action_step.is_final_answer = False
                        returned_final_answer = False
                        action_step.observations = validation_msg
                        action_step._tool_feedback_contains_unsuccessful_result = True
                        if self.native_tool_protocol and action_step.tool_calls:
                            action_step.canonical_tool_results = [
                                CanonicalToolResult(
                                    action_step.tool_calls[0].id,
                                    "final_answer",
                                    validation_msg,
                                    "failed",
                                )
                            ]
                    else:
                        action_step.error = e
                except Exception as e:
                    if (
                        active_endpoint is not None
                        and active_mailbox is not None
                        and active_endpoint.role == "child"
                        and active_endpoint.assignment_id is not None
                    ):
                        info = active_mailbox.get_assignment_info(
                            active_endpoint.assignment_id
                        )
                        if info is not None and info.final_accepted:
                            action_step.error = e
                            action_step.is_final_answer = False
                            returned_final_answer = False
                    raise
                finally:
                    self._finalize_step(action_step)
                    self.memory.steps.append(action_step)
                    yield action_step
                    self.step_number += 1

                if (
                    (active_endpoint is not None or async_manager is not None)
                    and not returned_final_answer
                    and not self._is_run_aborted()
                ):
                    outputs = self._collect_ready(
                        paused=paused_without_tool_call,
                        can_infer=(self.step_number <= max_steps),
                    )
                    if self._is_run_aborted():
                        self.interrupt_switch = True
                        raise AgentError("Agent interrupted.", self.logger)
                    if outputs:
                        paused_without_tool_call = False
                        yield from outputs

            if owned_mailbox is not None:
                # Settle all owned children and local tools before closing the
                # stream, without starting another inference.
                self._close_owned_mailbox(
                    owned_mailbox,
                    cancel=not returned_final_answer,
                )
                owned_mailbox = None
                if async_manager is not None:
                    async_manager.cancel_and_join()
                    async_manager = None
                if active_endpoint is not None:
                    trailing = self._commit_ready_items(
                        active_endpoint.inbox.take_ready(),
                        terminal_only=True,
                    )
                    yield from trailing
            elif async_manager is not None:
                # Budget exhaustion can leave work in flight. Settle it before
                # closing the stream, without starting another inference.
                # For a direct child endpoint, only drain tool_result items so
                # undelivered downlink mail remains unacked for mailbox.settle().
                async_manager.cancel_and_join()
                if active_endpoint is not None:
                    trailing = self._commit_async_results(
                        async_manager.drain_completed()
                    )
                else:
                    trailing = self._commit_ready_items(
                        async_manager.inbox.take_ready(),
                        terminal_only=True,
                    )
                async_manager = None
                yield from trailing

            exhausted_without_report = (
                not returned_final_answer
                and self.step_number > max_steps
                and getattr(self, "_require_explicit_final_answer", False)
            )
            if paused_without_tool_call or exhausted_without_report:
                # Satisfy smolagents' non-streaming FinalAnswerStep invariant
                # while signaling streaming consumers to emit no final content.
                paused_step = FinalAnswerStep(None)
                setattr(paused_step, "_paused_without_tool_call", True)
                yield paused_step
                return

            if not returned_final_answer and self.step_number == max_steps + 1:
                final_answer = self._handle_max_steps_reached(task)
                yield action_step
            yield FinalAnswerStep(handle_agent_output_types(final_answer))
        finally:
            try:
                if owned_mailbox is not None:
                    self._close_owned_mailbox(owned_mailbox, cancel=True)
                    owned_mailbox = None
                    if async_manager is not None:
                        async_manager.cancel_and_join()
                        async_manager = None
                    if active_endpoint is not None:
                        self._commit_ready_items(
                            active_endpoint.inbox.take_ready(),
                            terminal_only=True,
                        )
                elif async_manager is not None:
                    async_manager.cancel_and_join()
                    if active_endpoint is not None:
                        self._commit_async_results(
                            async_manager.drain_completed()
                        )
                    else:
                        self._commit_ready_items(
                            async_manager.inbox.take_ready(),
                            terminal_only=True,
                        )
                    async_manager = None
            finally:
                self._active_mailbox = previous_mailbox
                self._active_mailbox_endpoint = previous_mailbox_endpoint
                if (
                    session is not None
                    and getattr(session, "_active_mailbox", None) is active_mailbox
                ):
                    session._active_mailbox = previous_session_mailbox
                self._active_async_tool_manager = previous_async_manager
                self._assignments_pending_receipt = previous_assignments_pending
                self._assignment_receipt_recorded = previous_assignment_receipts
                self._assignment_progress = previous_assignment_progress
                self._dispatch_groups = previous_dispatch_groups
                self._active_child_workers = previous_child_workers
                self._run_step_baseline = previous_run_step_baseline
                self._wrap_handoff_as_final_answer = previous

    def _handle_max_steps_reached(self, task: str):
        session = getattr(self, "_agent_session", None)
        session_id = getattr(session, "session_id", None) if session is not None else None
        if (
            self.interrupt_switch
            or (session is not None and session.check_aborted())
            or (session_id is not None and abort_manager.is_aborted(session_id))
        ):
            from smolagents.utils import AgentError

            raise AgentError("Agent interrupted.", self.logger)
        return super()._handle_max_steps_reached(task)

    @property
    def native_tool_protocol(self) -> bool:
        return getattr(getattr(self, "_agent_session", None), "tool_protocol",
                       getattr(self, "_tool_protocol", "legacy_text")) == "qwen35-native"

    @property
    def tools_and_managed_agents(self):
        """返回 schema 可见工具 + managed agents，用于 model.__call__。"""
        visible = [
            t
            for t in self.tools.values()
            if getattr(t, "name", None) not in self._SCHEMA_HIDDEN_TOOL_NAMES
        ]
        schemas = visible + list(self.managed_agents.values())
        if self.native_tool_protocol and getattr(self, "_allowed_switch_targets", ()):
            schemas.append(build_switch_agent_schema(self._allowed_switch_targets))
        return schemas

    def initialize_system_prompt(self) -> str:
        """覆写系统提示渲染：使用独立的 prompt 可见工具集合。"""
        prompt_visible_tools = {
            name: t
            for name, t in self.tools.items()
            if name not in self._PROMPT_HIDDEN_TOOL_NAMES and not isinstance(t, MCPGatewayTool)
        }
        agent_python_executable = (
            getattr(self, "_agent_python_executable", None) or "~/.agent/bin/python"
        )
        try:
            resolved_python_path = EnvironmentBuilder._expand_absolute(
                agent_python_executable, "python_executable"
            )
        except Exception:
            resolved_python_path = Path(agent_python_executable).expanduser()
        agent_python_resolved_executable = str(resolved_python_path)
        agent_python_bin_dir = str(resolved_python_path.parent)
        agent_python_venv_dir = str(resolved_python_path.parent.parent)
        plan = getattr(self, "_tool_prompt_plan", None)
        selected_names = set(getattr(plan, "tool_names", ()))
        selected_tools = (
            {
                name: tool
                for name, tool in prompt_visible_tools.items()
                if name in selected_names
            }
            if plan is not None
            else prompt_visible_tools
        )
        try:
            system_prompt = populate_template(
                self.prompt_templates["system_prompt"],
                variables={
                    "tools": prompt_visible_tools,
                    "prompt_visible_tools": prompt_visible_tools,
                    "managed_agents": self.managed_agents,
                    "custom_instructions": self.instructions,
                    "agent_python_executable": agent_python_executable,
                    "agent_python_resolved_executable": agent_python_resolved_executable,
                    "agent_python_bin_dir": agent_python_bin_dir,
                    "agent_python_venv_dir": agent_python_venv_dir,
                    "manager_agent_max_parallel_children": getattr(
                        self, "_manager_agent_max_parallel_children", 4
                    ),
                    # These explicit slots are intentionally separate from the
                    # dynamic tool listing so prompt provenance remains auditable.
                    "native_tool_protocol_prompt": (
                        getattr(self, "_native_tool_protocol_prompt", "")
                        if self.native_tool_protocol
                        else ""
                    ),
                    "business_tool_protocol": getattr(plan, "business_tool_protocol", ""),
                    "selected_tool_prompt_modules": getattr(plan, "tool_modules", ()),
                    "selected_combination_prompt_modules": getattr(plan, "combination_modules", ()),
                    "selected_business_tools": selected_tools,
                    "async_tool_enabled": bool(getattr(self, "_async_tool_enabled", True)),
                    "async_tool_timeout_threshold_seconds": format_timeout_seconds(
                        getattr(self, "_async_tool_timeout_threshold_seconds", 120.0)
                    ),
                },
            )
        except Exception as exc:
            raise AgentToolConfigurationError(
                "tool_prompt_render_failed",
                f"failed to render selected business tool prompt: {exc}",
            ) from exc

        gateways = [tool for tool in self.tools.values() if isinstance(tool, MCPGatewayTool)]
        if gateways:
            system_prompt += "\n\n" + getattr(
                self, "_mcp_gateway_instructions", DEFAULT_MCP_GATEWAY_INSTRUCTIONS
            )
            if not self.native_tool_protocol:
                # Only repository-owned fixed schemas enter the legacy prefix.
                system_prompt += "\nFixed MCP gateway definitions:\n" + json.dumps(
                    [tool.mcp_gateway_schema for tool in gateways],
                    ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                )
                system_prompt += (
                    "\nInvoke a gateway with the legacy framed protocol: a physical line starting "
                    "exactly <<TOOL_CALL>>, then a strict JSON object with exactly name and arguments, "
                    "then a physical line starting exactly <<END_TOOL_CALL>>. arguments must be an "
                    "object. Independent calls may share a frame as separate JSON objects. "
                    "Use real newlines, close every frame, and do not wrap real calls in Markdown fences. "
                    "Read the returned observations before dependent work."
                )

        if self.native_tool_protocol and _native_prompt_execution_conflict(system_prompt):
            raise AgentToolConfigurationError("tool_prompt_render_failed", "native prompt contains incompatible legacy execution syntax")

        if plan is not None:
            # Prompt/schema symmetry is a hard contract.  Fail closed rather
            # than deleting matching lines and possibly hiding unrelated rules.
            for business_name in _business_tool_names_in_text(system_prompt):
                if business_name in selected_names:
                    continue
                raise AgentToolConfigurationError(
                    "tool_prompt_render_failed",
                    f"unselected business tool {business_name!r} leaked into rendered prompt",
                )
        return system_prompt

    def execute_tool_call(self, tool_name: str, arguments: dict[str, str] | str) -> Any:
        if tool_name not in self.tools and tool_name not in self.managed_agents:
            from smolagents.agents import AgentToolExecutionError

            hidden_names = self._PROMPT_HIDDEN_TOOL_NAMES | self._SCHEMA_HIDDEN_TOOL_NAMES
            visible_names = [
                name
                for name in (*self.tools.keys(), *self.managed_agents.keys())
                if name not in hidden_names
            ]
            raise AgentToolExecutionError(
                f"Unknown tool {tool_name}, should be one of: {', '.join(visible_names)}.",
                self.logger,
            )
        return super().execute_tool_call(tool_name, arguments)

    def _normalize_tool_call(self, tool_call):
        """Normalize JSON arguments without inventing hidden tool aliases."""
        name = getattr(tool_call.function, "name", "")
        args = tool_call.function.arguments
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError:
                args = {"command": args}
        if not isinstance(args, dict):
            args = {}

        normalized_args = dict(args)

        tool_call.function.arguments = normalized_args
        return tool_call

    def write_memory_to_messages(
        self,
        summary_mode: bool = False,
        *,
        computer_use_history_stage=AUTO_PROJECTION,
        consume_tool_images: bool = True,
        committed_results_only: bool = False,
        task_projection: tuple[TaskStep, str] | None = None,
        task_projections: dict[int, str] | None = None,
    ) -> list[ChatMessage]:
        """Serialize canonical memory while preserving trusted tool observations.

        smolagents 图片有两个来源：
          1. TaskStep.task_images —— 用户在本轮上传的图片，to_messages() 每次都包含
          2. ActionStep.observations_images —— smolagents _run_stream 把本次 run()
             的 images 参数复制到每个 ActionStep（L573），永远是任务级别的图片副本，
             不是工具返回的图片（真正的工具产出图片走 AgentImage/state 路径）。

        TaskStep messages and every ActionStep tool call/observation are rendered
        canonically in their original order for stable prefixes. Unmarked
        ActionStep images remain treated as duplicated task images. Images
        issued by the verified computer-use runtime are retained at their
        ActionStep, subject only to the staged latest-only projection.

        用户图片的正确位置：始终在对应 TaskStep 的 USER 消息中。序列化过程
        不删除历史任务图片；provider preparation 负责确定性地编码为 image_url。
        """
        from copy import copy

        messages = self.memory.system_prompt.to_messages(summary_mode=summary_mode)
        steps = self.memory.steps

        # 找出最后一个 TaskStep 的索引（代表当前任务）
        last_task_idx = max(
            (i for i, s in enumerate(steps) if isinstance(s, TaskStep)),
            default=-1,
        )

        # ── 诊断日志：记录 memory steps 状态 ──
        task_steps_info = []
        for i, s in enumerate(steps):
            if isinstance(s, TaskStep):
                has_imgs = s.task_images is not None and len(s.task_images) > 0
                task_steps_info.append(f"TaskStep[{i}](images={has_imgs})")
        logger.info(
            f"[CYCLE-DIAG] write_memory_to_messages: "
            f"total_steps={len(steps)}, last_task_idx={last_task_idx}, "
            f"task_steps={task_steps_info}"
        )

        def _normalize_tool_call_arguments(arguments):
            if isinstance(arguments, str):
                try:
                    return json.loads(arguments)
                except json.JSONDecodeError:
                    return arguments
            return arguments

        def _tool_call_protocol_text(tool_calls) -> str | None:
            if not tool_calls:
                return None

            calls: list[TextToolCall] = []
            for tool_call in tool_calls:
                name = getattr(tool_call, "name", None)
                arguments = getattr(tool_call, "arguments", None)
                if name is None and hasattr(tool_call, "function"):
                    function = getattr(tool_call, "function")
                    name = getattr(function, "name", "")
                    arguments = getattr(function, "arguments", None)
                normalized_arguments = _normalize_tool_call_arguments(arguments)
                if not isinstance(normalized_arguments, dict):
                    raise ValueError(
                        f"Tool call {name!r} arguments must be a JSON object"
                    )
                calls.append(
                    TextToolCall(
                        name=name or "",
                        arguments=normalized_arguments,
                    )
                )
            return format_tool_call_sequence(calls)

        def _normalize_model_output_text(model_output) -> str:
            if isinstance(model_output, str):
                return model_output.strip()

            if isinstance(model_output, list):
                text_parts = []
                for item in model_output:
                    if isinstance(item, dict) and item.get("type") == "text":
                        text_parts.append(str(item.get("text", "")))
                joined = "\n".join(part for part in text_parts if part)
                if joined:
                    return joined.strip()

            return str(model_output).strip()

        def _append_live_action_step_messages(
            step: ActionStep,
            observation_projection=None,
        ) -> None:
            if self.native_tool_protocol:
                from backend.llm_service import Message
                calls = [call_to_dict(c) for c in (step.tool_calls or ())]
                content = getattr(step, "canonical_visible_content", step.model_output) or ""
                reasoning = getattr(step, "canonical_reasoning_content", None)
                if calls or content or reasoning:
                    messages.append(Message(role="assistant", content=content,
                        tool_calls=calls or None, reasoning_content=reasoning))
                records = projected_tool_results(step)
                if records is None and calls and committed_results_only and step.observations is None and step.error is None:
                    records = []
                if records is None and calls:
                    if len(calls) != 1:
                        raise ValueError("Native multi-call memory requires typed per-call results")
                    # The ordinary parent single-call execution has one exact observation.
                    observation = projected_observations(step)
                    if observation is None and step.error is not None:
                        observation = str(step.error)
                    records = [CanonicalToolResult(calls[0]["id"], calls[0]["function"]["name"],
                               observation or "", "failed" if step.error else "completed")]
                for result in (records or ()):
                    messages.append(Message(role="tool", content=result.content,
                        name=result.name, tool_call_id=result.call_id))
                if observation_projection is not None:
                    kind, value = observation_projection
                    projected = ([{"type": "image", "image": image} for image in value]
                                 if kind == "images" else [{"type": "text", "text": value}])
                    messages.append(Message(role="user", content=projected))
                if step.error is not None and not calls:
                    messages.append(Message(role="user", content="Internal server feedback: " + str(step.error)))
                return

            if step.model_output is not None and not summary_mode:
                messages.append(
                    ChatMessage(
                        role=MessageRole.ASSISTANT,
                        content=[
                            {
                                "type": "text",
                                "text": _normalize_model_output_text(
                                    step.model_output
                                ),
                            }
                        ],
                    )
                )

            tool_call_text = _tool_call_protocol_text(step.tool_calls)
            if tool_call_text is not None:
                messages.append(
                    ChatMessage(
                        role=MessageRole.TOOL_CALL,
                        content=[
                            {
                                "type": "text",
                                "text": tool_call_text,
                            }
                        ],
                    )
                )

            if observation_projection is not None:
                projection_kind, projection_value = observation_projection
                if projection_kind == "images":
                    content = [
                        {"type": "image", "image": image}
                        for image in projection_value
                    ]
                else:
                    content = [{"type": "text", "text": projection_value}]
                messages.append(ChatMessage(role=MessageRole.USER, content=content))

            if step.observations is not None:
                messages.append(
                    ChatMessage(
                        role=MessageRole.TOOL_RESPONSE,
                        content=[
                            {
                                "type": "text",
                                "text": f"Observation:\n{projected_observations(step)}",
                            }
                        ],
                    )
                )

            if step.error is not None:
                error_message = (
                    "Error:\n"
                    + str(step.error)
                    + "\nNow let's retry: take care not to repeat previous errors! If you have retried several times, try a completely different approach.\n"
                )
                message_content = (
                    f"Call id: {step.tool_calls[0].id}\n"
                    if step.tool_calls
                    else ""
                )
                message_content += error_message
                messages.append(
                    ChatMessage(
                        role=MessageRole.TOOL_RESPONSE,
                        content=[
                            {
                                "type": "text",
                                "text": message_content,
                            }
                        ],
                    )
                )

        for memory_step in steps:
            if isinstance(memory_step, TaskStep):
                projected_task = None
                if task_projection is not None and memory_step is task_projection[0]:
                    projected_task = task_projection[1]
                elif task_projections is not None and id(memory_step) in task_projections:
                    projected_task = task_projections[id(memory_step)]
                block = getattr(memory_step, "_turn_context_block", "")
                if projected_task is not None or block:
                    memory_step = copy(memory_step)
                    task = projected_task if projected_task is not None else memory_step.task
                    memory_step.task = _with_context(task, block)
                if self.native_tool_protocol and getattr(memory_step, "canonical_routing_tail", False):
                    from backend.llm_service import Message
                    content = [{"type": "image", "image": image} for image in (memory_step.task_images or ())]
                    placeholder = getattr(memory_step, "historical_image_placeholder", "")
                    if placeholder:
                        content.append({"type": "text", "text": placeholder})
                    content.append({"type": "text", "text": memory_step.task})
                    messages.append(Message(role="user", content=content))
                else:
                    messages.extend(memory_step.to_messages(summary_mode=summary_mode))
            elif isinstance(memory_step, ActionStep):
                observation_projection = projected_action_observation(
                    getattr(self, "_agent_session", None),
                    memory_step,
                    stage=computer_use_history_stage,
                )
                stripped = copy(memory_step)
                # 注意：不能 strip tool_calls！
                # 如果 tool_calls 被设为 None，ActionStep.to_messages() 不会生成
                # TOOL_CALL 消息，导致 observations 变成孤立的 TOOL_RESPONSE，
                # 破坏 action→observation 配对，使模型在多轮对话中"发疯"。
                # Unmarked images are task-image copies and remain stripped.
                # Trusted computer-use images are serialized explicitly above.
                stripped.observations_images = None
                _append_live_action_step_messages(
                    stripped,
                    observation_projection,
                )
            elif isinstance(memory_step, AsyncToolResultStep):
                text = projected_async_result_content(memory_step)
                if self.native_tool_protocol:
                    from backend.llm_service import Message

                    messages.append(Message(role="user", content=text))
                else:
                    messages.append(
                        ChatMessage(
                            role=MessageRole.TOOL_RESPONSE,
                            content=[{"type": "text", "text": f"Observation:\n{text}"}],
                        )
                    )
            elif isinstance(memory_step, AgentMessageStep):
                text = projected_agent_message(memory_step)
                if self.native_tool_protocol:
                    from backend.llm_service import Message

                    messages.append(Message(role="user", content=text))
                else:
                    messages.append(
                        ChatMessage(
                            role=MessageRole.TOOL_RESPONSE,
                            content=[{"type": "text", "text": f"Observation:\n{text}"}],
                        )
                    )
            else:
                messages.extend(memory_step.to_messages(summary_mode=summary_mode))

        # ── 注入工具加载的图片（从文件 IPC 读取） ──
        session_id = current_session_context.get()
        tool_images = _read_and_consume_tool_images(
            session_id,
            capability=getattr(self, "_operation_capability", None),
        ) if consume_tool_images else []
        if tool_images:
            image_content = []
            for img in tool_images:
                image_content.append({"type": "image", "image": img})
            image_content.append(
                {
                    "type": "text",
                    "text": "[工具加载的图片已注入，请直接分析这些图片内容]",
                }
            )
            messages.append(
                ChatMessage(
                    role=MessageRole.USER,
                    content=image_content,
                )
            )
            logger.info(
                f"write_memory_to_messages: 注入 {len(tool_images)} 张工具加载图片"
            )

        return messages

    def _promote_computer_use_attachment(self, tool_output, memory_step) -> None:
        """Attach a verified computer-use observation to the current action."""
        attachment = getattr(tool_output, "attachment", None)
        if attachment is None:
            return

        from backend.agent.computer_use_history import (
            mark_computer_use_observation,
            stage_computer_use_history_omission,
        )
        from backend.computer_use.executable_protocol import (
            VisionDesktopCommandResult,
            is_trusted_observation_attachment,
        )

        if not isinstance(tool_output, VisionDesktopCommandResult):
            raise ValueError("untrusted executable result type")
        if not is_trusted_observation_attachment(attachment):
            raise ValueError("untrusted observation provenance")
        session = getattr(self, "_agent_session", None)
        context_id = getattr(session, "session_id", None)
        if not isinstance(context_id, str) or not context_id:
            raise ValueError("missing Agent context identity")
        image = mark_computer_use_observation(
            attachment.image,
            context_id=context_id,
            observation_id=attachment.observation_id,
            geometry_version=attachment.geometry_version,
        )
        current_images = list(memory_step.observations_images or [])
        current_images.append(image)
        memory_step.observations_images = current_images
        # smolagents appends the current ActionStep only after tool processing
        # returns. Include it now so the next accepted provider request can
        # commit the exact candidate after the step is canonical memory.
        stage_computer_use_history_omission(session, pending_step=memory_step)

    def _record_calibration_decision(self, request_id, tool_calls) -> None:
        """Record a parsed Agent decision only for an explicitly armed session."""
        session = getattr(self, "_agent_session", None)
        sink = getattr(session, "computer_use_calibration_evidence", None)
        if (sink is None or not request_id or getattr(session, "is_child_context", False)
                or getattr(sink, "session_id", None) != getattr(session, "session_id", None)):
            return
        try:
            calls = [{"name": call.function.name,
                      "arguments": call.function.arguments} for call in tool_calls]
            sink.record_decision(request_id, session.session_id, calls)
        except Exception as exc:
            logger.warning("computer-use calibration decision capture failed: %s", exc)

    def _handoff_limit_reached(self) -> bool:
        session = getattr(self, "_agent_session", None)
        return bool(
            session is not None
            and getattr(session, "turn_switch_count", 0)
            >= getattr(session, "max_agent_switches_per_turn", 2)
        )

    def _retain_native_output(self, memory_step, raw_content: str) -> None:
        memory_step.raw_model_output = raw_content
        memory_step.canonical_visible_content = native_control_prose(raw_content)
        memory_step.model_output = memory_step.canonical_visible_content
        message = memory_step.model_output_message
        if message is not None:
            message.content = memory_step.canonical_visible_content

    def _execute_control_mail_call(self, call) -> Any:
        from backend.agent.orchestrator import ToolResult

        name = call.function.name
        args = call.function.arguments
        if not isinstance(args, dict):
            receipt = SendReceipt(
                status="invalid_message",
                error="arguments must be a JSON object",
            )
            rendered = format_send_receipt(receipt)
            return ToolResult(call.id, name, "failed", output=rendered, error=receipt.error)

        mailbox = getattr(self, "_active_mailbox", None)
        endpoint = getattr(self, "_active_mailbox_endpoint", None)
        session = getattr(self, "_agent_session", None)
        if mailbox is None or endpoint is None or endpoint._mailbox is not mailbox:
            receipt = SendReceipt(
                status="invalid_target",
                error="mailbox endpoint is not bound",
            )
            rendered = format_send_receipt(receipt)
            return ToolResult(call.id, name, "failed", output=rendered, error=receipt.error)

        step_number = int(getattr(self, "step_number", 0))
        if name == "send_child_message":
            if endpoint.role != "manager" or endpoint is not mailbox.manager:
                receipt = SendReceipt(
                    status="invalid_target",
                    error="send_child_message requires a bound manager endpoint",
                )
                rendered = format_send_receipt(receipt)
                return ToolResult(call.id, name, "failed", output=rendered, error=receipt.error)
            if session is not None and (
                getattr(session, "is_child_context", False)
                or (endpoint.owner is not session and endpoint.owner is not self)
            ):
                receipt = SendReceipt(
                    status="invalid_target",
                    error="manager session does not match bound mailbox endpoint",
                )
                rendered = format_send_receipt(receipt)
                return ToolResult(call.id, name, "failed", output=rendered, error=receipt.error)
            extra_keys = set(args) - {"assignment_id", "message", "reply_to"}
            if extra_keys or "assignment_id" not in args or "message" not in args:
                receipt = SendReceipt(
                    status="invalid_message",
                    error="send_child_message requires assignment_id and message (optional reply_to)",
                )
                rendered = format_send_receipt(receipt)
                return ToolResult(call.id, name, "failed", output=rendered, error=receipt.error)
            assignment_id = args.get("assignment_id")
            message = args.get("message")
            reply_to = args.get("reply_to")
            kind = "reply" if reply_to is not None else "instruction"
            receipt = mailbox.send(
                endpoint,
                assignment_id,
                kind,
                message,
                send_key=(mailbox.run_id, step_number, call.id),
                reply_to=reply_to,
            )
        elif name == "send_manager_message":
            if endpoint.role != "child" or not endpoint.assignment_id:
                receipt = SendReceipt(
                    status="invalid_target",
                    error="send_manager_message requires a bound direct-child endpoint",
                )
                rendered = format_send_receipt(receipt)
                return ToolResult(call.id, name, "failed", output=rendered, error=receipt.error)
            if session is not None and (
                not getattr(session, "is_child_context", False)
                or (
                    isinstance(endpoint.owner, ChildAgentRun)
                    and endpoint.owner.child_session_identity is not None
                    and endpoint.owner.child_session_identity is not session
                )
            ):
                receipt = SendReceipt(
                    status="invalid_target",
                    error="child session does not match bound mailbox endpoint",
                )
                rendered = format_send_receipt(receipt)
                return ToolResult(call.id, name, "failed", output=rendered, error=receipt.error)
            if set(args) != {"kind", "message"}:
                receipt = SendReceipt(
                    status="invalid_message",
                    error="send_manager_message requires exactly kind and message",
                )
                rendered = format_send_receipt(receipt)
                return ToolResult(call.id, name, "failed", output=rendered, error=receipt.error)
            kind = args.get("kind")
            message = args.get("message")
            receipt = mailbox.send(
                endpoint,
                endpoint.assignment_id,
                kind,
                message,
                send_key=(mailbox.run_id, step_number, call.id),
            )
        else:
            receipt = SendReceipt(
                status="invalid_message",
                error=f"unsupported control mail tool: {name}",
            )

        rendered = format_send_receipt(receipt)
        if receipt.status == "queued":
            if receipt.message_id:
                envelope = mailbox.get_envelope(receipt.message_id)
                if envelope is not None:
                    (
                        runner,
                        manager_session,
                        child_run,
                        child_run_id,
                        child_name,
                        orchestration_id,
                    ) = self._resolve_mailbox_message_context(
                        mailbox, envelope.assignment_id
                    )
                    if name == "send_child_message":
                        if runner is not None and manager_session is not None:
                            runner._publish_manager_agent_message_event(
                                manager_session,
                                envelope,
                                delivery_state="queued",
                                child_run_id=child_run_id,
                                child_name=child_name,
                                orchestration_id=orchestration_id,
                            )
                    elif name == "send_manager_message":
                        if runner is not None and child_run is not None:
                            runner._publish_child_agent_message_event(
                                child_run,
                                envelope,
                                delivery_state="queued",
                                orchestration_id=orchestration_id,
                            )
            return ToolResult(call.id, name, "completed", output=rendered)
        return ToolResult(
            call.id,
            name,
            "failed",
            output=rendered,
            error=receipt.error or receipt.status,
        )

    def _process_dispatch_stage(
        self,
        dispatch_calls: list,
        turn_dispatch_id: str,
        progress: Any,
        tools_dict: dict[str, Any],
    ) -> tuple[list[Any], list[dict[str, Any]], list[str], dict[str, Any] | None]:
        from backend.agent.orchestrator import ToolResult

        dispatch_name = "dispatching_parallel_agent"
        dispatch_tool = tools_dict.get(dispatch_name)
        tool_manager_session = getattr(dispatch_tool, "_manager_session", None)
        agent_session = getattr(self, "_agent_session", None)
        manager_session = (
            tool_manager_session if tool_manager_session is not None else agent_session
        )
        dispatch_runner = (
            getattr(dispatch_tool, "_runner", None)
            or getattr(self, "_agent_runner", None)
        )
        mailbox = getattr(self, "_active_mailbox", None)
        endpoint = getattr(self, "_active_mailbox_endpoint", None)

        binding_valid = (
            mailbox is not None
            and endpoint is not None
            and endpoint is mailbox.manager
            and endpoint.role == "manager"
            and dispatch_runner is not None
            and manager_session is not None
            and not getattr(manager_session, "is_child_context", False)
            and (
                tool_manager_session is None
                or agent_session is None
                or tool_manager_session is agent_session
            )
            and (
                endpoint.owner is manager_session
                or (agent_session is None and endpoint.owner is self)
            )
        )

        if not binding_valid:
            failed_results: list[ToolResult] = []
            failed_events: list[dict[str, Any]] = []
            for call in dispatch_calls:
                args = call.function.arguments
                raw_child_id = (
                    args.get("child_id", "<invalid>")
                    if isinstance(args, dict)
                    else "<invalid>"
                )
                res = Reservation(
                    dispatch_id=turn_dispatch_id,
                    call_id=call.id,
                    child_id=str(raw_child_id),
                    assignment_id=None,
                    status="rejected",
                    reason="unbound_manager_mailbox",
                )
                receipt_text = format_receipt(res, None)
                failed_results.append(
                    ToolResult(
                        call.id,
                        dispatch_name,
                        "failed",
                        output=receipt_text,
                        error=res.reason,
                    )
                )
                failed_events.append(
                    progress.event(
                        "orchestration_update",
                        call_id=call.id,
                        status="failed",
                        error=res.reason,
                    )
                )
            return failed_results, failed_events, [], None

        assert mailbox is not None
        assert dispatch_runner is not None
        assert manager_session is not None

        raw_child_id_counts: dict[str, int] = {}
        for call in dispatch_calls:
            args = call.function.arguments
            if isinstance(args, dict):
                raw_cid = args.get("child_id")
                if isinstance(raw_cid, str) and raw_cid.strip():
                    raw_child_id_counts[raw_cid] = raw_child_id_counts.get(raw_cid, 0) + 1
        duplicate_child_ids = {
            cid for cid, count in raw_child_id_counts.items() if count > 1
        }

        preflight_failures: dict[str, Reservation] = {}
        valid_calls: list[tuple[Any, str, str]] = []
        for call in dispatch_calls:
            args = call.function.arguments
            if not isinstance(args, dict):
                preflight_failures[call.id] = Reservation(
                    dispatch_id=turn_dispatch_id,
                    call_id=call.id,
                    child_id="<invalid>",
                    assignment_id=None,
                    status="rejected",
                    reason="arguments must be an object with exactly child_id and task",
                )
                continue
            raw_child_id = args.get("child_id", "<invalid>")
            if isinstance(raw_child_id, str) and raw_child_id in duplicate_child_ids:
                preflight_failures[call.id] = Reservation(
                    dispatch_id=turn_dispatch_id,
                    call_id=call.id,
                    child_id=raw_child_id,
                    assignment_id=None,
                    status="rejected",
                    reason="duplicate_child_id",
                )
                continue
            if set(args) != {"child_id", "task"}:
                preflight_failures[call.id] = Reservation(
                    dispatch_id=turn_dispatch_id,
                    call_id=call.id,
                    child_id=str(raw_child_id),
                    assignment_id=None,
                    status="rejected",
                    reason="arguments must contain exactly child_id and task",
                )
                continue
            try:
                validated_child_id, validated_task = (
                    AgentRunner._validate_manager_child_dispatch(
                        args["child_id"], args["task"]
                    )
                )
            except ValueError as exc:
                preflight_failures[call.id] = Reservation(
                    dispatch_id=turn_dispatch_id,
                    call_id=call.id,
                    child_id=str(raw_child_id),
                    assignment_id=None,
                    status="rejected",
                    reason=str(exc),
                )
                continue
            valid_calls.append((call, validated_child_id, validated_task))

        if valid_calls:
            reservations = mailbox.reserve(
                turn_dispatch_id,
                [(call.id, child_id) for call, child_id, _ in valid_calls],
                preflight_rejected=len(preflight_failures),
            )
            base_capacity = reservations[0].capacity
        else:
            reservations = []
            base_capacity = mailbox.record_admission_rejection(len(preflight_failures))
        reserved_count = sum(1 for r in reservations if r.status == "reserved")
        try:
            dispatch_runner._append_manager_dispatch_timeline_event(
                manager_session,
                "manager_dispatch_started",
                dispatch_id=turn_dispatch_id,
                orchestration_id=progress.orchestration_id,
                child_count=reserved_count,
                configured_maximum=mailbox.limit,
                requested_count=len(dispatch_calls),
            )
        except Exception as exc:
            logger.warning(
                "manager_dispatch_started projection failed dispatch_id=%s: %s",
                turn_dispatch_id,
                exc,
            )

        task_by_call_id = {call.id: task for call, _, task in valid_calls}
        workers_to_release: list[ChildWorker] = []
        final_reservations: dict[str, Reservation] = dict(preflight_failures)
        launched_assignment_ids: list[str] = []
        rolled_back_rejected: set[str] = set()
        rolled_back_non_rejected: set[str] = set()

        for res in reservations:
            if res.status != "reserved":
                final_reservations[res.call_id] = res
                continue
            assert res.assignment_id is not None
            if mailbox.closed_for_stop or manager_session.check_aborted():
                mailbox.rollback(res.assignment_id, count_as_rejected=False)
                rolled_back_non_rejected.add(res.assignment_id)
                final_reservations[res.call_id] = Reservation(
                    dispatch_id=turn_dispatch_id,
                    call_id=res.call_id,
                    child_id=res.child_id,
                    assignment_id=None,
                    status="failed",
                    reason="run_closed",
                    capacity=res.capacity,
                )
                continue
            task = task_by_call_id[res.call_id]
            try:
                worker = dispatch_runner._launch_child(
                    manager_session,
                    res,
                    task,
                    mailbox,
                    orchestration_id=progress.orchestration_id,
                )
            except SessionBusyError:
                if mailbox.closed_for_stop or manager_session.check_aborted():
                    rolled_back_non_rejected.add(res.assignment_id)
                else:
                    rolled_back_rejected.add(res.assignment_id)
                final_reservations[res.call_id] = Reservation(
                    dispatch_id=turn_dispatch_id,
                    call_id=res.call_id,
                    child_id=res.child_id,
                    assignment_id=None,
                    status="child_busy",
                    reason="context_unavailable",
                    capacity=res.capacity,
                )
                continue
            except Exception as exc:
                if mailbox.closed_for_stop or manager_session.check_aborted():
                    rolled_back_non_rejected.add(res.assignment_id)
                else:
                    rolled_back_rejected.add(res.assignment_id)
                reason_text = str(exc) or type(exc).__name__
                try:
                    internal_id = dispatch_runner._make_child_identity_id(
                        manager_session.session_id, res.child_id
                    )
                    reason_text = AgentRunner._sanitize_child_error_text(
                        reason_text,
                        child_session_id=internal_id,
                        manager_session_id=manager_session.session_id,
                        child_name=res.child_id,
                    )
                except Exception:
                    pass
                final_reservations[res.call_id] = Reservation(
                    dispatch_id=turn_dispatch_id,
                    call_id=res.call_id,
                    child_id=res.child_id,
                    assignment_id=None,
                    status="failed",
                    reason=reason_text,
                    capacity=res.capacity,
                )
                continue

            self._active_child_workers[res.assignment_id] = worker
            self._assignment_progress[res.assignment_id] = (progress, res.call_id)
            self._assignments_pending_receipt.add(res.assignment_id)
            launched_assignment_ids.append(res.assignment_id)
            workers_to_release.append(worker)
            final_reservations[res.call_id] = res

        # Compute decision-time capacity purely from the frozen reserve() base
        # adjusted only for this step's own launch rollbacks (never live snapshot).
        all_rolled_back = rolled_back_rejected | rolled_back_non_rejected
        if base_capacity is not None:
            new_active = tuple(
                a
                for a in base_capacity.active_assignments
                if a.assignment_id not in all_rolled_back
            )
            decision_capacity = replace(
                base_capacity,
                active=len(new_active),
                available=max(0, base_capacity.limit - len(new_active)),
                active_assignments=new_active,
                admission_rejected=(
                    base_capacity.admission_rejected + len(rolled_back_rejected)
                ),
            )
        else:
            decision_capacity = None

        for worker in workers_to_release:
            worker.release_start_gate()

        dispatch_results: list[ToolResult] = []
        dispatch_events: list[dict[str, Any]] = []
        immediate_status_counts: dict[str, int] = {}
        last_index = len(dispatch_calls) - 1
        for idx, call in enumerate(dispatch_calls):
            res = final_reservations[call.id]
            is_last_dispatch = idx == last_index
            receipt_text = format_receipt(
                res,
                decision_capacity if is_last_dispatch else None,
                include_capacity_summary=is_last_dispatch,
            )

            if res.status == "reserved":
                tool_status = "running"
                error_text = ""
            elif res.status == "skipped":
                tool_status = "skipped"
                error_text = res.reason or "capacity_limit"
                immediate_status_counts["skipped"] = (
                    immediate_status_counts.get("skipped", 0) + 1
                )
            elif res.status == "child_busy":
                tool_status = "failed"
                error_text = (
                    f"child_busy: {res.reason}" if res.reason else "child_busy"
                )
                immediate_status_counts["failed"] = (
                    immediate_status_counts.get("failed", 0) + 1
                )
            else:
                tool_status = "failed"
                error_text = res.reason or res.status
                immediate_status_counts["failed"] = (
                    immediate_status_counts.get("failed", 0) + 1
                )

            dispatch_results.append(
                ToolResult(
                    call.id,
                    dispatch_name,
                    tool_status,
                    output=receipt_text,
                    error=error_text,
                )
            )
            update_fields: dict[str, Any] = {
                "call_id": call.id,
                "status": tool_status,
                "result_preview": receipt_text,
            }
            if error_text:
                update_fields["error"] = error_text
            dispatch_events.append(
                progress.event("orchestration_update", **update_fields)
            )

        dispatch_group: dict[str, Any] = {
            "dispatch_id": turn_dispatch_id,
            "accepted_count": len(launched_assignment_ids),
            "pending_assignments": set(launched_assignment_ids),
            "status_counts": immediate_status_counts,
            "completed_emitted": False,
            "manager_session": manager_session,
            "dispatch_runner": dispatch_runner,
        }
        return dispatch_results, dispatch_events, launched_assignment_ids, dispatch_group

    def process_tool_calls(self, chat_message, memory_step):
        """Execute all accepted calls from one model turn in one parallel stage."""
        from smolagents.memory import ToolCall as MemoryToolCall
        from backend.agent.orchestrator import OrchestrationProgress, ToolResult, execute_tool_call

        CONTROL_MAIL_TOOLS = frozenset({"send_child_message", "send_manager_message"})

        tool_calls = chat_message.tool_calls or []
        from smolagents.utils import AgentParsingError
        final_answer_calls = [
            call for call in tool_calls
            if getattr(getattr(call, "function", None), "name", None) == "final_answer"
        ]
        if final_answer_calls and len(tool_calls) > 1:
            raise AgentParsingError(
                "final_answer must be called alone and cannot be mixed with other tool calls. "
                "Entire turn rejected before execution. No tool was executed.",
                self.logger,
            )
        if len(tool_calls) == 1 and final_answer_calls:
            from smolagents.agents import ToolOutput

            call = tool_calls[0]
            memory_call = MemoryToolCall(
                name=call.function.name,
                arguments=call.function.arguments,
                id=call.id,
            )
            memory_step.tool_calls = [memory_call]
            yield memory_call
            async_manager = getattr(self, "_active_async_tool_manager", None)
            endpoint = getattr(self, "_active_mailbox_endpoint", None)
            mailbox = getattr(self, "_active_mailbox", None)
            if endpoint is not None and mailbox is not None:
                if not mailbox.try_finalize(endpoint):
                    is_child = endpoint.role == "child"
                    capacity = None if is_child else mailbox.snapshot()
                    with endpoint.inbox.lock:
                        pending_tool_count = endpoint.inbox.pending_count(kind="tool_result")
                        pending_mail_count = max(
                            0, endpoint.inbox.pending_count() - pending_tool_count
                        )
                    running_tool_jobs = (
                        async_manager.running_jobs_snapshot()
                        if async_manager is not None
                        else ()
                    )
                    blocked_msg = format_final_answer_blocked_mailbox_message(
                        capacity,
                        pending_mail_count=pending_mail_count,
                        running_tool_jobs=running_tool_jobs,
                        pending_tool_count=pending_tool_count,
                        is_child=is_child,
                    )
                    memory_step.observations = blocked_msg
                    memory_step._tool_feedback_contains_unsuccessful_result = True
                    if self.native_tool_protocol:
                        memory_step.canonical_tool_results = [
                            CanonicalToolResult(
                                call.id, "final_answer", blocked_msg, "failed"
                            )
                        ]
                    yield ToolOutput(
                        id=call.id,
                        output=blocked_msg,
                        is_final_answer=False,
                        observation=blocked_msg,
                        tool_call=memory_call,
                    )
                    return
                try:
                    final_answer_output = self.execute_tool_call(
                        "final_answer", call.function.arguments or {}
                    )
                except BaseException:
                    mailbox.reopen_after_final_failure(endpoint)
                    raise
            else:
                if async_manager is not None and (
                    async_manager.has_running_jobs()
                    or async_manager.has_undelivered_completions()
                ):
                    blocked_msg = format_final_answer_blocked_message(
                        async_manager.running_jobs_snapshot(),
                        async_manager.pending_completed_count(),
                    )
                    memory_step.observations = blocked_msg
                    memory_step._tool_feedback_contains_unsuccessful_result = True
                    if self.native_tool_protocol:
                        memory_step.canonical_tool_results = [
                            CanonicalToolResult(
                                call.id, "final_answer", blocked_msg, "failed"
                            )
                        ]
                    yield ToolOutput(
                        id=call.id,
                        output=blocked_msg,
                        is_final_answer=False,
                        observation=blocked_msg,
                        tool_call=memory_call,
                    )
                    return
                final_answer_output = self.execute_tool_call(
                    "final_answer", call.function.arguments or {}
                )
            receipt = "Final answer delivered."
            memory_step.observations = receipt
            if self.native_tool_protocol:
                memory_step.canonical_tool_results = [
                    CanonicalToolResult(call.id, "final_answer", receipt, "completed")
                ]
            yield ToolOutput(
                id=call.id,
                output=final_answer_output,
                is_final_answer=True,
                observation=receipt,
                tool_call=memory_call,
            )
            return
        mcp_servers = []
        for call in tool_calls:
            gateway = self.tools.get(call.function.name)
            if not isinstance(gateway, MCPGatewayTool):
                continue
            try:
                server = gateway.preflight(call.function.arguments)
                if isinstance(gateway, MCPCallTool):
                    mcp_servers.append(server)
            except ValueError as exc:
                raise AgentParsingError(
                    f"MCP gateway {gateway.name} arguments: {exc}. Entire turn rejected before execution. No tool was executed.", self.logger
                ) from exc
        if len(mcp_servers) != len(set(mcp_servers)):
            duplicate_servers=sorted({name for name in mcp_servers if mcp_servers.count(name)>1})
            raise AgentParsingError(f"Calls to the same MCP server ({', '.join(duplicate_servers)}) must be issued in separate Agent turns; entire turn rejected before execution. No tool was executed.", self.logger)
        # A computer-use executable operation is stateful: the next operation
        # must consume the image returned by the previous one.  The
        # orchestrator intentionally runs one model turn as one stage, so two
        # dependent vision_desktop calls in the same batch would otherwise run
        # concurrently and could race the active frame/crop generation.
        vision_desktop_calls = []
        for call in tool_calls:
            function = getattr(call, "function", None)
            if getattr(function, "name", None) != "exec_command":
                continue
            arguments = getattr(function, "arguments", None)
            command = arguments.get("command") if isinstance(arguments, dict) else None
            if isinstance(command, str) and command.lstrip().startswith("vision_desktop"):
                vision_desktop_calls.append(call)
        if len(vision_desktop_calls) > 1:
            raise ValueError(
                "dependent vision_desktop operations must be issued in separate Agent turns"
            )
        basic_agent_calls = [
            tool_call
            for tool_call in tool_calls
            if getattr(getattr(tool_call, "function", None), "name", None) == "basic_agent"
        ]

        if basic_agent_calls and len(tool_calls) > 1:
            raise ValueError(
                "coordinator_2 must emit either a basic_agent handoff or tool calls, not both"
            )

        if len(tool_calls) == 1:
            tool_call = tool_calls[0]
            function = getattr(tool_call, "function", None)
            if getattr(function, "name", None) == "basic_agent":
                args = getattr(function, "arguments", None)
                if not isinstance(args, dict):
                    raise ValueError(
                        "basic_agent arguments must already be a validated JSON object"
                    )
                target_keys = {"agent_name", "target_agent", "target", "name"}
                if target_keys.intersection(args):
                    target_agent = self.model._normalize_native_switch_target(args)
                    if target_agent != "basic_agent":
                        raise ValueError(
                            "basic_agent call has an invalid or conflicting target"
                        )
                task = args.get("task") or args.get("prompt") or args.get("request")
                additional_args = {
                    key: value
                    for key, value in args.items()
                    if key
                    not in {
                        "task",
                        "prompt",
                        "request",
                        "agent_name",
                        "target_agent",
                        "target",
                        "name",
                    }
                }
                if self.native_tool_protocol:
                    additional_args = args.get("additional_args")
                    memory_step.canonical_tool_results = [CanonicalToolResult(tool_call.id, "basic_agent",
                        "Handoff request accepted: target_agent=basic_agent")]
                memory_step.tool_calls = [
                    MemoryToolCall(
                        name="basic_agent",
                        arguments=args,
                        id=tool_call.id,
                    )
                ]
                if self._handoff_limit_reached():
                    from smolagents.agents import ActionOutput
                    if self.native_tool_protocol:
                        memory_step.canonical_tool_results = [CanonicalToolResult(tool_call.id, "basic_agent",
                            "Handoff request rejected: Agent switch limit reached", "failed")]
                    else:
                        memory_step.observations = "Handoff request rejected: Agent switch limit reached"
                    yield ActionOutput(output=None, is_final_answer=False)
                    return
                handoff = SecondaryHandoffRequest(
                    target_agent="basic_agent",
                    task=(task if self.native_tool_protocol else str(task).strip())
                    if isinstance(task, str) and task.strip()
                    else None,
                    additional_args=additional_args or None,
                )
                if getattr(self, "_wrap_handoff_as_final_answer", False):
                    from smolagents.agents import ActionOutput
                    yield ActionOutput(output=handoff, is_final_answer=True)
                else:
                    yield handoff
                return

        dispatch_name = "dispatching_parallel_agent"
        has_dispatch = any(
            getattr(getattr(call, "function", None), "name", None) == dispatch_name
            for call in tool_calls
        )
        has_mail_send = any(
            getattr(getattr(call, "function", None), "name", None) in CONTROL_MAIL_TOOLS
            for call in tool_calls
        )

        # Single control mail send: bypass super().process_tool_calls() and run
        # on the agent thread with typed receipt mapping.
        if len(tool_calls) == 1 and has_mail_send and not has_dispatch:
            from smolagents.agents import ToolOutput

            call = tool_calls[0]
            memory_call = MemoryToolCall(
                name=call.function.name,
                arguments=call.function.arguments,
                id=call.id,
            )
            memory_step.tool_calls = [memory_call]
            yield memory_call
            result = self._execute_control_mail_call(call)
            observation = result.output if result.output is not None else result.error
            memory_step.observations = observation
            memory_step._tool_feedback_contains_unsuccessful_result = (
                result.status != "completed"
            )
            if self.native_tool_protocol:
                memory_step.canonical_tool_results = [
                    CanonicalToolResult(
                        call.id, call.function.name, observation, result.status
                    )
                ]
            yield ToolOutput(
                id=call.id,
                output=observation,
                is_final_answer=False,
                observation=observation,
                tool_call=memory_call,
            )
            return

        if len(tool_calls) == 1 and isinstance(
            self.tools.get(tool_calls[0].function.name), MCPGatewayTool
        ):
            from smolagents.agents import ToolOutput

            call = tool_calls[0]
            memory_call = MemoryToolCall(name=call.function.name, arguments=call.function.arguments, id=call.id)
            memory_step.tool_calls = [memory_call]
            yield memory_call
            result = execute_tool_call(call, self.tools)
            observation = result.output if result.output is not None else result.error
            memory_step.observations = observation
            memory_step._tool_feedback_contains_unsuccessful_result = result.status != "completed"
            if self.native_tool_protocol:
                memory_step.canonical_tool_results = [
                    CanonicalToolResult(call.id, memory_call.name, observation, result.status)
                ]
            yield ToolOutput(
                id=call.id, output=observation, is_final_answer=False,
                observation=observation, tool_call=memory_call,
            )
            return

        has_vision_desktop = bool(vision_desktop_calls)
        if len(tool_calls) <= 1 and not has_dispatch and not has_mail_send:
            if not has_vision_desktop:
                if len(tool_calls) == 1:
                    call = tool_calls[0]
                    tool_obj = self.tools.get(call.function.name)
                    async_timeout = self._resolve_async_tool_timeout(
                        call.function.name, tool_obj, call.function.arguments
                    )
                    if async_timeout is not None:
                        from smolagents.agents import ToolOutput

                        memory_call = MemoryToolCall(
                            name=call.function.name,
                            arguments=call.function.arguments,
                            id=call.id,
                        )
                        memory_step.tool_calls = [memory_call]
                        yield memory_call
                        job, receipt = self._start_async_tool_call(
                            call, tool_obj, async_timeout,
                            current_tool_call_context.get_turn_dispatch_id(),
                        )
                        memory_step.observations = receipt
                        if self.native_tool_protocol:
                            memory_step.canonical_tool_results = [CanonicalToolResult(
                                call.id, call.function.name, receipt,
                                "completed" if job else "failed",
                            )]
                        if job is None:
                            memory_step._tool_feedback_contains_unsuccessful_result = True
                        else:
                            job.receipt_recorded = True
                        yield ToolOutput(
                            id=call.id, output=receipt, is_final_answer=False,
                            observation=receipt, tool_call=memory_call,
                        )
                        return
                if not self.native_tool_protocol:
                    yield from super().process_tool_calls(chat_message, memory_step)
                    return
                from smolagents.agents import ToolOutput
                memory_step.tool_calls = [MemoryToolCall(name=c.function.name, arguments=c.function.arguments, id=c.id)
                                          for c in tool_calls]
                for output in super().process_tool_calls(chat_message, memory_step):
                    if isinstance(output, ToolOutput):
                        original = output.output if isinstance(output.output, str) else output.observation
                        memory_step.canonical_tool_results = [CanonicalToolResult(output.id,
                            output.tool_call.name, original)]
                    yield output
                return

            # Keep the ordinary single-tool execution contract while
            # promoting the executable's verified screenshot attachment.
            from smolagents.agents import ToolOutput

            for output in super().process_tool_calls(chat_message, memory_step):
                if isinstance(output, ToolOutput):
                    try:
                        self._promote_computer_use_attachment(
                            output.output, memory_step
                        )
                    except Exception as exc:
                        rejection = (
                            "computer-use observation attachment rejected: "
                            f"{exc}"
                        )
                        output.output = rejection
                        output.observation = rejection
                    if self.native_tool_protocol:
                        original = output.output if isinstance(output.output, str) else output.observation
                        memory_step.canonical_tool_results = [CanonicalToolResult(output.id,
                            output.tool_call.name, original)]
                yield output
            return

        # ── 统一阶段执行（多工具、派发或含控制消息的混合轮次）──
        from smolagents.agents import ActionOutput

        tools_dict = {}
        if isinstance(self.tools, dict):
            tools_dict = dict(self.tools)
        else:
            for tool in self.tools:
                name = getattr(tool, "name", None)
                if name:
                    tools_dict[name] = tool

        dispatch_calls = [
            call for call in tool_calls if call.function.name == dispatch_name
        ]
        mail_calls = [
            call for call in tool_calls if call.function.name in CONTROL_MAIL_TOOLS
        ]
        other_calls = [
            call
            for call in tool_calls
            if call.function.name != dispatch_name
            and call.function.name not in CONTROL_MAIL_TOOLS
        ]
        configured_maximum = self._manager_agent_max_parallel_children
        if has_dispatch and (
            isinstance(configured_maximum, bool)
            or not isinstance(configured_maximum, int)
            or configured_maximum <= 0
        ):
            raise ValueError("manager_agent_max_parallel_children must be a positive integer")

        turn_dispatch_id = f"manager-dispatch-{uuid.uuid4().hex}" if has_dispatch else None
        plan = self.orchestrator.analyze(tool_calls)
        progress = OrchestrationProgress(total_tools=len(tool_calls))
        yield progress.event("orchestration_plan", **plan.to_dict())

        buffered_events = []

        def _event_callback(event: dict):
            buffered_events.append({
                "_orchestration_event": True,
                "orchestration_id": progress.orchestration_id,
                **event,
            })

        sync_calls = []
        async_candidates: list[tuple[Any, float]] = []
        for call in other_calls:
            tool_obj = tools_dict.get(call.function.name)
            async_timeout = self._resolve_async_tool_timeout(
                call.function.name, tool_obj, call.function.arguments
            )
            if async_timeout is not None:
                async_candidates.append((call, async_timeout))
            else:
                sync_calls.append(call)

        # Start non-blocking background dispatches and async tools BEFORE
        # joining synchronous siblings so all independent work overlaps.
        dispatch_results: list[ToolResult] = []
        launched_assignment_ids: list[str] = []
        dispatch_group: dict[str, Any] | None = None
        if dispatch_calls and turn_dispatch_id is not None:
            (
                dispatch_results,
                dispatch_events,
                launched_assignment_ids,
                dispatch_group,
            ) = self._process_dispatch_stage(
                dispatch_calls,
                turn_dispatch_id,
                progress,
                tools_dict,
            )
            for evt in dispatch_events:
                yield evt

        async_results: list[ToolResult] = []
        launched_jobs: list[AsyncToolJob] = []
        for call, async_timeout in async_candidates:
            job, receipt = self._start_async_tool_call(
                call, tools_dict[call.function.name], async_timeout, turn_dispatch_id,
            )
            if job is None:
                result = ToolResult(call.id, call.function.name, "failed", output=receipt, error=receipt)
            else:
                job.orchestration = progress
                launched_jobs.append(job)
                result = ToolResult(call.id, call.function.name, "running", output=receipt)
            async_results.append(result)
            yield progress.event(
                "orchestration_update", call_id=call.id, status=result.status,
                result_preview=receipt, error=result.error,
            )

        mail_results: list[ToolResult] = []
        for call in mail_calls:
            result = self._execute_control_mail_call(call)
            mail_results.append(result)
            yield progress.event(
                "orchestration_update",
                call_id=call.id,
                status=result.status,
                result_preview=result.output,
                error=result.error,
            )

        if sync_calls:
            sync_plan = self.orchestrator.analyze(sync_calls)
            sync_results = self.orchestrator.execute(
                sync_plan,
                tools_dict,
                event_callback=_event_callback,
                turn_dispatch_id=turn_dispatch_id,
            )
        else:
            sync_results = []

        for evt in buffered_events:
            yield evt

        results = [*dispatch_results, *mail_results, *async_results, *sync_results]
        results_by_call_id = {result.call_id: result for result in results}

        combined_parts: list[str] = []
        memory_tool_calls: list[MemoryToolCall] = []
        for tc in tool_calls:
            result = results_by_call_id.get(tc.id)
            args = (
                tc.function.arguments if isinstance(tc.function.arguments, dict) else {}
            )
            memory_tool_calls.append(
                MemoryToolCall(
                    name=tc.function.name,
                    arguments=args,
                    id=tc.id,
                )
            )
            if result is None:
                combined_parts.append(
                    f"[Tool {tc.function.name}] (call_id={tc.id}): status=failed, error=No result"
                )
                continue

            if tc.function.name == dispatch_name or tc.function.name in CONTROL_MAIL_TOOLS:
                combined_parts.append(
                    f"[Tool {tc.function.name}] (call_id={tc.id}):\n{result.output}"
                )
                continue

            # Promote only the verified executable attachment.  A string
            # mentioning provenance, or an arbitrary tool return object,
            # never grants image-history eligibility.
            if tc.function.name == "exec_command" and result.status == "completed":
                attachment = getattr(result.output, "attachment", None)
                if attachment is not None:
                    try:
                        self._promote_computer_use_attachment(
                            result.output, memory_step
                        )
                    except Exception as exc:
                        result.status = "failed"
                        result.error = f"computer-use observation attachment rejected: {exc}"
            if result.status in {"completed", "running"}:
                combined_parts.append(
                    f"[Tool {tc.function.name}] (call_id={tc.id}):\n{result.output}"
                )
            else:
                combined_parts.append(
                    f"[Tool {tc.function.name}] (call_id={tc.id}): "
                    f"status={result.status}, error={result.error}\n{result.output if result.output is not None else ''}"
                )

        combined_observation = "\n\n".join(combined_parts)
        # Legacy observations are indivisible. Retain the entire block when it
        # contains failures/skips rather than guessing which text is an error.
        memory_step._tool_feedback_contains_unsuccessful_result = any(
            result.status not in {"completed", "running"}
            for result in results_by_call_id.values()
        )
        if self.native_tool_protocol:
            typed_results: list[CanonicalToolResult] = []
            for tc in tool_calls:
                result = results_by_call_id.get(tc.id)
                status = result.status if result is not None else "failed"
                if result is not None and result.output is not None:
                    content = str(result.output)
                elif result is not None:
                    content = f"status={status}, error={result.error or 'No result'}"
                else:
                    content = "status=failed, error=No result"
                typed_results.append(
                    CanonicalToolResult(tc.id, tc.function.name, content, status)
                )
            memory_step.canonical_tool_results = typed_results

        memory_step.observations = combined_observation
        memory_step.tool_calls = memory_tool_calls

        for job in launched_jobs:
            job.receipt_recorded = True
        for assignment_id in launched_assignment_ids:
            self._assignments_pending_receipt.discard(assignment_id)
            self._assignment_receipt_recorded.add(assignment_id)

        if dispatch_group is not None and turn_dispatch_id is not None:
            if not dispatch_group["pending_assignments"]:
                dispatch_group["completed_emitted"] = True
                try:
                    dispatch_group["dispatch_runner"]._append_manager_dispatch_timeline_event(
                        dispatch_group["manager_session"],
                        "manager_dispatch_completed",
                        dispatch_id=turn_dispatch_id,
                        child_count=dispatch_group["accepted_count"],
                        status_counts=dict(dispatch_group["status_counts"]),
                    )
                except Exception as exc:
                    logger.warning(
                        "manager_dispatch_completed projection failed dispatch_id=%s: %s",
                        turn_dispatch_id,
                        exc,
                    )
            else:
                self._dispatch_groups[turn_dispatch_id] = dispatch_group

        for r in results:
            if r.call_id not in progress.statuses or progress.statuses[r.call_id] == "running":
                progress.statuses[r.call_id] = r.status
        yield from progress.done_if_settled()

        # Yield ActionOutput 让上层知道步骤已完成（非 final）
        yield ActionOutput(output=combined_observation, is_final_answer=False)

    def _step_stream(self, memory_step: ActionStep):
        """
        覆盖原始 _step_stream：
        - 显式 final_answer 模式下：仅当显式调用 final_answer 工具时结束并返回最终答案；
          未调用任何工具时停留在当前 agentic step（标记 _paused_without_tool_call，不发最终答案）。
        - 非显式模式（如 coordinator_2）：保留纯文本直出 final_answer。
        - 普通工具调用 → 正常执行（不自动完成，允许多步任务）。
        """
        from smolagents.memory import ToolCall as MemoryToolCall

        session = getattr(self, "_agent_session", None)
        enable_computer_use_projection = bool(
            session is not None
            and not getattr(session, "is_child_context", False)
            and not getattr(session, "answering_now", False)
            and not getattr(session, "answer_now", False)
            and not getattr(session, "aborted", False)
            and getattr(session, "computer_use_history_omission_stage", None) is not None
        )
        if enable_computer_use_projection:
            restage_computer_use_history_for_same_blocks(session)
        # Bind this exact candidate to this serialization/provider call. Late
        # responses must never fetch a newer candidate from mutable session state.
        computer_use_history_stage = (
            computer_use_history_stage_for_request(session) if enable_computer_use_projection else None
        )
        memory_turn = _local_memory_turn.get()
        task_projections = None
        on_provider_accept = None
        if memory_turn is not None and memory_turn.session is session:
            pending_projections = memory_turn.pending_historical_projections()
            task = next((step for step in reversed(self.memory.steps) if isinstance(step, TaskStep)), None)
            current_needs_commit = (
                task is not None
                and memory_turn.model_content != memory_turn.raw_content
                and task.task == memory_turn.raw_content
            )
            if current_needs_commit:
                pending_projections[id(task)] = memory_turn.model_content
            if pending_projections:
                task_projections = pending_projections

                def commit_task():
                    if current_needs_commit:
                        task.task = memory_turn.model_content
                        task._local_memory_cleared_task = memory_turn.raw_content
                        self.task = task.task
                    memory_step.model_input_messages = input_messages

                def on_provider_accept():
                    memory_turn.accept(commit_task)

        memory_messages = self.write_memory_to_messages(
            computer_use_history_stage=computer_use_history_stage,
            **({"task_projections": task_projections} if task_projections is not None else {}),
        )
        input_messages = memory_messages.copy()
        if task_projections is None:
            memory_step.model_input_messages = input_messages
        accept_kwargs = {"on_provider_accept": on_provider_accept} if on_provider_accept is not None else {}

        _used_streaming = False
        _stream_delta_count = 0
        stream_content_from_deltas = ""
        stream_diagnostics = {}
        stream_aborted = False
        session_id = current_session_context.get()
        request_id = None
        try:
            if session_id:
                from backend.llm_service import create_request_id

                request_id = create_request_id()
                session_request_manager.set(session_id, request_id)
                # The abort marker and request registration can race between
                # agent steps. Mark this exact request pending and target it
                # before the provider call so a child cannot start a
                # post-abort inference.
                if abort_manager.is_aborted(session_id):
                    from backend.config import get_config
                    from backend.llm_service import (
                        abort_request_by_id,
                        register_request,
                        unregister_request,
                    )

                    config = get_config()
                    request_registration = register_request(request_id)
                    try:
                        abort_request_by_id(
                            request_id,
                            f"http://{config.sglang.host}:{config.sglang.port}",
                            fallback_to_abort_all=False,
                        )
                    except Exception as exc:
                        logger.warning(
                            "Pre-provider targeted request abort failed "
                            "session_id=%s request_id=%s: %s",
                            session_id,
                            request_id,
                            exc,
                        )
                    finally:
                        # This request never reaches the provider, so consume
                        # the temporary pending-abort registration here.
                        unregister_request(request_id, request_registration)
                    raise RuntimeError(
                        f"Session {session_id} was aborted before provider request"
                    )
            if self.stream_outputs and hasattr(self.model, "generate_stream"):
                _used_streaming = True
                output_stream = self.model.generate_stream(
                    input_messages,
                    stop_sequences=["Observation:"],
                    tools_to_call_from=self.tools_and_managed_agents,
                    request_id=request_id,
                    computer_use_history_stage=computer_use_history_stage,
                    **accept_kwargs,
                )
                from smolagents.models import agglomerate_stream_deltas
                from rich.live import Live
                from rich.markdown import Markdown

                chat_message_stream_deltas = []
                pending_cli_text = ""
                # Reuse the per-run Live owned by _run_basic_stream. If no
                # parent Live exists, do NOT create a local per-step Live:
                # Rich freezes the rendered markdown when a Live context exits,
                # so any fallback `with Live(...)` here brings back the
                # duplicate-terminal-snapshot bug for paths that reach
                # _step_stream without the parent run-level Live.
                shared_live: Live | None = self._cli_live
                if shared_live is not None:
                    # Parent (e.g. _run_basic_stream) owns the Live
                    # lifecycle. We just push updates into it. No `with`
                    # block — the parent closes it after agent.run() ends.
                    for event in output_stream:
                        chat_message_stream_deltas.append(event)
                        _stream_delta_count += 1
                        delta_text = getattr(event, "content", None)
                        if delta_text:
                            pending_cli_text += str(delta_text)

                        should_emit_cli_chunk = self._should_emit_cli_stream_chunk
                        if should_emit_cli_chunk is None or should_emit_cli_chunk(
                            pending_cli_text,
                            source=self._cli_stream_source,
                        ):
                            shared_live.update(
                                Markdown(
                                    agglomerate_stream_deltas(
                                        chat_message_stream_deltas
                                    ).render_as_markdown()
                                )
                            )
                            pending_cli_text = ""
                        yield event
                    if (
                        pending_cli_text.strip()
                        and self._cli_stream_source
                        not in COORDINATOR_ROUTER_PROFILE_NAMES
                    ):
                        shared_live.update(
                            Markdown(
                                agglomerate_stream_deltas(
                                    chat_message_stream_deltas
                                ).render_as_markdown()
                            )
                        )
                else:
                    for event in output_stream:
                        chat_message_stream_deltas.append(event)
                        _stream_delta_count += 1
                        yield event
                stream_content_from_deltas = "".join(
                    str(delta.content)
                    for delta in chat_message_stream_deltas
                    if getattr(delta, "content", None)
                    and not getattr(delta, "reasoning", False)
                )
                chat_message = agglomerate_stream_deltas(chat_message_stream_deltas)
            else:
                chat_message: ChatMessage = self.model.generate(
                    input_messages,
                    stop_sequences=["Observation:"],
                    tools_to_call_from=self.tools_and_managed_agents,
                    request_id=request_id,
                    computer_use_history_stage=computer_use_history_stage,
                    **accept_kwargs,
                )
                self.logger.log_markdown(
                    content=str(chat_message.content or chat_message.raw or ""),
                    title="Output message of the LLM:",
                    level=LogLevel.DEBUG,
                )

            stream_state = None
            if _used_streaming and hasattr(self.model, "get_stream_state"):
                stream_state = self.model.get_stream_state(request_id)
            if _used_streaming and hasattr(self.model, "get_stream_diagnostics"):
                stream_diagnostics = self.model.get_stream_diagnostics(request_id)
            if _used_streaming and hasattr(self.model, "was_stream_aborted"):
                stream_aborted = self.model.was_stream_aborted(request_id) is True
            memory_step.model_output_message = chat_message
            memory_step.model_output = chat_message.content
            # 流式模式下 chat_message.token_usage 为 None，需要从 model 获取
            if _used_streaming and stream_state is not None:
                output_text = stream_state.get("content", "") or str(
                    chat_message.content or ""
                )
                usage = (
                    self.model.llm_service.get_stream_usage(output_text, request_id=request_id)
                    if hasattr(self.model, "llm_service")
                    else None
                )
                if usage:
                    memory_step.token_usage = TokenUsage(
                        input_tokens=usage.get("prompt_tokens", 0),
                        output_tokens=usage.get("completion_tokens", 0),
                    )
                    # 权威 usage 为普通 dict；仅服务端 total (>0) 有效时回填，
                    # 否则保留 TokenUsage 自动计算的 input+output
                    server_total = usage.get("total_tokens")
                    if isinstance(server_total, int) and server_total > 0:
                        memory_step.token_usage.total_tokens = server_total
                    logger.info(
                        f"📊 流式 token 统计: input={memory_step.token_usage.input_tokens}, "
                        f"output={memory_step.token_usage.output_tokens}, "
                        f"total={memory_step.token_usage.total_tokens}, "
                        f"image_tokens={usage.get('image_tokens', 0)}, "
                        f"cached_tokens={usage.get('cached_tokens', 0)}, "
                        f"source={usage.get('source', 'unknown')}"
                    )
                else:
                    memory_step.token_usage = chat_message.token_usage
            else:
                memory_step.token_usage = chat_message.token_usage
        except TextToolProtocolError as exc:
            from smolagents.utils import AgentParsingError

            raw_debug = exc.__dict__.pop("raw_call_debug", None)
            if self.native_tool_protocol and raw_debug is None and _used_streaming:
                # A stream gate can reject EOF before the resolver runs. Read
                # its exact request-scoped content before finally clears it.
                state_getter = getattr(self.model, "get_stream_state", None)
                state = state_getter(request_id) if callable(state_getter) else None
                raw = state.get("content", "") if state else ""
                if raw and native_control_prose(raw) != raw:
                    raw_debug = {"text": raw, "source": "model_text"}
            if self.native_tool_protocol and raw_debug is not None:
                yield RawToolCallDebug(raw_tool_call=raw_debug["text"], source=raw_debug["source"])
            raise AgentParsingError(str(exc), self.logger) from exc
        except Exception as e:
            from smolagents.agents import AgentGenerationError

            raise AgentGenerationError(
                f"Error while generating output:\n{e}", self.logger
            ) from e
        finally:
            if session_id and request_id:
                session_request_manager.clear(session_id, request_id)
            if request_id and hasattr(self.model, "clear_stream_state"):
                self.model.clear_stream_state(request_id)
            if hasattr(self.model, "llm_service") and hasattr(
                self.model.llm_service, "discard_stream_usage"
            ):
                self.model.llm_service.discard_stream_usage(request_id)

        # ── 流式路径修正：将 content 从 reasoning+content 混合体还原为仅 content ──
        # generate_stream 为了让思考框流式显示，把 reasoning 和 content 都
        # 作为 content delta yield 出来。agglomerate_stream_deltas 会把它们
        # 拼成 chat_message.content = reasoning + content。
        # 工具调用解析只能基于 content 部分（不含 reasoning）。最终回复也优先
        # 使用 content；仅 reasoning-only 响应沿用下方既有的文本兜底行为。
        _full_agglomerated = None
        tool_parse_content = (
            stream_content_from_deltas
            if _used_streaming
            else chat_message.content or ""
        )
        if _used_streaming and stream_state is not None:
            _full_agglomerated = (
                chat_message.content
            )  # 保存完整文本（reasoning+content）备用
            stream_content = stream_state.get("content", "")
            stream_reasoning = stream_state.get("reasoning", "")
            # Only provider-classified final content may carry executable tool
            # syntax. Reasoning remains display/history text even when it is
            # promoted below as a reasoning-only final-answer fallback.
            tool_parse_content = stream_content
            if not stream_content and stream_reasoning:
                stream_content = stream_reasoning
            if stream_content or stream_reasoning:
                chat_message.content = stream_content
                memory_step.model_output = chat_message.content
                logger.info(
                    f"📝 流式输出统计: content={len(stream_content)} 字符, "
                    f"reasoning={len(stream_reasoning)} 字符, "
                    f"完整={len(_full_agglomerated or '')} 字符"
                )

        if self.native_tool_protocol:
            memory_step.canonical_reasoning_content = (
                stream_state.get("reasoning") or None if _used_streaming and stream_state is not None
                else getattr(chat_message, "reasoning_content", None))

        if (
            stream_aborted
            or (session is not None and session.check_aborted())
            or (session_id is not None and abort_manager.is_aborted(session_id))
        ):
            # Preserve any partial model text captured above, but never parse
            # truncated control syntax, launch tool calls, or promote partial
            # output into a completed final answer after an abort.
            setattr(memory_step, "_interrupted_by_stop", True)
            self.interrupt_switch = True
            return

        # Parse exactly one complete assistant control source. Streaming gates may
        # suppress every visible control delta, so execution must use the raw,
        # request-scoped provider-classified content retained above.
        raw_tool_call = str(tool_parse_content or "")
        if _used_streaming and stream_state is not None and not self.native_tool_protocol:
            split_fenced_fragment = reconstruct_split_fenced_tool_call(
                stream_state.get("reasoning", ""),
                raw_tool_call,
            )
            if split_fenced_fragment is not None:
                raw_tool_call = split_fenced_fragment
        provider_tool_calls = chat_message.tool_calls
        if (
            _used_streaming
            and not provider_tool_calls
            and stream_state is not None
        ):
            provider_tool_calls = stream_state.get("provider_tool_calls")
        textual_call_attempt = (
            starts_textual_tool_call_attempt(raw_tool_call)
            or has_malformed_control_attempt(raw_tool_call)
            or (self.native_tool_protocol and native_control_prose(raw_tool_call) != raw_tool_call)
        )
        raw_provider_calls = None
        if self.native_tool_protocol:
            raw_provider_calls = (stream_state.get("provider_tool_calls")
                if _used_streaming and stream_state is not None
                else getattr(chat_message, "raw_provider_tool_calls", None))
        if textual_call_attempt or raw_provider_calls:
            # The exact provider text is transient UI/debug data. Clear the
            # ActionStep before parsing so valid and rejected attempts can never
            # become canonical memory or compact input.
            if not self.native_tool_protocol:
                memory_step.model_output = None
                if memory_step.model_output_message is not None:
                    memory_step.model_output_message.content = None
            debug_source = raw_tool_call if textual_call_attempt else json.dumps(
                raw_provider_calls, ensure_ascii=False, allow_nan=False)
            yield RawToolCallDebug(raw_tool_call=debug_source,
                source="model_text" if textual_call_attempt else "provider_payload")

        try:
            cached_resolution = (stream_state.get("control_resolution") if _used_streaming and stream_state is not None
                                 else getattr(chat_message, "control_resolution", None))
            if self.native_tool_protocol and cached_resolution is not None:
                resolution = cached_resolution
            elif not _used_streaming and chat_message.tool_calls:
                # LocalLLMModel.generate() already selected and validated the
                # provider/text adapter. Re-submitting its adapted text calls as
                # provider-native calls would manufacture a false dual encoding.
                resolution = SimpleNamespace(
                    source="native",
                    tool_calls=tuple(chat_message.tool_calls),
                    switch_agent=None,
                )
            else:
                resolution = self.model._resolve_assistant_control(
                    raw_tool_call,
                    provider_tool_calls,
                    self.tools_and_managed_agents,
                    allowed_agent_names=self._allowed_switch_targets,
                )
        except TextToolProtocolError as exc:
            from smolagents.utils import AgentParsingError
            if self.native_tool_protocol:
                self._retain_native_output(memory_step, raw_tool_call)
                memory_step.tool_calls = None
                memory_step.canonical_tool_results = []
            raise AgentParsingError(str(exc), self.logger) from exc

        if resolution.switch_agent is not None:
            call = None
            if self.native_tool_protocol:
                self._retain_native_output(memory_step, raw_tool_call)
                call = resolution.control_call
                memory_step.tool_calls = [MemoryToolCall(name="switch_agent", arguments=call.function.arguments, id=call.id)]
                memory_step.canonical_tool_results = [CanonicalToolResult(call.id, "switch_agent",
                    f"Handoff request accepted: target_agent={resolution.switch_agent.target_agent}")]
            else:
                memory_step.model_output = None
                if memory_step.model_output_message is not None:
                    memory_step.model_output_message.content = None
            if self._handoff_limit_reached():
                if self.native_tool_protocol and call is not None:
                    memory_step.canonical_tool_results = [CanonicalToolResult(call.id, "switch_agent",
                        "Handoff request rejected: Agent switch limit reached", "failed")]
                else:
                    memory_step.observations = "Handoff request rejected: Agent switch limit reached"
                yield ActionOutput(output=None, is_final_answer=False)
                return
            handoff = SecondaryHandoffRequest(
                target_agent=resolution.switch_agent.target_agent
            )
            if getattr(self, "_wrap_handoff_as_final_answer", False):
                yield ActionOutput(output=handoff, is_final_answer=True)
            else:
                yield handoff
            return

        if resolution.tool_calls:
            from smolagents.agents import ToolOutput

            real_tool_calls = [
                self._normalize_tool_call(tool_call)
                for tool_call in resolution.tool_calls
            ]
            self._record_calibration_decision(request_id, real_tool_calls)
            chat_message.tool_calls = real_tool_calls
            if self.native_tool_protocol:
                self._retain_native_output(memory_step, raw_tool_call)
            else:
                memory_step.model_output = None
                if memory_step.model_output_message is not None:
                    memory_step.model_output_message.content = None
            yielded_handoff = False
            final_answer = None
            got_final_answer = False
            for output in self.process_tool_calls(chat_message, memory_step):
                if isinstance(output, SecondaryHandoffRequest) or (
                    isinstance(output, ActionOutput)
                    and isinstance(output.output, SecondaryHandoffRequest)
                ):
                    yielded_handoff = True
                if isinstance(output, ToolOutput) and output.is_final_answer:
                    if len(real_tool_calls) > 1 or got_final_answer:
                        from smolagents.utils import AgentParsingError

                        raise AgentParsingError(
                            "final_answer must be called alone and cannot be mixed with other tool calls.",
                            self.logger,
                        )
                    final_answer = output.output
                    got_final_answer = True
                yield output
            if yielded_handoff:
                return
            if got_final_answer:
                memory_step.action_output = final_answer
                yield ActionOutput(output=final_answer, is_final_answer=True)
                return
            yield ActionOutput(output=None, is_final_answer=False)
            return

        if resolution.source == "text":
            # Defensive guard: framed control without executable calls never becomes model prose.
            memory_step.model_output = None
            if memory_step.model_output_message is not None:
                memory_step.model_output_message.content = None
            yield ActionOutput(output=None, is_final_answer=False)
            return

        plain_text = chat_message.content or ""
        if self._require_explicit_final_answer:
            if self.native_tool_protocol:
                self._retain_native_output(memory_step, str(tool_parse_content or ""))
            setattr(memory_step, "_paused_without_tool_call", True)
            yield ActionOutput(output=None, is_final_answer=False)
            return

        yield ActionOutput(output=plain_text, is_final_answer=True)
        return

# Session 管理
# ============================================================


@dataclass
class ManagerChildDispatchOutcome:
    call_id: str
    child_id: str
    status: str
    final_report: str = ""
    error: str = ""


EXPLICIT_CHILD_ABORT_REASON = "The user has aborted this child agent run."
CHILD_TERMINAL_STATUSES = frozenset(
    {"completed", "failed", "aborted", "timeout"}
)


@dataclass
class ChildAgentRun:
    child_run_id: str
    manager_session_id: str
    dispatch_id: str
    child_name: str
    profile_name: str
    assigned_task: str
    call_id: str | None = None
    assignment_id: str | None = None
    orchestration_id: str | None = None
    status: str = "pending"
    lifecycle_state: str = "starting"
    explicit_abort_requested: bool = False
    explicit_abort_reset_completed: bool = False
    has_settlement_owner: bool = False
    final_report: str | None = None
    error: str | None = None
    created_at: datetime = field(default_factory=datetime.now)
    started_at: datetime | None = None
    completed_at: datetime | None = None
    abort_reason: str | None = None
    assignment_anchor_visible: bool = field(default=False, repr=False)
    terminal_event: threading.Event = field(default_factory=threading.Event, repr=False)
    settlement_done_event: threading.Event = field(default_factory=threading.Event, repr=False)
    settlement_error: BaseException | None = field(default=None, repr=False)
    mailbox_endpoint: Endpoint | None = field(default=None, repr=False)
    event_hub_producer_token: object | None = field(default=None, repr=False)
    event_hub_terminal_prepared: Any | None = field(default=None, repr=False)
    event_hub_terminal_expected_after_sequence: int | None = field(
        default=None, repr=False
    )
    event_hub_terminal_records: tuple[Any, ...] | None = field(
        default=None, repr=False
    )
    event_hub_terminal_reason: str | None = field(default=None, repr=False)
    event_hub_terminal_appended: bool = field(default=False, repr=False)
    event_hub_terminal_closed: bool = field(default=False, repr=False)
    event_hub_producer_released: bool = field(default=False, repr=False)
    event_hub_terminal_lock: threading.RLock = field(
        default_factory=threading.RLock, repr=False
    )
    child_session_identity: "AgentSession | None" = field(default=None, repr=False)


@dataclass
class ChildWorker:
    """Supervisor handle owning one launched mailbox child assignment."""

    child_run: ChildAgentRun
    child_session: "AgentSession"
    reservation: Reservation
    mailbox: AgentMailbox
    child_endpoint: Endpoint
    orchestration_id: str | None = None
    start_gate: threading.Event = field(default_factory=threading.Event, repr=False)
    done_event: threading.Event = field(default_factory=threading.Event, repr=False)
    thread: threading.Thread | None = field(default=None, repr=False)
    outcome: ManagerChildDispatchOutcome | None = None

    def release_start_gate(self) -> None:
        self.start_gate.set()


@dataclass
class StagedEventHubImages:
    """Reversible session-owned asset update paired with one Hub append."""

    session: "AgentSession"
    asset_ids: tuple[str, ...]
    previous_assets: dict[str, str]
    previous_turn_assets: dict[int, tuple[str, ...]]
    next_assets: dict[str, str]
    next_turn_assets: dict[int, tuple[str, ...]]
    committed: bool = False

    def commit(self) -> None:
        with self.session.vision_event_asset_lock:
            self.commit_locked()

    def commit_locked(self) -> None:
        try:
            self.session.vision_event_image_assets.clear()
            self.session.vision_event_image_assets.update(self.next_assets)
            self.session.vision_event_turn_assets.clear()
            self.session.vision_event_turn_assets.update(self.next_turn_assets)
        except BaseException:
            self.rollback_locked(force=True)
            raise
        self.committed = True

    def rollback(self) -> None:
        with self.session.vision_event_asset_lock:
            self.rollback_locked()

    def rollback_locked(self, *, force: bool = False) -> None:
        if not self.committed and not force:
            return
        self.session.vision_event_image_assets.clear()
        self.session.vision_event_image_assets.update(self.previous_assets)
        self.session.vision_event_turn_assets.clear()
        self.session.vision_event_turn_assets.update(self.previous_turn_assets)
        self.committed = False


_MISSING_CAPABILITY = object()


@dataclass
class AgentSession:
    """Agent 会话"""

    session_id: str
    web_cookies: WebCookieStore = field(default_factory=WebCookieStore, init=False, repr=False, compare=False)
    mcp_cursor_nonce: str = field(default_factory=lambda: uuid.uuid4().hex, init=False, repr=False)
    agent: MultiStepAgent
    mode: str
    capability: OperationCapability = field(
        default=_MISSING_CAPABILITY,  # type: ignore[arg-type]
        repr=False,
    )
    tool_configuration_snapshot: AgentToolConfigurationSnapshot | None = field(
        default=None, repr=False
    )
    event_hub: AgentSessionHub = field(default_factory=AgentSessionHub, repr=False)
    session_hub_entry: SessionHubEntry | None = field(default=None, repr=False)
    event_hub_turn_index: int = field(default=0, repr=False)
    current_agent_name: str = "coordinator_1"
    tool_protocol: str = "legacy_text"
    max_agent_switches_per_turn: int = 2
    active_agent: MultiStepAgent | None = None
    turn_switch_count: int = 0
    has_shared_history: bool = False
    created_at: datetime = field(default_factory=datetime.now)
    last_activity: datetime = field(default_factory=datetime.now)
    aborted: bool = False
    answer_now: bool = False
    accumulated_content: str = ""
    accumulated_thought: str = ""
    has_run: bool = False  # 标记 agent.run() 是否已被调用过（用于控制 reset 行为）
    answering_now: bool = False
    run_in_progress: bool = False
    active_run_scope_ids: list[str] = field(default_factory=list, repr=False)
    timeline_events: list[dict[str, Any]] = field(default_factory=list)
    timeline_event_sinks: list[
        tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any] | None]]
    ] = field(default_factory=list, repr=False)
    behavior_records: dict[str, Any] = field(default_factory=dict)
    receipt_clock: ReceiptClock = field(default_factory=ReceiptClock, init=False, repr=False)
    last_llm_prompt_snapshot: Any | None = None
    last_compactable_llm_messages: list[Any] | None = None
    last_compactable_llm_tools: list[dict] | None = None
    last_compactable_memory_steps: tuple[Any, ...] | None = field(default=None, repr=False)
    last_compactable_agent_name: str | None = None
    compaction_archive: list[dict[str, Any]] = field(default_factory=list)
    is_child_context: bool = False
    vision_automation_binding: Any | None = None
    vision_automation_cleanup_token: Any | None = None
    vision_automation_image_omission_sticky: bool = False
    computer_use_history_omission_stage: Any | None = field(default=None, repr=False)
    computer_use_history_projection_enabled: bool = field(default=False, repr=False)
    # Explicitly armed, in-process calibration side channel. Ordinary sessions
    # retain no screenshot evidence on disk.
    computer_use_calibration_evidence: Any | None = field(default=None, repr=False)
    vision_event_image_assets: dict[str, str] = field(default_factory=dict, repr=False)
    vision_event_turn_assets: dict[int, tuple[str, ...]] = field(default_factory=dict, repr=False)
    vision_event_asset_lock: threading.RLock = field(
        default_factory=threading.RLock, init=False, repr=False
    )
    _run_depth: int = field(default=0, init=False, repr=False)
    _run_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )
    _run_condition: threading.Condition = field(init=False, repr=False)
    _answer_now_in_progress: bool = field(default=False, init=False, repr=False)
    _active_mailbox: AgentMailbox | None = field(default=None, init=False, repr=False)
    _active_child_mailbox_endpoint: Endpoint | None = field(
        default=None, init=False, repr=False
    )
    _published_agent_message_events: set[tuple[str, str, str]] = field(
        default_factory=set, init=False, repr=False
    )

    def __post_init__(self):
        PathPolicy.validate_session_id(self.session_id)
        if self.tool_configuration_snapshot is not None and not isinstance(
            self.tool_configuration_snapshot, AgentToolConfigurationSnapshot
        ):
            raise AgentToolConfigurationError(
                "invalid_tool_configuration",
                "AgentSession requires an immutable tool configuration snapshot",
            )
        # Admission-created sessions always carry a pinned capability.  Keep
        # direct in-process test/inspection sessions constructible without one;
        # every side-effecting wrapper still calls require_capability and
        # therefore remains fail-closed.  The sentinel is normalized to None so
        # cleanup paths do not accidentally treat it as authority.
        if self.capability is _MISSING_CAPABILITY:
            self.capability = None  # type: ignore[assignment]
        if self.capability is not None and not isinstance(self.capability, OperationCapability):
            raise CapabilityError(
                "invalid_capability", "AgentSession capability must be an operation capability"
            )
        if self.capability is not None and self.capability.session_id != self.session_id:
            raise CapabilityError(
                "capability_session_mismatch",
                "AgentSession capability does not match its session identity",
            )
        self._run_condition = threading.Condition(self._run_lock)
        if self.active_agent is None:
            self.active_agent = self.agent

    def abort(self):
        """标记会话为中止状态"""
        with self._run_lock:
            self.aborted = True

    def stage_event_hub_images(
        self,
        turn_index: int,
        images: list[str] | None,
        *,
        evict_prior: bool,
    ) -> StagedEventHubImages:
        """Prepare a reversible asset update without exposing it to subscribers."""

        with self.vision_event_asset_lock:
            asset_ids = tuple(
                f"{self.session_id}:hub-turn-{turn_index}:image-{index}"
                for index, _image in enumerate(images or (), start=1)
            )
            previous_assets = dict(self.vision_event_image_assets)
            previous_turn_assets = dict(self.vision_event_turn_assets)
            next_assets = {} if evict_prior else dict(previous_assets)
            next_turn_assets = {} if evict_prior else dict(previous_turn_assets)
            for asset_id, image in zip(asset_ids, images or (), strict=True):
                next_assets[asset_id] = image
            next_turn_assets[turn_index] = asset_ids
            return StagedEventHubImages(
                session=self,
                asset_ids=asset_ids,
                previous_assets=previous_assets,
                previous_turn_assets=previous_turn_assets,
                next_assets=next_assets,
                next_turn_assets=next_turn_assets,
            )

    def resolve_event_hub_images(self, asset_ids: tuple[str, ...] | list[str]) -> list[str] | None:
        with self.vision_event_asset_lock:
            images = [self.vision_event_image_assets.get(asset_id) for asset_id in asset_ids]
        if any(image is None for image in images):
            return None
        return [image for image in images if image is not None]

    def resolve_event_hub_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Project journal-only image assets without touching Agent memory."""

        resolved_payload = dict(payload)
        event = resolved_payload.get("event")
        if not isinstance(event, dict) or "image_asset_ids" not in event:
            return resolved_payload
        resolved_event = dict(event)
        asset_ids = tuple(resolved_event.get("image_asset_ids") or ())
        images = self.resolve_event_hub_images(asset_ids)
        resolved_event.pop("image_asset_ids", None)
        resolved_event["images"] = images if images is not None else []
        if images is None and resolved_event.get("historical_image_placeholder"):
            resolved_event["historical_image_omitted"] = True
        else:
            resolved_event.pop("historical_image_placeholder", None)
        resolved_payload["event"] = resolved_event
        return resolved_payload

    def release_event_hub_resources(self) -> None:
        """Release only Hub projection resources; model state has another owner."""

        with self.vision_event_asset_lock:
            self.vision_event_image_assets.clear()
            self.vision_event_turn_assets.clear()

    def clear_abort(self):
        """清除中止标志，允许会话继续复用。"""
        self.aborted = False

    def request_answer_now(self):
        """请求立即返回当前累积的内容"""
        self.answer_now = True

    def check_aborted(self) -> bool:
        """检查是否已中止"""
        return self.aborted

    def check_answer_now(self) -> bool:
        """检查是否请求立即返回答案"""
        return self.answer_now

    def reset_answer_now(self):
        """重置 answer_now 标志"""
        self.answer_now = False

    def begin_answer_now(self):
        with self._run_condition:
            self.answering_now = True

    def finish_answer_now(self):
        with self._run_condition:
            self.answering_now = False
            self._answer_now_in_progress = False
            self._run_condition.notify_all()

    def try_begin_answer_now(self) -> bool:
        with self._run_condition:
            if self._answer_now_in_progress:
                return False
            self._answer_now_in_progress = True
            return True

    def capture_active_run_scopes(self) -> frozenset[str]:
        with self._run_condition:
            return frozenset(self.active_run_scope_ids)

    def wait_for_run_scopes(
        self,
        scope_ids: Collection[str],
        cancelled: Callable[[], bool] | None = None,
    ) -> bool:
        pending_scope_ids = frozenset(scope_ids)
        with self._run_condition:
            while pending_scope_ids.intersection(self.active_run_scope_ids):
                if cancelled is not None and cancelled():
                    return False
                self._run_condition.wait(timeout=0.1)
            return cancelled is None or not cancelled()

    def wait_for_disposal_barrier(self, scope_ids: Collection[str]) -> None:
        """Wait for captured runs and externally owned Answer Now cleanup."""

        # Admission is blocked while disposal runs, so full quiescence also
        # catches a worker that registered immediately after this snapshot.
        with self._run_condition:
            while self.active_run_scope_ids or self._answer_now_in_progress:
                self._run_condition.wait(timeout=0.1)

    def begin_run(self) -> str:
        with self._run_lock:
            run_scope_id = uuid.uuid4().hex
            self._run_depth += 1
            self.run_in_progress = True
            self.active_run_scope_ids.append(run_scope_id)
            return run_scope_id

    def next_event_hub_turn_index(self) -> int:
        """Allocate UI-journal turn order without touching model-visible state."""

        with self._run_lock:
            self.event_hub_turn_index += 1
            return self.event_hub_turn_index

    def finish_run(self, run_scope_id: str | None = None):
        with self._run_lock:
            if run_scope_id is None:
                return
            try:
                self.active_run_scope_ids.remove(run_scope_id)
            except ValueError:
                return
            run_abort_manager.cleanup(run_scope_id)
            if self._run_depth > 0:
                self._run_depth -= 1
            self.run_in_progress = self._run_depth > 0
            self._run_condition.notify_all()

    def abort_active_runs(self) -> None:
        with self._run_lock:
            for run_scope_id in list(self.active_run_scope_ids):
                run_abort_manager.abort(run_scope_id)

    def rollback_run_state(
        self,
        baseline_step_count: int,
        baseline_has_run: bool,
        baseline_state,
    ) -> None:
        """回滚本轮 stop 前新增的临时状态，同时保留当前轮已可见上下文。"""
        preserved_current_turn = False
        if hasattr(self.agent, "memory") and hasattr(self.agent.memory, "steps"):
            all_steps = list(self.agent.memory.steps)
            preserved_steps = list(all_steps[:baseline_step_count])
            current_turn_steps = list(all_steps[baseline_step_count:])

            for step in current_turn_steps:
                if isinstance(step, TaskStep):
                    preserved_steps.append(step)
                    preserved_current_turn = True
                    continue

                if isinstance(step, (AsyncToolResultStep, AgentMessageStep)):
                    preserved_steps.append(step)
                    preserved_current_turn = True
                    continue

                if not isinstance(step, ActionStep):
                    continue

                # Completed tool observations are canonical history. Stop only
                # changes the unfinished worker's lifecycle/partial output.
                if (step.observations is not None or step.observations_images or step.error is not None or step.is_final_answer
                        or (getattr(self, "tool_protocol", "legacy_text") == "qwen35-native"
                            and getattr(step, "canonical_tool_results", None))):
                    preserved_steps.append(step)
                    preserved_current_turn = True
                    continue
                has_visible_output = bool(step.model_output or step.observations or step.error)
                if not has_visible_output:
                    continue

                interrupted_step = copy(step)
                interrupted_step.observations = None
                interrupted_step.observations_images = None
                interrupted_step.action_output = None
                interrupted_step.token_usage = None
                interrupted_step.error = None
                interrupted_step.is_final_answer = False
                setattr(interrupted_step, "_interrupted_by_stop", True)
                preserved_steps.append(interrupted_step)
                preserved_current_turn = True

            self.agent.memory.steps = preserved_steps
        if baseline_state is not None and hasattr(self.agent, "state"):
            self.agent.state = baseline_state
        self.has_run = baseline_has_run or preserved_current_turn
        self.answer_now = False
        self.answering_now = False
        self.clear_abort()


class SessionStore:
    """内存会话存储"""

    def __init__(
        self,
        session_hub_runtime: SessionHubRuntime | None = None,
        session_base_dir: str | Path | None = None,
    ):
        self._sessions: dict[str, AgentSession] = {}
        self._cycle_pins: dict[str, set[str]] = {}
        self._lock = threading.Lock()
        self._session_hub_runtime = session_hub_runtime
        self._session_base_dir = (
            None
            if session_base_dir is None
            else Path(session_base_dir).expanduser().resolve(strict=False)
        )

    def cleanup_orphan_session_images(self, session_id: str) -> bool:
        """Best-effort cleanup for a validated ID with no in-memory session."""
        PathPolicy.validate_session_id(session_id)
        if self._session_base_dir is None:
            return False
        try:
            policy = PathPolicy(
                file_operation_roots=(),
                session_base_dir=self._session_base_dir,
            )
            removed = policy.cleanup_session_dir(session_id)
        except (OSError, PathPolicyError) as error:
            logger.warning("Rejected orphan session-image cleanup: %s", error)
            return False
        if removed:
            logger.info("已清理孤儿会话图片目录: %s", policy.validate_session_dir(session_id))
        return removed

    def _register_session_hub_locked(self, session: AgentSession) -> bool:
        runtime = self._session_hub_runtime
        if runtime is None:
            return True
        existing = runtime.resolve(session.session_id)
        if existing is not None:
            if existing.kind != "agent" or existing.hub is not session.event_hub:
                return False
            session.session_hub_entry = existing
            return True
        try:
            session.session_hub_entry = runtime.register(
                session_id=session.session_id,
                kind="agent",
                hub=session.event_hub,
                resolve_payload=session.resolve_event_hub_payload,
                release_resources=session.release_event_hub_resources,
            )
        except SessionHubConflict:
            return False
        return True

    def ensure_session_hub_registered(
        self,
        session: AgentSession,
        runtime: SessionHubRuntime | None = None,
    ) -> SessionHubEntry:
        """Register the exact stored Agent Hub in the process directory."""

        with self._lock:
            if self._sessions.get(session.session_id) is not session:
                raise RuntimeError("Agent admission session changed")
            if runtime is not None:
                if (
                    self._session_hub_runtime is not None
                    and self._session_hub_runtime is not runtime
                ):
                    raise RuntimeError("Agent SessionStore runtime changed")
                self._session_hub_runtime = runtime
            if self._session_hub_runtime is None:
                raise RuntimeError("shared Session Hub runtime is unavailable")
            if not self._register_session_hub_locked(session):
                raise SessionHubConflict(session.session_id)
            entry = session.session_hub_entry
            if entry is None:
                raise RuntimeError("Agent Session Hub registration is missing")
            return entry

    def _release_session_hub(self, session: AgentSession, reason: str) -> None:
        session.event_hub.close(reason)
        entry = session.session_hub_entry
        runtime = self._session_hub_runtime
        if entry is not None and runtime is not None:
            runtime.release_if_same(entry)
        else:
            session.event_hub.release()

    def get(self, session_id: str) -> AgentSession | None:
        PathPolicy.validate_session_id(session_id)
        with self._lock:
            session = self._sessions.get(session_id)
        if session:
            session.last_activity = datetime.now()
        return session

    def put(self, session: AgentSession):
        PathPolicy.validate_session_id(session.session_id)
        with self._lock:
            if not self._register_session_hub_locked(session):
                raise SessionHubConflict(session.session_id)
            self._sessions[session.session_id] = session

    def put_if_absent(self, session: AgentSession) -> bool:
        """Insert one exact session only when its ID is still unoccupied."""

        PathPolicy.validate_session_id(session.session_id)
        with self._lock:
            if session.session_id in self._sessions:
                return False
            if not self._register_session_hub_locked(session):
                return False
            self._sessions[session.session_id] = session
            return True

    def delete(self, session_id: str):
        PathPolicy.validate_session_id(session_id)
        with self._lock:
            removed = self._sessions.pop(session_id, None)
        if removed is not None:
            self._release_session_hub(removed, "session_deleted")
        if removed is not None:
            _cleanup_session_images(session_id, capability=removed.capability)
        else:
            self.cleanup_orphan_session_images(session_id)

    def delete_if_same(self, session_id: str, expected: AgentSession) -> bool:
        """Delete only the exact pinned object, never a same-ID replacement."""

        PathPolicy.validate_session_id(session_id)
        with self._lock:
            if self._sessions.get(session_id) is not expected:
                return False
            self._sessions.pop(session_id, None)
        self._release_session_hub(expected, "session_deleted")
        _cleanup_session_images(session_id, capability=expected.capability)
        return True

    def pin_cycle_session(self, owner_id: str, session_id: str) -> None:
        """Keep each Cycle-owned context alive even during day-long waits."""
        with self._lock:
            self._cycle_pins.setdefault(owner_id, set()).add(session_id)

    def unpin_cycle_owner(self, owner_id: str) -> None:
        with self._lock:
            self._cycle_pins.pop(owner_id, None)

    def cycle_pinned_session_ids(self) -> frozenset[str]:
        with self._lock:
            return frozenset(sid for ids in self._cycle_pins.values() for sid in ids)

    def cleanup_expired(
        self,
        ttl_minutes: int,
        *,
        protected_session_ids: frozenset[str] = frozenset(),
    ) -> tuple[str, ...]:
        """清理过期 session"""
        now = datetime.now()
        with self._lock:
            cycle_pins = {sid for ids in self._cycle_pins.values() for sid in ids}
            expired = [
                (sid, session)
                for sid, session in self._sessions.items()
                if sid not in protected_session_ids
                and sid not in cycle_pins
                and not session.run_in_progress
                and not session.event_hub.has_active_producer
                and (now - session.last_activity).total_seconds() > ttl_minutes * 60
            ]
            for sid, _ in expired:
                del self._sessions[sid]
        for sid, session in expired:
            self._release_session_hub(session, "session_ttl_expired")
            _cleanup_session_images(sid, capability=session.capability)
            logger.info(f"Session {sid} 已过期清理")
        return tuple(sid for sid, _ in expired)

    @property
    def active_count(self) -> int:
        with self._lock:
            return len(self._sessions)

    def session_ids(self) -> tuple[str, ...]:
        """Return a stable, thread-safe snapshot of stored session IDs."""
        with self._lock:
            return tuple(self._sessions)

    def exact_items(self) -> tuple[tuple[str, AgentSession], ...]:
        """Return pinned identities without refreshing their TTL timestamps."""

        with self._lock:
            return tuple(self._sessions.items())


# ============================================================
# Agent Runner
# ============================================================


def _chat_messages_to_backend_messages(chat_messages) -> list:
    """Convert smolagents ChatMessage objects into backend.llm_service.Message objects.

    Per spec §5.4:
      - role: ChatMessage.role is a MessageRole enum, .value gives the string.
        TOOL_CALL -> "assistant", TOOL_RESPONSE -> "user".
      - content: ChatMessage.content is list[dict] (multimodal shape); compact path
        does not carry images, so flatten to str by joining text parts.
    """
    from ..llm_service import Message
    if any(isinstance(cm, Message) or getattr(cm, "tool_call_id", None) is not None or getattr(cm, "role", None) == "tool"
           or getattr(cm, "tool_calls", None) or getattr(cm, "reasoning_content", None) for cm in chat_messages):
        return canonicalize_model_messages(chat_messages)
    from ..llm_service import Message

    out = []
    for cm in chat_messages:
        # role
        role_obj = cm.role
        if hasattr(role_obj, "value"):
            role_str = role_obj.value
        else:
            role_str = str(role_obj)
        # smolagents uses 'tool-call' / 'tool-response' for the tool turns;
        # the rest of our pipeline expects 'assistant' / 'user'.
        if role_str in ("tool-call", "tool_call"):
            role_str = "assistant"
        elif role_str in ("tool-response", "tool_response"):
            role_str = "user"

        # content
        content = cm.content
        if isinstance(content, list):
            text_parts = [
                item.get("text", "")
                for item in content
                if isinstance(item, dict) and item.get("type") == "text"
            ]
            content = "\n".join(p for p in text_parts if p)
        elif content is None:
            content = ""
        elif not isinstance(content, str):
            content = str(content)

        out.append(Message(role=role_str, content=content))
    return out


class AgentRunner:
    """Agent 调度器，负责构建 Agent 和管理执行"""

    def __init__(
        self,
        llm_service: LLMService,
        config: AppConfig,
        compact_orchestrator=None,
        session_hub_runtime: SessionHubRuntime | None = None,
        mcp_runtime=None,
    ):
        self.llm_service = llm_service
        self.config = config
        self.mcp_runtime = mcp_runtime
        self._mcp_cleanup_tasks = set()
        self._mcp_cleanup_pending = {}
        try:
            self._mcp_host_loop = asyncio.get_running_loop()
        except RuntimeError:
            self._mcp_host_loop = None
        self._mcp_cleanup_failures = {}
        self._mcp_admissions_sealed = False
        self.tool_catalog = build_business_tool_catalog(
            config, mcp_catalog=getattr(mcp_runtime, "catalog", None),
            mcp_disclosure=getattr(getattr(mcp_runtime, "config", None), "disclosure", None),
        )
        self.default_tool_configuration_snapshot = self.tool_catalog.resolve_candidate(None)
        self._validate_configured_profile_prompts()
        self.sessions = SessionStore(
            session_hub_runtime=session_hub_runtime,
            session_base_dir=getattr(
                getattr(config, "agent", None), "session_temp_base_dir", None
            ),
        )
        self.session_hub_runtime = session_hub_runtime
        self.model = LocalLLMModel(
            llm_service=llm_service,
            model_id=config.model.model_name,
        )
        self.compact_orchestrator = compact_orchestrator
        # Bound by the application lifespan; child/tool/compact paths never
        # prepare ordinary top-level user turns themselves.
        self.local_memory_service = None
        self._local_memory_template_snapshots: dict[str, tuple[bool, str | None]] = {}
        self.child_agent_runs: dict[str, ChildAgentRun] = {}
        self.child_agent_sessions_by_key: dict[tuple[str, str], str] = {}
        self._retained_child_replay_ids: set[str] = set()
        self._mailbox_workers: dict[str, dict[str, ChildWorker]] = {}
        self._child_agent_lock = threading.Lock()
        self._child_context_creation_lock = threading.Lock()
        self._agent_admission_lock = threading.Lock()
        self._pending_agent_admissions: dict[str, AgentRequestAdmissionStage] = {}
        self._session_disposal_tasks: dict[
            str, tuple[AgentSession, asyncio.Task[dict[str, str]]]
        ] = {}

    def _cancel_mcp_scopes(self, session, scopes=None):
        runtime = getattr(self, "mcp_runtime", None)
        if runtime is not None:
            runtime.cancel_scopes(session, session.capture_active_run_scopes() if scopes is None else scopes)

    async def _close_mcp_context(self, session):
        runtime = getattr(self, "mcp_runtime", None)
        if runtime is None:
            return
        key = id(session)
        self._mcp_cleanup_pending[key] = session
        try:
            receipt = await runtime.close_context(session)
            if not receipt.ok:
                self._mcp_cleanup_failures[key] = receipt
                raise RuntimeError("MCP context cleanup remains pending or failed")
            self._mcp_cleanup_pending.pop(key, None)
            self._mcp_cleanup_failures.pop(key, None)
        except BaseException as exc:
            self._mcp_cleanup_failures[key] = exc
            raise

    def _schedule_mcp_context_close(self, session):
        if getattr(self, "mcp_runtime", None) is None:
            return
        self._mcp_cleanup_pending[id(session)] = session
        loop = self._mcp_host_loop
        if loop is None or loop.is_closed():
            return  # retained for explicit shutdown/retry, never forgotten
        def schedule():
            task = loop.create_task(self._close_mcp_context(session))
            self._mcp_cleanup_tasks.add(task)
            def settled(done):
                self._mcp_cleanup_tasks.discard(done)
                if not done.cancelled():
                    done.exception()  # failure ownership stays in pending/failures
            task.add_done_callback(settled)
        loop.call_soon_threadsafe(schedule)

    async def shutdown(self):
        with self._agent_admission_lock:
            self._mcp_admissions_sealed = True
        sessions = self.sessions.exact_items()
        for _, session in sessions:
            self._cancel_mcp_scopes(session)
        outcomes = await asyncio.gather(*(self.dispose_session_exact(sid, expected_session=session)
            for sid, session in sessions if not session.is_child_context), return_exceptions=True)
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                logger.error("Agent shutdown disposal incomplete: %s", outcome)
        pending = tuple(self._mcp_cleanup_pending.values())
        await asyncio.gather(*(self._close_mcp_context(session) for session in pending), return_exceptions=True)
        if self._mcp_cleanup_tasks:
            await asyncio.gather(*tuple(self._mcp_cleanup_tasks), return_exceptions=True)
        runtime = getattr(self, "mcp_runtime", None)
        if runtime is not None:
            receipt = await runtime.shutdown()
            if not receipt.ok:
                logger.error("MCP shutdown cleanup remains pending/failed")
            return receipt

    def _is_session_disposal_active(self, session_id: str) -> bool:
        return session_id in self._session_disposal_tasks

    def try_acquire_answer_now(
        self,
        session_id: str,
        *,
        expected_session: AgentSession | None = None,
    ) -> tuple[str, AgentSession | None]:
        """Atomically exclude disposal and acquire Answer Now ownership."""

        with self._agent_admission_lock:
            session = self.sessions.get(session_id)
            if expected_session is not None and session is not expected_session:
                return "busy", None
            if session is None:
                return "not_found", None
            if self._is_session_disposal_active(session_id):
                return "busy", None
            if not session.try_begin_answer_now():
                return "busy", None
            return "acquired", session

    def _get_profile_prompt_bundle(self, profile_name: str) -> dict:
        prompt_bundle = getattr(self.config.agent_prompts, profile_name, None)
        if not isinstance(prompt_bundle, dict) or not prompt_bundle:
            raise ValueError(f"Prompt bundle for profile '{profile_name}' is not configured")
        return prompt_bundle

    def _profile_prompt_templates(self, profile_name: str, dialect: str) -> dict:
        """Choose a complete profile template without upgrading retained contexts."""
        bundle = self._get_profile_prompt_bundle(profile_name)
        if dialect == "legacy_text":
            compatibility = self.config.agent_prompts.legacy_prompt_compatibility
            templates = bundle.get("legacy_prompt_templates")
            if templates is None:
                templates = compatibility.get("profiles", {}).get(profile_name)
            if templates is None:
                raise ValueError(f"{profile_name}.legacy_prompt_templates is required for legacy context")
        else:
            templates = bundle.get("prompt_templates")
        if not isinstance(templates, dict) or not isinstance(templates.get("system_prompt"), str) or not templates["system_prompt"].strip():
            raise ValueError(f"{profile_name}.prompt_templates.system_prompt is required")
        if dialect == "qwen35-native":
            def owned_strings(value):
                if isinstance(value, str):
                    yield value
                elif isinstance(value, dict):
                    for nested in value.values():
                        yield from owned_strings(nested)
            native_fields = "\n".join(owned_strings({"instructions": bundle.get("instructions", ""), "templates": templates}))
            if _native_prompt_execution_conflict(native_fields):
                raise ValueError(f"{profile_name} native prompt contains legacy execution syntax")
            if "{{ native_tool_protocol_prompt }}" not in templates["system_prompt"]:
                templates = {**templates, "system_prompt": "{{ native_tool_protocol_prompt }}\n" + templates["system_prompt"]}
        return templates

    def _validate_configured_profile_prompts(self) -> None:
        """Fail fast at startup if an enabled configurable profile leaks tools or fails to render."""
        enabled_profiles = set(
            getattr(getattr(self.config, "agent", None), "enabled_agent_profiles", ()) or ()
        )
        configurable = [
            profile for profile in ("manager_agent", "basic_agent")
            if profile in enabled_profiles
        ]
        if not configurable:
            return

        from jinja2 import StrictUndefined, Template

        tool_protocol = getattr(
            getattr(self.config, "inference", None), "tool_protocol", "legacy_text"
        )
        is_native = tool_protocol == "qwen35-native"
        agent_prompts = getattr(self.config, "agent_prompts", None)
        if agent_prompts is None:
            return
        native_protocol_prompt = (
            getattr(agent_prompts, "native_tool_protocol_prompt", "")
            if is_native
            else ""
        )
        legacy_compat = getattr(agent_prompts, "legacy_prompt_compatibility", None)
        shared_business_protocol = (
            legacy_compat.get("business_tool_protocol", "")
            if not is_native and isinstance(legacy_compat, dict)
            else getattr(agent_prompts, "business_tool_protocol", "")
        )
        agent_python_executable = (
            getattr(getattr(self.config, "agent", None), "python_executable", None)
            or "~/.agent/bin/python"
        )
        try:
            resolved_python_path = EnvironmentBuilder._expand_absolute(
                agent_python_executable, "python_executable"
            )
        except Exception:
            resolved_python_path = Path(agent_python_executable).expanduser()
        async_cfg = getattr(getattr(self.config, "agent", None), "async_tool_execution", None)
        async_enabled = bool(getattr(async_cfg, "enabled", True))
        async_threshold = format_timeout_seconds(
            float(getattr(async_cfg, "timeout_threshold_seconds", 120.0))
        )
        max_parallel_children = getattr(
            getattr(self.config, "agent", None), "manager_agent_max_parallel_children", 4
        )
        gateway_instructions = getattr(
            self.default_tool_configuration_snapshot,
            "mcp_gateway_instructions",
            DEFAULT_MCP_GATEWAY_INSTRUCTIONS,
        )

        class _StartupToolStub:
            def __init__(self, name: str) -> None:
                self.name = name

            def to_tool_calling_prompt(self) -> str:
                return f"{self.name}: stub"

        available_names = [
            name for name in BUSINESS_TOOL_NAMES
            if name in self.tool_catalog.available_tool_names
        ]
        stub_tools = {name: _StartupToolStub(name) for name in available_names}
        control_stub_tools = {
            name: _StartupToolStub(name)
            for name in (
                "final_answer",
                "dispatching_parallel_agent",
                "send_child_message",
                "send_manager_message",
            )
        }

        for profile_name in configurable:
            bundle = getattr(agent_prompts, profile_name, None)
            if not isinstance(bundle, dict) or not bundle:
                continue
            try:
                templates = self._profile_prompt_templates(profile_name, tool_protocol)
            except ValueError as exc:
                raise AgentToolConfigurationError(
                    "tool_prompt_render_failed",
                    f"{profile_name} prompt template validation failed: {exc}",
                ) from exc
            try:
                compiled = Template(templates["system_prompt"], undefined=StrictUndefined)
            except Exception as exc:
                raise AgentToolConfigurationError(
                    "tool_prompt_render_failed",
                    f"failed to compile {profile_name} system_prompt: {exc}",
                ) from exc

            if profile_name == "manager_agent":
                context_variants: tuple[tuple[str, tuple[str, ...]], ...] = (
                    (
                        "manager_agent",
                        (
                            "final_answer",
                            "dispatching_parallel_agent",
                            "send_child_message",
                        ),
                    ),
                )
            elif profile_name == "basic_agent":
                context_variants = (
                    ("basic_agent", ("final_answer",)),
                    (
                        "basic_agent (direct child)",
                        ("final_answer", "send_manager_message"),
                    ),
                )
            else:
                context_variants = ((profile_name, ()),)

            default_plan = getattr(self.default_tool_configuration_snapshot, profile_name)
            candidate_plans = [
                self.tool_catalog._plan(()),
                default_plan,
                *(self.tool_catalog._plan((name,)) for name in available_names),
            ]
            seen_selections: set[tuple[str, ...]] = set()
            for plan in candidate_plans:
                if plan.tool_names in seen_selections:
                    continue
                seen_selections.add(plan.tool_names)
                selected_names = set(plan.tool_names)
                selected_tools = {name: stub_tools[name] for name in plan.tool_names}
                for context_label, control_names in context_variants:
                    visible_tools = dict(selected_tools)
                    for control_name in control_names:
                        visible_tools[control_name] = control_stub_tools[control_name]
                    try:
                        rendered = compiled.render(
                            tools=visible_tools,
                            prompt_visible_tools=visible_tools,
                            managed_agents={},
                            custom_instructions=bundle.get("instructions"),
                            agent_python_executable=agent_python_executable,
                            agent_python_resolved_executable=str(resolved_python_path),
                            agent_python_bin_dir=str(resolved_python_path.parent),
                            agent_python_venv_dir=str(resolved_python_path.parent.parent),
                            manager_agent_max_parallel_children=max_parallel_children,
                            native_tool_protocol_prompt=native_protocol_prompt,
                            business_tool_protocol=shared_business_protocol if plan.tool_names else "",
                            selected_tool_prompt_modules=plan.tool_modules,
                            selected_combination_prompt_modules=plan.combination_modules,
                            selected_business_tools=selected_tools,
                            async_tool_enabled=async_enabled,
                            async_tool_timeout_threshold_seconds=async_threshold,
                        )
                    except Exception as exc:
                        raise AgentToolConfigurationError(
                            "tool_prompt_render_failed",
                            f"failed to render {context_label} system_prompt: {exc}",
                        ) from exc
                    if gateway_instructions:
                        rendered = f"{rendered}\n\n{gateway_instructions}"
                    if is_native and _native_prompt_execution_conflict(rendered):
                        raise AgentToolConfigurationError(
                            "tool_prompt_render_failed",
                            f"{context_label} native prompt contains incompatible legacy execution syntax",
                        )
                    for business_name in _business_tool_names_in_text(rendered):
                        if business_name not in selected_names:
                            raise AgentToolConfigurationError(
                                "tool_prompt_render_failed",
                                f"unselected business tool {business_name!r} leaked into {context_label} rendered prompt",
                            )

    @staticmethod
    def _make_child_identity_id(manager_session_id: str, child_name: str) -> str:
        safe_parent = re.sub(r"[^A-Za-z0-9_.-]+", "-", manager_session_id).strip("-._")
        parent_digest = hashlib.sha256(manager_session_id.encode("utf-8")).hexdigest()[:12]
        safe_parent = safe_parent or "manager"
        safe_child = re.sub(r"[^A-Za-z0-9_.:-]+", "-", child_name).strip("-._:")
        safe_child = safe_child or "child"
        if safe_child == child_name:
            identity = f"{safe_parent}-{parent_digest}-child-{safe_child}"
            if len(identity) <= 128:
                return identity
        else:
            child_digest = hashlib.sha256(child_name.encode("utf-8")).hexdigest()[:12]
            identity = f"{safe_parent}-{parent_digest}-child-{safe_child}-{child_digest}"
            if len(identity) <= 128:
                return identity

        # Keep the existing readable identity for normal inputs.  At the
        # dispatch contract maximum, reserve enough room for deterministic
        # digests of both raw inputs so truncation cannot alias two children.
        child_digest = hashlib.sha256(child_name.encode("utf-8")).hexdigest()[:16]
        return f"{safe_parent[:31]}-{parent_digest}-child-{safe_child[:60]}-{child_digest}"

    def _ensure_profile_enabled(self, profile_name: str) -> None:
        if profile_name not in self.config.agent.enabled_agent_profiles:
            raise ValueError(f"Agent profile '{profile_name}' is not enabled")

    def _require_manager_tool_snapshot(
        self, manager_session: AgentSession, *, operation: str
    ) -> AgentToolConfigurationSnapshot:
        snapshot = manager_session.tool_configuration_snapshot
        if snapshot is not None:
            return snapshot
        audit_record = {
            "event": "manager_snapshot_missing",
            "operation": operation,
            "manager_session_id": manager_session.session_id,
        }
        manager_session.behavior_records.setdefault(
            "tool_configuration_audit", []
        ).append(audit_record)
        logger.error(
            "Manager tool snapshot missing: manager=%s operation=%s",
            manager_session.session_id,
            operation,
        )
        raise AgentToolConfigurationError(
            "tool_configuration_locked",
            "Manager Agent session has no frozen tool configuration",
        )

    def _assert_child_tool_snapshot_matches_manager(
        self,
        manager_session: AgentSession,
        child_session: AgentSession,
        *,
        operation: str,
    ) -> AgentToolConfigurationSnapshot:
        """Fail closed before a child shell can reuse or rebuild with drift."""

        expected = self._require_manager_tool_snapshot(
            manager_session,
            operation=operation,
        )
        actual = child_session.tool_configuration_snapshot
        if (
            actual is not None
            and actual.fingerprint == expected.fingerprint
            and actual.basic_agent == expected.basic_agent
        ):
            return expected

        audit_record = {
            "event": "child_snapshot_mismatch",
            "operation": operation,
            "child_session_id": child_session.session_id,
            "expected_fingerprint": expected.fingerprint,
            "actual_fingerprint": actual.fingerprint if actual is not None else None,
        }
        manager_session.behavior_records.setdefault(
            "tool_configuration_audit", []
        ).append(audit_record)
        logger.error(
            "Child tool snapshot mismatch: manager=%s child=%s operation=%s "
            "expected=%s actual=%s",
            manager_session.session_id,
            child_session.session_id,
            operation,
            expected.fingerprint,
            actual.fingerprint if actual is not None else "<missing>",
        )
        raise AgentToolConfigurationError(
            "tool_configuration_locked",
            "Child Agent tool configuration does not match its manager session",
        )

    def _filter_tools_for_profile(self, profile_name: str, tools: list) -> list:
        if profile_name in {"manager_agent", "basic_agent"}:
            raise RuntimeError(
                "manager/basic tool filtering requires an explicit frozen tool snapshot"
            )
        allowed_tools = PROFILE_TOOL_ALLOWLIST.get(profile_name)
        if allowed_tools is None:
            return tools
        return [tool for tool in tools if tool.name in allowed_tools]

    @staticmethod
    def _validate_manager_child_dispatch(child_id: str, task: str) -> tuple[str, str]:
        validate_child_id(child_id)
        if not isinstance(task, str) or len(re.sub(r"\s+", "", task)) < 10:
            raise ValueError("task must contain at least 10 non-space characters")
        return child_id, task

    def _build_dispatching_parallel_agent_tool(
        self, session: AgentSession | None
    ) -> Tool:
        runner = self

        class DispatchingParallelAgentTool(Tool):
            name = "dispatching_parallel_agent"
            description = (
                "Dispatch exactly one basic_agent child. The exact same child_id reuses "
                "that child context in a later turn; a different child_id creates a fresh context."
            )
            inputs = {
                "child_id": {
                    "type": "string",
                    "description": "Stable manager-scoped child identity.",
                },
                "task": {
                    "type": "string",
                    "description": "Self-contained English task briefing for exactly one child.",
                },
            }
            output_type = "any"

            def forward(
                self,
                child_id: str,
                task: str,
            ) -> ManagerChildDispatchOutcome:
                manager_session = session
                if manager_session is None:
                    current_session_id = current_session_context.get()
                    if current_session_id:
                        manager_session = runner.sessions.get(current_session_id)
                if manager_session is None:
                    raise ValueError("manager session is required")
                call_id = current_tool_call_context.get_call_id()
                turn_dispatch_id = current_tool_call_context.get_turn_dispatch_id()
                if not call_id or not turn_dispatch_id:
                    raise RuntimeError("dispatch tool requires turn execution context")
                return runner._run_async_blocking(
                    runner._dispatching_parallel_agent_for_session(
                        manager_session,
                        child_id,
                        task,
                        turn_dispatch_id=turn_dispatch_id,
                        call_id=call_id,
                    )
                )

        tool = DispatchingParallelAgentTool()
        tool._manager_session = session
        tool._runner = runner
        return tool

    def _build_send_child_message_tool(
        self, session: AgentSession | None
    ) -> Tool:
        runner = self

        class SendChildMessageTool(Tool):
            name = "send_child_message"
            description = (
                "Send an asynchronous follow-up instruction or reply to an active direct "
                "child assignment identified by its exact assignment_id."
            )
            inputs = {
                "assignment_id": {
                    "type": "string",
                    "description": "Exact assignment_id from the child's dispatch receipt.",
                },
                "message": {
                    "type": "string",
                    "description": "Non-empty instruction or reply message body.",
                },
                "reply_to": {
                    "type": "string",
                    "nullable": True,
                    "description": "Optional message_id from that child assignment being replied to.",
                },
            }
            output_type = "string"

            def forward(
                self,
                assignment_id: str,
                message: str,
                reply_to: str | None = None,
            ) -> str:
                manager_session = session
                if manager_session is None:
                    current_session_id = current_session_context.get()
                    if current_session_id:
                        manager_session = runner.sessions.get(current_session_id)
                if manager_session is None or getattr(
                    manager_session, "is_child_context", False
                ):
                    raise RuntimeError(
                        "send_child_message requires an active bound manager mailbox context"
                    )
                mailbox = getattr(manager_session, "_active_mailbox", None)
                if mailbox is None or mailbox.manager.owner is not manager_session:
                    raise RuntimeError(
                        "send_child_message requires an active bound manager mailbox context"
                    )
                call_id = current_tool_call_context.get_call_id()
                if not call_id:
                    raise RuntimeError(
                        "send_child_message requires turn execution context"
                    )
                kind = "reply" if reply_to is not None else "instruction"
                step_num = int(
                    getattr(getattr(manager_session, "agent", None), "step_number", 0)
                )
                receipt = mailbox.send(
                    mailbox.manager,
                    assignment_id,
                    kind,
                    message,
                    send_key=(mailbox.run_id, step_num, call_id),
                    reply_to=reply_to,
                )
                if receipt.status == "queued" and receipt.message_id:
                    envelope = mailbox.get_envelope(receipt.message_id)
                    if envelope is not None:
                        info = mailbox.get_assignment_info(envelope.assignment_id)
                        c_run = (
                            info.child_run
                            if info is not None and isinstance(info.child_run, ChildAgentRun)
                            else None
                        )
                        runner._publish_manager_agent_message_event(
                            manager_session,
                            envelope,
                            delivery_state="queued",
                            child_run_id=c_run.child_run_id if c_run is not None else "",
                            child_name=(
                                c_run.child_name
                                if c_run is not None
                                else (info.child_id if info is not None else "")
                            ),
                            orchestration_id=(
                                c_run.orchestration_id or ""
                                if c_run is not None
                                else ""
                            ),
                        )
                return format_send_receipt(receipt)

        tool = SendChildMessageTool()
        tool._manager_session = session
        tool._runner = runner
        return tool

    def _build_send_manager_message_tool(
        self, session: AgentSession | None
    ) -> Tool:
        runner = self

        class SendManagerMessageTool(Tool):
            name = "send_manager_message"
            description = (
                "Send a non-blocking progress update or question to your manager for "
                "your current assignment."
            )
            inputs = {
                "kind": {
                    "type": "string",
                    "enum": ["progress", "question"],
                    "description": "Message kind: 'progress' or 'question'.",
                },
                "message": {
                    "type": "string",
                    "description": "Non-empty progress update or question body.",
                },
            }
            output_type = "string"

            def forward(
                self,
                kind: str,
                message: str,
            ) -> str:
                child_session = session
                if child_session is None:
                    current_session_id = current_session_context.get()
                    if current_session_id:
                        child_session = runner.sessions.get(current_session_id)
                if child_session is None or not getattr(
                    child_session, "is_child_context", False
                ):
                    raise RuntimeError(
                        "send_manager_message requires a bound direct-child mailbox context"
                    )
                endpoint = getattr(
                    child_session, "_active_child_mailbox_endpoint", None
                )
                if (
                    not isinstance(endpoint, Endpoint)
                    or endpoint.role != "child"
                    or not endpoint.assignment_id
                ):
                    raise RuntimeError(
                        "send_manager_message requires a bound direct-child mailbox context"
                    )
                call_id = current_tool_call_context.get_call_id()
                if not call_id:
                    raise RuntimeError(
                        "send_manager_message requires turn execution context"
                    )
                mailbox = endpoint._mailbox
                step_num = int(
                    getattr(getattr(child_session, "agent", None), "step_number", 0)
                )
                receipt = mailbox.send(
                    endpoint,
                    endpoint.assignment_id,
                    kind,
                    message,
                    send_key=(mailbox.run_id, step_num, call_id),
                )
                if receipt.status == "queued" and receipt.message_id:
                    envelope = mailbox.get_envelope(receipt.message_id)
                    if envelope is not None:
                        c_run = (
                            endpoint.owner
                            if isinstance(endpoint.owner, ChildAgentRun)
                            else None
                        )
                        if c_run is not None:
                            runner._publish_child_agent_message_event(
                                c_run,
                                envelope,
                                delivery_state="queued",
                                orchestration_id=c_run.orchestration_id or "",
                            )
                return format_send_receipt(receipt)

        tool = SendManagerMessageTool()
        tool._child_session = session
        tool._runner = runner
        return tool

    def _run_async_blocking(self, coro):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro)

        result: dict[str, Any] = {}

        def _run_in_thread() -> None:
            try:
                result["value"] = asyncio.run(coro)
            except BaseException as exc:
                result["error"] = exc

        thread = threading.Thread(
            target=_run_in_thread,
            name="manager-dispatch-tool-loop",
            daemon=True,
        )
        thread.start()
        thread.join()
        if "error" in result:
            raise result["error"]
        return result.get("value")

    def _append_manager_dispatch_timeline_event(
        self, manager_session: AgentSession, kind: str, **event_fields: Any
    ) -> dict[str, Any]:
        event = {"kind": kind, "source": "manager_agent", **event_fields}
        self._append_timeline_event(manager_session, event)
        self._emit_timeline_event_to_active_sinks(manager_session, event)
        return event

    @staticmethod
    def _emit_timeline_event_to_active_sinks(
        session: AgentSession, event: dict[str, Any]
    ) -> None:
        for loop, queue in list(session.timeline_event_sinks):
            try:
                loop.call_soon_threadsafe(
                    queue.put_nowait,
                    {"type": "timeline_event", "event": event},
                )
            except RuntimeError:
                pass

    def _append_manager_child_update(
        self,
        manager_session: AgentSession,
        child_run: ChildAgentRun,
        status: str,
        *,
        final_preview: str | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "dispatch_id": child_run.dispatch_id,
            "child_run_id": child_run.child_run_id,
            "child_name": child_run.child_name,
            "call_id": child_run.call_id,
            "status": status,
            "assigned_task": child_run.assigned_task,
            "href": f"/agent/child/{child_run.child_run_id}",
        }
        if child_run.assignment_id is not None:
            fields["assignment_id"] = child_run.assignment_id
        if child_run.orchestration_id is not None:
            fields["orchestration_id"] = child_run.orchestration_id
        if final_preview:
            fields["final_preview"] = final_preview[:500]
        if error:
            fields["error"] = error
        return self._append_manager_dispatch_timeline_event(
            manager_session, "manager_child_agent_update", **fields
        )

    def _publish_manager_agent_message_event(
        self,
        manager_session: AgentSession,
        envelope: Envelope,
        *,
        delivery_state: str,
        child_run_id: str,
        child_name: str,
        orchestration_id: str,
        failure_reason: str | None = None,
        failed_message_ids: Sequence[str] | None = None,
    ) -> None:
        """Publish one deduplicated agent_message timeline record to the manager transcript/Hub."""
        dedup_key = (envelope.assignment_id, envelope.message_id, delivery_state)
        with manager_session._run_lock:
            if dedup_key in manager_session._published_agent_message_events:
                return
            manager_session._published_agent_message_events.add(dedup_key)

        try:
            for existing in list(manager_session.timeline_events):
                if (
                    existing.get("kind") == "agent_message"
                    and existing.get("assignment_id") == envelope.assignment_id
                    and existing.get("message_id") == envelope.message_id
                    and existing.get("delivery_state") == delivery_state
                ):
                    return

            payload = message_timeline_event(
                envelope,
                delivery_state=delivery_state,
                child_run_id=child_run_id,
                child_name=child_name,
                orchestration_id=orchestration_id,
                failure_reason=failure_reason,
                failed_message_ids=failed_message_ids,
            )
            event = payload.get("event")
            if not isinstance(event, dict):
                return
            self._append_timeline_event(manager_session, event)
            self._emit_timeline_event_to_active_sinks(manager_session, event)
        except Exception as exc:
            already_appended = any(
                existing.get("kind") == "agent_message"
                and existing.get("assignment_id") == envelope.assignment_id
                and existing.get("message_id") == envelope.message_id
                and existing.get("delivery_state") == delivery_state
                for existing in list(manager_session.timeline_events)
            )
            if not already_appended:
                with manager_session._run_lock:
                    manager_session._published_agent_message_events.discard(dedup_key)
            logger.warning(
                "Manager agent_message projection failed session_id=%s message_id=%s state=%s: %s",
                manager_session.session_id,
                envelope.message_id,
                delivery_state,
                exc,
            )

    def _publish_child_agent_message_event(
        self,
        child_run: ChildAgentRun,
        envelope: Envelope,
        *,
        delivery_state: str,
        orchestration_id: str,
    ) -> None:
        """Publish one deduplicated agent_message timeline record to the child Hub before terminal."""
        with self._child_agent_lock:
            if self.child_agent_runs.get(child_run.child_run_id) is not child_run:
                return
            if (
                child_run.event_hub_producer_released
                or child_run.event_hub_producer_token is None
            ):
                return
            child_session = child_run.child_session_identity
        if child_session is None:
            return

        dedup_key = (envelope.assignment_id, envelope.message_id, delivery_state)
        with child_session._run_lock:
            if dedup_key in child_session._published_agent_message_events:
                return
            child_session._published_agent_message_events.add(dedup_key)

        try:
            payload = message_timeline_event(
                envelope,
                delivery_state=delivery_state,
                child_run_id=child_run.child_run_id,
                child_name=child_run.child_name,
                orchestration_id=orchestration_id,
            )
            self._record_child_agent_event(child_run, payload)
        except Exception as exc:
            already_in_hub = False
            try:
                matches = child_session.event_hub.find_payloads_by_fields(
                    {"type": "timeline_event"}
                )
                for record in matches:
                    ev = record.payload.get("event")
                    if (
                        isinstance(ev, dict)
                        and ev.get("kind") == "agent_message"
                        and ev.get("assignment_id") == envelope.assignment_id
                        and ev.get("message_id") == envelope.message_id
                        and ev.get("delivery_state") == delivery_state
                    ):
                        already_in_hub = True
                        break
            except Exception:
                pass
            if not already_in_hub:
                with child_session._run_lock:
                    child_session._published_agent_message_events.discard(dedup_key)
            logger.warning(
                "Child agent_message projection failed child_run_id=%s message_id=%s state=%s: %s",
                child_run.child_run_id,
                envelope.message_id,
                delivery_state,
                exc,
            )

    def _record_child_agent_event(
        self, child_run: ChildAgentRun, payload: dict[str, Any]
    ) -> None:
        with self._child_agent_lock:
            if self.child_agent_runs.get(child_run.child_run_id) is not child_run:
                raise RuntimeError("stale child Agent run callback")
            child_session = child_run.child_session_identity
            if child_session is None:
                raise RuntimeError("child Agent session identity is unavailable")
            if self.sessions.get(child_run.child_run_id) is not child_session:
                raise RuntimeError("stale child Agent session callback")
            producer_token = child_run.event_hub_producer_token
            if producer_token is None:
                raise RuntimeError("child Agent Hub producer is unavailable")
            if child_session.event_hub.capture_active_producer() is not producer_token:
                raise RuntimeError("stale child Agent producer callback")
        if child_session is None or producer_token is None:
            raise RuntimeError("child Agent Hub producer is unavailable")
        event = {**payload, "seq": child_session.event_hub.last_sequence}
        child_session.event_hub.append(event, producer_token=producer_token)

    def _record_child_terminal_event(
        self, child_run: ChildAgentRun, payload: dict[str, Any]
    ) -> None:
        reason = (
            "completed"
            if payload.get("type") == "done"
            else "aborted"
            if payload.get("type") == "aborted"
            else "error"
        )
        with self._child_agent_lock:
            if self.child_agent_runs.get(child_run.child_run_id) is not child_run:
                raise RuntimeError("stale child Agent run callback")
            child_session = child_run.child_session_identity
            if child_session is None:
                raise RuntimeError("child Agent session identity is unavailable")
            if self.sessions.get(child_run.child_run_id) is not child_session:
                raise RuntimeError("stale child Agent session callback")
            producer_token = child_run.event_hub_producer_token
            if not child_run.event_hub_producer_released:
                if producer_token is None:
                    raise RuntimeError("child Agent Hub producer is unavailable")
                if child_session.event_hub.capture_active_producer() is not producer_token:
                    raise RuntimeError("stale child Agent producer callback")
        with child_run.event_hub_terminal_lock:
            if child_run.event_hub_producer_released:
                return
            if child_session is None or producer_token is None:
                if child_run.event_hub_producer_released:
                    return
                raise RuntimeError("child Agent Hub producer is unavailable")
            hub = child_session.event_hub

            if child_run.event_hub_terminal_prepared is None:
                expected_after_sequence = hub.last_sequence
                event = {**payload, "seq": expected_after_sequence}
                prepared = hub.prepare_append_batch((event,))
                child_run.event_hub_terminal_prepared = prepared
                child_run.event_hub_terminal_expected_after_sequence = (
                    expected_after_sequence
                )
                child_run.event_hub_terminal_reason = reason
            elif child_run.event_hub_terminal_reason != reason:
                raise RuntimeError("child Agent terminal status already selected")

            if not child_run.event_hub_terminal_appended:
                if hub.capture_active_producer() is not producer_token:
                    raise RuntimeError("child Agent producer token is not current")
                try:
                    records = hub.append_batch(
                        child_run.event_hub_terminal_prepared,
                        producer_token=producer_token,
                    )
                except BaseException:
                    expected_after_sequence = (
                        child_run.event_hub_terminal_expected_after_sequence
                    )
                    if expected_after_sequence is None:
                        raise RuntimeError(
                            "child Agent terminal append sequence was not prepared"
                        )
                    records = hub.find_exact_appended_batch(
                        child_run.event_hub_terminal_prepared,
                        producer_token=producer_token,
                        after_sequence=expected_after_sequence,
                    )
                    if records is not None:
                        child_run.event_hub_terminal_records = records
                        child_run.event_hub_terminal_appended = True
                    raise
                child_run.event_hub_terminal_records = records
                child_run.event_hub_terminal_appended = True

            if not child_run.event_hub_terminal_closed:
                if hub.capture_active_producer() is not producer_token:
                    raise RuntimeError("child Agent producer token is not current")
                try:
                    closed = hub.close(reason, producer_token=producer_token)
                except BaseException:
                    if (
                        hub.capture_active_producer() is producer_token
                        and hub.close_reason == reason
                    ):
                        child_run.event_hub_terminal_closed = True
                    raise
                if not closed and not (
                    hub.capture_active_producer() is producer_token
                    and hub.close_reason == reason
                ):
                    raise RuntimeError("child Agent producer token is not current")
                child_run.event_hub_terminal_closed = True

            if child_run.event_hub_producer_released:
                return
            if hub.capture_active_producer() is not producer_token:
                if child_run.event_hub_terminal_closed:
                    child_run.event_hub_producer_released = True
                    child_run.event_hub_producer_token = None
                    return
                raise RuntimeError("child Agent producer token is not current")
            try:
                released = hub.release_producer(producer_token)
            except BaseException:
                if hub.capture_active_producer() is not producer_token:
                    child_run.event_hub_producer_released = True
                    child_run.event_hub_producer_token = None
                raise
            if not released:
                raise RuntimeError("child Agent producer token is not current")
            child_run.event_hub_producer_released = True
            if child_run.event_hub_producer_token is producer_token:
                child_run.event_hub_producer_token = None

    @staticmethod
    def _child_assignment_anchor_is_durable(
        child_run: ChildAgentRun, child_session: AgentSession
    ) -> bool:
        if child_run.assignment_anchor_visible:
            return True
        matches = child_session.event_hub.find_payloads_by_fields(
            {
                "type": "manager_assigned_task",
                "child_run_id": child_run.child_run_id,
                "child_name": child_run.child_name,
                "call_id": child_run.call_id,
                "task": child_run.assigned_task,
            }
        )
        return any(
            record.payload.get("dispatch_id") in (None, child_run.dispatch_id)
            and (
                child_run.assignment_id is None
                or record.payload.get("assignment_id") in (None, child_run.assignment_id)
            )
            for record in matches
        )

    def _rollback_child_admission(
        self,
        child_run: ChildAgentRun,
        child_session: AgentSession,
        *,
        anchor_visible: bool | None = None,
        error: str | None = None,
    ) -> None:
        """Rollback only one failed pre-worker child admission transaction."""

        with self._child_agent_lock:
            if self.child_agent_runs.get(child_run.child_run_id) is not child_run:
                return
        if self.sessions.get(child_session.session_id) is not child_session:
            return

        producer_token = child_run.event_hub_producer_token
        if (
            producer_token is None
            or child_session.event_hub.capture_active_producer() is not producer_token
        ):
            return

        durable_anchor = self._child_assignment_anchor_is_durable(
            child_run, child_session
        )
        if anchor_visible is not None:
            durable_anchor = durable_anchor or anchor_visible
        child_run.status = "failed"
        child_run.error = error or child_run.error or "Child admission failed"
        child_run.completed_at = datetime.now()

        hub = child_session.event_hub
        if durable_anchor:
            terminal_settled = False
            rollback_payload: dict[str, Any] = {
                "type": "error",
                "status": child_run.status,
                "child_run_id": child_run.child_run_id,
                "call_id": child_run.call_id,
                "error": child_run.error,
            }
            if child_run.assignment_id is not None:
                rollback_payload["assignment_id"] = child_run.assignment_id
            if child_run.orchestration_id is not None:
                rollback_payload["orchestration_id"] = child_run.orchestration_id
            try:
                self._record_child_terminal_event(child_run, rollback_payload)
            except BaseException:
                # The terminal recorder already reconciles append/close/release
                # mutations. A second invocation only completes its pending
                # phase and never duplicates an already durable phase.
                if not child_run.event_hub_producer_released:
                    try:
                        self._record_child_terminal_event(child_run, rollback_payload)
                    except BaseException as exc:
                        logger.warning(
                            "Child admission terminal rollback did not settle child_run_id=%s: %s",
                            child_run.child_run_id,
                            exc,
                        )
            terminal_settled = (
                child_run.event_hub_terminal_appended
                and child_run.event_hub_terminal_closed
                and child_run.event_hub_producer_released
                and child_run.event_hub_producer_token is None
            )
        else:
            close_settled = False
            producer_released = False
            try:
                close_settled = bool(
                    hub.close("failed", producer_token=producer_token)
                )
                if not close_settled:
                    close_settled = hub.close_reason == "failed"
            except BaseException as exc:
                logger.warning(
                    "Child admission close rollback failed child_run_id=%s: %s",
                    child_run.child_run_id,
                    exc,
                )
                close_settled = hub.close_reason == "failed"
            if close_settled and hub.capture_active_producer() is producer_token:
                try:
                    if hub.release_producer(producer_token):
                        producer_released = True
                        child_run.event_hub_producer_released = True
                        child_run.event_hub_producer_token = None
                except BaseException as exc:
                    logger.warning(
                        "Child admission producer rollback failed child_run_id=%s: %s",
                        child_run.child_run_id,
                        exc,
                    )
                    if hub.capture_active_producer() is not producer_token:
                        producer_released = True
                        child_run.event_hub_producer_released = True
                        child_run.event_hub_producer_token = None
            terminal_settled = close_settled and producer_released
        if terminal_settled:
            with self._child_agent_lock:
                child_run.lifecycle_state = "closed"
            child_run.terminal_event.set()
            child_run.settlement_done_event.set()

    def _ensure_disposed_child_terminal_replay(
        self, child_run: ChildAgentRun
    ) -> None:
        if (
            child_run.status in CHILD_TERMINAL_STATUSES
            and child_run.terminal_event.is_set()
            and child_run.event_hub_producer_token is None
            and not child_run.event_hub_producer_released
        ):
            with self._child_agent_lock:
                if child_run.lifecycle_state not in {"closed", "quarantined"}:
                    child_run.lifecycle_state = "closed"
            child_run.settlement_done_event.set()
            return
        if child_run.status not in CHILD_TERMINAL_STATUSES:
            child_run.status = "aborted"
            child_run.error = (
                child_run.abort_reason or "The manager session is being disposed."
            )
        if child_run.completed_at is None:
            child_run.completed_at = datetime.now()

        terminal_type = (
            "done"
            if child_run.status == "completed"
            else "aborted"
            if child_run.status == "aborted"
            else "error"
        )
        terminal_payload: dict[str, Any] = {
            "type": terminal_type,
            "status": child_run.status,
            "child_run_id": child_run.child_run_id,
            "call_id": child_run.call_id,
        }
        if child_run.assignment_id is not None:
            terminal_payload["assignment_id"] = child_run.assignment_id
        if child_run.orchestration_id is not None:
            terminal_payload["orchestration_id"] = child_run.orchestration_id
        if child_run.status == "completed":
            terminal_payload["final_report"] = child_run.final_report or ""
        else:
            terminal_payload["error"] = child_run.error or "Child agent failed"
        self._record_child_terminal_event(child_run, terminal_payload)
        with self._child_agent_lock:
            child_run.lifecycle_state = "closed"
        child_run.terminal_event.set()
        child_run.settlement_done_event.set()

    def get_child_agent_run(self, child_run_id: str) -> ChildAgentRun:
        with self._child_agent_lock:
            child_run = self.child_agent_runs.get(child_run_id)
            if child_run is None:
                raise KeyError(child_run_id)
            return child_run

    async def _wait_for_child_run_quiescence(
        self,
        child_run: ChildAgentRun,
        child_session: AgentSession,
        *,
        request_abort: bool = True,
    ) -> None:
        """Abort one child run and wait for every captured worker scope to exit."""

        captured_scope_ids = child_session.capture_active_run_scopes()
        captured_request_id = self.get_current_request_id(child_session.session_id)

        if request_abort:
            self._cancel_mcp_scopes(child_session, captured_scope_ids)
            child_session.abort()
            abort_manager.abort(child_session.session_id)
            child_session.abort_active_runs()

        if request_abort and captured_request_id:
            targeted_abort_task = asyncio.create_task(
                self._targeted_abort_disposal_request(
                    child_session.session_id,
                    captured_request_id,
                )
            )
            while not targeted_abort_task.done():
                try:
                    await asyncio.shield(targeted_abort_task)
                except asyncio.CancelledError:
                    continue
            targeted_abort_task.result()

        if not captured_scope_ids:
            return

        cleanup_task = asyncio.create_task(
            self._poll_child_run_scope_barrier(child_session, captured_scope_ids)
        )
        try:
            await asyncio.shield(cleanup_task)
        except asyncio.CancelledError:
            # Keep ownership of the cleanup task even when its caller is
            # cancelled.  A later same-child admission must never overlap it.
            while not cleanup_task.done():
                try:
                    await asyncio.shield(cleanup_task)
                except asyncio.CancelledError:
                    continue
            cleanup_task.result()
            return

    @staticmethod
    async def _poll_child_run_scope_barrier(
        child_session: AgentSession, captured_scope_ids: Collection[str]
    ) -> None:
        pending_scope_ids = frozenset(captured_scope_ids)
        while pending_scope_ids.intersection(child_session.capture_active_run_scopes()):
            await asyncio.sleep(0.01)

    @staticmethod
    async def _wait_for_child_settlement_done(child_run: ChildAgentRun) -> None:
        """Wait for the settlement owner to finish reset/release without occupying the executor."""
        while not child_run.settlement_done_event.is_set():
            await asyncio.sleep(0.01)

    async def _wait_for_child_reset_completion(self, child_run: ChildAgentRun) -> None:
        """Wait until an active owner or quarantine-retry reset leaves 'resetting'."""
        while True:
            with self._child_agent_lock:
                still_resetting = child_run.lifecycle_state == "resetting"
                owner_pending = (
                    child_run.has_settlement_owner
                    and not child_run.settlement_done_event.is_set()
                )
            if not still_resetting and not owner_pending:
                return
            await asyncio.sleep(0.01)

    async def abort_child_agent_run(
        self,
        child_run_id: str,
        *,
        expected_dispatch_id: str | None = None,
        expected_call_id: str | None = None,
    ) -> dict[str, str]:
        """Abort one child and await settlement-owner reset (or retry quarantined reset)."""
        with self._child_agent_lock:
            child_run = self.child_agent_runs.get(child_run_id)
            if child_run is None:
                raise KeyError(child_run_id)
            if (
                (expected_dispatch_id is not None and child_run.dispatch_id != expected_dispatch_id)
                or (expected_call_id is not None and child_run.call_id != expected_call_id)
            ):
                return {
                    "status": "already_terminal",
                    "child_run_id": child_run_id,
                    "reason": "dispatch_superseded",
                }
            current_status = child_run.status
            current_lifecycle = child_run.lifecycle_state
            current_abort_reason = child_run.abort_reason
            has_owner = child_run.has_settlement_owner
            terminal_set = child_run.terminal_event.is_set()

            is_legacy_pending_reset = (
                not has_owner
                and current_status == "aborted"
                and current_abort_reason == EXPLICIT_CHILD_ABORT_REASON
            )
            if current_lifecycle == "resetting":
                action = "await_resetting"
            elif current_lifecycle == "quarantined" or is_legacy_pending_reset:
                action = "quarantine_retry"
            elif (
                current_lifecycle == "closed"
                or (current_status == "completed" and terminal_set)
                or (
                    not has_owner
                    and current_status in CHILD_TERMINAL_STATUSES
                    and terminal_set
                )
            ):
                action = "already_closed"
            else:
                action = "abort_active"
                child_run.abort_reason = EXPLICIT_CHILD_ABORT_REASON
                child_run.explicit_abort_requested = True

        child_session = self.sessions.get(child_run.child_run_id)

        if action == "quarantine_retry":
            if child_session is None:
                raise KeyError(child_run_id)
            wait_resetting = False
            with self._child_context_creation_lock:
                if self.sessions.get(child_run.child_run_id) is not child_session:
                    with self._child_agent_lock:
                        if self.child_agent_runs.get(child_run_id) is not child_run:
                            return {
                                "status": "already_terminal",
                                "child_run_id": child_run_id,
                                "reason": "dispatch_superseded",
                            }
                    raise SessionBusyError(child_run_id)
                with self._child_agent_lock:
                    if self.child_agent_runs.get(child_run_id) is not child_run:
                        return {
                            "status": "already_terminal",
                            "child_run_id": child_run_id,
                            "reason": "dispatch_superseded",
                        }
                    if child_run.lifecycle_state == "closed" and not (
                        not child_run.has_settlement_owner
                        and child_run.status == "aborted"
                        and child_run.abort_reason == EXPLICIT_CHILD_ABORT_REASON
                    ):
                        return {"status": "already_terminal", "child_run_id": child_run_id}
                    if child_run.lifecycle_state == "resetting":
                        wait_resetting = True
                    else:
                        child_key = (child_run.manager_session_id, child_run.child_name)
                        if (
                            self.child_agent_sessions_by_key.get(child_key)
                            != child_run.child_run_id
                        ):
                            raise SessionBusyError(child_run_id)
                        child_run.settlement_error = None
                        child_run.lifecycle_state = "resetting"
                if not wait_resetting:
                    try:
                        self._reset_child_model_context(child_session, child_run)
                    except BaseException as exc:
                        with self._child_agent_lock:
                            child_run.settlement_error = exc
                            child_run.lifecycle_state = "quarantined"
                        raise
                    with self._child_agent_lock:
                        child_run.abort_reason = None
                        child_run.explicit_abort_requested = False
                        child_run.explicit_abort_reset_completed = True
                        child_run.settlement_error = None
                        child_run.lifecycle_state = "closed"
                    return {"status": "aborted", "child_run_id": child_run_id}
            action = "await_resetting"

        if action == "already_closed":
            if has_owner and not child_run.settlement_done_event.is_set():
                settlement_wait_task = asyncio.create_task(
                    self._wait_for_child_settlement_done(child_run)
                )
                await asyncio.shield(settlement_wait_task)
            return {"status": "already_terminal", "child_run_id": child_run_id}

        if action == "await_resetting":
            reset_wait_task = asyncio.create_task(
                self._wait_for_child_reset_completion(child_run)
            )
            await asyncio.shield(reset_wait_task)
            with self._child_agent_lock:
                final_state = child_run.lifecycle_state
                err = child_run.settlement_error
                final_reset_completed = child_run.explicit_abort_reset_completed
            if final_state == "quarantined" and err is not None:
                raise err
            if not final_reset_completed:
                return {"status": "already_terminal", "child_run_id": child_run_id}
            return {"status": "aborted", "child_run_id": child_run_id}

        # action == "abort_active"
        if child_session is None:
            raise KeyError(child_run_id)

        endpoint = child_run.mailbox_endpoint
        if endpoint is not None and child_run.assignment_id is not None:
            endpoint._mailbox.close_assignment_input(
                child_run.assignment_id, reason="explicit_abort"
            )
            endpoint.inbox.wake()

        captured_request_id: str | None = None
        with self._child_agent_lock:
            still_abortable = (
                self.child_agent_runs.get(child_run_id) is child_run
                and child_run.lifecycle_state not in {"closed", "quarantined", "resetting"}
            )
            if still_abortable:
                captured_scope_ids = child_session.capture_active_run_scopes()
                captured_request_id = self.get_current_request_id(
                    child_session.session_id
                )
                self._cancel_mcp_scopes(child_session, captured_scope_ids)
                child_session.abort()
                abort_manager.abort(child_session.session_id)
                child_session.abort_active_runs()

        if captured_request_id:
            targeted_abort_task = asyncio.create_task(
                self._targeted_abort_disposal_request(
                    child_session.session_id,
                    captured_request_id,
                )
            )
            await asyncio.shield(targeted_abort_task)

        if has_owner:
            # Settlement owner performs quiescence, Hub terminal, single reset,
            # and mailbox slot release. Shield the poll task so cancelling this
            # request propagates CancelledError while the owner still finishes.
            settlement_wait_task = asyncio.create_task(
                self._wait_for_child_settlement_done(child_run)
            )
            await asyncio.shield(settlement_wait_task)
            with self._child_agent_lock:
                final_state = child_run.lifecycle_state
                err = child_run.settlement_error
                final_reset_completed = child_run.explicit_abort_reset_completed
            if final_state == "quarantined" and err is not None:
                raise err
            if not final_reset_completed:
                return {"status": "already_terminal", "child_run_id": child_run_id}
            return {"status": "aborted", "child_run_id": child_run_id}

        # Legacy direct fixture with no settlement owner.
        await self._wait_for_child_run_quiescence(
            child_run, child_session, request_abort=False
        )
        await self._wait_for_child_terminal_settlement(child_run)
        with self._child_context_creation_lock:
            with self._child_agent_lock:
                if self.child_agent_runs.get(child_run_id) is not child_run:
                    raise SessionBusyError(child_run_id)
                child_key = (child_run.manager_session_id, child_run.child_name)
                if self.child_agent_sessions_by_key.get(child_key) != child_run.child_run_id:
                    raise SessionBusyError(child_run_id)
            if self.sessions.get(child_run.child_run_id) is not child_session:
                raise SessionBusyError(child_run_id)
            try:
                self._reset_child_model_context(child_session, child_run)
            except BaseException as exc:
                with self._child_agent_lock:
                    child_run.settlement_error = exc
                    child_run.lifecycle_state = "quarantined"
                raise
            with self._child_agent_lock:
                child_run.abort_reason = None
                child_run.explicit_abort_requested = False
                child_run.explicit_abort_reset_completed = True
                child_run.settlement_error = None
                child_run.lifecycle_state = "closed"
        return {"status": "aborted", "child_run_id": child_run_id}

    @staticmethod
    async def _wait_for_child_terminal_settlement(child_run: ChildAgentRun) -> None:
        """Wait for one exact run without occupying the loop's executor."""

        while not child_run.terminal_event.is_set():
            await asyncio.sleep(0.01)

    def _reset_child_model_context(
        self,
        child_session: AgentSession,
        child_run: ChildAgentRun | None = None,
    ) -> None:
        """Replace model-owned state while preserving one child shell and Hub."""

        if child_run is not None and not child_run.terminal_event.is_set():
            raise SessionBusyError(child_session.session_id)
        if (
            child_session.run_in_progress
            or child_session.capture_active_run_scopes()
            or child_session.event_hub.has_active_producer
        ):
            raise SessionBusyError(child_session.session_id)
        if child_run is None:
            raise SessionBusyError(child_session.session_id)
        manager_session = self.sessions.get(child_run.manager_session_id)
        if manager_session is None or manager_session.is_child_context:
            raise SessionBusyError(child_session.session_id)
        self._assert_child_tool_snapshot_matches_manager(
            manager_session,
            child_session,
            operation="reset",
        )

        self._schedule_mcp_context_close(child_session)
        self._release_session_resources(
            child_session,
            set(),
            release_hub=False,
        )
        fresh_agent = self._build_profile_agent(
            "basic_agent",
            session=child_session,
        )
        child_session.agent = fresh_agent
        child_session.active_agent = fresh_agent
        child_session.current_agent_name = "basic_agent"
        child_session.turn_switch_count = 0
        child_session.has_run = False
        child_session.has_shared_history = False
        child_session.answer_now = False
        child_session.answering_now = False
        session_request_manager.cleanup(child_session.session_id)
        abort_manager.clear(child_session.session_id)
        child_session.clear_abort()

    def _dispose_child_context(
        self, child_run: ChildAgentRun, child_session: AgentSession
    ) -> None:
        if child_session.run_in_progress:
            return
        is_current_context = self.sessions.get(child_session.session_id) is child_session
        self._release_session_resources(
            child_session,
            set(),
            release_hub=False,
        )
        if not is_current_context:
            return
        session_request_manager.cleanup(child_session.session_id)
        abort_manager.cleanup(child_session.session_id)
        child_key = (child_run.manager_session_id, child_run.child_name)
        with self._child_agent_lock:
            if self.child_agent_sessions_by_key.get(child_key) == child_session.session_id:
                self.child_agent_sessions_by_key.pop(child_key, None)

    async def stream_child_agent_events(
        self, child_run_id: str
    ) -> AsyncGenerator[str, None]:
        with self._child_agent_lock:
            child_run = self.child_agent_runs.get(child_run_id)
            if child_run is None:
                raise KeyError(child_run_id)
            child_session_id = child_run.child_run_id
        runtime = self.session_hub_runtime
        entry = (
            runtime.resolve(child_session_id)
            if isinstance(runtime, SessionHubRuntime)
            else None
        )
        if entry is None or entry.kind != "agent" or entry.hub.released:
            raise KeyError(child_run_id)
        async with aclosing(subscribe_session_hub(entry, 0)) as subscription:
            async for frame in subscription:
                yield frame

    def _admit_child(
        self,
        manager_session: AgentSession,
        child_id: str,
        task: str,
        *,
        turn_dispatch_id: str,
        call_id: str,
        assignment_id: str | None = None,
        orchestration_id: str | None = None,
    ) -> ChildAgentRun:
        child_id, task = self._validate_manager_child_dispatch(child_id, task)
        child_key = (manager_session.session_id, child_id)
        child_session: AgentSession
        reused_context: bool
        prior_step_count = 0
        expected_tool_snapshot = self._require_manager_tool_snapshot(
            manager_session,
            operation="create",
        )
        with self._child_context_creation_lock:
            while True:
                live_session_ids = set(self.sessions.session_ids())
                with self._child_agent_lock:
                    child_session_id = self.child_agent_sessions_by_key.get(
                        child_key
                    )
                    allocated_identity = child_session_id is None
                    if allocated_identity:
                        base_child_session_id = self._make_child_identity_id(
                            manager_session.session_id, child_id
                        )
                        child_session_id = base_child_session_id
                        if (
                            child_session_id in self._retained_child_replay_ids
                            or child_session_id in live_session_ids
                        ):
                            raise SessionBusyError(child_session_id)
                        self.child_agent_sessions_by_key[child_key] = (
                            child_session_id
                        )

                child_session = self.sessions.get(child_session_id)
                if child_session is not None:
                    if not allocated_identity:
                        if not child_session.is_child_context:
                            raise SessionBusyError(child_session_id)
                        with self._child_agent_lock:
                            current_child_run = self.child_agent_runs.get(
                                child_session_id
                            )
                            if current_child_run is not None and (
                                current_child_run.child_run_id != child_session_id
                                or current_child_run.manager_session_id
                                != manager_session.session_id
                                or current_child_run.child_name != child_id
                                or current_child_run.child_session_identity is not child_session
                            ):
                                raise SessionBusyError(child_session_id)
                            if (
                                current_child_run is not None
                                and current_child_run.lifecycle_state != "closed"
                            ):
                                raise SessionBusyError(child_session_id)
                            if (
                                current_child_run is not None
                                and not current_child_run.terminal_event.is_set()
                            ):
                                raise SessionBusyError(child_session_id)
                            if (
                                current_child_run is not None
                                and (
                                    current_child_run.abort_reason
                                    == EXPLICIT_CHILD_ABORT_REASON
                                    or current_child_run.explicit_abort_requested
                                )
                            ):
                                raise SessionBusyError(child_session_id)
                        if (
                            child_session.run_in_progress
                            or child_session.capture_active_run_scopes()
                            or child_session.event_hub.has_active_producer
                        ):
                            raise SessionBusyError(child_session_id)
                        self._assert_child_tool_snapshot_matches_manager(
                            manager_session,
                            child_session,
                            operation="reuse",
                        )
                        reused_context = True
                        if (
                            hasattr(child_session.agent, "memory")
                            and hasattr(child_session.agent.memory, "steps")
                        ):
                            prior_step_count = len(child_session.agent.memory.steps)
                        reused_context = bool(
                            child_session.has_run or prior_step_count
                        )
                        child_session.clear_abort()
                        child_session.reset_answer_now()
                        abort_manager.clear(child_session.session_id)
                        break
                    with self._child_agent_lock:
                        if (
                            self.child_agent_sessions_by_key.get(child_key)
                            == child_session_id
                        ):
                            self.child_agent_sessions_by_key.pop(child_key, None)
                    continue

                proposed_session: AgentSession | None = None
                proposed_inserted = False
                try:
                    # Keep the shell private until its Agent and model are
                    # fully constructed. LocalLLMModel captures this exact shell.
                    proposed_session = AgentSession(
                        tool_protocol=getattr(manager_session, "tool_protocol", "legacy_text"),
                        max_agent_switches_per_turn=self.config.agent.max_agent_switches_per_turn,
                        session_id=child_session_id,
                        agent=SimpleNamespace(
                            memory=SimpleNamespace(steps=[]), state={}
                        ),
                        mode=manager_session.mode,
                        tool_configuration_snapshot=expected_tool_snapshot,
                        capability=derive_child_capability(
                            manager_session.capability, child_session_id,
                            mcp_server_grants=expected_tool_snapshot.mcp_grants_for_profile("basic_agent"),
                        ),
                        current_agent_name="basic_agent",
                        is_child_context=True,
                    )
                    proposed_agent = self._build_profile_agent(
                        "basic_agent", session=proposed_session
                    )
                    proposed_session.agent = proposed_agent
                    proposed_session.active_agent = proposed_agent
                    proposed_inserted = self.sessions.put_if_absent(proposed_session)
                    if not proposed_inserted:
                        raise SessionBusyError(child_session_id)
                    child_session = proposed_session
                    reused_context = False
                    break
                except BaseException:
                    if proposed_session is not None and not proposed_inserted:
                        self._release_session_resources(proposed_session, set())
                    with self._child_agent_lock:
                        if (
                            self.child_agent_sessions_by_key.get(child_key)
                            == child_session_id
                        ):
                            self.child_agent_sessions_by_key.pop(child_key, None)
                    raise

            child_run = ChildAgentRun(
                child_run_id=child_session_id,
                manager_session_id=manager_session.session_id,
                dispatch_id=turn_dispatch_id,
                child_name=child_id,
                profile_name="basic_agent",
                assigned_task=task,
                call_id=call_id,
                assignment_id=assignment_id,
                orchestration_id=orchestration_id,
                lifecycle_state="starting",
                child_session_identity=child_session,
            )
            child_run.event_hub_producer_token = child_session.event_hub.claim_producer()
            if child_run.event_hub_producer_token is None:
                raise SessionBusyError(child_session.session_id)
            with self._child_agent_lock:
                self.child_agent_runs[child_run.child_run_id] = child_run

        try:
            assigned_payload: dict[str, Any] = {
                "type": "manager_assigned_task",
                "dispatch_id": child_run.dispatch_id,
                "child_run_id": child_run.child_run_id,
                "child_name": child_id,
                "call_id": call_id,
                "task": task,
                "reused_context": reused_context,
                "prior_step_count": prior_step_count,
            }
            if assignment_id is not None:
                assigned_payload["assignment_id"] = assignment_id
            if orchestration_id is not None:
                assigned_payload["orchestration_id"] = orchestration_id
            self._record_child_agent_event(child_run, assigned_payload)
            child_run.assignment_anchor_visible = True
            self._append_manager_child_update(manager_session, child_run, "pending")
        except BaseException as exc:
            self._rollback_child_admission(
                child_run,
                child_session,
                anchor_visible=child_run.assignment_anchor_visible,
                error=str(exc),
            )
            raise
        return child_run

    async def _execute_admitted_child(
        self,
        child_run: ChildAgentRun,
        *,
        manager_session: AgentSession | None = None,
        suppress_projection_error: bool = False,
    ) -> ManagerChildDispatchOutcome:
        child_session = child_run.child_session_identity
        if child_session is None:
            child_session = self.sessions.get(child_run.child_run_id)
        if child_session is None:
            raise RuntimeError(f"Child session {child_run.child_run_id} is unavailable")
        if manager_session is None:
            manager_session = self.sessions.get(child_run.manager_session_id)

        call_id = child_run.call_id or ""
        child_id = child_run.child_name
        quiescence_complete = False
        previous_child_endpoint = getattr(
            child_session, "_active_child_mailbox_endpoint", None
        )
        child_session._active_child_mailbox_endpoint = child_run.mailbox_endpoint
        try:
            aborted_before_start = bool(
                (manager_session is not None and manager_session.check_aborted())
                or child_session.check_aborted()
                or abort_manager.is_aborted(child_session.session_id)
                or child_run.explicit_abort_requested
                or (
                    child_run.mailbox_endpoint is not None
                    and child_run.mailbox_endpoint._mailbox.closed_for_stop
                )
            )
            if aborted_before_start:
                with self._child_agent_lock:
                    child_run.lifecycle_state = "settling"
                child_run.status = "aborted"
                child_run.error = (
                    child_run.abort_reason or "Child agent run was aborted before start"
                )
            else:
                with self._child_agent_lock:
                    child_run.lifecycle_state = "running"
                child_run.status = "running"
                child_run.started_at = datetime.now()
                if manager_session is not None:
                    try:
                        self._append_manager_child_update(
                            manager_session, child_run, "running"
                        )
                    except Exception as exc:
                        logger.warning(
                            "Manager child running update failed child_run_id=%s: %s",
                            child_run.child_run_id,
                            exc,
                        )
                try:
                    report = await asyncio.wait_for(
                        self._run_child_agent_to_final_report(child_run, child_session),
                        timeout=self.config.agent.manager_agent_child_timeout_seconds,
                    )
                    child_run.final_report = str(report or "")
                    if child_run.status not in CHILD_TERMINAL_STATUSES:
                        if child_run.final_report.strip():
                            child_run.status = "completed"
                        elif child_run.explicit_abort_requested or child_session.check_aborted():
                            child_run.status = "aborted"
                            child_run.error = (
                                child_run.abort_reason or "Child agent run was aborted"
                            )
                        else:
                            child_run.status = "failed"
                            child_run.error = (
                                "Child agent ended without a final_answer report."
                            )
                    if child_run.status == "completed":
                        child_session.has_run = True
                except asyncio.TimeoutError:
                    child_run.status = "timeout"
                    child_run.error = (
                        "Child agent timed out after "
                        f"{self.config.agent.manager_agent_child_timeout_seconds:g} seconds"
                    )
                    await self._wait_for_child_run_quiescence(child_run, child_session)
                    quiescence_complete = True
                except asyncio.CancelledError:
                    child_run.status = "aborted"
                    child_run.error = child_run.abort_reason or "Child agent run was aborted"
                    cleanup_task = asyncio.create_task(
                        self._wait_for_child_run_quiescence(child_run, child_session)
                    )
                    while not cleanup_task.done():
                        try:
                            await asyncio.shield(cleanup_task)
                        except asyncio.CancelledError:
                            continue
                    cleanup_task.result()
                    quiescence_complete = True
                except Exception as exc:
                    child_run.status = "failed"
                    child_run.error = str(exc)

            with self._child_agent_lock:
                if child_run.lifecycle_state in {"starting", "running"}:
                    child_run.lifecycle_state = "settling"

            if child_run.status != "completed" and not quiescence_complete:
                request_abort = bool(
                    self.get_current_request_id(child_session.session_id)
                    or child_session.capture_active_run_scopes()
                )
                await self._wait_for_child_run_quiescence(
                    child_run,
                    child_session,
                    request_abort=request_abort,
                )

            child_run.completed_at = datetime.now()
            if child_run.error:
                child_run.error = self._sanitize_child_error_text(
                    child_run.error,
                    child_session_id=child_run.child_run_id,
                    manager_session_id=child_run.manager_session_id,
                    child_name=child_run.child_name,
                )
            terminal_type = (
                "done" if child_run.status == "completed"
                else "aborted" if child_run.status == "aborted"
                else "error"
            )
            terminal_payload: dict[str, Any] = {
                "type": terminal_type,
                "status": child_run.status,
                "child_run_id": child_run.child_run_id,
                "call_id": call_id,
            }
            if child_run.assignment_id is not None:
                terminal_payload["assignment_id"] = child_run.assignment_id
            if child_run.orchestration_id is not None:
                terminal_payload["orchestration_id"] = child_run.orchestration_id
            if child_run.status == "completed":
                terminal_payload["final_report"] = child_run.final_report or ""
            else:
                terminal_payload["error"] = child_run.error or "Child agent failed"
            self._record_child_terminal_event(child_run, terminal_payload)
            try:
                if manager_session is not None:
                    self._append_manager_child_update(
                        manager_session,
                        child_run,
                        child_run.status,
                        final_preview=child_run.final_report,
                        error=child_run.error,
                    )
            except Exception as exc:
                if not suppress_projection_error:
                    raise
                # Hub terminalization is already durable. A manager projection
                # failure must never turn a durable child success into failure.
                logger.warning(
                    "Manager child terminal projection failed child_run_id=%s status=%s: %s",
                    child_run.child_run_id,
                    child_run.status,
                    exc,
                )
            finally:
                # Keep terminal_event independent of mailbox settlement.
                child_run.terminal_event.set()
            return ManagerChildDispatchOutcome(
                call_id=call_id,
                child_id=child_id,
                status=child_run.status,
                final_report=child_run.final_report or "",
                error=child_run.error or "",
            )
        finally:
            child_session._active_child_mailbox_endpoint = previous_child_endpoint

    @staticmethod
    def _sanitize_child_error_text(
        text: str,
        *,
        child_session_id: str | None,
        manager_session_id: str | None,
        child_name: str,
    ) -> str:
        """Remove internal child/manager session IDs from model-facing child errors."""
        sanitized = "" if text is None else str(text)
        if not sanitized:
            return sanitized
        if child_session_id and child_session_id in sanitized:
            sanitized = sanitized.replace(child_session_id, child_name or "child")
        if manager_session_id and manager_session_id in sanitized:
            sanitized = sanitized.replace(manager_session_id, "manager")
        return sanitized

    def _begin_owner_settlement_transition(self, child_run: ChildAgentRun) -> bool:
        """Atomically decide whether the settlement owner must perform an explicit-abort reset."""
        with self._child_agent_lock:
            if child_run.status == "completed":
                child_run.abort_reason = None
                child_run.explicit_abort_requested = False
                child_run.lifecycle_state = "closed"
                return False
            if (
                child_run.explicit_abort_requested
                or child_run.abort_reason == EXPLICIT_CHILD_ABORT_REASON
            ) and child_run.lifecycle_state not in {"closed", "quarantined"}:
                child_run.lifecycle_state = "resetting"
                return True
            if child_run.lifecycle_state != "quarantined":
                child_run.lifecycle_state = "closed"
            return False

    def _perform_owner_explicit_abort_reset(
        self,
        child_run: ChildAgentRun,
        child_session: AgentSession,
        outcome: ManagerChildDispatchOutcome,
        *,
        mailbox: AgentMailbox | None = None,
        assignment_id: str | None = None,
    ) -> ManagerChildDispatchOutcome:
        """Execute owner-side explicit-abort reset and update authoritative lifecycle_state."""
        with self._child_agent_lock:
            if child_run.lifecycle_state not in {"closed", "quarantined"}:
                child_run.lifecycle_state = "resetting"
        if mailbox is not None and assignment_id is not None:
            mailbox.mark_phase(assignment_id, "resetting", child_run=child_run)
        try:
            with self._child_context_creation_lock:
                with self._child_agent_lock:
                    if (
                        child_run.lifecycle_state == "closed"
                        and not child_run.explicit_abort_requested
                        and child_run.abort_reason != EXPLICIT_CHILD_ABORT_REASON
                    ):
                        return outcome
                    if child_run.lifecycle_state == "quarantined":
                        if child_run.settlement_error is not None:
                            reset_note = self._sanitize_child_error_text(
                                f"Child context reset failed: {child_run.settlement_error}",
                                child_session_id=child_run.child_run_id,
                                manager_session_id=child_run.manager_session_id,
                                child_name=child_run.child_name,
                            )
                            if reset_note not in (outcome.error or ""):
                                combined_error = self._sanitize_child_error_text(
                                    f"{outcome.error}; {reset_note}"
                                    if outcome.error
                                    else reset_note,
                                    child_session_id=child_run.child_run_id,
                                    manager_session_id=child_run.manager_session_id,
                                    child_name=child_run.child_name,
                                )
                                child_run.error = combined_error
                                outcome = ManagerChildDispatchOutcome(
                                    call_id=outcome.call_id,
                                    child_id=outcome.child_id,
                                    status=outcome.status,
                                    final_report=outcome.final_report,
                                    error=combined_error,
                                )
                        return outcome
                    if self.child_agent_runs.get(child_run.child_run_id) is not child_run:
                        raise SessionBusyError(child_run.child_run_id)
                    child_key = (child_run.manager_session_id, child_run.child_name)
                    if (
                        self.child_agent_sessions_by_key.get(child_key)
                        != child_run.child_run_id
                    ):
                        raise SessionBusyError(child_run.child_run_id)
                if self.sessions.get(child_run.child_run_id) is not child_session:
                    raise SessionBusyError(child_run.child_run_id)
                self._reset_child_model_context(child_session, child_run)
                with self._child_agent_lock:
                    child_run.abort_reason = None
                    child_run.explicit_abort_requested = False
                    child_run.explicit_abort_reset_completed = True
                    child_run.settlement_error = None
                    child_run.lifecycle_state = "closed"
        except BaseException as exc:
            reset_note = self._sanitize_child_error_text(
                f"Child context reset failed: {exc}",
                child_session_id=child_run.child_run_id,
                manager_session_id=child_run.manager_session_id,
                child_name=child_run.child_name,
            )
            with self._child_agent_lock:
                child_run.settlement_error = exc
                child_run.lifecycle_state = "quarantined"
            combined_error = self._sanitize_child_error_text(
                f"{outcome.error}; {reset_note}" if outcome.error else reset_note,
                child_session_id=child_run.child_run_id,
                manager_session_id=child_run.manager_session_id,
                child_name=child_run.child_name,
            )
            child_run.error = combined_error
            outcome = ManagerChildDispatchOutcome(
                call_id=outcome.call_id,
                child_id=outcome.child_id,
                status=outcome.status,
                final_report=outcome.final_report,
                error=combined_error,
            )
        return outcome

    def _settle_child_worker(
        self,
        worker: ChildWorker,
        outcome: ManagerChildDispatchOutcome,
    ) -> None:
        child_run = worker.child_run
        child_session = worker.child_session
        mailbox = worker.mailbox
        assignment_id = worker.reservation.assignment_id
        try:
            if assignment_id is not None:
                mailbox.mark_phase(assignment_id, "settling", child_run=child_run)

            needs_explicit_reset = self._begin_owner_settlement_transition(child_run)
            if needs_explicit_reset:
                outcome = self._perform_owner_explicit_abort_reset(
                    child_run,
                    child_session,
                    outcome,
                    mailbox=mailbox,
                    assignment_id=assignment_id,
                )

            if outcome.error:
                sanitized_error = self._sanitize_child_error_text(
                    outcome.error,
                    child_session_id=child_run.child_run_id,
                    manager_session_id=child_run.manager_session_id,
                    child_name=child_run.child_name,
                )
                if sanitized_error != outcome.error:
                    child_run.error = sanitized_error
                    outcome = ManagerChildDispatchOutcome(
                        call_id=outcome.call_id,
                        child_id=outcome.child_id,
                        status=outcome.status,
                        final_report=outcome.final_report,
                        error=sanitized_error,
                    )

            worker.outcome = outcome
            if assignment_id is not None:
                mailbox.settle(
                    assignment_id,
                    outcome.status,
                    outcome.final_report,
                    outcome.error,
                    child_run=child_run,
                )
        finally:
            if assignment_id is not None:
                with self._child_agent_lock:
                    bucket = self._mailbox_workers.get(mailbox.run_id)
                    if bucket is not None and bucket.get(assignment_id) is worker:
                        bucket.pop(assignment_id, None)
                        if not bucket:
                            self._mailbox_workers.pop(mailbox.run_id, None)
            child_run.settlement_done_event.set()
            worker.done_event.set()

    def _launch_child(
        self,
        manager_session: AgentSession,
        reservation: Reservation,
        task: str,
        mailbox: AgentMailbox,
        *,
        orchestration_id: str | None = None,
    ) -> ChildWorker:
        assignment_id = reservation.assignment_id
        if not assignment_id:
            raise ValueError("reservation must carry an assignment_id to launch")

        if mailbox.closed_for_stop or manager_session.check_aborted():
            mailbox.rollback(assignment_id, count_as_rejected=False)
            raise RuntimeError("run_closed")

        child_run: ChildAgentRun | None = None
        child_session: AgentSession | None = None
        worker: ChildWorker | None = None
        registered = False
        try:
            child_run = self._admit_child(
                manager_session,
                reservation.child_id,
                task,
                turn_dispatch_id=reservation.dispatch_id,
                call_id=reservation.call_id,
                assignment_id=assignment_id,
                orchestration_id=orchestration_id,
            )
            child_session = child_run.child_session_identity
            if child_session is None:
                raise RuntimeError("admitted child run has no child session identity")

            with self._child_agent_lock:
                child_run.has_settlement_owner = True

            child_endpoint = mailbox.activate(assignment_id, child_run)
            child_run.mailbox_endpoint = child_endpoint

            worker = ChildWorker(
                child_run=child_run,
                child_session=child_session,
                reservation=reservation,
                mailbox=mailbox,
                child_endpoint=child_endpoint,
                orchestration_id=orchestration_id,
                start_gate=threading.Event(),
                done_event=threading.Event(),
            )

            def _supervise_child() -> None:
                outcome: ManagerChildDispatchOutcome | None = None
                try:
                    # Explicit child context only: never share manager's request ID,
                    # abort scope, tool-call context, or top-level contextvars.
                    current_session_context.clear()
                    current_tool_call_context.clear()

                    worker.start_gate.wait()

                    if (
                        mailbox.closed_for_stop
                        or manager_session.check_aborted()
                        or child_run.explicit_abort_requested
                        or child_session.check_aborted()
                    ):
                        with self._child_agent_lock:
                            child_run.lifecycle_state = "settling"
                        child_run.status = "aborted"
                        child_run.error = (
                            child_run.abort_reason
                            or "Child agent run was aborted before start"
                        )
                        child_run.completed_at = datetime.now()
                        terminal_payload: dict[str, Any] = {
                            "type": "aborted",
                            "status": "aborted",
                            "child_run_id": child_run.child_run_id,
                            "call_id": reservation.call_id,
                            "assignment_id": assignment_id,
                            "error": child_run.error,
                        }
                        if orchestration_id is not None:
                            terminal_payload["orchestration_id"] = orchestration_id
                        try:
                            self._record_child_terminal_event(child_run, terminal_payload)
                        except BaseException as exc:
                            logger.warning(
                                "Pre-start child abort Hub terminal failed child_run_id=%s: %s",
                                child_run.child_run_id,
                                exc,
                            )
                        try:
                            self._append_manager_child_update(
                                manager_session,
                                child_run,
                                "aborted",
                                error=child_run.error,
                            )
                        except BaseException as exc:
                            logger.warning(
                                "Pre-start child abort manager update failed child_run_id=%s: %s",
                                child_run.child_run_id,
                                exc,
                            )
                        finally:
                            child_run.terminal_event.set()
                        outcome = ManagerChildDispatchOutcome(
                            call_id=reservation.call_id,
                            child_id=reservation.child_id,
                            status="aborted",
                            final_report="",
                            error=child_run.error or "Child agent run was aborted before start",
                        )
                        return

                    mailbox.mark_running(assignment_id, child_run)
                    outcome = asyncio.run(
                        self._execute_admitted_child(
                            child_run,
                            manager_session=manager_session,
                            suppress_projection_error=True,
                        )
                    )
                except BaseException as exc:
                    logger.warning(
                        "Child supervisor thread failed child_run_id=%s assignment_id=%s: %s",
                        child_run.child_run_id,
                        assignment_id,
                        exc,
                    )
                    if child_run.status not in CHILD_TERMINAL_STATUSES:
                        child_run.status = "failed"
                        child_run.error = str(exc)
                    if not child_run.terminal_event.is_set():
                        try:
                            self._rollback_child_admission(
                                child_run,
                                child_session,
                                anchor_visible=child_run.assignment_anchor_visible,
                                error=child_run.error or str(exc),
                            )
                        except BaseException:
                            pass
                        child_run.terminal_event.set()
                    outcome = ManagerChildDispatchOutcome(
                        call_id=reservation.call_id,
                        child_id=reservation.child_id,
                        status=(
                            child_run.status
                            if child_run.status in CHILD_TERMINAL_STATUSES
                            else "failed"
                        ),
                        final_report=child_run.final_report or "",
                        error=child_run.error or str(exc),
                    )
                finally:
                    if outcome is None:
                        outcome = ManagerChildDispatchOutcome(
                            call_id=reservation.call_id,
                            child_id=reservation.child_id,
                            status="failed",
                            final_report="",
                            error=child_run.error or "Child worker exited without outcome",
                        )
                    try:
                        self._settle_child_worker(worker, outcome)
                    finally:
                        worker.done_event.set()

            thread = threading.Thread(
                target=_supervise_child,
                name=f"child-supervisor-{reservation.child_id}-{assignment_id}",
                daemon=True,
            )
            worker.thread = thread
            with self._child_agent_lock:
                self._mailbox_workers.setdefault(mailbox.run_id, {})[
                    assignment_id
                ] = worker
                registered = True

            thread.start()
            return worker
        except BaseException as exc:
            if registered:
                with self._child_agent_lock:
                    bucket = self._mailbox_workers.get(mailbox.run_id)
                    if bucket is not None and bucket.get(assignment_id) is worker:
                        bucket.pop(assignment_id, None)
                        if not bucket:
                            self._mailbox_workers.pop(mailbox.run_id, None)
            if child_run is not None and child_session is not None:
                try:
                    self._rollback_child_admission(
                        child_run,
                        child_session,
                        anchor_visible=child_run.assignment_anchor_visible,
                        error=str(exc),
                    )
                except BaseException as rb_exc:
                    logger.warning(
                        "Child launch rollback failed child_run_id=%s: %s",
                        child_run.child_run_id,
                        rb_exc,
                    )
                try:
                    self._append_manager_child_update(
                        manager_session,
                        child_run,
                        "failed",
                        error=str(exc),
                    )
                except BaseException:
                    pass
            mailbox.rollback(
                assignment_id,
                count_as_rejected=(
                    not mailbox.closed_for_stop and not manager_session.check_aborted()
                ),
            )
            raise

    def _close_mailbox_run(
        self,
        mailbox: AgentMailbox,
        *,
        workers: dict[str, ChildWorker] | None = None,
        cancel: bool = True,
    ) -> None:
        """Close mailbox admission, cancel active owned children if requested, and join supervisors."""
        mailbox.close_for_stop()

        tracked_workers: dict[str, ChildWorker] = {}
        with self._child_agent_lock:
            runner_bucket = self._mailbox_workers.get(mailbox.run_id)
            if runner_bucket:
                tracked_workers.update(runner_bucket)
        if workers:
            tracked_workers.update(workers)

        for worker in tracked_workers.values():
            worker.release_start_gate()

        for view in mailbox.active_assignments_snapshot():
            if view.phase == "reserved" and view.assignment_id not in tracked_workers:
                mailbox.rollback(view.assignment_id, count_as_rejected=False)

        if cancel:
            active_assignment_ids = {
                view.assignment_id for view in mailbox.active_assignments_snapshot()
            }
            child_sessions_to_abort: dict[str, AgentSession] = {}
            for assignment_id, worker in tracked_workers.items():
                if (
                    assignment_id not in active_assignment_ids
                    and worker.done_event.is_set()
                ):
                    continue
                worker.child_endpoint.inbox.close()
                child_session = worker.child_session
                if child_session is not None:
                    child_sessions_to_abort[child_session.session_id] = child_session

            for view in mailbox.active_assignments_snapshot():
                info = mailbox.get_assignment_info(view.assignment_id)
                if info is not None and isinstance(info.child_run, ChildAgentRun):
                    child_session = info.child_run.child_session_identity or self.sessions.get(
                        info.child_run.child_run_id
                    )
                    if child_session is not None:
                        child_sessions_to_abort[child_session.session_id] = child_session

            captured_request_ids: list[str] = []
            for child_session_id, child_session in child_sessions_to_abort.items():
                self._cancel_mcp_scopes(child_session)
                child_session.abort()
                abort_manager.abort(child_session_id)
                child_session.abort_active_runs()
                req_id = self.get_current_request_id(child_session_id)
                if req_id:
                    captured_request_ids.append(req_id)

            if captured_request_ids:
                from ..llm_service import abort_request_by_id

                sglang_url = (
                    f"http://{self.config.sglang.host}:{self.config.sglang.port}"
                )
                for req_id in captured_request_ids:
                    try:
                        abort_request_by_id(
                            req_id,
                            sglang_url,
                            fallback_to_abort_all=False,
                        )
                    except Exception as exc:
                        logger.warning(
                            "Mailbox close targeted child abort failed request_id=%s: %s",
                            req_id,
                            exc,
                        )

        current = threading.current_thread()
        for worker in tracked_workers.values():
            thread = worker.thread
            if thread is not None and thread is not current and thread.is_alive():
                thread.join()

        with self._child_agent_lock:
            bucket = self._mailbox_workers.get(mailbox.run_id)
            if bucket is not None:
                for assignment_id, worker in list(bucket.items()):
                    if worker.thread is None or not worker.thread.is_alive():
                        bucket.pop(assignment_id, None)
                if not bucket:
                    self._mailbox_workers.pop(mailbox.run_id, None)

    async def _dispatching_parallel_agent_for_session(
        self,
        manager_session: AgentSession,
        child_id: str,
        task: str,
        *,
        turn_dispatch_id: str,
        call_id: str,
        assignment_id: str | None = None,
        orchestration_id: str | None = None,
    ) -> ManagerChildDispatchOutcome:
        child_run = self._admit_child(
            manager_session,
            child_id,
            task,
            turn_dispatch_id=turn_dispatch_id,
            call_id=call_id,
            assignment_id=assignment_id,
            orchestration_id=orchestration_id,
        )
        with self._child_agent_lock:
            child_run.has_settlement_owner = True
        child_session = child_run.child_session_identity
        outcome: ManagerChildDispatchOutcome | None = None
        try:
            outcome = await self._execute_admitted_child(
                child_run,
                manager_session=manager_session,
                suppress_projection_error=False,
            )
            needs_explicit_reset = self._begin_owner_settlement_transition(child_run)
            if needs_explicit_reset and child_session is not None:
                outcome = self._perform_owner_explicit_abort_reset(
                    child_run,
                    child_session,
                    outcome,
                )
            return outcome
        finally:
            if child_run.terminal_event.is_set():
                needs_explicit_reset_on_err = self._begin_owner_settlement_transition(
                    child_run
                )
                if needs_explicit_reset_on_err and child_session is not None:
                    fallback_outcome = outcome or ManagerChildDispatchOutcome(
                        call_id=call_id,
                        child_id=child_id,
                        status=(
                            child_run.status
                            if child_run.status in CHILD_TERMINAL_STATUSES
                            else "aborted"
                        ),
                        final_report=child_run.final_report or "",
                        error=child_run.error or "",
                    )
                    self._perform_owner_explicit_abort_reset(
                        child_run,
                        child_session,
                        fallback_outcome,
                    )
            child_run.settlement_done_event.set()

    async def _run_child_agent_to_final_report(
        self, child_run: ChildAgentRun, session: AgentSession
    ) -> str:
        final_report_parts: list[str] = []
        async for event in self._run_basic_stream(
            session,
            child_run.assigned_task,
            pil_images=None,
            enable_thinking=None,
        ):
            if not event.startswith("data: "):
                continue
            try:
                payload = json.loads(event[6:])
            except json.JSONDecodeError:
                continue
            event_type = payload.get("type")
            if event_type == "content":
                self._record_child_agent_event(child_run, payload)
                final_report_parts.append(str(payload.get("content") or ""))
            elif event_type == "error":
                child_run.status = "failed"
                child_run.error = str(payload.get("error") or "Child agent failed")
                break
            elif event_type == "aborted":
                if (
                    "".join(final_report_parts).strip()
                    and child_run.mailbox_endpoint is not None
                    and child_run.assignment_id is not None
                    and (
                        info := child_run.mailbox_endpoint._mailbox.get_assignment_info(
                            child_run.assignment_id
                        )
                    )
                    is not None
                    and info.final_accepted
                ):
                    break
                child_run.status = "aborted"
                child_run.error = child_run.abort_reason or "Child agent run was aborted"
                break
            elif event_type == "done":
                break
            else:
                self._record_child_agent_event(child_run, payload)
        return "".join(final_report_parts).strip()

    def _should_emit_cli_stream_chunk(self, text: str, *, source: str) -> bool:
        if source in COORDINATOR_CLI_SUPPRESSED_SOURCES:
            return False
        return len((text or "").strip()) >= 8

    @staticmethod
    def _build_managed_basic_agent_proxy(*, tool_protocol: str = "legacy_text") -> SimpleNamespace:
        inputs = ({
            "task": {"type": "string", "nullable": True, "description": "Self-contained task, if needed."},
            "additional_args": {"type": "object", "nullable": True, "description": "Explicit additional task arguments."},
        } if tool_protocol == "qwen35-native" else {})
        def _to_tool_calling_prompt() -> str:
            return (
                "basic_agent: 切换到 basic_agent 来执行外部搜索、文件检查、代码编辑、命令运行或其他工具能力。\n"
                f"    Takes inputs: {inputs}\n"
                "    Returns an output of type: string"
            )

        return SimpleNamespace(
            name="basic_agent",
            description="切换到 basic_agent 来执行外部搜索、文件检查、代码编辑、命令运行或其他工具能力。",
            inputs=inputs,
            output_type="string",
            to_tool_calling_prompt=_to_tool_calling_prompt,
        )

    def _build_profile_agent(
        self,
        profile_name: str,
        *,
        session: AgentSession | None = None,
        include_legacy_vlm_note: bool = False,
        tool_snapshot: AgentToolConfigurationSnapshot | None = None,
        tool_protocol_override: str | None = None,
        _available_tools_override: list | None = None,
    ) -> MultiStepAgent:
        self._ensure_profile_enabled(profile_name)
        prompt_bundle = self._get_profile_prompt_bundle(profile_name)

        instructions = prompt_bundle.get("instructions")
        tool_protocol = (getattr(session, "tool_protocol", "legacy_text") if session is not None
                         else tool_protocol_override or getattr(self.config.inference, "tool_protocol", "legacy_text"))
        prompt_templates = deepcopy(EMPTY_PROMPT_TEMPLATES)
        base_templates = (
            self.config.agent_prompts.legacy_prompt_compatibility.get("profiles", {}).get("basic_agent", {})
            if tool_protocol == "legacy_text" else self.config.agent_prompts.basic_agent.get("prompt_templates", {})
        )
        # Preserve shared non-protocol fallback instructions without allowing
        # another profile's system or routing template to fill a missing one.
        prompt_templates.update({key: value for key, value in base_templates.items()
                                 if key not in {"system_prompt", "routing_turn_prompt"}})
        profile_prompt_templates = self._profile_prompt_templates(profile_name, tool_protocol)
        prompt_templates.update(profile_prompt_templates)
        if tool_snapshot is None:
            if session is not None:
                tool_snapshot = session.tool_configuration_snapshot
                if tool_snapshot is None:
                    # Synthetic in-process inspection sessions have no
                    # admission capability and cannot execute side effects;
                    # let them use the runner's immutable default snapshot so
                    # prompt-stability checks remain possible. Real admitted
                    # sessions always carry both snapshots and capability.
                    if session.capability is None:
                        tool_snapshot = self.default_tool_configuration_snapshot
                    else:
                        logger.error(
                            "Existing Agent session has no frozen tool snapshot: session=%s profile=%s",
                            session.session_id,
                            profile_name,
                        )
                        raise AgentToolConfigurationError(
                            "tool_configuration_locked",
                            "Existing Agent session has no frozen tool configuration",
                        )
            else:
                tool_snapshot = self.default_tool_configuration_snapshot
        elif (
            session is not None
            and session.tool_configuration_snapshot is not None
            and (
                tool_snapshot.fingerprint
                != session.tool_configuration_snapshot.fingerprint
            )
        ):
            raise AgentToolConfigurationError(
                "tool_configuration_locked",
                "Profile build tool configuration does not match its session",
            )
        # The catalog is authoritative for selectable Agent tools.  The old
        # web_tools.enable_wikipedia switch remains honored by legacy callers
        # of _get_tools()/get_tools_from_config(), but cannot block an
        # explicitly selected composite in a frozen Agent snapshot.
        available_tools = (_available_tools_override if _available_tools_override is not None else
            get_tools_from_config(self.config, enable_selectable_wikipedia=True))
        business_tools_by_name = {
            tool.name: tool
            for tool in available_tools
            if getattr(tool, "name", None) in BUSINESS_TOOL_NAMES
        }

        def _selected_business_tools(selected_plan) -> list:
            missing = [
                name
                for name in selected_plan.tool_names
                if name not in business_tools_by_name
            ]
            if missing:
                logger.error(
                    "Selected business tool wrappers are unavailable: profile=%s missing=%s",
                    profile_name,
                    missing,
                )
                raise AgentToolConfigurationError(
                    "tool_prompt_render_failed",
                    "Selected business tool wrappers are unavailable: "
                    + ", ".join(missing),
                )
            return [
                business_tools_by_name[name]
                for name in selected_plan.tool_names
            ]

        if profile_name == "manager_agent":
            selected_plan = tool_snapshot.manager_agent
            tools = _selected_business_tools(selected_plan)
            # Keep the manager's pre-feature non-business profile policy. Its
            # runtime control tools are mandatory dispatch and manager-to-child
            # mailbox send, built below before any MCP gateway tools.
            tools.append(self._build_dispatching_parallel_agent_tool(session))
            tools.append(self._build_send_child_message_tool(session))
        elif profile_name == "basic_agent":
            selected_plan = tool_snapshot.basic_agent
            tools = _selected_business_tools(selected_plan)
            if session is not None and session.is_child_context:
                tools.append(self._build_send_manager_message_tool(session))
        else:
            selected_plan = None
            tools = self._filter_tools_for_profile(profile_name, available_tools)

        assert_progressive_tool_snapshot(tool_snapshot)
        if profile_name in {"manager_agent", "basic_agent"}:
            tools.extend(build_mcp_gateway_tools(
                runtime=self.mcp_runtime, session=session, profile_name=profile_name,
            ))

        if (
            profile_name in COORDINATOR_ROUTER_PROFILE_NAMES
            and self.config.model.model_type == "vision"
            and self.config.agent_prompts.vlm_instructions
        ):
            vlm_note = self.config.agent_prompts.vlm_instructions
            instructions = f"{instructions}\n\n{vlm_note}" if instructions else vlm_note

        if (
            include_legacy_vlm_note
            and profile_name == LEGACY_RUNTIME_PROFILE_NAME
            and self.config.model.model_type == "vision"
            and self.config.agent_prompts.vlm_instructions
        ):
            vlm_note = self.config.agent_prompts.vlm_instructions
            instructions = f"{instructions}\n\n{vlm_note}" if instructions else vlm_note

        if selected_plan is not None:
            protocol = (
                self.config.agent_prompts.legacy_prompt_compatibility.get("business_tool_protocol", "")
                if tool_protocol == "legacy_text" else self.config.agent_prompts.business_tool_protocol
            )
            selected_plan = replace(selected_plan, business_tool_protocol=protocol if selected_plan.tool_names else "")

        async_cfg = getattr(self.config.agent, "async_tool_execution", None)
        kwargs = {
            "tools": tools,
            "model": self.model,
            "max_steps": self.config.agent.max_steps,
            "verbosity_level": 1,
            "stream_outputs": True,
            "agent_python_executable": self.config.agent.python_executable,
            "cli_stream_source": profile_name,
            "should_emit_cli_stream_chunk": self._should_emit_cli_stream_chunk,
            "tool_prompt_plan": selected_plan,
            "mcp_gateway_instructions": tool_snapshot.mcp_gateway_instructions,
            "tool_protocol": tool_protocol,
            "native_tool_protocol_prompt": self.config.agent_prompts.native_tool_protocol_prompt,
            "require_explicit_final_answer": profile_name in EXPLICIT_FINAL_ANSWER_PROFILES,
            "async_tool_enabled": bool(getattr(async_cfg, "enabled", True)),
            "async_tool_timeout_threshold_seconds": float(
                getattr(async_cfg, "timeout_threshold_seconds", 120.0)
            ),
            "mailbox_config": getattr(
                self.config.agent, "mailbox", AgentMailboxConfig()
            ),
            "agent_runner": self,
            "allowed_switch_targets": (
                {"basic_agent"}
                if profile_name == "coordinator_2"
                else (set(self.config.agent.enabled_agent_profiles) - {"coordinator_1"})
                if profile_name == "coordinator_1"
                else set()
            ),
        }
        if profile_name == "manager_agent":
            kwargs["manager_agent_max_parallel_children"] = (
                self.config.agent.manager_agent_max_parallel_children
            )

        if session is not None:
            # A child shell must never fall back to the runner-wide model.
            kwargs["model"] = LocalLLMModel(
                llm_service=self.llm_service,
                model_id=self.config.model.model_name,
                session=session,
            )

        if profile_name == "coordinator_2":
            proxy = self._build_managed_basic_agent_proxy(tool_protocol=tool_protocol)
            kwargs["managed_agents"] = [proxy]

        kwargs["prompt_templates"] = dict(prompt_templates)

        if instructions:
            kwargs["instructions"] = instructions

        built_agent = SmartToolCallingAgent(**kwargs)
        for tool_obj in tools:
            tool_obj._injected_agent_session = session
            tool_obj._injected_profile_name = profile_name
        if session is not None:
            built_agent._agent_session = session
            self._bind_tool_runtime_context(
                built_agent,
                session.session_id,
                None,
                session.capability,
            )
        return built_agent

    def _task_context(self, profile: str, stamp: str | None) -> str:
        if not stamp or profile in RUNTIME_COORDINATOR_ROUTER_NAMES:
            return ""
        return render_turn_context(
            self.config.agent_prompts, stamp, remind=profile in EXPLICIT_FINAL_ANSWER_PROFILES
        )

    def _build_agent(self, mode: str) -> MultiStepAgent:
        """兼容旧运行时入口，暂时保持旧单代理运行时语义。"""
        normalize_agent_mode(mode)
        return self._build_profile_agent(
            LEGACY_RUNTIME_PROFILE_NAME,
            include_legacy_vlm_note=True,
            tool_protocol_override="legacy_text",
        )

    def _build_answer_now_prompt(self, session: AgentSession) -> str:
        return (
            "This is an internal Answer Now instruction, not a new user request. "
            "Based only on the preceding conversation, retained partial reasoning, "
            "and completed tool observations, provide the best immediate final answer now. "
            "Do not call or execute any tool in this Answer Now response. "
            "Use no tools for this response only. This restriction does not apply to later user turns. "
            "Do not route, hand off, "
            "continue planning, or start further investigation. Return only the final "
            "answer for the user."
        )

    def _get_runtime_agent(self, session: AgentSession) -> MultiStepAgent:
        return session.active_agent or session.agent

    def _entry_uses_coordinator_routing(self, session: AgentSession) -> bool:
        return session.current_agent_name in RUNTIME_COORDINATOR_ROUTER_NAMES

    def _stream_active_agent(
        self,
        session: AgentSession,
        message: str,
        pil_images: list | None,
        enable_thinking: bool | None = None,
        *, memory_turn: _LocalMemoryTurn | None = None,
        turn_stamp: str | None = None,
    ) -> AsyncGenerator[str, None]:
        if session.current_agent_name == "coordinator_2":
            return self._coordinator_stream_secondary_handoff(
                session, message, pil_images, enable_thinking, turn_stamp=turn_stamp, memory_turn=memory_turn,
            )
        return self._run_basic_stream(session, message, pil_images, enable_thinking, turn_stamp=turn_stamp, memory_turn=memory_turn)

    async def _sync_active_agent(
        self,
        session: AgentSession,
        message: str,
        pil_images: list | None,
        enable_thinking: bool | None = None,
        *, memory_turn: _LocalMemoryTurn | None = None,
        turn_stamp: str | None = None,
    ) -> dict:
        if session.current_agent_name == "coordinator_2":
            return await self._coordinator_sync_secondary_handoff(
                session, message, pil_images, enable_thinking, turn_stamp=turn_stamp, memory_turn=memory_turn,
            )
        return await self._run_basic_sync(session, message, pil_images, enable_thinking, turn_stamp=turn_stamp, memory_turn=memory_turn)

    def _build_coordinator_turn_message(
        self, message: str, profile_name: str | None = None, *, session=None
    ) -> str:
        raw_task = (message or "").strip()
        if not raw_task:
            raw_task = "[empty user message]"
        profile_name = profile_name or self.config.agent.entry_agent_name
        prompt_bundle = self._get_profile_prompt_bundle(profile_name)
        dialect = getattr(session, "tool_protocol", "legacy_text")
        templates = self._profile_prompt_templates(profile_name, dialect)
        template = templates.get("routing_turn_prompt")
        if not template:
            raise ValueError(
                f"{profile_name}.prompt_templates.routing_turn_prompt is required"
            )
        custom_instructions = (prompt_bundle.get("instructions") or "").strip()
        return populate_template(
            template,
            variables={
                "custom_instructions": custom_instructions,
                "raw_task": raw_task,
                "allowed_switch_targets": sorted(
                    getattr(getattr(session, "agent", None), "_allowed_switch_targets", ())
                    or (set(self.config.agent.enabled_agent_profiles) - {"coordinator_1"})
                ),
            },
        ).strip()

    def _make_dispatch_step(
        self,
        dispatch_status: str,
        dispatch_stage: str,
        dispatch_target_agent: str | None = None,
        dispatch_message: str | None = None,
        *,
        dispatch_kind: str | None = None,
        display_slot: str | None = None,
        dispatch_id: str | None = None,
    ) -> dict[str, Any]:
        normalized_dispatch_kind = dispatch_kind
        if normalized_dispatch_kind is None:
            normalized_dispatch_kind = (
                "secondary_handoff" if dispatch_stage == "handoff" else "routing"
            )
        normalized_display_slot = display_slot
        if normalized_display_slot is None:
            normalized_display_slot = (
                "after_body"
                if normalized_dispatch_kind == "secondary_handoff"
                else "before_body"
            )
        step = {
            "type": "agent_step",
            "step_type": "dispatch",
            "dispatch_status": dispatch_status,
            "dispatch_stage": dispatch_stage,
        }
        if normalized_dispatch_kind:
            step["dispatch_kind"] = normalized_dispatch_kind
        if normalized_display_slot:
            step["display_slot"] = normalized_display_slot
        if dispatch_id:
            step["dispatch_id"] = dispatch_id
        if dispatch_target_agent:
            step["dispatch_target_agent"] = dispatch_target_agent
        if dispatch_message:
            step["dispatch_message"] = dispatch_message
        return step

    def _make_dispatch_timeline_event(
        self,
        *,
        source: str,
        message_id: str,
        dispatch_id: str,
        dispatch_kind: str,
        display_slot: str,
        text: str,
        partial: bool,
        target_agent: str | None = None,
    ) -> dict[str, Any]:
        event_fields: dict[str, Any] = {
            "source": source,
            "message_id": message_id,
            "dispatch_id": dispatch_id,
            "dispatch_kind": dispatch_kind,
            "display": "dispatch_card",
            "display_slot": display_slot,
            "text": text,
            "partial": partial,
        }
        if target_agent:
            event_fields["target_agent"] = target_agent
        return self._make_timeline_event("dispatch_delta", **event_fields)

    @staticmethod
    def _normalize_dispatch_message(text: str | None) -> str | None:
        if not text:
            return None
        normalized = " ".join(str(text).split())
        if not normalized:
            return None
        return AgentRunner._truncate_dispatch_text(normalized)

    def _truncate_dispatch_text(text: str | None) -> str | None:
        if not text:
            return text
        if len(text) <= 100:
            return text
        truncated = text[:100]
        if truncated[-1:].isalnum() and text[100:101].isalnum():
            last_space = truncated.rfind(" ")
            if last_space > 0:
                return truncated[: last_space + 1]
        return truncated

    @staticmethod
    def _append_dispatch_text(existing: str | None, incoming: str | None) -> str | None:
        if not incoming:
            return existing
        if not existing:
            return incoming
        if existing.endswith((" ", "\n", "\t")) or incoming.startswith((" ", "\n", "\t")):
            return f"{existing}{incoming}"[:100]
        if existing[-1:].isalnum() and incoming[:1].isalnum():
            if len(existing.split()[-1]) < 4 or len(incoming.split()[0]) < 4:
                return f"{existing}{incoming}"[:100]
            return f"{existing} {incoming}"[:100]
        return f"{existing}{incoming}"[:100]

    @staticmethod
    def _make_timeline_event(kind: str, **event_fields: Any) -> dict[str, Any]:
        return {"kind": "timeline", "event": {"kind": kind, **event_fields}}

    def _append_timeline_event(
        self, session: AgentSession, event: dict[str, Any]
    ) -> None:
        session.timeline_events.append(event)

    @staticmethod
    def _default_routing_dispatch_message() -> str:
        return "正在分析是否需要切换执行代理"

    def _build_secondary_handoff_ledger_entry(
        self, source_agent: str, target_agent: str
    ) -> str:
        return f"{source_agent} -> {target_agent}"

    def _activate_secondary_handoff(
        self,
        session: AgentSession,
        handoff_request: SecondaryHandoffRequest,
        *,
        source_agent: str,
        fallback_user_goal: str,
        append_timeline_event: bool = True,
    ) -> tuple[str, dict[str, Any]]:
        if handoff_request.target_agent != "basic_agent":
            raise ValueError(
                "coordinator_2 secondary handoff only supports target_agent=basic_agent"
            )
        handoff_task = (handoff_request.task or "").strip() or fallback_user_goal
        route_receipt = {
            "decider": source_agent,
            "decision": handoff_request.target_agent,
            "reason_summary": "secondary_handoff",
            "timeout_fallback": False,
        }
        session.behavior_records["route_receipt"] = route_receipt
        handoff_ledger = list(session.behavior_records.get("handoff_ledger") or [])
        handoff_ledger.append(
            self._build_secondary_handoff_ledger_entry(
                source_agent, handoff_request.target_agent
            )
        )
        session.behavior_records["handoff_ledger"] = handoff_ledger
        self._activate_profile_agent(
            session,
            handoff_request.target_agent,
            user_goal=handoff_task,
        )
        timeline_event = {
            "kind": "agent_switched",
            "source": source_agent,
            "target_agent": handoff_request.target_agent,
        }
        if append_timeline_event:
            self._append_timeline_event(session, timeline_event)
        return handoff_task, timeline_event

    @staticmethod
    def _extract_secondary_handoff_event(payload: dict[str, Any]) -> SecondaryHandoffRequest | None:
        if payload.get("type") != "secondary_handoff":
            return None
        target_agent = payload.get("target_agent")
        if not isinstance(target_agent, str) or not target_agent:
            return None
        task = payload.get("task")
        additional_args = payload.get("additional_args")
        return SecondaryHandoffRequest(
            target_agent=target_agent,
            task=task if isinstance(task, str) else None,
            additional_args=additional_args if isinstance(additional_args, dict) else None,
        )

    def _log_handoff_debug(self, event: str, **fields: Any) -> None:
        if not self.config.agent.handoff_debug_log_enabled:
            return
        try:
            payload = {
                "event": event,
                **fields,
            }
            log_path = Path(self.config.agent.handoff_debug_log_path).expanduser()
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except Exception:
            logger.exception("写入 handoff debug log 失败")

    def _coordinator_stream_secondary_handoff(
        self,
        session: AgentSession,
        message: str,
        pil_images: list | None,
        enable_thinking: bool | None = None,
        *, memory_turn: _LocalMemoryTurn | None = None,
        turn_stamp: str | None = None,
    ) -> AsyncGenerator[str, None]:
        async def _stream() -> AsyncGenerator[str, None]:
            active_message = message
            while True:
                secondary_handoff: SecondaryHandoffRequest | None = None
                buffered_events: list[str] = []
                trailing_terminal_event: str | None = None
                buffered_message_completed_events: list[str] = []
                buffered_content_events: list[str] = []
                buffered_agent_switched_events: list[str] = []
                async for event in self._run_basic_stream(
                    session, active_message, pil_images, enable_thinking,
                    turn_stamp=turn_stamp, memory_turn=memory_turn if active_message == message else None,
                ):
                    if event.startswith("data: "):
                        try:
                            payload = json.loads(event[6:])
                        except json.JSONDecodeError:
                            yield event
                            continue
                        if payload.get("type") == "session_start":
                            continue
                        timeline_event = payload.get("event")
                        if (
                            payload.get("type") == "timeline_event"
                            and isinstance(timeline_event, dict)
                            and timeline_event.get("kind") == "agent_switched"
                            and timeline_event.get("source") == "coordinator_2"
                        ):
                            buffered_agent_switched_events.append(event)
                            continue
                        extracted_handoff = self._extract_secondary_handoff_event(payload)
                        if extracted_handoff is not None:
                            secondary_handoff = extracted_handoff
                            self._log_handoff_debug(
                                "secondary_handoff_received",
                                session_id=session.session_id,
                                source_agent=session.current_agent_name,
                                target_agent=extracted_handoff.target_agent,
                                task=extracted_handoff.task,
                            )
                            continue
                        if (
                            secondary_handoff is not None
                        ):
                            if payload.get("type") in {"aborted", "error"}:
                                trailing_terminal_event = event
                                continue
                            if payload.get("type") == "done":
                                continue
                            if payload.get("type") == "content":
                                buffered_content_events.append(event)
                                continue
                            if (
                                payload.get("type") == "timeline_event"
                                and isinstance(timeline_event, dict)
                                and timeline_event.get("kind") == "message_completed"
                                and timeline_event.get("source") == "coordinator_2"
                            ):
                                buffered_message_completed_events.append(event)
                                continue
                            buffered_events.append(event)
                            continue
                    yield event

                handoff_request = secondary_handoff
                if handoff_request is None:
                    for buffered_agent_switched_event in buffered_agent_switched_events:
                        yield buffered_agent_switched_event
                    for buffered_content_event in buffered_content_events:
                        yield buffered_content_event
                    return

                for buffered_event in buffered_events:
                    yield buffered_event

                if trailing_terminal_event is not None:
                    yield trailing_terminal_event
                    yield f"data: {json.dumps({'type': 'done', 'session_id': session.session_id}, ensure_ascii=False)}\n\n"
                    return

                try:
                    active_message, timeline_event = self._activate_secondary_handoff(
                        session,
                        handoff_request,
                        source_agent="coordinator_2",
                        fallback_user_goal=active_message,
                        append_timeline_event=True,
                    )
                except ValueError as exc:
                    yield f"data: {json.dumps({'type': 'error', 'error': str(exc)}, ensure_ascii=False)}\n\n"
                    yield f"data: {json.dumps({'type': 'done', 'session_id': session.session_id}, ensure_ascii=False)}\n\n"
                    return
                self._log_handoff_debug(
                    "secondary_handoff_activated",
                    session_id=session.session_id,
                    target_agent=handoff_request.target_agent,
                    handoff_message=(memory_turn.raw_content
                        if memory_turn is not None and active_message == memory_turn.model_content else active_message),
                )
                yield f"data: {json.dumps(self._make_dispatch_step('completed', 'handoff', dispatch_target_agent=handoff_request.target_agent, dispatch_kind='secondary_handoff', display_slot='after_body', dispatch_id=f'dispatch-{session.session_id}-secondary-handoff'), ensure_ascii=False)}\n\n"
                for buffered_message_completed_event in buffered_message_completed_events:
                    yield buffered_message_completed_event
                yield f"data: {json.dumps({'type': 'timeline_event', 'event': timeline_event}, ensure_ascii=False)}\n\n"
                for buffered_agent_switched_event in buffered_agent_switched_events:
                    yield buffered_agent_switched_event

        return _stream()

    async def _coordinator_sync_secondary_handoff(
        self,
        session: AgentSession,
        message: str,
        pil_images: list | None,
        enable_thinking: bool | None = None,
        *, memory_turn: _LocalMemoryTurn | None = None,
        turn_stamp: str | None = None,
    ) -> dict:
        try:
            result = await self._run_basic_sync(
                session, message, pil_images, enable_thinking, turn_stamp=turn_stamp, memory_turn=memory_turn,
            )
        except ValueError as exc:
            return {
                "session_id": session.session_id,
                "answer": str(exc),
                "steps": [],
            }
        if not isinstance(result.get("answer"), SecondaryHandoffRequest):
            return result

        handoff_message, _timeline_event = self._activate_secondary_handoff(
            session,
            result["answer"],
            source_agent="coordinator_2",
            fallback_user_goal=message,
        )
        try:
            return await self._run_basic_sync(
                session, handoff_message, pil_images, enable_thinking,
                turn_stamp=turn_stamp, memory_turn=memory_turn if handoff_message == message else None,
            )
        except ValueError as exc:
            return {
                "session_id": session.session_id,
                "answer": str(exc),
                "steps": [],
            }

    def _compile_context_pack(
        self, session: AgentSession, target_agent: str, user_goal: str
    ) -> dict[str, Any]:
        route_receipt = session.behavior_records.get("route_receipt")
        if not route_receipt:
            for event in reversed(session.timeline_events):
                if event.get("kind") == "routing_decision":
                    decision = event.get("target_agent") or event.get("decision")
                    route_receipt = {
                        "decider": event.get("source"),
                        "decision": decision,
                        "reason_summary": event.get("reason_summary")
                        or event.get("reason"),
                        "timeout_fallback": False,
                    }
                    break
                if event.get("kind") == "routing_timeout_fallback":
                    route_receipt = {
                        "decider": event.get("from_agent") or event.get("source"),
                        "decision": event.get("target_agent"),
                        "reason_summary": event.get("reason") or "timeout_fallback",
                        "timeout_fallback": True,
                    }
                    break

        # v2 Prefix Cache Stability：_compile_context_pack 仅作为 Tier 2 审计快照。
        # 严禁返回任何会随轮次变化或被 LLM 消费的字段。
        # session_id 也不进 prompt 主体，因此 session_frame 不带 session_id。
        return {
            "routing_receipt": route_receipt or {},
        }

    def _derive_current_user_goal(self, session: AgentSession) -> str:
        runtime_agent = self._get_runtime_agent(session)
        if hasattr(runtime_agent, "memory") and hasattr(runtime_agent.memory, "steps"):
            for step in reversed(runtime_agent.memory.steps):
                if isinstance(step, TaskStep) and step.task:
                    return str(step.task)
        return ""

    @staticmethod
    def _strip_transient_state_fields(state: dict[str, Any] | None) -> dict[str, Any] | None:
        # v2 Prefix Cache Stability：v1 时代这里曾 pop "context_pack"，
        # 但 v2 已不再向 state 写入该字段，pop 操作变成 no-op 反而误导阅读。
        # 此函数现在仅作为深拷贝 hook：未来若新增 transient state 字段，
        # 在此显式 pop 即可。
        if state is None:
            return None
        return deepcopy(state)

    async def _run_coordinator_routing_stream(
        self, session: AgentSession, message: str, pil_images: list | None,
        *, memory_turn: _LocalMemoryTurn | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        coordinator_agent = session.agent
        routing_message_id = f"routing-card-{session.session_id}"
        routing_dispatch_id = f"dispatch-{session.session_id}-routing"
        routing_source = "coordinator_1"
        if not isinstance(coordinator_agent, SmartToolCallingAgent) or not isinstance(
            getattr(coordinator_agent, "model", None), LocalLLMModel
        ):
            yield {"kind": "result", "route": {"kind": "passthrough"}}
            return

        routing_projections = (
            memory_turn.pending_historical_projections()
            if memory_turn is not None and memory_turn.session is session
            else None
        )
        routing_messages = list(
            coordinator_agent.write_memory_to_messages(
                **({"task_projections": routing_projections} if routing_projections else {})
            )
        )
        coordinator_content: list[dict] = []
        if pil_images:
            coordinator_content.extend({"type": "image", "image": img} for img in pil_images)
        coordinator_content.append(
            {
                "type": "text",
                "text": self._build_coordinator_turn_message(message, routing_source, session=session),
            }
        )
        routing_messages.append(
            ChatMessage(role=MessageRole.USER, content=coordinator_content)
        )
        accepted_partial = False

        def record_partial_provider_acceptance():
            nonlocal accepted_partial
            with session._run_lock:
                accepted_partial = memory_turn._can_accept_under_lock()

        def commit_interrupted_task():
            if memory_turn is None or not accepted_partial:
                return None
            if coordinator_agent.native_tool_protocol:
                task = self._native_routing_task(routing_messages[-1])
            else:
                task = TaskStep(task=message, task_images=pil_images)
            if memory_turn.model_content != memory_turn.raw_content:
                task._local_memory_cleared_task = (
                    self._build_coordinator_turn_message(
                        memory_turn.raw_content, routing_source, session=session
                    )
                    if coordinator_agent.native_tool_protocol
                    else memory_turn.raw_content
                )

            def commit():
                coordinator_agent.memory.steps.append(task)
                session.has_run = True
                session.has_shared_history = True

            # The provider callback observed this exact run before Stop. The
            # async routing owner finalizes the task while that run is live.
            if memory_turn.accept(commit, provider_accepted=True):
                event = memory_turn.take_event()
                if event is not None:
                    return {"kind": "timeline", "event": event["event"]}
            return None

        yield {
            "kind": "dispatch",
            "dispatch_status": "running",
            "dispatch_stage": "routing",
            "dispatch_kind": "routing",
            "display_slot": "before_body",
            "dispatch_id": routing_dispatch_id,
        }
        timeline_event = self._make_timeline_event(
            "routing_started",
            source=routing_source,
            message_id=routing_message_id,
        )
        self._append_timeline_event(session, timeline_event["event"])
        yield timeline_event

        request_id = None
        stream_thread: threading.Thread | None = None
        worker_run_scope_id: str | None = None
        worker_cleanup_required = threading.Event()
        worker_exited = threading.Event()
        cleanup_lock = threading.Lock()
        cleanup_complete = False
        run_scope_id = session.active_run_scope_ids[-1] if session.active_run_scope_ids else None
        current_session_context.set(session.session_id, run_scope_id)
        dispatch_accumulated_text: str | None = None
        timeline_accumulated_text: str | None = None
        routing_request_kwargs = {}
        if routing_source == "coordinator_1":
            routing_request_kwargs = {
                "temperature": self.config.agent.coordinator_1_routing_temperature,
                "max_tokens": self.config.agent.coordinator_1_routing_max_tokens,
                "extra_body": deepcopy(
                    self.config.agent.coordinator_1_routing_extra_body
                ),
                "retry_without_extra_body": True,
            }
        if memory_turn is not None:
            routing_request_kwargs["on_provider_accept"] = record_partial_provider_acceptance
        routing_timeout_seconds = None
        routing_started_at = None
        if routing_source == "coordinator_1":
            routing_timeout_seconds = max(
                0.0, float(self.config.agent.coordinator_1_timeout_seconds)
            )
            routing_started_at = time.monotonic()
        try:
            from backend.llm_service import (
                abort_request,
                create_request_id,
            )
            from smolagents.models import agglomerate_stream_deltas

            def _timeout_fallback_route() -> dict[str, Any] | None:
                if routing_timeout_seconds is None or routing_started_at is None:
                    return None
                if time.monotonic() - routing_started_at <= routing_timeout_seconds:
                    return None
                return {
                    "kind": "switch",
                    "target_agent": "basic_agent",
                    "reason": "timeout_fallback",
                }

            def _abort_request_if_needed() -> None:
                if request_id:
                    abort_request(request_id)

            def _join_stream_thread_if_needed() -> None:
                if stream_thread is not None and stream_thread.is_alive():
                    stream_thread.join(timeout=0.05)

            def _emit_timeout_fallback() -> dict[str, Any]:
                _abort_request_if_needed()
                return {
                    "kind": "switch",
                    "target_agent": "basic_agent",
                    "reason": "timeout_fallback",
                }

            request_id = create_request_id()
            session_request_manager.set(session.session_id, request_id)
            loop = asyncio.get_running_loop()
            queue: asyncio.Queue[object] = asyncio.Queue()
            stream_done = object()

            def _cleanup_routing_request() -> None:
                nonlocal cleanup_complete
                with cleanup_lock:
                    if cleanup_complete or not request_id:
                        return
                    cleanup_complete = True
                    session_request_manager.clear(session.session_id, request_id)
                    if hasattr(coordinator_agent.model, "clear_stream_state"):
                        coordinator_agent.model.clear_stream_state(request_id)
                    if hasattr(coordinator_agent.model, "llm_service") and hasattr(
                        coordinator_agent.model.llm_service, "discard_stream_usage"
                    ):
                        coordinator_agent.model.llm_service.discard_stream_usage(request_id)

            def _enqueue_stream_item(item: object) -> None:
                try:
                    loop.call_soon_threadsafe(queue.put_nowait, item)
                except RuntimeError:
                    pass

            def _stream_worker():
                try:
                    stream = coordinator_agent.model.generate_stream(
                        routing_messages,
                        stop_sequences=["Observation:"],
                        tools_to_call_from=coordinator_agent.tools_and_managed_agents if coordinator_agent.native_tool_protocol else [],
                        request_id=request_id,
                        **routing_request_kwargs,
                    )
                    for delta in stream:
                        _enqueue_stream_item(delta)
                except Exception as e:
                    _enqueue_stream_item(e)
                finally:
                    _enqueue_stream_item(stream_done)
                    worker_exited.set()
                    if worker_cleanup_required.is_set():
                        _cleanup_routing_request()
                    current_session_context.clear()
                    if worker_run_scope_id is not None:
                        session.finish_run(worker_run_scope_id)

            # Preserve request-scoped context variables in the worker thread.
            worker_run_scope_id = session.begin_run()
            _routing_ctx = contextvars.copy_context()
            stream_thread = threading.Thread(
                target=_routing_ctx.run,
                args=(_stream_worker,),
                name="coordinator-routing-stream-worker",
                daemon=True,
            )
            try:
                stream_thread.start()
            except Exception:
                session.finish_run(worker_run_scope_id)
                worker_run_scope_id = None
                raise

            deltas = []
            while True:
                timeout_route = _timeout_fallback_route()
                if timeout_route is not None:
                    timeout_route = _emit_timeout_fallback()
                    _join_stream_thread_if_needed()
                    timeline_event = self._make_timeline_event(
                        "routing_timeout_fallback",
                        source=routing_source,
                        message_id=routing_message_id,
                        from_agent="coordinator_1",
                        target_agent="basic_agent",
                        reason="timeout_fallback",
                    )
                    self._append_timeline_event(session, timeline_event["event"])
                    yield timeline_event
                    dispatch_timeline_event = self._make_dispatch_timeline_event(
                        source=routing_source,
                        message_id=routing_message_id,
                        dispatch_id=routing_dispatch_id,
                        dispatch_kind="routing",
                        display_slot="before_body",
                        text="coordinator_1 路由超时，回退到 basic_agent",
                        partial=True,
                        target_agent="basic_agent",
                    )
                    self._append_timeline_event(session, dispatch_timeline_event["event"])
                    yield dispatch_timeline_event
                    yield {
                        "kind": "dispatch",
                        "dispatch_status": "running",
                        "dispatch_stage": "routing",
                        "dispatch_kind": "routing",
                        "display_slot": "before_body",
                        "dispatch_id": routing_dispatch_id,
                        "dispatch_message": "coordinator_1 路由超时，回退到 basic_agent",
                    }
                    yield {"kind": "result", "route": timeout_route}
                    return
                if session.check_aborted() or (run_scope_id and run_abort_manager.is_aborted(run_scope_id)):
                    _abort_request_if_needed()
                    _join_stream_thread_if_needed()
                    event = commit_interrupted_task()
                    if event is not None:
                        yield event
                    yield {
                        "kind": "dispatch",
                        "dispatch_status": "aborted",
                        "dispatch_stage": "routing",
                        "dispatch_kind": "routing",
                        "display_slot": "before_body",
                        "dispatch_id": routing_dispatch_id,
                        "dispatch_message": "任务调度已中止",
                    }
                    yield {"kind": "result", "route": {"kind": "aborted"}}
                    return
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=0.05)
                except asyncio.TimeoutError:
                    continue
                if item is stream_done:
                    break
                if isinstance(item, Exception):
                    event = commit_interrupted_task()
                    if event is not None:
                        yield event
                    raise item
                delta = item
                deltas.append(delta)
                delta_text = getattr(delta, "content", None)
                if delta_text:
                    raw_delta_text = str(delta_text)
                    dispatch_message = self._normalize_dispatch_message(raw_delta_text)
                    if raw_delta_text:
                        if timeline_accumulated_text:
                            timeline_accumulated_text = f"{timeline_accumulated_text}{raw_delta_text}"
                        else:
                            timeline_accumulated_text = raw_delta_text
                        dispatch_accumulated_text = self._normalize_dispatch_message(
                            timeline_accumulated_text
                        )
                    if dispatch_message and dispatch_accumulated_text:
                        timeline_event = self._make_timeline_event(
                            "routing_delta",
                            source=routing_source,
                            message_id=routing_message_id,
                            text=timeline_accumulated_text,
                            partial=True,
                        )
                        self._append_timeline_event(session, timeline_event["event"])
                        yield timeline_event
                        dispatch_timeline_event = self._make_dispatch_timeline_event(
                            source=routing_source,
                            message_id=routing_message_id,
                            dispatch_id=routing_dispatch_id,
                            dispatch_kind="routing",
                            display_slot="before_body",
                            text=dispatch_accumulated_text,
                            partial=True,
                        )
                        self._append_timeline_event(session, dispatch_timeline_event["event"])
                        yield dispatch_timeline_event
                        yield {
                            "kind": "dispatch",
                            "dispatch_status": "running",
                            "dispatch_stage": "routing",
                            "dispatch_kind": "routing",
                            "display_slot": "before_body",
                            "dispatch_id": routing_dispatch_id,
                            "dispatch_message": dispatch_accumulated_text,
                        }

            if session.check_aborted() or (run_scope_id and run_abort_manager.is_aborted(run_scope_id)):
                event = commit_interrupted_task()
                if event is not None:
                    yield event
                yield {
                    "kind": "dispatch",
                    "dispatch_status": "aborted",
                    "dispatch_stage": "routing",
                    "dispatch_kind": "routing",
                    "display_slot": "before_body",
                    "dispatch_id": routing_dispatch_id,
                    "dispatch_message": "任务调度已中止",
                }
                yield {"kind": "result", "route": {"kind": "aborted"}}
                return

            if deltas:
                chat_message = agglomerate_stream_deltas(deltas)
            else:
                chat_message = ChatMessage(role=MessageRole.ASSISTANT, content="")
            if hasattr(coordinator_agent.model, "get_stream_state"):
                stream_state = coordinator_agent.model.get_stream_state(request_id) or {}
                # The visible gate suppresses control deltas. Classification must
                # therefore use only the raw provider-classified visible content,
                # never reasoning_content or an agglomerated fallback.
                chat_message.content = stream_state.get("content", "") or ""
                if coordinator_agent.native_tool_protocol:
                    chat_message.control_resolution = stream_state.get("control_resolution")
                    chat_message.tool_calls = stream_state.get("provider_tool_calls") or chat_message.tool_calls
                    chat_message.reasoning_content = stream_state.get("reasoning") or None

            coordinator_output = (getattr(chat_message, "content", "") or "").strip()
            if coordinator_output:
                logger.info(f"[COORDINATOR] {coordinator_output}")

            route = self._classify_coordinator_output(chat_message, session=session)
            if coordinator_agent.native_tool_protocol and route.get("kind") == "final":
                route["native_turn"] = (routing_messages[-1], chat_message)
            if coordinator_agent.native_tool_protocol and route.get("control_call") is not None:
                if not self._record_native_routing_call(session, routing_messages[-1], chat_message, route, memory_turn=memory_turn):
                    yield {"kind": "result", "route": {"kind": "aborted"}}
                    return
            if route.get("kind") == "switch" and route.get("target_agent"):
                timeline_event = self._make_timeline_event(
                    "routing_decision",
                    source=routing_source,
                    message_id=routing_message_id,
                    target_agent=route["target_agent"],
                    **({"reason": route["reason"]} if route.get("reason") else {}),
                )
                self._append_timeline_event(session, timeline_event["event"])
                yield timeline_event
            elif route.get("kind") == "final":
                timeline_event = self._make_timeline_event(
                    "routing_decision",
                    source=routing_source,
                    message_id=routing_message_id,
                    decision="direct_answer",
                )
                self._append_timeline_event(session, timeline_event["event"])
                yield timeline_event
            yield {"kind": "result", "route": route}
        finally:
            current_session_context.clear()
            if request_id:
                if stream_thread is not None and stream_thread.is_alive():
                    worker_cleanup_required.set()
                    if worker_exited.is_set():
                        _cleanup_routing_request()
                else:
                    _cleanup_routing_request()

    @staticmethod
    def _native_routing_task(user_message) -> TaskStep:
        content = user_message.content
        task_text = "".join(part.get("text", "") for part in content if part.get("type") == "text")
        task_images = [part["image"] for part in content if part.get("type") == "image"]
        task = TaskStep(task=task_text, task_images=task_images or None)
        task.canonical_routing_tail = True
        return task

    def _record_native_routing_call(self, session, user_message, chat_message, route, *, memory_turn=None):
        from smolagents.memory import ToolCall as MemoryToolCall
        call = route["control_call"]
        # Store the exact accepted routing tail; no UI dispatch text enters memory.
        task = self._native_routing_task(user_message)
        if memory_turn is not None and memory_turn.model_content != memory_turn.raw_content:
            task._local_memory_cleared_task = self._build_coordinator_turn_message(
                memory_turn.raw_content, "coordinator_1", session=session
            )
        step = ActionStep(step_number=len(session.agent.memory.steps) + 1, timing=Timing(start_time=time.time(), end_time=time.time()),
            model_output=native_control_prose(chat_message.content or ""),
            tool_calls=[MemoryToolCall(name="switch_agent", arguments=call.function.arguments, id=call.id)])
        step.canonical_reasoning_content = getattr(chat_message, "reasoning_content", None)
        status = route.get("status", "completed")
        receipt = (f"Routing request accepted: target_agent={route['target_agent']}" if status == "completed"
                   else f"Routing request rejected: {route['error']}")
        step.canonical_tool_results = [CanonicalToolResult(call.id, "switch_agent", receipt, status)]
        def commit():
            session.agent.memory.steps.extend((task, step))

        if memory_turn is not None:
            return memory_turn.accept(commit)
        commit()
        return True

    def _classify_coordinator_output(
        self,
        chat_message,
        *,
        parse_tool_text: bool = True,
        session=None,
    ) -> dict:
        content = getattr(chat_message, "content", None)
        if content is not None and not isinstance(content, str):
            return {
                "kind": "invalid",
                "error": "Coordinator returned non-text content",
            }

        try:
            model = session.agent.model if session is not None else self.model
            if not isinstance(model, LocalLLMModel):
                # Transport-only agents and old inspection objects do not own
                # a protocol adapter. Resolve using the actual pinned dialect.
                model = (LocalLLMModel(llm_service=self.llm_service, session=session)
                         if getattr(session, "tool_protocol", "legacy_text") == "qwen35-native" else self.model)
            resolution = getattr(chat_message, "control_resolution", None)
            if not isinstance(resolution, AssistantControlResolution):
                resolution = model._resolve_assistant_control(
                content or "",
                getattr(chat_message, "tool_calls", None),
                (),
                allowed_agent_names=(
                    set(self.config.agent.enabled_agent_profiles) - {"coordinator_1"}
                ),
            )
        except TextToolProtocolError as exc:
            return {"kind": "invalid", "error": str(exc)}

        if resolution.tool_calls:
            return {
                "kind": "invalid",
                "error": "Coordinator must return a direct answer or switch_agent command",
            }
        if resolution.switch_agent is not None and session is not None:
            maximum = getattr(session, "max_agent_switches_per_turn", self.config.agent.max_agent_switches_per_turn)
            if session.turn_switch_count >= maximum:
                return {
                    "kind": "invalid",
                    "error": "Agent switch limit reached",
                    "status": "failed",
                    "target_agent": resolution.switch_agent.target_agent,
                    **({"control_call": resolution.control_call} if resolution.control_call is not None else {}),
                }
        if resolution.switch_agent is not None:
            return {
                "kind": "switch",
                "target_agent": resolution.switch_agent.target_agent,
                **({"control_call": resolution.control_call} if resolution.control_call is not None else {}),
            }

        text = (content or "").strip()
        if resolution.source == "natural" and text:
            return {"kind": "final", "answer": content if model.native_tool_protocol is True else text}
        return {
            "kind": "invalid",
            "error": "Coordinator returned an empty routing response",
        }

    def _run_coordinator_routing_pass(
        self, session: AgentSession, message: str, pil_images: list | None,
        *, memory_turn: _LocalMemoryTurn | None = None,
    ) -> dict:
        coordinator_agent = session.agent
        routing_message_id = f"routing-card-{session.session_id}"
        routing_source = "coordinator_1"
        if not isinstance(coordinator_agent, SmartToolCallingAgent) or not isinstance(
            getattr(coordinator_agent, "model", None), LocalLLMModel
        ):
            return {"kind": "passthrough"}
        routing_projections = (
            memory_turn.pending_historical_projections()
            if memory_turn is not None and memory_turn.session is session
            else None
        )
        routing_messages = list(
            coordinator_agent.write_memory_to_messages(
                **({"task_projections": routing_projections} if routing_projections else {})
            )
        )
        coordinator_content: list[dict] = []
        if pil_images:
            coordinator_content.extend({"type": "image", "image": img} for img in pil_images)
        coordinator_content.append(
            {
                "type": "text",
                "text": self._build_coordinator_turn_message(message, routing_source, session=session),
            }
        )
        routing_messages.append(
            ChatMessage(role=MessageRole.USER, content=coordinator_content)
        )

        request_id = None
        current_session_context.set(session.session_id)
        try:
            from backend.llm_service import create_request_id

            self._append_timeline_event(
                session,
                self._make_timeline_event(
                    "routing_started",
                    source=routing_source,
                    message_id=routing_message_id,
                )["event"],
            )
            request_id = create_request_id()
            session_request_manager.set(session.session_id, request_id)
            chat_message = coordinator_agent.model.generate(
                routing_messages,
                stop_sequences=["Observation:"],
                tools_to_call_from=coordinator_agent.tools_and_managed_agents if coordinator_agent.native_tool_protocol else [],
                request_id=request_id,
                temperature=self.config.agent.coordinator_1_routing_temperature,
                max_tokens=self.config.agent.coordinator_1_routing_max_tokens,
                extra_body=deepcopy(
                    self.config.agent.coordinator_1_routing_extra_body
                ),
                retry_without_extra_body=True,
            )
            route = self._classify_coordinator_output(chat_message, session=session)
            if coordinator_agent.native_tool_protocol and route.get("kind") == "final":
                route["native_turn"] = (routing_messages[-1], chat_message)
            if coordinator_agent.native_tool_protocol and route.get("control_call") is not None:
                if not self._record_native_routing_call(session, routing_messages[-1], chat_message, route, memory_turn=memory_turn):
                    return {"kind": "aborted"}
            if route.get("kind") == "switch" and route.get("target_agent"):
                self._append_timeline_event(
                    session,
                    self._make_timeline_event(
                        "routing_decision",
                        source=routing_source,
                        message_id=routing_message_id,
                        target_agent=route["target_agent"],
                        **({"reason": route["reason"]} if route.get("reason") else {}),
                    )["event"],
                )
            elif route.get("kind") == "final":
                self._append_timeline_event(
                    session,
                    self._make_timeline_event(
                        "routing_decision",
                        source=routing_source,
                        message_id=routing_message_id,
                        decision="direct_answer",
                    )["event"],
                )
            return route
        finally:
            current_session_context.clear()
            if request_id:
                session_request_manager.clear(session.session_id, request_id)

    def _next_action_step_number(self, agent: MultiStepAgent) -> int:
        action_steps = [
            step
            for step in getattr(getattr(agent, "memory", None), "steps", [])
            if isinstance(step, ActionStep)
        ]
        if not action_steps:
            return 1
        return max((step.step_number or 0) for step in action_steps) + 1

    def _commit_direct_answer_to_shared_memory(
        self,
        session: AgentSession,
        message: str,
        answer: str,
        pil_images: list | None,
        *,
        native_turn=None,
        memory_turn: _LocalMemoryTurn | None = None,
    ) -> bool:
        runtime_agent = self._get_runtime_agent(session)
        if getattr(session, "tool_protocol", "legacy_text") == "qwen35-native" and native_turn is not None:
            user_message, assistant_message = native_turn
            task = self._native_routing_task(user_message)
            is_native_routing = True
        else:
            assistant_message = None
            task = TaskStep(task=message, task_images=pil_images)
            is_native_routing = False
        if memory_turn is not None and memory_turn.model_content != memory_turn.raw_content:
            task._local_memory_cleared_task = (
                self._build_coordinator_turn_message(
                    memory_turn.raw_content, "coordinator_1", session=session
                )
                if is_native_routing
                else memory_turn.raw_content
            )
        step = ActionStep(
            step_number=self._next_action_step_number(runtime_agent),
            timing=Timing(start_time=0.0, end_time=0.0),
            model_output=answer,
            tool_calls=None,
            observations=None,
            action_output=answer,
            is_final_answer=True,
        )
        if assistant_message is not None:
            step.canonical_reasoning_content = getattr(assistant_message, "reasoning_content", None)

        def commit():
            runtime_agent.memory.steps.extend((task, step))
            session.has_run = True
            session.has_shared_history = True

        if memory_turn is not None:
            return memory_turn.accept(commit)
        commit()
        return True

    def _activate_profile_agent(
        self, session: AgentSession, profile_name: str, user_goal: str | None = None
    ) -> MultiStepAgent:
        if session.turn_switch_count >= getattr(
                session, "max_agent_switches_per_turn", self.config.agent.max_agent_switches_per_turn):
            raise ValueError("Agent switch limit reached")
        prior_agent = self._get_runtime_agent(session)
        shared_steps = []
        if hasattr(prior_agent, "memory") and hasattr(prior_agent.memory, "steps"):
            shared_steps = list(prior_agent.memory.steps)

        shared_state = None
        if hasattr(prior_agent, "state"):
            shared_state = self._strip_transient_state_fields(prior_agent.state)

        # v2 Prefix Cache Stability：不再调用 _compile_context_pack，也不再向
        # next_agent.state 写入 context_pack。该字段历史上是死数据（LLM 从未
        # 消费），写入会误导未来维护者并破坏 prefix cache 稳定性。

        next_agent = self._build_profile_agent(
            profile_name,
            session=session,
        )
        if hasattr(next_agent, "memory") and hasattr(next_agent.memory, "steps"):
            next_agent.memory.steps = shared_steps
        if shared_state is not None and hasattr(next_agent, "state"):
            next_agent.state = shared_state

        session.agent = next_agent
        session.active_agent = next_agent
        session.current_agent_name = profile_name
        session.turn_switch_count += 1
        session.has_shared_history = session.has_shared_history or bool(shared_steps)
        return next_agent

    def _extract_sync_steps(self, agent: MultiStepAgent) -> list[dict]:
        steps: list[dict] = []
        for step in agent.memory.steps:
            if isinstance(step, AsyncToolResultStep):
                steps.append(
                    {
                        "type": "async_tool_result",
                        "job_id": step.job_id,
                        "name": step.tool_name,
                        "status": step.status,
                        "observation": step.content,
                    }
                )
                continue
            if isinstance(step, AgentMessageStep):
                steps.append(
                    {
                        "type": "agent_message",
                        "message_id": step.envelope.message_id,
                        "assignment_id": step.envelope.assignment_id,
                        "kind": step.envelope.kind,
                        "sender": step.envelope.sender,
                        "recipient": step.envelope.recipient,
                        "status": step.envelope.status,
                        "content": step.content,
                    }
                )
                continue
            if isinstance(step, ActionStep):
                step_info: dict = {"step_number": step.step_number}
                if step.model_output:
                    step_info["thought"] = str(step.model_output)
                if step.tool_calls:
                    step_info["tool_calls"] = [
                        {"name": tc.name, "input": self._safe_serialize(tc.arguments)}
                        for tc in step.tool_calls
                    ]
                if step.observations and not getattr(step, "is_final_answer", False):
                    step_info["observation"] = step.observations
                steps.append(step_info)
        return steps

    async def _run_basic_sync(
        self,
        session: AgentSession,
        message: str,
        pil_images: list | None,
        enable_thinking: bool | None = None,
        *, memory_turn: _LocalMemoryTurn | None = None,
        turn_stamp: str | None = None,
    ) -> dict:
        agent = session.agent
        block = self._task_context(session.current_agent_name, turn_stamp)
        raw_message = memory_turn.raw_content if memory_turn else message
        session_id = session.session_id
        run_scope_id = session.begin_run()
        worker_started = threading.Event()
        worker_done = threading.Event()
        try:
            def _run():
                worker_started.set()
                reasoning_token = None
                block_token = None
                memory_token = None
                try:
                    from .local_llm_model import _normal_turn_enable_thinking

                    reasoning_token = _normal_turn_enable_thinking.set(enable_thinking)
                    block_token = _task_context_block.set(block)
                    memory_token = _local_memory_turn.set(memory_turn)
                    current_session_context.set(session_id, run_scope_id)
                    self._bind_tool_runtime_context(
                        agent, session_id, run_scope_id, session.capability
                    )
                    _should_reset = not session.has_run
                    session.has_run = True
                    return agent.run(raw_message, reset=_should_reset, images=pil_images)
                finally:
                    if block_token is not None:
                        _task_context_block.reset(block_token)
                    if memory_token is not None:
                        _local_memory_turn.reset(memory_token)
                    if reasoning_token is not None:
                        from .local_llm_model import _normal_turn_enable_thinking

                        _normal_turn_enable_thinking.reset(reasoning_token)
                    current_session_context.clear()
                    session.finish_run(run_scope_id)
                    worker_done.set()

            loop = asyncio.get_event_loop()
            future = loop.run_in_executor(None, _run)
            try:
                result = await asyncio.shield(future)
            except asyncio.CancelledError:
                self.abort_session(session_id)
                run_abort_manager.abort(run_scope_id)
                try:
                    agent.interrupt_switch = True
                except Exception:
                    pass
                if not worker_started.is_set() and future.cancel():
                    raise
                while not worker_done.is_set():
                    try:
                        if not future.done():
                            await asyncio.shield(future)
                        else:
                            await asyncio.sleep(0.01)
                    except asyncio.CancelledError:
                        continue
                    except BaseException:
                        if worker_done.is_set():
                            break
                        await asyncio.sleep(0.01)
                raise
            session.has_shared_history = True
            return {
                "session_id": session.session_id,
                "answer": result if isinstance(result, SecondaryHandoffRequest) else str(result) if result is not None else "",
                "steps": self._extract_sync_steps(agent),
            }
        finally:
            if not worker_started.is_set():
                session.finish_run(run_scope_id)

    async def _run_basic_stream(
        self,
        session: AgentSession,
        message: str,
        pil_images: list | None,
        enable_thinking: bool | None = None,
        *, memory_turn: _LocalMemoryTurn | None = None,
        turn_stamp: str | None = None,
    ) -> AsyncGenerator[str, None]:
        agent = session.agent
        block = self._task_context(session.current_agent_name, turn_stamp)
        raw_message = memory_turn.raw_content if memory_turn else message
        session_id = session.session_id
        run_scope_id = session.begin_run()
        use_chat_bubble_timeline = session.current_agent_name == "coordinator_2"

        loop = asyncio.get_event_loop()
        queue: asyncio.Queue[dict | None] = asyncio.Queue()
        timeline_sink = (loop, queue)
        session.timeline_event_sinks.append(timeline_sink)
        worker_completed = threading.Event()

        def _run_agent():
            from .local_llm_model import _normal_turn_enable_thinking
            from smolagents.agents import ToolOutput as SmolToolOutput
            from smolagents.memory import (
                ToolCall as MemoryToolCall,
                ActionStep as MemoryActionStep,
            )

            reasoning_token = _normal_turn_enable_thinking.set(enable_thinking)
            block_token = _task_context_block.set(block)
            memory_token = _local_memory_turn.set(memory_turn)

            _buf_tool_calls: list[dict] = []
            _buf_observations: list[dict] = []
            _pending_final_content: list[str] = []
            _emitted_final_content: list[str | None] = [None]
            _last_streamed_thought_text: list[str | None] = [None]
            _pending_streamed_thought: list[str | None] = [None]
            _thought_already_sent: list[bool] = [False]
            active_chat_message_id: str | None = None
            streamed_chat_content_parts: list[str] = []
            pending_secondary_handoff: SecondaryHandoffRequest | None = None
            stream_aborted = False
            run_completed = False

            def _chat_bubble_already_ends_with(text: str | None) -> bool:
                if not text:
                    return True
                streamed_chat_content = "".join(streamed_chat_content_parts)
                if not streamed_chat_content:
                    return False
                return streamed_chat_content.endswith(text)

            def _ensure_chat_message_started() -> str:
                nonlocal active_chat_message_id
                if active_chat_message_id is None:
                    active_chat_message_id = f"assistant-msg-{run_scope_id}"
                    self._queue_timeline_message_event(
                        loop,
                        queue,
                        session,
                        kind="message_started",
                        source="coordinator_2",
                        message_id=active_chat_message_id,
                        display="chat_bubble",
                    )
                return active_chat_message_id

            def _emit_chat_bubble_delta(
                text: str, *, partial: bool, reasoning: bool = False
            ) -> None:
                if not text:
                    return
                message_id = _ensure_chat_message_started()
                self._queue_timeline_message_event(
                    loop,
                    queue,
                    session,
                    kind="message_delta",
                    source="coordinator_2",
                    message_id=message_id,
                    text=text,
                    partial=partial,
                    reasoning=reasoning,
                    display="chat_bubble",
                )
                streamed_chat_content_parts.append(text)

            def _emit_chat_bubble_delta_raw(
                text: str, *, partial: bool, reasoning: bool = False
            ) -> None:
                if not text:
                    return
                message_id = _ensure_chat_message_started()
                self._queue_timeline_message_event(
                    loop,
                    queue,
                    session,
                    kind="message_delta",
                    source="coordinator_2",
                    message_id=message_id,
                    text=text,
                    partial=partial,
                    reasoning=reasoning,
                    display="chat_bubble",
                )
                streamed_chat_content_parts.append(text)

            def _normalize_final_answer_candidate(value: Any) -> str | None:
                if value is None or isinstance(value, SecondaryHandoffRequest):
                    return None
                text = str(value).strip()
                return text or None

            def _append_pending_final_content(value: Any) -> str | None:
                text = _normalize_final_answer_candidate(value)
                if not text:
                    return None
                if _emitted_final_content[0] == text:
                    return text
                if _pending_final_content and _pending_final_content[-1] == text:
                    return text
                if _last_streamed_thought_text[0] == text:
                    _thought_already_sent[0] = False
                    _last_streamed_thought_text[0] = None
                _pending_final_content.append(text)
                return text

            def _emit_pending_final_content_if_needed() -> None:
                if not _pending_final_content:
                    return
                text = _pending_final_content[0]
                if _emitted_final_content[0] == text:
                    _pending_final_content.clear()
                    return
                loop.call_soon_threadsafe(
                    queue.put_nowait,
                    {
                        "type": "content",
                        "content": text,
                    },
                )
                _emitted_final_content[0] = text
                _pending_final_content.clear()

            def _flush_pending_streamed_thought() -> None:
                thought_text = _pending_streamed_thought[0]
                if not thought_text:
                    return
                loop.call_soon_threadsafe(
                    queue.put_nowait,
                    {
                        "type": "agent_step",
                        "step_type": "thought",
                        "content": thought_text,
                        "partial": True,
                    },
                )
                _last_streamed_thought_text[0] = thought_text.strip()
                _thought_already_sent[0] = True
                _pending_streamed_thought[0] = None

            def _flush_step(thought_content: str | None):
                if use_chat_bubble_timeline and thought_content is not None:
                    if _chat_bubble_already_ends_with(thought_content):
                        thought_content = None
                    if not thought_content:
                        thought_content = None
                if use_chat_bubble_timeline and thought_content:
                    _emit_chat_bubble_delta(thought_content, partial=False)
                    _thought_already_sent[0] = False
                    for tc_event in _buf_tool_calls:
                        loop.call_soon_threadsafe(queue.put_nowait, tc_event)
                    for obs_event in _buf_observations:
                        loop.call_soon_threadsafe(queue.put_nowait, obs_event)
                    _buf_tool_calls.clear()
                    _buf_observations.clear()
                    return
                if thought_content and not _thought_already_sent[0]:
                    loop.call_soon_threadsafe(
                        queue.put_nowait,
                        {
                            "type": "agent_step",
                            "step_type": "thought",
                            "content": thought_content,
                        },
                    )
                _thought_already_sent[0] = False
                for tc_event in _buf_tool_calls:
                    loop.call_soon_threadsafe(queue.put_nowait, tc_event)
                for obs_event in _buf_observations:
                    loop.call_soon_threadsafe(queue.put_nowait, obs_event)
                _buf_tool_calls.clear()
                _buf_observations.clear()

            baseline_step_count = len(agent.memory.steps)
            baseline_has_run = session.has_run
            baseline_state = None
            agent_state = getattr(agent, "state", None)
            if isinstance(agent_state, dict):
                baseline_state = deepcopy(agent_state)
            agent_stream = None

            try:
                current_session_context.set(session_id, run_scope_id)
                self._bind_tool_runtime_context(
                    agent, session_id, run_scope_id, session.capability
                )
                abort_manager.get_event(session_id)
                run_abort_manager.get_event(run_scope_id)

                loop.call_soon_threadsafe(
                    queue.put_nowait,
                    {"type": "session_start", "session_id": session.session_id},
                )

                _should_reset = not session.has_run
                session.has_run = True
                session.has_shared_history = True
                logger.info(
                    f"Agent run: session={session_id}, reset={_should_reset}, "
                    f"has_images={pil_images is not None}"
                )
                # Backend SSE is already the streaming surface. Do not create a
                # Rich Live renderer in the server terminal: logging emitted
                # while Live is active causes Rich to re-render/freeze snapshots,
                # duplicating model text in backend logs. A dedicated CLI runner
                # may still set agent._cli_live itself; _step_stream will reuse
                # that parent Live, but this web/backend path intentionally does
                # not own one.
                agent._cli_live = None
                agent_stream = agent.run(
                    raw_message, stream=True, images=pil_images, reset=_should_reset
                )
                aborting = False
                for step_output in agent_stream:
                        if isinstance(step_output, MemoryActionStep) and getattr(
                            step_output, "_interrupted_by_stop", False
                        ):
                            stream_aborted = True
                        if (session.check_aborted() or stream_aborted) and not run_completed:
                            if not aborting:
                                aborting = True
                                logger.info(
                                    f"Session {session_id} 在 Agent 循环中检测到中止信号，开始清理当前执行"
                                )
                                try:
                                    agent.interrupt_switch = True
                                except Exception:
                                    pass
                            continue

                        if isinstance(step_output, ChatMessageStreamDelta):
                            if step_output.content:
                                if use_chat_bubble_timeline:
                                    _emit_chat_bubble_delta(
                                        step_output.content,
                                        partial=True,
                                        reasoning=bool(getattr(step_output, "reasoning", False)),
                                    )
                                    continue
                                _flush_pending_streamed_thought()
                                _pending_streamed_thought[0] = step_output.content

                        elif isinstance(step_output, RawToolCallDebug):
                            _flush_pending_streamed_thought()
                            loop.call_soon_threadsafe(
                                queue.put_nowait,
                                {
                                    "type": "agent_step",
                                    "step_type": "thought",
                                    "raw_tool_call": step_output.raw_tool_call,
                                    "raw_tool_call_source": step_output.source,
                                    "partial": False,
                                },
                            )

                        elif isinstance(step_output, dict) and step_output.get(
                            "_orchestration_event"
                        ):
                            _flush_pending_streamed_thought()
                            sse_event = {
                                k: v
                                for k, v in step_output.items()
                                if k != "_orchestration_event"
                            }
                            loop.call_soon_threadsafe(queue.put_nowait, sse_event)

                        elif isinstance(step_output, MemoryToolCall):
                            _flush_pending_streamed_thought()
                            loop.call_soon_threadsafe(
                                queue.put_nowait,
                                {
                                    "type": "agent_step",
                                    "step_type": "tool_call",
                                    "name": step_output.name,
                                    "input": self._safe_serialize(step_output.arguments),
                                    "display_slot": "after_body",
                                },
                            )

                        elif isinstance(step_output, SmolToolOutput):
                            _flush_pending_streamed_thought()
                            if getattr(step_output, "is_final_answer", False):
                                continue
                            obs = step_output.observation or ""
                            loop.call_soon_threadsafe(
                                queue.put_nowait,
                                {
                                    "type": "agent_step",
                                    "step_type": "observation",
                                    "content": obs,
                                    "display_slot": "after_body",
                                },
                            )

                        elif isinstance(step_output, AsyncToolResultStep):
                            _flush_pending_streamed_thought()
                            loop.call_soon_threadsafe(
                                queue.put_nowait,
                                {
                                    "type": "agent_step",
                                    "step_type": "observation",
                                    "name": step_output.tool_name,
                                    "content": step_output.content,
                                    "display_slot": "after_body",
                                },
                            )

                        elif isinstance(step_output, AgentMessageStep):
                            _flush_pending_streamed_thought()
                            continue

                        elif isinstance(step_output, SecondaryHandoffRequest):
                            _flush_pending_streamed_thought()
                            pending_secondary_handoff = step_output

                        elif isinstance(step_output, ActionOutput):
                            if step_output.is_final_answer:
                                if isinstance(step_output.output, SecondaryHandoffRequest):
                                    _flush_pending_streamed_thought()
                                    loop.call_soon_threadsafe(
                                        queue.put_nowait,
                                        {
                                            "type": "secondary_handoff",
                                            "target_agent": step_output.output.target_agent,
                                            "task": step_output.output.task,
                                            "additional_args": self._safe_serialize(
                                                step_output.output.additional_args
                                            )
                                            if step_output.output.additional_args
                                            else None,
                                        },
                                    )
                                    continue
                                output_str = (
                                    str(step_output.output)
                                    if step_output.output is not None
                                    else ""
                                )
                                if _pending_streamed_thought[0] and _pending_streamed_thought[0].strip() != output_str.strip():
                                    _flush_pending_streamed_thought()
                                elif _pending_streamed_thought[0] and _pending_streamed_thought[0].strip() == output_str.strip():
                                    _pending_streamed_thought[0] = None
                                _append_pending_final_content(output_str)

                        elif isinstance(step_output, MemoryActionStep):
                            _flush_pending_streamed_thought()
                            thought = None
                            if step_output.model_output and isinstance(
                                step_output.model_output, str
                            ):
                                thought = step_output.model_output
                            elif (
                                not use_chat_bubble_timeline
                                and not _thought_already_sent[0]
                                and isinstance(
                                    getattr(step_output, "canonical_reasoning_content", None),
                                    str,
                                )
                                and step_output.canonical_reasoning_content
                            ):
                                thought = step_output.canonical_reasoning_content
                            if getattr(step_output, "is_final_answer", False) and thought:
                                final_answer_text = _normalize_final_answer_candidate(
                                    step_output.action_output
                                ) or _normalize_final_answer_candidate(
                                    step_output.model_output
                                )
                                if final_answer_text and thought.strip() == final_answer_text:
                                    _append_pending_final_content(final_answer_text)
                                    thought = None
                            if use_chat_bubble_timeline and _chat_bubble_already_ends_with(thought):
                                thought = None
                            _flush_step(thought)

                            if step_output.error:
                                error_text = str(step_output.error).strip()
                                logger.warning(
                                    "Agent action error: session=%s profile=%s error=%s",
                                    session_id,
                                    session.current_agent_name,
                                    error_text,
                                )
                                loop.call_soon_threadsafe(
                                    queue.put_nowait,
                                    {
                                        "type": "agent_step",
                                        "step_type": "observation",
                                        "content": f"Error:\n{error_text}",
                                        "display_slot": "after_body",
                                    },
                                )

                            if (
                                getattr(step_output, "is_final_answer", False)
                                and step_output.error is None
                                and not isinstance(
                                    step_output.action_output, SecondaryHandoffRequest
                                )
                                and not use_chat_bubble_timeline
                            ):
                                run_completed = True
                                worker_completed.set()

                            if _pending_final_content and not use_chat_bubble_timeline:
                                _emit_pending_final_content_if_needed()

                        elif isinstance(step_output, FinalAnswerStep):
                            if isinstance(step_output.output, SecondaryHandoffRequest):
                                continue
                            if getattr(step_output, "_paused_without_tool_call", False):
                                _flush_pending_streamed_thought()
                                continue
                            run_completed = True
                            worker_completed.set()
                            _flush_pending_streamed_thought()
                            output_str = (
                                str(step_output.output)
                                if step_output.output is not None
                                else ""
                            )
                            _append_pending_final_content(output_str)
            except Exception as e:
                if session.check_aborted() or stream_aborted:
                    logger.info(
                        f"Session {session_id} 中止后清理退出: {redact_data_urls(e)}"
                    )
                else:
                    safe_error = redact_data_urls(e)
                    logger.error(f"Agent 执行异常: {safe_error}")
                    loop.call_soon_threadsafe(
                        queue.put_nowait, {"type": "error", "error": safe_error}
                    )
            finally:
                is_aborted = (not run_completed) and bool(
                    session.check_aborted() or stream_aborted
                )
                try:
                    try:
                        _flush_pending_streamed_thought()
                        if _buf_tool_calls:
                            for tc_event in _buf_tool_calls:
                                loop.call_soon_threadsafe(queue.put_nowait, tc_event)
                            _buf_tool_calls.clear()
                        if _buf_observations:
                            for obs_event in _buf_observations:
                                loop.call_soon_threadsafe(queue.put_nowait, obs_event)
                            _buf_observations.clear()
                        if not is_aborted:
                            if use_chat_bubble_timeline and _pending_final_content:
                                final_text = _pending_final_content[0]
                                if not _chat_bubble_already_ends_with(final_text):
                                    _emit_chat_bubble_delta_raw(final_text, partial=False)
                                _pending_final_content.clear()
                            if _pending_final_content and not use_chat_bubble_timeline:
                                _emit_pending_final_content_if_needed()
                            if use_chat_bubble_timeline and pending_secondary_handoff is not None:
                                loop.call_soon_threadsafe(
                                    queue.put_nowait,
                                    {
                                        "type": "secondary_handoff",
                                        "target_agent": pending_secondary_handoff.target_agent,
                                        "task": pending_secondary_handoff.task,
                                        "additional_args": self._safe_serialize(
                                            pending_secondary_handoff.additional_args
                                        )
                                        if pending_secondary_handoff.additional_args
                                        else None,
                                    },
                                )
                                pending_secondary_handoff = None
                        if use_chat_bubble_timeline and active_chat_message_id is not None:
                            self._queue_timeline_message_event(
                                loop,
                                queue,
                                session,
                                kind="message_completed",
                                source="coordinator_2",
                                message_id=active_chat_message_id,
                                display="chat_bubble",
                            )
                    except Exception as flush_exc:
                        logger.warning(
                            "Session %s 结束阶段 flush 事件失败: %s",
                            session_id,
                            redact_data_urls(flush_exc),
                        )
                    finally:
                        if agent_stream is not None and hasattr(agent_stream, "close"):
                            try:
                                agent_stream.close()
                            except Exception as close_exc:
                                logger.warning(
                                    "Session %s 关闭 agent_stream 失败: %s",
                                    session_id,
                                    redact_data_urls(close_exc),
                                )
                        if is_aborted:
                            session.rollback_run_state(
                                baseline_step_count=baseline_step_count,
                                baseline_has_run=baseline_has_run,
                                baseline_state=baseline_state,
                            )
                            try:
                                loop.call_soon_threadsafe(
                                    queue.put_nowait,
                                    {"type": "aborted", "session_id": session.session_id},
                                )
                            except RuntimeError:
                                pass
                finally:
                    if run_completed and session.check_aborted():
                        session.clear_abort()
                    current_session_context.clear()
                    abort_manager.cleanup(session_id)
                    session.finish_run(run_scope_id)
                    _task_context_block.reset(block_token)
                    _local_memory_turn.reset(memory_token)
                    _normal_turn_enable_thinking.reset(reasoning_token)
                    try:
                        loop.call_soon_threadsafe(queue.put_nowait, None)
                    except RuntimeError:
                        pass

        # Preserve request-scoped context variables in the worker thread.
        _run_agent_ctx = contextvars.copy_context()
        thread = threading.Thread(
            target=_run_agent_ctx.run,
            args=(_run_agent,),
            daemon=True,
        )
        thread.start()
        # The worker thread owns session.finish_run(run_scope_id). The SSE
        # generator can be closed while a tool is still unwinding after stop;
        # finishing here would let a new run overlap stale native fetch work.
        try:
            while True:
                if session.check_aborted() and not worker_completed.is_set():
                    accepted_event = memory_turn.take_event() if memory_turn else None
                    if accepted_event is not None:
                        yield f"data: {json.dumps(accepted_event, ensure_ascii=False)}\n\n"
                    logger.info(f"Session {session_id} 检测到中止信号")
                    yield f"data: {json.dumps({'type': 'aborted', 'session_id': session.session_id})}\n\n"
                    yield f"data: {json.dumps({'type': 'done', 'session_id': session.session_id})}\n\n"
                    break

                if session.check_answer_now():
                    logger.info(f"Session {session_id} 检测到 answer_now 信号")
                    try:
                        agent.interrupt_switch = True
                    except Exception:
                        pass
                    active_mailbox = getattr(session, "_active_mailbox", None)
                    if active_mailbox is not None:
                        active_mailbox.close_for_stop()
                    active_child_ep = getattr(
                        session, "_active_child_mailbox_endpoint", None
                    )
                    if active_child_ep is not None:
                        active_child_ep.inbox.wake()
                    async_mgr = getattr(agent, "_active_async_tool_manager", None)
                    if async_mgr is not None:
                        async_mgr.inbox.wake()
                    accumulated = ""
                    if hasattr(agent, "memory") and agent.memory:
                        for step in agent.memory.steps:
                            if hasattr(step, "model_output") and step.model_output:
                                accumulated += str(step.model_output)

                    if not use_chat_bubble_timeline:
                        yield f"data: {json.dumps({'type': 'content', 'content': accumulated, 'answer_now': True})}\n\n"
                    session.reset_answer_now()
                    yield f"data: {json.dumps({'type': 'done', 'session_id': session.session_id})}\n\n"
                    break

                try:
                    event = await asyncio.wait_for(queue.get(), timeout=0.1)
                except asyncio.TimeoutError:
                    if not thread.is_alive():
                        # The worker enqueues its final events with
                        # call_soon_threadsafe.  It may exit just before those
                        # callbacks run; give the loop one turn instead of
                        # dropping already-produced content or handoff events.
                        await asyncio.sleep(0)
                    continue
                accepted_event = memory_turn.take_event() if memory_turn else None
                if accepted_event is not None:
                    yield f"data: {json.dumps(accepted_event, ensure_ascii=False)}\n\n"
                if event is None:
                    yield f"data: {json.dumps({'type': 'done', 'session_id': session.session_id})}\n\n"
                    break
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        finally:
            if timeline_sink in session.timeline_event_sinks:
                session.timeline_event_sinks.remove(timeline_sink)

    async def generate_answer_now_reply(
        self,
        session_id: str,
        *,
        captured_scope_ids: Collection[str] = (),
        single_flight_acquired: bool = False,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict:
        session = self.sessions.get(session_id)
        if not session:
            return {"status": "not_found", "session_id": session_id}
        answer_parts: list[str] = []
        async for event in self.run_answer_now_stream(
            session_id,
            captured_scope_ids=captured_scope_ids,
            single_flight_acquired=single_flight_acquired,
            cancelled=cancelled,
        ):
            payload = json.loads(event[6:])
            if payload.get("type") == "content":
                answer_parts.append(payload.get("content", ""))
            elif payload.get("type") == "error":
                return {"status": "error", "session_id": session_id, "error": payload["error"]}
        if cancelled is not None and cancelled() and not answer_parts:
            return {"status": "cancelled", "session_id": session_id}
        return {"status": "ok", "session_id": session_id, "answer": "".join(answer_parts)}

    async def run_answer_now_stream(
        self,
        session_id: str,
        *,
        captured_scope_ids: Collection[str] = (),
        single_flight_acquired: bool = False,
        cancelled: Callable[[], bool] | None = None,
    ) -> AsyncGenerator[str, None]:
        session = self.sessions.get(session_id)
        if not session:
            yield f"data: {json.dumps({'type': 'error', 'error': 'session_not_found'})}\n\n"
            yield f"data: {json.dumps({'type': 'done', 'session_id': session_id})}\n\n"
            return

        owns_single_flight = not single_flight_acquired
        if owns_single_flight:
            if not session.try_begin_answer_now():
                yield f"data: {json.dumps({'type': 'error', 'error': 'answer_now_in_progress'})}\n\n"
                yield f"data: {json.dumps({'type': 'done', 'session_id': session_id})}\n\n"
                return
        session.begin_answer_now()
        owned_stream = self._run_answer_now_stream_owned(
            session,
            captured_scope_ids=captured_scope_ids,
            cancelled=cancelled,
        )
        try:
            async for event in owned_stream:
                yield event
        except Exception as exc:
            safe_error = redact_data_urls(exc)
            logger.error(f"Answer-now 流式设置异常: {safe_error}")
            yield f"data: {json.dumps({'type': 'error', 'error': safe_error}, ensure_ascii=False)}\n\n"
            yield f"data: {json.dumps({'type': 'done', 'session_id': session_id})}\n\n"
        finally:
            await owned_stream.aclose()
            if owns_single_flight:
                session.finish_answer_now()

    async def _run_answer_now_stream_owned(
        self,
        session: AgentSession,
        *,
        captured_scope_ids: Collection[str],
        cancelled: Callable[[], bool] | None,
    ) -> AsyncGenerator[str, None]:
        captured = frozenset(captured_scope_ids)
        while captured.intersection(session.capture_active_run_scopes()):
            if cancelled is not None and cancelled():
                return
            await asyncio.sleep(0.05)
        waited = cancelled is None or not cancelled()
        if not waited:
            return

        runtime_agent = self._get_runtime_agent(session)
        stable_tool_schema = getattr(runtime_agent, "tools_and_managed_agents", None)
        if isinstance(stable_tool_schema, (list, tuple)):
            tools = list(stable_tool_schema)
        else:
            tools = list(getattr(runtime_agent, "tools", {}).values())
            managed_agents = getattr(runtime_agent, "managed_agents", {})
            if isinstance(managed_agents, dict):
                tools.extend(managed_agents.values())
            elif managed_agents:
                tools.extend(managed_agents)
        answer_now_prompt = self._build_answer_now_prompt(session)
        run_scope_id = session.begin_run()
        request_id = None
        stream_thread: threading.Thread | None = None
        worker_owns_cleanup = False
        worker_stop = threading.Event()
        try:
            yield f"data: {json.dumps({'type': 'session_start', 'session_id': session.session_id})}\n\n"
            memory_messages = list(runtime_agent.write_memory_to_messages())
            memory_messages.append(ChatMessage(
                role=MessageRole.USER,
                content=[{"type": "text", "text": answer_now_prompt}],
            ))
            current_session_context.set(session.session_id, run_scope_id)
            self._bind_tool_runtime_context(
                runtime_agent,
                session.session_id,
                run_scope_id,
                session.capability,
            )

            from backend.llm_service import (
                abort_request,
                abort_request_by_id,
                create_request_id,
            )

            request_id = create_request_id()
            session_request_manager.set(session.session_id, request_id)

            loop = asyncio.get_running_loop()
            queue: asyncio.Queue[object | None] = asyncio.Queue()

            def _enqueue_answer_now_item(item: object | None) -> None:
                try:
                    loop.call_soon_threadsafe(queue.put_nowait, item)
                except RuntimeError:
                    pass

            def _finish_answer_now_worker() -> None:
                if request_id:
                    session_request_manager.clear(session.session_id, request_id)
                    if hasattr(runtime_agent.model, "clear_stream_state"):
                        runtime_agent.model.clear_stream_state(request_id)
                    if hasattr(runtime_agent.model, "llm_service") and hasattr(
                        runtime_agent.model.llm_service, "discard_stream_usage"
                    ):
                        runtime_agent.model.llm_service.discard_stream_usage(request_id)
                current_session_context.clear()
                session.finish_run(run_scope_id)

            def _commit_answer_now_output(full_text: str) -> None:
                next_step_number = 1
                existing_steps = getattr(runtime_agent.memory, "steps", [])
                action_steps = [s for s in existing_steps if isinstance(s, ActionStep)]
                if action_steps:
                    next_step_number = max((s.step_number or 0) for s in action_steps) + 1
                runtime_agent.memory.steps.append(
                    ActionStep(
                        step_number=next_step_number,
                        timing=Timing(start_time=0.0, end_time=0.0),
                        model_output=full_text,
                        tool_calls=None,
                        observations=None,
                        action_output=full_text,
                        is_final_answer=True,
                    )
                )

            def _stream_worker():
                nonlocal request_id
                worker_full_text_parts: list[str] = []
                try:
                    attempt_messages = memory_messages
                    for attempt in range(2):
                        attempt_text_parts: list[str] = []
                        tool_parse_text_parts: list[str] = []
                        buffered_events: list[object] = []
                        provider_tool_calls: list[object] = []
                        # Correctness takes priority over first-token latency here. SSE has
                        # no retraction, so an Answer Now attempt is not observable until its
                        # complete raw visible text and structured metadata pass validation.
                        for event in runtime_agent.model.generate_stream(
                            attempt_messages,
                            stop_sequences=None,
                            tools_to_call_from=tools,
                            request_id=request_id,
                        ):
                            event_tool_calls = getattr(event, "tool_calls", None)
                            if event_tool_calls:
                                provider_tool_calls.extend(event_tool_calls)
                            content = getattr(event, "content", None)
                            if not content:
                                continue
                            attempt_text_parts.append(str(content))
                            if not getattr(event, "reasoning", False):
                                tool_parse_text_parts.append(str(content))
                            buffered_events.append(event)

                        was_stream_aborted = getattr(
                            runtime_agent.model, "was_stream_aborted", None
                        )
                        if callable(was_stream_aborted) and was_stream_aborted(request_id) is True:
                            raise RuntimeError("Answer Now model stream was aborted")

                        full_attempt_text = "".join(attempt_text_parts)
                        stream_state = None
                        get_stream_state = getattr(
                            runtime_agent.model, "get_stream_state", None
                        )
                        if callable(get_stream_state):
                            stream_state = get_stream_state(request_id)
                        raw_visible_content = (
                            str(stream_state.get("content", "") or "")
                            if isinstance(stream_state, dict)
                            else "".join(tool_parse_text_parts)
                        )
                        tool_call_violation = bool(provider_tool_calls)
                        try:
                            resolution = runtime_agent.model._resolve_assistant_control(
                                raw_visible_content,
                                provider_tool_calls or None,
                                tools,
                            )
                        except TextToolProtocolError:
                            tool_call_violation = True
                        else:
                            if (
                                resolution.source != "natural"
                                or resolution.tool_calls
                                or resolution.switch_agent is not None
                            ):
                                tool_call_violation = True

                        if not tool_call_violation:
                            if not full_attempt_text.strip():
                                raise RuntimeError("Answer Now model returned empty output")
                            for event in buffered_events:
                                content = getattr(event, "content", None)
                                if content:
                                    worker_full_text_parts.append(str(content))
                                _enqueue_answer_now_item(event)
                            break
                        if attempt == 1:
                            raise RuntimeError("Answer Now model emitted tool calls twice")
                        session_request_manager.clear(session.session_id, request_id)
                        if hasattr(runtime_agent.model, "clear_stream_state"):
                            runtime_agent.model.clear_stream_state(request_id)
                        if hasattr(runtime_agent.model, "llm_service") and hasattr(
                            runtime_agent.model.llm_service, "discard_stream_usage"
                        ):
                            runtime_agent.model.llm_service.discard_stream_usage(request_id)
                        request_id = create_request_id()
                        session_request_manager.set(session.session_id, request_id)
                        # Append rather than rewrite: the frozen memory and first Answer Now
                        # tail remain byte-for-byte stable for prefix-cache reuse.
                        attempt_messages = [*attempt_messages, ChatMessage(
                            role=MessageRole.USER,
                            content=[{"type": "text", "text": (
                                "Correction: your previous response violated the Answer Now contract. "
                                "Do not call or execute any tool in this Answer Now response. "
                                "Use no tools for this response only. This restriction does not apply to later user turns. "
                                "Return only the final answer."
                            )}],
                        )]
                except Exception as e:
                    _enqueue_answer_now_item(e)
                else:
                    full_text = "".join(worker_full_text_parts)
                    if not worker_stop.is_set() and full_text.strip():
                        _commit_answer_now_output(full_text)
                finally:
                    _finish_answer_now_worker()
                    _enqueue_answer_now_item(None)

            # copy_context() so any ContextVar set on the calling async task
            # is visible inside the worker thread (see _run_basic_stream for
            # the canonical explanation).
            _answer_now_ctx = contextvars.copy_context()
            stream_thread = threading.Thread(
                target=_answer_now_ctx.run,
                args=(_stream_worker,),
                name="answer-now-stream-worker",
                daemon=True,
            )
            stream_thread.start()
            worker_owns_cleanup = True

            cancellation_aborted = False
            while True:
                if cancelled is not None and cancelled() and not cancellation_aborted:
                    cancellation_aborted = True
                    worker_stop.set()
                    from backend.config import get_config

                    config = get_config()
                    abort_request_by_id(
                        request_id,
                        f"http://{config.sglang.host}:{config.sglang.port}",
                        fallback_to_abort_all=False,
                    )
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=0.05)
                except asyncio.TimeoutError:
                    continue
                if item is None:
                    break
                if isinstance(item, Exception):
                    raise item

                if cancellation_aborted:
                    continue

                content = getattr(item, "content", None)
                if not content:
                    continue
                yield f"data: {json.dumps({'type': 'content', 'content': content}, ensure_ascii=False)}\n\n"

            yield f"data: {json.dumps({'type': 'done', 'session_id': session.session_id})}\n\n"
        except Exception as e:
            safe_error = redact_data_urls(e)
            logger.error(f"Answer-now 流式执行异常: {safe_error}")
            yield f"data: {json.dumps({'type': 'error', 'error': safe_error}, ensure_ascii=False)}\n\n"
            yield f"data: {json.dumps({'type': 'done', 'session_id': session.session_id})}\n\n"
        finally:
            current_session_context.clear()
            if worker_owns_cleanup:
                if stream_thread is not None and stream_thread.is_alive() and request_id:
                    worker_stop.set()
                    abort_request(request_id)
            else:
                if request_id:
                    session_request_manager.clear(session.session_id, request_id)
                    if hasattr(runtime_agent.model, "clear_stream_state"):
                        runtime_agent.model.clear_stream_state(request_id)
                    if hasattr(runtime_agent.model, "llm_service") and hasattr(
                        runtime_agent.model.llm_service, "discard_stream_usage"
                    ):
                        runtime_agent.model.llm_service.discard_stream_usage(request_id)
                session.finish_run(run_scope_id)

    def prepare_session_for_new_turn(self, session_id: str) -> AgentSession | None:
        session = self.sessions.get(session_id)
        if not session:
            return None

        runtime_agent = self._get_runtime_agent(session)
        entry_profile_name = self.config.agent.entry_agent_name
        shared_steps = []
        if hasattr(runtime_agent, "memory") and hasattr(runtime_agent.memory, "steps"):
            shared_steps = list(runtime_agent.memory.steps)

        shared_state = None
        if hasattr(runtime_agent, "state"):
            shared_state = self._strip_transient_state_fields(runtime_agent.state)

        entry_agent = self._build_profile_agent(
            entry_profile_name,
            session=session,
        )
        if hasattr(entry_agent, "memory") and hasattr(entry_agent.memory, "steps"):
            entry_agent.memory.steps = shared_steps
        if shared_state is not None and hasattr(entry_agent, "state"):
            entry_agent.state = shared_state

        session.agent = entry_agent
        session.active_agent = entry_agent
        session.current_agent_name = entry_profile_name
        session.turn_switch_count = 0
        session.has_shared_history = session.has_shared_history or bool(shared_steps)
        session.answer_now = False
        session.answering_now = False
        session.clear_abort()
        abort_manager.clear(session_id)
        session_request_manager.cleanup(session_id)
        return session

    def _should_prepare_new_turn(self, session: AgentSession) -> bool:
        """Only reset reusable session state when no run is still in flight."""
        if session.run_in_progress:
            return False
        if self.get_current_request_id(session.session_id):
            return False
        if session.answering_now:
            return False
        return True

    @staticmethod
    def _bind_tool_runtime_context(
        agent: MultiStepAgent,
        session_id: str,
        abort_scope_id: str | None,
        capability: OperationCapability | None,
    ) -> None:
        if capability is not None:
            require_capability(capability, "session", session_id)
        bound_session = getattr(agent, "_agent_session", None)
        gateways = [tool for tool in agent.tools.values() if isinstance(tool, MCPGatewayTool)]
        if gateways:
            if (bound_session is None or bound_session.session_id != session_id
                    or bound_session.capability is not capability):
                raise ValueError("MCP runtime binding requires the exact Agent session and capability")
            snapshot = bound_session.tool_configuration_snapshot
            # Initial profile construction precedes AgentSession creation.
            # Permit that one transition from an unbound gateway, but never
            # replace a gateway's already pinned context or authority.
            for gateway in gateways:
                if gateway._session is None:
                    if gateway._snapshot is not None or gateway._capability is not None:
                        raise ValueError("MCP gateway has inconsistent unbound authority")
                elif (gateway._session is not bound_session
                        or gateway._snapshot is not snapshot
                        or gateway._capability is not capability):
                    raise ValueError("MCP gateway cannot be rebound to another context or authority")
            for gateway in gateways:
                if gateway._session is None:
                    gateway._session = bound_session
                    gateway._snapshot = snapshot
                    gateway._capability = capability
                    if snapshot is not None:
                        gateway._disclosure = snapshot.mcp_disclosure
        agent._operation_capability = capability
        for _tool_obj in agent.tools.values():
            _tool_obj._injected_session_id = session_id
            _tool_obj._injected_abort_scope_id = abort_scope_id
            _tool_obj._injected_capability = capability
            _tool_obj._injected_agent_session = bound_session

    @staticmethod
    def _canonical_task_image_count(session: AgentSession) -> int:
        """Count only canonical images in this top-level Agent context."""

        memory = getattr(getattr(session, "agent", None), "memory", None)
        steps = getattr(memory, "steps", None)
        if steps is None:
            raise VisionRequestValidationError(
                "cannot inspect canonical image shape"
            )
        count = 0
        try:
            for step in steps:
                task_images = getattr(step, "task_images", None)
                if task_images is None:
                    continue
                if not isinstance(task_images, (list, tuple)):
                    raise VisionRequestValidationError(
                        "cannot inspect canonical image shape"
                    )
                count += len(task_images)
        except VisionRequestValidationError:
            raise
        except Exception:
            raise VisionRequestValidationError(
                "cannot inspect canonical image shape"
            ) from None
        return count

    def stage_agent_request_admission(
        self,
        session_id: str | None,
        mode: str | None,
        vision_automation_metadata: VisionAutomationTransportMetadata | None,
        inbound_image_count: int | None = None,
        tool_configuration: AgentToolConfigurationRequest | None = None,
    ) -> AgentRequestAdmissionStage:
        """Freeze the post-omission shape without mutating canonical history."""

        if getattr(self, "_mcp_admissions_sealed", False):
            raise SessionBusyError(session_id or "shutdown")
        normalize_agent_mode(mode or self.config.agent.agent_mode)
        if session_id is not None:
            PathPolicy.validate_session_id(session_id)
        resolved_session_id = session_id or str(uuid.uuid4())
        with self._agent_admission_lock:
            pending_stage = self._pending_agent_admissions.get(resolved_session_id)
            if pending_stage is not None:
                if tool_configuration is not None:
                    try:
                        self.tool_catalog.assert_compatible(
                            pending_stage.tool_configuration_snapshot,
                            tool_configuration,
                        )
                    except AgentToolConfigurationError:
                        raise
                raise SessionBusyError(resolved_session_id)
            if self._is_session_disposal_active(resolved_session_id):
                raise SessionBusyError(resolved_session_id)
            session = self.sessions.get(resolved_session_id)
            if session is not None and session.is_child_context:
                raise SessionBusyError(resolved_session_id)
            if session is None and not PathPolicy.is_canonical_session_id(resolved_session_id):
                raise SessionAdmissionError()
            if session is not None and not self._should_prepare_new_turn(session):
                raise SessionBusyError(resolved_session_id)
            if session is not None:
                snapshot = session.tool_configuration_snapshot
                if snapshot is None:
                    session.behavior_records.setdefault(
                        "tool_configuration_audit", []
                    ).append(
                        {
                            "event": "session_snapshot_missing",
                            "operation": "admission",
                            "session_id": session.session_id,
                        }
                    )
                    logger.error(
                        "Existing Agent session has no frozen tool snapshot during admission: %s",
                        session.session_id,
                    )
                    raise AgentToolConfigurationError(
                        "tool_configuration_locked",
                        "Existing Agent session has no frozen tool configuration",
                    )
                self.tool_catalog.assert_compatible(snapshot, tool_configuration)
            else:
                snapshot = self.tool_catalog.resolve_candidate(tool_configuration)
            historical_image_count = (
                self._canonical_task_image_count(session) if session is not None else 0
            )
            enable_sticky_omission = (
                vision_automation_metadata is not None
                and vision_automation_metadata.source_count > 0
                and vision_automation_metadata.retained_tick_count > 0
                and inbound_image_count == (
                    vision_automation_metadata.manual_image_count
                    + vision_automation_metadata.source_count
                    * vision_automation_metadata.retained_tick_count
                )
            )
            sticky_omission = bool(
                session is not None
                and getattr(session, "vision_automation_image_omission_sticky", False)
            )
            history_omission = None
            if session is not None and (
                vision_automation_metadata is not None or sticky_omission
            ):
                history_omission = stage_agent_history_image_omission(
                    session,
                    vision_automation_metadata,
                    enable_sticky_omission=enable_sticky_omission,
                    omit_history=(sticky_omission or enable_sticky_omission),
                )
                historical_image_count -= history_omission.omitted_image_count
            stage = AgentRequestAdmissionStage(
                session_id=resolved_session_id,
                projected_historical_image_count=historical_image_count,
                vision_automation_metadata=vision_automation_metadata,
                tool_configuration_snapshot=snapshot,
                tool_configuration_candidate=tool_configuration,
                _session=session,
                _history_omission=history_omission,
                _enable_sticky_vision_automation_omission=enable_sticky_omission,
                _requires_prepare=session is not None,
            )
            self._pending_agent_admissions[resolved_session_id] = stage
            return stage

    def register_agent_vision_automation_cleanup(
        self,
        session_id: str,
        binding,
        cleanup_token: str,
    ):
        """Register one pending cleanup token without touching prompt memory."""

        with self._agent_admission_lock:
            if (
                session_id in self._pending_agent_admissions
                or self._is_session_disposal_active(session_id)
            ):
                raise SessionBusyError(session_id)
            session = self.sessions.get(session_id)
            if session is None:
                raise KeyError(session_id)
            return register_agent_vision_automation_cleanup(
                session,
                binding,
                cleanup_token,
            )

    def cancel_agent_vision_automation_cleanup(
        self,
        session_id: str,
        binding,
        cleanup_token: str,
    ):
        """Cancel one exact pending cleanup token under admission ownership."""

        with self._agent_admission_lock:
            if (
                session_id in self._pending_agent_admissions
                or self._is_session_disposal_active(session_id)
            ):
                raise SessionBusyError(session_id)
            session = self.sessions.get(session_id)
            if session is None:
                raise KeyError(session_id)
            return cancel_agent_vision_automation_cleanup(
                session,
                binding,
                cleanup_token,
            )

    def rollback_agent_request_stage(
        self, stage: AgentRequestAdmissionStage
    ) -> None:
        """Release exact pre-accept staging and remove a provisional session."""

        session_to_delete = None
        with self._agent_admission_lock:
            if stage._accepted or stage._rolled_back:
                return
            if self._pending_agent_admissions.get(stage.session_id) is stage:
                self._pending_agent_admissions.pop(stage.session_id, None)
            stage._rolled_back = True
            stage._history_omission = None
            if stage._created_session:
                session_to_delete = stage._session
        if session_to_delete is not None:
            self.sessions.delete_if_same(stage.session_id, session_to_delete)

    def capture_agent_request_run_scopes(
        self, stage: AgentRequestAdmissionStage
    ) -> frozenset[str]:
        session = stage._session
        if session is None:
            return frozenset()
        return session.capture_active_run_scopes()

    async def wait_for_agent_request_run_cleanup(
        self,
        stage: AgentRequestAdmissionStage,
        scope_ids: Collection[str],
    ) -> None:
        session = stage._session
        if session is not None and scope_ids:
            await asyncio.to_thread(session.wait_for_run_scopes, scope_ids)

    def _create_session(
        self,
        session_id: str,
        resolved_mode: str,
        tool_snapshot: AgentToolConfigurationSnapshot | None = None,
    ) -> AgentSession:
        tool_snapshot = tool_snapshot or self.default_tool_configuration_snapshot
        capability = build_session_capability(
            self.config,
            session_id=session_id,
            mode=resolved_mode,
        )
        capability = replace(capability, mcp_server_grants=tool_snapshot.mcp_server_grants)
        entry_profile_name = self.config.agent.entry_agent_name
        agent = self._build_profile_agent(
            entry_profile_name,
            session=None,
            tool_snapshot=tool_snapshot,
        )
        session = AgentSession(
            session_id=session_id,
            agent=agent,
            tool_protocol=getattr(self.config.inference, "tool_protocol", "legacy_text"),
            max_agent_switches_per_turn=self.config.agent.max_agent_switches_per_turn,
            mode=resolved_mode,
            tool_configuration_snapshot=tool_snapshot,
            capability=capability,
            current_agent_name=entry_profile_name,
        )
        agent._agent_session = session
        if getattr(agent, "model", None) is self.model:
            agent.model = LocalLLMModel(
                llm_service=self.llm_service,
                model_id=self.config.model.model_name,
                session=session,
            )
        elif isinstance(getattr(agent, "model", None), LocalLLMModel) and agent.model._session is None:
            # Profile construction can create a dedicated model before its
            # AgentSession exists. Bind it now.
            agent.model._session = session
        self._bind_tool_runtime_context(
            agent,
            session_id,
            None,
            capability,
        )
        if abort_manager.is_aborted(session_id):
            session.abort()
        if not self.sessions.put_if_absent(session):
            self._release_session_resources(session, set())
            raise SessionBusyError(session_id)
        logger.info(f"新建 Agent session: {session_id} (mode={resolved_mode})")
        return session

    def _begin_staged_agent_request(
        self,
        stage: AgentRequestAdmissionStage,
        mode: str | None,
        on_run_registered: Callable[
            [AgentRequestAdmissionStage, frozenset[str]], None
        ] | None,
    ) -> tuple[AgentSession, str]:
        if on_run_registered is None:
            raise RuntimeError("staged Agent admission requires registration callback")
        resolved_mode = normalize_agent_mode(mode or self.config.agent.agent_mode)
        try:
            with self._agent_admission_lock:
                if (
                    stage._rolled_back
                    or stage._accepted
                    or self._pending_agent_admissions.get(stage.session_id) is not stage
                ):
                    raise RuntimeError("invalid Agent admission stage")
                session = stage._session
                if session is None:
                    session = self._create_session(
                        stage.session_id, resolved_mode, stage.tool_configuration_snapshot
                    )
                    stage._session = session
                    stage._created_session = True
                elif self.sessions.get(stage.session_id) is not session:
                    raise RuntimeError("Agent admission session changed")
                if session.run_in_progress or session.answering_now:
                    raise SessionBusyError(stage.session_id)
                run_scope_id = session.begin_run()
        except Exception:
            # _create_session builds the profile agent (and therefore renders
            # its prompt) while admission ownership is held.  A render error
            # must release the pending stage and provisional session exactly
            # like a later pre-accept failure; otherwise the session is stuck
            # busy after a 500 response.
            self.rollback_agent_request_stage(stage)
            raise

        try:
            history_omission = stage._history_omission
            if (
                history_omission is None
                and (
                    stage.vision_automation_metadata is not None
                    or stage._enable_sticky_vision_automation_omission
                    or session.vision_automation_image_omission_sticky
                )
            ):
                history_omission = stage_agent_history_image_omission(
                    session,
                    stage.vision_automation_metadata,
                    enable_sticky_omission=(
                        stage._enable_sticky_vision_automation_omission
                    ),
                    omit_history=(
                        session.vision_automation_image_omission_sticky
                        or stage._enable_sticky_vision_automation_omission
                    ),
                )
                stage._history_omission = history_omission
            if history_omission is not None:
                commit_agent_history_image_omission(
                    session,
                    history_omission,
                    release_resources=False,
                )
                if (
                    stage.vision_automation_metadata is not None
                    and stage.vision_automation_metadata.binding.cleanup_token is not None
                ):
                    stage._cleanup_token_consumed = bool(
                        history_omission.next_cleanup_token is not None
                        and history_omission.next_cleanup_token.consumed
                    )
            stage._committed = True
            on_run_registered(stage, session.capture_active_run_scopes())
            stage._accepted = True
            if history_omission is not None:
                finalize_agent_history_image_omission(history_omission)
                stage._history_omission = None
            with self._agent_admission_lock:
                if self._pending_agent_admissions.get(stage.session_id) is stage:
                    self._pending_agent_admissions.pop(stage.session_id, None)
            if stage._requires_prepare:
                prepared = self.prepare_session_for_new_turn(stage.session_id)
                if prepared is None:
                    raise RuntimeError("Agent admission session disappeared")
                session = prepared
                stage._session = session
            return session, run_scope_id
        except Exception:
            if stage._committed and not stage._accepted and stage._history_omission is not None:
                rollback_committed_agent_history_image_omission(
                    session,
                    stage._history_omission,
                )
                stage._committed = False
                stage._cleanup_token_consumed = None
                stage._history_omission = None
            session.finish_run(run_scope_id)
            self.rollback_agent_request_stage(stage)
            raise

    def _get_or_create_session_locked(
        self, session_id: str | None, resolved_mode: str
    ) -> AgentSession:
        """Resolve and prepare a session while admission ownership is held."""
        if getattr(self, "_mcp_admissions_sealed", False):
            raise SessionBusyError(session_id or "shutdown")
        if session_id is not None:
            PathPolicy.validate_session_id(session_id)
        if session_id:
            if (
                session_id in self._pending_agent_admissions
                or self._is_session_disposal_active(session_id)
            ):
                raise SessionBusyError(session_id)

        ttl_minutes = getattr(self.config.agent, "session_ttl_minutes", 0) or 0
        if ttl_minutes > 0:
            self.cleanup_expired_sessions(ttl_minutes)

        if session_id:
            session = self.sessions.get(session_id)
            if session:
                if session.is_child_context:
                    raise SessionBusyError(session_id)
                if self._should_prepare_new_turn(session):
                    if session.aborted:
                        logger.info(f"Session {session_id} 存在残留 abort 标志，清理后继续复用")
                    prepared_session = self.prepare_session_for_new_turn(session_id)
                    if prepared_session is not None:
                        return prepared_session
                else:
                    logger.info(f"Session {session_id} 仍有活动 run，跳过新 turn 预处理")
                    raise SessionBusyError(session_id)
                return session

        if session_id:
            if not PathPolicy.is_canonical_session_id(session_id):
                raise SessionAdmissionError()
            return self._create_session(session_id, resolved_mode)
        while True:
            generated_session_id = str(uuid.uuid4())
            try:
                return self._create_session(generated_session_id, resolved_mode)
            except SessionBusyError:
                continue

    def get_or_create_session(
        self,
        session_id: str | None,
        mode: str | None = None,
        *,
        _admission_lock_held: bool = False,
    ) -> AgentSession:
        """获取已有 session 或创建新的"""
        resolved_mode = normalize_agent_mode(mode or self.config.agent.agent_mode)
        if _admission_lock_held:
            return self._get_or_create_session_locked(session_id, resolved_mode)
        with self._agent_admission_lock:
            return self._get_or_create_session_locked(session_id, resolved_mode)

    def _get_or_create_session_for_run(
        self, session_id: str | None, mode: str | None
    ) -> tuple[AgentSession, str]:
        """Deprecated internal fallback: resolve a session and register its run.

        New production callers must use staged admission so candidate validation,
        immutable tool snapshots, acceptance, and rollback share one lifecycle.
        Agent API and Cycle already do so; retain this path only for legacy
        direct-runner compatibility until those internal callers are migrated.
        """

        resolved_mode = normalize_agent_mode(mode or self.config.agent.agent_mode)
        with self._agent_admission_lock:
            session = self.get_or_create_session(
                session_id,
                resolved_mode,
                _admission_lock_held=True,
            )
            return session, session.begin_run()

    def cleanup_expired_sessions(self, ttl_minutes: int) -> tuple[str, ...]:
        """Expire inactive contexts and cascade exact manager-owned children."""

        session_snapshot = dict(self.sessions.exact_items())
        now = datetime.now()
        ttl_seconds = ttl_minutes * 60
        manager_runs: dict[str, list[ChildAgentRun]] = {}
        manager_mapped_child_ids: dict[str, set[str]] = {}
        with self._child_agent_lock:
            for child_run_id, child_run in self.child_agent_runs.items():
                if child_run_id in self._retained_child_replay_ids:
                    continue
                manager_runs.setdefault(child_run.manager_session_id, []).append(
                    child_run
                )
            for (manager_id, _), child_session_id in (
                self.child_agent_sessions_by_key.items()
            ):
                manager_mapped_child_ids.setdefault(manager_id, set()).add(
                    child_session_id
                )

        manager_owned_children: dict[str, dict[int, AgentSession]] = {}
        for manager_id in set(manager_runs) | set(manager_mapped_child_ids):
            owned: dict[int, AgentSession] = {}
            pinned_child_ids: dict[str, set[int]] = {}
            for child_run in manager_runs.get(manager_id, ()):
                child_session = child_run.child_session_identity
                if child_session is None:
                    candidate = session_snapshot.get(child_run.child_run_id)
                    if candidate is not None and candidate.is_child_context:
                        child_session = candidate
                if child_session is not None:
                    owned[id(child_session)] = child_session
                    pinned_child_ids.setdefault(child_run.child_run_id, set()).add(
                        id(child_session)
                    )
            for child_session_id in manager_mapped_child_ids.get(manager_id, ()):
                child_session = session_snapshot.get(child_session_id)
                if child_session is not None and child_session.is_child_context:
                    pinned_identities = pinned_child_ids.get(child_session_id)
                    if (
                        pinned_identities is not None
                        and id(child_session) not in pinned_identities
                    ):
                        continue
                    owned[id(child_session)] = child_session
            manager_owned_children[manager_id] = owned

        cycle_manager_ids = self.sessions.cycle_pinned_session_ids()
        protected_manager_ids: set[str] = set(cycle_manager_ids)
        # Keep manager-created child contexts pinned with their Cycle owner.
        for manager_id in tuple(protected_manager_ids):
            protected_manager_ids.update(child.session_id for child in manager_owned_children.get(manager_id, {}).values())
        for manager_id, owned in manager_owned_children.items():
            manager = session_snapshot.get(manager_id)
            if manager is None or manager.is_child_context:
                continue
            if (now - manager.last_activity).total_seconds() <= ttl_seconds:
                continue
            child_runs = manager_runs.get(manager_id, ())
            if any(
                child.run_in_progress or child.event_hub.has_active_producer
                for child in owned.values()
            ) or any(
                child_run.status not in CHILD_TERMINAL_STATUSES
                or not child_run.terminal_event.is_set()
                for child_run in child_runs
            ):
                protected_manager_ids.add(manager_id)

        expired_session_ids = set(
            self.sessions.cleanup_expired(
                ttl_minutes,
                protected_session_ids=frozenset(protected_manager_ids),
            )
        )
        active_session_ids = set(self.sessions.session_ids())
        expired_managers = {
            session_id
            for session_id in expired_session_ids
            if session_id in manager_owned_children
            and not session_snapshot[session_id].is_child_context
        }

        seen_images: set[int] = set()
        for session_id in expired_session_ids:
            expired_session = session_snapshot.get(session_id)
            if expired_session is not None:
                self._schedule_mcp_context_close(expired_session)
                self._release_session_resources(
                    expired_session, seen_images, release_hub=False
                )

        cascade_children: dict[int, AgentSession] = {}
        cascade_run_ids: set[str] = set()
        for manager_id in expired_managers:
            cascade_children.update(manager_owned_children.get(manager_id, {}))
            cascade_run_ids.update(
                child_run.child_run_id
                for child_run in manager_runs.get(manager_id, ())
            )
        for child_session in cascade_children.values():
            self._schedule_mcp_context_close(child_session)
            self._release_session_resources(
                child_session, seen_images, release_hub=False
            )
            if child_session.event_hub.released:
                continue
            deleted_exact = self._delete_disposed_session_exact(child_session)
            if deleted_exact:
                session_request_manager.cleanup(child_session.session_id)
                abort_manager.cleanup(child_session.session_id)

        removed_run_ids: list[str] = []
        with self._child_agent_lock:
            for child_run_id, child_run in list(self.child_agent_runs.items()):
                if child_run.manager_session_id in cycle_manager_ids:
                    continue
                backing_expired = child_run.child_run_id in expired_session_ids
                terminal_age_expired = (
                    child_run.completed_at is not None
                    and (now - child_run.completed_at).total_seconds() > ttl_seconds
                )
                retained_orphan_expired = (
                    child_run_id in self._retained_child_replay_ids
                    and terminal_age_expired
                )
                detached_orphan_expired = (
                    child_run_id not in self._retained_child_replay_ids
                    and child_run.child_run_id not in active_session_ids
                    and terminal_age_expired
                )
                manager_cascade = child_run_id in cascade_run_ids
                if not (
                    backing_expired
                    or retained_orphan_expired
                    or detached_orphan_expired
                    or manager_cascade
                ):
                    continue
                removed_run_ids.append(child_run_id)
                self.child_agent_runs.pop(child_run_id, None)
                self._retained_child_replay_ids.discard(child_run_id)
                child_key = (child_run.manager_session_id, child_run.child_name)
                if self.child_agent_sessions_by_key.get(child_key) == child_run.child_run_id:
                    self.child_agent_sessions_by_key.pop(child_key, None)
            for child_key in list(self.child_agent_sessions_by_key):
                if child_key[0] in expired_managers:
                    self.child_agent_sessions_by_key.pop(child_key, None)
        return tuple(sorted(expired_session_ids))

    @staticmethod
    def _close_owned_images(value: Any, seen_images: set[int]) -> None:
        if isinstance(value, PILImage):
            image_id = id(value)
            if image_id in seen_images:
                return
            seen_images.add(image_id)
            for attribute in ("_pre_encoded_b64", "_pre_encoded_mime"):
                if hasattr(value, attribute):
                    try:
                        delattr(value, attribute)
                    except Exception:
                        pass
            try:
                value.close()
            except Exception as exc:
                logger.warning("Failed to close disposed Agent image: %s", exc)
            return
        if isinstance(value, dict):
            for item in value.values():
                AgentRunner._close_owned_images(item, seen_images)
            return
        if isinstance(value, (list, tuple, set)):
            for item in value:
                AgentRunner._close_owned_images(item, seen_images)
            return
        if isinstance(value, ChatMessage):
            AgentRunner._close_owned_images(value.content, seen_images)

    @classmethod
    def _release_session_resources(
        cls,
        session: AgentSession,
        seen_images: set[int],
        *,
        release_hub: bool = True,
    ) -> None:
        session.web_cookies.clear()
        if release_hub:
            session.event_hub.close("session_resources_released")
            session.event_hub.release()
        agents = []
        for agent in (session.agent, session.active_agent):
            if agent is not None and all(agent is not item for item in agents):
                agents.append(agent)

        seen_memories: set[int] = set()
        for agent in agents:
            memory = getattr(agent, "memory", None)
            if memory is not None and id(memory) not in seen_memories:
                seen_memories.add(id(memory))
                steps = list(getattr(memory, "steps", ()) or ())
                for step in steps:
                    for field_name in ("task_images", "observations_images"):
                        images = getattr(step, field_name, None)
                        cls._close_owned_images(images, seen_images)
                        if hasattr(step, field_name):
                            setattr(step, field_name, None)
                memory.steps = []
            state = getattr(agent, "state", None)
            cls._close_owned_images(state, seen_images)
            if hasattr(agent, "state"):
                agent.state = {}

        cls._close_owned_images(session.last_compactable_llm_messages, seen_images)
        cls._close_owned_images(session.last_llm_prompt_snapshot, seen_images)
        cls._close_owned_images(session.compaction_archive, seen_images)
        session.last_compactable_llm_messages = None
        session.last_compactable_llm_tools = None
        session.last_compactable_memory_steps = None
        session.last_compactable_agent_name = None
        session.last_llm_prompt_snapshot = None
        session.compaction_archive = []
        session.vision_automation_binding = None
        session.vision_automation_cleanup_token = None
        session.vision_automation_image_omission_sticky = False
        session.computer_use_history_omission_stage = None
        with session.vision_event_asset_lock:
            session.vision_event_image_assets.clear()
            session.vision_event_turn_assets.clear()
        session.behavior_records = {}
        session.receipt_clock = ReceiptClock()
        session.timeline_events = []
        for loop, queue in list(session.timeline_event_sinks):
            try:
                loop.call_soon_threadsafe(queue.put_nowait, None)
            except RuntimeError:
                pass
        session.timeline_event_sinks = []
        with session._run_lock:
            session._published_agent_message_events.clear()
        session.accumulated_content = ""
        session.accumulated_thought = ""

    def _delete_disposed_session_exact(self, session: AgentSession) -> bool:
        """Delete/release one pinned context without touching a replacement."""

        if self.sessions.delete_if_same(session.session_id, session):
            return True
        session.event_hub.close("session_deleted")
        session.event_hub.release()
        return False

    def _manager_child_snapshot(
        self, manager_session_id: str
    ) -> tuple[list[ChildAgentRun], set[str]]:
        with self._child_agent_lock:
            child_runs = [
                child_run
                for child_run_id, child_run in self.child_agent_runs.items()
                if child_run.manager_session_id == manager_session_id
                and child_run_id not in self._retained_child_replay_ids
            ]
            child_session_ids = {
                child_session_id
                for (manager_id, _), child_session_id in self.child_agent_sessions_by_key.items()
                if manager_id == manager_session_id
            }
            child_session_ids.update(
                child_run.child_run_id for child_run in child_runs
            )
            return child_runs, child_session_ids

    async def _targeted_abort_disposal_request(
        self, session_id: str, request_id: str | None
    ) -> None:
        if not request_id:
            return
        from ..llm_service import abort_request_by_id

        loop = asyncio.get_running_loop()
        completed = loop.create_future()

        def _finish() -> None:
            if not completed.done():
                completed.set_result(None)

        def _abort_in_worker() -> None:
            try:
                abort_request_by_id(
                    request_id,
                    f"http://{self.config.sglang.host}:{self.config.sglang.port}",
                    fallback_to_abort_all=False,
                )
            except Exception as exc:
                logger.warning(
                    "Targeted session disposal abort failed session_id=%s: %s",
                    session_id,
                    exc,
                )
            finally:
                try:
                    loop.call_soon_threadsafe(_finish)
                except RuntimeError:
                    pass

        threading.Thread(
            target=_abort_in_worker,
            name="targeted-session-abort-worker",
            daemon=True,
        ).start()
        await completed

    async def _dispose_session_pinned(
        self, session_id: str, session: AgentSession
    ) -> dict[str, str]:
        child_runs: list[ChildAgentRun] = []
        child_sessions: dict[str, AgentSession] = {}
        captured_scopes: dict[str, frozenset[str]] = {}
        captured_requests: dict[str, str | None] = {}
        timeout_seconds = self.config.agent.session_disposal_timeout_seconds

        try:
            async with asyncio.timeout(timeout_seconds):
                captured_scopes[session_id] = session.capture_active_run_scopes()
                captured_requests[session_id] = self.get_current_request_id(session_id)
                self._cancel_mcp_scopes(session, captured_scopes[session_id])
                session.abort()
                abort_manager.abort(session_id)
                session.abort_active_runs()
                active_mailbox = getattr(session, "_active_mailbox", None)
                if active_mailbox is not None:
                    active_mailbox.close_for_stop()
                active_child_ep = getattr(
                    session, "_active_child_mailbox_endpoint", None
                )
                if active_child_ep is not None:
                    active_child_ep.inbox.wake()

                child_runs, child_session_ids = self._manager_child_snapshot(session_id)
                for child_run in child_runs:
                    child_run.abort_reason = "The manager session is being disposed."
                for child_session_id in child_session_ids:
                    child_session = self.sessions.get(child_session_id)
                    if child_session is None:
                        continue
                    child_sessions[child_session.session_id] = child_session
                    captured_scopes[child_session.session_id] = (
                        child_session.capture_active_run_scopes()
                    )
                    captured_requests[child_session.session_id] = (
                        self.get_current_request_id(child_session.session_id)
                    )
                    self._cancel_mcp_scopes(child_session, captured_scopes[child_session.session_id])
                    child_session.abort()
                    abort_manager.abort(child_session.session_id)
                    child_session.abort_active_runs()
                    child_ep = getattr(
                        child_session, "_active_child_mailbox_endpoint", None
                    )
                    if child_ep is not None:
                        child_ep.inbox.wake()

                await asyncio.gather(
                    *(
                        self._targeted_abort_disposal_request(target_id, request_id)
                        for target_id, request_id in captured_requests.items()
                    )
                )

                barriers = [
                    asyncio.to_thread(
                        session.wait_for_disposal_barrier,
                        captured_scopes[session_id],
                    )
                ]
                for child_session_id, child_session in child_sessions.items():
                    barriers.append(
                        asyncio.to_thread(
                            child_session.wait_for_disposal_barrier,
                            captured_scopes[child_session_id],
                        )
                    )
                for child_run in child_runs:
                    if child_run.status not in CHILD_TERMINAL_STATUSES:
                        barriers.append(asyncio.to_thread(child_run.terminal_event.wait))
                    if (
                        child_run.has_settlement_owner
                        and not child_run.settlement_done_event.is_set()
                    ):
                        barriers.append(
                            asyncio.to_thread(child_run.settlement_done_event.wait)
                        )
                await asyncio.gather(*barriers)

                # The manager barrier prevents new dispatches. Include any child
                # metadata created between the initial abort and that barrier.
                late_child_runs, final_child_session_ids = self._manager_child_snapshot(session_id)
                late_abort_requests = []
                late_barriers = []
                for child_session_id in final_child_session_ids:
                    child_session = self.sessions.get(child_session_id)
                    if child_session is not None:
                        if child_session.session_id in child_sessions:
                            continue
                        child_sessions[child_session.session_id] = child_session
                        late_scopes = child_session.capture_active_run_scopes()
                        captured_scopes[child_session.session_id] = late_scopes
                        late_request_id = self.get_current_request_id(
                            child_session.session_id
                        )
                        captured_requests[child_session.session_id] = late_request_id
                        self._cancel_mcp_scopes(child_session, late_scopes)
                        child_session.abort()
                        abort_manager.abort(child_session.session_id)
                        child_session.abort_active_runs()
                        child_ep = getattr(
                            child_session, "_active_child_mailbox_endpoint", None
                        )
                        if child_ep is not None:
                            child_ep.inbox.wake()
                        late_abort_requests.append(
                            self._targeted_abort_disposal_request(
                                child_session.session_id, late_request_id
                            )
                        )
                        late_barriers.append(
                            asyncio.to_thread(
                                child_session.wait_for_disposal_barrier,
                                late_scopes,
                            )
                        )
                for child_run in late_child_runs:
                    if (
                        child_run.status not in CHILD_TERMINAL_STATUSES
                        and not child_run.terminal_event.is_set()
                    ):
                        late_barriers.append(
                            asyncio.to_thread(child_run.terminal_event.wait)
                        )
                    if (
                        child_run.has_settlement_owner
                        and not child_run.settlement_done_event.is_set()
                    ):
                        late_barriers.append(
                            asyncio.to_thread(child_run.settlement_done_event.wait)
                        )
                if late_abort_requests:
                    await asyncio.gather(*late_abort_requests)
                if late_barriers:
                    await asyncio.gather(*late_barriers)

                await asyncio.gather(*(self._close_mcp_context(target)
                    for target in (session, *child_sessions.values())))
                disposed_child_runs, _ = self._manager_child_snapshot(session_id)
                for child_run in disposed_child_runs:
                    self._ensure_disposed_child_terminal_replay(child_run)

                from backend.computer_use.executable_protocol import dispose_vision_desktop_session
                for desktop_session_id in (session_id, *child_sessions.keys()):
                    await asyncio.to_thread(dispose_vision_desktop_session, desktop_session_id)

                seen_images: set[int] = set()
                for child_session in child_sessions.values():
                    self._release_session_resources(
                        child_session, seen_images, release_hub=False
                    )
                self._release_session_resources(
                    session, seen_images, release_hub=False
                )

                with self._child_agent_lock:
                    for child_run in disposed_child_runs:
                        self.child_agent_runs.pop(child_run.child_run_id, None)
                        self._retained_child_replay_ids.discard(
                            child_run.child_run_id
                        )
                    for child_key in list(self.child_agent_sessions_by_key):
                        if child_key[0] == session_id:
                            self.child_agent_sessions_by_key.pop(child_key, None)
                for child_session in child_sessions.values():
                    session_request_manager.cleanup(child_session.session_id)
                    abort_manager.cleanup(child_session.session_id)
                    for scope_id in captured_scopes.get(child_session.session_id, ()):
                        run_abort_manager.cleanup(scope_id)
                    self._delete_disposed_session_exact(child_session)

                session_request_manager.cleanup(session_id)
                abort_manager.cleanup(session_id)
                for scope_id in captured_scopes[session_id]:
                    run_abort_manager.cleanup(scope_id)
                self._delete_disposed_session_exact(session)
        except TimeoutError as exc:
            pending_scope_count = len(session.capture_active_run_scopes()) + sum(
                len(child_session.capture_active_run_scopes())
                for child_session in child_sessions.values()
            )
            pending_child_count = sum(
                child_run.status
                not in CHILD_TERMINAL_STATUSES
                and not child_run.terminal_event.is_set()
                for child_run in child_runs
            )
            raise SessionDisposalError(
                "session_disposal_timeout",
                pending_scope_count=pending_scope_count,
                pending_child_count=pending_child_count,
            ) from exc
        except SessionDisposalError:
            raise
        except Exception as exc:
            logger.exception("Agent session disposal failed session_id=%s", session_id)
            raise SessionDisposalError("session_disposal_failed") from exc

        return {"status": "disposed", "session_id": session_id}

    async def _dispose_session_selected(
        self,
        session_id: str,
        expected_session: AgentSession | None,
    ) -> dict[str, str]:
        """Coordinate disposal, optionally pinned to one exact session object."""

        with self._agent_admission_lock:
            existing = self._session_disposal_tasks.get(session_id)
            if existing is not None:
                disposing_session, task = existing
                if (
                    expected_session is not None
                    and disposing_session is not expected_session
                ):
                    return {"status": "already_disposed", "session_id": session_id}
            else:
                session = self.sessions.get(session_id)
                if session is None:
                    self.sessions.cleanup_orphan_session_images(session_id)
                    return {"status": "already_disposed", "session_id": session_id}
                if expected_session is not None and session is not expected_session:
                    return {"status": "already_disposed", "session_id": session_id}
                if session.is_child_context:
                    raise SessionDisposalError("session_disposal_requires_top_level")
                if session_id in self._pending_agent_admissions:
                    raise SessionDisposalError("session_disposal_admission_pending")
                task = asyncio.create_task(
                    self._dispose_session_pinned(session_id, session),
                    name=f"dispose-agent-session-{session_id}",
                )
                self._session_disposal_tasks[session_id] = (session, task)

                def _forget_disposal(completed: asyncio.Task) -> None:
                    with self._agent_admission_lock:
                        current = self._session_disposal_tasks.get(session_id)
                        if current is not None and current[1] is completed:
                            self._session_disposal_tasks.pop(session_id, None)

                task.add_done_callback(_forget_disposal)
        return await asyncio.shield(task)

    async def dispose_session_exact(
        self,
        session_id: str,
        *,
        expected_session: AgentSession,
    ) -> dict[str, str]:
        """Dispose only a previously pinned top-level Agent session identity."""

        return await self._dispose_session_selected(session_id, expected_session)

    async def dispose_session(self, session_id: str) -> dict[str, str]:
        """Dispose the current top-level context and manager-owned children."""

        return await self._dispose_session_selected(session_id, None)

    def get_current_request_id(self, session_id: str) -> str | None:
        """返回 session 当前正在执行的底层 request_id。"""
        return session_request_manager.get(session_id)

    @staticmethod
    def _context_message_field(message: Any, field: str, default: Any = None) -> Any:
        if isinstance(message, dict):
            return message.get(field, default)
        return getattr(message, field, default)

    @staticmethod
    def _context_content_to_text(content: Any) -> str:
        if content is None:
            return ""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for item in content:
                if isinstance(item, dict):
                    if item.get("type") == "text" and item.get("text"):
                        parts.append(str(item["text"]))
                elif hasattr(item, "type") and getattr(item, "type", None) == "text":
                    text = getattr(item, "text", None)
                    if text:
                        parts.append(str(text))
            return "\n".join(parts)
        return str(content)

    @staticmethod
    def _normalize_context_text(text: str) -> str:
        return " ".join(str(text or "").split())

    def _bootstrap_session_from_context_messages(
        self,
        session: AgentSession,
        context_messages: list[Any] | None,
        *,
        current_message: str,
    ) -> bool:
        """Import visible chat turns when a new agent session starts mid-chat.

        The normal agent prompt remains system + memory.steps. We only
        seed/extend memory.steps, skip the chat system prompt, and leave the
        current user turn for agent.run() to append.
        """
        if not context_messages:
            return False

        agent = self._get_runtime_agent(session)
        memory = getattr(agent, "memory", None)
        steps = getattr(memory, "steps", None)
        if steps is None:
            return False

        current_text = self._context_content_to_text(current_message).strip()
        current_user_index: int | None = None
        for idx, item in enumerate(context_messages):
            role = str(self._context_message_field(item, "role", "") or "").lower()
            text = self._context_content_to_text(
                self._context_message_field(item, "content", None)
            ).strip()
            if role == "user" and current_text and text == current_text:
                current_user_index = idx

        context_turns: list[tuple[str, str]] = []
        for idx, item in enumerate(context_messages):
            role = str(self._context_message_field(item, "role", "") or "").lower()
            metadata = self._context_message_field(item, "metadata", {}) or {}
            if role == "system":
                if not isinstance(metadata, dict) or metadata.get("compact_summary") is not True:
                    continue
                role = "user"
            if role not in {"user", "assistant"}:
                continue

            text = self._context_content_to_text(
                self._context_message_field(item, "content", None)
            ).strip()
            if not text:
                continue
            if role == "user" and idx == current_user_index:
                continue
            context_turns.append((role, text))

        if not context_turns:
            return False

        start_index = 0
        if len(steps) > 0:
            existing_texts: set[str] = set()
            for step in steps:
                if isinstance(step, TaskStep) and getattr(step, "task", None):
                    existing_texts.add(self._normalize_context_text(step.task))
                elif isinstance(step, ActionStep):
                    for value in (
                        getattr(step, "action_output", None),
                        getattr(step, "model_output", None),
                    ):
                        if value:
                            existing_texts.add(self._normalize_context_text(str(value)))

            boundary_index = -1
            for idx, (_role, text) in enumerate(context_turns):
                if self._normalize_context_text(text) in existing_texts:
                    boundary_index = idx
            if boundary_index == -1:
                return False
            start_index = boundary_index + 1

        imported_steps: list[Any] = []
        next_step_number = self._next_action_step_number(agent)
        for role, text in context_turns[start_index:]:
            if role == "user":
                imported_steps.append(TaskStep(task=text, task_images=None))
                continue

            imported_steps.append(
                ActionStep(
                    step_number=next_step_number,
                    timing=Timing(start_time=0.0, end_time=0.0),
                    model_output=text,
                    tool_calls=None,
                    observations=None,
                    action_output=text,
                    is_final_answer=True,
                )
            )
            next_step_number += 1

        if not imported_steps:
            return False

        steps.extend(imported_steps)
        session.has_run = True
        session.has_shared_history = True
        logger.info(
            "Bootstrapped agent session %s with %d context memory steps from mode switch",
            session.session_id,
            len(imported_steps),
        )
        return True

    def _decode_request_images(self, images: list[str] | None) -> list[PILImage] | None:
        """Decode each incoming image independently, preserving unchanged JPEGs."""
        if not images:
            return None

        import base64
        import io

        model = self.config.model
        max_size = model.max_image_size
        max_dimension = model.max_image_dimension or 0
        formats = supported_image_formats(model.supported_formats)
        decoded: list[PILImage] = []
        for index, image_data in enumerate(images, start=1):
            try:
                encoded = image_data.partition(",")[2] if image_data.startswith("data:") else image_data
                with decode_image_bytes(
                    base64.b64decode(encoded, validate=True),
                    supported_formats=formats,
                    max_image_size=max_size,
                ) as source:
                    source_format = source.format
                    image = resize_to_max_dimension(
                        flatten_transparency(orient_image(source)), max_dimension
                    )
                    if image.mode not in {"RGB", "L"}:
                        image = image.convert("RGB")
                    if image is source and source_format == "JPEG":
                        jpeg_base64 = encoded
                    else:
                        buffer = io.BytesIO()
                        image.save(buffer, format="JPEG", quality=90)
                        jpeg_base64 = base64.b64encode(buffer.getvalue()).decode("ascii")
                    if image is source:
                        image = image.copy()
                    image.format = source_format
                    image._pre_encoded_b64 = jpeg_base64  # type: ignore[attr-defined]
                    image._pre_encoded_mime = "image/jpeg"  # type: ignore[attr-defined]
                    decoded.append(image)
            except Exception as error:
                logger.warning("Agent 图片[%d] 解码失败，跳过: %s", index, redact_data_urls(error))

        if decoded:
            logger.info("Agent 收到 %d 张图片（已应用图片配置参数）", len(decoded))
        return decoded or None

    def _session_memory_to_messages(self, session) -> list:
        """Flatten session.agent.memory.steps into a list of LLM Message
        objects suitable for the compact orchestrator's body.

        smolagents uses TaskStep (the user query) and ActionStep
        (the agent's model_output + tool observations). We render them
        into user/assistant turns in temporal order. The same renderer
        is also used by the auto-compact token-count check below.
        """
        if getattr(session, "tool_protocol", "legacy_text") == "qwen35-native":
            return _chat_messages_to_backend_messages(session.agent.write_memory_to_messages())
        from ..llm_service import Message
        from smolagents.memory import ActionStep, TaskStep
        messages: list[Message] = []
        for step in session.agent.memory.steps:
            if isinstance(step, TaskStep):
                messages.append(Message(role="user", content=step.task or ""))
            elif isinstance(step, AsyncToolResultStep):
                messages.append(
                    Message(role="user", content=projected_async_result_content(step))
                )
            elif isinstance(step, AgentMessageStep):
                messages.append(
                    Message(role="user", content=projected_agent_message(step))
                )
            elif isinstance(step, ActionStep):
                if getattr(step, "model_output", None):
                    messages.append(Message(role="assistant", content=step.model_output))
                obs = projected_observations(step)
                if obs:
                    messages.append(Message(role="user", content=str(obs)))
        return messages

    def _should_auto_compact_session(self, session, *, task_projections=None) -> bool:
        """Check whether the session's memory exceeds the compact threshold."""
        if self.compact_orchestrator is None:
            return False
        cfg = self.config
        if not cfg.compact.enabled or not cfg.compact.auto_trigger:
            return False
        prompts_cfg = cfg.agent_prompts.compaction
        if prompts_cfg is None:
            return False
        # Get current message count from session memory.
        # v2 path: build the same body that the compact LLM call will see
        # (via session.agent.write_memory_to_messages → _chat_messages_to_backend_messages)
        # so the token count is consistent with what the LLM will be sent.
        try:
            from ..compact.threshold import compute_threshold, should_compact
            from ..compact.tokenizer import TokenCounter
            from ..llm_service import resolve_backend_context_length

            write_memory_fn = session.agent.write_memory_to_messages
            write_kwargs: dict[str, Any] = {}
            try:
                write_params = inspect.signature(write_memory_fn).parameters
                accepts_var_kw = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD
                    for p in write_params.values()
                )
            except (TypeError, ValueError):
                write_params = {}
                accepts_var_kw = False
            for key, value in (
                ("computer_use_history_stage", None),
                ("consume_tool_images", False),
                ("committed_results_only", True),
            ):
                if accepts_var_kw or key in write_params:
                    write_kwargs[key] = value
            if task_projections and (accepts_var_kw or "task_projections" in write_params):
                write_kwargs["task_projections"] = task_projections
            chat_messages = list(write_memory_fn(**write_kwargs))
            messages = _chat_messages_to_backend_messages(chat_messages)
            backend = self.llm_service.active_backend or "sglang"
            max_ctx = resolve_backend_context_length(cfg, backend) or 0
            if max_ctx <= 0:
                return False
            threshold = compute_threshold(cfg.compact, max_ctx)
            tokens = TokenCounter.get().count_messages(messages)
            return should_compact(tokens, threshold)
        except Exception as exc:  # defensive: never block main run on compact check
            logger.debug(f"auto-compact check skipped: {exc}")
            return False

    def _replace_agent_memory(self, session, summary_text: str, summary_id: str) -> None:
        """Snapshot old memory.steps into session.compaction_archive, then replace."""
        from smolagents.memory import TaskStep

        import time as _time
        cfg = self.config
        prompts_cfg = cfg.agent_prompts.compaction
        envelope = (
            prompts_cfg.summary_envelope_preface
            + summary_text
            + prompts_cfg.summary_envelope_suffix
        )
        session.compaction_archive.append({
            "summary_id": summary_id,
            "timestamp": _time.time(),
            "archived_step_count": len(session.agent.memory.steps),
            "summary_text": summary_text,
        })
        session.agent.memory.steps = [TaskStep(task=envelope, task_images=None)]
        # CRITICAL: keep has_run=True. The envelope IS the result of
        # the just-completed compact, so semantically the agent has
        # "run" (and produced this state). If we set has_run=False
        # here, the next _run_basic_stream call will set
        # reset=True and smolagents will call self.memory.reset(),
        # which wipes the very envelope we just wrote. The user
        # would then see the next agent turn respond with "I don't
        # remember" — exactly the post-/compact regression that
        # motivated this fix.
        #
        # The re-route (so the next user message goes through
        # coordinator_1) is achieved separately below by
        # current_agent_name + active_agent reset, NOT by has_run.
        session.has_run = True
        session.current_agent_name = cfg.agent.entry_agent_name
        session.active_agent = None
        session.last_compactable_llm_messages = None
        session.last_compactable_llm_tools = None
        session.last_compactable_memory_steps = None
        session.last_compactable_agent_name = None
        session.computer_use_history_omission_stage = None
        cleanup_state = getattr(session, "vision_automation_cleanup_token", None)
        if (
            cleanup_state is not None
            and not getattr(cleanup_state, "consumed", False)
            and not getattr(cleanup_state, "cancelled", False)
        ):
            session.vision_automation_cleanup_token = replace(
                cleanup_state,
                compacted=True,
            )

    def _build_compact_body_messages(
        self, session, prompts_cfg
    ) -> list:
        """Build the body_messages list for an agent-mode compact call.

        Why we override body_messages[0] (Bug 2 fix, 2026-06-12):

          `session.agent.write_memory_to_messages()` returns a list whose
          first element is the **active agent's** system prompt (e.g.
          `coordinator_1`'s "你是极简路由代理，只输出切换 marker/control command"
          or `basic_agent`'s heavy tool-calling instructions). When the
          compact LLM call sends that as the system message, the LLM
          receives a **competing** instruction: the system prompt says
          "you are a router / tool caller" while the user-position-1
          compact instruction says "respond with <analysis> + <summary>".
          The system prompt wins (system > user, especially on a 40k+
          context with lost-in-the-middle), and the LLM emits a routing
          JSON or a tool-call format instead of the requested summary.
          The compact card then displays ~167 chars of routing XML
          instead of the actual 9-section summary.

          Fix: replace `body_messages[0]` with a **compact-specific**
          system prompt built from `compaction.no_tools_preamble +
          compaction.main_prompt + compaction.no_tools_trailer`. This
          is a dedicated summarizer system prompt that does NOT
          mention routing or tool calling. The v2 builder then appends
          the compact instruction at position 1, and the rest of the
          agent history (body_messages[1:]) follows unchanged.

        Trade-off (intentional): this reliable fallback shape diverges from
        the active agent prompt at token 0, so SGLang cannot reuse the prior
        normal request's longest prefix for this attempt. It remains the
        correctness fallback because active routing/tool prompts have been
        observed to produce routing XML/tool-call text instead of summaries.
        Cache-first experiments must use _build_cache_first_compact_body_messages()
        plus validation and fallback rather than weakening this reliable path.

        Args:
          session: AgentSession whose agent memory we're summarizing.
          prompts_cfg: CompactionPromptsConfig from
            config.agent_prompts.compaction.

        Returns:
          list[Message]: body_messages with [0] overridden to the
            compact system prompt; [1:] byte-equal to the agent's
            previous chat messages.
        """
        from ..llm_service import Message

        native = getattr(session, "tool_protocol", "legacy_text") == "qwen35-native"
        chat_messages = list(session.agent.write_memory_to_messages(
            computer_use_history_stage=None, consume_tool_images=False, committed_results_only=True)
            if native else session.agent.write_memory_to_messages())
        body_messages = (self._prepare_native_compact_messages(session, chat_messages)
                         if native else _chat_messages_to_backend_messages(chat_messages))

        # Build the compact-specific system prompt. This is a
        # summarizer persona, not a tool-calling / routing persona.
        # Concatenation order matches ref_src/services/compact/prompt.ts
        # BASE_COMPACT_PROMPT (preamble + main_prompt + trailer).
        compact_system = (
            (prompts_cfg.no_tools_preamble or "").rstrip()
            + "\n\n"
            + (prompts_cfg.main_prompt or "").rstrip()
            + "\n\n"
            + (prompts_cfg.no_tools_trailer or "").rstrip()
        )

        if not body_messages:
            # Defensive: if the agent has no history at all (empty
            # memory.steps AND no system prompt), we still need a
            # non-empty body_messages[0] for the v2 builder's
            # `body_messages[0].role == "system"` invariant.
            return [Message(role="system", content=compact_system)]

        # Replace the active-agent system prompt (body_messages[0])
        # with the compact-specific one. The v2 builder will append
        # the user-position-1 compact instruction between this and
        # body_messages[1] (the agent's history).
        body_messages = list(body_messages)
        body_messages[0] = Message(role="system", content=compact_system)
        return body_messages

    def _prepare_native_compact_messages(self, session, messages):
        """Encode only new compact source messages, before copying PIL provenance."""
        from ..llm_service import prepare_multimodal_messages

        model = self._get_runtime_agent(session).model
        prepared, protected_urls = model._prepare_model_messages(messages)
        service_config = getattr(model.llm_service, "config", None)
        max_dimension = getattr(getattr(service_config, "model", None), "max_image_dimension", None)
        if not isinstance(max_dimension, int):
            max_dimension = self.config.model.max_image_dimension
        return prepare_multimodal_messages(prepared, max_image_dimension=max_dimension,
                                           preserve_image_urls=protected_urls)

    def _native_compact_tools(self, session):
        if getattr(session, "tool_protocol", "legacy_text") != "qwen35-native":
            return None
        if session.last_compactable_llm_messages:
            return deepcopy(getattr(session, "last_compactable_llm_tools", None))
        agent = self._get_runtime_agent(session)
        return agent.model._request_tools(agent.tools_and_managed_agents)

    def _append_native_compact_committed_tail(self, session, body):
        """Append committed memory after an accepted native response, never edit it.

        Anchors are step identities from before response acceptance. Profile
        changes share those steps; compact replacement clears the anchor.
        Missing results or divergent anchored memory fail closed.
        """
        anchor = getattr(session, "last_compactable_memory_steps", None)
        expected = body[-1]
        if anchor is None:
            if expected.tool_calls:
                raise NativeCompactSourceError("Native compact source has calls without a committed memory anchor")
            return body  # Older/unanchored plain snapshots retain their behavior.
        agent = self._get_runtime_agent(session)
        steps = agent.memory.steps
        if len(steps) < len(anchor) or any(left is not right for left, right in zip(anchor, steps)):
            raise NativeCompactSourceError("Native compact committed memory anchor changed")
        # A shallow view shares canonical steps/images but never mutates them,
        # consumes IPC attachments, or projects pending screenshot omissions.
        view = copy(agent)
        view.memory = copy(agent.memory)
        view.memory.steps = list(steps[len(anchor):])
        tail = self._prepare_native_compact_messages(session, view.write_memory_to_messages(
            computer_use_history_stage=None, consume_tool_images=False, committed_results_only=True))
        tail = [message for message in tail if message.role != "system"]
        index = None
        for candidate_index, message in enumerate(tail):
            if message.role != "assistant":
                continue
            if expected.tool_calls:
                match = message.tool_calls == expected.tool_calls
            else:
                match = (not message.tool_calls and message.content == expected.content
                         and message.reasoning_content == expected.reasoning_content)
            if match:
                index = candidate_index
                break
        if index is None:
            raise NativeCompactSourceError("Native compact accepted response has no committed memory action")
        suffix = tail[index + 1:]
        pending = {call["id"] for call in (expected.tool_calls or ())}
        for message in suffix:
            if message.role == "tool":
                if message.tool_call_id not in pending:
                    raise NativeCompactSourceError("Native compact tail has a result without an accepted call")
                pending.remove(message.tool_call_id)
            else:
                if pending:
                    raise NativeCompactSourceError("Native compact accepted call has no committed result")
                for call in message.tool_calls or ():
                    pending.add(call["id"])
        if pending:
            raise NativeCompactSourceError("Native compact accepted call has no committed result")
        return body + suffix

    def _build_cache_first_compact_body_messages(self, session) -> list | None:
        if not self.config.compact.prompt_control_enabled:
            return None
        prompts_cfg = self.config.agent_prompts.compaction
        if prompts_cfg is None:
            return None
        if session.last_compactable_llm_messages:
            body = canonicalize_model_messages(session.last_compactable_llm_messages)
            if getattr(session, "tool_protocol", "legacy_text") == "qwen35-native":
                body = self._append_native_compact_committed_tail(session, body)
                logger.info(
                    f"[compact-cache-first-source] origin=last_compactable_llm_messages "
                    f"agent_name={session.last_compactable_agent_name} messages={len(body)}"
                )
                return body
            combined_snapshot_text = "\n".join(
                self._context_content_to_text(msg.content) for msg in body
            )
            agent = self._get_runtime_agent(session)
            memory_steps = getattr(getattr(agent, "memory", None), "steps", ()) or ()
            expected_counts: dict[str, int] = {}
            for step in memory_steps:
                if isinstance(step, AgentMessageStep):
                    expected_text = projected_agent_message(step)
                elif isinstance(step, AsyncToolResultStep):
                    expected_text = projected_async_result_content(step)
                else:
                    continue
                if expected_text:
                    expected_counts[expected_text] = (
                        expected_counts.get(expected_text, 0) + 1
                    )
            legacy_stale = any(
                combined_snapshot_text.count(expected_text) < needed_count
                for expected_text, needed_count in expected_counts.items()
            )
            if not legacy_stale:
                logger.info(
                    f"[compact-cache-first-source] origin=last_compactable_llm_messages "
                    f"agent_name={session.last_compactable_agent_name} messages={len(body)}"
                )
                return body
            logger.info(
                "[compact-cache-first-source] invalidating stale legacy snapshot "
                "missing committed mailbox/async notification(s)"
            )
            session.last_compactable_llm_messages = None
            session.last_compactable_llm_tools = None
            session.last_compactable_memory_steps = None
            session.last_compactable_agent_name = None
        native = getattr(session, "tool_protocol", "legacy_text") == "qwen35-native"
        chat_messages = list(session.agent.write_memory_to_messages(
            computer_use_history_stage=None, consume_tool_images=False, committed_results_only=True)
            if native else session.agent.write_memory_to_messages())
        body_messages = (self._prepare_native_compact_messages(session, chat_messages)
                         if native else _chat_messages_to_backend_messages(chat_messages))
        if not body_messages or body_messages[0].role != "system":
            return None
        logger.info(
            f"[compact-cache-first-source] origin=reconstructed_memory "
            f"agent_name={session.current_agent_name} messages={len(body_messages)}"
        )
        return body_messages

    def _build_transient_compact_orchestrator(
        self,
        session,
        prompts_cfg,
        apply_compaction,
    ):
        from ..compact.orchestrator import CompactOrchestrator

        previous_request_id = session_request_manager.get(session.session_id)
        active_compact_request_id: list[str | None] = [None]

        def _on_request_id(request_id: str | None) -> None:
            if request_id:
                active_compact_request_id[0] = request_id
                session_request_manager.set(session.session_id, request_id)
                if session.check_aborted() is True:
                    from ..llm_service import abort_request_by_id

                    sglang_url = None
                    if getattr(self.llm_service, "active_backend", None) == "sglang":
                        candidate_url = getattr(self.llm_service, "sglang_api_url", None)
                        if isinstance(candidate_url, str) and candidate_url:
                            sglang_url = candidate_url
                        elif hasattr(self.config, "sglang"):
                            sglang_url = (
                                f"http://{self.config.sglang.host}:{self.config.sglang.port}"
                            )
                    try:
                        abort_request_by_id(
                            request_id,
                            sglang_url=sglang_url,
                            fallback_to_abort_all=False,
                        )
                    except Exception as exc:
                        logger.warning(
                            "Targeted compact abort failed session_id=%s request_id=%s: %s",
                            session.session_id,
                            request_id,
                            exc,
                        )
            else:
                if active_compact_request_id[0] is not None:
                    session_request_manager.clear(
                        session.session_id, active_compact_request_id[0]
                    )
                    active_compact_request_id[0] = None
                if (
                    previous_request_id is not None
                    and session_request_manager.get(session.session_id) is None
                ):
                    session_request_manager.set(session.session_id, previous_request_id)

        def _cleanup_request_id() -> None:
            _on_request_id(None)

        orchestrator_kwargs: dict[str, Any] = {
            "llm_service": self.llm_service,
            "config": self.config.compact,
            "prompts": prompts_cfg,
            "apply_compaction": apply_compaction,
        }
        try:
            ctor = (
                CompactOrchestrator.__init__
                if isinstance(CompactOrchestrator, type)
                else CompactOrchestrator
            )
            ctor_params = inspect.signature(ctor).parameters
            accepts_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in ctor_params.values()
            )
        except (TypeError, ValueError):
            ctor_params = {}
            accepts_var_kw = False
        if accepts_var_kw or "is_aborted" in ctor_params:
            orchestrator_kwargs["is_aborted"] = session.check_aborted
        if accepts_var_kw or "on_request_id" in ctor_params:
            orchestrator_kwargs["on_request_id"] = _on_request_id

        transient = CompactOrchestrator(**orchestrator_kwargs)
        return transient, _cleanup_request_id

    async def _run_compact_then_continue(
        self,
        session,
        trigger: str,
        next_turn_user_message: Any | None = None,
    ):
        """Run auto-compact; yield SSE timeline_event lines for compact_* events.

        v2 path: build body_messages from session.agent.write_memory_to_messages()
        (turn-shape, byte-equal to previous chat calls' messages) and pass to
        CompactRequest.body_messages. This maximizes SGLang radix cache reuse
        (spec §1.3, §4.3).

        On completion, replaces session memory.
        """
        from ..compact.custom_focus import build_next_turn_focus_instruction
        from ..compact.types import CompactEvent, CompactRequest, CompactEventKind

        if session.check_aborted() is True:
            yield self._compact_event_to_sse(
                CompactEvent.failed(CompactEvent.new_summary_id(), "aborted")
            )
            return

        prompts_cfg = self.config.agent_prompts.compaction
        # v2 path: reuse the exact same message list that the prior chat calls
        # sent to the LLM, BUT override body_messages[0] (the active agent's
        # system prompt) with a compact-specific summarizer system prompt.
        # Without this override, the active agent's routing/tool-calling
        # system prompt dominates the compact instruction at user position 1
        # and the LLM emits routing XML / tool calls instead of a 9-section
        # <summary> (Bug 2, 2026-06-12). See _build_compact_body_messages
        # for the full rationale.
        body_messages = self._build_compact_body_messages(session, prompts_cfg)
        try:
            cache_first_body_messages = self._build_cache_first_compact_body_messages(session)
        except NativeCompactSourceError as exc:
            yield self._compact_event_to_sse(CompactEvent.failed(
                CompactEvent.new_summary_id(), "source_reconciliation_failed", str(exc)))
            return
        req = CompactRequest(
            mode="agent",
            session_id=session.session_id,
            body_messages=body_messages,
            cache_first_body_messages=cache_first_body_messages,
            reference_messages=cache_first_body_messages,
            tools=self._native_compact_tools(session),
            trigger=trigger,
            custom_instructions=build_next_turn_focus_instruction(next_turn_user_message),
        )

        def _apply(req, summary_id, text):
            if session.check_aborted() is True:
                return
            self._replace_agent_memory(session, text, summary_id)

        # Build a transient orchestrator with the per-call apply hook
        transient, cleanup_request_id = AgentRunner._build_transient_compact_orchestrator(
            self, session, prompts_cfg, _apply
        )
        try:
            async for ev in transient.run_compact(req):
                if session.check_aborted() is True:
                    if ev.kind == CompactEventKind.FAILED:
                        yield self._compact_event_to_sse(ev)
                    else:
                        yield self._compact_event_to_sse(
                            CompactEvent.failed(ev.summary_message_id, "aborted")
                        )
                    return
                yield self._compact_event_to_sse(ev)
                if ev.kind == CompactEventKind.FAILED:
                    # Skip on failure; main run continues
                    return
                if ev.kind == CompactEventKind.COMPLETED:
                    # The apply_compaction callback already ran and replaced memory.steps
                    return
        finally:
            cleanup_request_id()

    async def run_compact_for_session(
        self,
        session_id: str,
        mode: str | None = None,
        trigger: str = "manual",
        custom_instructions: str | None = None,
    ) -> AsyncGenerator:
        """Run /compact on an existing agent session.

        Public entry point used by /v1/compact/run when the frontend
        is in agent mode (mode='agent' + session_id). Yields
        CompactEvents; on COMPLETED the session's memory.steps has
        been replaced with the envelope step.

        Reuses the same plumbing as the auto-compact path
        (write_memory_to_messages + transient CompactOrchestrator
        with an _apply hook), so the session-memory replacement is
        guaranteed to be the same code path.

        Hard contract (pinned by tests/test_compact_agent_routes_to_runner.py):

        * If the session does not exist, the first event is a
          CompactEvent.failed(reason='no_session'). No silent success.
        * If the compact LLM call fails, the generator yields
          compact_failed and the session memory is NOT modified.
        * If the compact LLM call succeeds, on completion
          session.agent.memory.steps == [TaskStep(envelope)] and
          session.compaction_archive gains one entry.
        """
        from ..compact.types import CompactEvent, CompactEventKind, CompactRequest

        session = None
        compact_scope_id = None
        session_busy = False
        is_child_context = False
        with self._agent_admission_lock:
            session = self.sessions.get(session_id)
            if session is not None:
                is_child_context = bool(getattr(session, "is_child_context", False))
                if not is_child_context:
                    session_busy = (
                        session_id in self._pending_agent_admissions
                        or self._is_session_disposal_active(session_id)
                        or session.run_in_progress
                        or session.answering_now
                        or bool(session.capture_active_run_scopes())
                    )
                    if not session_busy:
                        session.clear_abort()
                        abort_manager.clear(session.session_id)
                        compact_scope_id = session.begin_run()
        if session is None:
            sid = CompactEvent.new_summary_id()
            yield CompactEvent.failed(
                sid, "no_session",
                f"No agent session found for session_id={session_id!r}",
            )
            return
        if is_child_context:
            sid = CompactEvent.new_summary_id()
            yield CompactEvent.failed(
                sid,
                "child_session_unsupported",
                f"Child agent session {session_id!r} cannot be compacted directly",
            )
            return
        if session_busy:
            sid = CompactEvent.new_summary_id()
            yield CompactEvent.failed(
                sid,
                "session_busy",
                f"Agent session {session_id!r} has a pending admission or active run",
            )
            return

        cleanup_request_id = None
        try:
            if session.check_aborted() is True:
                yield CompactEvent.failed(CompactEvent.new_summary_id(), "aborted")
                return

            # Delegate to the same generator used by the auto-compact path.
            # We can't simply call _run_compact_then_continue because it
            # yields SSE-formatted strings (timeline_event wrapper), whereas
            # /v1/compact/run expects raw CompactEvents. So we re-implement
            # the body here, sharing the same primitives.
            prompts_cfg = self.config.agent_prompts.compaction
            if prompts_cfg is None:
                sid = CompactEvent.new_summary_id()
                yield CompactEvent.failed(
                    sid, "no_prompts",
                    "agent_prompts.yaml missing compaction section",
                )
                return

            body_messages = self._build_compact_body_messages(session, prompts_cfg)
            try:
                cache_first_body_messages = self._build_cache_first_compact_body_messages(session)
            except NativeCompactSourceError as exc:
                yield CompactEvent.failed(CompactEvent.new_summary_id(), "source_reconciliation_failed", str(exc))
                return
            effective_mode = mode or "agent"
            req = CompactRequest(
                mode=effective_mode,
                session_id=session.session_id,
                # Bug 2 fix (2026-06-12): same override as
                # _run_compact_then_continue — replace the active agent's
                # system prompt with a compact-specific summarizer
                # system prompt so the LLM actually produces a
                # <summary> block instead of routing XML / tool calls.
                body_messages=body_messages,
                cache_first_body_messages=cache_first_body_messages,
                reference_messages=cache_first_body_messages,
                tools=self._native_compact_tools(session),
                trigger=trigger,
                custom_instructions=custom_instructions,
            )

            def _apply(req, summary_id, text):
                if session.check_aborted() is True:
                    return
                self._replace_agent_memory(session, text, summary_id)

            transient, cleanup_request_id = AgentRunner._build_transient_compact_orchestrator(
                self, session, prompts_cfg, _apply
            )
            started_event = None
            async for ev in transient.run_compact(req):
                if session.check_aborted() is True:
                    if ev.kind == CompactEventKind.FAILED:
                        yield ev
                    else:
                        yield CompactEvent.failed(ev.summary_message_id, "aborted")
                    return
                if ev.kind == CompactEventKind.STARTED:
                    started_event = ev
                if ev.kind == CompactEventKind.COMPLETED:
                    hub = getattr(session, "event_hub", None)
                    if hub is not None and not getattr(hub, "released", False):
                        producer_token = hub.claim_producer()
                        if producer_token is not None:
                            try:
                                started_payload = self._compact_event_to_timeline_payload(
                                    started_event
                                    or CompactEvent.started(
                                        ev.summary_message_id,
                                        trigger=trigger,
                                        mode=effective_mode,
                                    )
                                )
                                completed_payload = self._compact_event_to_timeline_payload(ev)
                                started_payload["event"].setdefault("trigger", trigger)
                                started_payload["event"].setdefault("mode", effective_mode)
                                completed_payload["event"].setdefault("trigger", trigger)
                                completed_payload["event"].setdefault("mode", effective_mode)
                                hub.append(started_payload, producer_token=producer_token)
                                hub.append(completed_payload, producer_token=producer_token)
                                hub.close("compact_completed", producer_token=producer_token)
                            except Exception as exc:
                                logger.warning(
                                    "Failed to publish manual compact boundary to session hub session_id=%s: %s",
                                    session.session_id,
                                    exc,
                                )
                            finally:
                                hub.release_producer(producer_token)
                yield ev
                if ev.kind == CompactEventKind.FAILED:
                    return
                if ev.kind == CompactEventKind.COMPLETED:
                    return
        finally:
            if cleanup_request_id is not None:
                cleanup_request_id()
            if session.check_aborted() is True:
                session.clear_abort()
                abort_manager.clear(session.session_id)
            session.finish_run(compact_scope_id)

    @staticmethod
    def _compact_event_to_timeline_payload(ev) -> dict[str, Any]:
        """Convert a CompactEvent to a timeline_event payload dict with flattened metadata."""
        kind = ev.kind.value if hasattr(ev.kind, "value") else str(ev.kind)
        meta = ev.metadata or {}
        event: dict[str, Any] = {
            "kind": kind,
            "source": "compactor",
            "summary_message_id": ev.summary_message_id,
            "text": ev.text,
            "partial": ev.partial,
            "metadata": ev.metadata,
        }
        for key in ("trigger", "mode", "original_tokens", "threshold", "strategy"):
            if key in meta and meta[key] is not None:
                event[key] = meta[key]
        return {"type": "timeline_event", "event": event}

    @staticmethod
    def _compact_event_to_sse(ev) -> str:
        """Convert a CompactEvent to an SSE timeline_event line for the agent endpoint."""
        import json as _json
        return f"data: {_json.dumps(AgentRunner._compact_event_to_timeline_payload(ev), ensure_ascii=False)}\n\n"

    def _omit_historical_tool_feedback(self, session) -> None:
        """Explicit prefix boundary owned only by accepted ordinary user runs."""
        count = commit_historical_tool_feedback(
            session, getattr(self.config.agent, "tool_feedback_omission", None)
        )
        if count:
            logger.info("[prefix-boundary] reason=%s session_id=%s omitted_results=%s",
                        TOOL_FEEDBACK_OMISSION_REASON, session.session_id, count)

    def _should_clear_historical_local_memory(self) -> bool:
        service = getattr(self, "local_memory_service", None)
        if service is None:
            return False
        service_cfg = getattr(service, "config", None)
        if service_cfg is not None:
            if not getattr(service_cfg, "enabled", True):
                return False
            retrieval_cfg = getattr(service_cfg, "retrieval", None)
            if retrieval_cfg is not None:
                return bool(getattr(retrieval_cfg, "clear_historical_memories", False))
        config_memory = getattr(self.config, "local_memory", None)
        if config_memory is not None and not getattr(config_memory, "enabled", True):
            return False
        return bool(
            getattr(
                getattr(config_memory, "retrieval", None),
                "clear_historical_memories",
                False,
            )
        )

    @staticmethod
    def _historical_local_memory_clears(session: AgentSession) -> tuple[tuple[TaskStep, str], ...]:
        if session is None or getattr(session, "is_child_context", False):
            return ()
        steps = getattr(getattr(getattr(session, "agent", None), "memory", None), "steps", None) or ()
        clears: list[tuple[TaskStep, str]] = []
        for step in steps:
            if isinstance(step, TaskStep) and hasattr(step, "_local_memory_cleared_task"):
                cleared = getattr(step, "_local_memory_cleared_task")
                if isinstance(cleared, str) and step.task != cleared:
                    clears.append((step, cleared))
        return tuple(clears)

    def _local_memory_context_validator(
        self,
        session,
        pil_images,
        enable_thinking,
        *,
        historical_task_projections: dict[int, str] | None = None,
        turn_stamp: str | None = None,
    ):
        """Freeze an actual prompt/template budget without altering canonical memory.

        The initialized inference tokenizer must count tools, user turn context,
        routing wrappers and generation markers. Missing template/budget data
        fails closed to the untouched user text. Images additionally reserve
        their configured upper bound, rather than the template's image marker.
        """
        from ..compact.tokenizer import TokenCounter, _extract_token_count
        from ..llm_service import (
            resolve_backend_context_length,
            resolve_effective_max_tokens,
        )
        from .canonical_messages import message_to_template

        try:
            counter = TokenCounter.get()
            if not counter._use_real_tokenizer or counter._tokenizer is None:
                raise ValueError("tokenizer_unavailable")
            tokenizer = counter._tokenizer
            backend = self.llm_service.active_backend
            if backend not in {"sglang", "vllm"}:
                raise ValueError("provider_template_unavailable")
            # Serving may override the model tokenizer's default Jinja. Pin
            # the configured provider file once, without changing tokenizer
            # state or any model-visible prompt. An unverifiable override must
            # never silently fall back to a different template for admission.
            if backend not in self._local_memory_template_snapshots:
                configured_template = getattr(getattr(self.config, backend), "chat_template", None)
                self._local_memory_template_snapshots[backend] = (False, None)
                template_text = None
                if configured_template:
                    from ..config import PROJECT_ROOT
                    template_path = Path(configured_template).expanduser()
                    if not template_path.is_absolute():
                        template_path = PROJECT_ROOT / template_path
                    fd = os.open(template_path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
                    with os.fdopen(fd, "r", encoding="utf-8") as source:
                        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                            raise ValueError("provider_template_not_regular")
                        template_text = source.read(1024 * 1024 + 1)
                    if not template_text.strip() or len(template_text) > 1024 * 1024:
                        raise ValueError("provider_template_invalid")
                self._local_memory_template_snapshots[backend] = (True, template_text)
            template_valid, template_text = self._local_memory_template_snapshots[backend]
            if not template_valid:
                raise ValueError("provider_template_unavailable")
            limit = resolve_backend_context_length(self.config, backend)
            routing = self._entry_uses_coordinator_routing(session)
            reserve = resolve_effective_max_tokens(self.config, backend)
            if routing and isinstance(reserve, int):
                reserve = max(reserve, resolve_effective_max_tokens(self.config, backend,
                    self.config.agent.coordinator_1_routing_max_tokens) or 0)
            if not isinstance(limit, int) or limit <= 0 or not isinstance(reserve, int) or reserve <= 0:
                raise ValueError("context_budget_unavailable")
            agent = self._get_runtime_agent(session)
            model = agent.model
            if not isinstance(model, LocalLLMModel):
                raise ValueError("model_serializer_unavailable")
            messages = list(agent.write_memory_to_messages(
                computer_use_history_stage=None, consume_tool_images=False,
                committed_results_only=True,
                **({"task_projections": historical_task_projections} if historical_task_projections else {})))
            marker = "__local_memory_candidate_" + uuid.uuid4().hex + "__"

            def projected_task(profile):
                block = self._task_context(profile, turn_stamp)
                return TaskStep(task=_with_context(marker, block), task_images=pil_images)

            if routing:
                content = [{"type": "image", "image": image} for image in pil_images or ()]
                content.append({"type": "text", "text": self._build_coordinator_turn_message(
                    marker, "coordinator_1", session=session)})
                messages.append(ChatMessage(role=MessageRole.USER, content=content))
            else:
                # Ordinary agent.run() serializes TaskStep, including its
                # "New task:" envelope. Budget that same detached step rather
                # than a bare user message; never append it to live history.
                messages.extend(projected_task(session.current_agent_name).to_messages())
            prepared, _ = model._prepare_model_messages(messages)
            template_messages = [message_to_template(message) for message in prepared]
            tools = model._request_tools(agent.tools_and_managed_agents
                if not routing or model.native_tool_protocol else [])
            if not routing and not model.native_tool_protocol and agent.stream_outputs:
                tools = None
            extra = (deepcopy(self.config.agent.coordinator_1_routing_extra_body) if routing else
                     ({"chat_template_kwargs": {"enable_thinking": enable_thinking}}
                      if enable_thinking is not None else {}))
            extra = model._raw_tool_capture_extra_body(tools, extra) or {}
            template_kwargs = deepcopy(extra.get("chat_template_kwargs") or {})
            image_count = sum(1 for message in template_messages
                for part in (message["content"] if isinstance(message["content"], list) else ())
                if isinstance(part, dict) and part.get("type") in {"image", "image_url"})
            image_bound = self.config.model.max_image_tokens
            if image_count and (not isinstance(image_bound, int) or image_bound <= 0):
                raise ValueError("image_budget_unavailable")
            image_reserve = image_count * (image_bound or 0)
            prompt_shapes = [(template_messages, tools, template_kwargs, image_reserve, 0)]

            # A short router prefix cannot certify the larger target system and
            # tool schema. Freeze every reachable target shape before retrieval
            # accepts a tail. The detached build reuses the production renderer,
            # but binds only copied local wrappers to an unregistered shell with
            # no execution capability. Never initialize MCP clients to count.
            source = session.current_agent_name
            paths = []
            if routing:
                targets = sorted(getattr(agent, "_allowed_switch_targets", ())
                    or (set(self.config.agent.enabled_agent_profiles) - {"coordinator_1"}))
                paths = [(target,) for target in targets]
                if "coordinator_2" in targets and "basic_agent" in self.config.agent.enabled_agent_profiles:
                    paths.append(("coordinator_2", "basic_agent"))
            elif source == "coordinator_2" and "basic_agent" in self.config.agent.enabled_agent_profiles:
                paths = [("basic_agent",)]

            from smolagents.memory import ToolCall as MemoryToolCall
            normal_output = resolve_effective_max_tokens(self.config, backend)
            routing_output = resolve_effective_max_tokens(self.config, backend,
                self.config.agent.coordinator_1_routing_max_tokens) or 0
            for path in paths:
                detached = AgentSession(session_id=session.session_id,
                    agent=SimpleNamespace(memory=SimpleNamespace(steps=[])), mode=session.mode,
                    capability=None, tool_configuration_snapshot=session.tool_configuration_snapshot,
                    tool_protocol=session.tool_protocol, current_agent_name=source,
                    max_agent_switches_per_turn=session.max_agent_switches_per_turn)
                projected_steps = []
                for step in agent.memory.steps:
                    copied = copy(step)
                    if historical_task_projections and id(step) in historical_task_projections:
                        copied.task = historical_task_projections[id(step)]
                    projected_steps.append(copied)
                generated_reserve = 0
                for index, target in enumerate(path):
                    is_initial_route = routing and index == 0
                    native = session.tool_protocol == "qwen35-native"
                    if is_initial_route:
                        if native:
                            task = TaskStep(task=self._build_coordinator_turn_message(
                                marker, "coordinator_1", session=session), task_images=pil_images)
                            task.canonical_routing_tail = True
                            projected_steps.append(task)
                        generated_reserve += routing_output
                    else:
                        # coordinator_2 retains its admitted task before the
                        # target receives the same fallback task. Model-created
                        # handoff arguments may also contain a new task: reserve
                        # the complete output twice for that possible replay.
                        projected_steps.append(projected_task("coordinator_2"))
                        generated_reserve += 2 * normal_output
                    if native or not is_initial_route:
                        call_name = "switch_agent" if native else "basic_agent"
                        call_args = {"target_agent": target} if native else {}
                        call_id = "local-memory-budget-call"
                        action = ActionStep(step_number=1,
                            timing=Timing(start_time=0.0, end_time=0.0), model_output="",
                            tool_calls=[MemoryToolCall(name=call_name, arguments=call_args, id=call_id)])
                        if native:
                            receipt = ("Routing" if is_initial_route else "Handoff")
                            action.canonical_tool_results = [CanonicalToolResult(call_id,
                                call_name, f"{receipt} request accepted: target_agent={target}")]
                        projected_steps.append(action)
                    # ALL_TOOLS contains only import-time local wrappers. Copies
                    # prevent _bind_tool_runtime_context touching shared tools;
                    # production discovery remains the default builder path.
                    target_agent = self._build_profile_agent(target, session=detached,
                        _available_tools_override=[copy(tool) for tool in ALL_TOOLS])
                    detached.agent = detached.active_agent = target_agent
                    detached.current_agent_name = target
                    target_agent.memory.steps = list(projected_steps)
                target_model = target_agent.model
                target_messages = list(target_agent.write_memory_to_messages(
                    computer_use_history_stage=None, consume_tool_images=False, committed_results_only=True))
                target_messages.extend(projected_task(target).to_messages())
                target_prepared, _ = target_model._prepare_model_messages(target_messages)
                target_body = [message_to_template(message) for message in target_prepared]
                target_tools = target_model._request_tools(target_agent.tools_and_managed_agents)
                if not target_model.native_tool_protocol and target_agent.stream_outputs:
                    target_tools = None
                target_extra = ({"chat_template_kwargs": {"enable_thinking": enable_thinking}}
                    if enable_thinking is not None else {})
                target_extra = target_model._raw_tool_capture_extra_body(target_tools, target_extra) or {}
                target_kwargs = deepcopy(target_extra.get("chat_template_kwargs") or {})
                target_image_count = sum(1 for message in target_body for part in (
                    message["content"] if isinstance(message["content"], list) else ())
                    if isinstance(part, dict) and part.get("type") in {"image", "image_url"})
                prompt_shapes.append((target_body, target_tools, target_kwargs,
                    target_image_count * (image_bound or 0), generated_reserve))
        except Exception as exc:
            logger.info("Local memory skipped: context_budget_unavailable (%s: %s)", type(exc).__name__, str(exc)[:120])
            return lambda _candidate: False

        def fits(candidate):
            try:
                for body, shape_tools, shape_kwargs, shape_images, generated in prompt_shapes:
                    frozen = deepcopy(body)
                    for message in frozen:
                        content = message["content"]
                        if isinstance(content, str):
                            message["content"] = content.replace(marker, candidate)
                        else:
                            for part in content:
                                if part.get("type") == "text":
                                    part["text"] = part["text"].replace(marker, candidate)
                    tokens = tokenizer.apply_chat_template(frozen, tools=shape_tools,
                        tokenize=True, add_generation_prompt=True, return_tensors=None,
                        return_dict=False,
                        **({"chat_template": template_text} if template_text is not None else {}),
                        **shape_kwargs)
                    if _extract_token_count(tokens) + shape_images + generated + reserve > limit:
                        return False
                return True
            except Exception:
                logger.info("Local memory skipped: context_template_unavailable")
                return False
        return fits

    async def _prepare_local_memory_turn(
        self,
        session,
        run_scope_id,
        message,
        pil_images,
        enable_thinking,
        enabled,
        *,
        historical_task_projections: dict[int, str] | None = None,
        turn_stamp: str | None = None,
    ):
        from ..retrieval.contracts import PreparedUserTurn
        service = getattr(self, "local_memory_service", None)
        if service is None:
            return PreparedUserTurn(message, message, "unavailable")
        # The closure is only a read barrier. Retrieval owns no session writes,
        # and a late result must pass this barrier again before model dispatch.
        aborted = lambda: session.check_aborted() or run_abort_manager.is_aborted(run_scope_id)
        if aborted():
            return PreparedUserTurn(message, message, "aborted")
        return await service.prepare_user_turn(message, enabled=enabled,
            is_aborted=aborted,
            context_validator=(self._local_memory_context_validator(
                session,
                pil_images,
                enable_thinking,
                historical_task_projections=historical_task_projections,
                turn_stamp=turn_stamp,
            ) if enabled else None))

    @staticmethod
    def _stage_local_memory_turn(
        session,
        run_scope_id,
        prepared,
        *,
        historical_clears: tuple[tuple[TaskStep, str], ...] = (),
    ):
        """Freeze the model text and its display snapshot until provider acceptance."""
        texts = getattr(prepared, "memory_texts", ())
        has_new_memory = getattr(prepared, "status", None) == "matched" and bool(texts)
        if not has_new_memory and not historical_clears:
            return None
        event = (
            {
                "kind": "local_memory_retrieved",
                "session_id": session.session_id,
                "turn_index": session.event_hub_turn_index,
                "chunks": [{"text": text} for text in texts],
            }
            if has_new_memory
            else None
        )
        return _LocalMemoryTurn(
            session,
            run_scope_id,
            prepared.raw_user_text,
            prepared.model_user_content if has_new_memory else prepared.raw_user_text,
            event,
            historical_clears=tuple(historical_clears),
        )

    async def run_stream(
        self,
        session_id: str | None,
        message: str,
        mode: str | None = None,
        images: list[str] | None = None,
        context_messages: list[Any] | None = None,
        enable_thinking: bool | None = None,
        enable_local_memory: bool = False,
        admission_stage: AgentRequestAdmissionStage | None = None,
        on_run_registered: Callable[
            [AgentRequestAdmissionStage, frozenset[str]], None
        ] | None = None,
        allow_auto_compact: bool = True,
        received_at: datetime | None = None,
    ) -> AsyncGenerator[str, None]:
        """
        执行 Agent 并以 SSE 事件流返回步骤和结果。

        SSE 事件格式：
        - {"type": "agent_step", "step_type": "thought", "content": "..."}
        - {"type": "agent_step", "step_type": "tool_call", "name": "...", "input": {...}}
        - {"type": "agent_step", "step_type": "observation", "content": "..."}
        - {"type": "content", "content": "..."}
        - {"type": "done"}
        - {"type": "error", "error": "..."}
        - {"type": "timeline_event", "event": {...}}  (includes compact_*)
        """
        received_at = received_at or capture_receipt()
        if admission_stage is not None:
            if session_id is not None and session_id != admission_stage.session_id:
                raise RuntimeError("Agent admission session mismatch")
            session, run_scope_id = self._begin_staged_agent_request(
                admission_stage, mode, on_run_registered
            )
        else:
            session, run_scope_id = self._get_or_create_session_for_run(
                session_id, mode
            )
        session_id = session.session_id
        try:
            turn_stamp = None if session.is_child_context else session.receipt_clock.register(received_at)
            self._omit_historical_tool_feedback(session)
            self._bootstrap_session_from_context_messages(
                session,
                context_messages,
                current_message=message,
            )

            # Auto-compact runs only after staged admission is accepted and
            # remains under the outer run-scope cleanup owner.
            should_clear_historical = bool(
                enable_local_memory
                and str(message or "").strip()
                and self._should_clear_historical_local_memory()
            )
            pre_compact_projections = (
                {id(step): text for step, text in self._historical_local_memory_clears(session)}
                if should_clear_historical
                else None
            )
            if allow_auto_compact:
                if pre_compact_projections:
                    try:
                        should_auto_compact = self._should_auto_compact_session(
                            session, task_projections=pre_compact_projections
                        )
                    except TypeError:
                        should_auto_compact = self._should_auto_compact_session(session)
                else:
                    should_auto_compact = self._should_auto_compact_session(session)
            else:
                should_auto_compact = False
            if should_auto_compact:
                async for ev in self._run_compact_then_continue(
                    session,
                    trigger="auto",
                    next_turn_user_message=message,
                ):
                    yield ev
                if session.check_aborted() or run_abort_manager.is_aborted(run_scope_id):
                    session.clear_abort()
                    abort_manager.clear(session.session_id)
                    yield f"data: {json.dumps({'type': 'aborted', 'session_id': session.session_id})}\n\n"
                    yield f"data: {json.dumps({'type': 'done', 'session_id': session.session_id})}\n\n"
                    return

            logger.info(
                f"[CYCLE-DIAG] run_stream called: input_session_id={session_id}, "
                f"has_images={images is not None and len(images) if images else 0}, "
                f"session.has_run={session.has_run}, "
                f"agent_memory_steps={len(session.agent.memory.steps)}"
            )

            pil_images = self._decode_request_images(images)
            yield f"data: {json.dumps({'type': 'session_start', 'session_id': session.session_id}, ensure_ascii=False)}\n\n"

            historical_clears = (
                self._historical_local_memory_clears(session)
                if should_clear_historical
                else ()
            )
            historical_projections = {id(step): text for step, text in historical_clears} or None
            prepared_turn = await self._prepare_local_memory_turn(
                session, run_scope_id, message, pil_images, enable_thinking, enable_local_memory,
                historical_task_projections=historical_projections, turn_stamp=turn_stamp)
            model_message = prepared_turn.model_user_content
            if session.check_aborted() or run_abort_manager.is_aborted(run_scope_id):
                yield f"data: {json.dumps({'type': 'aborted', 'session_id': session.session_id})}\n\n"
                yield f"data: {json.dumps({'type': 'done', 'session_id': session.session_id})}\n\n"
                return

            memory_turn = (self._stage_local_memory_turn(
                session, run_scope_id, prepared_turn, historical_clears=historical_clears)
                if enable_local_memory else None)
            memory_kwargs = {"memory_turn": memory_turn} if memory_turn is not None else {}

            if not self._entry_uses_coordinator_routing(session):
                async for event in self._stream_active_agent(
                    session, model_message, pil_images, enable_thinking, turn_stamp=turn_stamp, **memory_kwargs,
                ):
                    if event.startswith("data: "):
                        try:
                            payload = json.loads(event[6:])
                        except json.JSONDecodeError:
                            yield event
                            continue
                        if payload.get("type") == "session_start":
                            continue
                    yield event
                return

            route = None
            coordinator_emitted_aborted_dispatch = False
            coordinator_emitted_routing_delta = False
            coordinator_emitted_routing_dispatch = False
            async for coordinator_event in self._run_coordinator_routing_stream(
                session, model_message, pil_images, **memory_kwargs,
            ):
                if coordinator_event.get("kind") == "timeline":
                    if coordinator_event.get("event", {}).get("kind") == "routing_delta":
                        coordinator_emitted_routing_delta = True
                    yield f"data: {json.dumps({'type': 'timeline_event', 'event': coordinator_event['event']}, ensure_ascii=False)}\n\n"
                    continue

                if coordinator_event.get("kind") == "dispatch":
                    if (
                        coordinator_event.get("dispatch_status") == "running"
                        and coordinator_event.get("dispatch_stage") == "routing"
                    ):
                        coordinator_emitted_routing_dispatch = True
                    if coordinator_event.get("dispatch_status") == "aborted":
                        coordinator_emitted_aborted_dispatch = True
                    dispatch_event = self._make_dispatch_step(
                        dispatch_status=coordinator_event["dispatch_status"],
                        dispatch_stage=coordinator_event["dispatch_stage"],
                        dispatch_target_agent=coordinator_event.get("dispatch_target_agent"),
                        dispatch_message=coordinator_event.get("dispatch_message"),
                        dispatch_kind=coordinator_event.get("dispatch_kind"),
                        display_slot=coordinator_event.get("display_slot"),
                        dispatch_id=coordinator_event.get("dispatch_id"),
                    )
                    yield f"data: {json.dumps(dispatch_event, ensure_ascii=False)}\n\n"
                    continue

                route = coordinator_event["route"]
                break

            if route is None:
                route = {"kind": "invalid", "error": "Coordinator produced no route result"}

            accepted_event = memory_turn.take_event() if memory_turn else None
            if accepted_event is not None:
                yield f"data: {json.dumps(accepted_event, ensure_ascii=False)}\n\n"

            if (
                route.get("kind") in {"switch", "final", "invalid"}
                and self._entry_uses_coordinator_routing(session)
                and not coordinator_emitted_routing_delta
                and not coordinator_emitted_routing_dispatch
            ):
                routing_message_id = f"routing-card-{session.session_id}"
                routing_text = self._default_routing_dispatch_message()
                timeline_event = {
                    "kind": "routing_delta",
                    "source": "coordinator_1",
                    "message_id": routing_message_id,
                    "text": routing_text,
                    "partial": True,
                }
                self._append_timeline_event(session, timeline_event)
                yield f"data: {json.dumps({'type': 'timeline_event', 'event': timeline_event}, ensure_ascii=False)}\n\n"
                dispatch_timeline_event = self._make_dispatch_timeline_event(
                    source="coordinator_1",
                    message_id=routing_message_id,
                    dispatch_id=f"dispatch-{session.session_id}-routing",
                    dispatch_kind="routing",
                    display_slot="before_body",
                    text=routing_text,
                    partial=True,
                )
                self._append_timeline_event(session, dispatch_timeline_event["event"])
                yield f"data: {json.dumps({'type': 'timeline_event', 'event': dispatch_timeline_event['event']}, ensure_ascii=False)}\n\n"
                yield f"data: {json.dumps(self._make_dispatch_step('running', 'routing', dispatch_message=routing_text, dispatch_kind='routing', display_slot='before_body', dispatch_id=f'dispatch-{session.session_id}-routing'), ensure_ascii=False)}\n\n"

            if route["kind"] == "final":
                committed = self._commit_direct_answer_to_shared_memory(
                    session, model_message, route["answer"], pil_images,
                    **({"native_turn": route["native_turn"]} if "native_turn" in route else {}),
                    **memory_kwargs,
                )
                if memory_turn is not None and not committed:
                    yield f"data: {json.dumps({'type': 'aborted', 'session_id': session.session_id})}\n\n"
                    yield f"data: {json.dumps({'type': 'done', 'session_id': session.session_id})}\n\n"
                    return
                accepted_event = memory_turn.take_event() if memory_turn else None
                if accepted_event is not None:
                    yield f"data: {json.dumps(accepted_event, ensure_ascii=False)}\n\n"
                yield f"data: {json.dumps(self._make_dispatch_step('completed', 'direct_answer', dispatch_kind='routing', display_slot='before_body', dispatch_id=f'dispatch-{session.session_id}-routing'), ensure_ascii=False)}\n\n"
                yield f"data: {json.dumps({'type': 'content', 'content': route['answer']}, ensure_ascii=False)}\n\n"
                yield f"data: {json.dumps({'type': 'done', 'session_id': session.session_id}, ensure_ascii=False)}\n\n"
                return

            if route["kind"] == "aborted":
                if not coordinator_emitted_aborted_dispatch:
                    yield f"data: {json.dumps(self._make_dispatch_step('aborted', 'routing', dispatch_message='任务调度已中止', dispatch_kind='routing', display_slot='before_body', dispatch_id=f'dispatch-{session.session_id}-routing'), ensure_ascii=False)}\n\n"
                yield f"data: {json.dumps({'type': 'aborted', 'session_id': session.session_id}, ensure_ascii=False)}\n\n"
                yield f"data: {json.dumps({'type': 'done', 'session_id': session.session_id}, ensure_ascii=False)}\n\n"
                return

            if route["kind"] == "passthrough":
                stream = self._stream_active_agent(
                    session, model_message, pil_images, enable_thinking, turn_stamp=turn_stamp, **memory_kwargs,
                )
                async for event in stream:
                    if event.startswith("data: "):
                        try:
                            payload = json.loads(event[6:])
                        except json.JSONDecodeError:
                            yield event
                            continue
                        if payload.get("type") == "session_start":
                            continue
                    yield event
                return

            if route["kind"] != "switch":
                yield f"data: {json.dumps(self._make_dispatch_step('error', 'routing', dispatch_message=route.get('error', '任务调度失败'), dispatch_kind='routing', display_slot='before_body', dispatch_id=f'dispatch-{session.session_id}-routing'), ensure_ascii=False)}\n\n"
                yield f"data: {json.dumps({'type': 'error', 'error': route['error']}, ensure_ascii=False)}\n\n"
                yield f"data: {json.dumps({'type': 'done', 'session_id': session.session_id}, ensure_ascii=False)}\n\n"
                return

            prior_agent_name = "coordinator_1"
            self._activate_profile_agent(
                session,
                route["target_agent"],
                user_goal=message,
            )
            timeline_event = {
                "kind": "agent_switched",
                "source": prior_agent_name,
                "target_agent": route["target_agent"],
                **({"reason": route["reason"]} if route.get("reason") else {}),
            }
            self._append_timeline_event(session, timeline_event)
            yield f"data: {json.dumps({'type': 'timeline_event', 'event': timeline_event}, ensure_ascii=False)}\n\n"
            yield f"data: {json.dumps(self._make_dispatch_step('completed', 'handoff', dispatch_target_agent=route['target_agent'], dispatch_kind='routing', display_slot='before_body', dispatch_id=f'dispatch-{session.session_id}-routing'), ensure_ascii=False)}\n\n"

            stream = self._stream_active_agent(
                session, model_message, pil_images, enable_thinking, turn_stamp=turn_stamp, **memory_kwargs,
            )
            async for event in stream:
                if event.startswith("data: "):
                    try:
                        payload = json.loads(event[6:])
                    except json.JSONDecodeError:
                        yield event
                        continue
                    if payload.get("type") == "session_start":
                        continue
                yield event
        finally:
            session.finish_run(run_scope_id)

    def _handle_stream_event(self, event, loop, queue):
        """处理 smolagents 流式事件"""
        # ToolCall from smolagents.memory
        from smolagents.memory import ToolCall as MemoryToolCall

        if isinstance(event, MemoryToolCall):
            loop.call_soon_threadsafe(
                queue.put_nowait,
                {
                    "type": "agent_step",
                    "step_type": "tool_call",
                    "name": event.name,
                    "input": self._safe_serialize(event.arguments),
                },
            )
            return

        # ChatMessageStreamDelta — 流式文本块
        if hasattr(event, "content") and event.content:
            loop.call_soon_threadsafe(
                queue.put_nowait,
                {
                    "type": "agent_step",
                    "step_type": "thought",
                    "content": event.content,
                },
            )

    def _emit_memory_steps(self, agent, loop, queue):
        """从 Agent 记忆中提取步骤信息并发送 SSE 事件"""
        for step in agent.memory.steps:
            if isinstance(step, AsyncToolResultStep):
                loop.call_soon_threadsafe(
                    queue.put_nowait,
                    {
                        "type": "agent_step",
                        "step_type": "observation",
                        "name": step.tool_name,
                        "content": step.content,
                    },
                )
                continue
            if isinstance(step, AgentMessageStep):
                continue
            if isinstance(step, ActionStep):
                # 发送思维过程
                if step.model_output and isinstance(step.model_output, str):
                    loop.call_soon_threadsafe(
                        queue.put_nowait,
                        {
                            "type": "agent_step",
                            "step_type": "thought",
                            "content": step.model_output,
                        },
                    )

                # 发送工具调用
                if step.tool_calls:
                    for tc in step.tool_calls:
                        loop.call_soon_threadsafe(
                            queue.put_nowait,
                            {
                                "type": "agent_step",
                                "step_type": "tool_call",
                                "name": tc.name,
                                "input": self._safe_serialize(tc.arguments),
                            },
                        )

                # 发送观察结果（跳过 final_answer 内部回执）
                if step.observations and not getattr(step, "is_final_answer", False):
                    loop.call_soon_threadsafe(
                        queue.put_nowait,
                        {
                            "type": "agent_step",
                            "step_type": "observation",
                            "content": step.observations,
                        },
                    )

    def _queue_timeline_message_event(
        self,
        loop,
        queue,
        session: AgentSession,
        *,
        kind: str,
        source: str,
        message_id: str,
        text: str | None = None,
        partial: bool | None = None,
        display: str | None = None,
        reasoning: bool | None = None,
    ) -> None:
        event = {
            "kind": kind,
            "source": source,
            "message_id": message_id,
        }
        if text is not None:
            event["text"] = text
        if partial is not None:
            event["partial"] = partial
        if display is not None:
            event["display"] = display
        if reasoning is not None:
            event["reasoning"] = reasoning
        self._append_timeline_event(session, event)
        loop.call_soon_threadsafe(
            queue.put_nowait,
            {"type": "timeline_event", "event": event},
        )

    async def run_sync(
        self,
        session_id: str | None,
        message: str,
        mode: str | None = None,
        images: list[str] | None = None,
        context_messages: list[Any] | None = None,
        enable_thinking: bool | None = None,
        enable_local_memory: bool = False,
        admission_stage: AgentRequestAdmissionStage | None = None,
        on_run_registered: Callable[
            [AgentRequestAdmissionStage, frozenset[str]], None
        ] | None = None,
        received_at: datetime | None = None,
    ) -> dict:
        """非流式运行 Agent，返回完整结果"""
        received_at = received_at or capture_receipt()
        if admission_stage is not None:
            if session_id is not None and session_id != admission_stage.session_id:
                raise RuntimeError("Agent admission session mismatch")
            session, run_scope_id = self._begin_staged_agent_request(
                admission_stage, mode, on_run_registered
            )
        else:
            session, run_scope_id = self._get_or_create_session_for_run(
                session_id, mode
            )
        try:
            turn_stamp = None if session.is_child_context else session.receipt_clock.register(received_at)
            self._omit_historical_tool_feedback(session)
            self._bootstrap_session_from_context_messages(
                session,
                context_messages,
                current_message=message,
            )
            pil_images = self._decode_request_images(images)
            historical_clears = (
                self._historical_local_memory_clears(session)
                if enable_local_memory and str(message or "").strip() and self._should_clear_historical_local_memory()
                else ()
            )
            historical_projections = {id(step): text for step, text in historical_clears} or None
            prepared_turn = await self._prepare_local_memory_turn(
                session, run_scope_id, message, pil_images, enable_thinking, enable_local_memory,
                historical_task_projections=historical_projections, turn_stamp=turn_stamp)
            model_message = prepared_turn.model_user_content
            if session.check_aborted() or run_abort_manager.is_aborted(run_scope_id):
                return {"session_id": session.session_id, "answer": "", "steps": [], "aborted": True}
            memory_turn = (self._stage_local_memory_turn(
                session, run_scope_id, prepared_turn, historical_clears=historical_clears)
                if enable_local_memory else None)
            memory_kwargs = {"memory_turn": memory_turn} if memory_turn is not None else {}

            def complete(result):
                if memory_turn is None or not memory_turn.accepted or memory_turn.event is None:
                    return result
                return {**result, "local_memory": {
                    key: value for key, value in memory_turn.event.items() if key != "kind"}}

            if not self._entry_uses_coordinator_routing(session):
                return complete(await self._sync_active_agent(
                    session, model_message, pil_images, enable_thinking, turn_stamp=turn_stamp, **memory_kwargs,
                ))

            route = self._run_coordinator_routing_pass(session, model_message, pil_images, **memory_kwargs)

            if route["kind"] == "final":
                committed = self._commit_direct_answer_to_shared_memory(
                    session, model_message, route["answer"], pil_images,
                    **({"native_turn": route["native_turn"]} if "native_turn" in route else {}),
                    **memory_kwargs,
                )
                if memory_turn is not None and not committed:
                    return {"session_id": session.session_id, "answer": "", "steps": [], "aborted": True}
                return complete({
                    "session_id": session.session_id,
                    "answer": route["answer"],
                    "steps": [],
                })

            if route["kind"] == "passthrough":
                return complete(await self._sync_active_agent(
                    session, model_message, pil_images, enable_thinking, turn_stamp=turn_stamp, **memory_kwargs,
                ))

            if route["kind"] == "aborted":
                return {"session_id": session.session_id, "answer": "", "steps": [], "aborted": True}

            if route["kind"] != "switch":
                return complete({
                    "session_id": session.session_id,
                    "answer": route["error"],
                    "steps": [],
                })

            prior_agent_name = "coordinator_1"
            self._activate_profile_agent(
                session,
                route["target_agent"],
                user_goal=message,
            )
            self._append_timeline_event(
                session,
                {
                    "kind": "agent_switched",
                    "source": prior_agent_name,
                    "target_agent": route["target_agent"],
                    **({"reason": route["reason"]} if route.get("reason") else {}),
                },
            )

            return complete(await self._sync_active_agent(
                session, model_message, pil_images, enable_thinking, turn_stamp=turn_stamp, **memory_kwargs,
            ))
        finally:
            session.finish_run(run_scope_id)

    def abort_session(self, session_id: str) -> bool:
        """中止指定会话的 Agent 执行

        Returns:
            bool: 是否成功中止
        """
        session = self.sessions.get(session_id)
        if session:
            self._cancel_mcp_scopes(session)
            session.abort()
            abort_manager.abort(session_id)
            session.abort_active_runs()
            active_mailbox = getattr(session, "_active_mailbox", None)
            if active_mailbox is not None:
                active_mailbox.close_for_stop()
            active_child_ep = getattr(
                session, "_active_child_mailbox_endpoint", None
            )
            if active_child_ep is not None:
                active_child_ep.inbox.wake()
            active_child_session_ids: list[str] = []
            captured_child_request_ids: list[str] = []
            with self._child_agent_lock:
                seen_child_session_ids: set[str] = set()
                for child_run in self.child_agent_runs.values():
                    if (
                        child_run.manager_session_id == session_id
                        and child_run.status not in CHILD_TERMINAL_STATUSES
                    ):
                        active_child_session_ids.append(child_run.child_run_id)
                        seen_child_session_ids.add(child_run.child_run_id)
                # Admission publishes the manager -> child mapping before it
                # publishes ChildAgentRun.  A stop can land in that narrow
                # window, so include mapped child shells that are already
                # running or have an active producer/request as well.
                mapped_child_session_ids = {
                    child_session_id
                    for (manager_id, _child_name), child_session_id in (
                        self.child_agent_sessions_by_key.items()
                    )
                    if manager_id == session_id
                }
                for child_session_id in mapped_child_session_ids:
                    if child_session_id in seen_child_session_ids:
                        continue
                    child_session = self.sessions.get(child_session_id)
                    if child_session is None:
                        continue
                    if not (
                        child_session.run_in_progress
                        or child_session.capture_active_run_scopes()
                        or child_session.event_hub.has_active_producer
                        or self.get_current_request_id(child_session_id)
                    ):
                        continue
                    active_child_session_ids.append(child_session_id)
                    seen_child_session_ids.add(child_session_id)
            for child_session_id in active_child_session_ids:
                child_session = self.sessions.get(child_session_id)
                if child_session is None:
                    continue
                self._cancel_mcp_scopes(child_session)
                child_session.abort()
                abort_manager.abort(child_session_id)
                child_session.abort_active_runs()
                child_ep = getattr(
                    child_session, "_active_child_mailbox_endpoint", None
                )
                if child_ep is not None:
                    child_ep.inbox.wake()
                child_request_id = self.get_current_request_id(child_session_id)
                if child_request_id:
                    captured_child_request_ids.append(child_request_id)
            if captured_child_request_ids:
                from ..llm_service import abort_request_by_id

                sglang_url = (
                    f"http://{self.config.sglang.host}:{self.config.sglang.port}"
                )
                for child_request_id in captured_child_request_ids:
                    try:
                        abort_request_by_id(
                            child_request_id,
                            sglang_url,
                            fallback_to_abort_all=False,
                        )
                    except Exception as exc:
                        logger.warning(
                            "Child targeted request abort failed session_id=%s request_id=%s: %s",
                            session_id,
                            child_request_id,
                            exc,
                        )
            logger.info(f"Session {session_id} 已标记为中止")
            return True
        return False

    def answer_now_session(self, session_id: str) -> bool:
        """请求立即返回当前累积的内容

        Returns:
            bool: 是否成功触发
        """
        session = self.sessions.get(session_id)
        if session:
            session.request_answer_now()
            active_mailbox = getattr(session, "_active_mailbox", None)
            if active_mailbox is not None:
                active_mailbox.close_for_stop()
            active_child_ep = getattr(
                session, "_active_child_mailbox_endpoint", None
            )
            if active_child_ep is not None:
                active_child_ep.inbox.wake()
            async_mgr = getattr(session.agent, "_active_async_tool_manager", None)
            if async_mgr is not None:
                async_mgr.inbox.wake()
            logger.info(f"Session {session_id} 已请求立即返回答案")
            return True
        return False

    @staticmethod
    def _safe_serialize(obj) -> str | dict | list:
        """安全序列化对象"""
        if isinstance(obj, (dict, list)):
            return obj
        if isinstance(obj, str):
            try:
                return json.loads(obj)
            except (json.JSONDecodeError, TypeError):
                return obj
        return str(obj)
