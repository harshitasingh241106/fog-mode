import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from fogmode.replay import ReplaySource, Run, common_stations, list_runs, sample_path
from fogmode.risk import AT_RISK, WATCH, AlertState, assess, update

DATA = ROOT / "data" / "samples"


def dec15_source():
    return ReplaySource(Run(sample_path(DATA, "20939", "2026-12-15")),
                        Run(sample_path(DATA, "15657", "2026-12-15")), "DLI")


class ReplayTests(unittest.TestCase):
    def test_every_sample_file_loads(self):
        """Works for any file added to data/samples, old or new."""
        runs = list_runs(DATA)
        self.assertGreaterEqual(len(runs), 3)
        for train, day in runs:
            run = Run(sample_path(DATA, train, day))
            obs = run.observations(run.stops[-1]["stationCode"])
            self.assertEqual(obs, sorted(obs, key=lambda o: o.time))

    def test_gap_and_distance_come_from_the_files(self):
        src = dec15_source()
        self.assertEqual(src.scheduled_gap, 30)
        self.assertEqual(src.total_km, 928.2)

    def test_delhi_is_a_change_option(self):
        run1 = Run(sample_path(DATA, "20939", "2026-12-15"))
        run2 = Run(sample_path(DATA, "15657", "2026-12-15"))
        self.assertIn(("DLI", "Delhi Jn", 30), common_stations(run1, run2))

    def test_replay_does_not_peek(self):
        src = dec15_source()
        ist = src.obs[0].time.tzinfo
        at = lambda h, m, s=0: datetime(2026, 12, 15, h, m, s, tzinfo=ist)
        self.assertIsNone(src.read(at(8, 0)))
        before = src.read(at(23, 30))
        self.assertFalse(before["arrived"])
        arrived = src.read(at(23, 39))
        self.assertTrue(arrived["arrived"])
        self.assertEqual(arrived["d1"], 28)
        self.assertEqual(src.read(at(23, 45))["d2"], 7)       # train 2 not gone yet
        self.assertEqual(src.read(at(23, 50))["d2"], 9)       # left at 23:49:02, +9

    def test_dec_15_replay_every_15_minutes(self):
        src = dec15_source()
        ist = src.obs[0].time.tzinfo
        now = datetime(2026, 12, 15, 8, 50, tzinfo=ist)
        state, emails, last_seen = AlertState(), [], None
        while now <= datetime(2026, 12, 15, 23, 59, tzinfo=ist):
            reading = src.read(now)
            # Only a NEW sighting counts as a reading; the same one seen twice
            # must not count as "two better readings in a row".
            if reading and reading["seen_at"] != last_seen:
                last_seen = reading["seen_at"]
                level, _ = assess(src.scheduled_gap, reading["d1"],
                                  reading["d2"], reading["remaining_km"])
                if update(state, level, now):
                    emails.append(state.level)
            now += timedelta(minutes=15)
        self.assertEqual(emails, [WATCH, AT_RISK, WATCH, AT_RISK])


if __name__ == "__main__":
    unittest.main()
