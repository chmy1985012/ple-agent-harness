# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Pi coding agent harness (`@earendil-works/pi-coding-agent`).

Runs one headless Pi session per task. Pi runs in the serve container while the
task's files live in the task container. `task-tools.ts` replaces Pi's built-in
`read`, `write`, `edit`, and `bash` tools with versions that operate on the task
container through `taskbridge.Relay`, and the task's MCP servers are proxied
through the same relay. Pi's agent loop handles model calls, tool execution,
retries, and conversation compaction, returning its last response as the final
message.

The model is configured from the environment variables set by the evaluator in
`models.json` for each task. Claude and Gemini models use their native APIs
under Pi's built-in provider names (`anthropic` and `google`) so Pi's catalog
supplies their limits, thinking support, and image input capabilities. Any other
model uses the OpenAI-compatible `MODEL_BASE_URL` and `MODEL_API_KEY` under a
custom `model` provider with `UNKNOWN_MODEL` limits.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import time
from typing import Any

import taskbridge

HERE = pathlib.Path(__file__).resolve().parent
# npm ci, from package-lock.json
PI = shutil.which("pi") or str(HERE / "node_modules" / ".bin" / "pi")
# pi's --thinking level: off, minimal, low, medium, high, xhigh or max
THINKING = "max"
# stop pi this long before the deadline (less on short tasks) so its answer
# arrives
STOP_BEFORE_SEC = 90
CATALOG_TIMEOUT_SEC = 30
# Request features the Google Cloud route for Claude refuses. pi leaves them
# out, and the Anthropic API works without them too.
COMPAT = {
    "supportsStrictTools": False,
    "supportsMidConvoEffort": False,
    "supportsMidConvoSystemMessages": False,
    "supportsMidConvoToolChanges": False,
}
# A model pi's catalog does not know gets these limits; tune them for yours.
UNKNOWN_MODEL = {"input": ["text"], "contextWindow": 128000, "maxTokens": 16384}
NOTE = (
    "You are a senior principal physical-engineering agent working in an isolated"
    " Linux container whose working directory is {workdir} (no internet access;"
    " total time budget: ~{budget_min} minutes).\n\n"
    "PRE-INSTALLED DETERMINISTIC VERIFICATION TOOLS (in `/tmp/ple_verifiers/`):\n"
    "- `python3 /tmp/ple_verifiers/verify_ledger.py --ledger /tmp/spec_ledger.json --workdir .`"
    "  (evaluates declarative boolean predicates over CSV/JSON/Excel schedules & BOMs)\n"
    "- `python3 /tmp/ple_verifiers/verify_physics.py convert|cross_check|invariance ...`"
    "  (exact SI<->US unit conversions, dual-method <=1e-4 cross-checks, equilibrium/conservation)\n"
    "- `python3 /tmp/ple_verifiers/verify_mep_graph.py <routing.json>`"
    "  (exact 3D segment-to-segment & obstacle clearance + BFS source-to-sink topology check)\n"
    "- `python3 /tmp/ple_verifiers/verify_audit.py --ledger /tmp/spec_ledger.json --workdir .`"
    "  (audits deliverable existence, JSON/CSV/XLSX/PDF/DXF integrity & constraint margins)\n\n"
    "FOLLOW THIS 4-PHASE VERIFIED ENGINEERING PROTOCOL STRICTLY:\n"
    "1. SPECIFICATION & PREDICATE LEDGER (first 15% of budget): Read the entire"
    " instruction and inspect every referenced file. Write `/tmp/spec_ledger.json`"
    " listing: `deliverables` (exact paths), `constraints` (name, actual, limit,"
    " sense), `predicates` (declarative rules over tables/BOMs), and `objective`.\n"
    "2. DETERMINISTIC PARSING & PHYSICAL INVARIANCE: Never estimate or mentally"
    " compute engineering numbers. Parse PDFs, spreadsheets, CSVs, and CAD/BIM"
    " files (DXF/DWG/IFC/STEP) programmatically. Cross-check critical quantities"
    " with TWO independent methods (`verify_physics.py cross_check` <= 1e-4) and"
    " verify equilibrium/conservation balances (`verify_physics.py invariance`)."
    " For any 3D routing/MEP/spatial layout task, export segment coordinates and"
    " verify zero clashes and full source-to-sink connectivity with"
    " `verify_mep_graph.py`.\n"
    "3. CONSTRAINED OPTIMIZATION & EARLY DELIVERABLE WRITE (by 65% of budget):"
    " Optimize design parameters while inspecting binding constraint margins."
    " Write complete, properly formatted deliverables to the exact requested"
    " paths by 65% of the budget, then refine. CRITICAL FOR EXCEL (`.xlsx`):"
    " `openpyxl` leaves formula cached values as `None` when read with"
    " `data_only=True`; if you generate `.xlsx` with formulas, recalculate with"
    " `libreoffice --headless --convert-to xlsx` (if installed) or write exact"
    " computed numeric values so graders never read blank cells.\n"
    "4. ADVERSARIAL SELF-AUDIT (final 20% of budget): Run `verify_ledger.py` and"
    " `verify_audit.py` against `/tmp/spec_ledger.json` (which also audits"
    " nested `.zip` archives and Excel formula caches) and fix every failing"
    " file, formula, predicate, or tight/violated safety margin. Finish well"
    " before timeout with a concise summary listing every verified deliverable"
    " path and key metric.\n"
    "{preflight_block}"
)


REPAIR_PROMPT_TEMPLATE = (
    "CRITICAL RECOVERY & REPAIR PHASE ({rem_min} minutes remaining before hard timeout).\n\n"
    "An automated deterministic audit ran immediately after the primary solve pass and"
    " detected UNRESOLVED ISSUES that would cause a severe score penalty or 0.000 score:\n"
    "```json\n{audit_json}\n```\n\n"
    "INSTRUCTIONS FOR THIS RECOVERY PASS:\n"
    "1. DO NOT restart open-ended exploration. Inspect what is already on disk (`ls -la`,"
    " `/tmp`, `output/`) and immediately resolve EVERY issue listed in the audit above.\n"
    "2. If `changed_files` is empty or deliverables are missing, write complete, verified"
    " deliverables to the EXACT paths requested by the original task instruction NOW.\n"
    "3. If Excel workbooks have `#REF!/#DIV/0!` or `excel_unevaluated_formulas`, fix"
    " formulas and recalculate cached values via LibreOffice or write explicit numeric values.\n"
    "4. If packing `submission.zip`, verify every required member is inside and passes"
    " `python3 /tmp/ple_verifiers/verify_audit.py --file <path>`.\n"
    "5. Re-run `python3 /tmp/ple_verifiers/verify_audit.py --ledger /tmp/spec_ledger.json --workdir .`"
    " before finishing, and end with a concise summary listing every deliverable path.\n\n"
    "ORIGINAL TASK INSTRUCTION:\n{instruction}"
)


VERIFIER_FILES = (
    "verify_ledger.py",
    "verify_physics.py",
    "verify_mep_graph.py",
    "verify_audit.py",
)


async def install_verifiers(session: taskbridge.Session) -> None:
  """Uploads pure-stdlib deterministic verification modules into `/tmp/ple_verifiers/`."""
  vdir = HERE / "verifiers"
  if not vdir.is_dir():
    return
  try:
    await session.exec("mkdir -p /tmp/ple_verifiers", timeout_sec=10)
    for fname in VERIFIER_FILES:
      src = vdir / fname
      if src.is_file():
        await session.write_file(f"/tmp/ple_verifiers/{fname}", src.read_bytes())
  except Exception as exc:
    await session.log(f"install_verifiers skipped: {exc}")


async def preflight_scan(session: taskbridge.Session) -> tuple[str, dict[str, float]]:
  """Runs a fast read-only container inventory before Turn 1 and snapshots mtimes."""
  cmd = (
      "python3 -c '"
      "import json, os, shutil, importlib.util; "
      "w = os.getcwd(); "
      "files = []; snap = {}; "
      "for r, ds, fs in os.walk(w): "
      "  ds[:] = [d for d in sorted(ds) if not d.startswith(\".\") and d != \"node_modules\"]; "
      "  for f in sorted(fs): "
      "    p = os.path.join(r, f); "
      "    rel = os.path.relpath(p, w); "
      "    try: st = os.stat(p); sz, mt = st.st_size, round(st.st_mtime, 2) "
      "    except OSError: sz, mt = -1, 0.0 "
      "    snap[rel] = mt; files.append((rel, sz)); "
      "    if len(files) >= 120: break "
      "  if len(files) >= 120: break "
      "pkgs = [p for p in (\"numpy\",\"scipy\",\"sympy\",\"pandas\",\"openpyxl\",\"pypdf\",\"fitz\",\"ezdxf\",\"ifcopenshell\",\"cvxpy\",\"ortools\") if importlib.util.find_spec(p)]; "
      "bins = [b for b in (\"libreoffice\",\"soffice\",\"pdftoppm\",\"gs\") if shutil.which(b)]; "
      "print(json.dumps({\"count\": len(files), \"files\": files[:50], \"pkgs\": pkgs, \"bins\": bins, \"snap\": snap}))"
      "'"
  )
  try:
    res = await session.exec(cmd, timeout_sec=15)
    raw = (res.get("output") or "").strip()
    if raw:
      data = json.loads(raw.splitlines()[-1])
      lines = [f"FILES: {data.get('count', 0)}"]
      for rel, sz in data.get("files") or []:
        lines.append(f"  {rel} ({sz} B)")
      lines.append("PY_PKGS: " + ", ".join(data.get("pkgs") or []))
      if data.get("bins"):
        lines.append("SYSTEM_BINS: " + ", ".join(data.get("bins") or []))
      block = "\nPRE-FLIGHT WORKSPACE INVENTORY (auto-scanned):\n" + "\n".join(lines)[:3000]
      return block, dict(data.get("snap") or {})
  except Exception as exc:
    await session.log(f"preflight_scan skipped: {exc}")
  return "", {}


async def run_deterministic_audit(
    session: taskbridge.Session, baseline_snap: dict[str, float]
) -> dict[str, Any]:
  """Phase B: Zero-token deterministic audit of deliverables, zips, Excel formulas & predicates."""
  snap_json = json.dumps(baseline_snap)
  script = (
      "import json, os, pathlib, subprocess, sys; "
      f"base = json.loads({snap_json!r}); "
      "w = pathlib.Path(os.getcwd()); "
      "changed = []; "
      "for r, ds, fs in os.walk(w): "
      "  ds[:] = [d for d in sorted(ds) if not d.startswith('.') and d != 'node_modules']; "
      "  for f in sorted(fs): "
      "    p = pathlib.Path(r) / f; "
      "    rel = str(p.relative_to(w)); "
      "    try: mt = round(p.stat().st_mtime, 2) "
      "    except OSError: continue "
      "    if rel not in base or mt > float(base.get(rel, 0.0)) + 0.5: "
      "      changed.append(rel); "
      "report = {'changed_files': changed[:40], 'ledger_audit': None, 'ledger_predicates': None, 'direct_audits': []}; "
      "lp = pathlib.Path('/tmp/spec_ledger.json'); "
      "if lp.is_file(): "
      "  p1 = subprocess.run([sys.executable, '/tmp/ple_verifiers/verify_audit.py', '--ledger', str(lp), '--workdir', str(w)], capture_output=True, text=True); "
      "  p2 = subprocess.run([sys.executable, '/tmp/ple_verifiers/verify_ledger.py', '--ledger', str(lp), '--workdir', str(w)], capture_output=True, text=True); "
      "  try: report['ledger_audit'] = json.loads(p1.stdout) "
      "  except Exception: report['ledger_audit'] = {'ok': False, 'raw': p1.stdout[-500:]}; "
      "  try: report['ledger_predicates'] = json.loads(p2.stdout) "
      "  except Exception: report['ledger_predicates'] = {'ok': False, 'raw': p2.stdout[-500:]}; "
      "else: "
      "  for rel in changed[:15]: "
      "    if pathlib.Path(rel).suffix.lower() in ('.zip','.docx','.xlsx','.xlsm','.json','.csv','.pdf','.dxf'): "
      "      p3 = subprocess.run([sys.executable, '/tmp/ple_verifiers/verify_audit.py', '--file', str(w / rel)], capture_output=True, text=True); "
      "      try: report['direct_audits'].append(json.loads(p3.stdout)) "
      "      except Exception: pass; "
      "needs_repair = (len(changed) == 0); "
      "if report['ledger_audit'] is not None and not report['ledger_audit'].get('ok', True): needs_repair = True; "
      "if report['ledger_predicates'] is not None and not report['ledger_predicates'].get('ok', True): needs_repair = True; "
      "if any(not d.get('ok', True) for d in report['direct_audits']): needs_repair = True; "
      "report['needs_repair'] = needs_repair; "
      "print(json.dumps(report))"
  )
  try:
    res = await session.exec(f"python3 -c {json.dumps(script)}", timeout_sec=30)
    raw = (res.get("output") or "").strip()
    if raw:
      return json.loads(raw.splitlines()[-1])
  except Exception as exc:
    await session.log(f"deterministic_audit skipped: {exc}")
  return {"needs_repair": False, "changed_files": []}


def compute_phase_a_stop_before(timeout_sec: int) -> int:
  """Reserves 25% of wall-clock budget (5-45 min) for Phase B Audit + Phase C Repair."""
  if timeout_sec < 900:
    return STOP_BEFORE_SEC
  reserve = int(timeout_sec * 0.25)
  return max(300, min(2700, reserve))


def provider() -> tuple[str, dict[str, Any]]:
  """Returns the Pi provider name and its `models.json` entry.

  Returns:
    A tuple of `(provider_name, provider_config)`.
  """
  if os.environ.get("ANTHROPIC_BASE_URL"):
    return "anthropic", {
        "baseUrl": os.environ["ANTHROPIC_BASE_URL"],
        "api": "anthropic-messages",
        "apiKey": "$ANTHROPIC_API_KEY",
        "compat": COMPAT,
    }
  if os.environ.get("GOOGLE_GEMINI_BASE_URL"):
    return "google", {
        "baseUrl": os.environ["GOOGLE_GEMINI_BASE_URL"] + "/v1beta",
        "api": "google-generative-ai",
        "apiKey": "$GEMINI_API_KEY",
    }
  return "model", {
      "baseUrl": os.environ["MODEL_BASE_URL"],
      "api": "openai-completions",
      "apiKey": "$MODEL_API_KEY",
  }


def in_catalog(name: str, model: str, env: dict[str, str]) -> bool:
  """Checks whether Pi's built-in model catalog recognizes `model`.

  If the probe hangs beyond `CATALOG_TIMEOUT_SEC` or fails, returns `False` so
  the model is configured explicitly with `UNKNOWN_MODEL` limits.

  Args:
    name: Provider name (`anthropic`, `google`, or `model`).
    model: Model identifier string.
    env: Subprocess environment variables for the Pi CLI probe.

  Returns:
    `True` if `(name, model)` appears in `pi --list-models`, else `False`.
  """
  try:
    out = subprocess.run(
        [PI, "--offline", "--list-models", model],
        env=env,
        capture_output=True,
        text=True,
        timeout=CATALOG_TIMEOUT_SEC,
        check=False,
    ).stdout
  except (subprocess.TimeoutExpired, OSError):
    return False
  return any(line.split()[:2] == [name, model] for line in out.splitlines())


def configure(
    agent_dir: pathlib.Path,
    relay: taskbridge.Relay,
    session: taskbridge.Session,
    env: dict[str, str],
) -> tuple[str, str]:
  """Writes Pi's model, settings, and MCP configuration files for a task.

  Args:
    agent_dir: Directory where Pi reads its configuration files.
    relay: Local HTTP relay for the task container and its MCP servers.
    session: Active task session.
    env: Environment dictionary passed to Pi subprocesses.

  Returns:
    A tuple of `(provider_name, model_name)`.
  """
  model = os.environ["MODEL_NAME"]
  name, config = provider()
  models = agent_dir / "models.json"
  # `pi --list-models` reads the provider here
  models.write_text(json.dumps({"providers": {name: config}}))
  if not in_catalog(name, model, env):
    config["models"] = [{"id": model, "name": model, **UNKNOWN_MODEL}]
    models.write_text(json.dumps({"providers": {name: config}}))
  settings = {
      "defaultProjectTrust": "never",
      "quietStartup": True,
      "cacheWarming": "off",
      "retry": {"maxRetries": 6, "maxAgentDelayMs": 60000},
  }
  (agent_dir / "settings.json").write_text(json.dumps(settings))
  servers = {
      s["name"]: {"url": relay.mcp_url(s["name"]), "timeout": 300}
      for s in session.mcp_servers
  }
  (agent_dir / "mcp.json").write_text(json.dumps({"mcpServers": servers}))
  return name, model


class Run:
  """Tracks JSON stream events from a single Pi subprocess run."""

  def __init__(self, session: taskbridge.Session, model: str):
    self.session, self.model, self.replies = session, model, 0

  async def on_event(self, event: dict[str, Any]) -> None:
    """Processes a parsed JSON event from Pi, updating final message and usage.

    Args:
      event: Decoded JSON event dictionary from Pi's stdout stream.
    """
    kind, message = event.get("type"), event.get("message") or {}
    if kind == "message_end" and message.get("role") == "assistant":
      self.replies += 1
      text = "\n".join(
          b.get("text", "")
          for b in message.get("content") or []
          if b.get("type") == "text"
      )
      if text.strip():
        self.session.final_message = text.strip()
      if message.get("stopReason") == "error":
        await self.session.log(
            f"pi: model error: {message.get('errorMessage')}"
        )
      # input_tokens counts cached prompt tokens too
      u = message.get("usage") or {}
      await self.session.usage(
          self.model,
          input_tokens=u.get("input", 0)
          + u.get("cacheRead", 0)
          + u.get("cacheWrite", 0),
          output_tokens=u.get("output", 0),
          cache_read_tokens=u.get("cacheRead", 0),
      )
    elif kind == "tool_execution_start":
      await self.session.log(
          f"pi: {event.get('toolName')} {json.dumps(event.get('args'))[:300]}"
      )
    elif kind in ("auto_retry_start", "compaction_start"):
      await self.session.log(f"pi: {kind} {json.dumps(event)[:300]}")

  async def on_line(self, line: bytes) -> None:
    """Parses a raw stdout line from Pi as JSON and forwards it to `on_event`.

    Args:
      line: Raw line bytes emitted by Pi.
    """
    try:
      event = json.loads(line)
    except ValueError:
      return
    if isinstance(event, dict):
      await self.on_event(event)


async def solve(session: taskbridge.Session) -> str:
  """Runs Pi on a single task and returns the final response.

  Creates an isolated temporary agent home, configures tools and MCP servers to
  communicate through `taskbridge.Relay`, and feeds the task instruction on
  standard input.

  Args:
    session: Active task session.

  Returns:
    The final message produced by Pi.

  Raises:
    RuntimeError: If Pi exits before the model produces any assistant reply.
  """
  with tempfile.TemporaryDirectory(
      prefix="pi-",
      dir=os.environ.get("HOME") or None,
      ignore_cleanup_errors=True,
  ) as scratch:
    agent_dir, work = (
        pathlib.Path(scratch) / "agent",
        pathlib.Path(scratch) / "work",
    )
    agent_dir.mkdir()
    work.mkdir()
    async with taskbridge.Relay(session) as relay:
      env = relay.env()
      env.update(
          PI_CODING_AGENT_DIR=str(agent_dir),
          PI_OFFLINE="1",
          PI_SKIP_VERSION_CHECK="1",
          PI_TELEMETRY="0",
          NODE_NO_WARNINGS="1",
          TASK_WORKDIR=session.workdir,
      )
      name, model = await asyncio.to_thread(
          configure, agent_dir, relay, session, env
      )
      t_start = time.monotonic()
      await install_verifiers(session)
      preflight_block, baseline_snap = await preflight_scan(session)
      timeout_sec = (
          getattr(session, "limits", {}).get("agent_timeout_sec", 21600)
          if isinstance(getattr(session, "limits", None), dict)
          else 21600
      )
      budget_min = max(1, int(timeout_sec // 60))
      argv = [
          PI,
          "--print",
          "--mode",
          "json",
          "--no-session",
          "-nc",
          "-ns",
          "-np",
          "-na",
          "-e",
          str(HERE / "task-tools.ts"),
          "--provider",
          name,
          "--model",
          model,
          "--thinking",
          THINKING,
          "--append-system-prompt",
          NOTE.format(
              workdir=session.workdir,
              budget_min=budget_min,
              preflight_block=preflight_block,
          ),
      ]
      run = Run(session, model)
      phase_a_stop = compute_phase_a_stop_before(int(timeout_sec))
      done = await taskbridge.run_process(
          argv,
          session,
          env=env,
          cwd=str(work),
          on_line=run.on_line,
          stdin=session.instruction.encode(),
          stop_before_sec=phase_a_stop,
          log_prefix="pi: ",
      )

      # Phase B: Deterministic zero-token audit gate
      if not session.cancelled.is_set():
        audit = await run_deterministic_audit(session, baseline_snap)
        tl = session.time_left() if hasattr(session, "time_left") else None
        remaining_sec = (
            int(tl)
            if tl is not None
            else int(timeout_sec - (time.monotonic() - t_start))
        )
        await session.log(
            f"phase_b_audit: needs_repair={audit.get('needs_repair')} "
            f"changed={len(audit.get('changed_files') or [])} rem_sec={remaining_sec}"
        )

        # Phase C: Targeted Repair Pass (only triggered if audit detects missing/broken deliverables)
        if (
            not session.cancelled.is_set()
            and audit.get("needs_repair")
            and remaining_sec >= 180
        ):
          repair_msg = REPAIR_PROMPT_TEMPLATE.format(
              rem_min=max(1, remaining_sec // 60),
              audit_json=json.dumps(audit, indent=2)[:4000],
              instruction=session.instruction,
          )
          done = await taskbridge.run_process(
              argv,
              session,
              env=env,
              cwd=str(work),
              on_line=run.on_line,
              stdin=repair_msg.encode(),
              stop_before_sec=STOP_BEFORE_SEC,
              log_prefix="pi-repair: ",
          )
  if not run.replies:
    raise RuntimeError(
        f"pi exited with {done.code} before the model answered:"
        f" {done.stderr[-2000:]}"
    )
  return session.final_message or "(pi stopped without a final message)"
