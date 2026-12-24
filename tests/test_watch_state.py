"""The rules of docs/progress.md against the shared examples, plus made-up histories in random order."""
import copy
import itertools
import json
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import watch_state as ws  # noqa: E402

VECTORS = json.loads((Path(__file__).parent / "progress-vectors.json").read_text("utf-8"))


def play(events):
    doc = ws.blank()
    for e in copy.deepcopy(events):
        ws.apply(doc, {"ended": False, **e})
    return doc


def outcome(doc, units):
    return {"watched": [u for u in units if ws.watched(doc, u)], "place": {u: p for u in units if (p := ws.place(doc, u)[0])},
            "up": ws.up_next(doc, units), "hidden": ws.hidden(doc)}


class Vectors(unittest.TestCase):
    def test_cases(self):
        for case in VECTORS["cases"]:
            units = case.get("units") or VECTORS["units"]
            want = {"hidden": False, **case["expect"]}
            lengths = want.pop("length", {})
            events = case["events"]
            orders = [events, [e for e in events for _ in (0, 1)]]
            if case.get("any_order"):
                orders += [list(p) for p in itertools.permutations(events)] + [list(p) for p in itertools.permutations(events * 2)][:200]
            for order in orders:
                with self.subTest(case["name"], order=[(e["do"], e["at"]) for e in order]):
                    doc = play(order)
                    self.assertEqual(outcome(doc, units), want)
                    self.assertEqual({u: ws.place(doc, u)[1] for u in lengths}, lengths)


class Histories(unittest.TestCase):
    def history(self, rng):
        """What one person did on two devices: every event has its own time; a sitting is one unit opened once, and
        its numbers follow time."""
        events, now = [], {}
        for i in range(rng.randint(2, 12)):
            at, unit, device = (i + 1) * 10000, rng.choice("12345"), rng.choice(["phone", "tv"])
            if device not in now or now[device][0] != unit:
                now[device] = [unit, f"{device}{i}", 0]
            now[device][2] += 1
            _, sid, n = now[device]
            do = rng.choice(["open", "play", "play", "play", "seen", "unseen", "hide"])
            e = {"do": do, "at": at}
            if do in ("open", "play"):
                e.update(unit=unit, sid=sid, n=n)
            if do == "play":
                e.update(t=rng.choice([10, 100, 500, 1500, 2300]), d=2400)
            if do in ("seen", "unseen"):
                e["units"] = [unit]
            events.append(e)
        return events

    def test_marks_and_the_last_unit_do_not_depend_on_the_order(self):
        rng = random.Random(7)
        for _ in range(3000):
            events = self.history(rng)
            late = events + rng.sample(events, len(events) // 2)
            rng.shuffle(late)
            a, b = play(events), play(late)
            self.assertEqual(set(a["seen"]), set(b["seen"]), events)
            for doc in (a, b):   # with two devices playing at once, when a sitting counts as begun can differ
                (doc["last"] or {}).pop("since", None)
            self.assertEqual((a["last"], a["at"], a["hidden"]), (b["last"], b["at"], b["hidden"]), events)
            self.assertEqual({k: p["t"] for k, p in a["pos"].items()}, {k: p["t"] for k, p in b["pos"].items()}, events)

    def test_a_retry_changes_nothing(self):
        rng = random.Random(8)
        for _ in range(3000):
            events = self.history(rng)
            doc = play(events)
            before = outcome(doc, "12345")
            for e in events:
                ws.apply(doc, {"ended": False, **e})
            self.assertEqual(outcome(doc, "12345"), before, events)

    def test_there_and_back_through_the_old_document(self):
        """to_old, then the old version unchanged, then adopt_old: nothing moves."""
        rng = random.Random(9)
        for _ in range(2000):
            events = [{**e, **({"unit": "1:" + e["unit"]} if "unit" in e else {}),
                       **({"units": ["1:" + u for u in e["units"]]} if "units" in e else {})} for e in self.history(rng)]
            doc = play(events)
            before = copy.deepcopy(doc)
            ws.adopt_old(doc, {"type": "series", **ws.to_old(doc)})
            units = [f"1:{n}" for n in range(1, 6)]
            self.assertEqual(outcome(doc, units), outcome(before, units), events)


class Old(unittest.TestCase):
    UNITS = [f"1:{n}" for n in range(1, 6)]

    def test_import(self):
        old = {"type": "series", "s": 1, "e": 3, "t": 700, "d": 2400, "at": 500, "seen": {"1:1": 100, "1:2": 200}, "hidden": False}
        self.assertEqual(outcome(ws.adopt_old(ws.blank(), old), self.UNITS),
                         {"watched": ["1:1", "1:2"], "place": {"1:3": 700}, "up": "1:3", "hidden": False})

    def test_import_finished_and_hidden(self):
        old = {"type": "movie", "s": 0, "e": 0, "t": 0, "d": 6000, "at": 500, "seen": {"movie": 500}, "hidden": True}
        self.assertEqual(outcome(ws.adopt_old(ws.blank(), old), ["movie"]),
                         {"watched": ["movie"], "place": {}, "up": None, "hidden": True})

    def test_import_a_film_only_ticked(self):
        old = {"type": "movie", "t": 0, "d": 0, "at": 500, "seen": {"movie": 500}, "hidden": False}
        doc = ws.adopt_old(ws.blank(), old)
        self.assertIsNone(doc["last"])
        self.assertTrue(ws.watched(doc, "movie"))

    def doc(self):
        return play([{"do": "seen", "units": ["1:1", "1:2"], "at": 100_500},
                     {"do": "play", "unit": "1:3", "t": 700, "d": 2400, "at": 200_500, "sid": "tv", "n": 1}])

    def after(self, **change):
        doc = self.doc()
        old = {"type": "series", **ws.to_old(doc)}
        old["seen"] = dict(old["seen"])
        return doc, old

    def test_old_version_played_on(self):
        doc, old = self.after()
        old.update(t=1500, at=300)
        self.assertEqual(outcome(ws.adopt_old(doc, old), self.UNITS)["place"], {"1:3": 1500})

    def test_old_version_played_on_within_the_same_second(self):
        doc, old = self.after()
        old.update(t=705)
        self.assertEqual(outcome(ws.adopt_old(doc, old), self.UNITS)["place"], {"1:3": 705})

    def test_old_version_finished_it(self):
        doc, old = self.after()
        old.update(t=0, at=300)
        old["seen"]["1:3"] = 300
        self.assertEqual(outcome(ws.adopt_old(doc, old), self.UNITS),
                         {"watched": ["1:1", "1:2", "1:3"], "place": {}, "up": "1:4", "hidden": False})

    def test_old_version_ticked_and_unticked(self):
        doc, old = self.after()
        old["seen"]["1:5"] = 300
        del old["seen"]["1:1"]
        old.update(s=1, e=5, t=0, d=0, at=300)   # the old version moved to the ticked episode
        self.assertEqual(outcome(ws.adopt_old(doc, old), self.UNITS),
                         {"watched": ["1:2", "1:5"], "place": {"1:3": 700}, "up": "1:3", "hidden": False})

    def test_an_old_look_back_does_not_start_a_new_round(self):
        """The old version kept offering the next new episode after one watched before was opened again."""
        old = {"type": "series", "s": 1, "e": 2, "t": 180, "d": 2400, "at": 900,
               "seen": {f"1:{n}": 100 * n for n in range(1, 5)}, "hidden": False}
        self.assertEqual(outcome(ws.adopt_old(ws.blank(), old), self.UNITS)["up"], "1:5")

    def test_old_version_hid_it(self):
        doc, old = self.after()
        old["hidden"] = True
        self.assertTrue(ws.hidden(ws.adopt_old(doc, old)))


if __name__ == "__main__":
    unittest.main()
