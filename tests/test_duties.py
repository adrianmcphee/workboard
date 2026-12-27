"""Standing duties: who looks after what, who stands in, and how a gap becomes somebody's work."""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from workboard import team
from workboard.team import Refused

from .test_team import Board

HOUR = 3600
SITE = {"key": "site-works", "title": "Does everything work for people now?", "what": "Open the health figures and one page.",
        "owner": "watch", "standin": "growth", "hours": 12}
PATH = {"key": "path", "title": "Where do people stop?", "what": "Read yesterday's figures.", "owner": "growth", "standin": "watch",
        "hours": 24}


class WithDuties(Board):
    extra = {"duties": [SITE, PATH], "hourly_writes": 60}
    more = {"desk": {"uid": 4, "checks": False}}

    def waits(self, who: str, what: str) -> list[dict]:
        return self.do(who, "start")["waiting_on_you"][what]

    def due(self, who: str) -> list[int]:
        return [d["id"] for d in self.waits(who, "duties_due")]

    def duty(self, id_: int) -> dict:
        return next(d for d in self.do("gate", "board")["duties"] if d["id"] == id_)

    def everyone_worked(self) -> None:
        for who in ("watch", "growth", "fix"):
            self.do(who, "start")
            self.do(who, "finish", read_up_to=0)

    def later(self, hours: float) -> None:
        """Time passes while every member's program goes on asking what waits, so nobody counts as silent."""
        for _ in range(int(hours * 4)):
            self.now += HOUR / 4
            for who in ("watch", "growth", "fix"):
                self.do(who, "start")

    def open_items(self) -> list[tuple]:
        return [(i["kind"], i["title"], i["ref"], i["offered_to"]) for i in self.do("gate", "board")["items"]]


class Doing(WithDuties):
    def test_every_member_reads_its_own_duties_and_who_does_the_rest(self) -> None:
        start = self.do("watch", "start")
        self.assertEqual([(d["title"], d["what"]) for d in start["your_duties"]], [(SITE["title"], SITE["what"])])
        self.assertEqual(start["who_does_what"], ["1. Does everything work for people now?: watch, stand-in growth (due)",
                                                  "2. Where do people stop?: growth, stand-in watch (due)"])

    def test_a_duty_is_due_at_the_start_and_again_after_its_hours(self) -> None:
        self.assertEqual(self.due("watch"), [1])
        self.do("watch", "did", duty=1, saw="Health is good; the home page opens in 1 second.")
        self.assertEqual(self.due("watch"), [])
        self.later(11.75)
        self.assertNotIn(1, self.due("watch"))
        self.later(0.25)
        self.assertIn(1, self.due("watch"))

    def test_each_time_it_is_due_reads_as_something_new(self) -> None:
        """The program that starts a member compares what waits by its text, so a returning duty must not look the same."""
        first = self.waits("watch", "duties_due")[0]["next"]
        self.do("watch", "did", duty=1, saw="All good.")
        self.later(12)
        self.assertNotEqual(self.waits("watch", "duties_due")[0]["next"], first)

    def test_what_was_seen_stays_for_the_next_one_who_looks(self) -> None:
        self.do("watch", "did", duty=1, saw="Two of nine queues are slow; item 4.")
        self.later(12)
        self.assertEqual(self.waits("watch", "duties_due")[0]["last_saw"], "Two of nine queues are slow; item 4.")
        self.assertEqual((self.duty(1)["last_by"], self.duty(1)["hours_ago"]), ("watch", 12.0))

    def test_the_owner_sees_beforehand_when_a_duty_comes_back(self) -> None:
        """So a round in the morning does what would be due at noon, and nobody has to be woken for it."""
        self.do("watch", "did", duty=1, saw="All good.")
        mine = self.do("watch", "start")["your_duties"][0]
        self.assertEqual((mine["status"], mine["due"]),
                         ("looked after", time.strftime("%Y-%m-%d %H:%M", time.localtime(self.now + 12 * HOUR))))

    def test_looking_needs_words_and_only_its_two_members_can_say_it(self) -> None:
        with self.assertRaisesRegex(Refused, "what you saw"):
            self.do("watch", "did", duty=1, saw=" ")
        with self.assertRaisesRegex(Refused, "belongs to watch, and growth stands in"):
            self.do("fix", "did", duty=1, saw="fine")

    def test_the_stand_in_gets_it_when_the_owner_did_not_look(self) -> None:
        self.assertEqual(self.due("growth"), [2])
        self.later(3)
        due = self.waits("growth", "duties_due")
        self.assertEqual([(d["id"], d.get("you_stand_in_for")) for d in due], [(1, "watch"), (2, None)])
        self.do("growth", "did", duty=1, saw="Health is good.")
        self.assertEqual(self.due("watch"), [2], "one look is enough for both; growth's own duty is late too")


class Gaps(WithDuties):
    def test_a_duty_that_nobody_did_becomes_a_gap_for_everyone_once(self) -> None:
        self.everyone_worked()
        self.do("growth", "did", duty=2, saw="Most stop at the store.")
        self.later(5.75)
        self.assertEqual(self.open_items(), [])
        self.later(1)
        self.assertEqual(self.open_items(), [("gap", "Nobody did: Does everything work for people now?", "duty:1", None)])
        for who in ("watch", "growth", "fix"):
            self.assertEqual([i["ref"] for i in self.waits(who, "nobody_has_these")], ["duty:1"], who)
            self.assertNotIn(1, self.due(who))
        self.later(30)
        self.assertEqual([i[2] for i in self.open_items()].count("duty:1"), 1)

    def test_whoever_takes_the_gap_may_do_the_duty_and_that_closes_it(self) -> None:
        self.everyone_worked()
        self.do("growth", "did", duty=2, saw="Most stop at the store.")
        self.later(6.5)
        gap = self.do("gate", "board")["items"][0]["id"]
        self.do("fix", "take", item=gap, next="look myself")
        with self.assertRaisesRegex(Refused, "fix has item"):
            self.do("growth", "take", item=gap, next="me too")
        self.do("fix", "did", duty=1, saw="The API answers and the shop shows 412 products.")
        self.assertEqual(self.closed(gap)["evidence"], "done again: The API answers and the shop shows 412 products.")
        self.assertEqual(self.duty(1)["last_by"], "fix")

    def test_a_member_that_cannot_do_it_hands_the_gap_to_the_other_and_then_to_all(self) -> None:
        gap = self.do("watch", "cannot", duty=1, because="The tool refuses my key.")["item"]
        self.assertEqual(self.open_items(), [("gap", "Watch cannot do: Does everything work for people now?", "duty:1", "growth")])
        self.assertEqual(self.due("watch"), [], "it does not come back every run")
        self.assertEqual([i["id"] for i in self.waits("growth", "offered_to_you")], [gap])
        self.assertEqual(self.waits("fix", "nobody_has_these"), [])
        self.assertEqual(self.do("growth", "cannot", duty=1, because="Mine is refused as well.")["item"], gap)
        self.assertEqual([i["id"] for i in self.waits("fix", "nobody_has_these")], [gap])
        with self.assertRaisesRegex(Refused, "belongs to watch"):
            self.do("fix", "cannot", duty=1, because="I have no figures.")

    def test_a_closed_gap_makes_the_duty_count_again(self) -> None:
        gap = self.do("watch", "cannot", duty=1, because="The tool refuses my key.")["item"]
        self.do("growth", "take", item=gap, next="ask for a key")
        self.do("growth", "done", item=gap, evidence="Adrian gave a new key; whoami answers")
        self.assertEqual(self.due("watch"), [1])

    def test_a_member_can_name_a_gap_that_no_duty_covers(self) -> None:
        gap = self.do("fix", "add", kind="gap", title="Nobody reads the store reviews", details="No duty names them.")["item"]
        self.assertEqual([i["id"] for i in self.waits("watch", "nobody_has_these")], [gap])

    def test_a_gap_says_what_to_look_at_and_how_to_close_it(self) -> None:
        self.do("watch", "cannot", duty=1, because="The tool refuses my key.")
        offered, = self.waits("growth", "offered_to_you")
        self.assertRegex(offered["details"], r"^The tool refuses my key\.\nWhat to look at: \S")
        self.assertIn('did duty=1 saw="..."', offered["next"])
        self.do("growth", "cannot", duty=1, because="Mine is refused as well.")
        gap, = self.do("gate", "board")["items"]
        self.assertIn("Growth cannot do it either: Mine is refused as well.", gap["details"])
        self.assertIn("propose ... replaces=1", gap["next"])

    def test_the_boards_own_refs_cannot_be_written_by_a_member_or_a_connector(self) -> None:
        for ref in ("duty:1", "member:watch"):
            with self.assertRaisesRegex(Refused, "the board adds those itself"):
                self.do("fix", "add", kind="chore", title="x", ref=ref)
        for prefix in ("duty", "member"):
            with self.assertRaisesRegex(Refused, "the board itself uses the prefix"):
                self.restart(members={**self.settings["members"], "mbr": {"uid": 7, "connector": prefix}})

    def test_a_team_that_is_still_being_set_up_makes_no_gaps(self) -> None:
        self.now += 72 * HOUR
        self.do("gate", "board")
        self.assertEqual(self.open_items(), [])
        self.assertEqual(self.do("gate", "board")["colleagues"]["watch"], "has not started yet")

    def test_one_member_at_work_covers_only_what_it_stands_in_for(self) -> None:
        self.do("watch", "start")
        self.do("watch", "finish", read_up_to=0)
        self.do("watch", "did", duty=1, saw="All good.")
        for _ in range(13):
            self.now += HOUR / 4
            self.do("watch", "start")
        self.assertEqual([d["you_stand_in_for"] for d in self.waits("watch", "duties_due")], ["growth"])

    def test_a_pause_or_a_stopped_box_makes_no_gaps_by_itself(self) -> None:
        self.everyone_worked()
        self.do("gate", "pause", on="yes")
        self.now += 48 * HOUR
        self.do("gate", "board")
        self.do("gate", "pause", on="no")
        self.assertEqual(self.open_items(), [], "the time of the pause does not count")
        self.now += 48 * HOUR
        self.restart()
        self.do("gate", "board")
        self.assertEqual(self.open_items(), [], "the time the box was off does not count")
        self.assertEqual(self.due("watch"), [1], "but the duty itself is due")


class Changing(WithDuties):
    NEW = {"title": "Is the website right on a phone?", "what": "Open the home page as a phone sees it.", "hours": 24,
           "why": "Posters send people there and nobody looked."}

    def test_a_new_duty_counts_from_its_owners_yes_and_the_person_hears_it(self) -> None:
        proposed = self.do("watch", "propose", owner="fix", standin="growth", **self.NEW)
        self.assertEqual(proposed, {"duty": 3, "waits_for": "fix"})
        self.assertEqual([d["id"] for d in self.do("gate", "board")["duties"]], [1, 2])
        self.assertEqual([d["why"] for d in self.waits("fix", "proposed_duties")], [self.NEW["why"]])
        self.assertEqual(self.waits("growth", "proposed_duties"), [])
        self.assertEqual(self.do("fix", "accept", duty=3), {"duty": 3, "owner": "fix", "standin": "growth"})
        self.assertEqual(self.due("fix"), [3])
        self.assertEqual(self.posts(), ["fix: Fix now looks after \"Is the website right on a phone?\", with Growth as stand-in. "
                                        "Why: Posters send people there and nobody looked."])

    def test_nobody_gives_themselves_a_duty_alone(self) -> None:
        self.assertEqual(self.do("watch", "propose", owner="watch", standin="fix", **self.NEW)["waits_for"], "fix")
        with self.assertRaisesRegex(Refused, "another member than the one who proposed it"):
            self.do("watch", "accept", duty=3)
        with self.assertRaisesRegex(Refused, "waits for fix"):
            self.do("growth", "accept", duty=3)

    def test_a_colleague_may_answer_for_one_that_stays_silent_and_then_gets_the_part(self) -> None:
        self.do("watch", "propose", owner="fix", standin="growth", **self.NEW)
        self.now += 31 * 60
        self.assertEqual(self.do("growth", "accept", duty=3), {"duty": 3, "owner": "growth", "standin": "watch"})

    def test_a_change_replaces_the_old_division_and_keeps_its_history(self) -> None:
        self.do("watch", "did", duty=1, saw="All good.")
        self.do("watch", "propose", replaces=1, owner="fix", standin="watch", title=SITE["title"], what="Look at the errors too.",
                hours=6, why="Watch has too much in the morning.")
        self.assertEqual(self.duty(1)["owner"], "watch", "the old one counts until the yes")
        with self.assertRaisesRegex(Refused, "already"):
            self.do("growth", "propose", replaces=1, owner="growth", standin="watch", title="Other", what="x", hours=6, why="y")
        self.do("fix", "accept", duty=3)
        self.assertEqual([(d["id"], d["owner"], d["last_saw"]) for d in self.do("gate", "board")["duties"]],
                         [(2, "growth", None), (3, "fix", "All good.")])
        self.restart()
        self.assertEqual([d["id"] for d in self.do("gate", "board")["duties"]], [2, 3], "a restart does not undo what the team decided")

    def test_a_better_division_closes_the_gap_it_solves(self) -> None:
        gap = self.do("watch", "cannot", duty=1, because="No access.")["item"]
        self.do("growth", "take", item=gap, next="move it to fix")
        self.do("growth", "propose", replaces=1, owner="fix", standin="growth", title=SITE["title"], what=SITE["what"], hours=12,
                why="Watch has no access.")
        self.do("fix", "accept", duty=3)
        self.assertTrue(self.closed(gap)["evidence"].startswith("duty 3 replaces it"))

    def test_declining_leaves_everything_as_it_was(self) -> None:
        self.do("watch", "propose", owner="fix", standin="growth", **self.NEW)
        self.do("fix", "decline", duty=3, reason="I cannot open pages.")
        self.assertEqual(self.waits("fix", "proposed_duties"), [])
        with self.assertRaisesRegex(Refused, "declined"):
            self.do("fix", "accept", duty=3)
        self.assertEqual(self.posts(), [])

    def test_a_proposal_that_cannot_work_is_refused(self) -> None:
        good = {"owner": "fix", "standin": "growth", **self.NEW}
        for change, why in (({"owner": "desk"}, "the owner is one of"), ({"standin": "fix"}, "another member than the owner"),
                            ({"hours": "often"}, "is a number"), ({"hours": 0}, "between 1 and"), ({"why": ""}, "why it is needed"),
                            ({"title": SITE["title"].upper()}, "already says that"),
                            ({"why": "jan@example.com wrote"}, "an email address"), ({"replaces": 9}, "there is no duty 9")):
            with self.subTest(change), self.assertRaisesRegex(Refused, why):
                self.do("watch", "propose", **{**good, **change})
        with self.assertRaisesRegex(Refused, "duties are for"):
            self.do("desk", "propose", **good)

    def test_only_the_person_ends_a_duty(self) -> None:
        with self.assertRaisesRegex(Refused, "only the relay"):
            self.do("watch", "drop_duty", duty=1)
        self.do("watch", "cannot", duty=1, because="No access.")
        self.do("gate", "drop_duty", duty=1)
        self.assertEqual([d["id"] for d in self.do("gate", "board")["duties"]], [2])
        self.assertEqual(self.open_items(), [])
        self.restart()
        self.assertEqual([d["id"] for d in self.do("gate", "board")["duties"]], [2], "a restart does not bring it back")

    def test_the_settings_can_change_and_end_a_duty(self) -> None:
        self.restart(duties=[{**SITE, "owner": "fix"}])
        self.assertEqual([(d["id"], d["owner"]) for d in self.do("gate", "board")["duties"]], [(1, "fix")])
        self.restart(duties=[SITE, PATH])
        self.assertEqual([(d["id"], d["owner"]) for d in self.do("gate", "board")["duties"]], [(1, "watch"), (2, "growth")])

    def test_settings_that_leave_a_duty_without_two_members_are_refused(self) -> None:
        for change, why in (({"owner": "desk"}, "duty site-works: the owner is one of"), ({"standin": "watch"}, "another member"),
                            ({"key": "Site Works"}, "a key of its own"), ({"hours": 9999}, "between 1 and"), ({"what": " "}, "what to look at"),
                            ({"extra": 1}, "has exactly")):
            with self.subTest(change), self.assertRaisesRegex(Refused, why):
                self.restart(duties=[{**SITE, **change}])
        with self.assertRaisesRegex(Refused, "a key of its own"):
            self.restart(duties=[SITE, SITE])


class Attendance(WithDuties):
    def test_a_member_whose_runs_fail_is_named_and_its_stand_in_steps_in_at_once(self) -> None:
        self.everyone_worked()
        self.do("watch", "did", duty=1, saw="All good.")
        self.do("growth", "did", duty=2, saw="Most stop at the store.")
        self.later(11)
        self.do("watch", "failed", why="its plan is empty")
        self.later(0.75)
        self.assertEqual(self.open_items(), [])
        self.later(0.5)
        self.assertEqual(self.open_items(), [("incident", "Watch cannot work: its plan is empty", "member:watch", "growth")])
        self.assertIn("cannot work since", self.do("fix", "start")["colleagues"]["watch"])
        self.assertRegex(self.do("gate", "board")["items"][0]["details"], r'stand-ins until it is back: "[^"]+\?"(, "[^"]+")*\.$')
        self.assertEqual(self.due("growth"), [1], "no three hours of waiting for somebody who is known to be away")
        self.do("watch", "finish", read_up_to=0)
        self.assertEqual(self.open_items(), [])

    def test_a_pause_does_not_make_anybody_absent(self) -> None:
        self.everyone_worked()
        self.do("gate", "pause", on="yes")
        self.do("watch", "failed", why="it was stopped")
        self.do("watch", "finish", read_up_to=0)
        self.now += 24 * HOUR
        self.do("gate", "board")
        self.do("gate", "pause", on="no")
        self.assertEqual(self.open_items(), [])

    def test_a_member_that_stopped_asking_is_missed_once_for_each_silence(self) -> None:
        self.everyone_worked()
        for _ in range(3):
            self.now += 15 * 60
            for who in ("growth", "fix"):
                self.do(who, "start")
        self.assertEqual(self.open_items(), [("incident", "Watch has not been heard from", "member:watch", "growth")])
        item = self.do("gate", "board")["items"][0]["id"]
        self.do("growth", "take", item=item, next="tell adrian")
        self.do("growth", "done", item=item, evidence="Adrian switched it off himself")
        self.now += 15 * 60
        self.do("fix", "start")
        self.do("growth", "start")
        self.assertEqual(self.open_items(), [], "the same silence is not reported again")
        self.do("watch", "start")
        self.now += 45 * 60
        self.do("fix", "start")
        self.assertEqual([i[2] for i in self.open_items() if i[1].startswith("Watch")], ["member:watch"], "a new silence is")

    def test_when_nobody_can_work_the_board_tells_the_person_once(self) -> None:
        self.everyone_worked()
        for who in ("watch", "growth", "fix"):
            self.do(who, "failed", why="its plan is empty")
        self.later(3)
        self.assertEqual(self.posts(), ["board: Nobody on the team can work now. Watch cannot work: its plan is empty. "
                                        "Nobody looks after anything until this is solved."])
        self.do("growth", "finish", read_up_to=0)
        self.do("growth", "failed", why="its plan is empty")
        self.later(1.25)
        self.assertEqual(len(self.posts()), 2, "it worked in between, so this is news again")

    def test_the_item_goes_to_a_colleague_who_can_work(self) -> None:
        self.everyone_worked()
        for who in ("watch", "growth"):
            self.do(who, "failed", why="its plan is empty")
        self.later(1.25)
        self.assertEqual({i[3] for i in self.open_items()}, {"fix"})
        self.assertEqual(self.posts(), [])

    def test_a_script_account_and_the_relay_are_never_absent(self) -> None:
        self.do("desk", "start")
        self.do("desk", "finish", read_up_to=0)
        with self.assertRaisesRegex(Refused, "have runs that can fail"):
            self.do("desk", "failed", why="x")
        self.everyone_worked()
        self.later(5)
        self.assertEqual([i for i in self.open_items() if "esk" in i[1]], [])
        self.assertEqual(sorted(self.do("gate", "board")["colleagues"]), ["fix", "growth", "watch"])


class OlderBoard(unittest.TestCase):
    def test_a_board_from_before_duties_gains_them_at_the_next_start(self) -> None:
        from .test_team import OLD_SCHEMA
        import sqlite3
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "team.db"
            old = sqlite3.connect(path)
            old.executescript(OLD_SCHEMA)
            old.close()
            board = team.Team(path, {"members": {"watch": {"uid": 1}, "growth": {"uid": 2}}, "duties": [SITE]}, clock=time.time)
            self.assertEqual([d["title"] for d in board.handle("watch", "start", {})["your_duties"]], [SITE["title"]])
            board.verify_log()
            board.db.close()
