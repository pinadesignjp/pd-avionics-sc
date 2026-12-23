"""Run recordings through the black box, as if they had been flown with it on.

    py tools/blackbox_replay.py <recording.jsonl> [more.jsonl ...] [--into FOLDER]

Default FOLDER: a "blackbox-test" folder next to the first recording, so nothing lands in the real logbook by
accident. To add old recordings to your logbook, point --into at it (%APPDATA%\\SC Telemetry\\blackbox); their
lines are marked source "recording". Recordings made at 5 frames/s give coarse landing windows (rate_hz says so).
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bridge"))
import blackbox  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("recordings", nargs="+")
    ap.add_argument("--into", default=None)
    a = ap.parse_args()
    folder = a.into or os.path.join(os.path.dirname(os.path.abspath(a.recordings[0])), "blackbox-test")
    os.makedirs(folder, exist_ok=True)
    for path in a.recordings:
        bb = blackbox.BlackBox(folder, log=print, source="recording")
        n = 0
        with open(path, encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                bb.feed(row.get("frame") or {}, float(row["t"]))
                n += 1
        bb.close()
        c = bb.counts
        print(f"{os.path.basename(path)}: {n} frames -> {c['flights']} flights, {c['landings']} landings, "
              f"{c['events']} log lines")
    print(f"black box folder: {folder}")


if __name__ == "__main__":
    main()
