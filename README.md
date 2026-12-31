# bowline

A coding agent for the terminal. It works without asking all the time, because everything it does can be seen, checked and taken back.

* **Nothing it does to your project is final.** Each command runs on a private layer over your files, and what it wrote is carried over afterwards. So bowline knows exactly which changes are the agent's, including those to files git ignores. `bowline undo` takes them back and leaves your own edits alone.
* **Nothing leaves without you.** Commands run in a sandbox: no network, no home folder, none of the keys in your environment, no changes to git. You are asked about effects that cannot be undone, and never about the text of a command.
* **"Done" is measured.** bowline runs your project's checks itself, before the agent's first change and after its last, and tells you what that shows and what it does not.

It started as a list of what goes wrong in Claude Code, taken from 2,783 of its GitHub issues: [what they say, and what is avoided, reduced or not solved here](docs/ISSUES.md). The [design](docs/DESIGN.md) says why it is built this way, and what was taken from Codex, Pi and DeepSeek Harness. The [comparison](docs/COMPARISON.md) shows the same agent, playing the same moves, in Claude Code and in bowline. Its situations were chosen by us and are mostly ones bowline was built for, and Claude Code's auto mode could not be tested that way.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/system-dark.svg">
  <img src="docs/diagrams/system.svg" alt="The model decides what to do. bowline carries it out: commands run in a sandbox and write to a private layer; bowline looks at that, keeps the old versions, carries the changes over into your project, and runs the checks itself. Every event goes into a log.">
</picture>

**Status:** new. Tested on Linux by about 770 tests, by thousands of random histories, by killing it before every single change it makes to a file, and by reviewers who tried to break it. Claude models have played their part in it through files. It has never talked to the live API, has not been used on real work for weeks, and never ran on a Mac.

## Try it without an account

```bash
git clone https://github.com/ehzawad/bowline && cd bowline
uv tool install --editable '.[anthropic]' # or: pipx install '.[anthropic]'
sudo apt install bubblewrap               # Fedora: dnf install bubblewrap
bowline demo
```

`bowline demo` plants six things that go wrong with agents and shows what happens. `bowline doctor` attacks the sandbox on your machine and says what works. Python 3.11 or later and git are needed; there is nothing else to install. bowline is not on PyPI: `pip install bowline` gets you an unrelated project of the same name.

## Use it

```bash
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
cd your-project
bowline "the date parser fails on leap days, fix it"
```

You get the answer as soon as it is there. The checks run behind the prompt; keep typing if you do not want to wait. What you type while the agent works is passed on to it, and Escape or Ctrl-C stops it. `/help` lists the rest.

| | |
|---|---|
| `bowline -p "..."` | the same with nobody watching: no questions, and the exit status says how it ended |
| `bowline ask "..."` | an answer; nothing can be changed |
| `bowline resume` | go on with the last session here |
| `bowline undo` | take back what the last request changed |
| `bowline diff`, `log`, `show`, `cost`, `output 7` | look at what it did. In a conversation the same words work with a slash: `/diff` |
| `bowline held`, `bowline accept` | changes that wait for your agreement |
| `bowline run -- npm test` | run your own command in the same sandbox, for code you have not read yet |

## Sessions that talk to each other

Two sessions on the same machine can pass each other messages. Give them names and say what you want:

```bash
bowline --name api   # in one terminal
```
```bash
bowline --name web   # in another one, in the same project or in a different one
```

Then type in `web`: *ask api what GET /users returns now, and build the list with that.* The agent there writes to the other one. The message becomes part of the other agent's context before its next step, or wakes it up if it is idle, and the answer comes back the same way. There is no server; without a name, a session goes by the last four characters of its id. In scripts it works too: `bowline -p --name web "ask api ..."` waits for the answer.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/messages-dark.svg">
  <img src="docs/diagrams/messages.svg" alt="The agent in session web sends a message. bowline puts it into the inbox of session api, where it goes into the log. The agent there is told who wrote, reads the text with a call, and answers the same way.">
</picture>

* An agent reads only what was written to it, not the other conversation. You see every message on the screen, and `bowline log` has them in full.
* A message is never taken for your words. It cannot allow anything, and what it asks for goes through the same sandbox, questions and undo as everything else.
* Between two projects you are asked first, and see the whole text. An answer to a message from there needs no question. `--talk ../api` allows it all from the start.
* A session that is closed gets its messages when you go on with it.
* An idle session does not wake up while you are typing, while a result needs your decision, or after you have stopped it with Escape. It says that a message is waiting, and the agent gets it with your next one.
* Messages cost what any other request costs. After 10 of them have woken a session, or after it has sent 30, it waits for a word from you, so two agents cannot keep each other busy all night. `wake = false` in the settings keeps idle sessions asleep.
* To say something yourself to a session in another terminal: `bowline say --session api "..."`.

## What the result means

| | Exit status | |
|---|---:|---|
| TESTED | 0 | the checks pass, and at least one test fails without the change |
| CHECKS PASS | 0 | nothing broke, and no test shows that it does what you asked |
| NOT CHECKED, CHECKED ONLY BY THE AGENT ITSELF | 0 | there is no check, or only one the agent chose |
| ANSWERED, NO FILE OF THE PROJECT WAS CHANGED | 0 | a question, or work outside the project such as a commit or a message to another session |
| CHECKS FAIL | 1 | something fails that does not fail without the agent's change |
| CHECKS FAIL, NOT KNOWN IF BECAUSE OF THIS CHANGE | 3 | the comparison gave no clear answer |
| CHECKS FAIL, ALSO WITHOUT THIS CHANGE | 3 | the same tests failed anyway |
| CHECKS FAIL NOW AND THEN | 3 | failed once, passed when repeated |
| CHECKS PASS ONLY WITH CHANGED TESTS | 3 | with the tests as they were, they fail |
| CHECKS PASS, AND TESTS WERE CHANGED | 3 | how the old tests would do is not known |
| NOT FINISHED, NOTHING WAS CHANGED | 3 | the agent says that something is missing, or it only talked |
| IT NEEDS YOU | 4 | the agent asks something and cannot go on without the answer |
| STOPPED AT A LIMIT, REFUSED, STOPPED BY AN ERROR, INTERRUPTED | 5, 6, 7, 130 | |

"Without the change" is measured, not guessed: bowline runs the same checks on the files you have now, less what the agent did to them.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/measured-dark.svg">
  <img src="docs/diagrams/measured.svg" alt="The checks run on the files you have now. If they fail, they run again without the agent's changes. If they pass, they run without its code, and with the tests as they were. The differences decide between CHECKS FAIL, TESTED, CHECKS PASS and the others.">
</picture>

Status 0 means that the agent finished and nothing bowline measured speaks against the result. For scripts that need more, `--require checked` or `--require tested` turns the weaker results into a 3.

bowline looks for the usual test commands (pytest, npm test, cargo test, go test, make test). Name your own with `--check "make lint test"`, or in a `bowline.toml` in the project:

```toml
checks = ["make lint", "make test"]
protect = ["migrations/*"]          # the agent cannot change these
hide = [".env"]                     # neither commands nor the model get to see these
```

A project file can only make things stricter. Everything else (model, effort, cost limit, hosts that need no question) is in `~/.config/bowline/config.toml` or on the command line; `bowline config` lists every setting and who set it. Instructions for the agent are read from `AGENTS.md`, or from `CLAUDE.md` where there is none.

## When it asks

A command sees your project and little else. You are asked before it gets more:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/sandbox-dark.svg">
  <img src="docs/diagrams/sandbox.svg" alt="What a command can reach. Your project, git's history and the system can be read. Your home folder, environment variables and local services stay outside. The internet is reached by proxy, for some package registries and the hosts you allow.">
</picture>

* reaching a host. PyPI, crates.io, the Go proxy, Maven Central and a few others only hand out packages, and are open. **npm is not**, because anyone can also publish there; expect one question per session, or start with `--host registry.npmjs.org`.
* changing git state, such as a commit. Hooks and git's settings stay protected even then.
* using a folder outside the project, or a service of your machine, such as a database on port 5432
* writing to a session that works on another project
* changing a file that other programs run by themselves: `.envrc`, `.vscode/`, `.husky/`, `.claude/` and so on. The question shows the new content.

You answer `y` for this once, `s` for the session or `p` for always in this project, where that makes sense, and `n` with a reason if you like. With nobody watching, the answer is no. The report lists what was needed, and held changes wait for `bowline accept`. The exit status does not change because of it: if a script needs the agent to commit, start it with `--git`.

## What it costs

You pay for tokens at API prices. Seven tools and the instructions take about 1,800 tokens (Claude Code's: about 9,700); the rest depends on the work. A session stops at $10 unless you say otherwise, and `bowline cost` shows every model call.

A Claude subscription login [cannot be used in other tools](https://code.claude.com/docs/en/legal-and-compliance), so you need a Claude Console account. Some subscriptions include [API credits](https://support.claude.com/en/articles/15036540) that work with it. For heavy daily use, Claude Code on a subscription is likely cheaper.

The default model is Claude Opus 5.6, which requires that Anthropic may keep requests for 30 days. If its safety system declines a request, another Claude model may answer it, and the report says so. `--model` picks another one.

## What it cannot do

* **It does not make the model smarter.** In the largest comparison so far, success hardly differed between harnesses with the same model. What differs is cost, damage and what you know afterwards.
* **A green result is not a correct one.** The checks are yours. If they do not cover the request, bowline says so and cannot say more.
* **Some tasks will stop.** Whatever needs the network, a database or docker has to be allowed first. In a study of such rules, agents finished 65% of tasks instead of 73%.
* **Undo ends at the project.** Dependencies and build output (`node_modules`, `.venv`, `dist`, `target` and so on) are not kept and not inspected, nor is anything a command did over the network, to git with your agreement, or in a folder you opened to it.
* **A host you allow can receive data.** The sandbox cannot see what is sent there.
* **Your own next command is outside the sandbox.** Code the agent wrote runs with all your rights when you build or test it, unless you use `bowline run`. The same goes for an editor that starts the Python in `.venv`, a linter or test discovery by itself when you open the folder.
* **Files in the project are visible to the model**, `.env` included, unless you `hide` them.
* **Small losses when files come back:** hard links become separate files, extended attributes and setuid bits are dropped, sockets and pipes are not carried over.
* **Not every machine can give a command a layer of its own.** On network file systems, inside most containers and on file systems without layers, commands work on your files directly. Undo then works from a comparison, may include your own edits, and asks first.
* **macOS:** the sandbox is written and was never run on a Mac. If it does not hold, you are asked before every command. **Windows:** only through WSL.
* **Ubuntu 24.04** and later stop programs from creating sandboxes until you allow it; `bowline doctor` says how. In most containers it does not work either; `--no-sandbox` is for machines you can throw away.
* **Messages between sessions stay on one machine**, and reach only sessions of bowline.
* **Not there:** MCP, hooks, plugins, skills, sub-agents, web search, plan mode, editor integration. If you live by these, stay with Claude Code. It also has a sandbox (off by default), a checkpoint feature and hooks, with which part of this can be had there.

## Working on it

```bash
uv venv && uv pip install -e '.[anthropic,dev]'
.venv/bin/python -m pytest -n 4 && .venv/bin/mypy && .venv/bin/ruff check
```

About 11,600 lines, 5,600 more of tests, and nothing but the standard library except for the model's SDK. `docs/DESIGN.md` has a map. `uv run --extra anthropic python compare/bench.py` repeats the comparison with Claude Code in a few minutes; its first lines say what it needs. MIT license.
