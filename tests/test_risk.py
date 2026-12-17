import sys
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fogmode.risk import AT_RISK, SAFE, WATCH, AlertState, assess, update

DELHI_KM = 928.2
# Dec 15: time, station, km travelled, 20939 delay, 15657 delay, expected level
NIGHT = [
    ("18:25", "Jaipur",      620.0, 25, 7, WATCH),
    ("20:24", "Alwar",       771.2, 32, 7, AT_RISK),
    ("21:10", "Rewari",      845.8,  0, 7, AT_RISK),   # one good reading: held
    ("21:32", "Kumbhawas",   852.4, 12, 7, WATCH),
    ("22:25", "Gurgaon",     897.1, 28, 7, AT_RISK),
    ("22:39", "Delhi Cantt", 914.1, 24, 7, AT_RISK),
    ("22:51", "Patelnagar",  920.8,  9, 7, AT_RISK),   # one good reading: held
    ("23:38", "Delhi Jn",    928.2, 28, 9, AT_RISK),
]


class RiskTests(unittest.TestCase):
    def test_dec_15_night(self):
        state, emails = AlertState(), []
        for clock, station, km, d1, d2, expected in NIGHT:
            now = datetime.fromisoformat(f"2026-12-15T{clock}")
            reading, _ = assess(30, d1, d2, DELHI_KM - km)
            if update(state, reading, now):
                emails.append((clock, state.level))
            self.assertEqual(state.level, expected, station)
        self.assertEqual(emails, [("18:25", WATCH), ("20:24", AT_RISK),
                                  ("21:32", WATCH), ("22:25", AT_RISK)])

    def test_very_late_train_far_away(self):
        self.assertEqual(assess(30, 120, 0, 600)[0], AT_RISK)

    def test_on_time_train(self):
        self.assertEqual(assess(30, 0, 0, 10)[0], SAFE)

    def test_stale_data_never_improves(self):
        state = AlertState(level=AT_RISK)
        for minute in (0, 30):
            update(state, SAFE, datetime(2026, 12, 15, 22, minute), stale=True)
        self.assertEqual(state.level, AT_RISK)


if __name__ == "__main__":
    unittest.main()