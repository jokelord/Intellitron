from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import shutil
import subprocess

import pytest


def _make_agent_config(tmp_path: Path) -> SimpleNamespace:
    allowed_root = tmp_path / "allowed"
    allowed_root.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        agent=SimpleNamespace(
            search_whitelist_paths=[str(allowed_root), "/tmp"],
            search_exclude_globs=[".git", "__pycache__"],
            glob_default_limit=3,
            glob_max_limit=10,
            ripgrep_timeout_seconds=1,
            grep_default_head_limit=2,
            grep_max_head_limit=10,
            grep_max_columns=400,
        )
    )


class TestGlobFiles:
    def test_run_ripgrep_uses_supervised_argv_and_minimal_environment(self, monkeypatch):
        from backend.tools import search_ops

        captured = {}

        class FakeSupervisor:
            def __init__(self, **kwargs):
                captured["init"] = kwargs

            def run_argv(self, argv, **kwargs):
                captured["argv"] = argv
                captured["kwargs"] = kwargs
                return SimpleNamespace(
                    stdout="",
                    stderr="",
                    returncode=1,
                    timed_out=False,
                    aborted=False,
                )

        monkeypatch.setattr(search_ops, "ProcessSupervisor", FakeSupervisor, raising=False)
        monkeypatch.setattr(search_ops.shutil, "which", lambda _: "/usr/bin/rg")

        result = search_ops._run_ripgrep(["rg", "--files"], timeout_seconds=1)

        assert result.returncode == 1
        assert captured["argv"][0] == "/usr/bin/rg"
        assert captured["kwargs"]["timeout"] == 1.0
        assert set(captured["kwargs"]["env"]) <= {"PATH", "LANG", "LC_ALL"}

    def test_glob_files_matches_within_whitelist(self, tmp_path: Path):
        cfg = _make_agent_config(tmp_path)
        allowed_root = Path(cfg.agent.search_whitelist_paths[0])
        pkg = allowed_root / "pkg"
        pkg.mkdir(parents=True)
        (pkg / "a.py").write_text("print('a')\n", encoding="utf-8")
        (pkg / "b.py").write_text("print('b')\n", encoding="utf-8")
        (pkg / "note.txt").write_text("hello\n", encoding="utf-8")

        with patch("backend.tools.search_ops.get_config", return_value=cfg):
            from backend.tools.search_ops import glob_files

            result = glob_files(pattern="**/*.py", path=str(allowed_root), limit=5)

        assert "Glob search summary" in result
        assert str(pkg / "a.py") in result
        assert str(pkg / "b.py") in result
        assert str(pkg / "note.txt") not in result

    def test_glob_files_rejects_path_outside_whitelist(self, tmp_path: Path):
        cfg = _make_agent_config(tmp_path)
        cfg.agent.search_whitelist_paths = [str(Path(cfg.agent.search_whitelist_paths[0]))]
        outside = tmp_path / "outside"
        outside.mkdir(parents=True)

        with patch("backend.tools.search_ops.get_config", return_value=cfg):
            from backend.tools.search_ops import glob_files

            result = glob_files(pattern="**/*.py", path=str(outside), limit=5)

        assert "不在白名单" in result or "whitelist" in result.lower()

    def test_glob_files_truncates_results(self, tmp_path: Path):
        cfg = _make_agent_config(tmp_path)
        allowed_root = Path(cfg.agent.search_whitelist_paths[0])
        data_dir = allowed_root / "data"
        data_dir.mkdir(parents=True)
        for idx in range(5):
            (data_dir / f"f{idx}.py").write_text(f"print({idx})\n", encoding="utf-8")

        with patch("backend.tools.search_ops.get_config", return_value=cfg):
            from backend.tools.search_ops import glob_files

            result = glob_files(pattern="**/*.py", path=str(allowed_root), limit=2)

        assert "showing: 2" in result
        assert "truncated" in result.lower()

    def test_glob_files_accepts_absolute_pattern_under_whitelist_root(self, tmp_path: Path):
        cfg = _make_agent_config(tmp_path)
        allowed_root = Path(cfg.agent.search_whitelist_paths[0])
        nested = allowed_root / "nested"
        nested.mkdir(parents=True)
        target = nested / "stop-marker.txt"
        target.write_text("stop\n", encoding="utf-8")

        with patch("backend.tools.search_ops.get_config", return_value=cfg):
            from backend.tools.search_ops import glob_files

            result = glob_files(pattern=f"{allowed_root}/**/*stop*", limit=10)

        assert str(target) in result

    def test_glob_files_falls_back_when_ripgrep_hits_permission_error(self, tmp_path: Path):
        cfg = _make_agent_config(tmp_path)
        allowed_root = Path(cfg.agent.search_whitelist_paths[0])
        nested = allowed_root / "nested"
        nested.mkdir(parents=True)
        target = nested / "stop-marker.txt"
        target.write_text("stop\n", encoding="utf-8")

        with patch("backend.tools.search_ops.get_config", return_value=cfg), patch(
            "backend.tools.search_ops._has_ripgrep", return_value=True
        ), patch(
            "backend.tools.search_ops._run_ripgrep",
            return_value=subprocess.CompletedProcess(
                args=["rg"], returncode=2, stdout="", stderr="Permission denied"
            ),
        ):
            from backend.tools.search_ops import glob_files

            result = glob_files(pattern="**/*stop*", path=str(allowed_root), limit=10)

        assert str(target) in result

    @pytest.mark.parametrize("use_ripgrep", [True, False])
    def test_glob_skips_links_and_still_searches_other_entries(self, tmp_path: Path, use_ripgrep):
        if use_ripgrep and shutil.which("rg") is None:
            pytest.skip("ripgrep is unavailable")
        cfg = _make_agent_config(tmp_path)
        allowed_root = Path(cfg.agent.search_whitelist_paths[0])
        cfg.agent.search_whitelist_paths = [str(allowed_root)]
        source_dir = tmp_path / "source"
        source_dir.mkdir(parents=True)
        source = source_dir / "outside-jadx.jar"
        source.touch()
        (allowed_root / "dir-link").symlink_to(source_dir, target_is_directory=True)
        (allowed_root / "file-link-jadx.jar").symlink_to(source)
        (allowed_root / "dangling").symlink_to(allowed_root / "missing")
        target = allowed_root / "local-jadx.jar"
        target.touch()

        from backend.tools.search_ops import glob_files
        with patch("backend.tools.search_ops.get_config", return_value=cfg), patch(
            "backend.tools.search_ops._has_ripgrep", return_value=use_ripgrep
        ):
            empty = glob_files(pattern="**/*absent*", path=str(allowed_root))
            result = glob_files(pattern="**/*jadx*", path=str(allowed_root))

        assert "- matched files: 0" in empty
        assert "- matched files: 1" in result
        assert str(target) in result
        assert "dir-link" not in result and "file-link" not in result

    @pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep is unavailable")
    def test_search_finds_local_files_ignored_by_version_control(self, tmp_path):
        from backend.tools.search_ops import glob_files, grep_search
        cfg = _make_agent_config(tmp_path)
        root = Path(cfg.agent.search_whitelist_paths[0])
        (root / ".git").mkdir()
        (root / ".gitignore").write_text("/local-assets/\n", encoding="utf-8")
        assets = root / "local-assets"
        assets.mkdir()
        target = assets / "connection-and-recovery.md"
        target.write_text("local-recovery-marker\n", encoding="utf-8")

        with patch("backend.tools.search_ops.get_config", return_value=cfg):
            listing = glob_files("**/connection-and-recovery.md", path=str(root))
            content = grep_search("local-recovery-marker", path=str(root), output_mode="content")

        assert str(target) in listing
        assert f"{target}:1:local-recovery-marker" in content

    def test_grep_fallback_does_not_read_symlinked_file_outside_whitelist(
        self, tmp_path: Path
    ):
        cfg = _make_agent_config(tmp_path)
        allowed_root = Path(cfg.agent.search_whitelist_paths[0])
        outside = tmp_path / "outside"
        outside.mkdir(parents=True)
        external = outside / "secret.txt"
        external.write_text("outside-secret", encoding="utf-8")
        link = allowed_root / "linked.txt"
        link.symlink_to(external)

        with patch("backend.tools.search_ops.get_config", return_value=cfg), patch(
            "backend.tools.search_ops._has_ripgrep", return_value=False
        ):
            from backend.tools.search_ops import grep_search

            result = grep_search(
                pattern="outside-secret",
                path=str(allowed_root),
                output_mode="content",
            )

        assert str(link) not in result
        assert ":1:outside-secret" not in result

    def test_glob_files_keeps_successful_rg_results_when_later_root_hits_permission_error(
        self, tmp_path: Path
    ):
        cfg = _make_agent_config(tmp_path)
        allowed_root = Path(cfg.agent.search_whitelist_paths[0])
        target = allowed_root / "NH4NO3.md"
        target.write_text("ammonium nitrate\n", encoding="utf-8")

        rg_results = iter(
            [
                subprocess.CompletedProcess(
                    args=["rg"], returncode=0, stdout="NH4NO3.md\n", stderr=""
                ),
                subprocess.CompletedProcess(
                    args=["rg"],
                    returncode=2,
                    stdout="",
                    stderr="Permission denied",
                ),
            ]
        )

        with patch("backend.tools.search_ops.get_config", return_value=cfg), patch(
            "backend.tools.search_ops._has_ripgrep", return_value=True
        ), patch(
            "backend.tools.search_ops._run_ripgrep", side_effect=lambda *args, **kwargs: next(rg_results)
        ):
            from backend.tools.search_ops import glob_files

            result = glob_files(pattern="**/NH4NO3*", limit=10)

        assert str(target) in result

    def test_glob_files_keeps_rg_stdout_when_returncode_is_2_and_stderr_is_empty(
        self, tmp_path: Path
    ):
        cfg = _make_agent_config(tmp_path)
        allowed_root = Path(cfg.agent.search_whitelist_paths[0])
        target = allowed_root / "NH4NO3.md"
        target.write_text("ammonium nitrate\n", encoding="utf-8")

        with patch("backend.tools.search_ops.get_config", return_value=cfg), patch(
            "backend.tools.search_ops._has_ripgrep", return_value=True
        ), patch(
            "backend.tools.search_ops._run_ripgrep",
            return_value=subprocess.CompletedProcess(
                args=["rg"], returncode=2, stdout="NH4NO3.md\n", stderr=""
            ),
        ), patch(
            "backend.tools.search_ops._glob_with_python"
        ) as python_fallback:
            python_fallback.return_value = ([], None)
            from backend.tools.search_ops import glob_files

            result = glob_files(pattern="**/NH4NO3*", path=str(allowed_root), limit=10)

        python_fallback.assert_not_called()
        assert str(target) in result

    def test_glob_files_python_fallback_matches_top_level_with_double_star_prefix(
        self, tmp_path: Path
    ):
        cfg = _make_agent_config(tmp_path)
        allowed_root = Path(cfg.agent.search_whitelist_paths[0])
        target = allowed_root / "NH4NO3.md"
        target.write_text("ammonium nitrate\n", encoding="utf-8")

        with patch("backend.tools.search_ops.get_config", return_value=cfg), patch(
            "backend.tools.search_ops._has_ripgrep", return_value=False
        ):
            from backend.tools.search_ops import glob_files

            result = glob_files(pattern="**/NH4NO3*", path=str(allowed_root), limit=10)

        assert str(target) in result

    def test_glob_files_summary_lists_searched_root_paths(self, tmp_path: Path):
        cfg = _make_agent_config(tmp_path)
        allowed_root = Path(cfg.agent.search_whitelist_paths[0])
        cfg.agent.search_whitelist_paths = [str(allowed_root)]

        with patch("backend.tools.search_ops.get_config", return_value=cfg):
            from backend.tools.search_ops import glob_files

            result = glob_files(pattern="**/missing-file.py", limit=10)

        assert "- searched root paths:" in result
        assert f"  - {allowed_root}" in result

    def test_glob_files_suggests_keyword_matches_for_segment_prefix_miss(
        self, tmp_path: Path
    ):
        cfg = _make_agent_config(tmp_path)
        allowed_root = Path(cfg.agent.search_whitelist_paths[0])
        target = allowed_root / "42《反物质飞船》作者：[美] 杰克·威廉森.txt"
        target.write_text("matter\n", encoding="utf-8")

        with patch("backend.tools.search_ops.get_config", return_value=cfg):
            from backend.tools.search_ops import glob_files

            result = glob_files(pattern="**/反物质*", path=str(allowed_root), limit=10)

        assert "- matched files: 0" in result
        assert "Possible filename keyword matches" in result
        assert "**/*反物质*" in result
        assert str(target) in result


class TestGrepSearch:
    def test_content_output_clips_long_lines_without_dropping_matches(self, tmp_path):
        from backend.tools.search_ops import grep_search
        cfg = _make_agent_config(tmp_path)
        cfg.agent.grep_max_columns = 20
        root = Path(cfg.agent.search_whitelist_paths[0])
        target = root / "long.txt"
        target.write_text("hidden-head" + "x" * 500 + "needle" + "y" * 500 + "hidden-tail\n", encoding="utf-8")

        with patch("backend.tools.search_ops.get_config", return_value=cfg):
            result = grep_search("needle", path=str(root), output_mode="content")

        assert "- matched files: 1" in result
        assert f"{target}:1:" in result
        assert "needle" in result.split("Content:\n", 1)[1]
        assert "line truncated" in result
        assert "hidden-head" not in result
        assert "hidden-tail" not in result

    def test_grep_files_with_matches_mode(self, tmp_path: Path):
        cfg = _make_agent_config(tmp_path)
        allowed_root = Path(cfg.agent.search_whitelist_paths[0])
        src = allowed_root / "src"
        src.mkdir(parents=True)
        (src / "one.py").write_text("class AgentRunner:\n    pass\n", encoding="utf-8")
        (src / "two.py").write_text("no match\n", encoding="utf-8")
        (src / "three.py").write_text("class AgentRunner:\n    pass\n", encoding="utf-8")

        with patch("backend.tools.search_ops.get_config", return_value=cfg):
            from backend.tools.search_ops import grep_search

            result = grep_search(
                pattern=r"class\s+AgentRunner",
                path=str(allowed_root),
                include="*.py",
                output_mode="files_with_matches",
            )

        assert "Grep search summary" in result
        assert str(src / "one.py") in result
        assert str(src / "three.py") in result
        assert str(src / "two.py") not in result

    def test_grep_content_mode_returns_matching_lines(self, tmp_path: Path):
        cfg = _make_agent_config(tmp_path)
        allowed_root = Path(cfg.agent.search_whitelist_paths[0])
        src = allowed_root / "src"
        src.mkdir(parents=True)
        target = src / "sample.py"
        target.write_text(
            "first line\nclass AgentRunner:\n    pass\nlast line\n",
            encoding="utf-8",
        )

        with patch("backend.tools.search_ops.get_config", return_value=cfg):
            from backend.tools.search_ops import grep_search

            result = grep_search(
                pattern=r"class\s+AgentRunner",
                path=str(allowed_root),
                include="*.py",
                output_mode="content",
                line_numbers=True,
            )

        assert "Content:" in result
        assert str(target) in result
        assert "2:" in result or ":2:" in result
        assert "class AgentRunner:" in result

    def test_grep_count_mode_reports_counts(self, tmp_path: Path):
        cfg = _make_agent_config(tmp_path)
        allowed_root = Path(cfg.agent.search_whitelist_paths[0])
        src = allowed_root / "src"
        src.mkdir(parents=True)
        a = src / "a.py"
        b = src / "b.py"
        a.write_text("final_answer\nfinal_answer\n", encoding="utf-8")
        b.write_text("final_answer\n", encoding="utf-8")

        with patch("backend.tools.search_ops.get_config", return_value=cfg):
            from backend.tools.search_ops import grep_search

            result = grep_search(
                pattern="final_answer",
                path=str(allowed_root),
                include="*.py",
                output_mode="count",
            )

        assert "Counts:" in result
        assert str(a) in result
        assert str(b) in result

    def test_grep_supports_offset_and_head_limit(self, tmp_path: Path):
        cfg = _make_agent_config(tmp_path)
        allowed_root = Path(cfg.agent.search_whitelist_paths[0])
        src = allowed_root / "src"
        src.mkdir(parents=True)
        for idx in range(4):
            (src / f"f{idx}.py").write_text("needle\n", encoding="utf-8")

        with patch("backend.tools.search_ops.get_config", return_value=cfg):
            from backend.tools.search_ops import grep_search

            result = grep_search(
                pattern="needle",
                path=str(allowed_root),
                include="*.py",
                output_mode="files_with_matches",
                head_limit=2,
                offset=1,
            )

        assert "showing files: 2" in result
        assert "offset: 1" in result

    def test_grep_rejects_outside_whitelist(self, tmp_path: Path):
        cfg = _make_agent_config(tmp_path)
        cfg.agent.search_whitelist_paths = [str(Path(cfg.agent.search_whitelist_paths[0]))]
        outside = tmp_path / "outside"
        outside.mkdir(parents=True)
        (outside / "x.py").write_text("needle\n", encoding="utf-8")

        with patch("backend.tools.search_ops.get_config", return_value=cfg):
            from backend.tools.search_ops import grep_search

            result = grep_search(
                pattern="needle",
                path=str(outside),
                include="*.py",
                output_mode="files_with_matches",
            )

        assert "不在白名单" in result or "whitelist" in result.lower()

    def test_grep_falls_back_when_ripgrep_hits_permission_error(self, tmp_path: Path):
        cfg = _make_agent_config(tmp_path)
        allowed_root = Path(cfg.agent.search_whitelist_paths[0])
        src = allowed_root / "src"
        src.mkdir(parents=True)
        target = src / "sample.py"
        target.write_text("needle\n", encoding="utf-8")

        with patch("backend.tools.search_ops.get_config", return_value=cfg), patch(
            "backend.tools.search_ops._has_ripgrep", return_value=True
        ), patch(
            "backend.tools.search_ops._run_ripgrep",
            return_value=subprocess.CompletedProcess(
                args=["rg"], returncode=2, stdout="", stderr="Permission denied"
            ),
        ):
            from backend.tools.search_ops import grep_search

            result = grep_search(
                pattern="needle",
                path=str(allowed_root),
                include="*.py",
                output_mode="files_with_matches",
            )

        assert str(target) in result

    def test_grep_falls_back_when_ripgrep_returns_exit_2_with_empty_stderr(
        self, tmp_path: Path
    ):
        cfg = _make_agent_config(tmp_path)
        allowed_root = Path(cfg.agent.search_whitelist_paths[0])
        src = allowed_root / "src"
        src.mkdir(parents=True)
        target = src / "sample.py"
        target.write_text("stop\n", encoding="utf-8")

        with patch("backend.tools.search_ops.get_config", return_value=cfg), patch(
            "backend.tools.search_ops._has_ripgrep", return_value=True
        ), patch(
            "backend.tools.search_ops._run_ripgrep",
            return_value=subprocess.CompletedProcess(
                args=["rg"], returncode=2, stdout="", stderr=""
            ),
        ):
            from backend.tools.search_ops import grep_search

            result = grep_search(
                pattern="stop",
                path=str(allowed_root),
                output_mode="files_with_matches",
            )

        assert str(target) in result

    def test_grep_rejects_unknown_output_mode_alias(self, tmp_path: Path):
        cfg = _make_agent_config(tmp_path)
        allowed_root = Path(cfg.agent.search_whitelist_paths[0])
        target = allowed_root / "sample.md"
        target.write_text("NH4NO3\n", encoding="utf-8")

        with patch("backend.tools.search_ops.get_config", return_value=cfg):
            from backend.tools.search_ops import grep_search

            result = grep_search(
                pattern="NH4NO3",
                path=str(allowed_root),
                output_mode="files",
            )

        assert str(target) in result

    def test_grep_reports_ripgrep_timeout_without_python_fallback(self, tmp_path: Path):
        cfg = _make_agent_config(tmp_path)
        allowed_root = Path(cfg.agent.search_whitelist_paths[0])
        target = allowed_root / "sample.md"
        target.write_text("NH4NO3\n", encoding="utf-8")

        with patch("backend.tools.search_ops.get_config", return_value=cfg), patch(
            "backend.tools.search_ops._has_ripgrep", return_value=True
        ), patch(
            "backend.tools.search_ops._run_ripgrep",
            side_effect=subprocess.TimeoutExpired(cmd=["rg"], timeout=1),
        ), patch(
            "backend.tools.search_ops._discover_matches_with_python"
        ) as python_fallback:
            from backend.tools.search_ops import grep_search

            result = grep_search(
                pattern="NH4NO3",
                path=str(allowed_root),
                output_mode="files_with_matches",
            )

        python_fallback.assert_not_called()
        assert "ripgrep 搜索超时" in result

    def test_grep_keeps_rg_stdout_when_returncode_is_2_and_stderr_is_empty(
        self, tmp_path: Path
    ):
        cfg = _make_agent_config(tmp_path)
        allowed_root = Path(cfg.agent.search_whitelist_paths[0])
        target = allowed_root / "sample.md"
        target.write_text("NH4NO3\n", encoding="utf-8")

        with patch("backend.tools.search_ops.get_config", return_value=cfg), patch(
            "backend.tools.search_ops._has_ripgrep", return_value=True
        ), patch(
            "backend.tools.search_ops._run_ripgrep",
            return_value=subprocess.CompletedProcess(
                args=["rg"], returncode=2, stdout="sample.md\n", stderr=""
            ),
        ), patch(
            "backend.tools.search_ops._discover_matches_with_python"
        ) as python_fallback:
            python_fallback.return_value = ([], None)
            from backend.tools.search_ops import grep_search

            result = grep_search(
                pattern="NH4NO3",
                path=str(allowed_root),
                output_mode="files_with_matches",
            )

        python_fallback.assert_not_called()
        assert str(target) in result

    def test_grep_summary_lists_searched_root_paths(self, tmp_path: Path):
        cfg = _make_agent_config(tmp_path)
        allowed_root = Path(cfg.agent.search_whitelist_paths[0])
        cfg.agent.search_whitelist_paths = [str(allowed_root)]

        with patch("backend.tools.search_ops.get_config", return_value=cfg):
            from backend.tools.search_ops import grep_search

            result = grep_search(
                pattern="missing_needle",
                output_mode="files_with_matches",
                head_limit=10,
            )

        assert "- searched root paths:" in result
        assert f"  - {allowed_root}" in result

    def test_glob_and_grep_reject_exponential_brace_and_globstar_expansion(self, tmp_path):
        from backend.tools.search_ops import glob_files, grep_search

        cfg = _make_agent_config(tmp_path)
        allowed_root = Path(cfg.agent.search_whitelist_paths[0])

        brace_bomb = "{a,b}" * 12  # 4096 > 256
        globstar_bomb = "**/" * 12 + "*.py"  # 4096 > 256

        with patch("backend.tools.search_ops.get_config", return_value=cfg):
            res_glob_brace = glob_files(pattern=brace_bomb, path=str(allowed_root))
            res_glob_star = glob_files(pattern=globstar_bomb, path=str(allowed_root))
            res_grep_brace = grep_search(
                pattern="needle", path=str(allowed_root), include=brace_bomb
            )

        for res in (res_glob_brace, res_glob_star, res_grep_brace):
            assert "错误:" in res
            assert "超过上限" in res

    def test_grep_skips_oversized_files_checks_abort_and_stops_at_head_limit(self, tmp_path):
        from backend.tools import search_ops

        cfg = _make_agent_config(tmp_path)
        cfg.agent.max_file_bytes = 64
        allowed_root = Path(cfg.agent.search_whitelist_paths[0])

        big = allowed_root / "big.txt"
        big.write_text("needle " * 30 + "\n", encoding="utf-8")  # > 64 bytes
        for idx in range(6):
            (allowed_root / f"small_{idx}.txt").write_text(
                f"needle line {idx}\n", encoding="utf-8"
            )

        # 1. Oversized file skipped via max_file_bytes
        with patch("backend.tools.search_ops.get_config", return_value=cfg), patch(
            "backend.tools.search_ops._has_ripgrep", return_value=False
        ):
            res = search_ops.grep_search(
                pattern="needle",
                path=str(allowed_root),
                output_mode="content",
                head_limit=10,
            )
        assert str(big) not in res
        assert "small_0.txt" in res

        # 2. Early stop once offset + head_limit is satisfied
        read_calls = []
        original_render = search_ops._render_content_lines

        def tracking_render(file_path, *args, **kwargs):
            read_calls.append(file_path)
            return original_render(file_path, *args, **kwargs)

        with patch("backend.tools.search_ops.get_config", return_value=cfg), patch(
            "backend.tools.search_ops._render_content_lines", side_effect=tracking_render
        ):
            res_limited = search_ops.grep_search(
                pattern="needle",
                path=str(allowed_root),
                output_mode="content",
                head_limit=2,
                offset=0,
            )
        assert "showing lines: 2" in res_limited
        assert "Note: results truncated" in res_limited
        assert len(read_calls) <= 3  # stopped after collecting offset + head_limit + 1

        # 3. Abort honored inside per-file content loop
        checks = iter([False, False, True])
        with patch("backend.tools.search_ops.get_config", return_value=cfg), patch(
            "backend.tools.search_ops._discover_matching_files",
            return_value=([allowed_root / f"small_{i}.txt" for i in range(6)], None),
        ):
            aborted = search_ops.grep_search(
                pattern="needle",
                path=str(allowed_root),
                output_mode="content",
                head_limit=10,
                check_abort=lambda: next(checks, True),
            )
        assert "中止" in aborted
