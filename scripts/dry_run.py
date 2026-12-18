"""Replay a trip on your own computer, with no AWS. Prints every alert that would be emailed.

Usage (from the repo root):
    python scripts\\dry_run.py TRAIN1 DATE1 TRAIN2 DATE2 STATION [MCT]
Example (Dec 15 night):
    python scripts\\dry_run.py 20939 2026-12-15 15657 2026-12-15 DLI 10
"""
import contextlib
import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fogmode.handler import handle  # noqa: E402


class FakeTable:
    """Stands in for DynamoDB: keeps items in a dictionary."""
    def __init__(self, config):
        self.items = {("TRIP#demo", "CONFIG"): config}

    def get_item(self, Key):
        item = self.items.get((Key["pk"], Key["sk"]))
        return {"Item": item} if item else {}

    def put_item(self, Item):
        self.items[(Item["pk"], Item["sk"])] = Item

    def delete_item(self, Key):
        self.items.pop((Key["pk"], Key["sk"]), None)


class FakeSNS:
    """Stands in for SNS: keeps the emails so they can be printed."""
    def __init__(self):
        self.outbox = []

    def publish(self, TopicArn, Subject, Message, MessageAttributes):
        self.outbox.append((Subject, Message))


def main():
    train1, date1, train2, date2, station = sys.argv[1:6]
    config = {"pk": "TRIP#demo", "sk": "CONFIG", "train1": train1, "date1": date1,
              "train2": train2, "date2": date2, "change": station,
              "mct": int(sys.argv[6]) if len(sys.argv) > 6 else 10}
    table, sns = FakeTable(config), FakeSNS()
    env = {"DATA_MODE": "replay", "TOPIC_ARN": "local-test"}
    for _ in range(200):                      # safety limit
        with contextlib.redirect_stdout(io.StringIO()):   # hide the handler's own log line
            result = handle({"trip_id": "demo"}, env, table, sns)
        if result.get("status") == "replay finished":
            print("\n(replay finished)")
            break
        print(result["now"][5:16].replace("T", " "), result["level"], "- emailed" if result["emailed"] else "")
        while sns.outbox:
            subject, message = sns.outbox.pop(0)
            print("\n=== EMAIL ===\nSubject:", subject, "\n" + message + "\n")


if __name__ == "__main__":
    main()
