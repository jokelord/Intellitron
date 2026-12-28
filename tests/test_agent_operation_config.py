"""Tests for the standalone agent-operation configuration route."""

from pathlib import Path

import pytest
import yaml

from backend.config import ConfigLoader


def test_agent_operation_route_loads_all_four_sections(monkeypatch, tmp_path):
    config_dir = tmp_path / "config"
    config_dir.mkdir()

    overall = {
        "misc": "config/misc.yaml",
        "agent_operation": "config/agent-operation.yaml",
    }
    (config_dir / "config-overall.yaml").write_text(
        yaml.safe_dump(overall), encoding="utf-8"
    )
    (config_dir / "misc.yaml").write_text(
        yaml.safe_dump({"compact": {}}), encoding="utf-8"
    )
    (config_dir / "agent-operation.yaml").write_text(
        yaml.safe_dump(
            {
                "agent": {
                    "enabled": False,
                    "entry_agent_name": "basic_agent",
                    "coordinator_1_timeout_seconds": 37,
                    "file_operation_roots": None,
                    "image_input_roots": None,
                    "session_temp_base_dir": str(tmp_path / "agent-temp"),
                    "max_file_bytes": 8192,
                    "allow_overwrite_existing": False,
                },
                "read_file": {"max_source_bytes": 12345},
                "mcp": {
                    "servers": [
                        {
                            "name": "demo",
                            "command": "demo-mcp",
                            "args": ["stdio"],
                        }
                    ]
                },
                "web_tools": {
                    "provider": "searxng",
                    "searxng": {"base_url": "http://example.test"},
                },
            }
        ),
        encoding="utf-8",
    )

    import backend.config as config_module

    monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
    config = ConfigLoader(config_path=config_dir / "config-overall.yaml").load()

    assert config.agent.enabled is False
    assert config.agent.entry_agent_name == "basic_agent"
    assert config.agent.coordinator_1_timeout_seconds == 37
    assert config.agent.file_operation_roots is None
    assert config.agent.image_input_roots is None
    assert config.agent.session_temp_base_dir == str(tmp_path / "agent-temp")
    assert config.agent.max_file_bytes == 8192
    assert config.agent.allow_overwrite_existing is False
    assert config.read_file.max_source_bytes == 12345
    assert config.mcp.servers[0].name == "demo"
    assert config.web_tools.searxng_base_url == "http://example.test"


def test_agent_operation_security_fields_fail_closed_with_precise_names(
    monkeypatch, tmp_path
):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config-overall.yaml").write_text(
        yaml.safe_dump({"agent_operation": "config/agent-operation.yaml"}),
        encoding="utf-8",
    )
    (config_dir / "agent-operation.yaml").write_text(
        yaml.safe_dump(
            {
                "agent": {
                    "entry_agent_name": "basic_agent",
                    "allow_overwrite_existing": "yes",
                }
            }
        ),
        encoding="utf-8",
    )

    import backend.config as config_module

    monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)

    with pytest.raises(ValueError, match="agent.allow_overwrite_existing"):
        ConfigLoader(config_path=config_dir / "config-overall.yaml").load()


def test_mailbox_defaults_and_custom_yaml(tmp_path):
    from backend.config import AgentMailboxConfig

    repo_root = Path(__file__).resolve().parents[1]
    real_cfg_dir = repo_root / "config"
    real_cfg = ConfigLoader().load(reload=True)
    defaults = real_cfg.agent.mailbox
    assert (
        defaults.max_pending_messages_per_recipient,
        defaults.max_message_chars,
    ) == (64, 4096)
    assert (
        AgentMailboxConfig().max_pending_messages_per_recipient,
        AgentMailboxConfig().max_message_chars,
    ) == (64, 4096)

    overall = yaml.safe_load(
        (real_cfg_dir / "config-overall.yaml").read_text(encoding="utf-8")
    )
    op_data = yaml.safe_load(
        (real_cfg_dir / "config-agent-operation.yaml").read_text(encoding="utf-8")
    )
    temp_op = tmp_path / "config-agent-operation.yaml"
    temp_overall = tmp_path / "config-overall.yaml"

    overall_abs = {
        k: str((repo_root / v).resolve()) if isinstance(v, str) else v
        for k, v in overall.items()
    }
    overall_abs["agent_operation"] = str(temp_op)
    temp_overall.write_text(
        yaml.safe_dump(overall_abs, allow_unicode=True), encoding="utf-8"
    )

    try:
        # Omitted mailbox section falls back to defaults.
        omitted_op = dict(op_data)
        omitted_op["agent"] = dict(op_data["agent"])
        omitted_op["agent"].pop("mailbox", None)
        temp_op.write_text(
            yaml.safe_dump(omitted_op, allow_unicode=True), encoding="utf-8"
        )
        loaded_omitted = ConfigLoader(config_path=temp_overall).load(reload=True)
        assert (
            loaded_omitted.agent.mailbox.max_pending_messages_per_recipient,
            loaded_omitted.agent.mailbox.max_message_chars,
        ) == (64, 4096)

        # Custom values load cleanly with async_tool_execution both enabled and disabled.
        for async_enabled in (True, False):
            custom_op = dict(op_data)
            custom_op["agent"] = dict(op_data["agent"])
            custom_op["agent"]["async_tool_execution"] = {
                "enabled": async_enabled,
                "timeout_threshold_seconds": 120,
            }
            custom_op["agent"]["mailbox"] = {
                "max_pending_messages_per_recipient": 2,
                "max_message_chars": 8,
            }
            temp_op.write_text(
                yaml.safe_dump(custom_op, allow_unicode=True), encoding="utf-8"
            )
            loaded = ConfigLoader(config_path=temp_overall).load(reload=True)
            custom = loaded.agent.mailbox
            assert loaded.agent.async_tool_execution.enabled is async_enabled
            assert (
                custom.max_pending_messages_per_recipient,
                custom.max_message_chars,
            ) == (2, 8)
    finally:
        ConfigLoader().load(reload=True)


def test_mailbox_rejects_invalid_limits(tmp_path):
    from backend.config import AgentMailboxConfig

    for invalid in (True, False, 0, -1, 1.5, "64", None):
        with pytest.raises(ValueError, match="max_message_chars"):
            AgentMailboxConfig(max_message_chars=invalid)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="max_pending_messages_per_recipient"):
            AgentMailboxConfig(
                max_pending_messages_per_recipient=invalid  # type: ignore[arg-type]
            )

    repo_root = Path(__file__).resolve().parents[1]
    real_cfg_dir = repo_root / "config"
    overall = yaml.safe_load(
        (real_cfg_dir / "config-overall.yaml").read_text(encoding="utf-8")
    )
    op_data = yaml.safe_load(
        (real_cfg_dir / "config-agent-operation.yaml").read_text(encoding="utf-8")
    )
    temp_op = tmp_path / "config-agent-operation.yaml"
    temp_overall = tmp_path / "config-overall.yaml"
    overall_abs = {
        k: str((repo_root / v).resolve()) if isinstance(v, str) else v
        for k, v in overall.items()
    }
    overall_abs["agent_operation"] = str(temp_op)
    temp_overall.write_text(
        yaml.safe_dump(overall_abs, allow_unicode=True), encoding="utf-8"
    )

    try:
        for bad_section in (None, [], "invalid", 42, True):
            bad_op = dict(op_data)
            bad_op["agent"] = dict(op_data["agent"])
            bad_op["agent"]["mailbox"] = bad_section
            temp_op.write_text(
                yaml.safe_dump(bad_op, allow_unicode=True), encoding="utf-8"
            )
            with pytest.raises(ValueError, match="agent.mailbox"):
                ConfigLoader(config_path=temp_overall).load(reload=True)

        for field_name in ("max_pending_messages_per_recipient", "max_message_chars"):
            for invalid in (True, False, 0, -3, 1.5, "64", None):
                bad_op = dict(op_data)
                bad_op["agent"] = dict(op_data["agent"])
                bad_op["agent"]["mailbox"] = {field_name: invalid}
                temp_op.write_text(
                    yaml.safe_dump(bad_op, allow_unicode=True), encoding="utf-8"
                )
                with pytest.raises(ValueError, match=field_name):
                    ConfigLoader(config_path=temp_overall).load(reload=True)
    finally:
        ConfigLoader().load(reload=True)

