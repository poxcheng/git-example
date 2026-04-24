from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties

from .config import Config, load_config
from .db import Database
from .task_manager import TaskManager
from .telegram_bridge import TelegramBridge


log = logging.getLogger(__name__)


async def run() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg: Config = load_config()

    db = Database(cfg.db_path)
    await db.connect()

    bot = Bot(
        token=cfg.bot_token,
        default=DefaultBotProperties(parse_mode=None),
    )
    dp = Dispatcher()

    bridge_holder: dict[str, TelegramBridge] = {}

    async def on_event(task, event) -> None:
        bridge = bridge_holder.get("bridge")
        if bridge is not None:
            await bridge.forward_event(task, event)

    manager = TaskManager(db=db, work_root=cfg.work_root, on_event=on_event)
    bridge = TelegramBridge(
        bot=bot,
        dp=dp,
        chat_id=cfg.chat_id,
        allowed_user_ids=cfg.allowed_user_ids,
        db=db,
        manager=manager,
    )
    bridge_holder["bridge"] = bridge

    # Recovery: any task marked 'running' in DB from a previous process is actually
    # orphaned (its worker died with the orchestrator). Flip to 'paused' so the
    # user can explicitly /resume after reviewing.
    stale = await db.list_tasks(statuses=["running"])
    for t in stale:
        await db.update_task(t.id, status="paused", pid=0)
    await bridge.announce_startup([t.id for t in stale])

    try:
        await dp.start_polling(bot, handle_signals=True)
    finally:
        log.info("shutting down workers…")
        await manager.shutdown_all()
        await bot.session.close()
        await db.close()


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
