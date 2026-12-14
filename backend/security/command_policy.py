"""Structured policy decisions for argv and restricted shell commands.

This module is an application-level deny boundary, not a shell sandbox.  The
restricted-shell path deliberately accepts only a small, inspectable syntax
surface.  OS process isolation remains the responsibility of the later
ProcessSupervisor integration.
"""

from __future__ import annotations

import fnmatch
import math
import os
import posixpath
import re
import shlex
from pathlib import Path
from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence
from urllib.parse import unquote, urlsplit


@dataclass(frozen=True)
class CommandDecision:
    """A sanitized command-policy result safe to return to a caller."""

    allowed: bool
    mode: str
    reason_code: str | None = None
    display_reason: str | None = None


@dataclass(frozen=True)
class _Rule:
    pattern_text: str
    pattern: re.Pattern[str]
    reason_code: str
    display_reason: str
    mode: str
    builtin: bool = False


DEFAULT_ALLOWED_EXECUTABLES = (
    "ar",
    "awk",
    "basename",
    "bun",
    "bzcat",
    "cat",
    "cp",
    "curl",
    "cut",
    "date",
    "diff",
    "dirname",
    "dpkg-deb",
    "du",
    "echo",
    "env",
    "file",
    "find",
    "git",
    "grep",
    "head",
    "hexdump",
    "jq",
    "ls",
    "md5sum",
    "mkdir",
    "mv",
    "nm",
    "node",
    "npm",
    "npx",
    "objdump",
    "od",
    "pnpm",
    "printf",
    "pwd",
    "pytest",
    "python",
    "python3",
    "readelf",
    "readlink",
    "realpath",
    "rg",
    "sed",
    "sha256sum",
    "sleep",
    "sort",
    "stat",
    "strings",
    "tail",
    "tar",
    "test",
    "touch",
    "tr",
    "true",
    "uniq",
    "unzip",
    "uv",
    "wc",
    "wget",
    "which",
    "xxd",
    "xzcat",
    "yarn",
    "zcat",
    "zipinfo",
    "zstdcat",
)


_BUILTIN_EXECUTABLE_RULE_DEFINITIONS = (
    (r"\bsudo(?:\s|$)", r"sudo", "privilege_escalation", "privilege escalation is not allowed", "both"),
    (r"\b(?:doas|pkexec)(?:\s|$)", r"(?:doas|pkexec)", "privilege_escalation", "privilege escalation is not allowed", "both"),
    (r"\bsu(?:\s|$)", r"su", "privilege_escalation", "privilege escalation is not allowed", "both"),
    (r"\bmkfs(?:\.[A-Za-z0-9_-]+)?(?:\s|$)", r"mkfs(?:\.[a-z0-9_-]+)?", "filesystem_format", "filesystem formatting is not allowed", "both"),
    (r"\b(?:shutdown|reboot|poweroff|halt)(?:\s|$)", r"(?:shutdown|reboot|poweroff|halt)", "system_power_control", "system power control is not allowed", "both"),
    (r"\b(?:systemctl|service|init|telinit)(?:\s|$)", r"(?:systemctl|service|init|telinit)", "system_process_control", "system service control is not allowed", "both"),
    (r"\b(?:kill|pkill|killall)(?:\s|$)", r"(?:kill|pkill|killall)", "system_process_control", "system process control is not allowed", "both"),
)

_BUILTIN_TEXT_RULE_DEFINITIONS = (
    (r"(?:^|\s)(?:of=)?/dev/(?:sd|nvme|mmcblk|vd|xvd|loop)[^\s]*", "device_write", "direct device access is not allowed", "both"),
    (r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:", "fork_bomb", "fork bombs are not allowed", "shell"),
)


_SHELL_INTERPRETERS = frozenset({"bash", "dash", "fish", "ksh", "sh", "zsh"})
_PIPE_INTERPRETERS = _SHELL_INTERPRETERS | frozenset(
    {"bun", "lua", "node", "perl", "php", "python", "python2", "python3", "ruby"}
)
_SHELL_OPERATORS = frozenset({"|", "||", "&&", ";"})
_SHELL_PUNCTUATION = "|&;<>"
_SHELL_CONTROL_FLOW_KEYWORDS = frozenset(
    {
        "for",
        "while",
        "until",
        "if",
        "then",
        "elif",
        "else",
        "fi",
        "do",
        "done",
        "case",
        "esac",
        "select",
        "function",
        "{",
        "}",
        "[[",
        "]]",
        "((",
        "))",
    }
)
_DEV_NULL_REDIRECTION_RE = re.compile(r"(?:2|1|&)?>[ \t]*/dev/null(?=$|[ \t\n|&;<>])")
_DEV_NULL_REDIRECTION_FULL_RE = re.compile(r"^(?:2|1|&)?>[ \t]*/dev/null$")
_STRICT_HEREDOC_RE = re.compile(r"<<[ \t]*'([A-Za-z_][A-Za-z0-9_]*)'(?=$|[ \t\n|&;])")
_STRICT_HEREDOC_FULL_RE = re.compile(r"^<<[ \t]*'[A-Za-z_][A-Za-z0-9_]*'$")
_BINUTILS_EXECUTABLES = frozenset({"ar", "nm", "objdump", "readelf", "strings"})
_AR_VALUE_LONG_OPTIONS = frozenset({"--target", "--output", "--record-libdeps", "--plugin"})
_AR_OPERATION_CHARS = frozenset("dmpqrstxM")
_SAFE_DISPLAY_EXEC_RE = re.compile(r"[A-Za-z0-9._+-]+")
_SECRET_LIKE_EXEC_RE = re.compile(
    r"(?:secret|token|pass(?:wd|word)?|key|cred|auth|cookie|jwt)", re.IGNORECASE
)
_GLOB_CHARS = "*?[]"
_MAX_GLOB_CHECKS = 10_000
_DOCUMENT_COMMANDS = frozenset({"pandoc", "pdftoppm"})
_PANDOC_FORMATS = {"markdown", "markdown_strict", "commonmark", "gfm", "docx", "html", "html5", "plain", "rst"}
_PANDOC_VALUES = {
    "-f": _PANDOC_FORMATS, "--from": _PANDOC_FORMATS,
    "-t": _PANDOC_FORMATS, "--to": _PANDOC_FORMATS,
    "--track-changes": {"accept", "reject", "all"},
    "--wrap": {"auto", "none", "preserve"},
}
_PDFTOPPM_NUMERIC = {
    "-f", "-l", "-r", "-rx", "-ry", "-scale-to", "-scale-to-x", "-scale-to-y",
    "-x", "-y", "-W", "-H", "-sz",
}
_SHORT_PATH_OPTIONS = {
    "awk": "fiE",
    "cp": "t",
    "mv": "t",
    "curl": "boTDcKEz",
    "diff": "X",
    "file": "fm",
    "git": "C",
    "grep": "f",
    "hexdump": "f",
    "jq": "fL",
    "rg": "f",
    "sed": "f",
    "sort": "oT",
    "tar": "CfTX",
    "unzip": "d",
    "wget": "OaioP",
}
_SHORT_NON_PATH_VALUE_OPTIONS = {
    "awk": "Fve",
    "cp": "S",
    "mv": "S",
    "curl": "ACdFHemQrtuUwxXYy",
    "cut": "bcdf",
    "diff": "CDFGIUW",
    "dpkg-deb": "zZS",
    "file": "FeP",
    "git": "c",
    "grep": "ABCem",
    "hexdump": "nse",
    "nm": "tf",
    "objdump": "jmMb",
    "od": "AjNStw",
    "readelf": "xpRj",
    "rg": "ABCdegjmMrtT",
    "sed": "e",
    "sort": "ktS",
    "stat": "c",
    "strings": "ntesT",
    "tar": "b",
    "unzip": "P",
    "wget": "tTQUeB",
    "xxd": "slcgno",
}
_PROTECTED_ENVIRONMENT_OVERRIDES = frozenset(
    {
        "AGENT_GUI_LOGINCTL",
        "AGENT_GUI_SYSTEMCTL",
        "AGENT_GUI_RUNUSER",
        "AGENT_GUI_SETPRIV",
        "AGENT_GUI_SETSID",
        "AGENT_GUI_NOHUP",
        "AGENT_GUI_RUNTIME_ROOT",
        "AGENT_GUI_X11_SOCKET_DIR",
        "HOME",
        "NVM_DIR",
        "PATH",
        "PYTHONHOME",
        "PYTHONPATH",
        "PYTHONUSERBASE",
        "PYTHONBREAKPOINT",
        "UV_PROJECT_ENVIRONMENT",
        "VIRTUAL_ENV",
        "BASH_ENV",
        "ENV",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "LD_AUDIT",
        "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH",
        "GCONV_PATH",
        "LOCPATH",
        "HOSTALIASES",
        "NODE_OPTIONS",
        "PYTHONSTARTUP",
        "PYTHONINSPECT",
        "PERL5OPT",
        "RUBYOPT",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
        "GIT_EXEC_PATH",
        "GIT_EXTERNAL_DIFF",
        "GIT_SSH",
        "GIT_SSH_COMMAND",
        "GIT_PROXY_COMMAND",
        "GIT_TEMPLATE_DIR",
        "GIT_UPLOAD_PACK",
        "GIT_RECEIVE_PACK",
        "GIT_ASKPASS",
        "SSH_ASKPASS",
        # These programs can load extra options outside the inspected argv.
        "TAR_OPTIONS",
        "UNZIP",
        "UNZIPOPT",
        "ZIPINFO",
        "ZIPINFOOPT",
        "RIPGREP_CONFIG_PATH",
        "CDPATH",
        "IFS",
        "SHELLOPTS",
        "BASHOPTS",
        "PROMPT_COMMAND",
    }
)
_PROTECTED_ENVIRONMENT_PREFIXES = (
    "AGENT_GUI_",
    "AGENT_PLAYWRIGHT_",
    "LD_",
    "DYLD_",
    "BASH_FUNC_",
    "GIT_CONFIG_KEY_",
    "GIT_CONFIG_VALUE_",
)


def is_protected_environment_name(name: str | None) -> bool:
    return bool(name) and (
        name in _PROTECTED_ENVIRONMENT_OVERRIDES
        or name.startswith(_PROTECTED_ENVIRONMENT_PREFIXES)
    )


_is_protected_environment_override = is_protected_environment_name


class _ShellSyntaxError(ValueError):
    """Structured restricted-shell tokenization error."""

    def __init__(self, reason_code: str, display_reason: str) -> None:
        self.reason_code = reason_code
        self.display_reason = display_reason
        super().__init__(display_reason)


@dataclass(frozen=True)
class _ShellToken:
    text: str
    kind: str  # "word", "operator", or "redirection"
    has_unquoted_glob: bool = False
    has_dynamic_expansion: bool = False
    has_unquoted_tilde_prefix: bool = False


def _safe_display_executable(executable: str) -> str | None:
    if (
        not executable
        or "/" in executable
        or len(executable) > 32
        or _SAFE_DISPLAY_EXEC_RE.fullmatch(executable) is None
        or _SECRET_LIKE_EXEC_RE.search(executable) is not None
    ):
        return None
    return executable


class CommandPolicy:
    """Evaluate final command representations without executing them.

    Regex rules are one defense layer only.  Shell compatibility is separately
    constrained through tokenization and explicit syntax rejection; callers
    must not interpret an allowed decision as proof that arbitrary shell text
    is safe.
    """

    def evaluate_desktop_helper(self, argv, capability, *, configured_binary, owner_session_id):
        """Authorize only the deployment-configured private helper FD entrypoint."""
        from backend.security.capabilities import OperationCapability
        valid = (
            isinstance(capability, OperationCapability)
            and isinstance(configured_binary, str) and os.path.isabs(configured_binary)
            and '\x00' not in configured_binary
            and isinstance(argv, (tuple, list)) and len(argv) == 3
            and argv[0] == configured_binary and argv[1] == '--control-fd'
            and isinstance(argv[2], str) and len(argv[2]) <= 10
            and argv[2].isascii() and argv[2].isdigit()
            and 3 <= int(argv[2]) <= 2147483647
            and getattr(capability, 'session_id', None) == owner_session_id
            and isinstance(owner_session_id, str) and bool(owner_session_id)
            and getattr(capability, 'allow_desktop_capture', False) is True
        )
        return CommandDecision(bool(valid), 'desktop_helper',
            None if valid else 'desktop_helper_denied',
            None if valid else 'desktop helper authority or fixed arguments invalid')

    def __init__(
        self,
        *,
        command_mode: str = "restricted_shell",
        allowed_executables: Iterable[str] | None = None,
        command_cwd_allowlist: Sequence[str] = (),
        file_executables: Sequence[str] = (),
        file_roots: Sequence[str] = (),
        work_dir: str | None = None,
        shell_home: str | None = None,
        custom_blacklist: Sequence[Mapping[str, object]] | None = None,
        max_exec_timeout_seconds: float = 3600.0,
        max_output_bytes: int = 4_194_304,
    ) -> None:
        if not isinstance(command_mode, str) or command_mode not in {
            "argv",
            "restricted_shell",
        }:
            raise ValueError("command_mode must be 'argv' or 'restricted_shell'")
        self.command_mode = command_mode
        self.max_exec_timeout_seconds = self._positive_finite_number(
            max_exec_timeout_seconds, "max_exec_timeout_seconds", upper=86_400.0
        )
        if (
            isinstance(max_output_bytes, bool)
            or not isinstance(max_output_bytes, int)
            or max_output_bytes <= 0
            or max_output_bytes > 1_073_741_824
        ):
            raise ValueError("max_output_bytes must be a positive integer")
        self.max_output_bytes = max_output_bytes

        configured_executables = (
            DEFAULT_ALLOWED_EXECUTABLES
            if allowed_executables is None
            else tuple(allowed_executables)
        )
        if isinstance(allowed_executables, (str, bytes)):
            raise ValueError("allowed_executables must be a non-empty list")
        if not configured_executables:
            raise ValueError("allowed_executables must not be empty")
        normalized_executables: list[str] = []
        for executable in configured_executables:
            if (
                not isinstance(executable, str)
                or not executable.strip()
                or any(ch in executable for ch in "\x00\n\r*?$`|&;<>")
            ):
                raise ValueError(
                    "allowed_executables must contain explicit non-empty names or normalized absolute paths"
                )
            item = executable.strip()
            if "/" in item:
                if (
                    not os.path.isabs(item)
                    or ".." in Path(item).parts
                    or os.path.normpath(item) != item
                ):
                    raise ValueError(
                        "allowed_executables must contain explicit non-empty names or normalized absolute paths"
                    )
            elif any(ch.isspace() for ch in item):
                raise ValueError(
                    "allowed_executables must contain explicit non-empty names or normalized absolute paths"
                )
            normalized_executables.append(item)
        self.allowed_executables = frozenset(normalized_executables)
        if isinstance(command_cwd_allowlist, (str, bytes)) or not isinstance(
            command_cwd_allowlist, Sequence
        ):
            raise ValueError("command_cwd_allowlist must be a list of absolute directories")
        roots = []
        for root in command_cwd_allowlist:
            if (
                not isinstance(root, str)
                or not self._literal_absolute_directory(root)
                or os.path.realpath(root) == "/"
            ):
                raise ValueError("command_cwd_allowlist requires explicit absolute non-root directories")
            roots.append(os.path.normpath(root))
        self.command_cwd_allowlist = tuple(roots)
        if isinstance(file_executables, (str, bytes)) or not isinstance(file_executables, Sequence) or any(
            not isinstance(name, str) or not re.fullmatch(r"[\w.+-]+", name)
            for name in file_executables
        ):
            raise ValueError("command_file_executables must be a list of executable names")
        self.file_executables = frozenset(name.lower() for name in file_executables)
        self.file_roots = tuple(Path(root) for root in file_roots)
        self.work_dir = Path(work_dir).expanduser() if work_dir is not None else None
        self.shell_home = Path(shell_home) if shell_home is not None else None

        self._builtin_executable_rules = tuple(
            _Rule(
                pattern_text=legacy_pattern,
                pattern=re.compile(f"^(?:{executable_pattern})$", re.IGNORECASE | re.DOTALL),
                reason_code=reason_code,
                display_reason=display_reason,
                mode=mode,
                builtin=True,
            )
            for legacy_pattern, executable_pattern, reason_code, display_reason, mode
            in _BUILTIN_EXECUTABLE_RULE_DEFINITIONS
        )
        self._builtin_text_rules = tuple(
            _Rule(
                pattern_text=pattern,
                pattern=re.compile(pattern, re.IGNORECASE | re.DOTALL),
                reason_code=reason_code,
                display_reason=display_reason,
                mode=mode,
                builtin=True,
            )
            for pattern, reason_code, display_reason, mode in _BUILTIN_TEXT_RULE_DEFINITIONS
        )
        self._custom_rules, self._builtin_reason_overrides = self.merge_blacklist(
            custom_blacklist
        )

    @staticmethod
    def _positive_finite_number(
        value: object, name: str, *, upper: float | None = None
    ) -> float:
        if isinstance(value, bool):
            raise ValueError(f"{name} must be finite and positive")
        try:
            parsed = float(value)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"{name} must be finite and positive") from None
        if not math.isfinite(parsed) or parsed <= 0 or (upper is not None and parsed > upper):
            raise ValueError(f"{name} must be finite and positive")
        return parsed

    def merge_blacklist(
        self, configured: Sequence[Mapping[str, object]] | None
    ) -> tuple[tuple[_Rule, ...], dict[str, str]]:
        """Validate additive rules and optional built-in reason refinements."""
        if configured is None:
            return (), {}
        if isinstance(configured, (str, bytes)) or not isinstance(configured, Sequence):
            raise ValueError("command_blacklist must be a list of rule mappings")

        builtin_by_pattern = {
            rule.pattern_text: rule
            for rule in (*self._builtin_executable_rules, *self._builtin_text_rules)
        }
        custom_rules: list[_Rule] = []
        overrides: dict[str, str] = {}
        allowed_keys = {"pattern", "reason", "mode"}
        for index, item in enumerate(configured):
            if not isinstance(item, Mapping):
                raise ValueError(f"command_blacklist[{index}] must be a rule mapping")
            unknown_keys = set(item) - allowed_keys
            if unknown_keys:
                raise ValueError(f"command_blacklist[{index}] contains unsupported keys")
            pattern_text = item.get("pattern")
            reason = item.get("reason")
            mode = item.get("mode", "both")
            if not isinstance(pattern_text, str) or not pattern_text.strip():
                raise ValueError(f"command_blacklist[{index}].pattern must not be empty")
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError(f"command_blacklist[{index}].reason must not be empty")
            if mode not in {"argv", "shell", "both"}:
                raise ValueError(
                    f"command_blacklist[{index}].mode must be argv, shell, or both"
                )
            try:
                compiled = re.compile(pattern_text, re.IGNORECASE | re.DOTALL)
            except re.error as exc:
                raise ValueError(
                    f"command_blacklist[{index}].pattern is not a valid regular expression"
                ) from exc

            builtin = builtin_by_pattern.get(pattern_text)
            if builtin is not None and mode in {builtin.mode, "both"}:
                overrides[builtin.reason_code] = reason.strip()
                continue
            custom_rules.append(
                _Rule(
                    pattern_text=pattern_text,
                    pattern=compiled,
                    reason_code="custom_blacklist",
                    display_reason=reason.strip(),
                    mode=str(mode),
                )
            )
        return tuple(custom_rules), overrides

    @staticmethod
    def _allow(mode: str) -> CommandDecision:
        return CommandDecision(True, mode)

    def _deny(self, mode: str, reason_code: str, display_reason: str) -> CommandDecision:
        return CommandDecision(
            False,
            mode,
            reason_code,
            self._builtin_reason_overrides.get(reason_code, display_reason),
        )

    @staticmethod
    def _mode_matches(rule_mode: str, mode: str) -> bool:
        requested = "shell" if mode == "restricted_shell" else "argv"
        return rule_mode in {requested, "both"}

    def _match_builtin_executable_rules(
        self, executable_name: str, mode: str
    ) -> CommandDecision | None:
        for rule in self._builtin_executable_rules:
            if self._mode_matches(rule.mode, mode) and rule.pattern.fullmatch(
                executable_name
            ):
                return self._deny(mode, rule.reason_code, rule.display_reason)
        return None

    def _match_builtin_text_rules(
        self, rendered: str, mode: str
    ) -> CommandDecision | None:
        for rule in self._builtin_text_rules:
            if self._mode_matches(rule.mode, mode) and rule.pattern.search(rendered):
                return self._deny(mode, rule.reason_code, rule.display_reason)
        return None

    def _match_custom_rules(
        self, rendered: str, mode: str
    ) -> CommandDecision | None:
        for rule in self._custom_rules:
            if self._mode_matches(rule.mode, mode) and rule.pattern.search(rendered):
                return self._deny(mode, rule.reason_code, rule.display_reason)
        return None

    @staticmethod
    def _validate_argv(argv: Sequence[str]) -> tuple[str, ...] | None:
        if isinstance(argv, (str, bytes)) or not isinstance(argv, Sequence) or not argv:
            return None
        normalized = tuple(argv)
        if any(
            not isinstance(arg, str) or "\x00" in arg or (index == 0 and not arg)
            for index, arg in enumerate(normalized)
        ):
            return None
        return normalized

    @staticmethod
    def _root_target(value: str) -> bool:
        normalized = re.sub(r"/+", "/", value.strip())
        try:
            normalized = posixpath.normpath(normalized)
        except (TypeError, ValueError):
            return False
        return normalized in {"/", "/*"} or normalized.startswith("/{")

    def _semantic_argv_check(
        self,
        argv: tuple[str, ...],
        mode: str,
        *,
        work_dirs: tuple[Path, ...] = (),
        dynamic_shell: bool = False,
        arg_tokens: tuple[_ShellToken, ...] | None = None,
    ) -> CommandDecision | None:
        executable = os.path.basename(argv[0]).lower()
        args = argv[1:]

        if executable == "env":
            command_index: int | None = None
            index = 0
            while index < len(args):
                arg = args[index]
                if arg == "--":
                    command_index = index + 1
                    break
                if arg in {"-S", "--split-string"} or arg.startswith(
                    "--split-string="
                ):
                    return self._deny(
                        mode,
                        "env_command_string",
                        "env split-string execution is not supported",
                    )
                if arg in {"-C", "--chdir"} or arg.startswith("--chdir="):
                    return self._deny(
                        mode,
                        "cwd_override",
                        "command working directory cannot be overridden",
                    )
                if arg in {"-P", "--path"} or arg.startswith("--path="):
                    return self._deny(
                        mode,
                        "path_override",
                        "command executable path cannot be overridden",
                    )
                protected_name = None
                if arg in {"-u", "--unset"}:
                    if index + 1 >= len(args):
                        break
                    protected_name = args[index + 1]
                    index += 2
                elif arg.startswith("--unset="):
                    protected_name = arg.split("=", 1)[1]
                    index += 1
                else:
                    assignment = re.fullmatch(
                        r"([A-Za-z_][A-Za-z0-9_]*)=.*", arg, re.DOTALL
                    )
                    if assignment is not None:
                        protected_name = assignment.group(1)
                        index += 1
                    elif arg in {"-", "-i", "--ignore-environment", "-0", "--null"}:
                        index += 1
                    else:
                        command_index = index
                if is_protected_environment_name(protected_name):
                    return self._deny(
                        mode,
                        "protected_environment_override",
                        "runtime environment authority cannot be overridden",
                    )
                if command_index is not None:
                    break

            if arg_tokens is not None:
                prefix_tokens = (
                    arg_tokens[:command_index]
                    if command_index is not None
                    else arg_tokens
                )
                if any(
                    tok.has_unquoted_glob or tok.has_dynamic_expansion
                    for tok in prefix_tokens
                ):
                    return self._deny(
                        mode,
                        "dynamic_command_path",
                        "shell expansion is not supported in env options",
                    )

            if command_index is not None and command_index < len(args):
                nested = tuple(args[command_index:])
                nested_exec_token = (
                    arg_tokens[command_index] if arg_tokens is not None else None
                )
                nested_arg_tokens = (
                    arg_tokens[command_index + 1 :] if arg_tokens is not None else None
                )
                nested_executable = nested[0]
                resolved_nested_executable = (
                    self.expand_shell_tilde_path(nested_exec_token, self.shell_home)
                    if mode == "restricted_shell" and nested_exec_token is not None
                    else nested_executable
                )
                nested_name = os.path.basename(resolved_nested_executable).lower()
                nested_builtin_exec = self._match_builtin_executable_rules(
                    nested_name, mode
                )
                if nested_builtin_exec is not None:
                    return nested_builtin_exec
                resolved_nested = (resolved_nested_executable, *nested[1:])
                nested_rendered = shlex.join(resolved_nested)
                nested_builtin_text = self._match_builtin_text_rules(
                    nested_rendered, mode
                )
                if nested_builtin_text is not None:
                    return nested_builtin_text
                if (
                    "/" in resolved_nested_executable
                    and resolved_nested_executable not in self.allowed_executables
                ):
                    return self._deny(
                        mode,
                        "executable_path_not_allowed",
                        "env executable paths must be explicitly allowlisted",
                    )
                if mode == "restricted_shell" and nested_name in _SHELL_INTERPRETERS:
                    return self._deny(
                        mode,
                        "unsupported_shell_nesting",
                        "nested shell execution is not supported",
                    )
                if nested_exec_token is not None and (
                    nested_exec_token.has_unquoted_glob
                    or nested_exec_token.has_dynamic_expansion
                ):
                    return self._deny(
                        mode,
                        "executable_not_allowed",
                        "the env-wrapped executable is not in the configured allowlist",
                    )
                nested_semantic = self._semantic_argv_check(
                    resolved_nested,
                    mode,
                    work_dirs=work_dirs,
                    dynamic_shell=dynamic_shell,
                    arg_tokens=nested_arg_tokens,
                )
                if nested_semantic is not None:
                    return nested_semantic
                nested_custom = self._match_custom_rules(nested_rendered, mode)
                if nested_custom is not None:
                    return nested_custom
                if not self._executable_allowed(resolved_nested_executable):
                    safe_name = _safe_display_executable(resolved_nested_executable)
                    reason = (
                        f"env-wrapped executable '{safe_name}' is not in the configured allowlist"
                        if safe_name is not None
                        else "the env-wrapped executable is not in the configured allowlist"
                    )
                    return self._deny(mode, "executable_not_allowed", reason)

        if executable == "rm":
            recursive = any(
                arg == "--recursive"
                or (arg.startswith("-") and not arg.startswith("--") and "r" in arg[1:].lower())
                for arg in args
            )
            targets = [arg for arg in args if not arg.startswith("-")]
            if recursive and any(self._root_target(target) for target in targets):
                return self._deny(
                    mode, "recursive_root_delete", "recursive deletion of root is not allowed"
                )

        if executable == "chmod" and args:
            targets = [arg for arg in args[1:] if not arg.startswith("-")]
            mode_value = next((arg for arg in args if re.fullmatch(r"[0-7]{3,4}", arg)), None)
            if (
                mode_value
                and mode_value[-3] == "7"
                and any(self._root_target(target) for target in targets)
            ):
                return self._deny(
                    mode, "root_permission_change", "root permission expansion is not allowed"
                )
        if executable == "tar" and args:
            tar_value_options = _SHORT_PATH_OPTIONS["tar"] + _SHORT_NON_PATH_VALUE_OPTIONS["tar"]
            tar_external_long_options = (
                "--info-script",
                "--new-volume-script",
                "--rsh-command",
                "--rmt-command",
            )
            expect_value = False
            for arg_index, arg in enumerate(args):
                if expect_value:
                    expect_value = False
                    continue
                if arg == "--":
                    break
                if arg == "--use-compress-program" or arg.startswith("--use-compress-program="):
                    return self._deny(
                        mode,
                        "tar_compress_program_not_allowed",
                        "tar external compression program execution is not allowed",
                    )
                if arg in tar_external_long_options or any(
                    arg.startswith(f"{opt}=") for opt in tar_external_long_options
                ):
                    return self._deny(
                        mode,
                        "tar_external_program_not_allowed",
                        "tar external program execution is not allowed",
                    )
                if arg.startswith("--"):
                    continue
                if arg.startswith("-") and len(arg) > 1:
                    option_chars = arg[1:]
                elif arg_index == 0 and arg.isascii() and arg.isalpha():
                    option_chars = arg
                else:
                    continue
                for char_index, option in enumerate(option_chars):
                    if option == "I":
                        return self._deny(
                            mode,
                            "tar_compress_program_not_allowed",
                            "tar external compression program execution is not allowed",
                        )
                    if option == "F":
                        return self._deny(
                            mode,
                            "tar_external_program_not_allowed",
                            "tar external program execution is not allowed",
                        )
                    if option in tar_value_options:
                        if char_index + 1 >= len(option_chars):
                            expect_value = True
                        break

        if executable in _BINUTILS_EXECUTABLES and args:
            for arg in args:
                if arg == "--plugin" or arg.startswith("--plugin="):
                    return self._deny(
                        mode,
                        "binutils_plugin_not_allowed",
                        "binutils plugin loading is not allowed",
                    )
                if arg.startswith("@"):
                    return self._deny(
                        mode,
                        "binutils_response_file_not_allowed",
                        "binutils response files are not allowed",
                    )

        if executable == "ar" and args:
            idx = 0
            saw_operation = False
            checked_positional_key = False
            while idx < len(args):
                arg = args[idx]
                if arg == "--":
                    idx += 1
                    if not saw_operation and not checked_positional_key and idx < len(args):
                        op_key = args[idx]
                        stripped_key = op_key[1:] if op_key.startswith("-") else op_key
                        if "M" in stripped_key:
                            return self._deny(
                                mode,
                                "ar_mri_mode_not_allowed",
                                "ar MRI script mode is not allowed",
                            )
                        if "d" in stripped_key:
                            return self._deny(
                                mode,
                                "ar_delete_not_allowed",
                                "ar archive member deletion is not allowed",
                            )
                    break
                if arg.startswith("--"):
                    opt_name, sep, _ = arg.partition("=")
                    if not sep and opt_name in _AR_VALUE_LONG_OPTIONS:
                        idx += 2
                    else:
                        idx += 1
                    continue
                if arg.startswith("-") and len(arg) > 1:
                    stripped_key = arg[1:]
                    consumes_next = False
                    for pos, ch in enumerate(stripped_key):
                        if ch == "M":
                            return self._deny(
                                mode,
                                "ar_mri_mode_not_allowed",
                                "ar MRI script mode is not allowed",
                            )
                        if ch == "d":
                            return self._deny(
                                mode,
                                "ar_delete_not_allowed",
                                "ar archive member deletion is not allowed",
                            )
                        if ch == "l":
                            if pos + 1 >= len(stripped_key):
                                consumes_next = True
                            break
                        if ch in _AR_OPERATION_CHARS:
                            saw_operation = True
                    idx += 2 if consumes_next else 1
                    continue
                if not saw_operation and not checked_positional_key:
                    checked_positional_key = True
                    if "M" in arg:
                        return self._deny(
                            mode,
                            "ar_mri_mode_not_allowed",
                            "ar MRI script mode is not allowed",
                        )
                    if "d" in arg:
                        return self._deny(
                            mode,
                            "ar_delete_not_allowed",
                            "ar archive member deletion is not allowed",
                        )
                idx += 1

        # Enabling a converter in a custom allowlist must never skip its
        # argument checks, even if the file command list was left empty.
        if executable in self.file_executables or (
            executable in _DOCUMENT_COMMANDS and self._executable_allowed(argv[0])
        ):
            return self._check_file_arguments(
                executable,
                args,
                mode,
                work_dirs,
                dynamic_shell,
                arg_tokens=arg_tokens,
            )
        return None

    @staticmethod
    def _has_curl_file_operand(value: str) -> bool:
        if not value:
            return False
        if value.lower().startswith("file:"):
            return True
        form_value = value.split("=", 1)[-1]
        if form_value.startswith(("@", "<")):
            return True
        if "@" in value and not re.match(r"^[a-z][a-z0-9+.-]*://", value, re.IGNORECASE):
            return True
        return False

    @classmethod
    def _indexed_file_argument_candidates(cls, executable: str, args: tuple[str, ...]):
        """Find (arg_index, value) pairs for literal operands and option file values."""
        short_path_options = _SHORT_PATH_OPTIONS.get(executable, "")
        short_non_path_value_options = _SHORT_NON_PATH_VALUE_OPTIONS.get(executable, "")
        parse_options = True
        expect_path_value = False
        skip_non_path_values = 0
        expect_path_after_skip = False
        has_inline_program = False
        skipped_positional_program = False
        for arg_index, argument in enumerate(args):
            if skip_non_path_values > 0:
                skip_non_path_values -= 1
                if executable == "curl" and cls._has_curl_file_operand(argument):
                    yield arg_index, argument
                if skip_non_path_values == 0 and expect_path_after_skip:
                    expect_path_after_skip = False
                    expect_path_value = True
                continue
            if expect_path_value:
                expect_path_value = False
                if argument:
                    yield arg_index, argument
                continue
            if parse_options and argument == "--":
                parse_options = False
            elif parse_options and argument.startswith("--"):
                opt_name, separator, value = argument.partition("=")
                if (
                    (executable in {"grep", "rg"} and opt_name in {"--regexp", "--file"})
                    or (executable == "sed" and opt_name in {"--expression", "--file"})
                    or (executable == "awk" and opt_name in {"--source", "--file"})
                    or (executable == "jq" and opt_name == "--from-file")
                ):
                    has_inline_program = True
                if (
                    (executable in {"grep", "rg"} and opt_name == "--regexp")
                    or (executable == "grep" and opt_name in {"--include", "--exclude", "--exclude-dir"})
                    or (executable == "sed" and opt_name == "--expression")
                    or (executable == "awk" and opt_name == "--source")
                    or (executable == "dpkg-deb" and opt_name == "--showformat")
                    or (executable == "stat" and opt_name in {"--format", "--printf"})
                ):
                    if not separator:
                        skip_non_path_values = 1
                elif executable == "jq" and opt_name in {"--arg", "--argjson"}:
                    skip_non_path_values = 1 if separator else 2
                elif executable == "jq" and opt_name in {
                    "--rawfile",
                    "--slurpfile",
                    "--argfile",
                }:
                    if separator:
                        expect_path_value = True
                    else:
                        skip_non_path_values = 1
                        expect_path_after_skip = True
                elif (
                    (executable in {"grep", "rg", "sed", "awk"} and opt_name == "--file")
                    or (executable == "grep" and opt_name == "--exclude-from")
                    or (executable == "jq" and opt_name == "--from-file")
                ):
                    if separator:
                        if value:
                            yield arg_index, value
                    else:
                        expect_path_value = True
                elif separator and value:
                    yield arg_index, value
            elif parse_options and argument.startswith("-") and len(argument) > 1:
                if executable == "find" and "=" in argument:
                    _opt_name, _, val = argument.partition("=")
                    if val:
                        yield arg_index, val
                    continue
                for index, option in enumerate(argument[1:], start=1):
                    remainder = argument[index + 1 :]
                    if (
                        (executable in {"grep", "rg"} and option in {"e", "f"})
                        or (executable == "sed" and option in {"e", "f"})
                        or (executable == "awk" and option in {"e", "f", "E"})
                        or (executable == "jq" and option == "f")
                    ):
                        has_inline_program = True
                    if option in short_path_options:
                        if remainder:
                            yield arg_index, remainder
                        else:
                            expect_path_value = True
                        break
                    if option in short_non_path_value_options:
                        if remainder:
                            if executable == "curl" and cls._has_curl_file_operand(remainder):
                                yield arg_index, remainder
                        else:
                            skip_non_path_values = 1
                        break
                    if executable == "sed" and option == "i" and remainder:
                        break
                    if executable == "curl" and remainder and cls._has_curl_file_operand(remainder):
                        yield arg_index, remainder
                        break
            elif argument:
                if (
                    executable in {"grep", "rg", "sed", "awk", "jq"}
                    and not has_inline_program
                    and not skipped_positional_program
                ):
                    skipped_positional_program = True
                    continue
                yield arg_index, argument

    @classmethod
    def _file_argument_candidates(cls, executable: str, args: tuple[str, ...]):
        """Find literal operands and attached/separate short and long option file values."""
        for _arg_index, value in cls._indexed_file_argument_candidates(executable, args):
            yield value

    def _is_within_file_roots(self, resolved: Path) -> bool:
        return any(resolved.is_relative_to(root) for root in self.file_roots)

    @staticmethod
    def _has_glob_chars(value: str) -> bool:
        return any(ch in _GLOB_CHARS for ch in value)

    def _validate_bounded_glob(
        self, argument: str, work_dirs: tuple[Path, ...], mode: str
    ) -> CommandDecision | None:
        def deny_dynamic() -> CommandDecision:
            return self._deny(
                mode,
                "dynamic_command_path",
                "use literal paths or bounded globs inside allowed roots; quote search patterns and avoid shell variable or brace expansions",
            )

        def deny_path() -> CommandDecision:
            return self._deny(
                mode,
                "command_path_not_allowed",
                "file commands require literal paths or bounded globs inside the configured file operation roots",
            )

        if not work_dirs or not self.file_roots or not argument:
            return deny_path()
        if argument.startswith("-"):
            return deny_dynamic()
        if ".." in argument.split("/"):
            return deny_path()

        bare_relative_glob = False
        if argument.startswith("~"):
            if (
                mode != "restricted_shell"
                or self.shell_home is None
                or not argument.startswith("~/")
            ):
                return deny_path()
            rest_parts = argument[2:].split("/")
            first_glob_idx = next(
                (idx for idx, part in enumerate(rest_parts) if self._has_glob_chars(part)),
                None,
            )
            if first_glob_idx is None:
                return deny_dynamic()
            static_parts = [part for part in rest_parts[:first_glob_idx] if part]
            glob_parts = [part for part in rest_parts[first_glob_idx:] if part]
            base_dirs = [
                self.shell_home.joinpath(*static_parts) if static_parts else self.shell_home
            ]
        elif argument.startswith("/"):
            rest_parts = argument.lstrip("/").split("/")
            first_glob_idx = next(
                (idx for idx, part in enumerate(rest_parts) if self._has_glob_chars(part)),
                None,
            )
            if first_glob_idx is None:
                return deny_dynamic()
            static_parts = [part for part in rest_parts[:first_glob_idx] if part]
            glob_parts = [part for part in rest_parts[first_glob_idx:] if part]
            static_prefix = "/" + "/".join(static_parts) if static_parts else "/"
            base_dirs = [Path(static_prefix)]
        else:
            raw_parts = argument.split("/")
            first_glob_idx = next(
                (idx for idx, part in enumerate(raw_parts) if self._has_glob_chars(part)),
                None,
            )
            if first_glob_idx is None:
                return deny_dynamic()
            static_parts = [part for part in raw_parts[:first_glob_idx] if part]
            glob_parts = [part for part in raw_parts[first_glob_idx:] if part]
            static_prefix = "/".join(static_parts)
            bare_relative_glob = (
                not argument.startswith(("/", "./", "~/")) and not static_prefix
            )
            base_dirs = [
                cwd / static_prefix if static_prefix else cwd for cwd in work_dirs
            ]

        if not glob_parts:
            return deny_dynamic()

        visited = 0
        for base_dir in base_dirs:
            try:
                resolved_base = base_dir.resolve(strict=False)
            except (OSError, RuntimeError, ValueError):
                return deny_path()
            if not self._is_within_file_roots(resolved_base):
                return deny_path()
            try:
                if not (resolved_base.exists() and resolved_base.is_dir()):
                    continue
            except OSError:
                return deny_path()

            current_dirs: list[Path] = [resolved_base]
            for part_index, pat in enumerate(glob_parts):
                more_parts = part_index + 1 < len(glob_parts)
                next_dirs: list[Path] = []
                seen_next: set[Path] = set()
                has_glob = self._has_glob_chars(pat)

                for current_dir in current_dirs:
                    if not has_glob:
                        child = current_dir / pat
                        try:
                            if not os.path.lexists(child):
                                continue
                            visited += 1
                            if visited > _MAX_GLOB_CHECKS:
                                return deny_dynamic()
                            if child.is_symlink():
                                target = child.resolve(strict=False)
                                if not self._is_within_file_roots(target):
                                    return deny_path()
                                if (
                                    more_parts
                                    and target.is_dir()
                                    and target not in seen_next
                                ):
                                    seen_next.add(target)
                                    next_dirs.append(target)
                            elif more_parts and child.is_dir():
                                resolved_child = child.resolve(strict=False)
                                if not self._is_within_file_roots(resolved_child):
                                    return deny_path()
                                if resolved_child not in seen_next:
                                    seen_next.add(resolved_child)
                                    next_dirs.append(resolved_child)
                        except (OSError, RuntimeError, ValueError):
                            return deny_path()
                        continue

                    use_all_entries = "[^" in pat
                    allow_dotfiles = pat.startswith(".") or (
                        use_all_entries and pat.startswith((".", "["))
                    )
                    try:
                        with os.scandir(current_dir) as entries:
                            for entry in entries:
                                name = entry.name
                                if name.startswith(".") and not allow_dotfiles:
                                    continue
                                if not (
                                    use_all_entries
                                    or fnmatch.fnmatchcase(name, pat)
                                ):
                                    continue
                                visited += 1
                                if visited > _MAX_GLOB_CHECKS:
                                    return deny_dynamic()
                                if (
                                    part_index == 0
                                    and bare_relative_glob
                                    and name.startswith("-")
                                ):
                                    return deny_dynamic()
                                if entry.is_symlink():
                                    target = Path(entry.path).resolve(strict=False)
                                    if not self._is_within_file_roots(target):
                                        return deny_path()
                                    if (
                                        more_parts
                                        and target.is_dir()
                                        and target not in seen_next
                                    ):
                                        seen_next.add(target)
                                        next_dirs.append(target)
                                else:
                                    if more_parts and entry.is_dir(
                                        follow_symlinks=False
                                    ):
                                        entry_path = Path(entry.path)
                                        if entry_path not in seen_next:
                                            seen_next.add(entry_path)
                                            next_dirs.append(entry_path)
                    except (OSError, RuntimeError, ValueError):
                        return deny_path()

                current_dirs = next_dirs
                if not current_dirs:
                    break
        return None

    @staticmethod
    def _document_paths(executable: str, args: tuple[str, ...]) -> list[str] | None:
        """Recognize local conversions only. Unknown options may launch other programs
        or change which arguments are paths, so don't guess their arity.
        """
        paths = []
        remaining = iter(args)
        for arg in remaining:
            if not arg.startswith("-") or arg == "-":
                # Pandoc also accepts URLs and has special lua/server entry points.
                if executable == "pandoc" and arg in {"lua", "server"}:
                    return None
                paths.append(arg)
                continue
            if executable == "pdftoppm":
                if arg in _PDFTOPPM_NUMERIC:
                    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", next(remaining, "")):
                        return None
                elif arg not in {
                    "-v", "-h", "-help", "--help", "-q", "-progress", "-singlefile",
                    "-jpeg", "-png", "-gray", "-mono", "-tiff", "-o", "-e",
                    "-cropbox", "-hide-annotations", "-forcenum",
                }:
                    return None
                continue

            if arg in {"--version", "-v", "--help", "-h", "--sandbox", "--standalone", "-s", "--toc"}:
                continue
            if arg.startswith("--"):
                option, sep, value = arg.partition("=")
                if not sep:
                    value = next(remaining, "")
            else:
                option, value = arg[:2], arg[2:] or next(remaining, "")
            if option in {"-o", "--output", "--reference-doc"}:
                # PDF output implicitly launches a PDF engine even without --pdf-engine.
                if value.lower().endswith(".pdf"):
                    return None
                paths.append(value)
            elif value not in _PANDOC_VALUES.get(option, ()):
                return None
        if executable == "pdftoppm" and len(paths) > 2:
            return None
        if any(not path or re.match(r"^[a-zA-Z][\w+.-]*:", path) for path in paths):
            return None
        return paths

    def _check_file_arguments(
        self,
        executable: str,
        args: tuple[str, ...],
        mode: str,
        work_dirs: tuple[Path, ...],
        dynamic_shell: bool,
        arg_tokens: tuple[_ShellToken, ...] | None = None,
    ) -> CommandDecision | None:
        dynamic_reason = (
            "use literal paths or bounded globs inside allowed roots; "
            "quote search patterns and avoid shell variable or brace expansions"
        )
        if dynamic_shell or (
            arg_tokens is not None
            and any(token.has_dynamic_expansion for token in arg_tokens)
        ):
            return self._deny(mode, "dynamic_command_path", dynamic_reason)

        work_dirs = work_dirs or ((self.work_dir,) if self.work_dir is not None else ())
        if executable in _DOCUMENT_COMMANDS:
            # Shell expansion can turn one input into additional options or shift
            # the output prefix. Resolve only standalone, unquoted ~/ operands.
            if arg_tokens is not None:
                if any(token.has_unquoted_glob for token in arg_tokens):
                    return self._deny(mode, "dynamic_command_path", "use literal document paths")
                args = tuple(self.expand_shell_tilde_path(tok, self.shell_home) for tok in arg_tokens)
            operands = self._document_paths(executable, args)
            if operands is None:
                return self._deny(
                    mode, "unsupported_document_arguments",
                    "use local document paths and built-in formats, e.g. pandoc -t markdown file.docx "
                    "or pdftoppm -jpeg -r 80 file.pdf page",
                )
            if any(path.startswith("~") for path in operands):
                return self._deny(mode, "dynamic_command_path", "use absolute or relative document paths")
            if executable == "pdftoppm" and len(operands) == 2:
                # Poppler appends a page number and extension. Check existing
                # generated names too, including links to targets outside roots.
                prefix = operands[1]
                if self._has_glob_chars(prefix):
                    return self._deny(mode, "dynamic_command_path", "use a literal page prefix")
                suffix = ".*" if "-singlefile" in args else "-*.*"
                decision = self._validate_bounded_glob(prefix + suffix, work_dirs, mode)
                if decision is not None:
                    return decision
            indexed_candidates = list(enumerate(operands))
            arg_tokens = None
        else:
            indexed_candidates = list(self._indexed_file_argument_candidates(executable, args))
        candidate_indices = {arg_index for arg_index, _ in indexed_candidates}

        if arg_tokens is not None:
            for idx, token in enumerate(arg_tokens):
                if token.has_unquoted_glob and idx not in candidate_indices:
                    return self._deny(mode, "dynamic_command_path", dynamic_reason)

        if not work_dirs or not self.file_roots:
            return self._deny(
                mode,
                "command_path_not_allowed",
                "file commands require literal paths inside the configured file operation roots",
            )
        try:
            paths = list(work_dirs)
            for arg_index, raw_argument in indexed_candidates:
                # Bash leaves quoted or escaped ~/ literal. An option value
                # extracted from a larger token is not a standalone ~/ word either.
                if (
                    mode == "restricted_shell"
                    and (raw_argument == "~" or raw_argument.startswith("~/"))
                    and (arg_tokens is None or not arg_tokens[arg_index].has_unquoted_tilde_prefix)
                ):
                    return self._deny(
                        mode, "dynamic_command_path",
                        "use an absolute path or an unquoted ~/ prefix, e.g. ~/\"my file\"",
                    )
                is_unquoted_glob = (
                    mode == "restricted_shell"
                    and arg_tokens is not None
                    and arg_tokens[arg_index].has_unquoted_glob
                )
                if is_unquoted_glob:
                    if raw_argument != arg_tokens[arg_index].text:
                        return self._deny(mode, "dynamic_command_path", dynamic_reason)
                    if (
                        executable in {"curl", "wget"}
                        and raw_argument.lower().startswith("file:")
                    ) or (
                        executable == "curl"
                        and self._has_curl_file_operand(raw_argument)
                    ):
                        return self._deny(mode, "dynamic_command_path", dynamic_reason)
                    glob_decision = self._validate_bounded_glob(
                        raw_argument, work_dirs, mode
                    )
                    if glob_decision is not None:
                        return glob_decision
                    continue

                candidates = [raw_argument]
                if executable in {"curl", "wget"} and raw_argument.lower().startswith("file:"):
                    url = urlsplit(raw_argument)
                    if url.netloc.lower() not in {"", "localhost"} or not url.path.startswith("/"):
                        raise ValueError("unsupported file URL")
                    candidates = [unquote(url.path)]
                elif executable == "curl":
                    form_value = raw_argument.split("=", 1)[-1]
                    if form_value.startswith(("@", "<")):
                        candidates = [form_value[1:].split(";", 1)[0]]
                    elif "@" in raw_argument and not re.match(
                        r"^[a-z][a-z0-9+.-]*://", raw_argument, re.IGNORECASE
                    ):
                        candidates.append(raw_argument.split("@", 1)[1].split(";", 1)[0])
                for argument in candidates:
                    if not argument:
                        continue
                    if mode == "restricted_shell" and argument.startswith("~"):
                        if self.shell_home is None or (argument != "~" and not argument.startswith("~/")):
                            raise ValueError("unsupported home path")
                        paths.append(self.shell_home / argument[2:])
                    else:
                        paths.extend(cwd / argument for cwd in work_dirs)
            if all(
                self._is_within_file_roots(path.resolve(strict=False))
                for path in paths
            ):
                return None
        except (OSError, RuntimeError, ValueError):
            pass
        return self._deny(
            mode, "command_path_not_allowed",
            "file commands require literal paths inside the configured file operation roots",
        )

    @staticmethod
    def _has_shell_expansion(command: str) -> bool:
        """Recognize expansion syntax while leaving quoted search patterns literal."""
        quote = None
        escaped = False
        for char in command:
            if escaped:
                escaped = False
            elif char == "\\" and quote != "'":
                escaped = True
            elif char == quote:
                quote = None
            elif quote is None and char in {"'", '"'}:
                quote = char
            elif (char == "$" and quote != "'") or (quote is None and char in "*?[{}"):
                return True
        return False

    def _executable_allowed(self, executable: str) -> bool:
        if "/" in executable:
            return executable in self.allowed_executables or os.path.basename(
                executable
            ) in self.allowed_executables
        return executable in self.allowed_executables

    @staticmethod
    def _literal_absolute_directory(value: str) -> bool:
        return value.startswith("/") and not any(
            char in value for char in "\x00\n\r$`*?[]{}~\\"
        )

    def _evaluate_cd(self, argv: tuple[str, ...]) -> CommandDecision:
        """Allow only explicit directory changes; never infer cwd from shell state.

        This is admission checking, not filesystem isolation: a shell process
        still owns its cwd after validation, like other allowed executables.
        """
        mode = "restricted_shell"
        args = argv[1:]
        if args and args[0] == "--":
            args = args[1:]
        if len(args) != 1 or not self._literal_absolute_directory(args[0]):
            return self._deny(mode, "unsupported_cd", "cd requires one literal absolute directory")
        target = Path(args[0])
        try:
            # Reject links at every component, including '..' traversal before
            # normalization, so shell logical cwd cannot differ from validation.
            if any(part.is_symlink() for part in (target, *target.parents)):
                raise ValueError("symlink directory")
            resolved = target.resolve(strict=True)
            allowed = resolved.is_dir() and any(
                resolved.is_relative_to(Path(root))
                for root in self.command_cwd_allowlist
            )
        except (OSError, RuntimeError, ValueError):
            allowed = False
        if not allowed:
            return self._deny(mode, "cwd_not_allowed", "cd target is outside command_cwd_allowlist or is not an accessible directory")
        return self._allow(mode)

    def evaluate_argv(self, argv: Sequence[str]) -> CommandDecision:
        mode = "argv"
        normalized = self._validate_argv(argv)
        if normalized is None:
            return self._deny(mode, "invalid_argv", "argv must be a non-empty string sequence")

        matched = self._match_builtin_executable_rules(
            os.path.basename(normalized[0]).lower(), mode
        )
        if matched is not None:
            return matched
        rendered = shlex.join(normalized)
        matched = self._match_builtin_text_rules(rendered, mode)
        if matched is not None:
            return matched
        semantic = self._semantic_argv_check(normalized, mode)
        if semantic is not None:
            return semantic
        matched = self._match_custom_rules(rendered, mode)
        if matched is not None:
            return matched
        if not self._executable_allowed(normalized[0]):
            safe_name = _safe_display_executable(normalized[0])
            reason = (
                f"executable '{safe_name}' is not in the configured allowlist"
                if safe_name is not None
                else "the requested executable is not in the configured allowlist"
            )
            return self._deny(mode, "executable_not_allowed", reason)
        return self._allow(mode)

    @staticmethod
    def expand_shell_tilde_path(
        token: _ShellToken, shell_home: Path | None
    ) -> str:
        """Expand an unquoted leading ``~/`` using the trusted shell home."""
        if (
            shell_home is not None
            and token.has_unquoted_tilde_prefix
            and token.text.startswith("~/")
        ):
            home = str(shell_home).rstrip("/") or "/"
            return f"{home}{token.text[1:]}" if home != "/" else token.text[1:]
        return token.text

    @staticmethod
    def _tokenize_shell(command: str) -> list[_ShellToken]:
        tokens: list[_ShellToken] = []
        buf: list[str] = []
        in_word = False
        word_has_unquoted_glob = False
        word_has_dynamic_expansion = False
        word_has_unquoted_tilde_prefix = False
        heredoc_delim: str | None = None
        heredoc_closed = False
        saw_quoted_newline = False
        i = 0
        n = len(command)

        def flush_word() -> None:
            nonlocal in_word, word_has_unquoted_glob, word_has_dynamic_expansion, word_has_unquoted_tilde_prefix
            if in_word:
                tokens.append(
                    _ShellToken(
                        "".join(buf),
                        "word",
                        has_unquoted_glob=word_has_unquoted_glob,
                        has_dynamic_expansion=word_has_dynamic_expansion,
                        has_unquoted_tilde_prefix=word_has_unquoted_tilde_prefix,
                    )
                )
                buf.clear()
                in_word = False
                word_has_unquoted_glob = False
                word_has_dynamic_expansion = False
                word_has_unquoted_tilde_prefix = False

        while i < n:
            ch = command[i]
            if ch in (" ", "\t"):
                flush_word()
                i += 1
                continue
            if ch == "\r":
                raise _ShellSyntaxError("invalid_shell", "carriage returns are not supported")
            if ch == "\n":
                flush_word()
                if heredoc_delim is not None:
                    rest = command[i + 1 :]
                    if "\r" in rest:
                        raise _ShellSyntaxError(
                            "invalid_shell", "carriage returns are not supported"
                        )
                    lines = rest.split("\n")
                    close_idx = next(
                        (idx for idx, line in enumerate(lines) if line == heredoc_delim),
                        None,
                    )
                    if close_idx is None:
                        raise _ShellSyntaxError(
                            "invalid_shell",
                            "heredoc is missing its closing delimiter line",
                        )
                    if any(line.strip(" \t") for line in lines[close_idx + 1 :]):
                        raise _ShellSyntaxError(
                            "invalid_shell",
                            "commands after a heredoc closing delimiter are not supported",
                        )
                    heredoc_closed = True
                    break
                if tokens and any(c not in " \t\n" for c in command[i + 1 :]):
                    if any(
                        tok.kind == "operator" and ("<" in tok.text or ">" in tok.text)
                        for tok in tokens
                    ):
                        break
                    if all(c in " \t\n\r" for c in command[i + 1 :]):
                        raise _ShellSyntaxError(
                            "invalid_shell", "carriage returns are not supported"
                        )
                    raise _ShellSyntaxError(
                        "invalid_shell", "unquoted newlines are not supported"
                    )
                i += 1
                continue
            if not in_word and ch == "#":
                raise _ShellSyntaxError(
                    "invalid_shell", "unquoted shell comments are not supported"
                )
            if (
                not in_word
                and command.startswith("2>&1", i)
                and (i + 4 == n or command[i + 4] in " \t\n|&;<>")
            ):
                tokens.append(_ShellToken("2>&1", "redirection"))
                i += 4
                continue
            if not in_word:
                dev_null_match = _DEV_NULL_REDIRECTION_RE.match(command, i)
                if dev_null_match is not None:
                    tokens.append(_ShellToken(dev_null_match.group(0), "redirection"))
                    i += len(dev_null_match.group(0))
                    continue
            if command.startswith("<<", i) and not (
                in_word and "".join(buf).isascii() and "".join(buf).isdigit()
            ):
                heredoc_match = _STRICT_HEREDOC_RE.match(command, i)
                if heredoc_match is not None:
                    flush_word()
                    if saw_quoted_newline:
                        raise _ShellSyntaxError(
                            "invalid_shell",
                            "quoted newlines cannot be combined with a heredoc",
                        )
                    if heredoc_delim is not None:
                        raise _ShellSyntaxError(
                            "invalid_shell", "only a single quoted heredoc is supported"
                        )
                    heredoc_delim = heredoc_match.group(1)
                    tokens.append(_ShellToken(heredoc_match.group(0), "redirection"))
                    i += len(heredoc_match.group(0))
                    continue
            if command.startswith(("$(", "<(", ">("), i) or ch == "`":
                raise _ShellSyntaxError(
                    "unsupported_command_substitution",
                    "command and process substitution are not supported",
                )
            if command.startswith(("$'", '$"'), i):
                raise _ShellSyntaxError(
                    "invalid_shell", "ANSI-C and locale quoting are not supported"
                )
            if ch in _SHELL_PUNCTUATION:
                flush_word()
                j = i
                while j < n and command[j] in _SHELL_PUNCTUATION:
                    if command.startswith(("<(", ">("), j):
                        raise _ShellSyntaxError(
                            "unsupported_command_substitution",
                            "command and process substitution are not supported",
                        )
                    j += 1
                tokens.append(_ShellToken(command[i:j], "operator"))
                i = j
                continue
            if ch == "\\":
                if i + 1 >= n:
                    raise _ShellSyntaxError(
                        "invalid_shell", "shell quoting is malformed"
                    )
                if command[i + 1] in "\n\r":
                    raise _ShellSyntaxError(
                        "invalid_shell", "unquoted line continuations are not supported"
                    )
                in_word = True
                buf.append(command[i + 1])
                i += 2
                continue
            if ch == "'":
                in_word = True
                i += 1
                end = command.find("'", i)
                if end == -1:
                    raise _ShellSyntaxError(
                        "invalid_shell", "shell quoting is malformed"
                    )
                quoted_slice = command[i:end]
                if "\n" in quoted_slice:
                    saw_quoted_newline = True
                    if heredoc_delim is not None:
                        raise _ShellSyntaxError(
                            "invalid_shell",
                            "quoted newlines cannot be combined with a heredoc",
                        )
                buf.append(quoted_slice)
                i = end + 1
                continue
            if ch == '"':
                in_word = True
                i += 1
                closed = False
                while i < n:
                    dch = command[i]
                    if dch == '"':
                        i += 1
                        closed = True
                        break
                    if dch == "\\":
                        if i + 1 >= n:
                            raise _ShellSyntaxError(
                                "invalid_shell", "shell quoting is malformed"
                            )
                        nxt = command[i + 1]
                        if nxt == "\n":
                            saw_quoted_newline = True
                            if heredoc_delim is not None:
                                raise _ShellSyntaxError(
                                    "invalid_shell",
                                    "quoted newlines cannot be combined with a heredoc",
                                )
                            i += 2
                            continue
                        if nxt in ('"', "\\", "$", "`"):
                            buf.append(nxt)
                            i += 2
                            continue
                        buf.append("\\" + nxt)
                        i += 2
                        continue
                    if command.startswith("$(", i) or dch == "`":
                        raise _ShellSyntaxError(
                            "unsupported_command_substitution",
                            "command and process substitution are not supported",
                        )
                    # A final $ inside double quotes is literal (e.g. grep "name$").
                    if dch == "$" and not command.startswith('"', i + 1):
                        word_has_dynamic_expansion = True
                    elif dch == "\n":
                        saw_quoted_newline = True
                        if heredoc_delim is not None:
                            raise _ShellSyntaxError(
                                "invalid_shell",
                                "quoted newlines cannot be combined with a heredoc",
                            )
                    buf.append(dch)
                    i += 1
                if not closed:
                    raise _ShellSyntaxError(
                        "invalid_shell", "shell quoting is malformed"
                    )
                continue
            if not in_word and ch == "~" and (
                i + 1 == n or command[i + 1] in "/ \t\n|&;<>"
            ):
                word_has_unquoted_tilde_prefix = True
            in_word = True
            if ch in "${}":
                word_has_dynamic_expansion = True
            elif ch in _GLOB_CHARS:
                word_has_unquoted_glob = True
            buf.append(ch)
            i += 1

        flush_word()
        if heredoc_delim is not None and not heredoc_closed:
            raise _ShellSyntaxError(
                "invalid_shell", "heredoc is missing its closing delimiter line"
            )
        return tokens

    @staticmethod
    def _split_shell_token_objects(
        tokens: Sequence[_ShellToken],
    ) -> list[tuple[str | None, list[_ShellToken]]]:
        segments: list[tuple[str | None, list[_ShellToken]]] = []
        preceding_operator: str | None = None
        words: list[_ShellToken] = []
        has_any_token = False
        for token in tokens:
            if token.kind == "operator" and token.text in _SHELL_OPERATORS:
                if not has_any_token:
                    return []
                segments.append((preceding_operator, words))
                preceding_operator = token.text
                words = []
                has_any_token = False
            else:
                has_any_token = True
                if token.kind != "redirection":
                    words.append(token)
        if not has_any_token:
            return []
        segments.append((preceding_operator, words))
        return segments

    @classmethod
    def _split_shell_token_segments(
        cls,
        tokens: Sequence[_ShellToken],
    ) -> list[tuple[str | None, list[str]]]:
        return [
            (op, [token.text for token in words])
            for op, words in cls._split_shell_token_objects(tokens)
        ]

    @classmethod
    def _shell_tokens(cls, command: str) -> list[str]:
        return [token.text for token in cls._tokenize_shell(command)]

    @classmethod
    def _split_shell_segments(cls, tokens: Sequence[str]) -> tuple[list[list[str]], bool]:
        shell_tokens = [
            _ShellToken(
                token,
                "redirection"
                if (
                    token == "2>&1"
                    or _DEV_NULL_REDIRECTION_FULL_RE.fullmatch(token) is not None
                    or _STRICT_HEREDOC_FULL_RE.fullmatch(token) is not None
                )
                else ("operator" if token in _SHELL_OPERATORS else "word"),
            )
            for token in tokens
        ]
        segments = cls._split_shell_token_segments(shell_tokens)
        has_pipeline = any(op == "|" for op, _ in segments)
        return [words for _, words in segments], has_pipeline

    @staticmethod
    def _is_pipe_interpreter(name: str) -> bool:
        return name in _PIPE_INTERPRETERS or bool(
            re.fullmatch(r"python[23](?:\.\d+)?", name)
        )

    @staticmethod
    def _unwrap_env_executable(argv: tuple[str, ...]) -> str:
        current = tuple(argv)
        while current and os.path.basename(current[0]).lower() == "env":
            args = current[1:]
            index = 0
            command_index: int | None = None
            while index < len(args):
                arg = args[index]
                if arg == "--":
                    command_index = index + 1
                    break
                if arg in {"-u", "--unset"}:
                    if index + 1 >= len(args):
                        return ""
                    index += 2
                    continue
                if arg.startswith("--unset="):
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
                return ""
            current = tuple(args[command_index:])
        return os.path.basename(current[0]).lower() if current else ""

    @staticmethod
    def _segment_command_tokens(
        segment: Sequence[_ShellToken],
    ) -> tuple[_ShellToken, tuple[_ShellToken, ...]] | None:
        offset = 0
        while offset < len(segment) and re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]*=.*", segment[offset].text, re.DOTALL
        ):
            offset += 1
        if offset >= len(segment):
            return None
        return segment[offset], tuple(segment[offset:])

    @staticmethod
    def _segment_command(segment: Sequence[str]) -> tuple[str, tuple[str, ...]] | None:
        offset = 0
        while offset < len(segment) and re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]*=.*", segment[offset], re.DOTALL
        ):
            offset += 1
        if offset >= len(segment):
            return None
        return segment[offset], tuple(segment[offset:])

    @staticmethod
    def _has_leading_case_keyword(tokens: Sequence[_ShellToken]) -> bool:
        at_segment_start = True
        for tok in tokens:
            if tok.kind == "operator":
                at_segment_start = tok.text in _SHELL_OPERATORS
                continue
            if tok.kind == "redirection":
                continue
            if at_segment_start:
                if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tok.text, re.DOTALL):
                    continue
                if tok.text == "case":
                    return True
                at_segment_start = False
        return False

    def evaluate_shell(self, command: str) -> CommandDecision:
        mode = "restricted_shell"
        if self.command_mode != "restricted_shell":
            return self._deny(
                mode, "shell_mode_disabled", "shell compatibility mode is disabled"
            )
        if not isinstance(command, str) or not command.strip():
            return self._deny(mode, "invalid_shell", "shell command must be non-empty text")
        if "\x00" in command:
            return self._deny(
                mode, "invalid_shell", "shell command must not contain NUL bytes"
            )

        matched = self._match_builtin_text_rules(command, mode)
        if matched is not None:
            return matched

        try:
            tokens = self._tokenize_shell(command)
        except _ShellSyntaxError as exc:
            return self._deny(mode, exc.reason_code, exc.display_reason)
        if not tokens:
            return self._deny(mode, "invalid_shell", "shell command must be non-empty text")

        for token_idx, token in enumerate(tokens):
            if token.kind != "operator":
                continue
            if "<" in token.text or ">" in token.text:
                return self._deny(
                    mode,
                    "dangerous_redirection",
                    "redirection is not supported except 2>&1 and /dev/null sinks (e.g. 2>/dev/null); file redirections are not allowed",
                )
            if token.text == "&":
                return self._deny(
                    mode,
                    "unsupported_background",
                    "background execution is not supported",
                )
            if token.text not in _SHELL_OPERATORS:
                if token.text == ";;" and self._has_leading_case_keyword(
                    tokens[:token_idx]
                ):
                    return self._deny(
                        mode,
                        "unsupported_shell_control_flow",
                        "shell control-flow keyword 'case' is not supported; pass paths directly to the command or use python3",
                    )
                return self._deny(mode, "invalid_shell", "unsupported shell operator")

        segments = self._split_shell_token_objects(tokens)
        if not segments:
            return self._deny(mode, "invalid_shell", "shell operator placement is invalid")

        work_dirs = (self.work_dir,) if self.work_dir is not None else ()
        for preceding_operator, segment_tokens in segments:
            for token in segment_tokens:
                assignment = re.fullmatch(
                    r"([A-Za-z_][A-Za-z0-9_]*)=.*", token.text, re.DOTALL
                )
                if assignment is None:
                    break
                if is_protected_environment_name(assignment.group(1)):
                    return self._deny(
                        mode,
                        "protected_environment_override",
                        "runtime environment authority cannot be overridden",
                    )
            parsed = self._segment_command_tokens(segment_tokens)
            if parsed is None:
                return self._deny(mode, "invalid_shell", "shell command is missing an executable")
            exec_token, normalized_tokens = parsed
            executable = exec_token.text
            resolved_executable = self.expand_shell_tilde_path(
                exec_token, self.shell_home
            )
            normalized = (resolved_executable, *(tok.text for tok in normalized_tokens[1:]))
            arg_tokens = normalized_tokens[1:]
            executable_name = os.path.basename(resolved_executable).lower()
            if executable_name == "eval":
                return self._deny(mode, "unsupported_eval", "eval is not supported")
            if executable_name in {"source", "."}:
                return self._deny(mode, "unsupported_source", "source is not supported")
            matched = self._match_builtin_executable_rules(executable_name, mode)
            if matched is not None:
                return matched
            rendered = shlex.join(normalized)
            matched = self._match_builtin_text_rules(rendered, mode)
            if matched is not None:
                return matched
            if executable in _SHELL_CONTROL_FLOW_KEYWORDS:
                return self._deny(
                    mode,
                    "unsupported_shell_control_flow",
                    f"shell control-flow keyword '{executable}' is not supported; pass paths directly to the command or use python3",
                )
            if executable == "cd":
                decision = self._evaluate_cd(normalized)
                if not decision.allowed:
                    return decision
                work_dirs += (Path(normalized[-1]),)
                continue
            if "/" in resolved_executable and resolved_executable not in self.allowed_executables:
                return self._deny(
                    mode,
                    "executable_path_not_allowed",
                    "shell executable paths must be explicitly allowlisted",
                )
            if executable_name in _SHELL_INTERPRETERS:
                return self._deny(
                    mode,
                    "unsupported_shell_nesting",
                    "nested shell execution is not supported",
                )
            if exec_token.has_unquoted_glob or exec_token.has_dynamic_expansion:
                return self._deny(
                    mode,
                    "executable_not_allowed",
                    "the requested executable is not in the configured allowlist",
                )
            semantic = self._semantic_argv_check(
                normalized,
                mode,
                work_dirs=work_dirs,
                arg_tokens=arg_tokens,
            )
            if semantic is not None:
                return semantic
            matched = self._match_custom_rules(rendered, mode)
            if matched is not None:
                return matched
            if not self._executable_allowed(resolved_executable):
                safe_name = _safe_display_executable(resolved_executable)
                reason = (
                    f"executable '{safe_name}' is not in the configured allowlist"
                    if safe_name is not None
                    else "the requested executable is not in the configured allowlist"
                )
                return self._deny(mode, "executable_not_allowed", reason)
            if preceding_operator == "|" and self._is_pipe_interpreter(
                self._unwrap_env_executable(normalized)
            ):
                return self._deny(
                    mode,
                    "interpreter_pipeline",
                    "pipelines into interpreters are not supported",
                )

        matched = self._match_custom_rules(command, mode)
        if matched is not None:
            return matched
        return self._allow(mode)


__all__ = [
    "CommandDecision",
    "CommandPolicy",
    "DEFAULT_ALLOWED_EXECUTABLES",
    "is_protected_environment_name",
]
