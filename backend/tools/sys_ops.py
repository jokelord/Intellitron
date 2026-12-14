"""
系统命令执行工具 (System Operations)

提供受结构化 CommandPolicy 保护的命令执行功能。
普通命令使用受限 shell 兼容路径；浏览器命令使用独立 argv 参数边界。
"""

import math
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

from backend.security.command_policy import CommandDecision, CommandPolicy
from backend.security.capabilities import (
    CapabilityError,
    OperationCapability,
    require_capability,
)
from backend.security.environment_builder import (
    CommandRuntimeConfig,
    EnvironmentBuildError,
    EnvironmentBuilder,
)
from backend.security.path_policy import PathPolicy, PathPolicyError
from backend.security.process_supervisor import ProcessResult, ProcessSupervisor
from backend.computer_use.executable_protocol import (
    VisionDesktopCommandResult,
    VisionDesktopProtocolError,
    execute_vision_desktop_command,
    log_vision_desktop_rejection,
    public_protocol_error_detail,
)


_SHELL_BOUNDARY_TOKENS = frozenset({"&&", "||", ";", "|", "&"})


def _get_command_runtime(
    runtime_config: CommandRuntimeConfig | None = None,
    capability: OperationCapability | None = None,
) -> CommandRuntimeConfig:
    """Return only the session capability's immutable runtime snapshot."""
    bound = require_capability(capability, "command")
    return bound.command_runtime_config()


def _build_command_policy(
    runtime: CommandRuntimeConfig, capability: OperationCapability | None = None
) -> CommandPolicy:
    """Build policy from the same immutable snapshot used by the executor."""
    python_executables = tuple(
        str(path) for path in EnvironmentBuilder(runtime).resolve_python_executables()
    )
    return CommandPolicy(
        command_mode=runtime.command_mode,
        # Trust only the configured venv launcher (and canonical same-target
        # Python sibling launchers in its bin dir), not arbitrary Python paths
        # or the global interpreter behind a virtual-environment symlink.
        allowed_executables=(*runtime.allowed_executables, *python_executables),
        command_cwd_allowlist=runtime.command_cwd_allowlist,
        file_executables=capability.command_file_executables if capability else (),
        file_roots=capability.file_operation_roots if capability else (),
        work_dir=runtime.work_dir,
        shell_home=str(EnvironmentBuilder._trusted_home()),
        custom_blacklist=runtime.command_blacklist,
        max_exec_timeout_seconds=runtime.max_exec_timeout_seconds,
        max_output_bytes=runtime.max_output_bytes,
    )


def _normalize_browser_command(command: str) -> str:
    """将 browser_command 的简写统一展开为 playwright-cli 命令。"""
    stripped = command.strip()
    if not stripped:
        return "playwright-cli snapshot"

    if "playwright-cli" in stripped:
        return stripped

    if stripped.startswith("npx "):
        return stripped

    return f"playwright-cli {stripped}"


def _get_current_agent_session_id(session_id: str | None = None) -> str | None:
    """获取当前 agent 会话 ID，用于绑定外部工具会话。"""
    if session_id is not None:
        return session_id

    try:
        from backend.agent.agent_runner import current_session_context

        return current_session_context.get() or None
    except Exception:
        return None


def _unwrap_env_segment_argv(argv: tuple[str, ...]) -> tuple[str, ...]:
    """Unwrap leading `env` wrapper invocations to expose the wrapped command."""
    current = tuple(argv)
    while current and Path(current[0]).name.lower() == "env":
        args = current[1:]
        index = 0
        command_index: int | None = None
        while index < len(args):
            arg = args[index]
            if arg == "--":
                command_index = index + 1
                break
            if arg in {
                "-u",
                "--unset",
                "-C",
                "--chdir",
                "-P",
                "--path",
                "-S",
                "--split-string",
            }:
                index += 2
                continue
            if arg.startswith(
                ("--unset=", "--chdir=", "--path=", "--split-string=")
            ):
                index += 1
                continue
            if arg in {"-", "-i", "--ignore-environment", "-0", "--null"}:
                index += 1
                continue
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", arg, re.DOTALL):
                index += 1
                continue
            command_index = index
            break
        if command_index is None or command_index >= len(args):
            return ()
        current = tuple(args[command_index:])
    return current


def _validate_playwright_skill_session(
    command: str,
    bound: OperationCapability,
) -> bool:
    """Return whether to inject browser settings after checking the session.

    The launcher is a trusted ``exec_command`` executable, so its explicit
    session argument must not become a model-controlled escape hatch into a
    sibling session's live browser.  The read-only ``--probe-runtime``
    diagnostic is the sole no-session exception (and must be the sole
    argument).  Legacy ``playwright-cli`` commands do not match this path and
    are rejected by the public exec route.
    """
    if not isinstance(command, str):
        return False
    # These are exact paths already granted by the immutable capability. The
    # basename selects additional binding checks; it never grants execution.
    launchers = {
        executable for executable in bound.allowed_executables
        if Path(executable).is_absolute() and Path(executable).name == "playwright-browser"
    }
    if not launchers:
        return False

    try:
        tokens = CommandPolicy._tokenize_shell(command)
    except ValueError:
        return False
    if not tokens:
        return False

    try:
        trusted_home = EnvironmentBuilder._trusted_home()
    except EnvironmentBuildError:
        trusted_home = None

    def _resolved_text(tok) -> str:
        return CommandPolicy.expand_shell_tilde_path(tok, trusted_home)

    segments = CommandPolicy._split_shell_token_objects(tokens)
    if not segments:
        if any(token.kind == "word" and _resolved_text(token) in launchers for token in tokens):
            raise CapabilityError("invalid_browser_skill_invocation", "malformed shell command containing browser skill launcher")
        return False

    invocations: list[tuple[str, list[str]]] = []
    for _preceding_op, segment_tokens in segments:
        segment = [_resolved_text(tok) for tok in segment_tokens]
        parsed = CommandPolicy._segment_command(segment)
        unwrapped = _unwrap_env_segment_argv(parsed[1]) if parsed is not None else ()
        matched_in_segment = False
        if unwrapped and unwrapped[0] in launchers:
            wrapper = parsed[1][:-len(unwrapped)]
            if bound.playwright_profile_dir and any(
                arg in {"-", "-i", "--ignore-environment"} for arg in wrapper
            ):
                raise CapabilityError(
                    "invalid_browser_skill_invocation",
                    "browser launcher requires the configured environment",
                )
            invocations.append((unwrapped[0], list(unwrapped[1:])))
            matched_in_segment = True
        for index, token in enumerate(segment):
            if token in launchers:
                if matched_in_segment:
                    # Only skip the first occurrence that corresponds to unwrapped[0].
                    matched_in_segment = False
                    continue
                invocations.append((token, list(segment[index + 1 :])))

    if not invocations:
        return False

    if len(invocations) != 1:
        raise CapabilityError("invalid_browser_skill_invocation", "launcher must appear exactly once")

    _launcher, launcher_args = invocations[0]
    # Runtime probing only imports the pinned Python package and checks the
    # Chromium executable; it creates no browser context or session state, and
    # may bypass --session-id only when it is the sole argument.
    require_capability(bound, "browser")
    if launcher_args == ["--probe-runtime"]:
        return True
    session_values: list[str] = []
    index = 0
    while index < len(launcher_args):
        token = launcher_args[index]
        if token == "--session-id":
            if index + 1 >= len(launcher_args):
                raise CapabilityError("invalid_browser_skill_session", "--session-id requires a value")
            session_values.append(launcher_args[index + 1])
            index += 2
            continue
        if token.startswith("--session-id="):
            session_values.append(token.split("=", 1)[1])
        index += 1

    if len(session_values) != 1:
        raise CapabilityError("invalid_browser_skill_session", "exactly one bound --session-id is required")
    if session_values[0] != bound.session_id:
        raise CapabilityError("capability_session_mismatch", "browser skill session does not match the bound Agent session")
    return True


def _unwrap_playwright_bash_wrapper(command: str) -> str:
    """将错误套用到 playwright-cli 上的 GUI bash 模板还原为原始命令。

    某些提示词会要求 GUI 程序走后台包装模板，但这会让 playwright-cli
    丢失快照/refs 输出，只返回通用的 SUCCESS 文本，导致后续轮次无法继续
    基于 eXX 引用操作页面。检测到已知模板时，提取其中真正的
    playwright-cli / npx playwright-cli 命令并直接执行。
    """
    stripped = command.lstrip()
    if not stripped.startswith("bash -c ") or "playwright-cli" not in stripped:
        return command

    marker = " > /tmp/agent_cmd.log 2>&1 & PID=$!"
    marker_idx = command.find(marker)
    if marker_idx == -1:
        return command

    prefix = command[:marker_idx]
    match = re.search(
        r"((?:npx(?:\s+--no-install)?\s+)?playwright-cli\b.*)$",
        prefix,
    )
    if not match:
        return command

    return match.group(1).strip()


def _browser_shell_syntax_reason(command: str) -> str | None:
    """Reject shell-only syntax before parsing a browser command into argv."""
    if any(marker in command for marker in ("$(", "`", "\n", "\r")):
        return "unsupported_command_substitution"
    if ";" in command or "|" in command or re.search(r"(?:^|\s)[<>]|(?:^|\s)&(?:\s|$)", command):
        return "unsupported_browser_shell_syntax"
    return None


def _build_browser_argv(
    command: str,
    session_id: str | None = None,
    *,
    profile_dir: str | None = None,
) -> tuple[str, ...]:
    """Return the final user-dependent Playwright argv.

    The session token is validated with the same contract used by session and
    filesystem code, then inserted as its own argv element.  User-supplied
    session switches are rejected so a tool call cannot escape its bound
    browser profile/session.
    """
    normalized = _normalize_browser_command(_unwrap_playwright_bash_wrapper(command))
    syntax_reason = _browser_shell_syntax_reason(normalized)
    if syntax_reason:
        raise ValueError(syntax_reason)
    try:
        argv = shlex.split(normalized, posix=True)
    except ValueError as exc:
        raise ValueError("invalid_browser_command") from exc

    if not argv:
        argv = ["playwright-cli", "snapshot"]
    if argv[0] == "playwright-cli":
        cli_index = 0
    elif argv[0] == "npx" and len(argv) >= 2:
        cli_index = 2 if argv[1] == "--no-install" else 1
        if cli_index >= len(argv) or argv[cli_index] != "playwright-cli":
            raise ValueError("invalid_browser_command")
    else:
        raise ValueError("invalid_browser_command")

    browser_args = argv[cli_index + 1 :]
    if any(
        arg in {"-s", "--session"}
        or arg.startswith("-s=")
        or arg.startswith("--session=")
        for arg in browser_args
    ):
        raise ValueError("browser_session_override")

    resolved_session_id = _get_current_agent_session_id(session_id)
    if resolved_session_id is not None:
        PathPolicy.validate_session_id(resolved_session_id)
        argv[cli_index + 1 : cli_index + 1] = ["-s", resolved_session_id]

    action_index = cli_index + 1 + (2 if resolved_session_id is not None else 0)
    action = argv[action_index] if action_index < len(argv) else ""
    if action == "open":
        if not any(
            arg == "--browser" or arg.startswith("--browser=") for arg in argv
        ):
            argv.append("--browser=chromium")
        if "--headed" not in argv and "--headless" not in argv:
            argv.append("--headed")
        if not any(
            arg == "--profile" or arg.startswith("--profile=") for arg in argv
        ) and "--persistent" not in argv:
            if profile_dir:
                argv.append(f"--profile={profile_dir}")
            else:
                argv.append("--persistent")
    return tuple(argv)


def _annotate_playwright_output(command: str, output: str) -> str:
    """为 Playwright 结果补充对小模型更直接的操作提示。"""
    if not output or "playwright-cli" not in command:
        return output

    click_like = any(
        token in command
        for token in ("playwright-cli click", "playwright-cli dblclick")
    )
    if not click_like:
        return output

    tabs_idx = output.find("### Open tabs")
    page_idx = output.find("### Page")
    if tabs_idx == -1 or page_idx == -1 or page_idx <= tabs_idx:
        return output

    tabs_block = output[tabs_idx:page_idx]
    current_line = None
    other_tab_lines = []
    for raw_line in tabs_block.splitlines():
        line = raw_line.strip()
        if line.startswith("- ") and "(current)" in line:
            current_line = line
        elif line.startswith("- "):
            other_tab_lines.append(line)

    if current_line is None or not other_tab_lines:
        return output

    page_url_match = re.search(r"^- Page URL:\s*(.+)$", output, re.MULTILINE)
    page_url = page_url_match.group(1).strip() if page_url_match else ""
    current_url_match = re.search(r"\((https?://[^)]+)\)", current_line)
    current_tab_url = current_url_match.group(1).strip() if current_url_match else ""

    if page_url and current_tab_url and page_url != current_tab_url:
        return output

    new_tab_indices = []
    seen_urls = set()
    for line in other_tab_lines:
        index_match = re.match(r"-\s+(\d+):", line)
        url_match = re.search(r"\((https?://[^)]+)\)", line)
        if not index_match or not url_match:
            continue
        idx = index_match.group(1)
        url = url_match.group(1).strip()
        if current_tab_url and url == current_tab_url:
            continue
        if url in seen_urls:
            continue
        seen_urls.add(url)
        new_tab_indices.append(idx)

    if not new_tab_indices:
        return output

    hint = (
        "\n\n[提示]\n"
        "检测到点击后可能在新标签页打开了页面，但当前标签页仍停留在原门户页。"
        f" 请优先尝试 `playwright-cli tab-select {new_tab_indices[0]}` 切换到新标签页，"
        "必要时先执行 `playwright-cli tab-list` 确认标签索引；不要重复点击同一链接。"
    )
    return output + hint


def _format_policy_denial(decision: CommandDecision) -> str:
    reason_code = decision.reason_code or "policy_denied"
    display_reason = decision.display_reason or "command denied"
    return f"命令被安全策略阻断 [{reason_code}]: {display_reason}"


def _run_process(
    argv: tuple[str, ...] | list[str],
    *,
    timeout: float,
    check_abort: callable,
    env: dict[str, str],
    cwd: str,
    command_label: str,
    max_output_bytes: int,
    termination_grace_seconds: float,
) -> str:
    """Run an argv command through the shared process supervisor."""
    supervisor = ProcessSupervisor(
        max_output_bytes=max_output_bytes,
        termination_grace_seconds=termination_grace_seconds,
        popen_factory=subprocess.Popen,
    )
    result = supervisor.run_argv(
        argv,
        cwd=cwd,
        env=env,
        timeout=timeout,
        check_abort=check_abort,
    )
    return _format_process_result(result, timeout=timeout, command_label=command_label)


def _run_shell_compat_process(
    command: str,
    *,
    timeout: float,
    check_abort: callable,
    env: dict[str, str],
    cwd: str,
    command_label: str,
    max_output_bytes: int,
    termination_grace_seconds: float,
) -> str:
    """Run explicitly policy-approved compatibility text under supervision."""
    supervisor = ProcessSupervisor(
        max_output_bytes=max_output_bytes,
        termination_grace_seconds=termination_grace_seconds,
        popen_factory=subprocess.Popen,
    )
    result = supervisor.run_shell_compat(
        command,
        cwd=cwd,
        env=env,
        timeout=timeout,
        check_abort=check_abort,
    )
    return _format_process_result(result, timeout=timeout, command_label=command_label)


def _format_process_result(
    result: ProcessResult,
    *,
    timeout: float,
    command_label: str,
) -> str:
    """Translate structured lifecycle metadata to the existing tool response."""
    if result.aborted:
        return "命令已被用户中止"
    if result.timed_out:
        return f"命令执行超时 ({timeout:g} 秒)"

    output_parts = []
    if result.stdout:
        output_parts.append(result.stdout)
    if result.stderr:
        output_parts.append(f"[stderr]\n{result.stderr}")
    if result.truncated:
        output_parts.append("[输出已截断]")
    if result.returncode != 0:
        output_parts.append(f"[退出码: {result.returncode}]")
    return "\n".join(output_parts) if output_parts else "(无输出)"


def _looks_like_browser_command(command: str) -> bool:
    candidate = _unwrap_playwright_bash_wrapper(command).lstrip()
    return candidate.startswith(
        ("playwright-cli", "npx playwright-cli", "npx --no-install playwright-cli")
    )


def _looks_like_vision_desktop_command(command: object) -> bool:
    """Recognize only the reserved executable token before any shell path."""
    if not isinstance(command, str):
        return False
    candidate = command.lstrip()
    if not candidate.startswith("vision_desktop"):
        return False
    suffix = candidate[len("vision_desktop") : len("vision_desktop") + 1]
    return not suffix or suffix.isspace() or suffix in ";|&<>"


def _parse_argv_command(command: str) -> tuple[str, ...]:
    """Parse the public string adapter into exactly one argv command."""
    if not isinstance(command, str) or not command.strip() or "\x00" in command:
        raise ValueError("invalid_argv")
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars="|&;<>")
        lexer.whitespace_split = True
        lexer.commenters = ""
        argv = tuple(lexer)
    except ValueError as exc:
        raise ValueError("invalid_argv") from exc
    if not argv:
        raise ValueError("invalid_argv")
    if any(value in {"|", "||", "&", "&&", ";", "<", "<<", ">", ">>"} for value in argv):
        raise ValueError("unsupported_shell_syntax")
    return argv


def _execute_browser_command(
    command: str,
    *,
    timeout: float | None,
    check_abort: callable,
    session_id: str | None,
    runtime_config: CommandRuntimeConfig | None,
    capability: OperationCapability | None,
) -> str:
    try:
        if session_id is not None:
            PathPolicy.validate_session_id(session_id)
        bound = require_capability(capability, "browser")
        require_capability(bound, "session", session_id)
    except CapabilityError as exc:
        return f"命令被安全策略阻断 [{exc.code}]: {exc.message}"
    except PathPolicyError as exc:
        return f"命令被安全策略阻断 [{exc.code}]: {exc.message}"
    if check_abort and check_abort():
        return "命令已被用户中止"

    try:
        runtime = _get_command_runtime(runtime_config, bound)
        resolved_timeout = runtime.exec_timeout if timeout is None else timeout
        policy = _build_command_policy(runtime)
        if (
            isinstance(resolved_timeout, bool)
            or not isinstance(resolved_timeout, (int, float))
            or not math.isfinite(float(resolved_timeout))
            or resolved_timeout <= 0
            or resolved_timeout > policy.max_exec_timeout_seconds
        ):
            return "命令被安全策略阻断 [invalid_timeout]: timeout is outside the configured limit"
        builder = EnvironmentBuilder(runtime)
        browser_env = builder.playwright_environment()
        browser_argv = _build_browser_argv(
            command,
            session_id=session_id,
            profile_dir=browser_env.get("AGENT_PLAYWRIGHT_PROFILE_DIR"),
        )
        decision = policy.evaluate_argv(browser_argv)
        if not decision.allowed:
            return _format_policy_denial(decision)

        launch_plan = builder.build_argv(browser_argv)
        final_decision = policy.evaluate_argv(launch_plan.argv)
        if not final_decision.allowed:
            return _format_policy_denial(final_decision)
        output = _run_process(
            launch_plan.argv,
            timeout=float(resolved_timeout),
            check_abort=check_abort,
            env=launch_plan.env,
            cwd=launch_plan.cwd,
            command_label="playwright-cli",
            max_output_bytes=policy.max_output_bytes,
            termination_grace_seconds=runtime.termination_grace_seconds,
        )
        return _annotate_playwright_output(" ".join(browser_argv), output)
    except PathPolicyError as exc:
        return f"命令被安全策略阻断 [{exc.code}]: {exc.message}"
    except EnvironmentBuildError as exc:
        return f"命令被安全策略阻断 [{exc.code}]: {exc.message}"
    except ValueError as exc:
        reason_code = str(exc) if str(exc) else "invalid_browser_command"
        return f"命令被安全策略阻断 [{reason_code}]: browser command is invalid"
    except Exception as exc:
        return f"命令执行异常: {type(exc).__name__}: {exc}"


@dataclass(frozen=True)
class _PreparedExecCommand:
    """Validated execution plan shared by exec_command and preflight_exec_command."""

    mode: str
    command: str
    argv: tuple[str, ...] | None
    timeout: float
    env: dict[str, str]
    cwd: str
    max_output_bytes: int
    termination_grace_seconds: float


def _prepare_exec_command(
    command: str,
    *,
    timeout: float | None = None,
    check_abort: callable = None,
    session_id: str | None = None,
    runtime_config: CommandRuntimeConfig | None = None,
    capability: OperationCapability | None = None,
) -> _PreparedExecCommand | str:
    """Run all synchronous validation for a non-vision_desktop exec_command call."""
    try:
        if session_id is not None:
            PathPolicy.validate_session_id(session_id)
        bound = require_capability(capability, "command")
        require_capability(bound, "session", session_id)
        browser_skill = _validate_playwright_skill_session(command, bound)
    except CapabilityError as exc:
        return f"命令被安全策略阻断 [{exc.code}]: {exc.message}"
    except PathPolicyError as exc:
        return f"命令被安全策略阻断 [{exc.code}]: {exc.message}"

    if check_abort and check_abort():
        return "命令已被用户中止"

    if isinstance(command, str) and _looks_like_browser_command(command):
        # The Agent-facing path is now the pure Python skill launcher.  Keep
        # the old direct adapter below for legacy internal callers, but never
        # let a model command revive the npm CLI even if a custom allowlist
        # still contains its name.
        return (
            "命令被安全策略阻断 [legacy_browser_cli_disabled]: "
            "legacy playwright-cli is disabled; read the "
            "playwright-browser-skill and call its exact launcher with the "
            "bound --session-id"
        )

    try:
        runtime = _get_command_runtime(runtime_config, bound)
        resolved_timeout = runtime.exec_timeout if timeout is None else timeout
        policy = _build_command_policy(runtime, bound)
        if (
            isinstance(resolved_timeout, bool)
            or not isinstance(resolved_timeout, (int, float))
            or not math.isfinite(float(resolved_timeout))
            or resolved_timeout <= 0
            or resolved_timeout > policy.max_exec_timeout_seconds
        ):
            return "命令被安全策略阻断 [invalid_timeout]: timeout is outside the configured limit"
        environment_builder = EnvironmentBuilder(runtime)
        if runtime.command_mode == "argv":
            argv = _parse_argv_command(command)
            decision = policy.evaluate_argv(argv)
            if not decision.allowed:
                return _format_policy_denial(decision)
            launch_plan = environment_builder.build_argv(argv)
            final_decision = policy.evaluate_argv(launch_plan.argv)
            if not final_decision.allowed:
                return _format_policy_denial(final_decision)
            return _PreparedExecCommand(
                mode="argv",
                command=command,
                argv=launch_plan.argv,
                timeout=float(resolved_timeout),
                env=launch_plan.env,
                cwd=launch_plan.cwd,
                max_output_bytes=policy.max_output_bytes,
                termination_grace_seconds=runtime.termination_grace_seconds,
            )

        decision = policy.evaluate_shell(command)
        if not decision.allowed:
            return _format_policy_denial(decision)
        execution_environment = environment_builder.build_shell_compat()
        if browser_skill:
            execution_environment.env.update(environment_builder.playwright_environment())
        return _PreparedExecCommand(
            mode="shell_compat",
            command=command,
            argv=None,
            timeout=float(resolved_timeout),
            env=execution_environment.env,
            cwd=execution_environment.cwd,
            max_output_bytes=policy.max_output_bytes,
            termination_grace_seconds=runtime.termination_grace_seconds,
        )
    except EnvironmentBuildError as exc:
        return f"命令被安全策略阻断 [{exc.code}]: {exc.message}"
    except ValueError as exc:
        reason_code = str(exc) if str(exc) else "invalid_command"
        return f"命令被安全策略阻断 [{reason_code}]: command is invalid"
    except Exception as exc:
        return f"命令执行异常: {type(exc).__name__}: {exc}"


def preflight_exec_command(
    command: str,
    timeout: float | None = None,
    check_abort: callable = None,
    session_id: str | None = None,
    runtime_config: CommandRuntimeConfig | None = None,
    capability: OperationCapability | None = None,
) -> str | None:
    """Validate an exec_command invocation synchronously before background execution.

    Returns ``None`` when the command passes all capability, session, timeout,
    policy, and environment checks, or the exact error/denial string otherwise.
    """
    prepared = _prepare_exec_command(
        command,
        timeout=timeout,
        check_abort=check_abort,
        session_id=session_id,
        runtime_config=runtime_config,
        capability=capability,
    )
    return prepared if isinstance(prepared, str) else None


def exec_command(
    command: str,
    timeout: float | None = None,
    check_abort: callable = None,
    session_id: str | None = None,
    runtime_config: CommandRuntimeConfig | None = None,
    capability: OperationCapability | None = None,
) -> str | VisionDesktopCommandResult:
    """
    执行 shell 命令，受黑名单安全保护。

    Args:
        command: 要执行的 shell 命令
        timeout: 超时时间（秒），防止死循环卡死
        check_abort: 可选的中止检查回调，返回 True 表示已被中止
        session_id: 可选的 agent 会话 ID，用于在线程切换后仍绑定同一个浏览器 skill session
        runtime_config: 后端注入的已解析命令运行时配置，不向模型暴露
        capability: 后端注入的不可变 session capability，不向模型暴露

    Returns:
        命令输出结果（stdout + stderr），或安全阻断/错误信息
    """
    if _looks_like_vision_desktop_command(command):
        try:
            if session_id is not None:
                PathPolicy.validate_session_id(session_id)
            bound = require_capability(capability, "command")
            require_capability(bound, "session", session_id)
            _validate_playwright_skill_session(command, bound)
        except CapabilityError as exc:
            log_vision_desktop_rejection(session_id=session_id, code=exc.code)
            return VisionDesktopCommandResult("REJECTED", f"vision_desktop rejected [{exc.code}]: required capability or session binding is missing")
        except PathPolicyError as exc:
            log_vision_desktop_rejection(session_id=session_id, code=exc.code)
            return VisionDesktopCommandResult("REJECTED", f"vision_desktop rejected [{exc.code}]: invalid session binding")

        if check_abort and check_abort():
            return "命令已被用户中止"

        try:
            return execute_vision_desktop_command(
                command,
                session_id=bound.session_id,
                capability=bound,
                check_abort=check_abort,
            )
        except VisionDesktopProtocolError as exc:
            return VisionDesktopCommandResult(
                state="REJECTED",
                text=f"vision_desktop rejected [{exc.code}]: {public_protocol_error_detail(exc)}",
            )

    prepared = _prepare_exec_command(
        command,
        timeout=timeout,
        check_abort=check_abort,
        session_id=session_id,
        runtime_config=runtime_config,
        capability=capability,
    )
    if isinstance(prepared, str):
        return prepared

    try:
        if prepared.mode == "argv":
            assert prepared.argv is not None
            return _run_process(
                prepared.argv,
                timeout=prepared.timeout,
                check_abort=check_abort,
                env=prepared.env,
                cwd=prepared.cwd,
                command_label=prepared.command,
                max_output_bytes=prepared.max_output_bytes,
                termination_grace_seconds=prepared.termination_grace_seconds,
            )

        return _run_shell_compat_process(
            prepared.command,
            timeout=prepared.timeout,
            check_abort=check_abort,
            env=prepared.env,
            cwd=prepared.cwd,
            command_label=prepared.command,
            max_output_bytes=prepared.max_output_bytes,
            termination_grace_seconds=prepared.termination_grace_seconds,
        )
    except EnvironmentBuildError as exc:
        return f"命令被安全策略阻断 [{exc.code}]: {exc.message}"
    except ValueError as exc:
        reason_code = str(exc) if str(exc) else "invalid_command"
        return f"命令被安全策略阻断 [{reason_code}]: command is invalid"
    except Exception as exc:
        return f"命令执行异常: {type(exc).__name__}: {exc}"


def browser_command(
    command: str,
    timeout: float | None = None,
    check_abort: callable = None,
    session_id: str | None = None,
    runtime_config: CommandRuntimeConfig | None = None,
    capability: OperationCapability | None = None,
) -> str:
    """Legacy direct browser-command adapter.

    This function remains for compatibility with older internal callers and
    tests, but it is deliberately not registered in the Agent tool catalog.
    New Agent browser automation must use the pure Playwright skill launcher.

    Args:
        command: 浏览器命令简写，如 `snapshot`、`click e58`、`open https://example.com`
        timeout: 超时时间（秒）
        check_abort: 可选的中止检查回调
        session_id: 可选的 agent 会话 ID
        runtime_config: 后端注入的已解析命令运行时配置，不向模型暴露
        capability: 后端注入的不可变 session capability，不向模型暴露

    Returns:
        Playwright CLI 输出结果
    """
    return _execute_browser_command(
        command,
        timeout=timeout,
        check_abort=check_abort,
        session_id=session_id,
        runtime_config=runtime_config,
        capability=capability,
    )


_CHECK_PROCESS_MAX_OUTPUT_CHARS = 65_536
_CHECK_PROCESS_MAX_LINES = 200


def check_process(
    name: str,
    capability: OperationCapability | None = None,
) -> str:
    """
    查询正在运行的进程（只读，不修改任何进程）。

    Args:
        name: 进程名称或关键词，用于 pgrep -af 匹配
        capability: 后端注入的会话 capability，不向模型暴露

    Returns:
        匹配到的进程列表，或"未找到"提示
    """
    try:
        bound = require_capability(capability, "check_process")
        if not isinstance(name, str) or not name.strip() or "\x00" in name:
            return "进程查询失败: 进程匹配名称不能为空"
        result = subprocess.run(
            ["pgrep", "-af", "--", name],
            capture_output=True,
            text=True,
            timeout=10,
        )
        lines = [
            line
            for line in result.stdout.strip().splitlines()
            if "pgrep" not in line  # 排除 pgrep 自身
        ]
        if not lines:
            return f"未找到匹配 '{name}' 的运行中进程"

        total_count = len(lines)
        max_chars = min(
            int(getattr(bound, "max_output_bytes", _CHECK_PROCESS_MAX_OUTPUT_CHARS) or _CHECK_PROCESS_MAX_OUTPUT_CHARS),
            _CHECK_PROCESS_MAX_OUTPUT_CHARS,
        )
        truncated = total_count > _CHECK_PROCESS_MAX_LINES
        shown_lines = lines[:_CHECK_PROCESS_MAX_LINES]
        header = f"找到 {total_count} 个匹配进程:\n"
        body = "\n".join(shown_lines)
        output = header + body
        if len(output) > max_chars:
            output = output[:max(len(header), max_chars)]
            truncated = True
        if truncated:
            output = output.rstrip() + "\n[输出已截断]"
        return output
    except Exception as e:
        return f"进程查询异常: {type(e).__name__}: {e}"
