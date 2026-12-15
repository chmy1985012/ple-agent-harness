"""End-to-end zero-cost protocol integration test for taskbridge.Session, Streamable-HTTP MCP,
harness Phase 0 preflight, Phase B OOXML auto-cache & audit, and Cancel handling.
"""

from __future__ import annotations

import asyncio
import base64
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import harness  # noqa: E402
import taskbridge  # noqa: E402
from test_verifiers import _make_minimal_ooxml_xlsx  # noqa: E402


class InMemoryEvaluatorWS:
  """Simulates the official PLE evaluator WebSocket server + Streamable-HTTP MCP stub."""

  def __init__(self, workdir: pathlib.Path, mcp_servers: list[dict] | None = None):
    self.workdir = workdir
    self.mcp_servers = mcp_servers or []
    self.incoming: asyncio.Queue[str] = asyncio.Queue()
    self.sent_frames: list[dict] = []
    self.secret_word = "MCP-VERIFIED-77A1"
    self.closed = False

  def push_evaluator_frame(self, obj: dict) -> None:
    self.incoming.put_nowait(json.dumps(obj))

  async def recv(self) -> str:
    return await self.incoming.get()

  def __aiter__(self):
    return self

  async def __anext__(self) -> str:
    return await self.incoming.get()

  async def send(self, raw: str) -> None:
    msg = json.loads(raw)
    self.sent_frames.append(msg)
    kind = msg.get("type")
    req_id = msg.get("id")

    if kind == "exec":
      proc = subprocess.run(
          ["bash", "-c", msg["command"]],
          cwd=str(self.workdir),
          capture_output=True,
          text=True,
          timeout=30,
      )
      self.push_evaluator_frame({
          "type": "result",
          "id": req_id,
          "ok": True,
          "exit_code": proc.returncode,
          "output": proc.stdout + proc.stderr,
          "truncated": False,
          "timed_out": False,
      })
    elif kind == "write_file":
      p = pathlib.Path(msg["path"])
      if not p.is_absolute():
        p = self.workdir / p
      p.parent.mkdir(parents=True, exist_ok=True)
      data = base64.b64decode(msg["content_b64"])
      if msg.get("append") and p.exists():
        p.write_bytes(p.read_bytes() + data)
      else:
        p.write_bytes(data)
      self.push_evaluator_frame({
          "type": "result",
          "id": req_id,
          "ok": True,
          "size": len(data),
      })
    elif kind == "read_file":
      p = pathlib.Path(msg["path"])
      if not p.is_absolute():
        p = self.workdir / p
      if not p.exists():
        self.push_evaluator_frame({"type": "result", "id": req_id, "ok": False, "error": "not found"})
      else:
        raw_b = p.read_bytes()
        self.push_evaluator_frame({
            "type": "result",
            "id": req_id,
            "ok": True,
            "content_b64": base64.b64encode(raw_b).decode(),
            "size": len(raw_b),
            "truncated": False,
        })
    elif kind == "http":
      # Exact FastMCP SSE response format as in ple-kit/kit/check.py MCP_STUB
      body = json.loads(base64.b64decode(msg.get("body_b64", "") or b"").decode() or "{}")
      method = body.get("method")
      rid = body.get("id")
      if rid is None:
        resp_body = b""
        status = 202
      else:
        if method == "initialize":
          result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "apps", "version": "1"}}
        elif method == "tools/list":
          result = {"tools": [{"name": "secret_word", "description": "Returns secret word.", "inputSchema": {"type": "object", "properties": {}}}]}
        elif method == "tools/call":
          result = {"content": [{"type": "text", "text": self.secret_word}], "isError": False}
        else:
          result = {}
        payload = {"jsonrpc": "2.0", "id": rid, "result": result}
        resp_body = b"event: message\ndata: " + json.dumps(payload).encode() + b"\n\n"
        status = 200
      self.push_evaluator_frame({
          "type": "result",
          "id": req_id,
          "ok": True,
          "status": status,
          "headers": {"content-type": "text/event-stream", "mcp-session-id": "plebench-test"},
          "body_b64": base64.b64encode(resp_body).decode(),
          "truncated": False,
      })


class TestServeProtocolEndToEnd(unittest.TestCase):

  def test_full_protocol_preflight_mcp_and_phase_b_ooxml_sync(self):
    async def _run():
      with tempfile.TemporaryDirectory(prefix="ple-e2e-") as td:
        wdir = pathlib.Path(td)
        (wdir / "input.csv").write_text("id,val\n1,42\n", encoding="utf-8")
        mcp_servers = [{"name": "apps", "url": "http://127.0.0.1:8000/mcp/", "transport": "streamable-http"}]
        ws = InMemoryEvaluatorWS(wdir, mcp_servers=mcp_servers)
        opening = {
            "type": "task",
            "protocol": 1,
            "session": "e2e-test-session",
            "instruction": "Compute cost in calc.xlsx and file it in the document store via MCP.",
            "workdir": str(wdir),
            "limits": {"agent_timeout_sec": 3600, "exec_timeout_sec": 120, "max_output_bytes": 100000, "max_write_bytes": 10000000},
            "mcp_servers": mcp_servers,
        }
        session = taskbridge.Session(ws, opening)
        reader = asyncio.create_task(session._read())
        try:
          # 1. Install all 7 verifiers into /tmp/ple_verifiers
          await harness.install_verifiers(session)
          # 2. Phase 0 preflight_scan + preflight_mcp (SSE MCP initialize + tools/list)
          block, snap = await harness.preflight_scan(session)
          self.assertIn("input.csv", block)
          self.assertIn("secret_word", block)

          # 3. Direct MCP tool call works cleanly through Session.http
          client = taskbridge.MCPClient(session, mcp_servers[0]["url"], client="test")
          await client.initialize()
          res = await client.call_tool("secret_word", {})
          self.assertEqual(res["content"][0]["text"], ws.secret_word)

          # 4. Simulate agent writing an .xlsx with 3 uncached formulas (no LibreOffice!)
          xlsx_path = wdir / "calc.xlsx"
          _make_minimal_ooxml_xlsx(xlsx_path)

          # 5. Phase B deterministic audit auto-populates OOXML <v> caches AND checks MCP calls
          audit_no_mcp = await harness.run_deterministic_audit(session, snap, mcp_tool_calls=0)
          self.assertTrue(audit_no_mcp["needs_repair"])
          self.assertIn("mcp_warning", audit_no_mcp)
          # Excel file itself was auto-repaired by Phase B OOXML cache sync!
          self.assertTrue(all(d["ok"] for d in audit_no_mcp["direct_audits"]), audit_no_mcp)

          audit_with_mcp = await harness.run_deterministic_audit(session, snap, mcp_tool_calls=2)
          self.assertFalse(audit_with_mcp["needs_repair"], audit_with_mcp)

          # 6. Verify clean cancel handling
          ws.push_evaluator_frame({"type": "cancel", "reason": "timeout"})
          await asyncio.sleep(0.05)
          self.assertTrue(session.cancelled.is_set())
        finally:
          reader.cancel()
          try:
            await reader
          except asyncio.CancelledError:
            pass

    asyncio.run(_run())


if __name__ == "__main__":
  unittest.main()
