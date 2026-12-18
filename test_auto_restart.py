#!/usr/bin/python3
"""Tests for auto_restart. Run: /usr/bin/python3 -m unittest test_auto_restart"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import auto_restart as ar  # noqa: E402

NOW = 1_800_000_000.0          # 2027-01-15 08:00:00 UTC
SID = "7003fe02-2cff-430f-a6e1-e99c72562e0b"
A, B = "a@example.com", "b@example.com"
RULE = "─" * 80


# ---------- transcript entries, shaped like the ones Claude Code writes ----------

def human(text):
    return {"type": "user", "isSidechain": False, "origin": {"kind": "human"},
            "message": {"role": "user", "content": text}}


def said(text):
    return {"type": "assistant", "isSidechain": False,
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def limit_error(uuid="err-1", at="2027-01-15T07:59:00.000Z", resets=1_800_003_600):
    return {"type": "assistant", "isSidechain": False, "uuid": uuid, "timestamp": at,
            "isApiErrorMessage": True, "error": "rate_limit", "apiError": "usage_limit_reached",
            "apiErrorParams": {"rate_limit_info": {"status": "rejected", "resetsAt": resets,
                                                   "rateLimitType": "seven_day_overage_included"}},
            "message": {"role": "assistant", "content": [
                {"type": "text", "text": "You've hit your Fable limit · resets 8:30pm (Europe/London)"}]}}


def system(subtype, content=""):
    return {"type": "system", "subtype": subtype, "content": content, "isSidechain": False}


class LimitStopTest(unittest.TestCase):
    def test_limit_error_followed_only_by_bookkeeping_is_a_stop(self):
        entries = [human("build it"), said("on it"), limit_error(),
                   system("informational", "Usage limit reached · continuing automatically at 8:30pm"),
                   system("turn_duration"), {"type": "last-prompt"}, {"type": "cost-state"}]
        self.assertEqual(ar.limit_stop(entries),
                         {"uuid": "err-1", "at": 1_799_999_940.0, "resets_at": 1_800_003_600})

    def test_a_prompt_typed_after_the_error_clears_the_stop(self):
        entries = [limit_error(), system("turn_duration"), human("continue")]
        self.assertIsNone(ar.limit_stop(entries))

    def test_an_answer_after_the_error_clears_the_stop(self):
        entries = [limit_error(), human("continue"), said("done")]
        self.assertIsNone(ar.limit_stop(entries))

    def test_slash_commands_after_the_error_do_not_clear_the_stop(self):
        entries = [limit_error(),
                   {"type": "user", "isSidechain": False, "isMeta": True,
                    "message": {"content": "<local-command-caveat>The command below was run directly"}},
                   {"type": "user", "isSidechain": False,
                    "message": {"content": "<command-name>/restart</command-name>"}},
                   system("local_command", "<local-command-stdout>Session resumed</local-command-stdout>")]
        self.assertEqual(ar.limit_stop(entries)["uuid"], "err-1")

    def test_claude_codes_own_continuation_after_a_reset_clears_the_stop(self):
        entries = [limit_error(),
                   {"type": "user", "isSidechain": False, "isMeta": True,
                    "origin": {"kind": "auto-continuation"},
                    "message": {"content": "Your claude.ai usage limit has reset. Continue the task"}}]
        self.assertIsNone(ar.limit_stop(entries))

    def test_other_api_errors_are_not_a_limit_stop(self):
        overloaded = limit_error()
        overloaded.update(error="server_error", apiError=None)
        self.assertIsNone(ar.limit_stop([human("go"), overloaded]))

    def test_subagent_entries_after_the_error_are_ignored(self):
        side = said("subagent text")
        side["isSidechain"] = True
        self.assertEqual(ar.limit_stop([limit_error(), side])["uuid"], "err-1")

    def test_no_conversation_at_all_is_not_a_stop(self):
        self.assertIsNone(ar.limit_stop([{"type": "mode"}, system("turn_duration")]))


# ---------- screens, copied from a real Claude Code 2.1.352 session ----------

def screen(*lines):
    return "\n".join(lines) + "\n\n"


class PromptTextTest(unittest.TestCase):
    def test_empty_prompt_box(self):
        text = screen("⏺ again", "✻ Crunched for 1s", RULE, "❯ ", RULE,
                      "  ⏵⏵ bypass permissions on (shift+tab to cycle)")
        self.assertEqual(ar.prompt_text(text), "")

    def test_text_in_the_box_is_returned(self):
        # as captured: Claude Code puts a no-break space after the arrow
        text = screen("⏺ started", RULE, "❯\xa0check on the background sleep", RULE,
                      "  ⏵⏵ bypass permissions on · 1 shell · ↓ to manage")
        self.assertEqual(ar.prompt_text(text), "check on the background sleep")

    def test_text_after_an_ordinary_space_is_returned_too(self):
        text = screen(RULE, "❯ hold", RULE, "  ⏵⏵ bypass permissions on")
        self.assertEqual(ar.prompt_text(text), "hold")

    def test_a_draft_of_several_lines_is_joined(self):
        text = screen(RULE, "❯ first line", "  second line", RULE, "  ⏵⏵ bypass permissions on")
        self.assertEqual(ar.prompt_text(text), "first line\nsecond line")

    def test_a_dialog_has_no_prompt_box(self):
        text = screen(RULE, " Accessing workspace:", "", " ❯ No, exit", "   Yes, I trust this folder", "",
                      " enter to confirm · esc to cancel")
        self.assertIsNone(ar.prompt_text(text))

    def test_the_exit_confirmation_has_no_prompt_box(self):
        text = screen("⏺ started", "  The following will stop when you exit:",
                      "  shell · Sleep for 900 seconds in background", "  ❯ 1. Exit and stop tasks",
                      "    2. Move to background and exit", "    3. Stay", "  enter to confirm · esc to cancel")
        self.assertIsNone(ar.prompt_text(text))

    def test_a_shell_prompt_is_not_a_prompt_box(self):
        text = screen("Resume this session with:", "claude --resume " + SID,
                      "scratch on ☁️  (us-east-1) took 43s", "❯ ")
        self.assertIsNone(ar.prompt_text(text))

    def test_a_box_scrolled_far_above_the_bottom_does_not_count(self):
        text = screen(RULE, "❯ ", RULE, *["line %d" % n for n in range(12)])
        self.assertIsNone(ar.prompt_text(text))


class PlaceholderTest(unittest.TestCase):
    def test_the_startup_hint_is_not_a_draft(self):
        self.assertTrue(ar.is_placeholder('Try "fix typecheck errors"'))

    def test_ordinary_text_might_be_a_draft(self):
        self.assertFalse(ar.is_placeholder("Try harder"))
        self.assertFalse(ar.is_placeholder("check on the background sleep"))


class ResumeArgvTest(unittest.TestCase):
    def test_bypass_mode_is_carried_over(self):
        self.assertEqual(ar.resume_argv(SID, "bypassPermissions", None),
                         ["claude", "--dangerously-skip-permissions", "--resume", SID])

    def test_other_modes_start_plain(self):
        self.assertEqual(ar.resume_argv(SID, "default", None), ["claude", "--resume", SID])

    def test_a_worktree_is_carried_over(self):
        self.assertEqual(ar.resume_argv(SID, None, "feature-x"),
                         ["claude", "--worktree", "feature-x", "--resume", SID])


# ---------- decide: what to do about one session ----------

def session(**over):
    base = {"session_id": SID, "version": "2.1.352", "status": "idle", "status_at": NOW - 3600,
            "started_at": NOW - 7200, "transcript_at": NOW - 3600, "limit": None}
    base.update(over)
    return base


def world(**over):
    base = {"installed": "2.1.352", "live": A, "switched_at": 0, "blocked": {}, "baseline": NOW - 86400,
            "request": None}
    base.update(over)
    return base


def stop(uuid="err-1", at=NOW - 600, resets_at=NOW + 3600):
    return {"uuid": uuid, "at": at, "resets_at": resets_at}


class DecideTest(unittest.TestCase):
    def do(self, s=None, w=None, memo=None):
        return ar.decide(s or session(), w or world(), {"account": A} if memo is None else memo, NOW)

    def test_a_current_session_on_the_live_account_is_left_alone(self):
        self.assertEqual(self.do()["do"], "none")

    # updates
    def test_an_idle_session_on_an_old_version_is_restarted(self):
        got = self.do(session(version="2.1.351"))
        self.assertEqual((got["do"], got["reason"], got.get("say")), ("restart", "update", None))

    def test_an_update_waits_until_the_session_has_been_idle_five_minutes(self):
        self.assertEqual(self.do(session(version="2.1.351", status_at=NOW - 120))["do"], "wait")

    def test_an_update_never_interrupts_a_working_session(self):
        self.assertEqual(self.do(session(version="2.1.351", status="busy"))["do"], "wait")

    def test_an_update_never_stops_background_work(self):
        self.assertEqual(self.do(session(version="2.1.351", status="shell"))["do"], "wait")

    def test_an_update_that_did_not_take_is_not_retried(self):
        got = self.do(session(version="2.1.351"), memo={"account": A, "tried_version": "2.1.352"})
        self.assertEqual(got["do"], "none")

    # account switches
    def test_a_session_on_the_other_account_is_restarted(self):
        got = self.do(session(), world(live=B))
        self.assertEqual((got["do"], got["reason"], got.get("say")), ("restart", "account", None))

    def test_a_session_of_unknown_account_is_restarted_after_a_switch_it_predates(self):
        got = self.do(session(started_at=NOW - 7200), world(switched_at=NOW - 60), memo={})
        self.assertEqual((got["do"], got["reason"]), ("restart", "account"))

    def test_a_session_of_unknown_account_is_left_alone_when_no_switch_was_seen(self):
        self.assertEqual(self.do(memo={})["do"], "none")

    def test_a_session_started_after_the_switch_is_left_alone(self):
        got = self.do(session(started_at=NOW - 30), world(switched_at=NOW - 60), memo={})
        self.assertEqual(got["do"], "none")

    def test_a_dialog_is_never_typed_into(self):
        self.assertEqual(self.do(session(status="waiting"), world(live=B))["do"], "wait")

    # usage limits
    def test_a_limit_on_the_live_account_asks_for_a_switch(self):
        got = self.do(session(limit=stop()))
        self.assertEqual((got["do"], got["exhausted"], got["until"]), ("switch", A, NOW + 3600))

    def test_after_the_switch_the_stopped_session_is_restarted_and_told_to_continue(self):
        got = self.do(session(limit=stop()), world(live=B))
        self.assertEqual((got["do"], got["reason"], got["mark"]), ("restart", "limit", "err-1"))
        self.assertIn("Continue the task", got["say"])

    def test_a_stopped_session_with_background_work_is_ended_and_resumed(self):
        got = self.do(session(limit=stop(), status="shell"), world(live=B))
        self.assertEqual((got["do"], got["reason"], got["mark"]), ("exit", "limit", "err-1"))
        self.assertIn("Background", got["say"])

    def test_a_stopped_session_is_not_moved_onto_an_account_that_is_also_out(self):
        got = self.do(session(limit=stop()), world(live=B, blocked={B: NOW + 900}))
        self.assertEqual(got["do"], "wait")

    def test_a_limit_already_dealt_with_is_not_acted_on_again(self):
        got = self.do(session(limit=stop()), memo={"account": A, "handled": ["err-1"]})
        self.assertEqual(got["do"], "none")

    def test_a_limit_from_before_the_watcher_was_installed_is_ignored(self):
        got = self.do(session(limit=stop(at=NOW - 90000)))
        self.assertEqual(got["do"], "none")

    def test_a_limit_from_before_this_run_of_the_session_is_ignored(self):
        # someone restarted or resumed it since: its account did not produce that error
        got = self.do(session(limit=stop(at=NOW - 600), started_at=NOW - 300))
        self.assertEqual(got["do"], "none")

    def test_a_limit_that_has_since_reset_is_continued_on_the_same_account(self):
        # nothing to switch away from any more: the account the session is on has room again
        got = self.do(session(limit=stop(at=NOW - 7000, resets_at=NOW - 300)))
        self.assertEqual((got["do"], got["reason"]), ("restart", "limit"))
        self.assertIn("Continue the task", got["say"])

    def test_a_limit_that_is_only_about_to_reset_still_switches(self):
        self.assertEqual(self.do(session(limit=stop(resets_at=NOW + 30)))["do"], "switch")

    def test_a_stopped_session_of_unknown_account_is_restarted_before_any_switch(self):
        got = self.do(session(limit=stop()), memo={})
        self.assertEqual((got["do"], got["reason"]), ("restart", "limit"))

    def test_a_stopped_session_that_still_reports_busy_is_ended_once_it_has_gone_quiet(self):
        quiet = session(limit=stop(), status="busy", status_at=NOW - 600, transcript_at=NOW - 600)
        self.assertEqual(self.do(quiet, world(live=B))["do"], "exit")
        fresh = session(limit=stop(), status="busy", status_at=NOW - 30, transcript_at=NOW - 30)
        self.assertEqual(self.do(fresh, world(live=B))["do"], "wait")

    def test_a_session_that_keeps_hitting_limits_is_given_up_on(self):
        memo = {"account": A, "continues": [NOW - 3000, NOW - 2000, NOW - 1000]}
        got = self.do(session(limit=stop()), memo=memo)
        self.assertEqual(got["do"], "none")
        self.assertIn("gave up", got["why"])

    def test_old_continues_do_not_count_against_a_session(self):
        memo = {"account": A, "continues": [NOW - 30000, NOW - 20000, NOW - 10000]}
        self.assertEqual(self.do(session(limit=stop()), memo=memo)["do"], "switch")

    def test_a_restart_that_was_refused_falls_back_to_ending_the_session(self):
        memo = {"account": A, "restart_refused": True}
        self.assertEqual(self.do(session(limit=stop()), world(live=B), memo=memo)["do"], "exit")

    # requests from the session itself
    def test_a_requested_restart_carries_the_sessions_note(self):
        got = self.do(w=world(request="launch the second batch"))
        self.assertEqual((got["do"], got["reason"]), ("restart", "request"))
        self.assertIn("launch the second batch", got["say"])

    def test_a_requested_restart_waits_for_the_turn_to_end(self):
        self.assertEqual(self.do(session(status="busy"), world(request="x"))["do"], "wait")

    # pacing
    def test_a_session_in_backoff_is_left_alone(self):
        got = self.do(session(version="2.1.351"), memo={"account": A, "next_try_at": NOW + 60})
        self.assertEqual(got["do"], "wait")

    def test_a_session_just_restarted_is_not_restarted_again_at_once(self):
        got = self.do(session(), world(live=B), memo={"account": A, "last_restart_at": NOW - 20})
        self.assertEqual(got["do"], "wait")


class PickTargetTest(unittest.TestCase):
    def acct(self, email, used=10, resets=NOW + 86400, error=None, session=None):
        return {"email": email, "error": error, "weekly_used": used, "weekly_resets_at": resets,
                "session_used": session}

    def test_the_other_account_is_chosen(self):
        self.assertEqual(ar.pick_target([self.acct(A), self.acct(B)], A, {}, NOW), B)

    def test_an_account_known_to_be_at_its_limit_is_skipped(self):
        self.assertIsNone(ar.pick_target([self.acct(A), self.acct(B)], A, {B: NOW + 60}, NOW))

    def test_a_limit_that_has_reset_no_longer_blocks(self):
        self.assertEqual(ar.pick_target([self.acct(A), self.acct(B)], A, {B: NOW - 60}, NOW), B)

    def test_a_full_or_broken_account_is_skipped(self):
        self.assertIsNone(ar.pick_target([self.acct(A), self.acct(B, used=100)], A, {}, NOW))
        self.assertIsNone(ar.pick_target([self.acct(A), self.acct(B, session=100)], A, {}, NOW))
        self.assertIsNone(ar.pick_target(
            [self.acct(A), self.acct(B, error="Token rejected — re-login needed")], A, {}, NOW))

    def test_an_account_whose_usage_could_not_be_read_is_still_tried(self):
        # PitStop's usage readout fails when Anthropic throttles it; the account itself may be fine
        unread = self.acct(B, used=None, resets=None, error="Rate limited by Anthropic")
        self.assertEqual(ar.pick_target([self.acct(A), unread], A, {}, NOW), B)

    def test_an_account_with_known_room_beats_one_whose_usage_could_not_be_read(self):
        unread = self.acct(B, used=None, resets=None, error="HTTP 503 from Anthropic")
        third = "third@example.com"
        self.assertEqual(ar.pick_target([self.acct(A), unread, self.acct(third, resets=NOW + 99999)],
                                        A, {}, NOW), third)

    def test_the_account_whose_week_resets_first_wins(self):
        late, early = self.acct(B, resets=NOW + 9000), self.acct("c@example.com", resets=NOW + 3000)
        self.assertEqual(ar.pick_target([self.acct(A), late, early], A, {}, NOW), "c@example.com")


# ---------- the watcher, driven against a simulated machine ----------

class Fake:
    """Stands in for ps, hc, pitstop and the files the watcher reads."""

    def __init__(self):
        self.clock = NOW
        self.version = "2.1.352"
        self.live = A
        self.live_sessions = {}
        self.tabs = {}
        self.parents = {}
        self.box = {}            # address -> (kind, text): empty, ghost, draft, dialog
        self.space = set()       # addresses where the probe's space is typed and not yet erased
        self.entries = {}        # session id -> transcript entries
        self.launches = {}
        self.accounts_list = [{"email": A, "error": None, "weekly_used": 99, "weekly_resets_at": NOW + 9000,
                               "session_used": None},
                              {"email": B, "error": None, "weekly_used": 40, "weekly_resets_at": NOW + 99000,
                               "session_used": None}]
        self.sent, self.pressed, self.terminated, self.switched, self.notes = [], [], [], [], []
        self.on_sleep = None     # called during every wait: a person typing meanwhile
        self.refuse_send = False
        self.account_checks = 0

    # -- test setup
    def add_session(self, sid=SID, pid=500, tab="t1", launcher=None, **over):
        base = {"session_id": sid, "pid": pid, "version": "2.1.352", "status": "idle",
                "status_at": NOW - 3600, "started_at": NOW - 7200, "cwd": "/work/app"}
        base.update(over)
        self.live_sessions[sid] = base
        if tab:
            self.tabs[tab] = {"state": "live", "status": "done", "root_pid": 100,
                              "root_argv": ["/bin/zsh", "-l"], "fg_pid": launcher or pid, "fg_name": "claude"}
            self.box[tab] = ("empty", "")
        self.parents[pid] = [pid] + ([launcher] if launcher else []) + [100, 1]
        self.launches[sid] = {"mode": "bypassPermissions", "worktree": None, "dir": "/work/app"}
        return base

    def restarted(self, sid=SID):
        self.live_sessions[sid].update(started_at=self.clock, status="idle", status_at=self.clock,
                                       version=self.version)

    def gone(self, sid=SID, tab="t1"):
        del self.live_sessions[sid]
        self.tabs[tab].update(fg_pid=100, fg_name="zsh", status=None)
        self.box[tab] = ("shell", "")

    # -- the System interface
    def now(self):
        return self.clock

    def sleep(self, seconds):
        self.clock += seconds
        if self.on_sleep:
            self.on_sleep()

    def installed_version(self):
        return self.version

    def live_account(self):
        return self.live

    def sessions(self):
        return [dict(s) for s in self.live_sessions.values()]

    def conversation(self, sid):
        return self.entries.get(sid), NOW - 600

    def launch(self, sid, cwd):
        return self.launches[sid]

    def terminals(self):
        return sorted(self.tabs)

    def terminal(self, address):
        tab = self.tabs.get(address)
        return dict(tab) if tab else None

    def ancestors(self, pid):
        return list(self.parents.get(pid, [pid]))

    def screen(self, address):
        kind, text = self.box[address]
        if kind == "dialog":
            return screen(RULE, " Pick one:", " ❯ 1. Yes", "   2. No", " enter to confirm · esc to cancel")
        if kind == "shell":
            return screen("app on main", "❯ ")
        shown = "" if (kind == "ghost" and address in self.space) else text
        return screen("⏺ done", RULE, "❯\xa0" + shown, RULE, "  ⏵⏵ bypass permissions on")

    def send(self, address, text):
        if self.refuse_send:
            return False
        self.sent.append((address, text))
        return True

    def keys(self, address, *names):
        self.pressed.append((address,) + names)
        for name in names:
            if name == "space":
                self.space.add(address)
            if name == "backspace":
                self.space.discard(address)
        return True

    def terminate(self, pid):
        self.terminated.append(pid)

    def accounts(self):
        self.account_checks += 1
        return self.accounts_list

    def switch(self, email):
        self.switched.append(email)
        self.live = email
        return True

    def notify(self, text):
        self.notes.append(text)


class WatcherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.fake = Fake()

    def seed(self, account=A, **memo):
        """State as a watcher that has been running would have left it."""
        state = {"baseline": NOW - 86400, "live": A, "last_tick": NOW - 15, "switched_at": 0,
                 "sessions": {SID: dict({"account": account, "started_at": NOW - 7200}, **memo)}}
        Path(self.tmp, "state.json").write_text(json.dumps(state))

    def watcher(self, **options):
        return ar.Watcher(self.fake, self.tmp, **options)

    def ticks(self, watcher, count=1, step=15):
        for _ in range(count):
            watcher.tick()
            self.fake.clock += step

    def stop_at_limit(self, uuid="err-1", ago=600):
        at = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(self.fake.clock - ago))
        self.fake.entries[SID] = [human("build it"), limit_error(uuid, at=at, resets=int(NOW) + 3600)]

    # updates
    def test_an_idle_session_on_an_old_version_gets_one_restart(self):
        self.fake.add_session(version="2.1.351")
        self.seed()
        watcher = self.watcher()
        self.ticks(watcher)
        self.assertEqual(self.fake.sent, [("t1", "/restart")])
        self.fake.restarted()
        self.ticks(watcher, 3)
        self.assertEqual(self.fake.sent, [("t1", "/restart")])

    def test_routine_restarts_go_one_session_at_a_time(self):
        self.fake.add_session(version="2.1.351")
        self.fake.add_session(sid="second-session", pid=600, tab="t2", version="2.1.351")
        self.seed()
        watcher = self.watcher()
        self.ticks(watcher, 2)
        self.assertEqual(len(self.fake.sent), 1)          # the other one waits its turn
        first = SID if self.fake.sent[0][0] == "t1" else "second-session"
        self.fake.restarted(first)
        self.ticks(watcher, 2)
        self.assertEqual(sorted(self.fake.sent), [("t1", "/restart"), ("t2", "/restart")])

    def test_a_session_whose_launcher_owns_the_tab_is_still_found(self):
        self.fake.add_session(version="2.1.351", pid=700, launcher=650)
        self.seed()
        self.ticks(self.watcher())
        self.assertEqual(self.fake.sent, [("t1", "/restart")])

    def test_a_session_outside_herdr_is_left_alone(self):
        self.fake.add_session(version="2.1.351", tab=None)
        self.seed()
        self.ticks(self.watcher(), 2)
        self.assertEqual(self.fake.sent, [])

    def test_only_the_named_sessions_are_touched(self):
        self.fake.add_session(version="2.1.351")
        self.seed()
        self.ticks(self.watcher(only=["some-other-session"]), 2)
        self.assertEqual(self.fake.sent, [])

    def test_the_disabled_file_pauses_everything(self):
        self.fake.add_session(version="2.1.351")
        self.seed()
        Path(self.tmp, "disabled").write_text("")
        self.ticks(self.watcher(), 2)
        self.assertEqual(self.fake.sent, [])

    # the prompt
    def test_a_real_draft_is_never_typed_over(self):
        self.fake.add_session(version="2.1.351")
        self.fake.box["t1"] = ("draft", "delete the old branch and")
        self.seed()
        watcher = self.watcher()
        self.ticks(watcher, 2)
        self.assertEqual(self.fake.sent, [])
        self.assertEqual(self.fake.pressed, [("t1", "space"), ("t1", "backspace")])   # probed once, restored
        self.assertNotIn("t1", self.fake.space)

    def test_a_draft_that_is_still_there_is_not_probed_again(self):
        self.fake.add_session(version="2.1.351")
        self.fake.box["t1"] = ("draft", "half a thought")
        self.seed()
        watcher = self.watcher()
        self.ticks(watcher, 20)                     # five minutes
        self.assertEqual(self.fake.pressed, [("t1", "space"), ("t1", "backspace")])
        self.fake.box["t1"] = ("empty", "")
        self.ticks(watcher, 9)                      # past the two-minute pause
        self.assertEqual(self.fake.sent, [("t1", "/restart")])

    def test_a_prompt_someone_is_typing_in_is_not_probed(self):
        self.fake.add_session(version="2.1.351")
        self.fake.box["t1"] = ("draft", "fix the")
        self.fake.on_sleep = lambda: self.fake.box.update(t1=("draft", self.fake.box["t1"][1] + " bug"))
        self.seed()
        self.ticks(self.watcher(), 2)
        self.assertEqual((self.fake.sent, self.fake.pressed), ([], []))

    def test_typing_that_starts_during_the_probe_is_not_backspaced_over(self):
        self.fake.add_session(version="2.1.351")
        self.fake.box["t1"] = ("draft", "fix the")

        def type_once_the_space_is_in():
            if "t1" in self.fake.space:
                self.fake.box["t1"] = ("draft", "fix the bug")
        self.fake.on_sleep = type_once_the_space_is_in
        self.seed()
        self.ticks(self.watcher(), 2)
        self.assertEqual((self.fake.sent, self.fake.pressed), ([], [("t1", "space")]))

    def test_the_words_of_a_draft_are_not_written_to_the_state_file(self):
        self.fake.add_session(version="2.1.351")
        self.fake.box["t1"] = ("draft", "the secret plan")
        self.seed()
        self.ticks(self.watcher(), 2)
        self.assertNotIn("secret plan", Path(self.tmp, "state.json").read_text())

    def test_a_grey_suggestion_does_not_hold_up_a_restart(self):
        self.fake.add_session(version="2.1.351")
        self.fake.box["t1"] = ("ghost", "run the tests")
        self.seed()
        self.ticks(self.watcher())
        self.assertEqual(self.fake.sent, [("t1", "/restart")])
        self.assertNotIn("t1", self.fake.space)

    def test_a_dialog_on_screen_is_never_typed_into(self):
        self.fake.add_session(version="2.1.351")
        self.fake.box["t1"] = ("dialog", "")
        self.seed()
        self.ticks(self.watcher(), 2)
        self.assertEqual((self.fake.sent, self.fake.pressed), ([], []))

    def test_a_tab_herdr_reports_blocked_is_never_typed_into(self):
        self.fake.add_session(version="2.1.351")
        self.fake.tabs["t1"]["status"] = "blocked"
        self.seed()
        self.ticks(self.watcher(), 2)
        self.assertEqual(self.fake.sent, [])

    # account switches
    def test_a_switch_made_elsewhere_restarts_sessions_of_unknown_account(self):
        self.fake.add_session()
        self.seed(account=None)
        watcher = self.watcher()
        self.ticks(watcher)
        self.assertEqual(self.fake.sent, [])
        self.fake.live = B                          # PitStop, a person, or another session switched
        self.ticks(watcher, 4)
        self.assertEqual(self.fake.sent, [("t1", "/restart")])

    def test_a_session_started_while_watching_is_known_to_be_on_the_live_account(self):
        self.seed()
        watcher = self.watcher()
        self.ticks(watcher)
        self.fake.add_session(sid="new-session", pid=900, tab="t2", started_at=self.fake.clock - 3)
        self.ticks(watcher)
        self.fake.live = B
        self.ticks(watcher, 4)
        self.assertEqual(self.fake.sent, [("t2", "/restart")])

    # usage limits
    def test_a_limit_on_the_live_account_switches_restarts_and_continues(self):
        self.fake.add_session()
        self.stop_at_limit()
        self.seed()
        watcher = self.watcher()
        self.ticks(watcher)
        self.assertEqual(self.fake.switched, [B])
        self.assertEqual(self.fake.sent, [])
        self.ticks(watcher)
        self.assertEqual(self.fake.sent, [("t1", "/restart")])
        self.fake.restarted()
        self.ticks(watcher, 2)
        self.assertEqual(self.fake.sent, [("t1", "/restart"), ("t1", ar.LIMIT_SAY)])
        remembered = json.loads(Path(self.tmp, "state.json").read_text())["sessions"][SID]
        self.assertEqual(remembered["handled"], ["err-1"])
        self.ticks(watcher, 20)                     # the error is dealt with: nothing more, ever
        self.assertEqual(len(self.fake.sent), 2)
        self.assertEqual(self.fake.switched, [B])

    def test_no_switch_when_the_other_account_has_no_room(self):
        self.fake.add_session()
        self.stop_at_limit()
        self.fake.accounts_list[1]["weekly_used"] = 100
        self.seed()
        self.ticks(self.watcher(), 3)
        self.assertEqual((self.fake.switched, self.fake.sent), ([], []))

    def test_the_exhausted_account_is_not_switched_back_to(self):
        self.fake.add_session()
        self.stop_at_limit()
        self.seed()
        watcher = self.watcher()
        self.ticks(watcher, 2)
        self.fake.restarted()
        self.ticks(watcher, 2)
        self.fake.accounts_list[0]["weekly_used"] = 10          # pitstop's numbers lag or mislead
        self.stop_at_limit("err-2", ago=10)                     # now the second account is out as well
        self.fake.live_sessions[SID].update(status_at=self.fake.clock - 60)
        self.ticks(watcher, 4)
        self.assertEqual(self.fake.switched, [B])

    def test_with_no_account_left_pitstop_is_asked_again_only_every_quarter_hour(self):
        # each ask reads both accounts' usage from Anthropic, which throttles that
        self.fake.add_session()
        self.stop_at_limit()
        self.fake.accounts_list[1]["weekly_used"] = 100
        self.seed()
        watcher = self.watcher()
        self.ticks(watcher, 40)                    # ten minutes
        self.assertEqual((self.fake.switched, self.fake.account_checks), ([], 1))
        self.ticks(watcher, 40)                    # twenty minutes
        self.assertEqual(self.fake.account_checks, 2)

    def test_when_the_other_account_gets_room_again_the_session_moves_to_it(self):
        self.fake.add_session()
        self.stop_at_limit()
        self.fake.accounts_list[1]["weekly_used"] = 100
        self.seed()
        watcher = self.watcher()
        self.ticks(watcher, 8)
        self.fake.accounts_list[1]["weekly_used"] = 3           # its week has turned over
        self.ticks(watcher, 60)                    # within a quarter of an hour
        self.assertEqual(self.fake.switched, [B])
        self.assertEqual(self.fake.sent, [("t1", "/restart")])

    def test_after_ending_a_session_another_program_in_the_tab_is_never_signalled(self):
        self.fake.add_session(status="shell")
        self.stop_at_limit()
        self.seed(account=B)
        watcher = self.watcher()
        self.ticks(watcher)
        del self.fake.live_sessions[SID]            # it ended, and someone started an editor in that shell
        self.fake.tabs["t1"].update(fg_pid=900, fg_name="vim", status=None)
        self.ticks(watcher, 20, step=3)
        self.assertEqual((self.fake.terminated, self.fake.sent), ([500], []))

    def test_a_stopped_session_with_background_work_is_ended_and_resumed(self):
        self.fake.add_session(status="shell")
        self.stop_at_limit()
        self.seed(account=B)                       # the account was already switched away from
        watcher = self.watcher()
        self.ticks(watcher)
        self.assertEqual((self.fake.terminated, self.fake.sent), ([500], []))
        self.fake.gone()
        self.ticks(watcher, 1, step=3)
        self.assertEqual(self.fake.sent,
                         [("t1", "cd /work/app && claude --dangerously-skip-permissions --resume " + SID)])
        self.fake.add_session(pid=800, started_at=self.fake.clock, status_at=self.fake.clock)
        self.ticks(watcher, 2, step=3)
        self.assertEqual(self.fake.sent[1], ("t1", ar.LIMIT_SAY_BG))
        self.assertEqual(len(self.fake.sent), 2)

    def test_the_limit_menu_is_never_typed_into_and_the_session_is_ended_and_resumed(self):
        # as captured on 2.1.352: at a limit Claude Code can open "What do you want to do?";
        # the session then reports "waiting" and Herdr reports the tab blocked
        self.fake.add_session(status="waiting")
        self.fake.box["t1"] = ("dialog", "")
        self.fake.tabs["t1"]["status"] = "blocked"
        self.stop_at_limit()
        self.seed(account=B)
        watcher = self.watcher()
        self.ticks(watcher)
        self.assertEqual((self.fake.terminated, self.fake.sent, self.fake.pressed), ([500], [], []))
        self.fake.gone()
        self.ticks(watcher, 1, step=3)
        self.assertEqual(self.fake.sent,
                         [("t1", "cd /work/app && claude --dangerously-skip-permissions --resume " + SID)])

    def test_no_key_is_pressed_in_a_tab_with_a_dialog_open_even_to_check_for_a_draft(self):
        self.fake.add_session(status="waiting")
        self.fake.box["t1"] = ("ghost", "wait for the reset")   # a prompt box happens to be readable too
        self.fake.tabs["t1"]["status"] = "blocked"
        self.stop_at_limit()
        self.seed(account=B)
        self.ticks(self.watcher())
        self.assertEqual((self.fake.terminated, self.fake.sent, self.fake.pressed), ([500], [], []))

    def test_a_stopped_session_whose_prompt_stays_off_screen_is_ended_and_resumed(self):
        self.fake.add_session()                    # reports idle, yet something covers the prompt
        self.fake.box["t1"] = ("dialog", "")
        self.stop_at_limit()
        self.seed(account=B)
        watcher = self.watcher()
        self.ticks(watcher)
        self.assertEqual((self.fake.terminated, self.fake.sent), ([], []))     # it might be a passing redraw
        self.ticks(watcher, 6)                     # still covered a minute later
        self.assertEqual((self.fake.terminated, self.fake.sent, self.fake.pressed), ([500], [], []))

    def test_an_update_never_ends_a_session_whose_prompt_is_off_screen(self):
        self.fake.add_session(version="2.1.351")
        self.fake.box["t1"] = ("dialog", "")
        self.seed()
        self.ticks(self.watcher(), 40)
        self.assertEqual((self.fake.terminated, self.fake.sent, self.fake.pressed), ([], [], []))

    def test_a_resume_command_that_cannot_be_typed_is_given_up_on_and_reported(self):
        self.fake.add_session(status="shell")
        self.stop_at_limit()
        self.seed(account=B)
        watcher = self.watcher()
        self.ticks(watcher)
        self.fake.gone()
        self.fake.refuse_send = True
        self.ticks(watcher, 60, step=3)            # three minutes
        remembered = json.loads(Path(self.tmp, "state.json").read_text())["sessions"][SID]
        self.assertNotIn("op", remembered)
        self.assertEqual(len(self.fake.notes), 1)

    def test_a_session_is_not_ended_when_no_shell_would_be_left_to_resume_it(self):
        self.fake.add_session(status="shell")
        self.fake.tabs["t1"]["root_argv"] = ["claude"]
        self.stop_at_limit()
        self.seed(account=B)
        self.ticks(self.watcher(), 2)
        self.assertEqual(self.fake.terminated, [])

    def test_a_refused_restart_falls_back_to_ending_the_session(self):
        self.fake.add_session()
        self.stop_at_limit()
        self.seed(account=B)
        watcher = self.watcher()
        self.ticks(watcher)
        self.assertEqual(self.fake.sent, [("t1", "/restart")])
        self.ticks(watcher, 8)                     # two minutes pass and it never restarted
        self.fake.live_sessions[SID].update(status_at=self.fake.clock - 60)
        self.ticks(watcher, 30)                    # past the backoff
        self.assertEqual(self.fake.terminated, [500])

    # requests
    def test_a_requested_restart_delivers_the_note_and_clears_the_request(self):
        self.fake.add_session()
        self.seed()
        requests = Path(self.tmp, "requests")
        requests.mkdir()
        (requests / (SID + ".json")).write_text(json.dumps({"note": "launch the second batch", "at": NOW}))
        watcher = self.watcher()
        self.ticks(watcher)
        self.assertEqual(self.fake.sent, [("t1", "/restart")])
        self.fake.restarted()
        self.ticks(watcher, 2)
        self.assertEqual(self.fake.sent[1], ("t1", ar.REQUEST_SAY + " launch the second batch"))
        self.assertEqual(list(requests.iterdir()), [])
        self.ticks(watcher, 20)
        self.assertEqual(len(self.fake.sent), 2)


if __name__ == "__main__":
    unittest.main()
