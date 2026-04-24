from __future__ import annotations

import html
import logging
from typing import TYPE_CHECKING

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import Message

from . import ipc
from .db import Database, Task

if TYPE_CHECKING:
    from .task_manager import TaskManager


log = logging.getLogger(__name__)

MAX_MSG_LEN = 3800  # Telegram hard cap is 4096; leave headroom for prefixes.


def _truncate(text: str, limit: int = MAX_MSG_LEN) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 20] + "\n… [truncated]"


def _fmt_tool_use(event: ipc.ToolUse) -> str:
    name = event.name
    args = event.input or {}
    # Best-effort pretty args for common tools
    if name in {"Edit", "Write", "Read"} and "file_path" in args:
        return f"🔧 <b>{html.escape(name)}</b> <code>{html.escape(str(args['file_path']))}</code>"
    if name == "Bash" and "command" in args:
        cmd = str(args["command"])
        if len(cmd) > 200:
            cmd = cmd[:200] + "…"
        return f"🔧 <b>Bash</b>\n<pre>{html.escape(cmd)}</pre>"
    if name in {"Grep", "Glob"} and "pattern" in args:
        return f"🔧 <b>{html.escape(name)}</b> <code>{html.escape(str(args['pattern']))}</code>"
    return f"🔧 <b>{html.escape(name)}</b>"


class TelegramBridge:
    def __init__(
        self,
        bot: Bot,
        dp: Dispatcher,
        chat_id: int,
        allowed_user_ids: frozenset[int],
        db: Database,
        manager: "TaskManager",
    ):
        self.bot = bot
        self.dp = dp
        self.chat_id = chat_id
        self.allowed_user_ids = allowed_user_ids
        self.db = db
        self.manager = manager
        self._register_handlers()

    # ---------- outbound (worker events -> TG) ----------

    async def forward_event(self, task: Task, event: ipc.OutMessage) -> None:
        if isinstance(event, ipc.AssistantText):
            await self._send(task.topic_id, _truncate(event.text))
        elif isinstance(event, ipc.ToolUse):
            await self._send(task.topic_id, _fmt_tool_use(event), parse_mode="HTML")
        elif isinstance(event, ipc.ToolResult):
            if not event.ok:
                await self._send(task.topic_id, f"⚠️ tool failed: {event.summary}")
        elif isinstance(event, ipc.Result):
            cost = f" · ${event.cost_usd:.4f}" if event.cost_usd is not None else ""
            await self._send(task.topic_id, f"✅ turn done{cost}")
        elif isinstance(event, ipc.WorkerError):
            await self._send(task.topic_id, f"⚠️ {_truncate(event.message)}")
        elif isinstance(event, ipc.Ready):
            # Do not spam; Ready is used internally.
            pass

    async def _send(self, thread_id: int, text: str, **kwargs) -> None:
        try:
            await self.bot.send_message(
                chat_id=self.chat_id,
                message_thread_id=thread_id,
                text=text,
                **kwargs,
            )
        except TelegramBadRequest as exc:
            log.warning("TG send failed (thread=%s): %s", thread_id, exc)

    async def announce_startup(self, paused_task_ids: list[int]) -> None:
        if paused_task_ids:
            for tid in paused_task_ids:
                task = await self.db.get_task(tid)
                if task:
                    await self._send(
                        task.topic_id,
                        "💤 orchestrator restarted — reply /resume to continue this task.",
                    )
        try:
            await self.bot.send_message(self.chat_id, "✅ orchestrator online")
        except TelegramBadRequest as exc:
            log.warning("TG announce failed: %s", exc)

    # ---------- inbound (TG -> orchestrator) ----------

    def _auth_ok(self, message: Message) -> bool:
        if message.chat.id != self.chat_id:
            return False
        if not self.allowed_user_ids:
            return True
        return bool(message.from_user and message.from_user.id in self.allowed_user_ids)

    def _is_general(self, message: Message) -> bool:
        # "General" topic has no message_thread_id (or is_topic_message is False).
        return not getattr(message, "is_topic_message", False)

    def _register_handlers(self) -> None:
        dp = self.dp

        @dp.message(CommandStart())
        async def _start(message: Message) -> None:
            if not self._auth_ok(message):
                return
            await message.answer(
                "Hi. Use /new <title> in the General topic to spawn a task agent."
            )

        @dp.message(Command("new"))
        async def _new(message: Message) -> None:
            if not self._auth_ok(message) or not self._is_general(message):
                return
            title = (message.text or "").removeprefix("/new").strip()
            if not title:
                await message.reply("Usage: /new <title>")
                return
            try:
                topic = await self.bot.create_forum_topic(
                    chat_id=self.chat_id, name=f"task · {title[:50]}"
                )
            except TelegramBadRequest as exc:
                await message.reply(
                    f"Cannot create topic: {exc}\n"
                    "Make sure the group has Topics enabled and the bot is admin."
                )
                return
            task = await self.manager.create_and_start(
                topic_id=topic.message_thread_id, title=title
            )
            await self._send(
                task.topic_id,
                f"🆕 task #{task.id} · {html.escape(task.title)}\n"
                f"cwd: <code>{html.escape(task.cwd)}</code>\n"
                f"Send me instructions in this topic. Commands: /stop /resume /done",
                parse_mode="HTML",
            )
            await message.reply(f"Spawned task #{task.id} in its own topic.")

        @dp.message(Command("list"))
        async def _list(message: Message) -> None:
            if not self._auth_ok(message) or not self._is_general(message):
                return
            tasks = await self.db.list_tasks()
            if not tasks:
                await message.reply("No tasks yet.")
                return
            lines = [
                f"#{t.id} [{t.status}] {t.title}" for t in tasks
            ]
            await message.reply("\n".join(lines))

        @dp.message(Command("kill"))
        async def _kill(message: Message) -> None:
            if not self._auth_ok(message) or not self._is_general(message):
                return
            parts = (message.text or "").split()
            if len(parts) != 2 or not parts[1].isdigit():
                await message.reply("Usage: /kill <task_id>")
                return
            task_id = int(parts[1])
            await self.manager.stop(task_id, final_status="stopped")
            await message.reply(f"Killed task #{task_id}.")

        # --- Topic commands (must come before the plain-text catchall) ---

        @dp.message(Command("stop"), F.is_topic_message)
        async def _stop(message: Message) -> None:
            if not self._auth_ok(message):
                return
            task = await self._task_for_topic(message)
            if not task:
                return
            await self.manager.stop(task.id, final_status="paused")
            await message.reply("⏸ paused. /resume to continue.")

        @dp.message(Command("resume"), F.is_topic_message)
        async def _resume(message: Message) -> None:
            if not self._auth_ok(message):
                return
            task = await self._task_for_topic(message)
            if not task:
                return
            latest = await self.db.get_task(task.id)
            assert latest is not None
            try:
                await self.manager.resume(latest)
                await message.reply("▶️ resumed.")
            except Exception as exc:  # noqa: BLE001
                await message.reply(f"⚠️ resume failed: {exc}")

        @dp.message(Command("done"), F.is_topic_message)
        async def _done(message: Message) -> None:
            if not self._auth_ok(message):
                return
            task = await self._task_for_topic(message)
            if not task:
                return
            await self.manager.stop(task.id, final_status="done")
            try:
                await self.bot.close_forum_topic(
                    chat_id=self.chat_id, message_thread_id=task.topic_id
                )
            except TelegramBadRequest:
                pass
            await message.reply(f"🏁 task #{task.id} marked done.")

        @dp.message(F.is_topic_message & F.text & ~F.text.startswith("/"))
        async def _topic_text(message: Message) -> None:
            if not self._auth_ok(message):
                return
            task = await self._task_for_topic(message)
            if not task:
                return
            try:
                await self.manager.send(task.id, message.text or "")
            except RuntimeError as exc:
                await message.reply(f"⚠️ {exc}")

    async def _task_for_topic(self, message: Message) -> Task | None:
        thread_id = message.message_thread_id
        if thread_id is None:
            return None
        task = await self.db.get_task_by_topic(thread_id)
        if task is None:
            await message.reply("No task bound to this topic.")
        return task
