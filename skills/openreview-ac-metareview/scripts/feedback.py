#!/usr/bin/env python3
"""Show the AC's feedback on meta-review drafts (written by openreview-ac-sync/scripts/review_server.py).

For each draft `metareviews/<num>_draft.md` that has feedback, print the latest verdict, comment and the AC's
edit as a diff against the draft. The edit itself lives in `metareviews/<num>_draft.edited.md`; the draft is
never touched by the server. Apply the edit to the draft, re-audit and re-fact-check, then mark it addressed.

Usage (from the workspace):
  python3 -I feedback.py --ac-dir ac_discussion
  python3 -I feedback.py --ac-dir ac_discussion --resolve meta-1234 --note "applied the edit to paragraph 3"
"""

import argparse
import datetime as dt
import difflib
import glob
import json
import os
import re


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ac-dir", required=True)
    ap.add_argument("--resolve", help="meta-<num>: record that the assistant addressed the feedback")
    ap.add_argument("--note", default="")
    a = ap.parse_args()
    fb = os.path.join(a.ac_dir, "messages", "feedback.jsonl")
    if a.resolve:
        if not re.fullmatch(r"(meta|final)-\d+", a.resolve):
            raise SystemExit("--resolve takes meta-<num> or final-<num>")
        with open(fb, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "id": a.resolve,
                                "status": "addressed", "comment": a.note or None, "by": "assistant"}) + "\n")
        print(f"marked {a.resolve} addressed")
        return
    latest = {}
    if os.path.exists(fb):
        with open(fb, encoding="utf-8") as f:
            for ln in f:
                try:
                    e = json.loads(ln)
                except json.JSONDecodeError:
                    continue
                if str(e.get("id", "")).startswith(("meta-", "final-")):
                    latest[e["id"]] = e
    n = 0
    drafts = sorted(glob.glob(os.path.join(a.ac_dir, "metareviews", "*_draft.md")))
    drafts += sorted(glob.glob(os.path.join(a.ac_dir, "metareviews", "final", "*_draft.md")))
    for p in drafts:
        num = os.path.basename(p).split("_")[0]
        kind = "final" if os.sep + "final" + os.sep in p else "meta"
        e, ed = latest.get(f"{kind}-{num}"), p[:-len("_draft.md")] + "_draft.edited.md"
        pe = p[:-len("_draft.md")] + "_preamble.edited.md"
        ce = p[:-len("_draft.md")] + "_closing.edited.md"
        if not e and not os.path.exists(ed) and not os.path.exists(pe) and not os.path.exists(ce):
            continue
        n += 1
        print(f"== {kind}-{num}: {(e or {}).get('status', '-')} ({(e or {}).get('by', '-')}, {(e or {}).get('ts', '')})")
        if e and e.get("comment"):
            print(f"   comment: {e['comment']}")
        if os.path.exists(ed):
            with open(p, encoding="utf-8") as f1, open(ed, encoding="utf-8") as f2:
                old, new = f1.read().rstrip().splitlines(), f2.read().rstrip().splitlines()
            print(f"   edited text in {os.path.relpath(ed)}:")
            for ln in list(difflib.unified_diff(old, new, "draft", "edited", lineterm="", n=0))[2:]:
                print("     " + ln)
        if os.path.exists(pe):
            post = glob.glob(os.path.join(a.ac_dir, "messages", "wave*", f"{num}-metareview.md"))
            cur = ""
            if post:
                with open(sorted(post)[-1], encoding="utf-8") as f:
                    parts = [x.strip() for x in f.read().split("\n\n")]
                lead = next((x for x in ("Here is the draft.", "Here is the draft:") if x in parts), None)
                cur = "\n\n".join(parts[1:parts.index(lead)]) if lead else ""
            with open(pe, encoding="utf-8") as f:
                new = f.read().rstrip().splitlines()
            print(f"   edited preamble in {os.path.relpath(pe)} (save it as {num}_preamble.md, then re-run share_draft.py):")
            for ln in list(difflib.unified_diff(cur.splitlines(), new, "post", "edited", lineterm="", n=0))[2:]:
                print("     " + ln)
        if os.path.exists(ce):
            with open(ce, encoding="utf-8") as f:
                print(f"   edited closing in {os.path.relpath(ce)} (save it as {num}_closing.md, then re-run share_draft.py):")
                for ln in f.read().rstrip().splitlines():
                    print("     + " + ln)
    if not n:
        print("no feedback on meta-review drafts yet")


if __name__ == "__main__":
    main()
