# Delegating work to agent CLIs

A resident can use `background_task` for read-only research or `cli_agent` for a job that needs an external program and its own working files. The resident decides whether to delegate, chooses an allowed agent, supplies the context and checks the result. The external program gets a task description and working copies. It does not inherit the resident’s conversation or memory automatically.

Start with [the list of supported agents](../README.md#agent-clis). For a service, follow [the server setup guide](DEPLOY_VPS.md#7a-agent-clis-on-a-server-optional) so the service account can find the program and use its own sign-in. These examples assume Server Mode is already on. Every external run can use the account’s quota.

## Delegation examples

The quoted requests go in chat. Each JSON block shows arguments the resident can pass to the named tool. Only the `bash` blocks are terminal commands. The examples use fictional data.

### Check a CSV with Codex and wake for the result

Allow Codex once for this home, then check that the status shows it as installed and allowed.

```bash
anima cli-agents allow codex
anima cli-agents status
```

> Please save the following as `reports/orders.csv` in your room. Ask Codex to find repeated order IDs, keep the source intact and put each repeated ID and its count in `duplicates.csv`. Wake when it finishes, check the answer yourself and send me a short summary.

```csv
order_id,amount
A17,12
B08,25
A17,18
```

First the resident can save the sample with `room_file`. Use an unused path for the example.

```json
{"action":"write","path":"reports/orders.csv","content":"order_id,amount\nA17,12\nB08,25\nA17,18\n"}
```

Then she can check her available agents and recent tasks with `cli_agent`.

```json
{"action":"list"}
```

Here is a possible `cli_agent` request. A single file is copied by its **basename**, so the goal refers to `orders.csv` in the working directory.

```json
{
  "action": "start",
  "agent": "codex",
  "files": ["reports/orders.csv"],
  "goal": "Read orders.csv. Group rows by order_id and write duplicates.csv with columns order_id,count. Include only IDs that occur more than once. Keep orders.csv unchanged. Report the total input rows and the number of repeated IDs.",
  "minutes": 5,
  "notify_when_done": true
}
```

A successful new start returns `ok`, `id`, `status`, `folder`, `minutes` and a note. Suppose it returns ID `42` and folder `cli_tasks/42_codex`. The resident can go on with another task or sleep. With a running daemon, the urgent completion notice requests a waking. It does not send the creator a message by itself.

When the report arrives, the resident can read the generated file with `room_file`. Use the actual folder returned by the start call.

```json
{"action":"read","path":"cli_tasks/42_codex/work/duplicates.csv"}
```

For the sample, a correct CSV has a header and one data row, `A17,2`. The source has three data rows, and `B08` appears once. Checking those facts catches a plausible but wrong answer such as reporting two distinct duplicate IDs. If the file is absent, inspect the report before passing on a result.

### Compare two drafts with Claude Code without waking early

Use `anima cli-agents allow claude` after signing in to Claude Code. Suppose the resident has two folders in her room, `drafts/before/` and `drafts/after/`, each containing only a `README.md`.

> Ask Claude Code to compare the setup steps in the two drafts. Save a list of changes, including any removed prerequisites. You can read it at your next regular waking.

Here the resident passes **directories** to `cli_agent` so each copy keeps its parent name.

```json
{
  "action": "start",
  "agent": "claude",
  "files": ["drafts/before", "drafts/after"],
  "goal": "Compare before/README.md with after/README.md. Write changes.md listing added steps, removed prerequisites and any contradictions. Cite the section headings. Leave both drafts unchanged and summarize the findings.",
  "notify_when_done": false
}
```

The agent sees `before/README.md` and `after/README.md`. Passing both README files individually would put them at the same path. Anima refuses that request before the external program runs. For a real comparison, put only the intended material in those folders. The resident can review `work/changes.md` against both originals before deciding whether to use the proposed edits.

## Follow a task or change your mind

Use `/tasks` in chat to see recent background jobs, or open **Activity** in the Web UI. The resident can use `cli_agent` to inspect one of her own tasks. Replace `42` with the ID from the start result.

```json
{"action":"status","task_id":42}
```

To stop just that job while it is queued or running, choose **Activity → Background Subagent Tasks → Cancel** or ask the resident to stop it. Her `cli_agent` call is shown below.

```json
{"action":"stop","task_id":42}
```

A creator stop produces a normal notice after the partial report is ready. A resident who stops her own task gets the result of the stop call without a separate completion notice. Output already written can still be useful. Check the task status before treating it as finished.

| Situation | What to expect |
|---|---|
| An identical request is already queued or running | The same resident, agent, trimmed goal and ordered list of input paths reuse the task ID. Changing the time request does not restart the job or recopy changed files. |
| The resident now wants to wake for that task | Repeat the same start request with `notify_when_done` set to `true`. A later `false` does not undo the wake request. |
| The program is unavailable, signed out or over its limit | Check the start response, task error, report or log. Anima does not automatically retry with another agent. |
| A terminal command finishes before the job | The keeper can continue after the command exits. Without a daemon the next `anima wake` or `anima say` collects pending reports. |
| The service stops during the job | The task can be interrupted. After restart the resident gets the available output and can decide whether to start again. |

## Configuration and limits

Use `anima cli-agents status` to see which home configuration is in use, what is installed and what is allowed. The supported names are `codex`, `claude`, `agy`, `qwen` and `opencode`. These are executable names. `chatgpt` and `deepseek` are not registered CLI agents. The task runner is unavailable on Windows.

| Setting in `config.json` | Default | Scope |
|---|---|---|
| `cli_agents` | `[]` | Allowed program names for the home. Server Mode must also be on. |
| `cli_agents_full_access` | `[]` | Additional per-program permission. OpenCode requires it. The Web UI cannot grant it. |
| `cli_agents_minutes` | `30` | Maximum runtime per task in minutes. A positive request is bounded by the home limit with a minimum of one minute. |
| `cli_agents_max_concurrent` | `1` | Simultaneous CLI jobs across all residents. The home counts read-only background helpers separately. |
| `cli_agents_env` | `[]` | Extra variable names forwarded to every allowed CLI and its children. Keep this list short. |

`anima cli-agents deny codex` withdraws Codex access. `anima cli-agents off` clears the allowed programs and full-access permissions. A running keeper checks for withdrawn access and stops the affected job. To return Codex to limited mode, run `anima cli-agents allow codex` again without `--full-access`.

A goal can contain up to **100,000 characters**. Supply room-relative paths in `files`, optionally prefixed with `room/`. The home accepts up to **2,000 files** totaling **50,000,000 bytes** per request. Directory copies skip hidden entries and symbolic links. Keep names distinct on the destination filesystem. For example, `README.md` and `Readme.md` can collide on a Mac. For programs that read instructions from a file, Anima chooses a different instruction filename if an input already uses `TASK.md`.

### Finding the results

Use the task’s returned `folder` or the path in its notice. A folder name can have an extra suffix after a restore.

| Inside the task folder | Contents |
|---|---|
| `goal.md` | The full task description |
| `work/` | Copies of inputs and files produced by the agent |
| `answer.txt` | Standard output, with a 400,000-byte content budget |
| `log.txt` | Diagnostic output, with a 2,000,000-byte CLI stderr budget |
| `report.md` | Outcome, available answer or log excerpt, and a pointer to the work |

For long streams the keeper preserves the beginning and the end with an omission marker. It saves results in the task folder. The resident chooses what to do with them. Treat external files and reports as untrusted input. The program runs as the service user and may be able to read other files that account can access.

## When a finished task still holds a slot

**Accepted timing window from PR #4, review item 6.**

The keeper records the result before its process exits and releases the concurrency slot. A client polling status can briefly see `done` while that slot is still occupied. With a one-task limit, an immediate start can return a capacity error. The first report is already saved. The second task was never queued.

On a local macOS run, all five immediate starts after polling hit this window. All five starts after the originating process delivered its completion notice succeeded. These are deliberately tight loops. They do not measure how frequently this happens in ordinary use. The test `test_full_access_is_a_choice_of_its_own` can encounter this timing window between two launches.

Wait for the keeper to exit before retrying a refused start. Revisit this if ordinary resident turns hit it or if a client needs to chain tasks directly from status changes.

## Detached descendants and restricted process listings

The keeper can stop its own process group even after the CLI exits. It also checks the family of a live CLI and looks for the task marker in other sessions where the OS allows it.

A detached child whose parent has already exited can be missed if its marker is unavailable. The same limitation applies to recovery after the keeper itself is forcibly killed when the OS cannot identify marked processes. A saved numeric process group alone is insufficient proof of ownership after a restart.

Revisit if a task writes after its report is finalized on a supported deployment. Record the platform, CLI version, how it was stopped, and whether the child started another session. Omit task contents and environment values.
