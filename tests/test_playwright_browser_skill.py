from pathlib import Path
from dataclasses import replace
import fcntl
import importlib.util
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from backend.config import get_config
from backend.security.capabilities import build_session_capability
from backend.security.process_supervisor import ProcessSupervisor
from backend.tools.sys_ops import exec_command


REPO_ROOT = Path(__file__).parents[1]
LAUNCHER = REPO_ROOT / "backend" / "skills" / "playwright-browser" / "scripts" / "playwright-browser"


def _load_browser_skill_module():
    path = LAUNCHER.parents[1] / "playwright_browser.py"
    spec = importlib.util.spec_from_file_location("playwright_browser_skill_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _playwright_node_executable() -> str:
    from playwright._impl._driver import compute_driver_executable

    node_path, _ = compute_driver_executable()
    node = Path(node_path)
    if not node.is_file():
        pytest.skip(f"Playwright bundled Node runtime is unavailable: {node}")
    return str(node)


def _run_snapshot_script(skill, scenario: str):
    harness = r"""
const collect = eval(`(${process.argv[1]})`);
class Element {
    constructor(name, options = {}) {
        this.name = name;
        this.tagName = (options.tag || 'button').toUpperCase();
        this.nodeType = 1;
        this.parentElement = options.parent || null;
        this.rootHost = options.rootHost || null;
        this.attrs = {...(options.attrs || {})};
        if (options.typeAttribute !== undefined) this.attrs.type = options.typeAttribute;
        this.innerText = options.text || '';
        this.type = options.effectiveType || this.attrs.type || (this.tagName === 'INPUT' ? 'text' : '');
        this.width = options.width === undefined ? 100 : options.width;
        this.height = options.height === undefined ? 20 : options.height;
        this.display = options.display || 'block';
        this.visibility = options.visibility || 'visible';
        this.disabled = Boolean(options.disabled);
        this.candidate = options.candidate !== false;
        this.childNodes = options.children || [];
    }
    getAttribute(name) {
        return Object.prototype.hasOwnProperty.call(this.attrs, name) ? this.attrs[name] : null;
    }
    hasAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attrs, name); }
    matches(selector) { return selector === ':disabled' ? this.disabled : this.candidate; }
    getBoundingClientRect() { return {width: this.width, height: this.height}; }
    getClientRects() { return this.width > 0 && this.height > 0 ? [{}] : []; }
    getRootNode() { return this.rootHost ? {host: this.rootHost} : {host: null}; }
    setAttribute(name, value) { this.attrs[name] = value; }
    removeAttribute(name) { delete this.attrs[name]; }
}
global.Node = {ELEMENT_NODE: 1, TEXT_NODE: 3};
global.documentOldRefs = [];
global.document = {
    querySelectorAll: () => global.documentOldRefs,
    createRange: () => ({
        selectNode() {},
        getBoundingClientRect() { return {width: 10, height: 10}; },
    }),
};
global.window = {
    getComputedStyle: element => ({display: element.display, visibility: element.visibility}),
};
const snapshotOptions = {
    candidateSelector: 'candidate-selector',
    fillableTypes: ['text', 'search', 'email'],
    buttonTypes: ['submit', 'button'],
    hiddenTypes: ['hidden'],
    maxSnapshotElements: 80,
    maxScanElements: 500,
};
""" + scenario
    result = subprocess.run(
        [_playwright_node_executable(), "-e", harness, skill._SNAPSHOT_EVALUATE_SCRIPT],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


class _FakeElement:
    def __init__(
        self,
        *,
        tag: str,
        visible: bool = True,
        enabled: bool = True,
        editable: bool = False,
        element_type: str | None = None,
        role: str | None = None,
        label: str = "",
        placeholder: str | None = None,
        href: str | None = None,
    ):
        self.tag = tag
        self.visible = visible
        self.enabled = enabled
        self.editable = editable
        self.element_type = element_type
        self.role = role
        self.label = label
        self.placeholder = placeholder
        self.href = href
        self.ref = None
        self.fill_calls = []

    def evaluate(self, expression, *args):
        if "setAttribute" in expression:
            self.ref = args[0]
            return None
        if "tagName" in expression:
            return self.tag
        raise AssertionError(f"unexpected evaluate expression: {expression}")

    def get_attribute(self, name):
        return {
            "role": self.role,
            "type": self.element_type,
            "aria-label": self.label or None,
            "placeholder": self.placeholder,
            "value": self.label if self.tag == "input" else None,
            "href": self.href,
            "readonly": None,
        }.get(name)

    def inner_text(self, timeout=None):
        return self.label

    def is_visible(self):
        return self.visible

    def is_enabled(self):
        return self.enabled

    def is_editable(self):
        return self.editable

    def fill(self, value, **kwargs):
        self.fill_calls.append((value, kwargs))


class _FailingFillElement(_FakeElement):
    def fill(self, value, **kwargs):
        raise TimeoutError("locator.fill timed out while the page changed")


class _FakeCollection:
    def __init__(self, elements):
        self.elements = elements

    def count(self):
        return len(self.elements)

    def nth(self, index):
        return self.elements[index]


class _FakePage:
    def __init__(self, elements):
        self.url = "https://example.test"
        self.elements = elements

    def title(self):
        return "Example"

    def locator(self, selector):
        if selector == "[data-agent-ref]":
            return _FakeCollection(self.elements)
        if selector.startswith('[data-agent-ref="'):
            ref = selector.split('"', 2)[1]
            return _FakeSingleLocator(next((item for item in self.elements if item.ref == ref), None))
        return _FakeCollection(self.elements)


class _FakeKeyboard:
    def __init__(self, events):
        self.events = events

    def press(self, key):
        self.events.append(("press", key))


class _NavigatingFakePage(_FakePage):
    def __init__(self, elements, events):
        super().__init__(elements)
        self.events = events
        self.keyboard = _FakeKeyboard(events)

    def wait_for_load_state(self, state, *, timeout):
        self.events.append(("wait_for_load_state", state, timeout))


class _FakeSingleLocator:
    def __init__(self, element):
        self.element = element

    @property
    def first(self):
        return self

    def count(self):
        return 0 if self.element is None else 1

    def is_visible(self):
        return self.element.is_visible()

    def is_enabled(self):
        return self.element.is_enabled()

    def is_editable(self):
        return self.element.is_editable()

    def get_attribute(self, name):
        return self.element.get_attribute(name)

    def evaluate(self, expression, *args):
        return self.element.evaluate(expression, *args)

    def fill(self, value, **kwargs):
        return self.element.fill(value, **kwargs)


class _BatchOnlyCollection:
    def __init__(self):
        self.evaluate_all_calls = 0

    def evaluate_all(self, expression, options=None):
        self.evaluate_all_calls += 1
        return {
            "elements": [
                {
                    "ref": "e1",
                    "tag": "input",
                    "type": "search",
                    "role": "textbox",
                    "visible": True,
                    "enabled": True,
                    "editable": True,
                    "readonly": False,
                    "label": "Search",
                    "href": None,
                    "actions": "fill,type",
                },
                {
                    "ref": "e2",
                    "tag": "a",
                    "type": None,
                    "role": "link",
                    "visible": True,
                    "enabled": True,
                    "editable": False,
                    "readonly": False,
                    "label": "Docs",
                    "href": "/docs",
                    "actions": "click",
                },
            ],
            "limited": False,
        }

    def count(self):
        raise AssertionError("snapshot must not make per-element Playwright round trips")

    def nth(self, index):
        raise AssertionError("snapshot must not make per-element Playwright round trips")


class _BatchOnlyPage:
    url = "https://example.test/batch"

    def __init__(self):
        self.collection = _BatchOnlyCollection()
        self.selectors = []

    def title(self):
        return "Batch snapshot"

    def locator(self, selector):
        self.selectors.append(selector)
        return self.collection


def _runtime_with_fake_page(skill, elements):
    runtime = skill.BrowserRuntime.__new__(skill.BrowserRuntime)
    runtime.session_id = "test-session"
    runtime.headless = True
    runtime._playwright = None
    runtime._context = SimpleNamespace(pages=[_FakePage(elements)])
    runtime._current_page_index = 0
    return runtime


def test_snapshot_collects_element_metadata_in_one_batch_without_per_element_ipc():
    skill = _load_browser_skill_module()
    runtime = skill.BrowserRuntime.__new__(skill.BrowserRuntime)
    runtime.session_id = "batch-snapshot-session"
    runtime.headless = True
    runtime._playwright = None
    page = _BatchOnlyPage()
    runtime._context = SimpleNamespace(pages=[page])
    runtime._current_page_index = 0

    snapshot = runtime.snapshot()

    assert "Page URL: https://example.test/batch" in snapshot
    assert "- e1: textbox type=search visible=true enabled=true editable=true actions=fill,type label='Search'" in snapshot
    assert "- e2: link visible=true enabled=true editable=false actions=click label='Docs' -> /docs" in snapshot
    assert page.collection.evaluate_all_calls == 1
    assert len(page.selectors) == 1
    assert "[data-agent-ref]" in page.selectors[0]


def test_batch_snapshot_preserves_default_text_input_editability():
    skill = _load_browser_skill_module()
    result = _run_snapshot_script(
        skill,
        r"""
const result = collect([
    new Element('default-input', {tag: 'input', attrs: {'aria-label': 'Default text'}}),
], snapshotOptions);
process.stdout.write(JSON.stringify(result));
""",
    )
    metadata = result["elements"][0]

    assert metadata == {
        "ref": "e1",
        "tag": "input",
        "type": None,
        "role": "input",
        "visible": True,
        "enabled": True,
        "editable": True,
        "readonly": False,
        "label": "Default text",
        "href": None,
        "actions": "fill,type",
    }


def test_snapshot_script_clears_shadow_old_refs_before_reassigning_unique_refs():
    skill = _load_browser_skill_module()

    result = _run_snapshot_script(
        skill,
        r"""
const oldShadowTarget = new Element('old', {attrs: {'aria-label': 'Old'}});
collect([oldShadowTarget], snapshotOptions);
oldShadowTarget.candidate = false;
const newTarget = new Element('new', {attrs: {'aria-label': 'New'}});
const second = collect([oldShadowTarget, newTarget], snapshotOptions);
const resolved = [oldShadowTarget, newTarget].find(
    element => element.getAttribute('data-agent-ref') === 'e1'
);
process.stdout.write(JSON.stringify({
    second,
    oldRef: oldShadowTarget.getAttribute('data-agent-ref'),
    newRef: newTarget.getAttribute('data-agent-ref'),
    resolvedName: resolved && resolved.name,
}));
""",
    )

    assert result == {
        "second": {
            "elements": [
                {
                    "ref": "e1",
                    "tag": "button",
                    "type": None,
                    "role": "button",
                    "visible": True,
                    "enabled": True,
                    "editable": False,
                    "readonly": False,
                    "label": "New",
                    "href": None,
                    "actions": "click",
                }
            ],
            "limited": False,
        },
        "oldRef": None,
        "newRef": "e1",
        "resolvedName": "new",
    }


def test_snapshot_script_matches_playwright_visibility_and_keeps_hidden_file_input():
    skill = _load_browser_skill_module()

    result = _run_snapshot_script(
        skill,
        r"""
const visibleChild = new Element('child', {tag: 'span', candidate: false, width: 12, height: 8});
const elements = [
    new Element('zero-zero', {attrs: {'aria-label': 'zero-zero'}, width: 0, height: 0}),
    new Element('zero-wide', {attrs: {'aria-label': 'zero-wide'}, width: 0, height: 20}),
    new Element('zero-high', {attrs: {'aria-label': 'zero-high'}, width: 20, height: 0}),
    new Element('hidden-submit', {
        tag: 'input', typeAttribute: 'submit', attrs: {'aria-label': 'hidden-submit'}, display: 'none',
    }),
    new Element('contents', {
        attrs: {'aria-label': 'contents'}, width: 0, height: 0, display: 'contents', children: [visibleChild],
    }),
    new Element('file', {
        tag: 'input', typeAttribute: 'file', attrs: {'aria-label': 'file'}, display: 'none', width: 0, height: 0,
    }),
];
const snapshot = collect(elements, snapshotOptions);
process.stdout.write(JSON.stringify(snapshot));
""",
    )

    assert [item["label"] for item in result["elements"]] == ["contents", "file"]
    assert result["elements"][0]["visible"] is True
    assert result["elements"][1]["visible"] is False
    assert result["elements"][1]["actions"] == "upload"


def test_snapshot_script_preserves_exact_scan_and_exposed_limits():
    skill = _load_browser_skill_module()

    result = _run_snapshot_script(
        skill,
        r"""
const staleNonCandidates = Array.from({length: 25}, (_, index) => new Element(`stale-${index}`, {
    candidate: false, attrs: {'data-agent-ref': `e${index + 1}`, 'aria-label': `stale-${index}`},
}));
const scanCandidates = Array.from({length: 501}, (_, index) => new Element(`scan-${index + 1}`, {
    attrs: {'aria-label': `scan-${index + 1}`}, display: index < 499 ? 'none' : 'block',
}));
const scanLimited = collect([...staleNonCandidates, ...scanCandidates], snapshotOptions);
const exposedLimited = collect(
    Array.from({length: 81}, (_, index) => new Element(`visible-${index + 1}`, {
        attrs: {'aria-label': `visible-${index + 1}`},
    })),
    snapshotOptions,
);
process.stdout.write(JSON.stringify({scanLimited, exposedLimited}));
""",
    )

    assert [item["label"] for item in result["scanLimited"]["elements"]] == ["scan-500"]
    assert result["scanLimited"]["limited"] is True
    assert len(result["exposedLimited"]["elements"]) == 80
    assert result["exposedLimited"]["elements"][-1]["ref"] == "e80"
    assert result["exposedLimited"]["limited"] is True


def test_snapshot_script_uses_nearest_aria_disabled_and_crosses_shadow_host():
    skill = _load_browser_skill_module()

    result = _run_snapshot_script(
        skill,
        r"""
const disabledAncestor = new Element('disabled-ancestor', {
    candidate: false, attrs: {'aria-disabled': 'true'},
});
const explicitFalse = new Element('explicit-false', {
    parent: disabledAncestor, attrs: {'aria-label': 'explicit-false', 'aria-disabled': 'false'},
});
const inheritedTrue = new Element('inherited-true', {
    parent: disabledAncestor, attrs: {'aria-label': 'inherited-true'},
});
const shadowHost = new Element('shadow-host', {
    candidate: false, attrs: {'aria-disabled': 'true'},
});
const shadowChild = new Element('shadow-child', {
    rootHost: shadowHost, attrs: {'aria-label': 'shadow-child'},
});
const snapshot = collect([explicitFalse, inheritedTrue, shadowChild], snapshotOptions);
process.stdout.write(JSON.stringify(snapshot));
""",
    )

    assert {item["label"]: item["enabled"] for item in result["elements"]} == {
        "explicit-false": True,
        "inherited-true": False,
        "shadow-child": False,
    }


@pytest.mark.parametrize("disconnect_error", [BrokenPipeError, ConnectionResetError])
@pytest.mark.parametrize("stop_command", ["close-all", "__shutdown__"])
def test_daemon_survives_disconnected_response_and_honors_later_stop(
    monkeypatch, tmp_path, disconnect_error, stop_command
):
    skill = _load_browser_skill_module()
    socket_path = tmp_path / "browser.sock"

    class _Connection:
        def __init__(self, command, *, fail_send=False):
            self.incoming = [(json.dumps({"command": command}) + "\n").encode("utf-8")]
            self.fail_send = fail_send
            self.outgoing = []

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return False

        def settimeout(self, timeout):
            self.timeout = timeout

        def recv(self, size):
            return self.incoming.pop(0) if self.incoming else b""

        def sendall(self, payload):
            if self.fail_send:
                raise disconnect_error("client disconnected")
            self.outgoing.append(payload)

    disconnected = _Connection("slow-command", fail_send=True)
    stopper = _Connection(stop_command)

    class _Server:
        def __init__(self):
            self.connections = [disconnected, stopper]
            self.closed = False

        def bind(self, path):
            Path(path).touch()

        def listen(self, backlog):
            self.backlog = backlog

        def accept(self):
            return self.connections.pop(0), None

        def close(self):
            self.closed = True

    server = _Server()

    class _Runtime:
        instances = []

        def __init__(self, session_id, *, headless):
            self.commands = []
            self.closed = False
            self.__class__.instances.append(self)

        def execute(self, command):
            self.commands.append(command)
            return f"completed:{command}"

        def close(self):
            self.closed = True

    monkeypatch.setattr(skill, "_socket_path", lambda session_id: socket_path)
    monkeypatch.setattr(skill, "_ensure_state_dirs", lambda: None)
    monkeypatch.setattr(skill, "_reject_symlink_components", lambda path: None)
    monkeypatch.setattr(skill.socket, "socket", lambda *args, **kwargs: server)
    monkeypatch.setattr(skill, "BrowserRuntime", _Runtime)

    assert skill._run_daemon("disconnect-session", headless=True) == 0

    runtime = _Runtime.instances[0]
    expected_commands = ["slow-command"]
    if stop_command == "close-all":
        expected_commands.append("close-all")
    assert runtime.commands == expected_commands
    assert runtime.closed is True
    assert server.closed is True
    payload = json.loads(stopper.outgoing[0].decode("utf-8"))
    assert payload["ok"] is True


def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.01)
    return predicate()


@pytest.fixture
def local_browser_daemon(tmp_path, monkeypatch):
    # Exercise the real CLI and daemon with an inert substitute for Chromium.
    monkeypatch.delenv("AGENT_PLAYWRIGHT_PROFILE_DIR", raising=False)
    monkeypatch.delenv("AGENT_PLAYWRIGHT_EXECUTABLE_PATH", raising=False)
    playwright = tmp_path / "playwright"
    playwright.mkdir()
    (playwright / "__init__.py").touch()
    (playwright / "sync_api.py").write_text(
        """
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

root = Path(os.environ["BROWSER_TEST_STATE"])

from builtins import TimeoutError

def wait_for_event(*args, **kwargs):
    raise TimeoutError

class Page:
    def evaluate(self, expression):
        if expression in {"active", "hold"}:
            if expression == "active":
                child = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(12)"],
                    start_new_session=True,
                )
                (root / "detached-pid").write_text(str(child.pid))
            (root / expression).write_text(str(os.getpid()))
            deadline = time.monotonic() + 8
            while not (root / "release").exists() and time.monotonic() < deadline:
                time.sleep(.01)
            (root / (expression + "-applied")).touch()
        elif expression == "queued":
            (root / "queued-applied").touch()
        return os.getpid()

def sync_playwright():
    context = SimpleNamespace(pages=[Page()], close=lambda: None, is_closed=lambda: False,
                              wait_for_event=wait_for_event)
    driver = SimpleNamespace(
        chromium=SimpleNamespace(launch_persistent_context=lambda **kwargs: context),
        stop=lambda: None,
    )
    return SimpleNamespace(start=lambda: driver)
""",
        encoding="utf-8",
    )
    skill = _load_browser_skill_module()
    env = {**os.environ, "PYTHONPATH": str(tmp_path), "BROWSER_TEST_STATE": str(tmp_path)}
    script = Path(skill.__file__).resolve()
    session_ids = [f"browser-stop-test-{uuid4().hex}" for _ in range(2)]

    def cli(session_id, *args):
        return [sys.executable, str(script), "--session-id", session_id, "--headless", *args]

    def evaluate(session_id, expression="pid"):
        result = subprocess.run(cli(session_id, "eval", expression), env=env,
                                capture_output=True, text=True, timeout=12)
        assert result.returncode == 0, result.stderr
        return int(result.stdout)

    try:
        yield SimpleNamespace(cli=cli, evaluate=evaluate, env=env, sessions=session_ids,
                              skill=skill, state=tmp_path, script=script)
    finally:
        (tmp_path / "release").touch()
        for session_id in session_ids:
            path = skill._socket_path(session_id)
            if path.exists():
                try:
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                        conn.settimeout(2)
                        conn.connect(str(path))
                        conn.sendall(b'{"command":"__shutdown__"}\n')
                        conn.recv(1024)
                except (ConnectionRefusedError, FileNotFoundError):
                    path.unlink(missing_ok=True)
            _wait_until(lambda: not path.exists())
            for artifact in path.parent.glob(f"{path.stem}.*"):
                artifact.unlink(missing_ok=True)
            shutil.rmtree(skill._profile_path(session_id), ignore_errors=True)
            (skill._LOG_ROOT / f"{path.stem}.log").unlink(missing_ok=True)
        detached = tmp_path / "detached-pid"
        if detached.exists():
            try:
                fd = os.pidfd_open(int(detached.read_text()))
                try:
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
                finally:
                    os.close(fd)
            except ProcessLookupError:
                pass


def _process_has_exited(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
    except FileNotFoundError:
        return True


def test_stop_retires_active_browser_command_and_its_detached_browser(local_browser_daemon):
    browser = local_browser_daemon
    session_id, sibling = browser.sessions
    sibling_pid = browser.evaluate(sibling)
    abort = threading.Event()
    results = []
    supervisor = ProcessSupervisor(max_output_bytes=4096, termination_grace_seconds=0.1)
    worker = threading.Thread(target=lambda: results.append(supervisor.run_argv(
        browser.cli(session_id, "eval", "active"), cwd=None, env=browser.env,
        timeout=12, check_abort=abort.is_set,
    )))
    worker.start()
    try:
        started = browser.state / "active"
        assert _wait_until(started.exists)
        daemon_pid = int(started.read_text())
        detached_pid = int((browser.state / "detached-pid").read_text())
        abort.set()
        worker.join(timeout=3)
        assert results and results[0].aborted
        assert _wait_until(lambda: _process_has_exited(daemon_pid), timeout=1)
        assert _wait_until(lambda: _process_has_exited(detached_pid), timeout=1)
        (browser.state / "release").touch()
        replacement_pid = browser.evaluate(session_id)
        assert replacement_pid != daemon_pid
        assert browser.evaluate(session_id) == replacement_pid
        assert browser.evaluate(sibling) == sibling_pid
        assert not (browser.state / "active-applied").exists()
    finally:
        abort.set()
        worker.join(timeout=3)


@pytest.mark.parametrize("queued_command", ["eval queued", "__shutdown__"])
def test_disconnected_queued_browser_command_is_dropped_without_reset(
    local_browser_daemon, queued_command,
):
    browser = local_browser_daemon
    session_id = browser.sessions[0]
    daemon_pid = browser.evaluate(session_id)
    path = str(browser.skill._socket_path(session_id))
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as current:
        current.settimeout(5)
        current.connect(path)
        current.sendall(b'{"command":"eval hold"}\n')
        assert _wait_until((browser.state / "hold").exists)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as queued:
            queued.connect(path)
            queued.sendall((json.dumps({"command": queued_command}) + "\n").encode())
        (browser.state / "release").touch()
        assert json.loads(current.recv(1024)) == {"ok": True, "result": str(daemon_pid)}
    assert browser.evaluate(session_id) == daemon_pid
    assert not (browser.state / "queued-applied").exists()


def test_browser_cli_retires_legacy_daemon_before_executing(local_browser_daemon):
    browser = local_browser_daemon
    session_id = browser.sessions[0]
    # A previously launched daemon still accepts the one-command wire format.
    # The new CLI must retire it before sending any browser action through it.
    legacy = subprocess.Popen(
        [sys.executable, "-c",
         'import runpy, sys; sys.exit(runpy.run_path(sys.argv[1])["_run_daemon"](sys.argv[2], headless=True))',
         str(browser.script), session_id],
        env=browser.env, start_new_session=True,
    )
    try:
        assert _wait_until(browser.skill._socket_path(session_id).exists)
        assert browser.evaluate(session_id) != legacy.pid
        assert legacy.wait(timeout=3) == 0
    finally:
        if legacy.poll() is None:
            legacy.kill()
            legacy.wait(timeout=3)


def test_browser_cli_sends_no_action_if_legacy_shutdown_fails(local_browser_daemon):
    browser = local_browser_daemon
    session_id = browser.sessions[0]
    path = browser.skill._socket_path(session_id)
    browser.skill._ensure_state_dirs()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.settimeout(3)
        listener.bind(str(path))
        listener.listen()
        client = subprocess.Popen(browser.cli(session_id, "eval", "queued"), env=browser.env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        commands = []
        try:
            for response in (
                {"ok": False, "error": "unsupported browser subcommand: __caller_cancellation__"},
                {"ok": False, "error": "shutdown denied"},
            ):
                conn, _ = listener.accept()
                with conn, conn.makefile("r") as request:
                    commands.append(json.loads(request.readline())["command"])
                    conn.sendall((json.dumps(response) + "\n").encode())
            _, stderr = client.communicate(timeout=3)
            assert client.returncode != 0
            assert "legacy browser skill daemon could not shut down" in stderr
            assert commands == ["__caller_cancellation__", "__shutdown__"]
            listener.setblocking(False)
            with pytest.raises(BlockingIOError):
                listener.accept()
        finally:
            if client.poll() is None:
                client.kill()
                client.communicate(timeout=3)
            path.unlink(missing_ok=True)


def test_supervisor_does_not_wait_past_cli_startup_deadline(local_browser_daemon):
    browser = local_browser_daemon
    session_id = browser.sessions[0]
    path = browser.skill._socket_path(session_id)
    browser.skill._ensure_state_dirs()
    with path.with_suffix(".runtime-lock").open("w") as lease:
        fcntl.flock(lease, fcntl.LOCK_EX)
        process = subprocess.run(
            [sys.executable, str(browser.script), "--daemon", "--session-id", session_id,
             "--startup-deadline", str(time.monotonic() + 0.2)],
            env=browser.env, capture_output=True, text=True, timeout=3,
        )
    assert process.returncode != 0
    assert "previous browser runtime is still shutting down" in process.stderr
    assert not path.exists()
    assert browser.evaluate(session_id) > 0


def test_allowlisted_launcher_cannot_start_a_daemon_runtime(local_browser_daemon):
    browser = local_browser_daemon
    session_id = browser.sessions[0]
    process = subprocess.Popen(
        [str(LAUNCHER), "--daemon-runtime", "--session-id", session_id],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        assert _wait_until(lambda: process.poll() is not None, timeout=1)
        _, stderr = process.communicate(timeout=2)
        assert process.returncode != 0
        assert "browser daemon flags are internal" in stderr
        assert not browser.skill._socket_path(session_id).exists()
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=2)


def test_fill_rejects_visible_submit_as_non_editable_without_calling_playwright_fill():
    skill = _load_browser_skill_module()
    submit = _FakeElement(
        tag="input",
        element_type="submit",
        label="Search",
        visible=True,
        editable=False,
    )
    submit.ref = "e1"
    runtime = _runtime_with_fake_page(skill, [submit])

    with pytest.raises(skill.BrowserSkillError) as exc_info:
        runtime.execute('fill e1 "广州番禺9月14恶意伤人事件"')

    assert exc_info.value.code == "element_not_editable"
    assert "input[type=submit]" in str(exc_info.value)
    assert submit.fill_calls == []


def test_press_enter_retries_snapshot_after_navigation_context_is_destroyed():
    skill = _load_browser_skill_module()
    events = []
    page = _NavigatingFakePage([], events)
    runtime = skill.BrowserRuntime.__new__(skill.BrowserRuntime)
    runtime.session_id = "press-navigation-session"
    runtime.headless = True
    runtime._playwright = None
    runtime._context = SimpleNamespace(pages=[page])
    runtime._current_page_index = 0

    snapshots = iter(
        [
            skill.BrowserSkillError(
                "snapshot failed: Error: Locator.evaluate_all: Execution context was destroyed, "
                "most likely because of a navigation"
            ),
            "Page URL: https://example.test/search\nPage title: Search",
        ]
    )

    def snapshot():
        result = next(snapshots)
        if isinstance(result, Exception):
            raise result
        return result

    runtime.snapshot = snapshot

    assert runtime.execute("press Enter") == "Page URL: https://example.test/search\nPage title: Search"
    assert events == [
        ("press", "Enter"),
        ("wait_for_load_state", "domcontentloaded", skill._NAVIGATION_WAIT_TIMEOUT_MS),
    ]


def test_fill_uses_bounded_timeout_for_an_editable_control():
    skill = _load_browser_skill_module()
    text_input = _FakeElement(
        tag="input",
        element_type="search",
        editable=True,
        placeholder="Search",
    )
    text_input.ref = "e1"
    runtime = _runtime_with_fake_page(skill, [text_input])
    runtime.snapshot = lambda: "snapshot"

    runtime.execute('fill e1 "query"')

    assert text_input.fill_calls == [("query", {"timeout": skill._ACTION_TIMEOUT_MS})]


def test_fill_runtime_failure_is_structured_and_includes_recovery_hint():
    skill = _load_browser_skill_module()
    text_input = _FailingFillElement(
        tag="input",
        element_type="search",
        editable=True,
        placeholder="Search",
    )
    text_input.ref = "e1"
    runtime = _runtime_with_fake_page(skill, [text_input])

    with pytest.raises(skill.BrowserSkillError) as exc_info:
        runtime.execute('fill e1 "query"')

    assert exc_info.value.code == "browser_action_failed"
    assert exc_info.value.details["ref"] == "e1"
    assert "snapshot" in exc_info.value.details["hint"]


def test_browser_error_response_contains_stable_code_and_details():
    skill = _load_browser_skill_module()

    class _FailingRuntime:
        def execute(self, command):
            raise skill.BrowserSkillError(
                "element e1 is not editable",
                code="element_not_editable",
                details={"ref": "e1", "hint": "choose a textbox"},
            )

    class _Connection:
        def __init__(self):
            self.incoming = [b'{"command":"fill e1 text"}\n']
            self.outgoing = []

        def settimeout(self, timeout):
            self.timeout = timeout

        def recv(self, size):
            return self.incoming.pop(0) if self.incoming else b""

        def sendall(self, payload):
            self.outgoing.append(payload)

    connection = _Connection()
    skill._handle_connection(connection, _FailingRuntime())
    payload = json.loads(connection.outgoing[0].decode("utf-8"))

    assert payload == {
        "ok": False,
        "code": "element_not_editable",
        "error": "element e1 is not editable",
        "details": {"ref": "e1", "hint": "choose a textbox"},
    }


def test_browser_skill_launcher_uses_sglang_playwright_despite_runtime_overrides(
    tmp_path,
):
    invalid_node = tmp_path / "not-an-executable"
    result = subprocess.run(
        [str(LAUNCHER), "--probe-runtime"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        env={
            **os.environ,
            "VIRTUAL_ENV": str(tmp_path / "agent-environment"),
            "PYTHONPATH": str(tmp_path / "agent-pythonpath"),
            "PLAYWRIGHT_BROWSERS_PATH": str(tmp_path / "browser-cache"),
            "PLAYWRIGHT_NODEJS_PATH": str(invalid_node),
        },
    )

    assert result.returncode == 0, result.stderr
    assert f"python={REPO_ROOT / '.sglang' / 'bin' / 'python'}" in result.stdout
    assert f"prefix={REPO_ROOT / '.sglang'}" in result.stdout
    assert "virtual_env=<unset>" in result.stdout
    assert "playwright=" in result.stdout
    assert "site-packages/playwright" in result.stdout
    assert "chromium=" in result.stdout


def test_browser_skill_launcher_preserves_agent_path_and_gui_environment(
    tmp_path,
):
    repository = tmp_path / "repository"
    launcher = (
        repository
        / "backend"
        / "skills"
        / "playwright-browser"
        / "scripts"
        / "playwright-browser"
    )
    launcher.parent.mkdir(parents=True)
    shutil.copy2(LAUNCHER, launcher)

    python = repository / ".sglang" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text("#!/bin/sh\nexec env\n", encoding="utf-8")
    python.chmod(0o755)

    agent_bin = tmp_path / "agent-bin"
    agent_bin.mkdir()
    agent_path = os.pathsep.join((str(agent_bin), "/usr/bin", "/bin"))
    home = str(tmp_path / "home")
    gui_environment = {
        "DISPLAY": ":77",
        "WAYLAND_DISPLAY": "wayland-test",
        "XAUTHORITY": str(tmp_path / "xauthority"),
        "XDG_RUNTIME_DIR": str(tmp_path / "runtime"),
    }
    runtime_overrides = {
        name: str(tmp_path / f"override-{name.lower()}")
        for name in (
            "VIRTUAL_ENV",
            "PYTHONHOME",
            "PYTHONPATH",
            "PYTHONSTARTUP",
            "PYTHONINSPECT",
            "PYTHONDEBUG",
            "PYTHONWARNINGS",
            "UV_PROJECT_ENVIRONMENT",
            "PLAYWRIGHT_BROWSERS_PATH",
            "PLAYWRIGHT_NODEJS_PATH",
            "NODE_OPTIONS",
            "BASH_ENV",
            "ENV",
            "LD_PRELOAD",
            "LD_LIBRARY_PATH",
            "LD_AUDIT",
            "DYLD_INSERT_LIBRARIES",
            "DYLD_LIBRARY_PATH",
        )
    }
    result = subprocess.run(
        [str(launcher), "--probe-runtime"],
        cwd=repository,
        capture_output=True,
        text=True,
        check=False,
        env={
            "HOME": home,
            "PATH": agent_path,
            **gui_environment,
            **runtime_overrides,
        },
    )

    assert result.returncode == 0, result.stderr
    child_environment = dict(
        line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
    )
    assert child_environment["PATH"] == agent_path
    assert child_environment["HOME"] == home
    for name, value in gui_environment.items():
        assert child_environment[name] == value
    for name in runtime_overrides:
        assert name not in child_environment


def test_browser_skill_launcher_is_executable_and_not_the_legacy_cli():
    assert LAUNCHER.is_file()
    assert LAUNCHER.stat().st_mode & 0o111
    content = LAUNCHER.read_text(encoding="utf-8")
    assert "playwright-cli" not in content
    assert ".sglang/bin/python" in content
    assert "PLAYWRIGHT_BROWSERS_PATH" in content


def test_browser_skill_help_does_not_require_a_browser_process():
    result = subprocess.run(
        [str(LAUNCHER), "--session-id", "playwright-skill-help", "--headless", "help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "Supported browser skill commands:" in result.stdout


def test_browser_skill_state_is_derived_independently_per_session():
    skill = _load_browser_skill_module()

    assert skill._socket_path("session-a") != skill._socket_path("session-b")
    assert skill._profile_path("session-a") != skill._profile_path("session-b")
    assert str(skill._socket_path("session-a")).startswith("/tmp/agent-browser/")
    assert str(skill._profile_path("session-a")).startswith("/tmp/agent-browser/")


def test_agent_passes_only_pinned_profile_to_browser(tmp_path, monkeypatch):
    from backend.tools import sys_ops

    profile = tmp_path / "my profile"
    profile.mkdir()
    cap = replace(build_session_capability(get_config(), session_id="browser-test", mode="tool_calling"),
                  playwright_profile_dir=str(profile))
    seen = []
    monkeypatch.setattr(sys_ops, "_run_shell_compat_process",
                        lambda command, **kwargs: seen.append(kwargs["env"]) or "ok")
    monkeypatch.setenv("AGENT_PLAYWRIGHT_PROFILE_DIR", "/tmp/other")
    command = f"{LAUNCHER} --session-id {cap.session_id} snapshot"

    def run(cmd, capability=cap):
        return exec_command(cmd, session_id=capability.session_id, capability=capability)

    assert run(command) == "ok"
    assert seen[-1]["AGENT_PLAYWRIGHT_PROFILE_DIR"] == str(profile)
    assert seen[-1]["AGENT_PLAYWRIGHT_EXECUTABLE_PATH"] == "/snap/bin/chromium"
    assert run("printf ok") == "ok"
    assert "AGENT_PLAYWRIGHT_PROFILE_DIR" not in seen[-1]
    assert run(command, replace(cap, playwright_profile_dir=None)) == "ok"
    assert not any(k.startswith("AGENT_PLAYWRIGHT_") for k in seen[-1])
    for prefix in ("AGENT_PLAYWRIGHT_PROFILE_DIR=/tmp/other", "env AGENT_PLAYWRIGHT_EXECUTABLE_PATH=/tmp/other"):
        assert "protected_environment_override" in run(f"{prefix} {command}")
    assert "invalid_browser_skill_invocation" in run(f"env -i {command}")
    assert "browser_disabled" in run(command, replace(cap, allow_browser=False))
    assert len(seen) == 3


def test_shared_profile_uses_matching_browser_and_respects_singleton(tmp_path, monkeypatch):
    import playwright.sync_api

    skill = _load_browser_skill_module()
    profile = tmp_path / "profile"
    profile.mkdir(mode=0o700)
    (profile / "Local State").touch()
    monkeypatch.setenv("AGENT_PLAYWRIGHT_PROFILE_DIR", str(profile))
    monkeypatch.setenv("AGENT_PLAYWRIGHT_EXECUTABLE_PATH", "/snap/bin/chromium")
    launches = []
    context = SimpleNamespace(pages=[object()], close=lambda: None)
    driver = SimpleNamespace(chromium=SimpleNamespace(
        launch_persistent_context=lambda **kw: launches.append(kw) or context), stop=lambda: None)
    monkeypatch.setattr(playwright.sync_api, "sync_playwright", lambda: SimpleNamespace(start=lambda: driver))
    lock = profile / "SingletonLock"
    lock.symlink_to("host-123")
    with pytest.raises(skill.BrowserSkillError) as caught:
        skill.BrowserRuntime("first")._ensure_context()
    assert caught.value.code == "browser_profile_in_use"
    assert lock.is_symlink() and not launches
    lock.unlink()
    for session in ("first", "second"):
        runtime = skill.BrowserRuntime(session)
        assert runtime._ensure_context() is context
        with pytest.raises(skill.BrowserSkillError) as busy:
            skill.BrowserRuntime("other")._ensure_context()
        assert busy.value.code == "browser_profile_in_use"
        runtime.close()
    assert len(launches) == 2
    for options in launches:
        assert options["user_data_dir"] == str(profile)
        assert options["executable_path"] == "/snap/bin/chromium"
        assert "--password-store=basic" in options["ignore_default_args"]
        assert options["chromium_sandbox"]


def test_shared_profile_rejects_uninitialized_or_linked_directories(tmp_path, monkeypatch):
    skill = _load_browser_skill_module()
    profile = tmp_path / "existing"
    profile.mkdir(mode=0o755)
    original_mode = profile.stat().st_mode
    monkeypatch.setenv("AGENT_PLAYWRIGHT_PROFILE_DIR", str(profile))
    with pytest.raises(skill.BrowserSkillError) as invalid:
        skill._prepare_profile("test")
    assert invalid.value.code == "invalid_profile_dir"
    assert profile.stat().st_mode == original_mode
    assert not list(profile.iterdir())
    (profile / "Local State").touch()
    link = tmp_path / "link"
    link.symlink_to(profile)
    monkeypatch.setenv("AGENT_PLAYWRIGHT_PROFILE_DIR", str(link))
    with pytest.raises(skill.BrowserSkillError, match="symlink"):
        skill._prepare_profile("test")


@pytest.mark.parametrize("command", ["cookie-list", "cookie-get session", "state-save file.json"])
def test_shared_profile_does_not_export_credentials(command, monkeypatch, tmp_path):
    skill = _load_browser_skill_module()
    monkeypatch.setenv("AGENT_PLAYWRIGHT_PROFILE_DIR", str(tmp_path))
    with pytest.raises(skill.BrowserSkillError) as denied:
        skill.BrowserRuntime("test").execute(command)
    assert denied.value.code == "browser_profile_export_disabled"


def test_password_value_never_becomes_snapshot_label():
    result = _run_snapshot_script(_load_browser_skill_module(), """
        const field = new Element("pass", {
            tag: "input", typeAttribute: "password", attrs: {value: "private-value"}
        });
        console.log(JSON.stringify(collect([field], snapshotOptions)));
    """)
    assert result["elements"][0]["type"] == "password"
    assert "private-value" not in json.dumps(result)


def test_daemon_switches_profile_before_accepting_next_action(local_browser_daemon):
    browser = local_browser_daemon
    session = browser.sessions[0]
    original = browser.evaluate(session)
    (browser.state / "shared").mkdir()
    (browser.state / "shared" / "Local State").touch()
    browser.env["AGENT_PLAYWRIGHT_PROFILE_DIR"] = str(browser.state / "shared")
    shared = browser.evaluate(session)
    assert shared != original
    assert browser.evaluate(session) == shared
    del browser.env["AGENT_PLAYWRIGHT_PROFILE_DIR"]
    assert browser.evaluate(session) != shared


def test_shared_profile_persists_site_data_after_close_all(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as driver:
        if not Path(driver.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is not installed")
    skill = _load_browser_skill_module()
    monkeypatch.setenv("AGENT_PLAYWRIGHT_PROFILE_DIR", str(tmp_path))
    monkeypatch.delenv("AGENT_PLAYWRIGHT_EXECUTABLE_PATH", raising=False)
    (tmp_path / "Local State").write_text("{}")
    for session in ("writer", "reader"):
        runtime = skill.BrowserRuntime(session, headless=True)
        try:
            page = runtime.page
            page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<html></html>"))
            runtime.execute("open https://profile.test/")
            observed = page.evaluate("""async write => {
                const db = await new Promise((resolve, reject) => {
                    const req = indexedDB.open("test", 1);
                    req.onupgradeneeded = () => req.result.createObjectStore("items");
                    req.onsuccess = () => resolve(req.result);
                    req.onerror = reject;
                });
                const tx = db.transaction("items", write ? "readwrite" : "readonly");
                const store = tx.objectStore("items");
                if (write) {
                    document.cookie = "fake=ok; Max-Age=600";
                    localStorage.test = "ok";
                    store.put("ok", 1);
                }
                const read = store.get(1);
                await new Promise((resolve, reject) => {
                    tx.oncomplete = resolve;
                    tx.onabort = reject;
                });
                return [document.cookie, localStorage.test, read.result];
            }""", session == "writer")
            assert observed == ["fake=ok", "ok", "ok"]
            if session == "reader":
                runtime.release_closed_browser()
                assert runtime.page is page
                page.close()
                runtime.release_closed_browser()
                assert runtime._context is None
                assert runtime._profile_fd is None
        finally:
            runtime.execute("close-all")


def test_agent_exec_policy_allows_only_the_registered_skill_launcher():
    config = get_config()
    capability = build_session_capability(
        config, session_id="playwright-skill-policy-check", mode="tool_calling"
    )
    launcher = LAUNCHER.resolve()

    result = exec_command(
        f"{launcher} --probe-runtime",
        session_id=capability.session_id,
        capability=capability,
    )

    assert f"python={REPO_ROOT / '.sglang' / 'bin' / 'python'}" in result
    assert "site-packages/playwright" in result


def test_agent_exec_policy_rejects_a_cross_session_browser_skill_id():
    config = get_config()
    capability = build_session_capability(
        config, session_id="playwright-skill-session-a", mode="tool_calling"
    )
    result = exec_command(
        f"{LAUNCHER} --session-id playwright-skill-session-b --headless snapshot",
        session_id=capability.session_id,
        capability=capability,
    )

    assert "capability_session_mismatch" in result


def test_agent_exec_policy_rejects_a_browser_skill_without_a_session_id():
    capability = build_session_capability(
        get_config(), session_id="playwright-skill-session-a", mode="tool_calling"
    )

    result = exec_command(
        f"{LAUNCHER} --headless help",
        session_id=capability.session_id,
        capability=capability,
    )

    assert "invalid_browser_skill_session" in result


def test_agent_exec_policy_allows_a_browser_skill_bound_to_its_session():
    capability = build_session_capability(
        get_config(), session_id="playwright-skill-session-a", mode="tool_calling"
    )

    result = exec_command(
        f"{LAUNCHER} --session-id {capability.session_id} --headless help",
        session_id=capability.session_id,
        capability=capability,
    )

    assert "Supported browser skill commands:" in result


def test_unregistered_browser_launcher_path_is_denied():
    capability = build_session_capability(
        get_config(), session_id="playwright-skill-session-a", mode="tool_calling"
    )

    result = exec_command(
        "/tmp/playwright-browser --probe-runtime",
        session_id=capability.session_id,
        capability=capability,
    )

    assert "executable_path_not_allowed" in result
