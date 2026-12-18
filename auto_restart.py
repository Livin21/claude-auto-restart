#!/usr/bin/python3
"""Restart Claude Code sessions in Herdr tabs when they go stale.

A session is stale when a newer Claude Code is installed, when the live Claude
account has changed since it started (PitStop), or when it stopped at a usage
limit. A stale session is restarted once it is idle, with the built-in /restart
typed through Herdr (`hc send`). A session that stopped at a usage limit is
moved to the other account and told to continue.

State lives in ~/.local/state/claude-auto-restart/: state.json, a log, the
requests/ folder, and an optional file named "disabled" that pauses everything.
"""
import calendar
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

QUIET = {"request": 5, "limit": 20, "account": 30, "update": 300}   # seconds idle before a restart
STUCK_QUIET = 180        # a limit-stopped session that is not idle must be silent this long
MIN_GAP = 60             # seconds between two automatic restarts of one session
MAX_CONTINUES = 3        # automatic continues allowed per session ...
CONTINUE_WINDOW = 7200   # ... in this many seconds
PROBE_WAIT = 1.5         # seconds for the screen to redraw after a key press
STILL_WAIT = 4           # text in the prompt that changes within this long is being typed
DRAFT_MEMORY = 1800      # a draft found in a prompt is taken to still be one for this long
COVERED_FOR = 60         # a limit-stopped session whose prompt is out of reach this long is ended instead
RESET_GRACE = 90         # after a limit resets, Claude Code gets this long to continue by itself
NO_TARGET_WAIT = 900     # with no account to switch to, ask PitStop again this often
REFUSED_AFTER = 90       # /restart was typed and nothing restarted in this long: it was refused
GONE_AFTER = 30          # an ended session should be gone by now
BACK_AFTER = 120         # a resumed session should be back by now
SAY_AFTER = 180          # a restarted session should be idle by now
DRAFT_RETRY = 120        # look again at a prompt that held a draft
BACKOFF = (300, 900, 1800, 3600)
SHELLS = ("zsh", "bash", "fish", "sh")

LIMIT_SAY = ("This session stopped at a Claude usage limit. It has been restarted automatically on the "
             "account that is active now. Continue the task you were working on when the limit was "
             "reached; do not repeat work that is already complete.")
LIMIT_SAY_BG = LIMIT_SAY + (" Background shells and tasks from before the restart were stopped; start "
                            "again any that you still need.")
REQUEST_SAY = "This session was restarted automatically, as it asked."


# ---------- the transcript ----------

def _text(entry):
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(part.get("text", "") for part in content
                        if isinstance(part, dict) and part.get("type") == "text")
    return ""


def _epoch(stamp):
    """Seconds since 1970 for a transcript timestamp such as 2027-01-15T07:59:00.000Z."""
    try:
        whole, _, fraction = str(stamp).rstrip("Z").partition(".")
        return calendar.timegm(time.strptime(whole, "%Y-%m-%dT%H:%M:%S")) + float("0." + (fraction or "0"))
    except ValueError:
        return 0.0


def limit_stop(entries):
    """The usage-limit error this conversation is stopped at, or None.

    `entries` are transcript entries, oldest first. The conversation is stopped
    when its last real entry is that error: slash commands typed afterwards do
    not count, a prompt or an answer does.
    """
    for entry in reversed(entries):
        kind = entry.get("type")
        if kind not in ("user", "assistant") or entry.get("isSidechain"):
            continue
        if kind == "user":
            if _text(entry).lstrip().startswith(("<command-name>", "<command-message>", "<local-command-")):
                continue
            if entry.get("isMeta") and not entry.get("origin"):
                continue
            return None
        if not entry.get("isApiErrorMessage"):
            return None
        if entry.get("apiError") != "usage_limit_reached" and not (
                entry.get("error") == "rate_limit" and "hit your" in _text(entry)):
            return None
        info = (entry.get("apiErrorParams") or {}).get("rate_limit_info") or {}
        return {"uuid": entry.get("uuid"), "at": _epoch(entry.get("timestamp")),
                "resets_at": info.get("resetsAt")}
    return None


# ---------- the screen ----------

def prompt_text(screen):
    """What is in Claude Code's prompt box at the bottom of the screen.

    None when the screen does not end in a prompt box (a dialog, a menu, a
    shell). The text may be a draft or a grey suggestion: they read the same.
    """
    lines = [line.rstrip() for line in screen.splitlines()]
    while lines and not lines[-1].strip():
        lines.pop()
    rules = [i for i, line in enumerate(lines) if line.startswith("─" * 20)]
    if len(rules) < 2:
        return None
    upper, lower = rules[-2], rules[-1]
    box = lines[upper + 1:lower]
    footer = [line for line in lines[lower + 1:] if line.strip()]
    # Claude Code writes a no-break space after the arrow.
    if not box or len(box) > 30 or len(footer) > 6 or not re.match("❯([ \u00a0]|$)", box[0]):
        return None
    rows = [box[0][2:]] + [line[2:] if line.startswith("  ") else line for line in box[1:]]
    return "\n".join(rows).strip()


def is_placeholder(text):
    """The hint an untouched prompt shows, such as: Try "fix typecheck errors"."""
    return bool(re.fullmatch(r'Try ".*"', text))


# ---------- starting it again ----------

def resume_argv(session_id, permission_mode, worktree):
    argv = ["claude"]
    if permission_mode == "bypassPermissions":
        argv.append("--dangerously-skip-permissions")
    if worktree:
        argv += ["--worktree", worktree]
    return argv + ["--resume", session_id]


# ---------- what to do about one session ----------

def decide(session, world, memo, now):
    """One decision for one live session: none, wait, switch, restart or exit.

    session: facts read this tick. world: the installed version, the live
    account, known account limits, and this session's own restart request.
    memo: what the watcher remembers about the session.
    """
    def out(do, why, **more):
        return dict({"do": do, "why": why}, **more)

    status = session.get("status")
    idle_for = now - (session.get("status_at") or now)
    live = world["live"]
    account = memo.get("account")

    if memo.get("next_try_at", 0) > now:
        return out("wait", "backing off after an attempt that did not work")
    if now - memo.get("last_restart_at", 0) < MIN_GAP:
        return out("wait", "restarted a moment ago")

    def restart_when_idle(reason, why, say=None):
        if status == "idle" and idle_for >= QUIET[reason]:
            return out("restart", why, reason=reason, say=say, mark=None)
        return out("wait", why + "; waiting until it is idle")

    if world.get("request") is not None:
        say = (REQUEST_SAY + " " + world["request"]).strip()
        return restart_when_idle("request", "the session asked to be restarted", say)

    limit = session.get("limit")
    if (limit and limit["uuid"] not in memo.get("handled", ())
            and limit["at"] >= max(world.get("baseline", 0), session.get("started_at", 0))):
        recent = [t for t in memo.get("continues", ()) if now - t < CONTINUE_WINDOW]
        if len(recent) >= MAX_CONTINUES:
            return out("none", "gave up: %d automatic continues in two hours" % len(recent),
                       gave_up=limit["uuid"])
        has_reset = bool(limit.get("resets_at")) and now >= limit["resets_at"] + RESET_GRACE
        if account and account == live and not has_reset:
            return out("switch", "the live account reached its usage limit",
                       exhausted=live, until=limit.get("resets_at"))
        if world.get("blocked", {}).get(live, 0) > now:
            return out("wait", "stopped at a usage limit, and the live account is at its limit too")
        why = "stopped at a usage limit"
        if status == "idle" and not memo.get("restart_refused"):
            if idle_for >= QUIET["limit"]:
                return out("restart", why, reason="limit", say=LIMIT_SAY, mark=limit["uuid"])
            return out("wait", why + "; letting it settle")
        silent_for = min(idle_for, now - (session.get("transcript_at") or now))
        if (status in ("idle", "shell") and idle_for >= QUIET["limit"]) or silent_for >= STUCK_QUIET:
            return out("exit", why + ", and /restart cannot be used", reason="limit",
                       say=LIMIT_SAY_BG, mark=limit["uuid"])
        return out("wait", why + "; letting it settle")

    if (account is not None and account != live) or (
            account is None and session.get("started_at", 0) < world.get("switched_at", 0)):
        return restart_when_idle("account", "the live account changed")

    installed = world.get("installed")
    if (installed and session.get("version") and session["version"] != installed
            and memo.get("tried_version") != installed):
        return restart_when_idle("update", "Claude Code %s is installed" % installed)

    return out("none", "nothing to do")


# PitStop's words for "the usage readout failed", as opposed to "this account cannot be used".
UNREAD = ("Rate limited", "HTTP ", "Unexpected response")


def pick_target(accounts, live, blocked, now):
    """The account to move to: one with room, the one whose week resets first.

    An account whose usage could not be read is a last resort: it may have room.
    One with any other error (it needs a new login) is never chosen.
    """
    best = None
    for account in accounts:
        email, error = account.get("email"), account.get("error")
        if not email or email == live or blocked.get(email, 0) > now:
            continue
        if error and not str(error).startswith(UNREAD):
            continue
        if (account.get("weekly_used") or 0) >= 100 or (account.get("session_used") or 0) >= 100:
            continue
        resets = account.get("weekly_resets_at")
        key = (bool(error), resets is None, resets or 0, email)
        if best is None or key < best[0]:
            best = (key, email)
    return best[1] if best else None


# ---------- the watcher ----------

class Watcher:
    """Looks at every live session once per tick and acts on decide()'s answer.

    `system` is everything outside this process (see System). A restart takes
    several ticks; where it stands is kept in the session's memo under "op".
    """

    def __init__(self, system, state_dir, only=None):
        self.sys = system
        self.dir = Path(state_dir)
        self.only = set(only) if only else None
        self.logged = {}
        self.in_flight = False

    # -- state and log
    def _load(self):
        try:
            state = json.loads((self.dir / "state.json").read_text())
        except (OSError, ValueError):
            state = {}
        return state if isinstance(state, dict) else {}

    def _save(self, state):
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / ("state.json.tmp%d" % os.getpid())
        tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
        os.replace(tmp, self.dir / "state.json")

    def _log(self, message):
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            log = self.dir / "log"
            if log.exists() and log.stat().st_size > 512 * 1024:
                log.write_bytes(log.read_bytes()[-256 * 1024:])
            with open(log, "a") as handle:
                handle.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), message))
        except OSError:
            pass

    def _log_once(self, key, message):
        if self.logged.get(key) != message:
            self.logged[key] = message
            self._log(message)

    @staticmethod
    def _label(sid, session=None, memo=None):
        name = (session or {}).get("name") or ""
        tab = (memo or {}).get("tab") or ((memo or {}).get("op") or {}).get("tab") or "?"
        return "%s %s%s" % (tab, sid[:8], ' "%s"' % name[:40] if name else "")

    def _fail(self, memo, now, message):
        memo["attempts"] = memo.get("attempts", 0) + 1
        wait = BACKOFF[min(memo["attempts"], len(BACKOFF)) - 1]
        memo["next_try_at"] = now + wait
        memo.pop("op", None)
        self._log("%s; trying again in %d min" % (message, wait // 60))

    # -- one tick
    def tick(self):
        if (self.dir / "disabled").exists():
            self.in_flight = False
            return
        state = self._load()
        try:
            self._tick(state)
        finally:
            state["last_tick"] = self.sys.now()
            self.in_flight = any(memo.get("op") for memo in state.get("sessions", {}).values())
            self._save(state)

    def _tick(self, state):
        now = self.sys.now()
        state.setdefault("baseline", now)
        live = self.sys.live_account()
        if not live:
            self._log_once("live", "cannot tell which Claude account is live; doing nothing")
            return
        if state.get("live") != live:
            if state.get("live"):
                state["switched_at"] = now
                self._log("the live account is now %s (was %s)" % (live, state["live"]))
            state["live"] = live
        blocked = state.setdefault("blocked", {})
        for email in [e for e, until in blocked.items() if until <= now]:
            del blocked[email]
            state.pop("switch_wait_until", None)
            self._log("%s should have room again: its limit has reset" % email)

        memos = state.setdefault("sessions", {})
        last_tick = state.get("last_tick", 0)
        watching = now - last_tick < 120
        sessions = {s["session_id"]: s for s in self.sys.sessions()}
        for sid, s in sessions.items():
            memo = memos.setdefault(sid, {})
            if memo.get("started_at") != s["started_at"]:
                # It started, or restarted, since the last look: it holds the account live now.
                # One found already running may hold either account.
                known = memo.get("op") or (watching and s["started_at"] >= last_tick - 2)
                memo["account"] = live if known else None
                memo["started_at"] = s["started_at"]
                memo.pop("restart_refused", None)
            memo["seen_at"] = now

        pids = {s["pid"] for s in sessions.values()}
        for sid, memo in list(memos.items()):
            if self.only is not None and sid not in self.only:
                continue
            s = sessions.get(sid)
            if memo.get("op"):
                self._advance(sid, s, memo, state)
            elif s is not None:
                self._consider(s, memo, state, pids)
        for sid in [k for k, m in memos.items()
                    if k not in sessions and not m.get("op") and now - m.get("seen_at", now) > 3 * 86400]:
            del memos[sid]

    def _request(self, sid, now):
        path = self.dir / "requests" / (sid + ".json")
        try:
            asked = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(asked, dict) or now - asked.get("at", 0) > 3600:
            path.unlink()
            self._log("%s: dropped a restart request more than an hour old" % sid[:8])
            return None
        return str(asked.get("note") or "")

    def _consider(self, s, memo, state, pids):
        sid, now = s["session_id"], self.sys.now()
        entries, written_at = self.sys.conversation(sid)
        facts = dict(s, limit=limit_stop(entries) if entries else None,
                     transcript_at=written_at or s.get("status_at"))
        world = {"installed": self.sys.installed_version(), "live": state["live"],
                 "switched_at": state.get("switched_at", 0), "blocked": state["blocked"],
                 "baseline": state["baseline"], "request": self._request(sid, now)}
        choice = decide(facts, world, memo, now)
        do = choice["do"]
        if do in ("none", "wait"):
            if choice.get("gave_up") and memo.get("gave_up") != choice["gave_up"]:
                memo["gave_up"] = choice["gave_up"]
                self._log("%s: %s" % (self._label(sid, s, memo), choice["why"]))
                self.sys.notify("A session keeps hitting usage limits; it was left stopped.")
            return
        if do == "switch":
            self._switch(choice, state, now)
            return
        if choice["reason"] in ("update", "account") and any(m.get("op") for m in state["sessions"].values()):
            return          # routine restarts go one at a time: a bad one must not take every session with it

        address = self._tab_of(s, memo, pids)
        label = self._label(sid, s, memo)

        def leave(because, again_in):
            memo["next_try_at"] = self.sys.now() + again_in
            self._log_once(sid, "%s: %s, but %s; leaving it alone" % (label, choice["why"], because))

        if not address:
            return leave("it is not in a Herdr tab on this Mac", 600)
        tab = self.sys.terminal(address)
        if not tab or tab.get("state") != "live":
            return leave("its tab cannot be read", 60)
        # Herdr calls a tab blocked while a dialog is open in it. Anything typed would answer the dialog
        # (the usage-limit menu's second choice buys usage credits), so such a tab is never typed into.
        dialog = tab.get("status") in ("blocked", "error")
        op = {"at": now, "tab": address, "say": choice.get("say"), "mark": choice.get("mark"),
              "reason": choice["reason"]}

        if do == "restart":
            box = None if dialog else self._box(address, memo)
            if box == "draft":
                return leave("a draft is in the prompt", DRAFT_RETRY)
            if box is None:
                leave("a dialog is open in it" if dialog else "its prompt is not on screen", 30)
                # A session stopped at a limit cannot wait for a person to clear that: end it instead.
                if choice["reason"] == "limit" and now - memo.setdefault("covered_at", now) >= COVERED_FOR:
                    memo["restart_refused"] = True
                    del memo["covered_at"], memo["next_try_at"]
                return
            memo.pop("covered_at", None)
            self.logged.pop(sid, None)
            if not self.sys.send(address, "/restart"):
                self._fail(memo, now, "%s: could not type into the tab" % label)
                return
            memo["op"] = dict(op, kind="restart", phase="sent", at=self.sys.now(), old_started=s["started_at"])
            self._log("%s: %s; typed /restart" % (label, choice["why"]))
            return

        # do == "exit": end the process with a signal, then start it again from the shell under it
        root = os.path.basename((tab.get("root_argv") or [""])[0]).lstrip("-")
        if root not in SHELLS or tab.get("fg_pid") == tab.get("root_pid"):
            return leave("no shell would be left to resume it from", 600)
        if not dialog and self._box(address, memo) == "draft":
            return leave("a draft is in the prompt", DRAFT_RETRY)
        memo.pop("covered_at", None)
        self.logged.pop(sid, None)
        launch = self.sys.launch(sid, s.get("cwd"))
        argv = resume_argv(sid, launch.get("mode"), launch.get("worktree"))
        line = "cd %s && %s" % (shlex.quote(launch["dir"]), " ".join(shlex.quote(part) for part in argv))
        self.sys.terminate(s["pid"])
        memo["op"] = dict(op, kind="exit", phase="term", at=self.sys.now(), line=line)
        self._log("%s: %s; ended it, will resume with: %s" % (label, choice["why"], line))

    def _switch(self, choice, state, now):
        blocked, live = state["blocked"], state["live"]
        if blocked.get(choice["exhausted"], 0) <= now:
            self._log("%s reached its usage limit" % choice["exhausted"])
        blocked[choice["exhausted"]] = max(choice.get("until") or 0, now + 600)
        if now - state.get("switch_tried_at", 0) < 60 or now < state.get("switch_wait_until", 0):
            return
        state["switch_tried_at"] = now
        accounts = self.sys.accounts()
        if accounts:
            state["known_accounts"] = [a["email"] for a in accounts if a.get("email")]
        else:
            accounts = [{"email": email} for email in state.get("known_accounts", [])]
        target = pick_target(accounts, live, blocked, now)
        if not target:
            state["switch_wait_until"] = now + NO_TARGET_WAIT
            self._log_once("switch", "no other account has room; sessions stay stopped until a limit resets")
            return
        if not self.sys.switch(target):
            self._log("pitstop could not switch to %s" % target)
            return
        self.logged.pop("switch", None)
        state["live"], state["switched_at"] = target, now
        self._log("switched the live account to %s" % target)
        self.sys.notify("%s reached its usage limit. Switched to %s; stopped sessions will carry on."
                        % (choice["exhausted"], target))

    # -- finding and reading the tab
    def _tab_of(self, s, memo, pids):
        """The address of the Herdr tab whose foreground program is this session."""
        chain = self.sys.ancestors(s["pid"])[:2]          # the session, or the launcher that runs it
        mine = {chain[0]} | ({chain[1]} - pids if len(chain) > 1 else set())
        known = memo.get("tab")
        for address in ([known] if known else []) + [a for a in self.sys.terminals() if a != known]:
            tab = self.sys.terminal(address)
            if tab and tab.get("state") == "live" and tab.get("fg_pid") in mine:
                memo["tab"] = address
                return address
        memo.pop("tab", None)
        return None

    def _is_suggestion(self, address, text):
        """True when the text in the prompt is a grey suggestion, not a draft.

        The two read the same on screen, but a suggestion vanishes on the first
        key press. So: make sure nobody is typing, type one space, look, and
        take the space back.
        """
        self.sys.sleep(STILL_WAIT)
        if prompt_text(self.sys.screen(address)) != text:
            return False                    # it changed by itself: someone is typing
        self.sys.keys(address, "space")
        self.sys.sleep(PROBE_WAIT)
        after = prompt_text(self.sys.screen(address))
        if after in ("", text):             # anything else: typing began meanwhile, and a backspace would eat a key
            self.sys.keys(address, "backspace")
            self.sys.sleep(PROBE_WAIT)
        return after == ""

    def _box(self, address, memo):
        """What Claude Code's prompt holds: "clear", "draft", or None when no prompt is on screen."""
        text = prompt_text(self.sys.screen(address))
        if text is None:
            return None
        mark = hashlib.sha1(text.encode("utf-8")).hexdigest()       # the words stay out of the state file
        known = memo.get("draft") or {}
        if text == "" or is_placeholder(text):
            draft = False
        elif known.get("mark") == mark and self.sys.now() - known.get("at", 0) < DRAFT_MEMORY:
            return "draft"                  # the draft found before is still there: do not touch it again
        else:
            draft = not self._is_suggestion(address, text)
        if draft:
            memo["draft"] = {"mark": mark, "at": self.sys.now()}
            return "draft"
        memo.pop("draft", None)
        return "clear"

    # -- carrying a restart through
    def _advance(self, sid, s, memo, state):
        op, now = memo["op"], self.sys.now()
        label, tab, age = self._label(sid, s, memo), op["tab"], now - op["at"]

        if op["phase"] == "sent":                      # /restart was typed
            if s is not None and s["started_at"] != op["old_started"]:
                self._up(op, memo, label, now)
            elif age > REFUSED_AFTER:
                refusal = [line.strip(" ⎿") for line in self.sys.screen(tab).splitlines() if "Can't restart" in line]
                memo["restart_refused"] = True
                self._fail(memo, now, "%s: /restart did not restart it (%s)"
                           % (label, refusal[-1] if refusal else "no reason on screen"))
                return
        elif op["phase"] == "term":                    # the process was told to end
            if s is None:
                shell = self.sys.terminal(tab)
                if shell and shell.get("state") == "live" and shell.get("fg_pid") == shell.get("root_pid"):
                    if self.sys.send(tab, op["line"]):
                        op.update(phase="relaunch", at=self.sys.now())
                        self._log("%s: it ended; resuming it" % label)
                        return
                    if age <= BACK_AFTER:
                        return                         # the shell did not take it: try again next tick
                elif shell and shell.get("fg_name") != "claude":
                    self._fail(memo, now, "%s: it ended, but %s now runs in its tab; to resume it yourself: %s"
                               % (label, shell.get("fg_name") or "something else", op["line"]))
                    return
                elif shell and age > 10 and not op.get("nudged") and shell.get("fg_pid"):
                    op["nudged"] = True                # the launcher outlived the session it ran
                    self.sys.terminate(shell["fg_pid"])
            if age > GONE_AFTER:
                self._fail(memo, now, "%s: it did not end cleanly; to resume it yourself: %s" % (label, op["line"]))
                self.sys.notify("A session could not be resumed automatically. See the auto-restart log.")
            return
        elif op["phase"] == "relaunch":                # the resume command was typed
            if s is not None:
                self._up(op, memo, label, now)
            elif age > BACK_AFTER:
                self._fail(memo, now, "%s: it did not come back; to resume it yourself: %s" % (label, op["line"]))
                self.sys.notify("A session could not be resumed automatically. See the auto-restart log.")
                return

        if op["phase"] == "up":
            self._say(sid, s, memo, op, label, state)

    def _up(self, op, memo, label, now):
        op.update(phase="up", up_at=now)
        memo["last_restart_at"] = now
        memo["tried_version"] = self.sys.installed_version()
        memo.pop("restart_refused", None)
        memo.pop("next_try_at", None)
        memo["attempts"] = 0
        self._log("%s: restarted" % label)

    def _say(self, sid, s, memo, op, label, state):
        now = self.sys.now()

        def finish(dealt_with):
            if dealt_with and op.get("mark"):
                memo["handled"] = (memo.get("handled", []) + [op["mark"]])[-20:]
            if op["reason"] == "request":
                try:
                    (self.dir / "requests" / (sid + ".json")).unlink()
                except OSError:
                    pass
            memo.pop("op", None)

        if not op.get("say"):
            finish(False)
            return
        tab = self.sys.terminal(op["tab"]) if s is not None and s.get("status") == "idle" else None
        ready = (tab is not None and tab.get("state") == "live" and tab.get("status") not in ("blocked", "error")
                 and self._box(op["tab"], memo) == "clear")
        if ready and self.sys.send(op["tab"], op["say"]):
            if op["reason"] == "limit":
                memo["continues"] = [t for t in memo.get("continues", []) if now - t < CONTINUE_WINDOW] + [now]
            self._log("%s: told it to continue" % label)
            finish(True)
        elif now - op["up_at"] > SAY_AFTER:
            self._log("%s: it restarted, but its prompt never became free, so it was not told to continue" % label)
            finish(True)


# ---------- the real machine ----------

def _read_json(path):
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _project_dir(cwd, transcript_path):
    """The folder Claude files this transcript under: the one to resume from."""
    folder = Path(transcript_path).parent.name
    here = Path(cwd)
    for candidate in [here] + list(here.parents):
        if re.sub(r"[^A-Za-z0-9]", "-", str(candidate)) == folder:
            return str(candidate)
    return cwd


class System:
    """Everything outside this process: Claude's files, ps, Herdr (hc), PitStop."""

    def __init__(self, home=None):
        self.home = Path(home or Path.home())
        self.claude = Path(os.environ.get("CLAUDE_CONFIG_DIR") or self.home / ".claude")
        self.hc = shutil.which("hc") or str(self.home / ".local" / "bin" / "hc")
        self.pitstop = shutil.which("pitstop") or str(self.home / ".local" / "bin" / "pitstop")
        self.transcripts = {}
        self.tails = {}

    def now(self):
        return time.time()

    def sleep(self, seconds):
        time.sleep(seconds)

    def installed_version(self):
        """The version new sessions start on: ~/.local/bin/claude points at versions/<number>."""
        try:
            name = os.path.basename(os.readlink(self.home / ".local" / "bin" / "claude"))
        except OSError:
            return None
        return name if re.fullmatch(r"\d+\.\d+\.\d+\S*", name) else None

    def live_account(self):
        try:
            return json.loads((self.home / ".claude.json").read_text())["oauthAccount"]["emailAddress"]
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def sessions(self):
        """Live interactive sessions, from Claude Code's own registry."""
        found = []
        for path in (self.claude / "sessions").glob("*.json"):
            entry = _read_json(path)
            if not entry or entry.get("kind") != "interactive" or not entry.get("sessionId"):
                continue
            try:
                pid = int(entry["pid"])
                os.kill(pid, 0)
            except PermissionError:
                pass
            except (KeyError, TypeError, ValueError, OSError):
                continue
            found.append({"session_id": entry["sessionId"], "pid": pid, "version": entry.get("version"),
                          "status": entry.get("status"), "name": entry.get("name") or "",
                          "status_at": (entry.get("statusUpdatedAt") or entry.get("updatedAt") or 0) / 1000.0,
                          "started_at": (entry.get("startedAt") or 0) / 1000.0, "cwd": entry.get("cwd") or ""})
        return found

    def _transcript(self, sid):
        path = self.transcripts.get(sid)
        if path is None or not path.exists():
            matches = sorted((self.claude / "projects").glob("*/%s.jsonl" % sid), key=lambda p: p.stat().st_mtime)
            path = self.transcripts[sid] = matches[-1] if matches else None
        return path

    def conversation(self, sid, window=1 << 20):
        """The user and assistant entries near the end of the transcript, and when it was last written."""
        path = self._transcript(sid)
        if path is None:
            return None, 0
        try:
            stat = path.stat()
            stamp = (stat.st_mtime, stat.st_size)
            if self.tails.get(sid, (None,))[0] != stamp:
                with open(path, "rb") as handle:
                    start = max(0, stat.st_size - window)
                    handle.seek(start)
                    lines = handle.read().split(b"\n")
                entries = []
                for line in lines[1 if start else 0:]:
                    if b'"type":"user"' not in line and b'"type":"assistant"' not in line:
                        continue
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(entry, dict):
                        entries.append(entry)
                self.tails[sid] = (stamp, entries)
            return self.tails[sid][1], stat.st_mtime
        except OSError:
            return None, 0

    def launch(self, sid, cwd):
        """What a resumed session must be started with, read from its transcript."""
        path, last = self._transcript(sid), {}
        if path is None:
            return {"mode": None, "worktree": None, "dir": cwd}
        with open(path, "rb") as handle:
            for line in handle:
                if len(line) > 20000 or (b'"type":"permission-mode"' not in line
                                         and b'"type":"worktree-state"' not in line):
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict):
                    last[entry.get("type")] = entry
        launch = {"mode": (last.get("permission-mode") or {}).get("permissionMode"), "worktree": None,
                  "dir": _project_dir(cwd, path)}
        tree = (last.get("worktree-state") or {}).get("worktreeSession") or {}
        if (tree.get("worktreeName") and Path(tree.get("worktreePath") or "").is_dir()
                and Path(tree.get("originalCwd") or "").is_dir()):
            launch.update(worktree=tree["worktreeName"], dir=tree["originalCwd"])
        return launch

    # -- Herdr
    def _hc(self, *args, timeout=30):
        # Without HC_* the call comes from nobody's terminal, so sends carry no <hc from=...> tag.
        env = {key: value for key, value in os.environ.items() if not key.startswith("HC_")}
        try:
            return subprocess.run([self.hc] + list(args), capture_output=True, text=True, timeout=timeout, env=env)
        except (OSError, subprocess.SubprocessError):
            return None

    def _hc_json(self, *args):
        done = self._hc(*args)
        try:
            return json.loads(done.stdout) if done and done.returncode == 0 else None
        except ValueError:
            return None

    def terminals(self):
        """Addresses of this Mac's live tabs that Herdr knows as Claude Code."""
        listing = self._hc_json("ls", "--json") or {}
        return [t["address"] for t in listing.get("terminals", [])
                if t.get("state") == "live" and t.get("agent") == "claude-code" and "/" not in t.get("address", "/")]

    def terminal(self, address):
        tab = self._hc_json("get", address, "--json")
        if not isinstance(tab, dict):
            return None
        front = tab.get("foreground") or {}
        return {"state": tab.get("state"), "status": (tab.get("status") or {}).get("state"),
                "root_pid": tab.get("pid"), "root_argv": tab.get("argv") or [],
                "fg_pid": front.get("pid"), "fg_name": front.get("name")}

    def ancestors(self, pid):
        chain = []
        for _ in range(20):
            chain.append(pid)
            try:
                done = subprocess.run(["/bin/ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True,
                                      timeout=5, env={"LC_ALL": "C", "PATH": "/bin:/usr/bin"})
                pid = int(done.stdout.strip())
            except (OSError, ValueError, subprocess.SubprocessError):
                break
            if pid <= 1:
                break
        return chain

    def screen(self, address):
        done = self._hc("read", address)
        return done.stdout if done and done.returncode == 0 else ""

    def send(self, address, text):
        """Paste text and press Enter. Herdr holds it while a person is typing there."""
        done = self._hc("send", address, text, "--json", timeout=100)
        return bool(done and done.returncode == 0)

    def keys(self, address, *names):
        done = self._hc("keys", address, *names, "--json")
        return bool(done and done.returncode == 0)

    def terminate(self, pid):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass

    # -- PitStop
    def accounts(self):
        """Each saved Claude account and how full it is, or None when PitStop cannot say."""
        try:
            done = subprocess.run([self.pitstop, "--check", "--json"], capture_output=True, text=True, timeout=45)
            listed = json.loads(done.stdout)["accounts"]
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            return None
        accounts = []
        for account in listed:
            weekly, session = account.get("weekly") or {}, account.get("five_hour") or {}
            resets = _epoch(str(weekly.get("resets_at") or ""))
            accounts.append({"email": account.get("email"), "error": account.get("error"),
                             "weekly_used": weekly.get("used_percent"), "weekly_resets_at": resets or None,
                             "session_used": None if session.get("no_limit") else session.get("used_percent")})
        return accounts

    def switch(self, email):
        try:
            return subprocess.run([self.pitstop, "--switch", email], capture_output=True, text=True,
                                  timeout=60).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def notify(self, text):
        script = 'display notification %s with title "Claude auto-restart"' % json.dumps(text)
        try:
            subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass


# ---------- command line ----------

USAGE = """usage: claude-auto-restart <command>

  run        watch forever (what the LaunchAgent runs)
  tick       look once and act
  status     show each session and what would be done about it; changes nothing
  request [note]
             from inside a session: restart this session once its turn ends,
             then give it the note as its next prompt

  run and tick take --only <session id> (repeatable) to touch just those sessions.
  State and log: ~/.local/state/claude-auto-restart (touch "disabled" there to pause)."""


def _state_dir():
    # One fixed place: the watcher runs under launchd, "request" runs in a session's shell,
    # and the two must agree whatever each one's environment says.
    return Path(os.environ.get("AUTO_RESTART_STATE") or Path.home() / ".local" / "state" / "claude-auto-restart")


def _lock(state_dir):
    """Hold the watcher's lock, or return None when another watcher has it."""
    state_dir.mkdir(parents=True, exist_ok=True)
    handle = open(state_dir / "lock", "a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def _status(system, state_dir):
    watcher = Watcher(system, state_dir)
    state, now = watcher._load(), system.now()
    live, installed = system.live_account(), system.installed_version()
    lock = _lock(state_dir)
    if lock:
        lock.close()
    print("auto-restart is %s" % ("PAUSED (the file 'disabled' exists)" if (state_dir / "disabled").exists()
                                  else "NOT RUNNING (no watcher holds the lock)" if lock else "on"))
    print("installed Claude Code: %s    live account: %s" % (installed, live))
    for email, until in sorted((state.get("blocked") or {}).items()):
        if until > now:
            print("at its limit: %s until %s" % (email, time.strftime("%a %H:%M", time.localtime(until))))
    world = {"installed": installed, "live": live, "switched_at": state.get("switched_at", 0),
             "blocked": state.get("blocked") or {}, "baseline": state.get("baseline", now), "request": None}
    for s in sorted(system.sessions(), key=lambda s: s["started_at"]):
        memo = (state.get("sessions") or {}).get(s["session_id"], {})
        entries, written_at = system.conversation(s["session_id"])
        facts = dict(s, limit=limit_stop(entries) if entries else None, transcript_at=written_at or s["status_at"])
        asked = _read_json(state_dir / "requests" / (s["session_id"] + ".json"))
        choice = decide(facts, dict(world, request=None if asked is None else str(asked.get("note") or "")),
                        memo, now)
        doing = "mid-%s" % memo["op"]["kind"] if memo.get("op") else choice["do"]
        print("%-4s %s  %-8s %-7s account=%-24s -> %s: %s  %s"
              % (memo.get("tab") or "-", s["session_id"][:8], s.get("version"), s.get("status"),
                 memo.get("account") or "unknown", doing, choice["why"], s.get("name", "")[:36]))
    return 0


def main(argv):
    command, rest = (argv[1] if len(argv) > 1 else ""), argv[2:]
    state_dir = _state_dir()
    only = [rest[i + 1] for i, word in enumerate(rest[:-1]) if word == "--only"]
    if command == "status":
        return _status(System(), state_dir)
    if command == "request":
        sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
        if not sid:
            print("request: run this from inside a Claude Code session", file=sys.stderr)
            return 2
        folder = state_dir / "requests"
        folder.mkdir(parents=True, exist_ok=True)
        note = " ".join(" ".join(rest).split())
        (folder / (sid + ".json")).write_text(json.dumps({"note": note, "at": time.time()}))
        print("Restart requested. End your turn now: once this session is idle it restarts"
              + (" and is given your note as its next prompt." if note else "."))
        return 0
    if command in ("run", "tick"):
        lock = _lock(state_dir)
        if lock is None:
            print("another watcher is already running on %s" % state_dir, file=sys.stderr)
            return 1
        watcher = Watcher(System(), state_dir, only=only)
        if command == "tick":
            watcher.tick()
            return 0
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        watcher._log("watching (pid %d)" % os.getpid())
        while True:
            try:
                watcher.tick()
            except Exception as error:  # noqa: BLE001 - one bad tick must not stop the watcher
                watcher._log_once("crash", "tick failed: %r" % (error,))
            time.sleep(3 if watcher.in_flight else 15)
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
