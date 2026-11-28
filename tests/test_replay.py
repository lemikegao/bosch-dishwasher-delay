"""Replay each recorded event stream with a fake clock and check what the script decides.

Run: python3 -m unittest discover tests   (or: uv run --python 3.12 python -m unittest discover tests)
"""
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import dishwasher_delay as dd  # noqa: E402

AUTO = "Dishcare.Dishwasher.Program.Auto2"


class ReplayTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_home = os.environ.get("BOSCH_DELAY_HOME")
        os.environ["BOSCH_DELAY_HOME"] = self.tmp.name

    def tearDown(self):
        if self.old_home is None:
            os.environ.pop("BOSCH_DELAY_HOME", None)
        else:
            os.environ["BOSCH_DELAY_HOME"] = self.old_home
        self.tmp.cleanup()

    def replay(self, name, cfg=None):
        out, _ = dd.replay(os.path.join(HERE, "fixtures", name), cfg=cfg, echo=False)
        self.assertEqual(os.listdir(self.tmp.name), [], "replay must not write to the data folder")
        lines = [l.split(" ", 2)[2] for l in out.lines]
        decisions = [l for l in lines if l.startswith("decision:")]
        put = "would PUT programs/active "
        bodies = [json.loads(l[len(put):]) for l in lines if l.startswith(put)]
        notes = [l[len("would notify: "):] for l in lines if l.startswith("would notify: ")]
        return lines, decisions, bodies, notes

    def delay_of(self, body):
        return [o["value"] for o in body["data"]["options"] if o["key"] == dd.K_DELAY]

    def test_evening_sets_delay_to_midnight(self):
        _, dec, bodies, notes = self.replay("evening-on-door-closed.sse")
        self.assertEqual(len(dec), 1)
        self.assertTrue(dec[0].startswith("decision: ok - starts 12:00 AM (Auto), 10800 s"))
        self.assertEqual(bodies[0]["data"]["key"], AUTO)
        self.assertEqual(self.delay_of(bodies[0]), [10800])  # 21:00 -> 00:00
        self.assertEqual(notes, ["Dishwasher set to start at 12:00 AM (Auto)."])

    def test_afternoon_sets_delay_to_midnight(self):
        _, dec, bodies, _ = self.replay("afternoon-on-door-closed.sse")
        self.assertEqual(len(dec), 1)
        self.assertEqual(self.delay_of(bodies[0]), [36000])  # 14:00 -> 00:00

    def test_after_midnight_starts_now(self):
        _, dec, bodies, notes = self.replay("after-midnight.sse")
        self.assertTrue(dec[0].startswith("decision: ok - starts now (Auto), 0 s"))
        self.assertEqual(self.delay_of(bodies[0]), [0])
        self.assertEqual(notes, ["Dishwasher started now (Auto)."])

    def test_pressed_start_does_nothing(self):
        _, dec, bodies, notes = self.replay("pressed-start.sse")
        self.assertEqual((dec, bodies, notes), ([], [], []))

    def test_remote_start_off_notifies_and_sends_nothing(self):
        _, dec, bodies, notes = self.replay("remote-start-off.sse")
        self.assertEqual(len(dec), 1)
        self.assertTrue(dec[0].startswith("decision: remote_off"))
        self.assertEqual(bodies, [])
        self.assertEqual(len(notes), 1)
        self.assertIn("Remote Start is off", notes[0])

    def test_door_reopened_sends_a_fresh_delay_after_closing(self):
        _, dec, bodies, _ = self.replay("door-reopened-during-delay.sse")
        self.assertEqual(len(dec), 2)
        self.assertEqual([self.delay_of(b) for b in bodies], [[10800], [10120]])

    def test_favorite_uses_base_program(self):
        _, dec, bodies, _ = self.replay("favorite-base-auto.sse")
        self.assertEqual(bodies[0]["data"]["key"], AUTO)
        self.assertTrue(dec[0].startswith("decision: ok - starts 12:00 AM (Auto)"))
        # no program-options spec in this fixture: options are carried unfiltered
        keys = [o["key"].rsplit(".", 1)[-1] for o in bodies[0]["data"]["options"]]
        self.assertEqual(keys, ["EnergySafe", "HygienePlus", "StartInRelative"])

    def test_favorite_with_unavailable_base_falls_back_to_auto(self):
        lines, dec, bodies, notes = self.replay("favorite-base-unavailable.sse")
        self.assertEqual(bodies[0]["data"]["key"], AUTO)
        self.assertTrue(any("falling back to " + AUTO in l for l in lines))
        self.assertIn("Auto, used instead of Deep clean", dec[0])
        self.assertEqual(notes, ["Dishwasher set to start at 12:00 AM (Auto, used instead of Deep clean)."])

    def test_options_filtered_against_program_spec(self):
        lines, _, bodies, _ = self.replay("favorite-option-filter.sse")
        dropped = [l for l in lines if l.startswith("options dropped")]
        self.assertEqual(len(dropped), 1)
        for part in ("EnergySafe (not offered)", 'HygienePlus="yes" (value not allowed)',
                     "HalfLoad=false (value not allowed)"):
            self.assertIn(part, dropped[0])
        self.assertEqual(bodies[0]["data"]["options"],
                         [{"key": "Dishcare.Dishwasher.Option.EcoDry", "value": True},
                          {"key": dd.K_DELAY, "value": 10800, "unit": "seconds"}])

    def test_real_auto2_spec_drops_every_panel_option(self):
        _, _, bodies, _ = self.replay("favorite-auto2-real-spec.sse")
        self.assertEqual(bodies[0]["data"]["options"], [{"key": dd.K_DELAY, "value": 10800, "unit": "seconds"}])

    def test_custom_start_time(self):
        _, dec, bodies, notes = self.replay("evening-on-door-closed.sse", cfg={"start_time": "23:30"})
        self.assertEqual(self.delay_of(bodies[0]), [9000])  # 21:00 -> 23:30
        self.assertEqual(notes, ["Dishwasher set to start at 11:30 PM (Auto)."])

    def test_parse_clock(self):
        for text, want in [("12:00 AM", "00:00"), ("11:30pm", "23:30"), ("23:30", "23:30"), ("midnight", "00:00"),
                           ("1 am", "01:00"), ("13:00 pm", None), ("soon", None)]:
            self.assertEqual(dd.parse_clock(text), want, text)


if __name__ == "__main__":
    unittest.main()
