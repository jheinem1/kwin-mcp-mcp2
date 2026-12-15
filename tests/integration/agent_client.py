"""Line-delimited MCP client for private test sessions only. No model or GUI driver."""

from __future__ import annotations

import base64
import json
import os
import select
import subprocess
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


class Client:
    def __init__(self, out: Path, *, legacy: bool = False, command: list[str] | None = None):
        self.out = out
        out.mkdir(exist_ok=True, parents=True)
        self.log = (out / "rpc.jsonl").open("w")
        self.err = (out / "server.log").open("w")
        self.pending = bytearray()
        self.serial = 0
        self.legacy = legacy
        self.times: list[float] = []
        self.image: Path | None = None
        start = time.monotonic()
        argv = command or (
            [os.environ.get("AX_BASELINE_LAUNCHER", "kwin-mcp")]
            if legacy
            else ["kwin-mcp", "--agent"]
        )
        self.process = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.err,
            env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
        )
        self.rpc(
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "kwin-agent-qualification", "version": "1"},
            },
        )
        self.send({"method": "notifications/initialized"})
        catalog = self.rpc("tools/list", {})
        self.tools = [t["name"] for t in catalog["tools"]]
        if not legacy:
            assert sorted(self.tools) == ["act", "desktop", "inspect_window", "windows"]
        self.record(
            "init",
            launcher=argv,
            catalog_bytes=len(json.dumps(catalog)),
            count=len(self.tools),
            seconds=time.monotonic() - start,
        )

    def record(self, case: str, **data) -> None:
        self.log.write(json.dumps({"case": case, **data}, ensure_ascii=False) + "\n")
        self.log.flush()

    def send(self, payload: dict) -> None:
        assert self.process.stdin
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **payload}).encode() + b"\n")
        self.process.stdin.flush()

    def rpc(self, method: str, params: dict) -> dict:
        self.serial += 1
        self.send({"method": method, "params": params, "id": self.serial})
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            while b"\n" in self.pending:
                line, _, self.pending = self.pending.partition(b"\n")
                response = json.loads(line)
                if response.get("id") == self.serial:
                    assert "result" in response, response
                    return response["result"]
            out = self.process.stdout
            assert out
            if not select.select([out], [], [], max(0, deadline - time.monotonic()))[0]:
                break
            data = os.read(out.fileno(), 131072)
            if not data:
                raise RuntimeError("Closed server: " + (self.out / "server.log").read_text()[-900:])
            self.pending.extend(data)
        raise TimeoutError(method)

    def call(self, tool: str, **args):
        start = time.monotonic()
        result = self.rpc("tools/call", {"name": tool, "arguments": args})
        elapsed = time.monotonic() - start
        self.times.append(elapsed)
        self.image = None
        for entry in result["content"]:
            if entry["type"] == "image":
                self.image = self.out / f"{self.serial:03d}.png"
                self.image.write_bytes(base64.b64decode(entry.pop("data")))
        raw = result["content"][0]["text"]
        assert not result.get("isError"), raw[:300]
        value = raw
        if not self.legacy:
            value = json.loads(raw)
        elif raw.startswith("[") and "\n{" in raw:
            value = json.loads(raw.split("\n", 1)[1])
        elif raw.startswith("{"):
            value = json.loads(raw)
        self.record(
            tool,
            args=args,
            result=value,
            seconds=elapsed,
            text_bytes=len(raw.encode()),
            png_bytes=self.image.stat().st_size if self.image else 0,
        )
        return value

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        try:
            if self.process.poll() is None:
                if self.legacy:
                    self.call("session_stop")
                else:
                    self.call("desktop", action="stop")
        finally:
            if self.process.stdin:
                self.process.stdin.close()
            try:
                self.process.wait(8)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            self.log.close()
            self.err.close()
