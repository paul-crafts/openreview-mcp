#!/usr/bin/env python3
"""After sending: check that every posted forum note matches the verified text, word for word.

Reads the "sent" events of a wave's ledger (written by `messages.py log-sent`), finds each note in a fresh dump,
and compares the posted comment with the wave's verified body. Also flags notes whose readers include Authors,
and notes that cannot be found. Emails are skipped (they are not in the forum).

Usage (from the workspace, after a fresh dump):
  python3 -I check_posted.py ac_discussion/messages/wave<k>_<date>.json --dump-dir forum_dump_<date>
"""

import argparse
import glob
import json
import os
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import truthcheck as tc  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("wave_json")
    ap.add_argument("--dump-dir", required=True)
    a = ap.parse_args()
    with open(a.wave_json, encoding="utf-8") as f:
        wave = json.load(f)
    msgs = {m["id"]: m for m in wave.get("messages", [])}
    sent = {}
    led = tc.ledger_path(a.wave_json)
    if os.path.exists(led):
        with open(led, encoding="utf-8") as f:
            for ln in f:
                e = json.loads(ln)
                if e.get("event") == "sent" and e.get("id") in msgs and e.get("note_id"):
                    sent[e["id"]] = e["note_id"]
    notes = {}
    for p in glob.glob(os.path.join(a.dump_dir, "*.json")):
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        for n in data.get("replies", []) if isinstance(data, dict) else []:
            notes[n.get("id")] = n
    bad = 0
    for mid, nid in sorted(sent.items()):
        m = msgs[mid]
        if m.get("channel") != "forum":
            continue
        n = notes.get(nid)
        if n is None:
            print(f"MISSING  {mid}: note {nid} not in {a.dump_dir}")
            bad += 1
            continue
        posted = ((n.get("content") or {}).get("comment") or {}).get("value", "")
        same = tc.norm(posted) == tc.norm(m.get("body", ""))
        authors = any("authors" in r.lower() for r in n.get("readers", []))
        status = "OK" if same and not authors else "MISMATCH" if not same else "AUTHORS"
        bad += status != "OK"
        print(f"{status:8} {mid}: note {nid}, signed {n.get('signatures', ['?'])[0].split('/')[-1]}, "
              f"readers {', '.join(r.split('/')[-1] for r in n.get('readers', []))}"
              + ("" if same else " (posted text differs from the verified text: if it was posted by hand, note it in sent_log.md)"))
    if not sent:
        print("no sent forum messages in this wave's ledger")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
