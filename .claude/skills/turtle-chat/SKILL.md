---
name: turtle-chat
description: Talk to the running Turtle App, the LangGraph home-theater assistant served over HTTP on the home server (192.168.1.205 / 192.168.1.250), through its /chat and /health API. It sends messages and relays Turtle's replies, continues threads, checks whether the app is up, debugs a wrong or misrouted answer, and smoke-tests all four agents after a change. Use it whenever the user wants to ask turtle (or "the app", "the assistant", "the server", "this process") anything, check if turtle is running, try a prompt against the deployed app, reproduce a bug end to end, or verify an agent or prompt change, even if they never mention the API, /chat or curl.
---

# Talking to Turtle App

Turtle App has two endpoints: `GET /health` and `POST /chat {message, thread_id?}`, which returns
`{response, thread_id}`. Behind `/chat`, a supervisor LLM sends each message to one of four agents.
The API returns only the text of the last message.

`scripts/turtle_chat.py` in this skill's folder wraps both endpoints and uses only the standard
library. Use it instead of hand-written curl, because curl gets three things wrong here:

- It accepts the look-alike service on port 8202.
- It can't connect from inside the Claude Code sandbox.
- It doesn't retry the 503 the app returns while it warms up.

The commands below assume you're in the turtle-app repo root:

```bash
python3 .claude/skills/turtle-chat/scripts/turtle_chat.py health
python3 .claude/skills/turtle-chat/scripts/turtle_chat.py chat "Tell me about Heat (1995)" --url URL
python3 .claude/skills/turtle-chat/scripts/turtle_chat.py smoke --url URL
```

A single `/chat` call can take a minute or more. Give the Bash call a long `timeout`: 200000 ms for
`chat` and 600000 ms for `smoke`.

## 1. Find the instance

`health` checks every candidate in parallel:

- If you pass `--url` or set `TURTLE_API_URL`, it checks only those.
- Otherwise it checks 192.168.1.205 and 192.168.1.250 on port 8202 (docker-compose), 9002
  (older docs) and 8000 (plain uvicorn), then the same ports on localhost.

A candidate counts as Turtle only if it returns Turtle's own JSON: `status: "healthy"` plus `time`
and `uptime`. Port 8202 on both hosts currently runs another service that answers a plain-text
"OK". The script reports that one as "different service, not Turtle".

**Sandbox.** Bash's sandbox blocks direct LAN and loopback connections. The script then falls back
to the sandbox proxy, and the proxy only lets through hosts listed in that Bash call's
`allowed_domains`. So list the hosts on every call:

- For discovery, use `["192.168.1.205", "192.168.1.250", "localhost"]`.
- After that, list only the host of the `--url` you're using.

If you see `INCONCLUSIVE` or "blocked by the sandbox proxy", Turtle isn't necessarily down. Re-run
with that host added.

Once you get `UP: <url>`, pass `--url <url>` on every later call so the script doesn't search again.

## 2. If it's down: report and stop

The user decides when Turtle gets started. Don't start, restart or redeploy anything (no
`docker compose`, `uvicorn` or `turtle-app-server`). Don't work around it by importing the workflow
in-process either. Tell them:

- which candidates were probed;
- why each one failed;
- the start command the script prints.

Then stop. If the user explicitly asks you to start it, you can run `uv run turtle-app-server`
locally in the background. The home server's Docker is out of your reach, so they have to start
that one themselves.

## 3. Chat

`chat` prints the `thread_id`, the elapsed time and Turtle's reply. Present the reply as Turtle's
answer: quote it or paraphrase it closely. If it looks wrong, say so separately, but don't quietly
correct it. The user is often checking how the app behaves, not looking up the movie.

**Make every message self-contained.** Today the supervisor (`application/agents/supervisor.py`)
and every agent (`application/agents/tool_agent.py`) read only `state["messages"][-1]`. The
thread's memory is saved but never read. So a follow-up like "who directed it?" reaches the agent
with no idea what "it" is.

- When you write a message, include the title and anything else it needs from earlier turns, for
  example "Who directed Terminator 2: Judgment Day?".
- Still pass `--thread <id>` on follow-ups. That keeps the conversation together on the server and
  starts paying off if memory gets wired up later.
- If the user gives exact wording to send (for example, they're testing memory), send it word for
  word and explain the reply with this limitation in mind.

Start a new thread (leave out `--thread`) for unrelated questions and for each test probe. Threads
live in RAM (MemorySaver) and disappear when the server restarts. An unknown `thread_id` quietly
starts a new conversation.

`/chat` is synchronous: the supervisor, then an agent and its tools, for up to 10 hops. That
usually takes 5 to 60 seconds. Send one message at a time. The server is a home box, and parallel
calls only queue up.

## 4. Side effects: only when the user asks

Two agents change real things:

- `movies_download_manager` adds, pauses, resumes and deletes downloads. If a message contains a
  magnet link or a `.torrent` URL, the supervisor sends it straight to this agent and the download
  is added immediately.
- `subtitle_manager_agent` downloads subtitle files onto the share.

Only send a message that triggers these when the user has explicitly asked for that action in
this conversation. For tests, smoke runs and debugging, keep to read-only requests:

- plots and cast;
- listing the library;
- download status;
- subtitle searches, with "just list them, don't download anything" added.

Use the app's own vocabulary ("download manager", "movie files", "downloads"). The agent prompts
are written around those words.

## 5. Debugging a reply

The API doesn't say which agent answered, so work it out from the content.

| The reply looks like | Agent and its source |
|---|---|
| plot, cast, director, recommendations | `movie_details_retriever_agent` (Pinecone vector search) |
| file names from the SMB share | `library_manager_agent` (a direct node, no LLM) |
| downloads with progress or speed, search hits with size or seeders | `movies_download_manager` (MCP qBittorrent tools) |
| subtitle files, languages, ratings | `subtitle_manager_agent` (OpenSubtitles) |

| Symptom | Likely cause and where to look |
|---|---|
| The reply is your own message echoed back (the script notes this) | The supervisor went straight to FINISH or named an unknown agent. Look at `prompts/supervisor.py`. |
| The right topic but the wrong specialist, e.g. a library question answered with a plot | Supervisor routing rules in `prompts/supervisor.py`. |
| A follow-up loses track of the movie ("which movie?") | Expected today: nodes read only the latest message (see section 3). |
| "Library scan failed" | The SMB share can't be reached or the credentials are wrong. Check `infrastructure/smb/library_manager.py` and the `SAMBA_*` env vars. |
| Download questions get "can't access" or no tool use | The MCP server was down when the API started, so the download agent was built with no tools. `load_qbittorrent_tools` returns `[]` in that case. After fixing MCP, the API needs a restart. |
| HTTP 500 after a long wait | The workflow raised an exception. Often it's the recursion limit (the supervisor bouncing between agents) or an upstream API error. Check the host logs. |
| A 503 that never clears | Startup (`initialize_workflow`) is still running or stuck. Check the host logs. |
| A movie "isn't in the database" | The Pinecone index may hold only a subset. The upload script loads 300 docs by default. |

You can't reach the server logs. The user has to run `docker logs --tail 200 turtle-api-server`
on the host. If `LANGCHAIN_TRACING_V2` is on, LangSmith (project `LANGCHAIN_PROJECT`) shows the
real routing decision.

Before you call something a bug, send the same message in 2–3 new threads. An LLM makes the
routing decision, so one odd reply can be noise.

Where things live in the code:

- routing rules: `src/application/agents/prompts/supervisor.py`
- agent prompts: `src/application/agents/prompts/agents.py`
- wiring: `src/application/agents/nodes.py` and `src/application/workflows/graph.py`
- API: `src/interface/api/routes.py`

## 6. Smoke test after a change

`smoke` sends five read-only prompts, one after another:

1. movie info
2. a follow-up in the same thread ("Who directed it?")
3. library listing
4. download status
5. subtitle search

It grades each reply as PASS, WARN, FAIL or INFO with mechanical checks: HTTP status, an empty or
echoed reply, error words, and expected keywords. It also prints every reply.

The script can't tell which agent answered, so read each reply and judge it yourself using the
tables in section 5. Report a compact table with the check, the expected agent, the result and a
one-line note. Then connect any failures to what the user changed.

`thread_follow_up` comes out INFO, not FAIL, when the reply doesn't know the movie. That's today's
known limitation (section 3). If it ever answers "James Cameron", thread memory has started
working.

**Deployed code isn't local code.** The home server runs whatever image was last built. If the
user just edited code, a smoke run there tests the old version unless they rebuilt first, with
`docker compose --profile mcp --profile api up -d --build` on the host. Tell them this. It's their
call, so don't run it yourself.

For custom prompt sets, pass `--prompts file.json`. The file is a list of
`{name, message, agent?, expect_any?, on_miss?, same_thread_as?}`. Keep them read-only (section 4).

## Exit codes

| Code | Meaning |
|---|---|
| 0 | OK |
| 1 | The smoke test had FAILs. |
| 2 | Not reachable, not Turtle, or blocked by the sandbox. Read the message. |
| 3 | Server error: 500 is a workflow exception, 503 means still warming up after retries. |
| 4 | The request was rejected, e.g. an empty message. |
| 5 | Timeout. The workflow may still be running, so retry with a longer `--timeout`. |
