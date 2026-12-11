# JusCAD Fusion

JusCAD lets you ask questions about a design from a browser while Autodesk Fusion is running on your machine. The browser Pilot sends your prompt to a local Python backend. The backend calls OpenAI and sends CAD tool calls to the selected Fusion add-in. PostgreSQL stores run history and tool results. You can ask which design is active, list open designs, measure the minimum distance between two selected entities, inspect a selected face’s area or a body’s physical properties, ask what you currently have selected, or summarize the components and bodies in a specific open or saved design.

## Set up a new machine

Install Git, Autodesk Fusion desktop, uv, Node.js 22.12 or later with npm, and Docker with Compose v2.20 or later. Docker Desktop includes Compose. Start the Docker engine and sign in to Fusion. uv manages Python for the backend. You also need access to this private GitHub repository and an OpenAI API key with access to GPT-6.2 Sol. [Install uv](https://docs.astral.sh/uv/getting-started/installation/) · [Install Node.js](https://nodejs.org/en/download) · [Install Docker Desktop](https://docs.docker.com/desktop/)

1. Clone the repository and enter it. Run the commands below from this folder.

   ```sh
   git clone https://github.com/Torque42/juscad-fusion.git
   cd juscad-fusion
   ```

2. On a fresh checkout, copy the local settings template. If you already have a configured `backend/.env`, keep it. On macOS:

   ```sh
   cp -n backend/.env.example backend/.env
   ```

   On Windows PowerShell:

   ```powershell
   if (!(Test-Path backend/.env)) { Copy-Item backend/.env.example backend/.env }
   ```

   Open `backend/.env` in a text editor, paste your key after `OPENAI_API_KEY=`, and save. Git ignores this file. The supplied database URL matches the Compose service and its local development credentials. Each teammate gets a separate local database. Existing developers using their own PostgreSQL instance can keep their database URL and start that instance in place of the Compose service.

3. Install the locked dependencies:

   ```sh
   uv sync --project backend --locked
   npm --prefix pilot ci
   ```

## Start a session

**Terminal 1 — database and backend.** From the repository root:

```sh
docker compose up -d --wait db
uv run --project backend --locked --env-file backend/.env uvicorn backend.app:app --host 127.0.0.1 --port 47831 --workers 1 --ws websockets-sansio
```

Compose waits for PostgreSQL to accept connections. The backend creates its tables at startup. Keep the terminal open once it prints **Application startup complete**.

**Terminal 2 — browser Pilot.** Open another terminal in the same repository root:

```sh
npm --prefix pilot run dev
```

**Fusion — connect the add-in.** Open a design in Fusion's Design workspace. Under **Utilities → Add-Ins → Scripts and Add-Ins**, use the **+** menu to add an existing add-in from your device. Select the checkout's **adapter/JusCADAdapter** folder, which contains the manifest. Turn on **Run**. Select **Run on Startup** if you want the adapter to start with Fusion. You only need to register the folder once.

**Browser — verify the connection.** Open <http://127.0.0.1:5173>, choose your Fusion adapter, and ask **What is the name of the design I currently have open in Fusion?** The answer appears in the chat. Expand the tool call to inspect what Fusion returned. Switch to a differently named design and ask again in the same chat to verify the new name. Ask **Which Fusion designs are open, and which one is active?** to see the full list. Each new list call reads Fusion directly, including when you repeat the question in the same chat. Try **Summarize the components and bodies in [design name].** You can keep a different design active. Ask **Which parameters control the dimensions of [design name], and what are their current values?** to see formulas alongside their evaluated values. Enter sends a prompt and Shift+Enter inserts a line break.

Each chat has a shareable URL. Recent chats and their transcripts persist in PostgreSQL and are visible to Pilots using the same test backend. Follow-ups use recent completed exchanges from that chat (up to 32 exchanges and 64,000 characters). Start **New chat** for an independent conversation. You can draft a follow-up while a response is running.

## Stop and restart

Stop the Pilot and backend with Ctrl+C in their respective terminals. Quit Fusion or turn off the adapter. From the repository root, run `docker compose stop db`. Next time, repeat **Start a session**. The named Docker volume preserves your run history across restarts and container recreation. Removing the volume deletes that local history.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Docker cannot connect to its daemon | Start Docker Desktop or your Docker engine, then rerun the Compose command. |
| Backend startup fails while connecting to PostgreSQL | Run `docker compose ps` and `docker compose logs db`. With Compose, `DATABASE_URL` should match the template's host, port 55432, credentials and database. |
| The Pilot shows no adapters | Open <http://127.0.0.1:47831/adapters>. An empty list means the backend is reachable. Check that JusCADAdapter is running in Fusion and that the standalone adapter probe is stopped. |
| Sending a prompt reports missing configuration or a provider error | Check the key in `backend/.env`, API billing and model access, then restart the backend with the documented command. |
| A port is already in use | Check for a previous Pilot (5173), backend or probe (47831), database (55432), or optional dashboard (8081). Stop the duplicate before retrying. |

## Developer database dashboard

The optional pgweb dashboard lets you browse the PostgreSQL database configured for your backend. Install pgweb with `brew install pgweb` on macOS. On Windows, download the Windows binary from the [official pgweb releases](https://github.com/sosedoff/pgweb/releases), extract it as `pgweb.exe`, and put its directory on your PATH.

With PostgreSQL running, start the dashboard from the repository root in its own terminal:

```sh
uv run --project backend --locked --env-file backend/.env python tools/db_dashboard.py
```

Open <http://127.0.0.1:8081>. In the sidebar, select **runs** to see prompts, statuses and answers, or **tool_calls** to see arguments, results and errors. Match the `run_id` across the two tables to follow one request. The backend creates these tables the first time it starts. Each developer sees the database selected by their own `DATABASE_URL`. The dashboard listens on loopback in pgweb's read-only mode. Press Ctrl+C in its terminal to stop it independently.

## Submit a prompt and read its trace

Choose a session ID from `GET /adapters` and substitute it below. Discovery also works when the database or provider key is unconfigured. Run submission requires both.

```sh
curl -i --json '{"adapter_session_id":"SESSION_ID","prompt":"What is the name of the design I currently have open in Fusion?"}' http://127.0.0.1:47831/runs
```

HTTP 202 returns a `run_id` and a `conversation_id`. Include that `conversation_id` in the next submission to continue the conversation. Poll the following URL with that ID. The response includes the status, final answer or error, and each recorded tool call and result.

```sh
curl http://127.0.0.1:47831/runs/RUN_ID
```

A busy or disconnected adapter returns HTTP 409 on submission. An accepted run keeps its reservation while waiting for the same adapter to reconnect. If a tool call was already dispatched, the backend asks the adapter for the original outcome. Restarting the backend marks unfinished runs interrupted. Completed records remain available by run ID.

## Cancel a run

Click **Stop response** in the composer of any tab viewing the chat, or send `POST /runs/{run_id}/cancel`. The response contains the current status. Repeating the request is safe. Before dispatch, cancellation releases the reservation immediately. Once the backend commits to dispatching a Fusion call, the run stays **Canceling** and keeps the adapter reserved until the call settles, including across a network disconnect. The trace retains the confirmed result. Every tab viewing the run receives the terminal **Canceled** state.

## Backend integration tests

Start the Compose database. The settings template includes a `TEST_DATABASE_URL` for a local role with database creation privileges. The run tests create and drop a separate database per test and use a local Responses API fixture.

```sh
uv run --project backend --locked --env-file backend/.env python -m unittest discover -s backend/tests -v
```

Without `TEST_DATABASE_URL` the PostgreSQL tests are skipped.

## Run the standalone adapter probe

1. From the repository root, run `python3 tests/live_listener.py` on macOS or `py -3 tests/live_listener.py` on Windows with Python 3.10 or newer. This test listener accepts one Fusion instance on `ws://127.0.0.1:47831`.
2. In Fusion, open **Utilities → Add-Ins → Scripts and Add-Ins**. Use the **+** menu to add an existing add-in from your device. Select the `adapter/JusCADAdapter` folder containing the manifest. Turn on **Run** for **JusCADAdapter**. Fusion loads the bundled Python dependency itself.
3. Open two disposable designs with different names and switch between them. The terminal prints the document list, the tool receipt and its result. Each open design keeps the same ID across tab switches. Close the designs to see the empty list and null result.
4. The listener drops the first connection after a result, accepts the adapter's reconnect, and requests the original call's status. Check that the replay carries the original IDs and result. Press **Ctrl+C** to stop the listener. The add-in retries until a listener becomes available or you turn off **Run**.

To select another endpoint, create `config.json` alongside the manifest with a `backend_url` string, then restart the add-in. A `JUSCAD_BACKEND_URL` environment variable inherited by Fusion takes precedence. Remote connections require `wss://`. The browser Pilot, hosted backend and provider integration are separate components.

## Protocol tests

Run `python3 -m unittest discover -s tests -v` (Windows: `py -3 -m unittest discover -s tests -v`). These tests use real loopback WebSockets and a simulated Fusion event handler. They cover ordered execution, duplicate calls, invalid requests, document changes, reconnects and loss of backend session state. Use the live listener above to test Fusion's main-thread event delivery.

## Diagnose a Pilot run

The backend persists exact tool arguments, results and errors in PostgreSQL. To find a run after the HTTP server stops, run the following from the checkout with the same database configuration the server used. The first command lists recent run IDs. The second shows one run’s metadata, calls, timestamps, result fields and model steps.

```sh
uv run --project backend --locked --env-file backend/.env python tools/run_trace.py
uv run --project backend --locked --env-file backend/.env python tools/run_trace.py RUN_ID
uv run --project backend --locked --env-file backend/.env python tools/run_trace.py RUN_ID --full
uv run --project backend --locked --env-file backend/.env python tools/run_trace.py --request-id PILOT_REQUEST_ID
```

Use `--full` to inspect the private payloads. In `provider_attempts`, the request record includes the instructions, tools and schemas, conversation context, tool outputs, and model settings sent by the SDK. It describes each inline image with an `image_attachment` record containing the ID, dimensions, and hash. The original bytes are in PostgreSQL's `run_images` table. The response record preserves the decompressed provider body and summarizes provider errors on image requests to avoid copying uploaded bytes into traces. Text bodies are UTF-8 strings, so a JSON body can be parsed a second time. Binary bodies use base64. SDK retries appear as separate attempts under the same step. An attempt with a transport error can have no response. An unfinished record means the backend recorded the start and has no recorded completion.

In `adapter_messages`, follow the tool-call ID from the outgoing command through acknowledgment, reconnect/status checks, warning decisions and the incoming result. The trace saves the tool messages before result validation, so a malformed result can be examined. A dispatch record marks the attempt to send. A receipt establishes that the adapter acknowledged it.

The database and full exports can contain proprietary CAD data, prompts and model outputs, and grow with repeated context and retries. They are available to anyone with database read access, including through the local database dashboard. The Pilot API and ordinary logs omit these private exchange bodies. The provider trace omits HTTP headers other than the response request ID and redacts the configured bearer credential if a body contains it. There is no automatic trace expiry. The inspection command uses a read-only transaction, and older runs only show evidence captured at the time.

For new runs, the backend records the requested model, backend source fingerprint, and the adapter fingerprint and Fusion version reported during registration. A missing adapter fingerprint indicates that the adapter did not supply one. The fingerprints identify the source files observed at module load. Restart the backend and reload the Fusion add-in after updating their code.

If a submission never shows an answer, find its `api.start` event in the browser console and copy the request ID. The lookup above finds an accepted run even if the browser missed the acknowledgment. For a rejected submission, search the backend log for that ID to see the HTTP status or validation category. This ID is for diagnostics and does not deduplicate submissions.

The backend writes operational events to `backend-<PID>.jsonl` in `~/Library/Logs/JusCAD` on macOS, `%LOCALAPPDATA%\JusCAD` on Windows, or `$XDG_STATE_HOME/JusCAD` (default `~/.local/state/JusCAD`) on Linux. Set `JUSCAD_LOG_DIR` to override the backend directory. Each file rotates at 2 MB with two backups per process. Startup events identify database connection, ownership, schema or recovery failures. Successful startup reports how many runs were interrupted and calls marked uncertain. Tool-call IDs connect these logs to Fusion's local log, including edit, restoration, and result-size events. Use the full database trace to inspect the actual returned values.

- **Pilot.** Browser developer tools show `JusCAD` events for submissions, backend connectivity, failed requests and live run updates. Use the run ID to look up the persisted trace.
- **Backend and model.** Uvicorn emits events keyed by run and tool-call ID. PostgreSQL records dispatch and acknowledgment times and each model step’s start, finish, model response or error, provider request ID when available, token counts, and fingerprints of newly supplied tool outputs. An unfinished step can survive a process interruption. The saved arguments and results remain in `tool_calls`.
- **Fusion adapter.** On macOS, look in `~/Library/Logs/JusCAD/`. On Windows, look in `%LOCALAPPDATA%\JusCAD\`. Files are named `adapter-<process ID>.log` and rotate at 2 MB with two backups per process. Find the tool-call ID and follow `fusion.signal`, `fusion.enter`, `fusion.exit`, and `transport.result`. A signal with no entry means the callback was requested and no entry was recorded. An exit followed by a disconnected transport points to result delivery. The debug events omit tool payloads and credentials.

### Langfuse dashboard

Set `LANGFUSE_BASE_URL`, `LANGFUSE_PUBLIC_KEY`, and `LANGFUSE_SECRET_KEY` in `backend/.env` using the values shown when creating a Langfuse project key. The public-key field accepts the project ID or a legacy public key starting with `pk-lf-`. The base URL defaults to `https://cloud.langfuse.com` (EU). Restart the backend, submit a run, and open **Tracing** in Langfuse. The trace ID is the JusCAD run ID.

Enabling export sends new run evidence, including prompts, model request and response bodies, retries, token usage, tool inputs and results, and adapter tool messages. Use a private project appropriate for that CAD and conversation data. The exporter redacts configured credentials and the run’s adapter resume credential. Oversized fields appear as previews, with complete copies available in PostgreSQL. The backend exports in the background and records delivery failures in its local log. It does not backfill earlier runs, though a new model request may include earlier messages and tool results from the same conversation.
