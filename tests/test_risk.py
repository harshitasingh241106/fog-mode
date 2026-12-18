import sys
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fogmode.risk import AT_RISK, SAFE, WATCH, AlertState, assess, update

# Made-up readings, not tied to any recorded train.
# (clock, delay of train 1, km still to go). Scheduled gap 30 min, train 2 +7.
DAY = [
    ("10:00", 5, 600),    # far out, thin margin       -> WATCH   (email)
    ("12:00", 40, 300),   # very late but far away     -> still WATCH
    ("13:00", 40, 200),   # close enough to be sure    -> AT RISK (email)
    ("13:30", 0, 150),    # one good reading           -> held at AT RISK
    ("14:00", 10, 100),   # second good reading        -> WATCH   (email)
    ("14:10", 45, 80),    # worse again, send at once  -> AT RISK (email)
]


class RiskTests(unittest.TestCase):
    def test_alert_levels_and_spacing(self):
        state, emails = AlertState(), []
        for clock, delay, km in DAY:
            now = datetime.fromisoformat(f"2026-12-18T{clock}")
            level, _ = assess(30, delay, 7, km)
            if update(state, level, now):
                emails.append((clock, state.level))
        self.assertEqual(emails, [("10:00", WATCH), ("13:00", AT_RISK),
                                  ("14:00", WATCH), ("14:10", AT_RISK)])

    def test_very_late_train_far_away(self):
        self.assertEqual(assess(30, 120, 0, 600)[0], AT_RISK)

    def test_on_time_train(self):
        self.assertEqual(assess(30, 0, 0, 10)[0], SAFE)

    def test_stale_data_never_improves(self):
        state = AlertState(level=AT_RISK)
        for minute in (0, 30):
            update(state, SAFE, datetime(2026, 12, 18, 22, minute), stale=True)
        self.assertEqual(state.level, AT_RISK)


if __name__ == "__main__":
    unittest.main()
