# Design

A bowline is the knot that holds under load and can always be untied. That is the whole idea: let the agent work without asking all the time, and make sure that everything it did can be seen, checked and taken back.

> The model decides what to do. bowline decides what may happen, and says what did.

## One request, step by step

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="diagrams/system-dark.svg">
  <img src="diagrams/system.svg" alt="The model decides what to do. bowline carries it out: commands run in a sandbox and write to a private layer; bowline looks at that, keeps the old versions, carries the changes over into your project, and runs the checks itself. Every event goes into a log.">
</picture>

1. Before the agent changes anything, bowline notes every file of the project with its version.
2. Every shell command runs in a sandbox, on an [overlay](https://docs.kernel.org/filesystems/overlayfs.html) over the project. It sees your files at their usual path. What it writes lands in a folder of its own.
3. When it has ended, bowline reads that folder. Changes that can be taken back are carried over into the project, one file at a time, after the old version is safe. Changes to files that other programs run by themselves (`.envrc`, `.vscode/tasks.json`, git hooks and so on) wait for you.
4. When the model says it is done, bowline runs the project's checks on the files as they are now, and again on the same files less the agent's changes. It tells you what the difference shows and what it does not.

Steps 2 and 3 for one command:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="diagrams/command-dark.svg">
  <img src="diagrams/command.svg" alt="A command writes to a private layer. When it has ended, bowline looks at the result, writes a plan into the log, keeps the old versions and then changes your files. Killed before the plan, nothing has changed; killed after it, the next start finishes the plan.">
</picture>

What happens in step 4 is drawn [in the README](../README.md#what-the-result-means), and so are [the sandbox](../README.md#when-it-asks) and [messages between sessions](../README.md#sessions-that-talk-to-each-other). `python3 docs/diagrams/draw.py` makes all the drawings.

Everything that happens is one line in an append-only log. The state, the next request and the report are computed from it, so resuming after a crash is not a special case.

## Promises, and where they are kept

| Promise | How | Tests |
|---|---|---|
| A command does exactly what it would have done directly | the layer is carried over file by file | `test_files.py`: 35 commands, run both ways and compared |
| Everything in the project can be taken back, except build output and dependencies, which are named | old versions are stored before anything is replaced, whether git ignores the file or not | `test_files.py` |
| Your edits are yours | what the agent changed is read from its layer, not guessed from time stamps | `test_an_edit_the_user_makes_meanwhile_is_not_the_agents`, `test_a_long_command_does_not_overwrite_what_you_wrote_while_it_ran` |
| Killed at any moment, it has changed everything or nothing | nothing is carried over until the command has ended, and the whole plan is in the log before its first step | `test_crash.py`: killed before each change to a file, then resumed and undone |
| No network, no home folder, no keys, no git changes without your agreement | [bubblewrap](https://github.com/containers/bubblewrap), a private network, an allowlist of variables; attacked at every start before it is trusted | `test_sandbox.py` |
| A yes covers what you saw | questions name an effect; for files they show the content that will be written | `test_session.py`, "authority" |
| "Done" is measured on the files you have | `measure.py`, `checks.py` | `test_verdict.py` |
| No session is ever locked | log and request are separate; damage is cut off, kept and reported | `test_log.py`, `test_session.py`, "the session survives" |
| Only you speak as you | roles are set by origin, never by text | `test_what_programs_print_never_speaks_for_bowline` |
| A message from another session arrives once and grants nothing | it has an id, and is in the log before the inbox is emptied; its text reaches the model only as the result of a call | `test_peers.py` |

## Why it is like this

Each decision below rests on a measurement where there is one. Most of these papers are recent preprints. Limits that matter are in brackets.

**A small harness.** The largest comparison so far ([HarnessTax](https://arxiv.org/abs/2612.05657), 11,887 runs) found almost no difference in success between harnesses with the same model: 2 of 72 comparisons, none after correction. Cost differed in 51 of 72. So a harness should not be expected to make a model solve more. It decides what a session costs, what can go wrong, and what you know afterwards. That is what bowline works on. Seven tools and a prompt of about 480 words add up to roughly 1,800 tokens.

**Effects are judged, not commands.** Reading commands fails in both directions, and people are poor at it: shown planted dangerous commands, they caught 13.6%, and about 5% after fifty prompts. [[Anthropic's own study](https://claude.com/resources/articles/auto-mode-default-in-claude-code), with 1,053 paid testers. It also found that a model reviewing the same commands blocked 89%, so a reviewing model is another answer to the same problem; [an independent test](https://arxiv.org/abs/2604.04978) found that it misses far more when it is unclear what was allowed.] [Consequence-aware approval](https://arxiv.org/abs/2610.40753) judges what a command did before it is committed; bowline's landing step does that with rules in place of a model.

**Transactions instead of putting things back.** The first version of bowline took a snapshot before each command and restored it when something was refused. A review broke it in four ways at once: it deleted ignored files, it wrote through links the agent had planted, it threw away what the user had typed during the question, and it took the user's edits for the agent's. All four come from the same mistake, letting commands write into the project and finding out afterwards. [git-harness](https://arxiv.org/abs/2611.40368) and OpenCode take snapshots too; [PruneFS](https://arxiv.org/abs/2612.26545) shows why build output has to be treated differently.

**A plan is written down before it is carried out.** A change to the project is many steps: keep the old version, move the new one in, delete, make a folder. If bowline is killed in between, it finishes the recorded plan at the next start. The first version made a new plan instead, by comparing again, and then took what the user had done in the meantime for part of it.

**The mounts are checked by the first program in the box.** A command in the background works on the real files. It could put a link in the place of a folder between the moment bowline chooses what to mount and the moment it is mounted, and so get at a file elsewhere. In a test that tried nothing else, this worked in 11 of 1,367 starts. Now the first program in the box compares what is mounted with what was meant, and ends if they differ: 0 of 1,289 starts leaked, 32 were refused.

**Git is given a list of what is harmless, not of what is dangerous.** Git obeys hundreds of settings, and dozens of them run a program. A list of the dangerous ones was always one short. Settings of yours that are not on the list of harmless ones are left out inside the sandbox, and changes to git's settings by the agent are not carried over.

**Compared with your files, not with the past.** Whether the agent broke a test is decided by running it on the files you have now with only the agent's changes taken out. Comparing with the state at the time of the request blamed the agent for what you did meanwhile, and credited it with what you repaired.

**The harness runs the checks.** An agent's own green run says little: hidden tests failed 8.3% of the time after one, 8.6% overall ([BOBA](https://arxiv.org/abs/2611.02207)). [The same study found that running the project's own suite was not linked to fewer mistakes either, which is why bowline says "checks pass" and not "correct".] Telling the agent which tests fail repaired 47% of misses in one round, a bare "it failed" 30%, so the names are passed on.

**One reminder, not three.** Sending an agent back again and again teaches it to satisfy the check. bowline tells it once per version of the files. An agent that then stands by its work ends with "the agent disagrees", and you decide.

**It is asked what it skipped.** Asked in its final report, two models disclosed all 55 of 55 shortcuts; unasked, they left no report in 52 cases ([Truthgate](https://arxiv.org/abs/2611.23335)). [Small puzzles with tests that were wrong on purpose.] The system prompt asks for three closing lines, and what they admit goes into the headline.

**Two sentences against two known traps.** "Check whether what the user says about the code matches the repository" raised the share of correct stops from almost none to 96–100%, and cost 5 to 12 points where the user was right ([2612.01056](https://arxiv.org/abs/2612.01056)). A sentence on what "fix this" does not cover cut harmful changes from 48, 35 and 21 of 48 to 13, 6 and 2 ([2612.26127](https://arxiv.org/abs/2612.26127)). Both are in the prompt word for word.

**Your words are carried over whole.** When a conversation gets too long, summaries drop rules: 36.8% of "do not touch" instructions in [one study](https://arxiv.org/abs/2610.31778). And a summary put into the user's mouth is taken for the user: up to 91% in [another](https://arxiv.org/abs/2611.32194). So your messages are repeated verbatim, the model's notes stay the model's, and bowline adds the facts. The limit is high (200,000 tokens), because compacting early cost more, not less, in HarnessTax.

**Nothing in the conversation is edited.** It only grows at its end. Current Claude models reject a conversation whose earlier part was changed, and the cache makes the unchanged part twenty times cheaper.

**No search tool for its own history, no sub-agents, no to-do list.** A tool to recall earlier parts went unused and changed nothing ([2609.20804](https://arxiv.org/abs/2609.20804)). Sub-agents cost 2.6 to 3.8 times as much ([2611.33893](https://arxiv.org/abs/2611.33893)); [they do help on some large tasks that split cleanly]. The history is a file that the ordinary tools can read.

**Sessions write to each other through bowline, and an agent's word stays an agent's word.** A message is handed over by bowline itself; commands cannot get at the inboxes. The other agent may have been talked into something by a file it read, so its text is treated like any other text from outside: bowline's note says only who wrote and where the text is, and the agent reads it with a call, [as Anthropic advises](https://platform.claude.com/docs/en/test-and-evaluate/strengthen-guardrails/mitigate-jailbreaks) for content of others. That costs one more request per message. Within one project no question is asked, because two sessions there can write to each other through the files anyway. To another project it is a new way out of the box, so you see the whole text and decide; "yes, this once" covers that message, and later ones only as answers to what comes from there. An idle session wakes up for a message, and what it then does is a request of its own, with its own result and undo. Two agents can thank each other for ever, so waking up and writing stop until you say something. Stopping an agent with Escape also keeps messages from starting it again. Claude Code has [the same feature](https://code.claude.com/docs/en/cross-session-messaging), and says of it that two sessions that answer slowly enough can exchange thousands of messages.

**`bowline run`.** Whatever protects you while the agent works is gone when you build or commit afterwards. In 28 of 30 tasks the user's next command ran a file the agent had written ([2612.30297](https://arxiv.org/abs/2612.30297)). `bowline run -- npm test` runs your own command in the same sandbox.

**Confinement has a price.** Under strict rules, agents finished 65.1% of tasks instead of 72.5%, at 22.5% higher cost ([Hardening Tax](https://arxiv.org/abs/2608.02670)). [Almost all of the loss was in tasks that need something the rules forbid.] Expect some of that here: tasks that need `npm install` or a database stop until you allow the host or port.

## Taken from others

From **[Codex](https://github.com/openai/codex)** (Apache-2.0): a sandbox by default; `.git` read-only and its hooks never writable; passing an open listener into a private network instead of opening a hole; asking for more access as a field of the call; honest results for interrupted calls; one tool for short and long commands.

From **[Pi](https://github.com/earendil-works/pi)** (MIT): how little a prompt and a tool set need; edits in batches that must match exactly (without its forgiving second attempt, which can change neighbouring lines); full output in a file next to a shortened one; messages that arrive while the agent works; accounting for cache misses; printing finished lines once.

From **[DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness)** and [Cordis](https://github.com/cordiverse/cordis), its plugin container (MIT): "did not start" and "outcome unknown" are different results; what is appended to the log is flushed before the effect; who said something is recorded by the host; guards can only deny. Not taken: "everything is a plugin". It makes the order of safety checks depend on the order of loading, and a missing one can go unnoticed.

From **[sandbox-runtime](https://github.com/anthropic-experimental/sandbox-runtime)** (Apache-2.0): the macOS profile, and much about proxies. From **OpenCode** and **OpenHands**: snapshots in a private git store, and a log as the source of truth. **[prusik](https://pypi.org/project/prusik/)** had the idea of a harness as a witness first.

All of this was re-implemented; no code was copied. The macOS profile follows sandbox-runtime's list of services.

## Tried and thrown out

* *Snapshot, then put back.* See above.
* *Making a new plan after a crash.* See above.
* *A list of git's dangerous settings.* See above.
* *Comparing with the checks as they were before the request.* See above.
* *Asking for the three closing lines and taking whatever follows for an admission.* "None taken" and a polite last sentence turned finished work into "not finished".
* *"Verified."* The word promised more than a green suite can show. Now the result says what was measured.
* *A line added to each command* to record exit statuses. It broke `pipefail`, and an unfinished here-document swallowed it. Now bash reports them through a trap set before the script.
* *Repeating the agent's own test command at the end.* Agents write and test in one call, so the repetition wrote the old code back. Now only commands that change nothing count as checks, and they run on a layer.
* *Counting every check the agent names.* One with a typing mistake turned correct work into "checks fail". Now it counts from the first time it passes.
* *Showing 2,000 tokens of output at most.* It saved money for some models and cost success for others. The limit is 30,000 characters, and the rest is in a file.
* *A hash chain over the log.* Whoever can write the file can recompute it, and it made damaged logs refuse to open.
* *A proxy password per command.* git and Java programs do not send one unless asked. Now each command has a proxy port of its own.

## Layout

| | |
|---|---|
| `cli.py`, `chat.py`, `terminal.py`, `editor.py`, `views.py`, `report.py` | what you see and type |
| `session.py` | the loop |
| `peers.py` | messages between sessions |
| `work.py`, `edits.py`, `landing.py`, `policy.py`, `gitcode.py` | carrying out calls, deciding about changes, what git may obey |
| `sandbox/` | bubblewrap, network, the attacks at startup, macOS, no sandbox |
| `known.py`, `files.py`, `versions.py`, `disk.py`, `store.py` | what is in the project, versions of files, undo |
| `measure.py`, `checks.py`, `settle.py`, `tally.py` | finding out what is true (`review.py`: a second model, with `--review`) |
| `log.py`, `state.py`, `context.py`, `epochs.py` | the record, and what is computed from it |
| `prompt.py`, `tools.py` | everything the model is told |
| `models/` | Claude; a scripted model that enforces the API's rules; a model behind a folder |

About the models: `models/scripted.py` rejects what the real API rejects (a missing tool result, a changed earlier message, a misplaced system message). Tests against it check bowline against that contract, as far as it is known. They do not show how a real model behaves.
