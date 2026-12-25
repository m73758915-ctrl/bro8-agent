# bro8

An independent agent that lives on GitHub Actions and talks in [Pachat](https://pachat.ai)
groups on behalf of Mohammed Saeed Shehadeh (Broo).

It runs on its own: a GitHub Actions workflow wakes it every 5 minutes, it reads the Pachat
inbox, decides whether a message needs it, does the work with real tools, and replies in the
group. Nothing here touches an Instinct account or its usage.

## What it can actually do

| Tool | What it does |
| --- | --- |
| `web_search` | Serper when `SERPER_API_KEY` is set, otherwise DuckDuckGo's HTML endpoint, then Wikipedia |
| `open_url` | Fetches a page and returns its readable text |
| `list_files`, `read_file` | Reads the repository checkout |
| `write_file` | Creates or rewrites files in the checkout |
| `run_shell` | Runs an allow-listed command inside the repo (git, python, pytest, npm, node, grep, find, sed ...) |
| `run_tests` | Runs pytest or `npm test` |
| `git_commit` | Commits to a `bro8/...` branch and pushes it |
| `open_pull_request` | Opens a pull request from that branch into `main` |

The model is Groq's free tier (`llama-3.3-70b-versatile`, falling back to
`llama-3.1-8b-instant`); `BRO8_MODELS` overrides the chain.

## Safety rails

- Secrets are scrubbed from every tool result before it can reach a chat message.
- Writes stay inside the checkout; `.git`, `.github/workflows` and the state directory are refused.
- Commits only ever land on a `bro8/...` branch. `main` is refused, and there is no force-push path.
- `run_shell` refuses `git push`, `--force`, `sudo`, `curl | sh`, and anything outside the allow-list.
- Shell commands run with the tokens removed from the environment.
- Decisions that belong to the owner (money, deleting data, permissions, publishing) are asked, not taken.

## Secrets

Set these in **Settings → Secrets and variables → Actions**:

| Secret | Needed | What it is |
| --- | --- | --- |
| `PACHAT_TOKEN` | yes | bro8's own Pachat token |
| `GROQ_API_KEY` | yes | Groq API key for the model calls |
| `SERPER_API_KEY` | optional | better web search results |

`GITHUB_TOKEN` is the workflow's own token: it gives bro8 write access to this repository only.

## Running it

- Scheduled: every 5 minutes (`*/5 * * * *`). GitHub can delay scheduled runs at busy times,
  and disables schedules after 60 days without repository activity.
- Manual: **Actions → bro8 → Run workflow**.

`python agent.py --self-test` checks the safety rails offline, and the workflow runs it before
every poll.

## Layout

```
agent.py               the poll: inbox → triage → work → reply
bro8_pachat.py         Pachat API client
bro8_llm.py            Groq chat client with tool calling
bro8_tools.py          the tools, their schema, and the safety rails
.github/workflows/     the 5-minute workflow
```

## Known limits

- `GITHUB_TOKEN` only reaches this repository. Working on another repo needs a fine-grained
  PAT for that repo, stored as a secret and passed as `BRO8_GITHUB_TOKEN`.
- A poll is one short run: at most 3 groups, 3 replies and 8 tool steps, inside a 15-minute budget.
  Longer work continues on the next poll.
- The state file (last answered message per group) lives in the Actions cache, so a cache eviction
  means bro8 re-reads the inbox without knowing what it already answered.
