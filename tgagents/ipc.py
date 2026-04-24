from __future__ import annotations

import json
from typing import Any, Literal, Union

from pydantic import BaseModel, Field, TypeAdapter


# ---------- orchestrator -> worker ----------


class UserMessage(BaseModel):
    type: Literal["user_message"] = "user_message"
    text: str


class Shutdown(BaseModel):
    type: Literal["shutdown"] = "shutdown"


InMessage = Union[UserMessage, Shutdown]
IN_ADAPTER: TypeAdapter[InMessage] = TypeAdapter(InMessage)


# ---------- worker -> orchestrator ----------


class AssistantText(BaseModel):
    type: Literal["assistant_text"] = "assistant_text"
    text: str


class ToolUse(BaseModel):
    type: Literal["tool_use"] = "tool_use"
    name: str
    input: dict[str, Any] = Field(default_factory=dict)


class ToolResult(BaseModel):
    type: Literal["tool_result"] = "tool_result"
    ok: bool = True
    summary: str = ""


class Result(BaseModel):
    type: Literal["result"] = "result"
    session_id: str | None = None
    cost_usd: float | None = None


class WorkerError(BaseModel):
    type: Literal["error"] = "error"
    message: str


class Ready(BaseModel):
    type: Literal["ready"] = "ready"


OutMessage = Union[AssistantText, ToolUse, ToolResult, Result, WorkerError, Ready]
OUT_ADAPTER: TypeAdapter[OutMessage] = TypeAdapter(OutMessage)


def dumps(msg: BaseModel) -> str:
    return msg.model_dump_json()


def loads_in(line: str) -> InMessage:
    return IN_ADAPTER.validate_python(json.loads(line))


def loads_out(line: str) -> OutMessage:
    return OUT_ADAPTER.validate_python(json.loads(line))
