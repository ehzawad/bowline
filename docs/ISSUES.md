# What Claude Code's issues say, and what bowline does about it

This list started the design. It is based on 2,783 issues of [anthropics/claude-code](https://github.com/anthropics/claude-code/issues): the ones with the most reactions and the most comments, open and closed, from February 2025 to December 2026. 1,491 of them are about how the harness works; the rest is about billing, sign-in, outages, the desktop and web apps, or the model itself, and is left out here.

A model sorted the issues into themes. A second pass that did not see the first one's answers agreed on the theme in 87% of 160 sampled issues, and on "in scope or not" in 94%. So the counts below are good for ranking and not for quoting to the digit. Popular issues are also not a fair sample of all problems: rare and terrible ones, such as lost files, get few votes.

**How to read the last columns.** *Avoided*: the design leaves no way for it to happen, and a test shows it. *Reduced*: it can still happen, in fewer cases or with less damage. *Not solved*: bowline has the same problem or lacks the feature.

| Theme | Issues | 👍 | Comments | In bowline |
|---|---:|---:|---:|---|
| Extensions: MCP, hooks, plugins, skills | 218 | 7,506 | 4,814 | not solved: there are none |
| Terminal: flicker, scrolling, copying | 148 | 7,229 | 4,009 | avoided, at the price of a plain interface |
| Portability: AGENTS.md, moved folders, paths | 61 | 8,798 | 1,491 | reduced |
| Permission prompts that wear people out | 117 | 3,886 | 2,376 | reduced |
| Steering and questions | 102 | 3,679 | 2,234 | reduced |
| Behaviour that changes without notice | 87 | 3,306 | 1,674 | reduced |
| Not being told what is going on | 69 | 3,206 | 1,575 | reduced |
| API errors | 71 | 2,170 | 2,442 | reduced |
| Instructions that fade | 33 | 2,790 | 1,447 | not solved in general |
| Hidden cost | 62 | 2,388 | 1,465 | reduced |
| Sessions that cannot be continued | 42 | 1,427 | 1,750 | avoided |
| Lost history | 60 | 1,658 | 1,271 | avoided |
| Compaction | 50 | 1,205 | 1,704 | reduced |
| Sub-agents | 65 | 1,601 | 1,304 | not solved: there are none |
| Shell behaviour | 51 | 1,153 | 1,228 | reduced |
| Leaked memory and processes | 43 | 877 | 1,228 | avoided for processes, not measured for memory |
| Hanging, and not being able to stop it | 45 | 854 | 1,115 | reduced |
| Files left lying around | 20 | 1,044 | 708 | avoided |
| Privacy and secrets | 19 | 1,293 | 418 | reduced |
| Failed edits | 31 | 703 | 832 | reduced |
| Permission checks that can be bypassed | 29 | 860 | 413 | avoided for text rules |
| Several sessions at once | 24 | 443 | 561 | reduced |
| Actions nobody asked for | 18 | 255 | 638 | reduced |
| "Done" that is not true | 15 | 176 | 337 | reduced |
| Undo that misses changes | 6 | 129 | 135 | avoided |
| Destroyed files | 5 | 20 | 78 | avoided inside the project |

Test names below are in `tests/`.

## Work that is lost

**Undo that misses changes** ([#87575](https://github.com/anthropics/claude-code/issues/87575), [#353](https://github.com/anthropics/claude-code/issues/353)). *Cause:* checkpoints are taken when the edit tools run, and shell commands change files too. *Avoided:* a command never works on your files. It works on a layer over them, and what it wrote is carried over afterwards, with the old version of every file kept first, whether git ignores it or not. Dependencies, build output and caches are the exception: they are named, and not kept.
`test_files.py::test_a_transaction_does_what_the_command_would_have_done_and_undo_takes_it_back` (35 commands), `test_deleting_ignored_files_is_known_and_undone`

**Someone else's edits taken for the agent's** ([#97146](https://github.com/anthropics/claude-code/issues/97146)). *Cause:* comparing the folder before and after a command also catches what you saved in that time. *Avoided* by the same layer. Where layers are not available, results say that some changes may be yours, and undo asks first.
`test_an_edit_the_user_makes_meanwhile_is_not_the_agents`, `test_edits_to_the_same_file_are_merged_or_the_users_stays`

**Destroyed files** ([#95426](https://github.com/anthropics/claude-code/issues/95426), [#27474](https://github.com/anthropics/claude-code/issues/27474)). *Cause:* `rm -rf "$(something)"` cannot be judged by reading it. *Avoided inside the project* (see undo) *and outside it:* nothing outside the project can be written at all, unless you agreed to that folder. In such a folder nothing protects you.
`test_sandbox.py::test_every_probe_attack_fails`

**Lost history** ([#59248](https://github.com/anthropics/claude-code/issues/59248), [#9258](https://github.com/anthropics/claude-code/issues/9258)). *Cause:* transcripts deleted after a set time, or an index that no longer matches the files. *Avoided:* sessions are read from their logs, there is no index, and nothing is deleted unless you run `bowline clean --older-than`.
`test_cli.py::test_clean_deletes_only_what_it_was_told_to`

## Sessions that break

**Sessions that cannot be continued** ([#8763](https://github.com/anthropics/claude-code/issues/8763), [#13480](https://github.com/anthropics/claude-code/issues/13480), [#10199](https://github.com/anthropics/claude-code/issues/10199), [#63147](https://github.com/anthropics/claude-code/issues/63147)). *Cause:* the transcript is the request. One block the provider rejects is sent again on every later turn. *Avoided:* the log records what happened, and requests are computed from it. Every call gets a result, a rejected image is left out of the part that was never answered, and if the conversation itself is rejected a fresh one is opened from the log. Damage to the log costs what follows it, and the session opens.
`test_session.py::test_a_rejected_image_is_left_out_and_nothing_else`, `test_a_rejected_conversation_costs_one_turn_not_the_session`, `test_log.py::test_damage_in_the_middle_costs_what_follows_and_not_the_session`

**Results that belong to another call, or to none** ([#63538](https://github.com/anthropics/claude-code/issues/63538), [#63884](https://github.com/anthropics/claude-code/issues/63884)). *Cause:* when one of several calls fails, the others are cancelled or answered with nothing, and the model fills the gap. *Avoided:* each call succeeds or fails on its own, and "did not run", "failed" and "was cut off" are different results.
`test_one_bad_call_in_a_batch_does_not_spoil_the_others`, `test_killed_in_the_middle_of_a_command`, `test_crash.py`

**Compaction** ([#7530](https://github.com/anthropics/claude-code/issues/7530), [#17428](https://github.com/anthropics/claude-code/issues/17428)). *Cause:* it is itself a request over the full context, so it fails when it is needed; and the summary replaces what you said. *Reduced:* a fresh context opens even if no summary can be written, your messages are carried over word for word, and the full history stays readable as a file. What the model had understood and did not write down is still lost.
`test_a_fresh_context_does_not_depend_on_a_model_call`, `test_a_long_conversation_goes_on_with_the_users_words_intact`

**API errors** ([#46987](https://github.com/anthropics/claude-code/issues/46987), [#24055](https://github.com/anthropics/claude-code/issues/24055)). *Reduced:* temporary errors are retried, a reply that was cut off never runs a half-written call, and an outage leaves a session that `bowline resume` continues. The outage itself is nothing a harness can fix.
`test_an_outage_leaves_a_session_that_can_go_on`, `test_empty_and_cut_off_replies_are_not_taken_for_an_answer`

## Claims that are not true

**"Tests pass" from an old or piped run** ([#104504](https://github.com/anthropics/claude-code/issues/104504)). Its author checked 357 such claims in 150 sessions: 178 were backed by a run on the final files, and 73% of test runs were piped into something that hides the exit status. *Reduced:* bowline runs the project's checks itself on exactly the files you end up with, reports a failure hidden by a pipe, and says whether any test would have noticed the change. A green suite can still miss the point of your request, and the report says when that is so.
`test_verdict.py`, all of it

**Being told to go on until it is green.** Not an issue of its own, but the cause of several: a hook that blocks until the tests pass teaches the model to make them pass. *Reduced:* the agent is told once per version of its files. If it then changes nothing and says why, that is its answer, and you decide.
`test_an_agent_that_stands_by_its_change_is_not_pushed_to_cheat`

**Actions nobody asked for** ([#60705](https://github.com/anthropics/claude-code/issues/60705), [#44778](https://github.com/anthropics/claude-code/issues/44778)). *Cause, in part:* text from the harness, a hook or a file arrives in the user's name, and the model takes it for permission. *Reduced:* your words are the only text sent as yours, bowline's own notes go into system messages, and nothing a program prints is ever part of a note. The model can still misjudge what you want.
`test_what_programs_print_never_speaks_for_bowline`, `test_only_the_users_own_keystroke_can_grant`

## Permission

**Too many questions, or none** ([#28240](https://github.com/anthropics/claude-code/issues/28240), [#16561](https://github.com/anthropics/claude-code/issues/16561), [#11380](https://github.com/anthropics/claude-code/issues/11380)). *Cause:* rules about the text of a command. `cd x && git status` asks, `rm -rf "$(cmd)"` may not. *Reduced:* bowline never reads the command to decide. What happens in the project can be undone, so it is not asked. You are asked about hosts, git state, other folders, services on your machine, and files that run by themselves. Claude Code has moved the same way with its sandbox and with auto mode, which lets a model decide.
`test_config.py::test_policy_asks_about_effects_only`, `test_session.py::test_a_yes_is_for_one_exact_thing_and_a_no_carries_its_reason`

**Agreeing to one thing and getting another.** *Avoided for files:* a question about a file shows its new content, and that content is what is written.
`test_the_question_shows_what_will_be_written_and_the_users_edits_meanwhile_stay`

**Questions that answer themselves** ([#73125](https://github.com/anthropics/claude-code/issues/73125): after 60 seconds without an answer, the agent went on). *Avoided:* a question waits. If nobody is there, the agent is told so and the question is in the report.
`test_questions_wait_for_a_person_and_never_time_out_into_an_answer`

**The agent stops your programs** ([#100684](https://github.com/anthropics/claude-code/issues/100684): `pkill -f "cat"` ended every app, because "/Appli*cat*ions" contains it). *Avoided:* commands cannot see processes outside their sandbox.
`test_sandbox.py::test_processes_outside_cannot_be_seen_or_killed`

## Privacy

**Keys within reach** ([#401](https://github.com/anthropics/claude-code/issues/401)). *Reduced:* commands do not get your environment, and do not see your home folder. Files in the project are visible, `.env` included, because programs need them; `bowline doctor` names those that look like secrets, and `hide` keeps them from commands and model alike.
`test_exported_keys_do_not_reach_commands`, `test_home_secrets_are_invisible_even_next_to_tools_on_path`, `test_hidden_files_stay_hidden`

**Personal data in requests** ([#107757](https://github.com/anthropics/claude-code/issues/107757), [#81138](https://github.com/anthropics/claude-code/issues/81138)). *Avoided:* requests carry no account name, no email address and no identifier of the machine. What they do contain about you is the project's path (which can include your user name), the git branch, the operating system and the date. There is no telemetry.
`test_anthropic.py::test_nothing_identifying_is_sent`

## Everyday use

**Terminal** ([#826](https://github.com/anthropics/claude-code/issues/826), [#3648](https://github.com/anthropics/claude-code/issues/3648), [#1913](https://github.com/anthropics/claude-code/issues/1913), [#18170](https://github.com/anthropics/claude-code/issues/18170)). *Cause:* redrawing a live area larger than the screen. *Avoided:* finished lines are printed once, and only the few rows at the bottom, where you type, are ever rewritten. Scrolling, selecting and searching are your terminal's own. The price: no menus, no colours in code, and no expandable sections.
`test_cli.py::test_finished_lines_are_never_rewritten`

**AGENTS.md** ([#6235](https://github.com/anthropics/claude-code/issues/6235), with 5,196 votes the most wanted change of all, and closed since; [#31005](https://github.com/anthropics/claude-code/issues/31005)). *Avoided:* `AGENTS.md` is read first, also in folders further down, and `CLAUDE.md` where there is none. *Not solved:* `.agents/skills`.

**Instructions that fade** ([#65961](https://github.com/anthropics/claude-code/issues/65961), [#42796](https://github.com/anthropics/claude-code/issues/42796)). *Not solved in general:* a harness cannot make a model obey. Rules that can be checked belong into `protect`, `hide` or a check, where they hold whatever the model thinks. Your own words survive a fresh context word for word.

**Hidden cost** ([#46829](https://github.com/anthropics/claude-code/issues/46829), [#40524](https://github.com/anthropics/claude-code/issues/40524)). *Reduced:* `bowline cost` lists every model call by purpose, and there are no others. The start of the conversation never changes, which keeps the cache valid, and a miss is shown with its price. There is a limit per session.
`test_context.py`, `test_verdict.py::test_missing_closing_lines_are_asked_for_once_in_the_conversation`

**Behaviour that changes without notice** ([#87971](https://github.com/anthropics/claude-code/issues/87971)). *Reduced:* everything bowline tells the model is in one file, `bowline prompt` prints it with a fingerprint, and the fingerprint is in every session's log. The model itself can still change.

**Shell** ([#1669](https://github.com/anthropics/claude-code/issues/1669), [#7490](https://github.com/anthropics/claude-code/issues/7490)). *Reduced:* every command starts in the project folder, so there is no current folder to lose track of. The shell is always bash.

**Hanging** ([#26224](https://github.com/anthropics/claude-code/issues/26224), [#39381](https://github.com/anthropics/claude-code/issues/39381)). *Reduced:* there is always a line that says what is going on and for how long, Ctrl-C ends it, and a command that takes longer than expected goes on in the background instead of blocking.
`test_control_c_stops_the_agent_and_not_the_session`

**Files left lying around** ([#4928](https://github.com/anthropics/claude-code/issues/4928), [#17600](https://github.com/anthropics/claude-code/issues/17600), [#8856](https://github.com/anthropics/claude-code/issues/8856)). *Avoided:* bowline keeps its own files outside the project.
`test_nothing_of_ours_is_left_in_the_project`, `test_the_start_leaves_no_trace_in_the_project`

**A git lock that blocks you** ([#11005](https://github.com/anthropics/claude-code/issues/11005), [#28546](https://github.com/anthropics/claude-code/issues/28546)). *Avoided:* a command that is stopped is asked to end first and gets five seconds, so git removes its lock.
`test_stopping_a_commit_does_not_lock_the_users_repository`

**Failed edits** ([#11447](https://github.com/anthropics/claude-code/issues/11447): files that use tabs, [#3471](https://github.com/anthropics/claude-code/issues/3471)). *Reduced:* an edit must match exactly, and if it does not, the answer shows what is there and says so when only spaces and tabs differ. Line endings and encodings are kept.
`test_text.py`

## What is missing on purpose, and what is just missing

* **Extensions** are the largest theme of all, and bowline has none: no MCP, no hooks, no plugins, no skills. A good part of those 218 issues comes from code of others running inside the harness with all of its rights. An extension that ran in the sandbox like everything else would avoid that; it is not built. What works today is a program the agent can call.
* **Sub-agents** are missing too. In one study they cost three times as much for no measurable gain on tasks that fit into one context; for work that splits cleanly they do help, and then you will miss them. You can start several sessions yourself, and they can pass each other messages.
* **Windows** works only through WSL. The **macOS** sandbox is written and has never run on a Mac.
* There is no web search, no plan mode, no IDE integration, and no way to take over a session on another device.
