# StudyRoute

[简体中文](README.md) · **English**

StudyRoute is a personal study agent that runs on your computer. Give it a set of lecture notes and a record of past mistakes, and it can build a revision guide with page references, save it as Markdown, and turn the topics you missed into practice questions.

[Quick start](#quick-start) · [Agent workflow](#how-the-agent-works) · [Examples](#examples) · [Evaluation](#agent-evaluation) · [Development](#development)

## A note you can verify

In this example, the agent compares a database textbook with the FastAPI documentation. You can open or download the saved note, `连接管理.md` (Connection Management), and follow the citation back to page 42 of the textbook.

![A completed task with links to the saved note, a quoted passage, and page 42 of database.pdf.](preview/notes.png)

<details>
<summary>Review changes before overwriting a note</summary>

![The confirmation panel shows the current version, a diff, and a suggested filename for a separate copy.](preview/save.png)

</details>

## What you can do

- **Compare sources.** Search across course materials and workspace notes. If a passage lacks context, the agent can open the original page. Citations link back to the source.
- **Check claims against the web.** With search configured and access granted, the agent can compare a handout with a public reference. The interface distinguishes search snippets from pages the agent has read.
- **Write and revise notes.** Create or extend Markdown files with citations. Review the diff before overwriting a file, save a separate copy, or cancel.
- **Steer a task in progress.** Inspect the plan and the actions taken, pause the task, add a requirement, or change the goal. The agent can wait for clarification or approval before continuing.
- **Practice from a conversation.** Start a guided exercise from a reply, revise your answer after a hint, and review earlier attempts and feedback.

## How the agent works

The model proposes the next action. The backend checks tool arguments and permissions, then records what happened. For a request to compare two handouts and save a note, StudyRoute checks which documents the agent consulted, where the citations point, and whether the file write succeeded.

```mermaid
flowchart TD
    goal[Study goal] --> agent[Plan the next step]
    agent -->|Tool request| tools[Check arguments and permissions]
    tools --> sources[Search or read source pages]
    tools --> files[Read or write files and record results]
    tools --> choice[Wait for clarification or approval]
    choice -->|User responds| agent
    sources --> check[Check results against the request]
    files --> check
    agent -->|Draft answer| check
    check -->|More work needed| agent
    check -->|Evidence missing| verify[Recheck existing results]
    verify --> check
    check -->|Done or blocked| reply[Report results and unfinished work]
    reply --> publish[Recheck citation access and display the answer and files]

    style check fill:#dbeafe,stroke:#6088cd,color:#182e54
    style sources fill:#e0e7ff,stroke:#858fc7,color:#252d54
    style files fill:#e0e7ff,stroke:#858fc7,color:#252d54
    style choice fill:#e0e7ff,stroke:#858fc7,color:#252d54
```

| Component | Design | Code |
| --- | --- | --- |
| Agent loop | Adjust the plan after tool calls and reserve part of the call budget for the answer and final checks. | [Loop](src/study_route/agent/loop.py) · [Budget](src/study_route/runtime/tool_budget.py) |
| Retrieval (RAG) | Search with SQLite FTS5 and rank passages within the document versions authorized for this turn. Check the version and permissions again when opening a citation. | [Library search](src/study_route/materials/library.py) · [Citation access](src/study_route/source_library/scope.py) |
| Task execution | Run tasks independently of the HTTP request. Save progress and check prior write receipts when resuming a task. | [Execution service](src/study_route/runtime/service.py) · [File writes](src/study_route/workspace_files/writes.py) |
| Completion | Check the latest user requirements against tool results and saved files before reporting success. | [Completion checks](src/study_route/agent/completion.py) |

The [architecture guide](docs/architecture.md#从请求到交付) traces one request from the browser to the saved file. The interface and detailed guides are in Chinese. The instructions below include the labels you will see on screen.

## Quick start

You can import and preview a sample handout without a model key. Chat and tutoring require a configured model service and may incur charges.

### Requirements

Use Bash on Linux or Ubuntu under WSL on Windows.

- Python 3.12 or later with `venv` and SQLite built with FTS5
- Node.js 22.13 or later, npm, and Git
- Internet access for the initial installation
- GNU Make for the development checks

If you already have a StudyRoute installation, [back up your data before upgrading](docs/operations.md#升级已有安装).

### Install and run

Clone the repository. If you downloaded a source ZIP, extract it and open the directory containing `pyproject.toml` instead.

```bash
git clone https://github.com/lifan99/study-route.git
cd study-route
```

Install the backend, local retrieval package, and development dependencies. Build the frontend and start the server.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -c requirements-dev.lock -e '.[dev]' \
  -e ./packages/rag-tool
(cd web && npm ci && npm run build)
study-route --port 8787
```

Open [your local workspace](http://127.0.0.1:8787/). The personal server listens on the loopback interface and provides no isolation between users. For a public demonstration, use the [read-only sample deployment](packaging/demo/README.md) with a separate, temporary dataset.

### Import a handout

1. Open **资料库** (Libraries). Enter a course name in the new library field and select **创建资料库** (Create library).
2. Select **上传文件** (Upload) and choose the [sample handout on speed and direction](examples/materials/速度与方向.pdf).
3. Wait for **2 页 · 可检索** (2 pages, searchable). Select the filename to preview the PDF. The list also shows the document version.

Press `Ctrl+C` to stop the server. When you return, activate the virtual environment with `source .venv/bin/activate` and use the same data directory.

## Configure chat

StudyRoute stores materials and study history locally. When you enable an external provider, it may receive your questions and relevant excerpts from the materials you authorize. API keys stay on the server side.

### Enable chat for one workspace

This example uses DeepSeek Flash. While the local server is running, copy the workspace ID from the URL between `#/projects/` and the next slash. For the default workspace, you can also read `project_id` from the following response.

```bash
curl -fsS http://127.0.0.1:8787/api/workspace-default
```

Stop the server. In the same activated environment, enter the project ID and API key at the prompts. Bash hides the key as you type.

```bash
read -r -p 'Project ID ' PROJECT_ID
export STUDYROUTE_CHAT_MODEL_BASE_URL=https://api.deepseek.com/v1
export STUDYROUTE_CHAT_MODEL=deepseek-flash
read -r -s -p 'Chat API key ' STUDYROUTE_CHAT_MODEL_API_KEY
echo
export STUDYROUTE_CHAT_MODEL_API_KEY
study-route --port 8787 --chat-v2-project "$PROJECT_ID"
```

Refresh the page. Under **设置 → 连接与授权** (Settings → Connections and permissions), check the provider URL and model. If you agree to send private content to that recipient, select **确认接收方并允许发送**. You can now select a library in chat.

When you finish, stop the server and run `unset STUDYROUTE_CHAT_MODEL_API_KEY` in that terminal. See the [configuration guide](docs/configuration.md) or run `study-route --help` for other options.

### Environment variables

Set variables in the shell that starts the server. Restart the server after changing them.

| Variable | Default | Purpose |
| --- | --- | --- |
| `STUDYROUTE_DATA_DIR` | `$XDG_DATA_HOME/study-route` if set, otherwise `~/.local/share/study-route` | Database, materials, and workspace files |
| `STUDYROUTE_CHAT_MODEL_BASE_URL` | `https://api.deepseek.com/v1` | Chat endpoint |
| `STUDYROUTE_CHAT_MODEL` | `deepseek-flash` | Chat model |
| `STUDYROUTE_CHAT_MODEL_API_KEY` | Unset | Chat API key, required for DeepSeek |
| `STUDYROUTE_MODEL_BASE_URL` | Unset | General model endpoint for tutoring |
| `STUDYROUTE_MODEL` | Unset | General model name |
| `STUDYROUTE_MODEL_API_KEY` | Unset | General model key, if required by the provider |
| `STUDYROUTE_MODEL_PROXY` | Unset | Optional local HTTP proxy for remote HTTPS model requests |
| `STUDYROUTE_DEEPSEEK_SEARCH_API_KEY` | Unset | DeepSeek web search, billed per search |
| `STUDYROUTE_SEARXNG_URL` | Unset | Self-hosted SearXNG search endpoint |

If all three chat variables are empty and `STUDYROUTE_MODEL_BASE_URL` is set, chat uses the general model configuration. Setting any chat variable selects the dedicated chat configuration. Missing values then use the defaults above, so the general model key stays separate.

Choose one search provider and grant web access before using it. You can also [control access to libraries, workspace files, and memory for each turn](docs/configuration.md#控制一轮对话能用什么). Personal preferences can carry across workspaces, while workspace instructions stay local to that workspace.

## Examples

### Turn mistakes into a study guide

Upload the course handouts and a record of missed questions to one library. Include the original questions, your answers, and the feedback you received.

1. In chat, click **资料库** (Libraries) to open **会话资料库** (Session libraries). Under **选库方式** (Library selection), choose **指定资料库** (Specific libraries), select the course library, and click **保存会话选库** (Save selection).
2. Open **工作区文件** (Workspace files) in the top bar and enable **允许 Agent 使用本区文件** (Allow the agent to use files in this workspace).
3. Send a request such as the following.

> Compare my missed questions with the lecture notes. Identify concepts I keep mixing up. For each pair, pick one question I missed, explain my mistake, and cite the relevant page. Save the result as `review.md`.

Open **任务** (Tasks) to compare **计划** (Plan) with **实际操作** (Actions taken). While the task is running, use **补充要求** (Add instructions) to refine it.

> Add one practice question for each pair of concepts. Put all the answers at the end of the note.

Open the saved note under **已有成果** (Results). Follow a citation to check the source, or select **从这条消息去学习** (Study from this message) to practice the topic.

### Compare a handout with official documentation

[Configure search and authorize web access](docs/configuration.md#可选的联网与看图), then select the course library. For a database course, try this prompt.

> Check the MySQL 8.0 manual for InnoDB's default transaction isolation level. Use the examples in my handout to explain which concurrency problems it prevents. Cite the handout pages and link to the manual.

### Organize your materials

Libraries support PDFs, Word documents, slides, spreadsheets, and text files. Multiple workspaces can share the same library. A session can use its workspace defaults, select specific libraries, or turn library search off.

You can switch sections while keeping drafts and text selections. **引导学习** (Guided learning) contains practice, review queues, and past attempts. **阅读与笔记** (Reading and notes) lets you move between materials and your notebook.

## Agent evaluation

The evaluator compares the tool log, the delivered files, and the final answer with the original request. In case **F04**, the agent must merge three change logs into `新流程.md` (New Procedure) and leave the originals intact. A successful write proves that the file exists. If the procedure omits the required two-person review, the task is still incomplete.

### Preview a run offline

From the project root, run the full standard schedule or select just F04.

```bash
source .venv/bin/activate
python -m evals preflight --suite standard
python -m evals preflight --suite standard --case F04
```

The standard suite schedules **40 distinct tasks and 50 primary attempts**. Five tasks run twice more. Selecting F04 alone schedules one attempt. Preflight checks the schedule and prerequisites, sends no model requests (`sends=0`), and produces no scores.

The default offline preflight also works from a source ZIP. Live evaluation requires a Git checkout to record the revision and working tree, along with a model configuration, permissions, and a budget. Live requests may incur charges.

### Read the results

Suppose three of five tasks succeed independently on the first attempt, one fails, and one awaits review. First-attempt coverage is 4/5 (80%). The independent success rate among those four graded attempts is 3/4 (75%). The evaluator tracks completions after hints separately.

[Evaluation guide](evals/README.md) · [Live runs](evals/live.md) · [Reports and failure analysis](evals/review.md) · [Regression cases](evals/regression.md)

## Development

Keep the backend running on port 8787. In a second terminal, start the frontend development server.

```bash
(cd web && npm run dev)
```

Open the address printed in the terminal. The development server forwards `/api` requests to `http://127.0.0.1:8787`.

With the virtual environment active, choose a check from the project root.

| Command | What it checks |
| --- | --- |
| `python -m pytest -q tests/test_library_http.py` | Library API |
| `(cd web && npm run lint)` | Frontend lint rules |
| `make check` | Python formatting, linting and tests, frontend API types, tests and build |
| `make check-evals` | Offline evaluation code, browser entry points, and reports |

See the [architecture guide](docs/architecture.md) before changing agent or tool behavior. The [testing guide](docs/testing.md) covers browser tests and API type updates.

## Contributing

Include your environment, steps to reproduce, expected behavior, and actual results in bug reports. Use sample handouts or synthetic data. Keep keys, personal materials, and real conversations out of reports.

For pull requests, explain the change, how you tested it, and any cases you could not verify. Update the relevant instructions if you change setup, configuration, or the interface.

## License

StudyRoute uses the [Apache License 2.0](LICENSE). See [NOTICE](NOTICE) for attribution. Third-party components retain their own licenses.
