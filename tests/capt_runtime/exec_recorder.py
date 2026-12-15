"""Independent request recorder for executor-witness tests (council P0-3).

A separate OS process placed between the CAPT runtime daemon and the scripted
loopback provider. For every request it writes the exact received body bytes
to ``<out>/NNNN.bin`` and appends one JSON line to ``<out>/index.jsonl`` with
the recorder's own sha256 of those bytes, BEFORE parsing or forwarding them.
Only then does it classify the request (compiler stage vs execution) and
forward it unchanged to ``--upstream``, returning the upstream response.

It shares no code with the runtime or with the verifier, so a recorded hash
is independent evidence of what actually arrived, not a regenerated
expectation. No network beyond 127.0.0.1; nothing is persisted elsewhere.

    python3 -I tests/capt_runtime/exec_recorder.py --upstream http://127.0.0.1:PORT/v1 \
        --out DIR --port-file FILE
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def _classify(raw: bytes) -> str:
    try:
        body = json.loads(raw)
        content = body["messages"][-1]["content"]
        payload = json.loads(content)
        if isinstance(payload, dict) and "stage" in payload:
            return "compiler:%s" % payload["stage"]
    except Exception:  # noqa: BLE001 - anything not a compiler stage payload
        pass
    return "execution"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--upstream", required=True)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--port-file", required=True, type=Path)
    args = ap.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    index = args.out / "index.jsonl"
    lock = threading.Lock()
    seq = [0]
    upstream = args.upstream.rstrip("/")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            return

        def _forward(self, method: str, raw: bytes | None):
            # Paths are relative to the provider base URL (".../v1/...").
            suffix = self.path.split("/v1", 1)[1] if "/v1" in self.path else self.path
            req = urllib.request.Request(upstream + suffix, data=raw, method=method,
                                         headers={"Content-Type": "application/json"})
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=120) as resp:
                data = resp.read()
                code = resp.status
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802
            self._forward("GET", None)

        def do_POST(self):  # noqa: N802
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            with lock:
                seq[0] += 1
                n = seq[0]
                path = args.out / ("%04d.bin" % n)
                path.write_bytes(raw)
                entry = {"seq": n, "file": path.name, "sha256": hashlib.sha256(raw).hexdigest(),
                         "bytes": len(raw), "path": self.path, "receivedAt": time.time()}
                with index.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, sort_keys=True) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
            # Classification is recorded separately, after the bytes are durable.
            with lock, (args.out / "classes.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"seq": n, "kind": _classify(raw)}) + "\n")
            self._forward("POST", raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    args.port_file.write_text(str(server.server_port))
    print("EXEC_RECORDER_READY %d" % server.server_port, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
