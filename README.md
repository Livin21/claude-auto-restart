# claude-auto-restart

A watcher that restarts Claude Code sessions when they go stale.

A running Claude Code session keeps the version it started with. It seems to keep the account too. After an account switch, the old account's usage kept rising. So every open session needs a restart after an update or a switch. And a session that stops at a usage limit overnight waits until morning, even when another account has room.

This watcher does those restarts. It looks at every session each 15 seconds and acts in three cases.

| When | It waits for | Then it |
|---|---|---|
| A new Claude Code version is installed | 5 minutes of the session sitting idle | types `/restart`, one session at a time |
| The active account changes | 30 seconds of the session sitting idle | types `/restart`, one session at a time |
| A session stops at a usage limit | 20 seconds of quiet | switches to an account with room, restarts the session and tells it to continue |

Every restart keeps the conversation.

How it was built and tested, with diagrams, is in [My Claude Code sessions now restart themselves](https://livinmathew.com/thoughts/claude-code-sessions-restart-themselves).

## What it needs

- **macOS.** The watcher runs under launchd on the Python at `/usr/bin/python3`. It uses only the standard library.
- **Claude Code**, signed in with a Claude account. Tested on version 2.1.352.
- **[Herdr](https://herdr.dev)** and its `hc` command. The watcher finds a session's tab, reads its screen and types into it through `hc`. A session outside a Herdr tab is left alone.
- **[PitStop](https://github.com/Livin21/pitstop)** 0.7.0 or later, for the account switch at a usage limit. The watcher calls its [`pitstop` command](https://github.com/Livin21/pitstop#command-line). Without PitStop nothing is switched. A stopped session waits for its limit to reset, and the watcher then tells it to continue.

## Install

```sh
git clone https://github.com/Livin21/claude-auto-restart.git
cd claude-auto-restart
./install.sh
```

The script installs a LaunchAgent that runs `auto_restart.py` from this folder, so keep the folder where it is. It also links the `claude-auto-restart` command into `~/.local/bin`. Run the script again after you move the folder or edit the code.

To stop the watcher and remove the service, run `./install.sh --remove`. The state and the log are kept.

## Use

| Command | What it does |
|---|---|
| `claude-auto-restart status` | Shows each session and what the watcher would do about it. It changes nothing. |
| `claude-auto-restart request "note"` | Run it from inside a session. The session restarts once its turn ends and gets the note as its next prompt. |
| `claude-auto-restart tick` | Looks once and acts. |
| `claude-auto-restart run` | Watches until it is stopped. The LaunchAgent runs this. |

`run` and `tick` take `--only <session id>`, which limits the watcher to those sessions. Only one watcher runs at a time, so both refuse to start while the service is running.

The state and the log live in `~/.local/state/claude-auto-restart`. To pause the watcher, create a file named `disabled` there.

```sh
touch ~/.local/state/claude-auto-restart/disabled
```

Delete the file to start it again.

## The rules it keeps

The watcher types into live terminals, so it has rules it does not break.

- It never types into a tab that has a dialog open. At a usage limit, Claude Code can show a menu whose second choice switches to usage credits.
- It never types over a draft in the prompt.
- It never interrupts a busy session, or stops background work, for an update or an account change.
- It ends a session only when that session is stopped at a usage limit and `/restart` cannot be used. It then types the resume command into the shell underneath.
- It restarts one session at a time after an update or an account change, so one bad restart cannot take down the rest.
- It gives up on a session after three automatic continues in two hours.
- It does nothing while the `disabled` file exists.

## How it works

One function makes every decision. `decide()` takes what was read about a session and returns one of five answers: do nothing, wait, switch account, restart, or end and resume. It touches nothing itself, so every rule is tested without a terminal.

The `Watcher` class carries an answer out over several passes. Everything outside the process sits behind the `System` class: Claude Code's files, `ps`, `hc` and `pitstop`. The tests replace it with a simulated machine that has a fake clock, fake tabs and fake accounts.

The watcher reads four things.

- `~/.claude/sessions/*.json`, one file for each running session, with its version, status and start time.
- The end of each session's transcript, to see whether the last entry is a usage-limit error.
- `~/.local/bin/claude`, a link to the installed version.
- `~/.claude.json`, for the account that is signed in.

## Tests

```sh
/usr/bin/python3 -m unittest test_auto_restart
```

The suite holds 88 tests. They need no Claude Code session, no Herdr and no PitStop.

## Known limits

- The watcher has not met a real usage limit. That path was tested with a simulated limit error and real account switches.
- After a move to another account, Claude Code warns that the next replies may be slower and use more tokens.
- It depends on details Claude Code does not document: the session files, the status names, the transcript entries and the limit menu. Version 2.1.352 behaves as the code expects, and a later version may differ.
- It covers Herdr tabs on one Mac.
- It finds the installed version through the link at `~/.local/bin/claude`. With another kind of install it skips the restarts after an update.
- A resumed session keeps its permission mode. One that ran with `--dangerously-skip-permissions` is resumed with it.
- It has been run only with PitStop installed.

## Licence

The code is under the [MIT licence](LICENSE).
