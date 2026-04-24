from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path
from typing import Awaitable, Callable, Optional

from . import ipc
from .db import Database, Task


EventHandler = Callable[[Task, ipc.OutMessage], Awaitable[None]]


class TaskRunner:
    """Owns a single agent worker subprocess for one task."""

    def __init__(
        self,
        task: Task,
        db: Database,
        on_event: EventHandler,
    ):
        self.task = task
        self.db = db
        self._on_event = on_event
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._stdout_task: Optional[asyncio.Task] = None
        self._stderr_task: Optional[asyncio.Task] = None
        self._ready = asyncio.Event()

    @property
    def pid(self) -> Optional[int]:
        return self._proc.pid if self._proc else None

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def start(self) -> None:
        Path(self.task.cwd).mkdir(parents=True, exist_ok=True)
        args = [
            sys.executable,
            "-u",
            "-m",
            "tgagents.agent_worker",
            "--cwd",
            self.task.cwd,
        ]
        if self.task.sdk_session_id:
            args.extend(["--resume", self.task.sdk_session_id])

        self._proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={**os.environ},
        )
        await self.db.update_task(self.task.id, pid=self._proc.pid, status="running")
        self._stdout_task = asyncio.create_task(self._read_stdout())
        self._stderr_task = asyncio.create_task(self._read_stderr())

    async def wait_ready(self, timeout: float = 30.0) -> bool:
        try:
            await asyncio.wait_for(self._ready.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False

    async def send_user_message(self, text: str) -> None:
        if not self.is_running or self._proc is None or self._proc.stdin is None:
            raise RuntimeError("worker is not running")
        line = ipc.dumps(ipc.UserMessage(text=text)) + "\n"
        self._proc.stdin.write(line.encode("utf-8"))
        await self._proc.stdin.drain()
        await self.db.record_event(self.task.id, "user", {"text": text})

    async def stop(self, *, graceful_timeout: float = 5.0) -> None:
        proc = self._proc
        if proc is None or proc.returncode is not None:
            return
        try:
            if proc.stdin and not proc.stdin.is_closing():
                proc.stdin.write((ipc.dumps(ipc.Shutdown()) + "\n").encode("utf-8"))
                await proc.stdin.drain()
                proc.stdin.close()
        except (BrokenPipeError, ConnectionResetError):
            pass

        try:
            await asyncio.wait_for(proc.wait(), graceful_timeout)
        except asyncio.TimeoutError:
            try:
                proc.send_signal(signal.SIGTERM)
                await asyncio.wait_for(proc.wait(), graceful_timeout)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        await self._cleanup()

    async def _cleanup(self) -> None:
        for t in (self._stdout_task, self._stderr_task):
            if t and not t.done():
                t.cancel()
        await self.db.update_task(self.task.id, pid=0)

    async def _read_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        async for raw in self._proc.stdout:
            line = raw.decode("utf-8", errors="replace").rstrip("\n")
            if not line.strip():
                continue
            try:
                event = ipc.loads_out(line)
            except Exception as exc:  # noqa: BLE001
                await self.db.record_event(
                    self.task.id, "system", {"parse_error": str(exc), "raw": line}
                )
                continue

            if isinstance(event, ipc.Ready):
                self._ready.set()

            if isinstance(event, ipc.Result) and event.session_id:
                await self.db.update_task(self.task.id, sdk_session_id=event.session_id)
                latest = await self.db.get_task(self.task.id)
                if latest:
                    self.task = latest

            await self.db.record_event(self.task.id, event.type, event.model_dump())
            try:
                await self._on_event(self.task, event)
            except Exception as exc:  # noqa: BLE001
                await self.db.record_event(
                    self.task.id, "system", {"handler_error": str(exc)}
                )
        # stdout EOF -> worker exited. If we didn't intentionally stop it,
        # flip the DB so the operator sees it as paused.
        current = await self.db.get_task(self.task.id)
        if current and current.status == "running":
            await self.db.update_task(self.task.id, status="paused", pid=0)

    async def _read_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        async for raw in self._proc.stderr:
            line = raw.decode("utf-8", errors="replace").rstrip("\n")
            if line:
                await self.db.record_event(self.task.id, "system", {"stderr": line})


class TaskManager:
    def __init__(self, db: Database, work_root: Path, on_event: EventHandler):
        self.db = db
        self.work_root = work_root
        self._on_event = on_event
        self._runners: dict[int, TaskRunner] = {}

    def _cwd_for(self, task_id: int) -> str:
        return str((self.work_root / f"task-{task_id}").resolve())

    async def create_and_start(self, topic_id: int, title: str) -> Task:
        # Use topic_id as placeholder; we fix cwd after we know the id.
        task = await self.db.create_task(topic_id=topic_id, title=title, cwd="")
        cwd = self._cwd_for(task.id)
        Path(cwd).mkdir(parents=True, exist_ok=True)
        await self.db.conn.execute("UPDATE tasks SET cwd = ? WHERE id = ?", (cwd, task.id))
        await self.db.conn.commit()
        task = await self.db.get_task(task.id) or task
        await self._spawn(task)
        return task

    async def resume(self, task: Task) -> None:
        if task.id in self._runners and self._runners[task.id].is_running:
            return
        await self._spawn(task)

    async def _spawn(self, task: Task) -> TaskRunner:
        runner = TaskRunner(task, self.db, self._on_event)
        self._runners[task.id] = runner
        await runner.start()
        await runner.wait_ready()
        return runner

    async def stop(self, task_id: int, *, final_status: str = "paused") -> None:
        runner = self._runners.pop(task_id, None)
        if runner:
            await runner.stop()
        await self.db.update_task(task_id, status=final_status, pid=0)

    async def send(self, task_id: int, text: str) -> None:
        runner = self._runners.get(task_id)
        if runner is None or not runner.is_running:
            raise RuntimeError("task is not running; /resume it first")
        await runner.send_user_message(text)

    def runner(self, task_id: int) -> Optional[TaskRunner]:
        return self._runners.get(task_id)

    async def shutdown_all(self) -> None:
        await asyncio.gather(
            *(self.stop(tid, final_status="paused") for tid in list(self._runners)),
            return_exceptions=True,
        )
