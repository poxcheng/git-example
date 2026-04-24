"""Agent worker subprocess.

Reads arguments from argv:
    python -m tgagents.agent_worker --cwd <dir> [--resume <session_id>]

Reads IPC commands as JSONL on stdin, writes events as JSONL on stdout.
Any Python-level diagnostics go to stderr.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from typing import Any, Optional

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ResultMessage,
)

from . import ipc


def _write(msg: Any) -> None:
    sys.stdout.write(ipc.dumps(msg) + "\n")
    sys.stdout.flush()


def _log(text: str) -> None:
    sys.stderr.write(text.rstrip() + "\n")
    sys.stderr.flush()


async def _read_stdin_line(loop: asyncio.AbstractEventLoop) -> Optional[str]:
    """Read one line from stdin without blocking the loop."""
    line = await loop.run_in_executor(None, sys.stdin.readline)
    if not line:
        return None
    return line.rstrip("\n")


def _extract_blocks(message: AssistantMessage) -> list[ipc.OutMessage]:
    out: list[ipc.OutMessage] = []
    for block in message.content:
        btype = getattr(block, "type", None)
        if btype == "text":
            text = getattr(block, "text", "") or ""
            if text.strip():
                out.append(ipc.AssistantText(text=text))
        elif btype == "tool_use":
            out.append(
                ipc.ToolUse(
                    name=getattr(block, "name", "?"),
                    input=getattr(block, "input", {}) or {},
                )
            )
        # Thinking blocks intentionally not forwarded to keep TG topics readable.
    return out


async def _pump_response(client: ClaudeSDKClient) -> Optional[str]:
    """Stream one response turn. Returns the session_id from ResultMessage if present."""
    session_id: Optional[str] = None
    async for message in client.receive_response():
        if isinstance(message, AssistantMessage):
            for event in _extract_blocks(message):
                _write(event)
        elif isinstance(message, ResultMessage):
            session_id = getattr(message, "session_id", None)
            cost = getattr(message, "total_cost_usd", None)
            _write(ipc.Result(session_id=session_id, cost_usd=cost))
        # Other message types (system init, tool_result) are ignored; the
        # tool_use event already told the operator what's happening.
    return session_id


async def run(cwd: str, resume: Optional[str]) -> int:
    os.makedirs(cwd, exist_ok=True)
    options = ClaudeAgentOptions(
        cwd=cwd,
        resume=resume,
        permission_mode="acceptEdits",
        allowed_tools=["Read", "Edit", "Write", "Bash", "Grep", "Glob"],
    )

    loop = asyncio.get_running_loop()

    try:
        async with ClaudeSDKClient(options=options) as client:
            _write(ipc.Ready())
            while True:
                line = await _read_stdin_line(loop)
                if line is None:
                    # stdin closed -> orchestrator went away; exit cleanly.
                    return 0
                if not line.strip():
                    continue
                try:
                    cmd = ipc.loads_in(line)
                except Exception as exc:  # noqa: BLE001
                    _write(ipc.WorkerError(message=f"bad IPC line: {exc}"))
                    continue

                if isinstance(cmd, ipc.Shutdown):
                    return 0
                if isinstance(cmd, ipc.UserMessage):
                    try:
                        await client.query(cmd.text)
                        await _pump_response(client)
                    except Exception as exc:  # noqa: BLE001
                        _write(ipc.WorkerError(message=f"{type(exc).__name__}: {exc}"))
    except Exception as exc:  # noqa: BLE001
        _write(ipc.WorkerError(message=f"fatal {type(exc).__name__}: {exc}"))
        return 1


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cwd", required=True)
    parser.add_argument("--resume", default=None)
    args = parser.parse_args()

    exit_code = asyncio.run(run(cwd=args.cwd, resume=args.resume))
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
