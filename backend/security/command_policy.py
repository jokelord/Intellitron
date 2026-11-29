"""Structured policy decisions for argv and restricted shell commands.

This module is an application-level deny boundary, not a shell sandbox.  The
restricted-shell path deliberately accepts only a small, inspectable syntax
surface.  OS process isolation remains the responsibility of the later
ProcessSupervisor integration.
"""

from __future__ import annotations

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
    "awk",
    "bun",
    "cat",
    "cp",
    "curl",
    "cut",
    "date",
    "diff",
    "du",
    "echo",
    "env",
    "find",
    "git",
    "grep",
    "head",
    "ls",
    "mkdir",
    "mv",
    "node",
    "npm",
    "npx",
    "pnpm",
    "printf",
    "pwd",
    "pytest",
    "python",
    "python3",
    "rg",
    "sed",
    "sleep",
    "sort",
    "tail",
    "tar",
    "test",
    "touch",
    "tr",
    "true",
    "uniq",
    "uv",
    "wc",
    "wget",
    "which",
    "yarn",
)


_BUILTIN_RULE_DEFINITIONS = (
    (r"\bsudo(?:\s|$)", "privilege_escalation", "privilege escalation is not allowed", "both"),
    (r"\b(?:doas|pkexec)(?:\s|$)", "privilege_escalation", "privilege escalation is not allowed", "both"),
    (r"\bsu(?:\s|$)", "privilege_escalation", "privilege escalation is not allowed", "both"),
    (r"\bmkfs(?:\.[A-Za-z0-9_-]+)?(?:\s|$)", "filesystem_format", "filesystem formatting is not allowed", "both"),
    (r"\b(?:shutdown|reboot|poweroff|halt)(?:\s|$)", "system_power_control", "system power control is not allowed", "both"),
    (r"\b(?:systemctl|service|init|telinit)(?:\s|$)", "system_process_control", "system service control is not allowed", "both"),
    (r"\b(?:kill|pkill|killall)(?:\s|$)", "system_process_control", "system process control is not allowed", "both"),
    (r"(?:^|\s)(?:of=)?/dev/(?:sd|nvme|mmcblk|vd|xvd|loop)[^\s]*", "device_write", "direct device access is not allowed", "both"),
    (r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:", "fork_bomb", "fork bombs are not allowed", "shell"),
)


_SHELL_INTERPRETERS = frozenset({"bash", "dash", "fish", "ksh", "sh", "zsh"})
_PIPE_INTERPRETERS = _SHELL_INTERPRETERS | frozenset(
    {"lua", "node", "perl", "php", "python", "python2", "python3", "ruby"}
)
_SHELL_OPERATORS = frozenset({"|", "||", "&&", ";"})
_SHELL_PUNCTUATION = "|&;<>"
_SHORT_PATH_OPTIONS = {
    "awk": "fiE",
    "cp": "t",
    "mv": "t",
    "curl": "boTDcKEz",
    "diff": "X",
    "git": "C",
    "grep": "f",
    "rg": "f",
    "sed": "f",
    "sort": "oT",
    "tar": "CfTX",
    "wget": "OaioP",
}
_SHORT_NON_PATH_VALUE_OPTIONS = {
    "awk": "Fv",
    "cp": "S",
    "mv": "S",
    "curl": "ACdFHemQrtuUwxXYy",
    "diff": "CDFGIUW",
    "git": "c",
    "grep": "ABCem",
    "rg": "ABCdegjmMrtT",
    "sed": "e",
    "sort": "ktS",
    "tar": "b",
    "wget": "tTQUeB",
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
        "UV_PROJECT_ENVIRONMENT",
        "VIRTUAL_ENV",
        "BASH_ENV",
        "ENV",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "LD_AUDIT",
        "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH",
        "NODE_OPTIONS",
        "PYTHONSTARTUP",
        "PYTHONINSPECT",
        "PERL5OPT",
        "RUBYOPT",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_SSH_COMMAND",
        "GIT_ASKPASS",
        "SSH_ASKPASS",
        "CDPATH",
        "IFS",
        "SHELLOPTS",
        "BASHOPTS",
        "PROMPT_COMMAND",
    }
)


def _is_protected_environment_override(name: str | None) -> bool:
    return bool(name) and (
        name in _PROTECTED_ENVIRONMENT_OVERRIDES or name.startswith("AGENT_GUI_")
    )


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
                or "\x00" in executable
                or executable.strip() == "*"
            ):
                raise ValueError("allowed_executables must contain explicit non-empty names")
            normalized_executables.append(executable.strip())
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

        self._builtin_rules = tuple(
            _Rule(
                pattern_text=pattern,
                pattern=re.compile(pattern, re.IGNORECASE),
                reason_code=reason_code,
                display_reason=display_reason,
                mode=mode,
                builtin=True,
            )
            for pattern, reason_code, display_reason, mode in _BUILTIN_RULE_DEFINITIONS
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

        builtin_by_pattern = {rule.pattern_text: rule for rule in self._builtin_rules}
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
                compiled = re.compile(pattern_text, re.IGNORECASE)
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

    def _match_regex_rules(self, rendered: str, mode: str) -> CommandDecision | None:
        for rule in self._builtin_rules:
            if self._mode_matches(rule.mode, mode) and rule.pattern.search(rendered):
                return self._deny(mode, rule.reason_code, rule.display_reason)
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
        self, argv: tuple[str, ...], mode: str, *,
        work_dirs: tuple[Path, ...] = (), dynamic_shell: bool = False,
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
                if _is_protected_environment_override(protected_name):
                    return self._deny(
                        mode,
                        "protected_environment_override",
                        "runtime environment authority cannot be overridden",
                    )
                if command_index is not None:
                    break

            if command_index is not None and command_index < len(args):
                nested = tuple(args[command_index:])
                nested_executable = nested[0]
                nested_name = os.path.basename(nested_executable).lower()
                if (
                    "/" in nested_executable
                    and nested_executable not in self.allowed_executables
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
                nested_semantic = self._semantic_argv_check(
                    nested, mode, work_dirs=work_dirs, dynamic_shell=dynamic_shell,
                )
                if nested_semantic is not None:
                    return nested_semantic
                nested_regex = self._match_regex_rules(shlex.join(nested), mode)
                if nested_regex is not None:
                    return nested_regex
                if not self._executable_allowed(nested_executable):
                    return self._deny(
                        mode,
                        "executable_not_allowed",
                        "the env-wrapped executable is not in the configured allowlist",
                    )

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
                    if option in tar_value_options:
                        if char_index + 1 >= len(option_chars):
                            expect_value = True
                        break

        if executable in self.file_executables:
            return self._check_file_arguments(executable, args, mode, work_dirs, dynamic_shell)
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
    def _file_argument_candidates(cls, executable: str, args: tuple[str, ...]):
        """Find literal operands and attached/separate short and long option file values."""
        short_path_options = _SHORT_PATH_OPTIONS.get(executable, "")
        short_non_path_value_options = _SHORT_NON_PATH_VALUE_OPTIONS.get(executable, "")
        parse_options = True
        expect_path_value = False
        expect_non_path_value = False
        for argument in args:
            if expect_path_value:
                expect_path_value = False
                if argument:
                    yield argument
                continue
            if expect_non_path_value:
                expect_non_path_value = False
                if executable == "curl" and cls._has_curl_file_operand(argument):
                    yield argument
                continue
            if parse_options and argument == "--":
                parse_options = False
            elif parse_options and argument.startswith("--"):
                _, separator, value = argument.partition("=")
                if separator and value:
                    yield value
            elif parse_options and argument.startswith("-") and len(argument) > 1:
                for index, option in enumerate(argument[1:], start=1):
                    remainder = argument[index + 1 :]
                    if option in short_path_options:
                        if remainder:
                            yield remainder
                        else:
                            expect_path_value = True
                        break
                    if option in short_non_path_value_options:
                        if remainder:
                            if executable == "curl" and cls._has_curl_file_operand(remainder):
                                yield remainder
                        else:
                            expect_non_path_value = True
                        break
                    if executable == "sed" and option == "i" and remainder:
                        break
                    if executable == "curl" and remainder and cls._has_curl_file_operand(remainder):
                        yield remainder
                        break
            elif argument:
                yield argument

    def _check_file_arguments(
        self, executable: str, args: tuple[str, ...], mode: str,
        work_dirs: tuple[Path, ...], dynamic_shell: bool,
    ) -> CommandDecision | None:
        if dynamic_shell:
            return self._deny(
                mode, "dynamic_command_path",
                "use literal paths for file commands and quote search patterns instead of shell expansions",
            )
        work_dirs = work_dirs or ((self.work_dir,) if self.work_dir is not None else ())
        try:
            paths = list(work_dirs)
            for raw_argument in self._file_argument_candidates(executable, args):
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
            if work_dirs and all(
                any(resolved.is_relative_to(root) for root in self.file_roots)
                for resolved in (path.resolve(strict=False) for path in paths)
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

        semantic = self._semantic_argv_check(normalized, mode)
        if semantic is not None:
            return semantic
        rendered = shlex.join(normalized)
        matched = self._match_regex_rules(rendered, mode)
        if matched is not None:
            return matched
        if not self._executable_allowed(normalized[0]):
            return self._deny(
                mode,
                "executable_not_allowed",
                "the requested executable is not in the configured allowlist",
            )
        return self._allow(mode)

    @staticmethod
    def _shell_tokens(command: str) -> list[str]:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=_SHELL_PUNCTUATION)
        lexer.whitespace_split = True
        lexer.commenters = ""
        return list(lexer)

    @staticmethod
    def _split_shell_segments(tokens: Sequence[str]) -> tuple[list[list[str]], bool]:
        segments: list[list[str]] = [[]]
        has_pipeline = False
        for token in tokens:
            if token in _SHELL_OPERATORS:
                if token == "|":
                    has_pipeline = True
                if not segments[-1]:
                    return [], has_pipeline
                segments.append([])
            else:
                segments[-1].append(token)
        if not segments[-1]:
            return [], has_pipeline
        return segments, has_pipeline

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

    def evaluate_shell(self, command: str) -> CommandDecision:
        mode = "restricted_shell"
        if self.command_mode != "restricted_shell":
            return self._deny(
                mode, "shell_mode_disabled", "shell compatibility mode is disabled"
            )
        if (
            not isinstance(command, str)
            or not command.strip()
            or "\x00" in command
            or "\n" in command
            or "\r" in command
        ):
            return self._deny(mode, "invalid_shell", "shell command must be non-empty text")

        if "$(" in command or "`" in command or "<(" in command or ">(" in command:
            return self._deny(
                mode,
                "unsupported_command_substitution",
                "command and process substitution are not supported",
            )
        if re.search(r"(?:^|[;&|]\s*)eval(?:\s|$)", command, re.IGNORECASE):
            return self._deny(mode, "unsupported_eval", "eval is not supported")
        if re.search(r"(?:^|[;&|]\s*)(?:source|\.)(?:\s|$)", command, re.IGNORECASE):
            return self._deny(mode, "unsupported_source", "source is not supported")

        matched = self._match_regex_rules(command, mode)
        if matched is not None:
            return matched
        try:
            tokens = self._shell_tokens(command)
        except ValueError:
            return self._deny(mode, "invalid_shell", "shell quoting is malformed")
        if not tokens:
            return self._deny(mode, "invalid_shell", "shell command must be non-empty text")

        for token in tokens:
            if not token or any(char not in _SHELL_PUNCTUATION for char in token):
                continue
            if "<" in token or ">" in token:
                return self._deny(
                    mode,
                    "dangerous_redirection",
                    "redirection is not supported. Remove 2>&1 or 2>/dev/null; exec_command already captures stderr.",
                )
            if token == "&":
                return self._deny(
                    mode,
                    "unsupported_background",
                    "background execution is not supported",
                )
            if token not in _SHELL_OPERATORS:
                return self._deny(mode, "invalid_shell", "unsupported shell operator")

        segments, has_pipeline = self._split_shell_segments(tokens)
        if not segments:
            return self._deny(mode, "invalid_shell", "shell operator placement is invalid")

        commands: list[str] = []
        work_dirs = (self.work_dir,) if self.work_dir is not None else ()
        dynamic_shell = bool(self.file_executables) and self._has_shell_expansion(command)
        for segment in segments:
            for token in segment:
                assignment = re.fullmatch(
                    r"([A-Za-z_][A-Za-z0-9_]*)=.*", token, re.DOTALL
                )
                if assignment is None:
                    break
                if _is_protected_environment_override(assignment.group(1)):
                    return self._deny(
                        mode,
                        "protected_environment_override",
                        "runtime environment authority cannot be overridden",
                    )
            parsed = self._segment_command(segment)
            if parsed is None:
                return self._deny(mode, "invalid_shell", "shell command is missing an executable")
            executable, normalized = parsed
            executable_name = os.path.basename(executable).lower()
            matched = self._match_regex_rules(shlex.join(normalized), mode)
            if matched is not None:
                return matched
            if executable == "cd":
                decision = self._evaluate_cd(normalized)
                if not decision.allowed:
                    return decision
                commands.append(executable_name)
                work_dirs += (Path(normalized[-1]),)
                continue
            if "/" in executable and executable not in self.allowed_executables:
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
            semantic = self._semantic_argv_check(
                normalized, mode, work_dirs=work_dirs, dynamic_shell=dynamic_shell,
            )
            if semantic is not None:
                return semantic
            if not self._executable_allowed(executable):
                return self._deny(
                    mode,
                    "executable_not_allowed",
                    "the requested executable is not in the configured allowlist",
                )
            commands.append(executable_name)

        if has_pipeline and any(command_name in _PIPE_INTERPRETERS for command_name in commands):
            return self._deny(
                mode,
                "interpreter_pipeline",
                "pipelines into interpreters are not supported",
            )

        return self._allow(mode)


__all__ = ["CommandDecision", "CommandPolicy", "DEFAULT_ALLOWED_EXECUTABLES"]
