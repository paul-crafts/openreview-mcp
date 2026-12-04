#!/usr/bin/env python3
"""Wrap reviewer IDs in backticks (`Rv1a`) in a meta-review draft and its evidence file, outside quotations.

The AC's style for forum posts and meta-reviews: every reviewer ID is inline code, so it stands out in plain
ASCII markdown. IDs inside double-quoted spans are left alone (quotes stay verbatim), and IDs already in
backticks are not wrapped twice. Each audit sentence is transformed once and replaced in the draft, so the
draft and its evidence stay identical sentence by sentence.

Usage (from the workspace):
  python3 -I tick_ids.py --num 1234 --ac-dir ac_discussion --dump-dir forum_dump_<date>
"""

import argparse
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
from share_draft import reviewers  # noqa: E402


def tick_ids(text, ids):
    """`ID` for each whole-word reviewer ID outside double quotes and outside existing backticks."""
    if not ids:
        return text
    pat = re.compile(r"(?<![`\w])(" + "|".join(map(re.escape, sorted(ids, key=len, reverse=True))) + r")(?![`\w])")
    out, inq = [], False
    for seg in re.split(r'(")', text):
        if seg == '"':
            inq = not inq
            out.append(seg)
        else:
            out.append(seg if inq else pat.sub(r"`\1`", seg))
    return "".join(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--num", type=int, required=True)
    ap.add_argument("--ac-dir", required=True)
    ap.add_argument("--dump-dir", required=True)
    ap.add_argument("--review-suffix", default="Official_Review")
    a = ap.parse_args()
    base = os.path.join(a.ac_dir, "metareviews", str(a.num))
    with open(base + "_draft.md", encoding="utf-8") as f:
        draft = f.read()
    with open(base + "_refine_quotes.json", encoding="utf-8") as f:
        ev = json.load(f)
    ids = reviewers(a.dump_dir, ev["ref"], a.review_suffix)
    n = 0
    for e in ev.get("audit", []):
        new = tick_ids(e["text"], ids)
        if new != e["text"]:
            if draft.count(e["text"]) != 1:
                raise SystemExit(f"sentence not found exactly once in the draft: {e['text'][:80]!r}")
            draft = draft.replace(e["text"], new)
            e["text"] = new
            n += 1
    with open(base + "_draft.md", "w", encoding="ascii", newline="\n") as f:
        f.write(draft)
    with open(base + "_refine_quotes.json", "w", encoding="utf-8") as f:
        json.dump(ev, f, indent=1, ensure_ascii=False)
    print(f"{a.num}: ticked reviewer IDs in {n} sentences ({', '.join(ids)})")


if __name__ == "__main__":
    main()
