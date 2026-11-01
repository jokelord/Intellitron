"""Local startup checks must never depend on Web files or unrelated services."""
from pathlib import Path
import os
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def local_config(tmp_path, component):
    if component in ("sglang", "vllm"):
        own = {component: {"host":"127.0.0.1", "port":30000}}
        route = "infer"
    elif component == "asr":
        own, route = {"sglang":{"host":"127.0.0.1", "port":30003}}, "asr"
    else:
        own, route = {"frontend":{"host":"127.0.0.1", "dev_port":3000, "api_base_url":"/api/backend"}, "ocr":{"host":"127.0.0.1", "port":8118}}, "server"
    (tmp_path/"own.yaml").write_text(yaml.safe_dump(own))
    overall = tmp_path/"overall.yaml"
    overall.write_text(yaml.safe_dump({route:"own.yaml", "security":"DOES-NOT-EXIST.yaml", "vision":"UNRELATED.yaml"}))
    return overall


@pytest.mark.parametrize("component", ["sglang","vllm","asr","ocr","frontend"])
def test_component_cli_passes_without_web_or_other_optional_config(tmp_path, component):
    overall = local_config(tmp_path, component)
    result = subprocess.run([sys.executable,str(ROOT/"scripts/security_admin.py"),"--overall",str(overall),"--project-root",str(tmp_path),"preflight","--component",component], capture_output=True,text=True)
    assert result.returncode == 0, result.stderr
    assert not (tmp_path/"data").exists()


@pytest.mark.parametrize("component", ["sglang","vllm","asr","ocr","frontend"])
def test_component_rejects_its_own_nonloopback_bind(tmp_path, component):
    from backend.security.deployment import check_component_network
    overall = local_config(tmp_path, component)
    path = tmp_path/"own.yaml"
    data = yaml.safe_load(path.read_text())
    data["sglang" if component == "asr" else component]["host"] = "0.0.0.0"
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError, match="loopback"):
        check_component_network(component, overall_path=overall, project_root=tmp_path, environ={})


def test_component_requires_its_selected_config(tmp_path):
    from backend.security.deployment import check_component_network
    overall = tmp_path/"overall.yaml"
    overall.write_text("infer: missing.yaml\n")
    with pytest.raises(FileNotFoundError):
        check_component_network("sglang", overall_path=overall, project_root=tmp_path, environ={})


def test_real_frontend_launcher_reaches_loopback_npm_without_security(tmp_path):
    import shutil
    scripts=tmp_path/"scripts"; scripts.mkdir()
    for name in ("5_start_frontend.sh","_workspace_paths.sh","_security_preflight.sh","security_admin.py"):
        shutil.copy2(ROOT/"scripts"/name,scripts/name)
    overall=local_config(tmp_path,"frontend")
    python=tmp_path/".sglang/bin/python"; python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n'); python.chmod(0o755)
    (tmp_path/"frontend/node_modules").mkdir(parents=True)
    binary=tmp_path/"bin"; binary.mkdir()
    npm=binary/"npm"
    npm.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$NPM_ARGS_FILE"\n'); npm.chmod(0o755)
    marker=tmp_path/"npm.args"
    env={**os.environ,"PYTHONPATH":str(ROOT),"LLM_OVERALL_CONFIG":str(overall),"PATH":str(binary)+os.pathsep+os.environ["PATH"],"NPM_ARGS_FILE":str(marker)}
    result=subprocess.run(["bash",str(scripts/"5_start_frontend.sh")],env=env,capture_output=True,text=True)
    assert result.returncode==0,result.stderr
    assert marker.read_text().splitlines()==["run build","start -- --hostname 127.0.0.1 --port 3000"]
    assert not (tmp_path/"data/security").exists()


@pytest.mark.parametrize("enabled", [True, False])
def test_backend_component_preflight_without_web_materials_respects_local_flag(tmp_path, enabled):
    from test_access_security_deployment import deployment_fixture
    cfg, overall = deployment_fixture(tmp_path)
    policy = tmp_path / "security.yaml"
    raw = yaml.safe_load(policy.read_text())
    raw["security"]["access"]["local_admin_bypass"] = enabled
    policy.write_text(yaml.safe_dump(raw))
    before = {path.relative_to(tmp_path): path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    env = {key:value for key,value in os.environ.items() if key not in ("LLM_OVERALL_CONFIG", "CONFIG_OVERALL_PATH")}
    result = subprocess.run([sys.executable, str(ROOT/"scripts/security_admin.py"), "--overall", str(overall),
        "--project-root", str(tmp_path), "preflight", "--component", "backend"],
        env=env, capture_output=True, text=True)
    assert (result.returncode == 0) is enabled, result.stderr
    after = {path.relative_to(tmp_path): path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    assert before == after
    assert not cfg.gateway.shared_secret_file.exists()
    assert not cfg.access.password_book_file.exists()


@pytest.mark.parametrize("override", [{"BACKEND_HOST_OVERRIDE":"0.0.0.0"}, {"BACKEND_WORKERS_OVERRIDE":"2"}])
def test_backend_local_preflight_still_rejects_invalid_network_or_workers(tmp_path, override):
    from test_access_security_deployment import deployment_fixture
    _, overall = deployment_fixture(tmp_path)
    env = {key:value for key,value in os.environ.items() if key not in ("LLM_OVERALL_CONFIG", "CONFIG_OVERALL_PATH")}
    env.update(override)
    result = subprocess.run([sys.executable, str(ROOT/"scripts/security_admin.py"), "--overall", str(overall),
        "--project-root", str(tmp_path), "preflight", "--component", "backend"],
        env=env, capture_output=True, text=True)
    assert result.returncode != 0
    assert "loopback" in result.stderr or "worker" in result.stderr or "127.0.0.1" in result.stderr


def test_real_backend_launcher_passes_local_preflight_then_stops_before_service_start(tmp_path):
    import shutil
    from test_access_security_deployment import deployment_fixture
    cfg, overall = deployment_fixture(tmp_path)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("4_start_backend.sh", "_workspace_paths.sh", "_security_preflight.sh", "security_admin.py"):
        shutil.copy2(ROOT / "scripts" / name, scripts / name)
    python = tmp_path / ".sglang/bin/python"
    python.parent.mkdir(parents=True)
    # Stop at the launcher's first metadata read, well before optional services,
    # port cleanup, inference discovery or the actual backend process startup.
    python.write_text('#!/bin/sh\nif [ "$1" = "-" ]; then\n  printf ready > "$BACKEND_METADATA_MARKER"\n  exit 73\nfi\nexec ' + sys.executable + ' "$@"\n')
    python.chmod(0o755)
    (python.parent / "activate").write_text("")
    marker = tmp_path / "metadata-reached"
    env = {key:value for key,value in os.environ.items() if key != "CONFIG_OVERALL_PATH"}
    env.update(PYTHONPATH=str(ROOT), LLM_OVERALL_CONFIG=str(overall), BACKEND_METADATA_MARKER=str(marker))
    result = subprocess.run(["bash", str(scripts / "4_start_backend.sh")], env=env, capture_output=True, text=True)
    assert marker.read_text() == "ready", result.stderr
    assert result.returncode != 0  # Intentionally stopped by the test interpreter.
    assert not cfg.access.password_book_file.exists()
    assert not cfg.gateway.shared_secret_file.exists()
    assert not cfg.tls.private_key_path.exists()
