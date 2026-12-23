"""Local owner cancellation. Never closes a broker position."""
import argparse
import json
from pathlib import Path
import re


def cancel(folder,signal):
    if not re.fullmatch("[a-f0-9]{64}",signal):
        raise ValueError("Use the complete signal key")
    watches=json.loads((folder/"market.live.json").read_text(encoding="utf8"))["signal_watches"]
    if not any(w["signal"]==signal and not w["done"] for w in watches):
        raise ValueError("No matching active watch")
    (folder/("cancel-"+signal)).touch()


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("signal")
    cancel(Path(__file__).resolve().parent/"replay-private",parser.parse_args().signal)
    print("Cancellation requested. Check signal_watches for owner_cancelled.")
