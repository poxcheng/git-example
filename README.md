# tgagents — per-task Claude agents, one Telegram topic each

Spawn an independent Claude agent per task. Each task gets its own **topic in a Telegram
forum supergroup** — that is your "conversation window" for it. The agent streams
progress into the topic, and your replies in the topic go back to the agent as
follow-up instructions. Tasks are resumable across orchestrator restarts.

## How it works

```
General topic       ──► /new, /list, /kill
Topic "task · foo"  ──► talk to task #N's agent; /stop /resume /done
```

The orchestrator is one Python process. Each active task is a separate
`python -m tgagents.agent_worker` subprocess with its own working directory and
its own `ClaudeSDKClient`. Session ids are persisted in SQLite so you can
`/resume` a paused task and the agent keeps its context.

## Setup

1. **Create a bot** with [@BotFather](https://t.me/BotFather) and copy the token.
2. **Create a supergroup**, open group settings → *Topics* → enable.
3. Add your bot as an **admin** of that group with "Manage Topics" permission.
4. Get the group's `chat_id` (starts with `-100…`). Easiest: forward a message
   from the group to [@userinfobot](https://t.me/userinfobot).
5. Copy env and fill in:
   ```bash
   cp .env.example .env
   # edit BOT_TOKEN, CHAT_ID, ANTHROPIC_API_KEY
   ```
6. Install:
   ```bash
   pip install -e .
   ```
7. Run:
   ```bash
   python -m tgagents
   ```
   You should see `✅ orchestrator online` in the group's General topic.

## Commands

**In the General topic**
- `/new <title>` — create a topic and spawn an agent for it
- `/list` — list tasks with status
- `/kill <task_id>` — terminate a task's worker

**Inside a task topic**
- any plain text — forwarded to that task's agent as a user message
- `/stop` — pause the agent (SIGTERM); session id is kept for later
- `/resume` — respawn the agent with `resume=<session_id>`
- `/done` — mark complete and close the topic

## Data

- `tgagents.db` — tasks + event log (SQLite).
- `WORK_ROOT/task-<id>/` — each task's isolated working directory. Agents can
  freely read/write/run commands inside this directory.

## Safety notes

- `permission_mode="acceptEdits"` is used — agents will edit files and run bash
  without per-operation approval. Keep `WORK_ROOT` off your real projects, or
  point each task at a dedicated repo/worktree.
- Set `ALLOWED_USER_IDS` in `.env` to lock commands to your own account.
- On orchestrator restart, active tasks are marked **paused** (not auto-resumed)
  so you can review before the agent keeps acting.
