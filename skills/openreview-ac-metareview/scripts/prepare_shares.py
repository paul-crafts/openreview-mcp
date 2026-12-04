#!/usr/bin/env python3
"""Build and mechanically check the forum posts that share meta-review drafts with the reviewers, in one go.

For each paper with a draft (or the --nums given):
  1. check_draft.py on the draft (format, length, one evidence entry per sentence, no ; : -- outside quotes);
  2. verify_quotes.py on its evidence file (every quote verbatim, attributed, on the stated PDF page);
  3. share_draft.py: greeting, preamble, the draft, closing, sign-off (call-to-action texts: see
     references/share_templates/README.md), with author replies that are thanks only recorded as
     author_replies_not_mentioned (the fact-checker must confirm each one);
then messages.py assemble and verify --no-factcheck on the whole wave.

What is left after it passes: the independent fact-check (references/factcheck_shared_draft.md), verify, the
AC's review on the page, and sending (openreview-ac-messages step 5).

Usage (from the workspace):
  python3 -I prepare_shares.py --ac-dir ac_discussion --dump-dir forum_dump_<date> \
      --wave-dir ac_discussion/messages/wave<k>_<date> [--nums 1234 5678] [--no-auto-thanks]
"""

import argparse
import glob
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
SKILLS = os.path.join(HERE, "..", "..")
MS = os.path.join(SKILLS, "openreview-ac-messages", "scripts")
D = os.path.join(SKILLS, "openreview-ac-dossier", "scripts")
sys.path.insert(0, os.path.join(SKILLS, "openreview-ac-sync", "scripts"))
import dumplib as dl  # noqa: E402

# a thank-you note, optionally after a short title and "Dear Reviewer X,"; never one that promises new work
THANKS = re.compile(r"^\W*(?:[\w-]+\s+){0,6}?(?:dear\s+reviewer\s+\w+,?\s+)?(a\s+)?(big\s+|many\s+)?thank", re.I)
PROMISE = re.compile(r"\bwill\s+(include|add|run|conduct|provide|train|evaluate|release)\b|\b(new|additional|further)\s+(experiment|result|analys)", re.I)


def run(args):
    r = subprocess.run([sys.executable, "-I", *args], capture_output=True, text=True)
    return r.returncode, (r.stdout + r.stderr).strip()


def thanks_only(dump_dir, ref, max_words=120):
    """{reviewer: "thanks-only"} for unanswered author replies that are a short thank-you note."""
    with open(os.path.join(dump_dir, f"{ref}.json"), encoding="utf-8") as f:
        data = json.load(f)
    out = {}
    for rid, notes in dl.unanswered_author_replies(data).items():
        texts = [re.sub(r"\s+", " ", " ".join(dl.note_strings(n))).strip() for n in notes]
        if texts and all(len(t.split()) <= max_words and THANKS.search(t) and not PROMISE.search(t) for t in texts):
            out[rid] = "thanks-only"
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ac-dir", required=True)
    ap.add_argument("--dump-dir", required=True)
    ap.add_argument("--wave-dir", required=True)
    ap.add_argument("--pdf-text-dir", help="default: <ac-dir>/pdf_text")
    ap.add_argument("--nums", nargs="*", help="default: every metareviews/<num>_draft.md")
    ap.add_argument("--no-auto-thanks", action="store_true", help="do not record thank-you-only author replies")
    a = ap.parse_args()
    pdf = a.pdf_text_dir or os.path.join(a.ac_dir, "pdf_text")
    mr = os.path.join(a.ac_dir, "metareviews")
    nums = a.nums or sorted((os.path.basename(p).split("_")[0] for p in glob.glob(os.path.join(mr, "*_draft.md"))), key=int)
    bad = 0
    for n in nums:
        draft = os.path.join(mr, f"{n}_draft.md")
        ev = os.path.join(mr, f"{n}_refine_quotes.json")
        c1, o1 = run([os.path.join(HERE, "check_draft.py"), draft])
        c2, o2 = run([os.path.join(D, "verify_quotes.py"), "--dump-dir", a.dump_dir, "--pdf-text-dir", pdf, ev])
        with open(ev, encoding="utf-8") as f:
            ref = json.load(f)["ref"]
        nm = {} if a.no_auto_thanks else thanks_only(a.dump_dir, ref)
        c3, o3 = run([os.path.join(HERE, "share_draft.py"), "--num", n, "--ac-dir", a.ac_dir, "--dump-dir", a.dump_dir,
                      "--wave-dir", a.wave_dir, *(["--not-mentioned", *[f"{k}={v}" for k, v in nm.items()]] if nm else [])])
        ok = not (c1 or c2 or c3)
        bad += not ok
        print(f"{'OK  ' if ok else 'FAIL'} {n}: {o1.splitlines()[-1]} | {o2.splitlines()[-1]} | {o3.splitlines()[-1]}"
              + (f" | thanks-only replies recorded for {', '.join(nm)} (the fact-checker confirms)" if nm else ""))
        for o in (o1, o2, o3):
            for ln in o.splitlines():
                if ln.startswith(("PROBLEM", "FAIL")):
                    print("     ", ln)
    wave_json = a.wave_dir.rstrip("/") + ".json"
    stem = os.path.basename(a.wave_dir.rstrip("/"))
    m = re.match(r"wave(\d+)_(.+)$", stem)
    run([os.path.join(MS, "messages.py"), "assemble", wave_json, "--wave", m.group(1) if m else "1",
         "--date", m.group(2) if m else "", "--dump-dir", a.dump_dir])
    c, o = run([os.path.join(MS, "messages.py"), "verify", wave_json, "--no-factcheck", "--no-author-replies",
                "--dump-dir", a.dump_dir, "--pdf-text-dir", pdf, "--dossiers", a.ac_dir])
    print("\n".join(ln for ln in o.splitlines() if not ln.startswith("PASS")) or o.splitlines()[-1])
    sys.exit(1 if bad or c else 0)


if __name__ == "__main__":
    main()
