#!/usr/bin/env python3
"""Wrap a fact-checked meta-review draft in a forum thread that asks the paper's reviewers whether they agree.

Reads <ac_dir>/metareviews/<num>_draft.md and <num>_refine_quotes.json, and writes into the wave folder:
  <num>-metareview.md            the exact forum post: greeting, the request, the draft verbatim, sign-off
  <num>-metareview.claims.json   the claims file for the messages pipeline: the wrapper sentences as
                                 courtesy/request, and every draft sentence with its quotes
                                 (supported/partly -> fact, AC judgment -> opinion, heading -> heading)

Then run the usual pipeline (openreview-ac-messages): assemble, verify --no-factcheck, an independent
fact-check of the whole post, verify, the user's "send <id>", approve, send-plan, gate, send, log-sent.
Recipients are every reviewer who submitted a review (from the dump), in review order.

Usage (from the workspace):
  python3 -I share_draft.py --num 1234 --ac-dir ac_discussion --dump-dir forum_dump_<date> \
      --wave-dir ac_discussion/messages/wave2_<date> [--not-mentioned RID="reason" ...]
"""

import argparse
import glob
import json
import os
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "openreview-ac-sync", "scripts"))
import dumplib as dl  # noqa: E402

sys.path.insert(0, os.path.join(HERE, "..", "..", "openreview-ac-messages", "scripts"))
from truthcheck import units  # noqa: E402

SUBJECT = "Draft meta-review: do you agree?"
TEMPLATES = os.path.join(HERE, "..", "references", "share_templates")
KIND = {"supported": "fact", "partly": "fact", "AC judgment": "opinion", "heading": "heading"}
INTRO = ("Thank you for your reviews and for the discussion so far.",
         "Below is my draft meta-review for this paper, and before I finalize it I would like to know whether you agree with it.")
ASK = ("Could each of you reply here to say whether you agree with the draft, and point out anything that is inaccurate or missing?",
       "If you disagree with the recommendation, please explain why, and update your rating if your view has changed.")
ASK_OPEN = "If you have not done so yet, please also say whether you recommend acceptance or rejection, and update your rating if your view has changed."
LEAD = "Here is the draft."


def reviewers(dump_dir, ref, suffix):
    with open(os.path.join(dump_dir, f"{ref}.json"), encoding="utf-8") as f:
        data = json.load(f)
    revs = sorted((n for n in data.get("replies", []) if dl.inv_suffix(n) == suffix and dl.signer(n).startswith("Reviewer_")),
                  key=lambda n: n.get("cdate") or 0)
    return [dl.short_id(dl.signer(n)) for n in revs]


def greeting(ids):
    ids = [f"`{i}`" for i in ids]  # reviewer IDs as inline code, as in the draft (see tick_ids.py)
    return "Dear Reviewers " + (ids[0] if len(ids) == 1 else ", ".join(ids[:-1]) + " and " + ids[-1]) + ","


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--num", type=int, required=True)
    ap.add_argument("--ac-dir", required=True)
    ap.add_argument("--dump-dir", required=True)
    ap.add_argument("--wave-dir", required=True)
    ap.add_argument("--signoff", default="Your Area Chair")
    ap.add_argument("--review-suffix", default="Official_Review")
    ap.add_argument("--not-mentioned", nargs="*", default=[], help='RID="reason": unanswered author replies left out on purpose')
    ap.add_argument("--closing", help="the AC's own text between the draft and the sign-off (default: <num>_closing.md, else "
                                      "metareviews/closing.md, else references/share_templates/closing[_open].md)")
    ap.add_argument("--preamble", help="the AC's own text between the greeting and the draft (default: <num>_preamble.md, else "
                                       "metareviews/preamble.md, else references/share_templates/preamble[_open].md)")
    a = ap.parse_args()
    base = os.path.join(a.ac_dir, "metareviews", f"{a.num}")
    with open(base + "_draft.md", encoding="utf-8") as f:
        draft = f.read().strip()
    with open(base + "_refine_quotes.json", encoding="utf-8") as f:
        ev = json.load(f)
    ref = ev.get("ref") or os.path.basename(glob.glob(os.path.join(a.dump_dir, f"paper_{a.num}_*.json"))[0])[:-5]
    to = reviewers(a.dump_dir, ref, a.review_suffix)
    is_open = not any(e.get("text") == "Recommendation." for e in ev.get("audit", []))

    def pick(kind):
        """The first existing file: this paper's, the batch default, then the skill template."""
        tpl = os.path.join(TEMPLATES, f"{kind}_open.md" if is_open else f"{kind}.md")
        return next((p for p in (base + f"_{kind}.md", os.path.join(a.ac_dir, "metareviews", f"{kind}.md"), tpl)
                     if os.path.exists(p)), None)

    pre_path = a.preamble or pick("preamble")
    if pre_path:
        # the AC's own words: requests and courtesies only (the fact-checker confirms there is no factual claim)
        with open(pre_path, encoding="utf-8") as f:
            pre = "\n\n".join(x.strip() for x in f.read().strip().split("\n\n") if x.strip())
        sentences = [{"text": u, "kind": "request" if u.endswith("?") or u.startswith(("Please", "Could", "If ")) else "courtesy",
                      "support": []} for u in units(pre)]
    else:
        # a draft without a recommendation (an "Open question." paragraph instead) asks each reviewer for theirs
        ask = (ASK[0], ASK_OPEN) if not any(e.get("text") == "Recommendation." for e in ev.get("audit", [])) else ASK
        pre = " ".join(INTRO) + "\n\n" + " ".join(ask)
        sentences = [{"text": INTRO[0], "kind": "courtesy", "support": []},
                     {"text": INTRO[1], "kind": "courtesy", "support": []},
                     {"text": ask[0], "kind": "request", "support": []},
                     {"text": ask[1], "kind": "request", "support": []}]
    sentences.append({"text": LEAD, "kind": "heading", "support": []})
    close_path = a.closing or pick("closing")
    closing = ""
    if close_path:
        # a short restatement of the request after the draft: the AC's own words, requests and courtesies only
        with open(close_path, encoding="utf-8") as f:
            closing = "\n\n".join(x.strip() for x in f.read().strip().split("\n\n") if x.strip())
    body = "\n\n".join([greeting(to), pre, LEAD, draft] + ([closing] if closing else []) + [f"Thank you,\n{a.signoff}"]) + "\n"
    for e in ev.get("audit", []):
        sentences.append({"text": e["text"], "kind": KIND.get(e.get("tag"), "fact"), "support": e.get("quotes", [])})
    sentences += [{"text": u, "kind": "request", "support": []} for u in units(closing)] if closing else []
    mid = f"{a.num}-metareview"
    claims = {"id": mid, "paper": a.num, "ref": ref, "type": "thread", "channel": "forum", "to": to,
              "subject": SUBJECT, "sentences": sentences}
    nm = dict(x.split("=", 1) for x in a.not_mentioned)
    if nm:
        claims["author_replies_not_mentioned"] = nm
    os.makedirs(a.wave_dir, exist_ok=True)
    with open(os.path.join(a.wave_dir, f"{mid}.md"), "w", encoding="utf-8", newline="\n") as f:
        f.write(body)
    with open(os.path.join(a.wave_dir, f"{mid}.claims.json"), "w", encoding="utf-8") as f:
        json.dump(claims, f, indent=1, ensure_ascii=False)
    print(f"wrote {mid}: to {', '.join(to)}; {len(body)} chars")


if __name__ == "__main__":
    main()
