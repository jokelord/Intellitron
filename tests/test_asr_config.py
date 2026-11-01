from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError


def _write_fake_model(tmp_path: Path) -> Path:
    model = tmp_path / "Qwen3-ASR-1.7B"
    model.mkdir(exist_ok=True)
    (model / "config.json").write_text(
        json.dumps({"architectures": ["Qwen3ASRForConditionalGeneration"]}),
        encoding="utf-8",
    )
    (model / "tokenizer_config.json").write_text("{}", encoding="utf-8")
    (model / "vocab.json").write_text("{}", encoding="utf-8")
    (model / "merges.txt").write_text("#version: 0.2\n", encoding="utf-8")
    (model / "model.safetensors.index.json").write_text(
        json.dumps(
            {
                "weight_map": {
                    "a": "model-00001-of-00002.safetensors",
                    "b": "model-00002-of-00002.safetensors",
                    "c": "model-00002-of-00002.safetensors",
                }
            }
        ),
        encoding="utf-8",
    )
    (model / "model-00001-of-00002.safetensors").write_bytes(b"one")
    (model / "model-00002-of-00002.safetensors").write_bytes(b"two")
    return model


def _valid_config(tmp_path: Path) -> dict:
    model = _write_fake_model(tmp_path)
    return {
        "version": 1,
        "enabled": True,
        "audio": {
            "sample_rate_hz": 16000,
            "channels": 1,
            "sample_format": "float32",
            "capture_frame_ms": 20,
            "input_gain_db": 12.0,
            "input_gain_min_db": -24.0,
            "input_gain_max_db": 36.0,
            "input_gain_step_db": 0.5,
            "clip_limit": 0.999,
            "browser_constraints": {
                "echo_cancellation": False,
                "noise_suppression": False,
                "auto_gain_control": False,
            },
        },
        "recording": {
            "pretrigger_buffer_ms": 1000,
            "posttrigger_tail_ms": 250,
            "max_utterance_ms": 30000,
            "min_utterance_ms": 200,
            "candidate_confirmation_timeout_ms": 500,
            "end_no_voice_duration_ms": 800,
            "end_no_voice_trim_pad_ms": 200,
            "prevent_segment_overlap": True,
        },
        "audio_trigger": {
            "enabled": True,
            "metric": "rms_dbfs",
            "start_threshold_dbfs": -40.0,
            "min_trigger_duration_ms": 40,
            "require_vad_confirmation": True,
        },
        "vad": {
            "engine": "silero",
            "version": "6.2",
            "backend": "onnx",
            "model_path": "package://silero_vad/data/silero_vad.onnx",
            "device": "cpu",
            "threshold": 0.5,
            "min_silence_duration_ms": 500,
            "speech_pad_ms": 30,
            "frame_samples": 512,
            "compute_gating_enabled": True,
            "compute_wake_threshold_dbfs": -45.0,
            "compute_suspend_after_quiet_ms": 2000,
            "compute_warmup_context_ms": 240,
        },
        "sglang": {
            "host": "127.0.0.1",
            "port": 30003,
            "served_model_name": "Qwen3-ASR-1.7B",
            "model_path": str(model),
            "dtype": "bfloat16",
            "mem_fraction_static": 0.08,
            "context_length": 16384,
            "max_total_tokens": 16384,
            "max_running_requests": 1,
            "trust_remote_code": False,
            "health_timeout_seconds": 2.0,
            "startup_timeout_seconds": 300.0,
        },
        "transcription": {
            "streaming": False,
            "auto_send": True,
            "language": None,
            "temperature": 0.0,
            "response_format": "json",
            "request_timeout_seconds": 300,
        },
        "dictation_magic_send": {
            "commands": ["Over, over.", "Over, over. ", "over, over. ", "over, over."],
            "poll_interval_ms": 500,
        },
        "transport": {
            "websocket_path": "/v1/asr/stream",
            "public_websocket_url": None,
            "handshake_timeout_seconds": 10,
            "max_binary_frame_bytes": 65536,
            "max_buffered_frames": 250,
            "level_event_interval_ms": 100,
        },
        "runtime": {
            "config_reload_enabled": False,
            "fail_on_unknown_config": True,
            "max_active_sessions": 4,
            "max_pending_utterances_per_session": 1,
            "asr_worker_concurrency": 1,
            "shutdown_timeout_seconds": 15,
        },
        "browser_security": {
            "require_secure_context_for_voice": True,
        },
        "debug": {
            "replay": False,
        },
        "observability": {
            "save_debug_audio": False,
            "debug_audio_directory": "data/debug-audio",
            "log_vad_probability": False,
            "log_audio_level": False,
            "log_state_transitions": True,
        },
    }


def _write_config(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "config-asr.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_asr_config_loads_defaults_and_derived_values(tmp_path: Path):
    from backend.asr.config import load_asr_config

    config = load_asr_config(
        _write_config(tmp_path, _valid_config(tmp_path)), project_root=tmp_path
    )

    assert config.audio.frame_samples == 320
    assert config.audio.input_gain_db == 12.0
    assert config.audio.input_gain_min_db == -24.0
    assert config.audio.input_gain_max_db == 36.0
    assert config.audio.input_gain_step_db == 0.5
    assert config.audio.accepts_input_gain_db(6.5)
    assert not config.audio.accepts_input_gain_db(True)
    assert not config.audio.accepts_input_gain_db(6.25)
    assert config.sglang.port == 30003
    assert config.sglang.health_timeout_seconds == 2.0
    assert config.sglang.startup_timeout_seconds == 300.0
    assert config.sglang.context_length == 16384
    assert config.sglang.max_total_tokens == 16384
    assert config.sglang.base_url == "http://127.0.0.1:30003"
    assert config.transcription.streaming is False
    assert config.transcription.auto_send is True
    assert config.debug.replay is False


def test_asr_config_preserves_exact_dictation_magic_send_commands(tmp_path: Path):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    data["dictation_magic_send"] = {
        "commands": ["Over, over.", " Over, over. ", "over, over.  "],
        "poll_interval_ms": 100,
    }

    config = load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)

    assert config.dictation_magic_send.commands == [
        "Over, over.",
        " Over, over. ",
        "over, over.  ",
    ]
    assert config.dictation_magic_send.poll_interval_ms == 100


@pytest.mark.parametrize("commands", [[""], ["   "], ["Over, over.", "\t"]])
def test_asr_config_rejects_blank_dictation_magic_send_commands(
    tmp_path: Path, commands: list[str]
):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    data["dictation_magic_send"]["commands"] = commands

    with pytest.raises(ValidationError, match="commands"):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


@pytest.mark.parametrize("interval", [99, 0, -1])
def test_asr_config_rejects_dictation_magic_send_interval_below_100ms(
    tmp_path: Path, interval: int
):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    data["dictation_magic_send"]["poll_interval_ms"] = interval

    with pytest.raises(ValidationError, match="poll_interval_ms"):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


def test_asr_config_rejects_unknown_dictation_magic_send_fields(tmp_path: Path):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    data["dictation_magic_send"]["unexpected"] = True

    with pytest.raises(ValidationError, match="unexpected"):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


@pytest.mark.parametrize(
    ("updates", "message"),
    [
        ({"input_gain_min_db": 12.0, "input_gain_max_db": 12.0}, "min"),
        ({"input_gain_min_db": 13.0}, "input_gain_db"),
        ({"input_gain_max_db": 11.0}, "input_gain_db"),
        ({"input_gain_step_db": 0.0}, "step"),
        ({"input_gain_step_db": 100.0}, "step"),
        ({"input_gain_db": 12.25}, "step"),
        ({"input_gain_max_db": 36.25}, "step"),
    ],
)
def test_asr_config_rejects_invalid_input_gain_range(
    tmp_path: Path, updates: dict, message: str
):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    data["audio"].update(updates)

    with pytest.raises(ValidationError, match=message):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("input_gain_db", float("nan")),
        ("input_gain_min_db", float("inf")),
        ("input_gain_max_db", float("-inf")),
    ],
)
def test_asr_config_rejects_non_finite_input_gain_values(
    tmp_path: Path, field: str, value: float
):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    data["audio"][field] = value

    with pytest.raises(ValidationError, match=field):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


def test_asr_config_rejects_input_gain_outside_float32_linear_path(tmp_path: Path):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    data["audio"].update(
        {
            "input_gain_db": 0.0,
            "input_gain_min_db": -1e50,
            "input_gain_max_db": 1e50,
            "input_gain_step_db": 1e50,
        }
    )

    with pytest.raises(ValidationError, match="Float32"):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


def test_asr_config_rejects_finite_gain_that_underflows_float32(tmp_path: Path):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    data["audio"].update(
        {
            "input_gain_db": 0.0,
            "input_gain_min_db": -1000.0,
            "input_gain_max_db": 0.0,
            "input_gain_step_db": 100.0,
        }
    )

    with pytest.raises(ValidationError, match="Float32"):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


def test_asr_config_rejects_token_pool_smaller_than_context(tmp_path: Path):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    data["sglang"]["context_length"] = 16384
    data["sglang"]["max_total_tokens"] = 8192

    with pytest.raises(ValidationError, match="max_total_tokens"):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


def test_asr_config_rejects_unknown_fields(tmp_path: Path):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    data["audio"]["mystery_gain"] = 99
    with pytest.raises(ValidationError, match="mystery_gain"):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


def test_asr_config_rejects_non_boolean_debug_replay(tmp_path: Path):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    data["debug"]["replay"] = "true"
    with pytest.raises(ValidationError, match="replay"):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


@pytest.mark.parametrize(
    "start",
    [-40.0, -30.0, -46.0],
)
def test_asr_config_allows_arbitrary_start_threshold(
    tmp_path: Path, start: float
):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    data["audio_trigger"]["start_threshold_dbfs"] = start
    data["vad"]["compute_wake_threshold_dbfs"] = min(-45.0, start - 5.0)
    config = load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)

    assert config.audio_trigger.start_threshold_dbfs == start


def test_asr_config_rejects_removed_release_threshold_field(tmp_path: Path):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    data["audio_trigger"]["release_threshold_dbfs"] = -46.0

    with pytest.raises(ValidationError, match="release_threshold_dbfs"):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


def test_asr_config_rejects_vad_wake_threshold_above_spl_start(tmp_path: Path):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    data["vad"]["compute_wake_threshold_dbfs"] = -39.0
    data["audio_trigger"]["start_threshold_dbfs"] = -40.0

    with pytest.raises(ValidationError, match="compute_wake_threshold_dbfs"):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


def test_asr_config_rejects_trim_pad_exceeding_no_voice_window(tmp_path: Path):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    data["recording"]["end_no_voice_trim_pad_ms"] = (
        data["recording"]["end_no_voice_duration_ms"] + 1
    )

    with pytest.raises(ValidationError, match="end_no_voice_trim_pad_ms"):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


def test_asr_config_wake_threshold_may_ignore_gating_when_trigger_disabled(
    tmp_path: Path,
):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    data["audio_trigger"]["enabled"] = False
    data["vad"]["compute_wake_threshold_dbfs"] = -10.0

    config = load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)

    assert config.vad.compute_gating_enabled is True


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("start_threshold_dbfs", float("-inf")),
        ("start_threshold_dbfs", float("nan")),
    ],
)
def test_asr_config_rejects_non_finite_audio_thresholds(
    tmp_path: Path, field: str, value: float
):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    data["audio_trigger"][field] = value

    with pytest.raises(ValidationError, match=field):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


def test_asr_config_requires_integer_capture_frame_samples(tmp_path: Path):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    data["audio"]["capture_frame_ms"] = 20.5
    with pytest.raises(ValidationError, match="capture_frame_ms"):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


@pytest.mark.parametrize("enabled", [True, False])
def test_asr_config_requires_binary_limit_to_fit_one_pcm_frame(
    tmp_path: Path, enabled: bool
):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    data["enabled"] = enabled
    data["transport"]["max_binary_frame_bytes"] = 1279

    with pytest.raises(ValidationError, match="max_binary_frame_bytes"):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


def test_asr_config_rejects_disabled_segment_overlap_prevention(tmp_path: Path):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    data["recording"]["prevent_segment_overlap"] = False

    with pytest.raises(ValidationError) as exc_info:
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)

    errors = exc_info.value.errors()
    assert any(
        error["loc"] == ("recording", "prevent_segment_overlap")
        and "True" in error["msg"]
        for error in errors
    )


@pytest.mark.parametrize("legacy_field,value", [("https_enabled", True), ("subject_alt_names", ["localhost"]), ("certificate_path", "server.crt")])
def test_asr_rejects_tls_fields_owned_by_shared_security(tmp_path, legacy_field, value):
    from backend.asr.config import load_asr_config
    data = _valid_config(tmp_path)
    data["browser_security"][legacy_field] = value
    with pytest.raises(ValidationError, match="Extra inputs"):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


@pytest.mark.parametrize(
    "missing_name",
    ["config.json", "tokenizer_config.json", "model.safetensors.index.json"],
)
def test_enabled_asr_requires_model_metadata_files(
    tmp_path: Path, missing_name: str
):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    (Path(data["sglang"]["model_path"]) / missing_name).unlink()

    with pytest.raises(ValidationError, match=missing_name):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


@pytest.mark.parametrize(
    "tokenizer_assets",
    [("tokenizer.json",), ("tokenizer.model",), ("vocab.json", "merges.txt")],
)
def test_enabled_asr_accepts_supported_tokenizer_vocabulary_assets(
    tmp_path: Path, tokenizer_assets: tuple[str, ...]
):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    model = Path(data["sglang"]["model_path"])
    (model / "vocab.json").unlink()
    (model / "merges.txt").unlink()
    for name in tokenizer_assets:
        (model / name).write_bytes(b"tokenizer-vocabulary")

    config = load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)

    assert config.enabled is True


def test_enabled_asr_rejects_tokenizer_metadata_without_vocabulary_assets(
    tmp_path: Path,
):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    model = Path(data["sglang"]["model_path"])
    (model / "vocab.json").unlink()
    (model / "merges.txt").unlink()

    with pytest.raises(ValidationError, match="tokenizer vocabulary assets"):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


def test_enabled_asr_requires_every_unique_indexed_shard(tmp_path: Path):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    model = Path(data["sglang"]["model_path"])
    (model / "model-00002-of-00002.safetensors").unlink()

    with pytest.raises(ValidationError, match="model-00002-of-00002.safetensors"):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


def test_enabled_asr_rejects_invalid_indexed_shard_name(tmp_path: Path):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    model = Path(data["sglang"]["model_path"])
    (model / "model.safetensors.index.json").write_text(
        json.dumps({"weight_map": {"a": ["not", "a", "path"]}}),
        encoding="utf-8",
    )

    with pytest.raises(ValidationError, match="invalid shard name"):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


@pytest.mark.parametrize(
    "unsafe_shard",
    ["../outside.safetensors", "weights/../../outside.safetensors", "/tmp/absolute.safetensors"],
)
def test_enabled_asr_rejects_unsafe_indexed_shard_path(
    tmp_path: Path, unsafe_shard: str
):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    model = Path(data["sglang"]["model_path"])
    (model / "model.safetensors.index.json").write_text(
        json.dumps({"weight_map": {"a": unsafe_shard}}), encoding="utf-8"
    )

    with pytest.raises(ValidationError, match="unsafe shard path"):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


def test_enabled_asr_requires_qwen3_asr_architecture(tmp_path: Path):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    model = Path(data["sglang"]["model_path"])
    (model / "config.json").write_text(
        json.dumps({"architectures": ["WrongArchitecture"]}), encoding="utf-8"
    )

    with pytest.raises(ValidationError, match="Qwen3ASRForConditionalGeneration"):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


def test_enabled_asr_rejects_unreadable_model_artifact(tmp_path: Path):
    if os.geteuid() == 0:
        pytest.skip("root can read mode-000 files")

    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    tokenizer = Path(data["sglang"]["model_path"]) / "tokenizer_config.json"
    tokenizer.chmod(0)

    with pytest.raises(ValidationError, match="not readable.*tokenizer_config.json"):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)


def test_disabled_asr_skips_local_model_artifact_validation(tmp_path: Path):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    data["enabled"] = False
    data["sglang"]["model_path"] = str(tmp_path / "does-not-exist")

    config = load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)

    assert config.enabled is False


def test_asr_config_file_accepts_home_spelling(tmp_path: Path, monkeypatch):
    from backend.asr.config import load_asr_config

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    data = _valid_config(home)
    data["enabled"] = False
    config_path = home / "asr.yaml"
    config_path.write_text(yaml.safe_dump(data), encoding="utf-8")

    config = load_asr_config("~/asr.yaml", project_root=home)

    assert config.enabled is False


@pytest.mark.parametrize("timeout", [0.0, -1.0, float("inf"), float("nan")])
def test_asr_config_requires_positive_finite_startup_timeout(
    tmp_path: Path, timeout: float
):
    from backend.asr.config import load_asr_config

    data = _valid_config(tmp_path)
    data["sglang"]["startup_timeout_seconds"] = timeout

    with pytest.raises(ValidationError, match="startup_timeout_seconds"):
        load_asr_config(_write_config(tmp_path, data), project_root=tmp_path)

