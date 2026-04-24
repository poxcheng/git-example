from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class Config:
    bot_token: str
    chat_id: int
    allowed_user_ids: frozenset[int]
    work_root: Path
    db_path: Path

    def is_user_allowed(self, user_id: int) -> bool:
        return not self.allowed_user_ids or user_id in self.allowed_user_ids


def load_config() -> Config:
    load_dotenv()

    bot_token = os.environ.get("BOT_TOKEN", "").strip()
    if not bot_token:
        raise RuntimeError("BOT_TOKEN is required")

    chat_id_raw = os.environ.get("CHAT_ID", "").strip()
    if not chat_id_raw:
        raise RuntimeError("CHAT_ID is required")
    chat_id = int(chat_id_raw)

    allowed_raw = os.environ.get("ALLOWED_USER_IDS", "").strip()
    allowed = frozenset(int(x) for x in allowed_raw.split(",") if x.strip())

    work_root = Path(os.environ.get("WORK_ROOT", "./work")).resolve()
    work_root.mkdir(parents=True, exist_ok=True)

    db_path = Path(os.environ.get("DB_PATH", "./tgagents.db")).resolve()

    if not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        raise RuntimeError("ANTHROPIC_API_KEY is required (consumed by claude-agent-sdk)")

    return Config(
        bot_token=bot_token,
        chat_id=chat_id,
        allowed_user_ids=allowed,
        work_root=work_root,
        db_path=db_path,
    )
