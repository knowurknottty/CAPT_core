"""A real CAPT runtime daemon process with a pass-aware scripted loopback provider.

For client/UI tests that must go through the actual socket, token,
RuntimeCommandService and EventStore. The provider is a ``PassScript`` behind
an OpenAI-compatible loopback HTTP server: NOT a model.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

REPO = Path(__file__).resolve().parents[2]
MODEL = "scripted-pass-fixture"
PROVIDER = "scripted"


def _handler(script: Callable[[Mapping[str, Any]], Mapping[str, Any]], log: list):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # noqa: D401
            return

        def _send(self, obj, code=200):
            raw = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):  # noqa: N802
            if self.path.endswith("/models"):
                return self._send({"data": [{"id": MODEL}]})
            return self._send({"error": "not found"}, 404)

        def do_POST(self):  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            try:
                payload = json.loads(body["messages"][-1]["content"])
            except Exception:  # noqa: BLE001
                payload = None
            if not isinstance(payload, dict) or "stage" not in payload:
                log.append({"kind": "execution"})
                text = "CAPT_EXEC_RECEIVED"
            else:
                log.append({"kind": "compiler", "stage": payload["stage"], "step": payload.get("step"),
                            "pass": payload.get("pass")})
                text = json.dumps(script(payload))
            self._send({"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": text}}]})
    return Handler


def read_recorder(out: Path) -> list:
    """Recorder entries joined with their classification (index order)."""
    idx = out / "index.jsonl"
    if not idx.exists():
        return []
    entries = [json.loads(line) for line in idx.read_text().splitlines() if line.strip()]
    kinds = {}
    cls = out / "classes.jsonl"
    if cls.exists():
        for line in cls.read_text().splitlines():
            if line.strip():
                item = json.loads(line)
                kinds[item["seq"]] = item["kind"]
    for e in entries:
        e["kind"] = kinds.get(e["seq"], "unclassified")
    return entries


class PassDaemon:
    def __init__(self, root: Path, script: Callable[[Mapping[str, Any]], Mapping[str, Any]],
                 recorder: bool = False) -> None:
        self.root = root
        self.state = root / "state"
        self.state.mkdir(parents=True, exist_ok=True)
        self.ledger = self.state / "ledger.db"
        self.token = self.state / "token"
        self.sock = Path("/tmp/capt-pass-%d-%d.sock" % (os.getpid(), id(self) % 100000))
        self.target = root / "target"
        self.target.mkdir(exist_ok=True)
        (self.target / "notes.py").write_text("NOTES = []\n")
        self.calls: list = []
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), _handler(script, self.calls))
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        ui = self.state / "ui"
        ui.mkdir(exist_ok=True)
        base_url = "http://127.0.0.1:%d/v1" % self.http.server_port
        # Optional independent recorder process in front of the scripted
        # provider (council P0-3): it records exact received bytes first.
        self.recorder_proc: Optional[subprocess.Popen] = None
        self.recorder_out: Optional[Path] = None
        if recorder:
            self.recorder_out = root / "recorder"
            port_file = root / "recorder.port"
            env = dict(os.environ, NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
            self.recorder_proc = subprocess.Popen(
                [sys.executable, "-I", str(Path(__file__).with_name("exec_recorder.py")),
                 "--upstream", base_url, "--out", str(self.recorder_out), "--port-file", str(port_file)],
                env=env, stdout=subprocess.DEVNULL, stderr=open(root / "recorder.log", "w"))
            deadline = time.time() + 30
            while not (port_file.exists() and port_file.read_text().strip()):
                if self.recorder_proc.poll() is not None or time.time() > deadline:
                    raise RuntimeError("recorder did not start")
                time.sleep(0.05)
            base_url = "http://127.0.0.1:%s/v1" % port_file.read_text().strip()
        (ui / "providers.json").write_text(json.dumps({"providers": [{
            "id": PROVIDER, "kind": "local", "transport": "openai_compatible",
            "base_url": base_url, "enabled": True, "models": [MODEL]}]}))
        (ui / "models.json").write_text(json.dumps({"default": {"provider": PROVIDER, "model": MODEL}}))
        self.proc: Optional[subprocess.Popen] = None
        self.starts = 0
        # One fixed at-rest key and HOME for every start, so a restart reads
        # the same encrypted state even if the test later changes HOME.
        import base64
        home = root / "daemon-home"
        home.mkdir(exist_ok=True)
        self.env = dict(os.environ, NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost",
                        PYTHONDONTWRITEBYTECODE="1", HOME=str(home),
                        CAPT_STATE_KEY_B64=base64.b64encode(os.urandom(32)).decode())
        # Match a plain macOS shell: no PYTHONUNBUFFERED, so readiness must not
        # depend on the caller's environment (this masked a 60s stall on Mac).
        self.env.pop("PYTHONUNBUFFERED", None)

    def start(self) -> None:
        self.starts += 1
        log = self.root / ("daemon-%d.log" % self.starts)
        env = self.env
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "desktop.capt_runtime_service", "--ledger", str(self.ledger),
             "--sock", str(self.sock), "--token-file", str(self.token)],
            cwd=str(REPO), env=env, stdout=open(log, "w"), stderr=subprocess.STDOUT)
        deadline = time.time() + 60
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("daemon exited early: " + log.read_text()[-2000:])
            if "CAPT_RUNTIME_SERVICE_READY" in log.read_text():
                return
            time.sleep(0.1)
        raise RuntimeError("daemon not ready")

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None

    def recorded(self) -> list:
        return read_recorder(self.recorder_out) if self.recorder_out else []

    def executions(self) -> list:
        return [e for e in self.recorded() if e["kind"] == "execution"]

    def close(self) -> None:
        self.stop()
        if self.recorder_proc is not None and self.recorder_proc.poll() is None:
            self.recorder_proc.terminate()
            try:
                self.recorder_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.recorder_proc.kill()
        self.http.shutdown()
        self.http.server_close()
        if self.sock.exists():
            self.sock.unlink()

    def compiler_calls(self):
        return [(c["stage"], c["step"], c["pass"]) for c in self.calls if c["kind"] == "compiler"]
