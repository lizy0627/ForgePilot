"""Real owner/named-event restart keeps active work and adopts one saved revision."""
import asyncio
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
from threading import Event, Thread
import time
from uuid import uuid4

import httpx
import pytest

from forgepilot import desktop_configuration as configuration
from test_build_process import alive
from test_desktop_launcher import close_fixture_window, isolated_desktop as isolated_desktop
from test_workspace_manager import committed_repo


ROOT = None  # Set by the shared isolated_desktop fixture.
OLD_KEY = "offline-restart-old-dpapi-credential"
NEW_KEY = "offline-restart-new-dpapi-credential"
pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows owned desktop lifecycle")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for(operation, predicate, *, seconds=20):
    deadline = time.monotonic() + seconds
    result = None
    while time.monotonic() < deadline:
        result = operation()
        if predicate(result):
            return result
        time.sleep(0.05)
    raise AssertionError("Fixture condition did not converge: " + repr(result))


def runtime(config):
    try:
        return json.loads(config.with_name("runtime.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, PermissionError, ValueError):
        return {}


def test_run_source_file_owns_desktop_until_stopped(tmp_path):
    local = tmp_path / "local app data"
    identity = hashlib.sha256(str(ROOT).lower().encode("utf-8")).hexdigest()[:16].upper()
    config = local / "ForgePilot/launcher" / identity / "config.json"
    config.parent.mkdir(parents=True)
    port = free_port()
    config.write_text(json.dumps({"base_url": "http://127.0.0.1:1/v1", "model": "offline",
        "port": port, "server_args": ["--database", str(tmp_path / "history.sqlite3")]}), encoding="utf-8")
    config.with_name("api-key.dpapi").write_text(configuration.protect_launcher_key(OLD_KEY), encoding="ascii")
    environment = {key: value for key, value in os.environ.items() if not key.startswith("FORGEPILOT_")}
    environment["LOCALAPPDATA"] = str(local)
    command = [sys.executable, "-I", str(ROOT / "agent/desktop.py")]
    with subprocess.Popen(command, cwd=tmp_path, env=environment, creationflags=subprocess.CREATE_NO_WINDOW) as owner:
        try:
            before = wait_for(lambda: runtime(config), lambda state: state.get("status") == "running")
            assert before["port"] == port and alive(before["client_pid"])
            # Running the same file again reuses the original foreground owner.
            subprocess.run(command, cwd=tmp_path, env=environment, timeout=15, check=True,
                           creationflags=subprocess.CREATE_NO_WINDOW)
            assert owner.poll() is None
            after = runtime(config)
            assert after["supervisor_pid"] == before["supervisor_pid"]
            assert after["backend_pid"] == before["backend_pid"]
            settings = json.loads(config.read_text(encoding="utf-8"))
            settings["port"] = free_port()
            config.write_text(json.dumps(settings), encoding="utf-8")
            restarted = restart_to_revision(config, environment, configuration.configuration_revision(config))
            assert restarted["port"] == settings["port"] and restarted["backend_pid"] != before["backend_pid"]
            assert restarted["supervisor_pid"] == before["supervisor_pid"] and owner.poll() is None
        finally:
            try:
                assert invoke("stop", config, environment).returncode == 0
                assert owner.wait(timeout=15) == 0
            finally:
                if owner.poll() is None:
                    owner.kill()
    assert runtime(config)["shutdown"] == "graceful"
    assert not alive(before["client_pid"]) and not alive(before["backend_pid"])
    assert not alive(restarted["client_pid"]) and not alive(restarted["backend_pid"])


def invoke(action, config, environment, *, request=None, timeout=60):
    command = [sys.executable, "-X", "utf8", "-I", str(ROOT / "agent/desktop.py"), action, "--config", str(config)]
    assert all(secret not in repr(command) for secret in (OLD_KEY, NEW_KEY))
    return subprocess.run(command, input=json.dumps(request).encode() if request is not None else None,
                          capture_output=True, env=environment, timeout=timeout,
                          creationflags=subprocess.CREATE_NO_WINDOW)


def restart_to_revision(config, environment, revision):
    result = invoke("config-helper", config, environment, request={"action": "restart", "config_revision": revision})
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    accepted = json.loads(result.stdout)
    assert accepted["ok"], accepted
    return wait_for(lambda: runtime(config), lambda state: state.get("status") == "running"
        and state.get("running_revision") == revision, seconds=40)


def audit_owned_argv(state):
    pids = [state[name] for name in ("supervisor_pid", "backend_pid", "client_worker_pid", "client_pid")]
    # Audit only recorded live fixture processes. The credentials enter the audit
    # through stdin, never through the PowerShell process's own command line.
    script = ("$ErrorActionPreference='Stop'; $data=ConvertFrom-Json ([Console]::In.ReadToEnd()); "
              "$count=0; foreach($ownedPid in $data.pids) { "
              "$record=Get-CimInstance Win32_Process -Filter ('ProcessId = '+$ownedPid); "
              "if($record) { foreach($secret in $data.secrets) { "
              "if($record.CommandLine.Contains($secret)) { throw 'Credential found in owned argv' } }; $count++ } }; "
              "[Console]::Out.Write($count)")
    environment = {key: value for key, value in os.environ.items() if key.casefold() != "psmodulepath"}
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        input=json.dumps({"pids": pids, "secrets": [OLD_KEY, NEW_KEY]}).encode(),
        capture_output=True, timeout=20, env=environment, creationflags=subprocess.CREATE_NO_WINDOW)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert int(result.stdout) == len(pids)


@contextmanager
def offline_models():
    entered, release = Event(), Event()
    calls = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.path == "/v1/chat/completions"
            index = len(calls)
            calls.append({"model": payload["model"], "authorization": self.headers.get("Authorization"),
                          "stream": payload.get("stream")})
            if index == 0:
                entered.set()
                if not release.wait(45):
                    self.send_error(504)
                    return
            if payload.get("stream"):
                items = [
                    {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "offline persisted reply"}, "finish_reason": None}]},
                    {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                    {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}},
                ]
                body = ("".join("data: " + json.dumps(item) + "\n\n" for item in items) + "data: [DONE]\n\n").encode()
                content_type = "text/event-stream"
            else:
                body = json.dumps({"choices": [{"message": {"role": "assistant", "content": "offline persisted reply"}, "finish_reason": "stop"}],
                                   "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}).encode()
                content_type = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", entered, release, calls
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(5)


def configuration_windows(config):
    # Limit the check and cleanup to clients opened for this test's unique configuration.
    script = ("$ErrorActionPreference='Stop'; "
              "Get-CimInstance Win32_Process -Filter \"Name='ForgePilotClient.exe'\" | "
              "Where-Object { $_.CommandLine -like '*--configure*' -and "
              "$_.CommandLine.Contains($env:FIXTURE_CONFIG) } | ForEach-Object { $_.ProcessId }")
    environment = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                            env={**environment, "FIXTURE_CONFIG": str(config)}, capture_output=True,
                            check=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
    return {int(pid) for pid in result.stdout.splitlines()}


@pytest.mark.parametrize("port_occupied", [False, True], ids=["start", "port-in-use"])
def test_apply_first_save_from_stopped_service(tmp_path, port_occupied):
    config = tmp_path / "first save" / "config.json"
    env = {key: value for key, value in os.environ.items() if not key.startswith("FORGEPILOT_")}
    env.update(LOCALAPPDATA=str(tmp_path / "local"), FORGEPILOT_LOCAL_API_TOKEN=secrets.token_urlsafe(32))

    def helper(action, **payload):
        result = invoke("config-helper", config, env, request={"action": action, **payload}, timeout=180)
        assert result.returncode == 0, result.stderr.decode(errors="replace")
        return json.loads(result.stdout)

    with offline_models() as (base_url, _, release, calls):
        release.set()
        port = httpx.URL(base_url).port if port_occupied else free_port()
        try:
            if port_occupied:
                first_launch = invoke("desktop", config, env)
                assert first_launch.returncode == 0, first_launch.stderr
                wizard = json.loads(first_launch.stdout)["configuration_client_pid"]
            loaded = helper("load")
            assert loaded["ok"] and not loaded["configured"]
            fields = {**loaded["fields"], "base_url": base_url, "port": port,
                      "chat_model": "offline", "task_model": "offline", "summary_model": "offline"}
            saved = helper("save", fields=fields, api_key=OLD_KEY, config_revision=loaded["config_revision"])
            assert saved["ok"] and saved["configured"] and saved["restart_required"]
            applied = helper("restart", config_revision=saved["config_revision"])
            assert not calls
            if port_occupied:
                assert not applied["ok"] and applied["restart_required"], applied
                assert applied["error_code"] == "port_in_use" and "端口" in applied["notice"]
                assert configuration_windows(config) == {wizard}
                reloaded = helper("load")
                assert reloaded["configured"] and reloaded["config_revision"] == saved["config_revision"]
                with httpx.Client(trust_env=False) as client:
                    # The original POST-only fixture still answers HTTP GET on the occupied port.
                    response = client.get(base_url)
                    assert response.status_code == 501 and response.headers["Server"].startswith("BaseHTTP/")
            else:
                assert applied["ok"] and not applied["restart_required"], applied
                state = runtime(config)
                assert state["status"] == state["client_status"] == "running"
                assert state["running_revision"] == saved["config_revision"] and alive(state["client_pid"])
                with httpx.Client(trust_env=False, headers={"X-ForgePilot-Token": env["FORGEPILOT_LOCAL_API_TOKEN"]}) as client:
                    assert client.get(f"http://127.0.0.1:{port}/api/v2/runtime/status").json()["active_count"] == 0
        finally:
            stopped = invoke("stop", config, env)
            if port_occupied:
                for pid in configuration_windows(config):
                    close_fixture_window(pid)
            assert stopped.returncode == 0, stopped.stderr
        if not port_occupied:
            assert runtime(config)["shutdown"] == "graceful"
            assert not alive(state["backend_pid"]) and not alive(state["client_pid"])


def test_legacy_single_model_desktop_chat_then_eight_route_mission(tmp_path, committed_repo):
    config = tmp_path / "config.json"
    port = free_port()
    token = secrets.token_urlsafe(32)
    environment = {name: value for name, value in os.environ.items() if not name.startswith("FORGEPILOT_")}
    environment.update(LOCALAPPDATA=str(tmp_path / "local"), FORGEPILOT_LOCAL_API_TOKEN=token)
    config.with_name("api-key.dpapi").write_text(configuration.protect_launcher_key(OLD_KEY), encoding="ascii")
    with offline_models() as (base_url, _, release, calls):
        release.set()
        config.write_text(json.dumps({"base_url": base_url, "model": "legacy-chat", "port": port,
            "server_args": ["--database", str(tmp_path / "history.sqlite3")]}), encoding="utf-8")
        original = config.read_bytes()
        loaded = asyncio.run(configuration.handle_request(config, {"action": "load"}))
        assert loaded["configured"], loaded["errors"]
        fields = loaded["fields"]
        assert [fields[name] for name in ("chat_model", "task_model", "summary_model")] == ["legacy-chat"] * 3
        assert not any(fields[name] for name in ("review_model", "task_model_family", "review_model_family"))
        checked = invoke("config-helper", config, environment, request={"action": "check", "fields": fields,
            "config_revision": loaded["config_revision"]})
        assert checked.returncode == 0 and json.loads(checked.stdout)["ok"], checked.stdout
        assert config.read_bytes() == original
        try:
            started = invoke("desktop", config, environment)
            assert started.returncode == 0, started.stderr.decode(errors="replace")
            state = wait_for(lambda: runtime(config), lambda value: value.get("status") == "running")
            assert alive(state["client_pid"])
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers={"X-ForgePilot-Token": token},
                              trust_env=False, timeout=10) as client:
                created = client.post("/api/v1/conversations", json={"title": "Legacy chat"})
                assert created.status_code == 201, created.text
                path = "/api/v1/conversations/" + created.json()["conversation_id"]
                request_id = str(uuid4())
                sent = client.post(path + "/requests", json={"request_id": request_id, "mode": "chat",
                    "tool_mode": "fast", "prompt": "legacy request"})
                assert sent.status_code == 202, sent.text
                result = wait_for(lambda: client.get(f"{path}/requests/{request_id}").json(),
                                  lambda value: value.get("status") == "completed")
                assert result["request_id"] == request_id
                assert client.get(path).json()["messages"][-1]["content"] == "offline persisted reply"
            assert [(call["model"], call["authorization"]) for call in calls] == [
                ("legacy-chat", "Bearer " + OLD_KEY), ("legacy-chat", "Bearer " + OLD_KEY)]
            ordinary = asyncio.run(configuration.handle_request(config, {"action": "save", "fields": fields,
                "config_revision": loaded["config_revision"]}))
            assert ordinary["ok"] and ordinary["configured"], ordinary
            saved = asyncio.run(configuration.handle_request(config, {"action": "save",
                "fields": {**fields, "review_model": "review-local",
                           "task_model_family": "writer", "review_model_family": "reviewer"},
                "config_revision": ordinary["config_revision"]}))
            assert saved["ok"] and saved["configured"], saved
            restart_to_revision(config, environment, saved["config_revision"])
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", headers={"X-ForgePilot-Token": token},
                              trust_env=False, timeout=20) as client:
                mission = client.post("/api/v2/missions", json={"repository_path": str(committed_repo),
                    "request": "Review the source file", "task_type": "bug_fix"})
                assert mission.status_code == 202, mission.text
                assert client.get("/api/v2/missions/" + mission.json()["task_id"]).status_code == 200
        finally:
            stopped = invoke("stop", config, environment)
            assert stopped.returncode == 0, stopped.stderr.decode(errors="replace")


@pytest.mark.parametrize("database_source", ["explicit", "environment", "service_default"])
def test_real_restart_refuses_active_chat_then_adopts_saved_models_key_port_and_history(tmp_path, database_source):
    config = tmp_path / "settings with spaces" / "config.json"
    token = secrets.token_urlsafe(32)
    environment = {**os.environ, "FORGEPILOT_LOCAL_API_TOKEN": token}
    environment["LOCALAPPDATA"] = str(tmp_path / "local")
    if database_source == "service_default":
        environment.pop("FORGEPILOT_DATABASE", None)
    environment.pop("FORGEPILOT_API_KEY", None)
    environment.pop("FORGEPILOT_EMBEDDING_API_KEY", None)
    states = []
    with offline_models() as (base_url, entered, release, model_calls):
        fields = {**configuration.RuntimeFields().model_dump(), "base_url": base_url, "port": free_port(),
            "chat_model": "chat-old", "task_model": "task-local", "review_model": "review-local",
            "summary_model": "summary-old", "task_model_family": "writer", "review_model_family": "reviewer"}
        loaded = asyncio.run(configuration.handle_request(config, {"action": "load"}))
        saved = asyncio.run(configuration.handle_request(config, {"action": "save", "fields": fields,
            "api_key": OLD_KEY, "config_revision": loaded["config_revision"]}))
        assert saved["ok"], saved
        # Simulate legacy installations with their own history database selection.
        initial_config = json.loads(config.read_text(encoding="utf-8"))
        model_args = initial_config["server_args"][initial_config["server_args"].index("--model-config"):]
        database_args = ["--database", str(tmp_path / "existing.sqlite3")] if database_source == "explicit" else []
        initial_config["server_args"] = database_args + model_args
        config.write_text(json.dumps(initial_config), encoding="utf-8")
        initial_revision = configuration.configuration_revision(config)
        try:
            started = invoke("desktop", config, environment)
            assert started.returncode == 0, started.stdout.decode(errors="replace") + started.stderr.decode(errors="replace")
            before = wait_for(lambda: runtime(config), lambda state: state.get("status") == "running")
            states.append(before)
            assert before["running_revision"] == initial_revision and before["port"] == fields["port"]
            audit_owned_argv(before)
            snapshot_path = Path(before["log_directory"]) / "launch-config.json"
            snapshot_bytes = snapshot_path.read_bytes()
            assert json.loads(snapshot_bytes)["server_args"] == initial_config["server_args"]
            old_url = f"http://127.0.0.1:{fields['port']}"
            with httpx.Client(base_url=old_url, headers={"X-ForgePilot-Token": token}, trust_env=False, timeout=5) as client:
                created = client.post("/api/v1/conversations", json={"title": "Persistent restart fixture"})
                assert created.status_code == 201, created.text
                conversation = created.json()["conversation_id"]
                request_id = str(uuid4())
                request_path = f"/api/v1/conversations/{conversation}/requests/{request_id}"
                response = client.post(f"/api/v1/conversations/{conversation}/requests", json={
                    "request_id": request_id, "mode": "chat", "tool_mode": "fast", "prompt": "first offline request"})
                assert response.status_code == 202, response.text
                assert entered.wait(10)
                active = client.get("/api/v2/runtime/status").json()
                assert active["active_count"] == 1 and not active["restarting"]
                changed = {**fields, "port": free_port(), "chat_model": "chat-new", "summary_model": "summary-new",
                           "cloud_model_allowed": True}
                assert changed["port"] != fields["port"]
                updated = asyncio.run(configuration.handle_request(config, {"action": "save", "fields": changed,
                    "api_key": NEW_KEY, "config_revision": initial_revision}))
                assert updated["ok"] and updated["restart_required"]
                assert runtime(config)["backend_pid"] == before["backend_pid"]
                assert runtime(config)["running_revision"] == initial_revision
                assert snapshot_path.read_bytes() == snapshot_bytes
                denied = invoke("config-helper", config, environment, request={
                    "action": "restart", "config_revision": updated["config_revision"]})
                assert denied.returncode == 0, denied.stderr.decode(errors="replace")
                denial = json.loads(denied.stdout)
                assert not denial["ok"] and denial["error_code"] == "runtime_busy", denial
                assert client.get(request_path).json()["status"] == "running"
                assert alive(before["backend_pid"]) and len(model_calls) == 1
                release.set()
                completed = wait_for(lambda: client.get(request_path).json(), lambda value: value.get("status") != "running")
                assert completed["status"] == "completed", completed
                assert model_calls[0]["model"] == "chat-old" and model_calls[0]["authorization"] == "Bearer " + OLD_KEY
                wait_for(lambda: client.get("/api/v2/runtime/status").json(), lambda value: value["active_count"] == 0)
            after = restart_to_revision(config, environment, updated["config_revision"])
            states.append(after)
            assert after["port"] == changed["port"] and after["backend_pid"] != before["backend_pid"]
            wait_for(lambda: alive(before["backend_pid"]), lambda value: not value)
            wait_for(lambda: alive(before["client_pid"]), lambda value: not value)
            assert snapshot_path.read_bytes() == snapshot_bytes
            new_snapshot = json.loads((Path(after["log_directory"]) / "launch-config.json").read_text(encoding="utf-8"))
            new_saved_config = configuration.read_config(config)
            assert new_snapshot["server_args"] == new_saved_config["server_args"]
            assert new_snapshot["credential_file"] != initial_config["credential_file"]
            audit_owned_argv(after)
            with httpx.Client(base_url=f"http://127.0.0.1:{changed['port']}", headers={"X-ForgePilot-Token": token}, trust_env=False, timeout=5) as client:
                history = client.get(f"/api/v1/conversations/{conversation}")
                assert history.status_code == 200, history.text
                assert history.json()["last_request"]["request_id"] == request_id
                assert [message["content"] for message in history.json()["messages"]] == ["first offline request", "offline persisted reply"]
                assert len(model_calls) == 1  # Read-only discovery must not replay the first request.
                second = str(uuid4())
                response = client.post(f"/api/v1/conversations/{conversation}/requests", json={
                    "request_id": second, "mode": "chat", "tool_mode": "fast", "prompt": "second offline request"})
                assert response.status_code == 202
                final = wait_for(lambda: client.get(f"/api/v1/conversations/{conversation}/requests/{second}").json(),
                                 lambda value: value.get("status") != "running")
                assert final["status"] == "completed", final
                assert len(model_calls) == 2 and model_calls[1]["model"] == "chat-new"
                assert model_calls[1]["authorization"] == "Bearer " + NEW_KEY
                messages = client.get(f"/api/v1/conversations/{conversation}").json()["messages"]
            disabled = asyncio.run(configuration.handle_request(config, {"action": "save",
                "fields": {**changed, "cloud_model_allowed": False}, "config_revision": updated["config_revision"]}))
            assert disabled["ok"], disabled
            last = restart_to_revision(config, environment, disabled["config_revision"])
            assert last["backend_pid"] != after["backend_pid"]
            states.append(last)
            with httpx.Client(base_url=f"http://127.0.0.1:{changed['port']}", headers={"X-ForgePilot-Token": token},
                              trust_env=False, timeout=5) as client:
                history = client.get(f"/api/v1/conversations/{conversation}")
                assert history.status_code == 200, history.text
                assert history.json()["messages"] == messages
            assert new_saved_config["server_args"][:-2] == [*database_args, "--mission-allow-cloud-model"]
            assert configuration.read_config(config)["server_args"][:-2] == database_args
            for state in states:
                text = json.dumps(state)
                for log in Path(state["log_directory"]).glob("*.log"):
                    text += log.read_text(encoding="utf-8", errors="replace")
                assert all(secret not in text for secret in (OLD_KEY, NEW_KEY, token))
            evidence = {"database_source": database_source, "conversation_id": conversation,
                "active_restart_rejected": True, "old_request_completed_once": True,
                "old_revision": initial_revision, "new_revision": updated["config_revision"],
                "old_port": fields["port"], "new_port": changed["port"], "history_preserved": True,
                "model_requests": [{"model": call["model"], "stream": call["stream"]} for call in model_calls],
                "old_backend_released": True, "owned_argv_and_logs_secret_free": True}
            (tmp_path / "restart-evidence.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
        finally:
            release.set()
            stopped = invoke("stop", config, environment)
            assert stopped.returncode == 0, stopped.stdout.decode(errors="replace") + stopped.stderr.decode(errors="replace")
