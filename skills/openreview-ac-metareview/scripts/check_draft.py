#!/usr/bin/env python3
"""Mechanical checks of a meta-review draft and its evidence file, run before the fact-check.

Files (in <ws>/ac_discussion/metareviews/):
  <num>_draft.md            the draft text (plain ASCII markdown, pasted as is into the meta-review form)
  <num>_refine_quotes.json  {"ref": "<dump stem>", "audit": [{"sentence": n, "text": "<sentence, exactly as in
                            the draft>", "tag": "supported|partly|AC judgment|heading", "quotes": [Q, ...]}]}

Checks:
  - ASCII only; section labels in bold (**Summary of the paper.**), no other bold; no headings, tables, code
    fences, HTML or numbered lists (use "- " items);
  - no semicolons, colons or double dashes outside quotes (the AC's style: short, simple sentences);
  - length <= --max-chars (leave room for the forum post that shares the draft with the reviewers);
  - every sentence, split exactly as the messages pipeline splits it, has an audit entry with the same text,
    and every audit entry is in the draft;
  - "supported" and "partly" entries have quotes; "heading" entries are paragraph labels only (at most 6 words);
  - every double-quoted span of 12 or more characters in a sentence matches one of that sentence's quotes.

Quote verbatim-ness and attribution are checked separately by verify_quotes.py. Exit status 1 on any problem.

Usage: python3 -I check_draft.py <ws>/ac_discussion/metareviews/<num>_draft.md [--max-chars 4400]
"""

import argparse
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "openreview-ac-messages", "scripts"))
from truthcheck import QSPAN, fold_ascii, units, ws  # noqa: E402

TAGS = ("supported", "partly", "AC judgment", "heading")


def check(draft_path, max_chars):
    probs = []
    with open(draft_path, encoding="utf-8") as f:
        body = f.read()
    audit_path = draft_path[:-len("_draft.md")] + "_refine_quotes.json"
    if not os.path.exists(audit_path):
        return [f"missing {os.path.basename(audit_path)}"], body
    with open(audit_path, encoding="utf-8") as f:
        audit = json.load(f).get("audit", [])
    bad = sorted({ch for ch in body if ord(ch) > 127})
    if bad:
        probs.append(f"non-ASCII characters {bad}: use straight quotes, '-' and '+/-'")
    if len(body) > max_chars:
        probs.append(f"{len(body)} characters > {max_chars}")
    heads = {a.get("text", "") for a in audit if a.get("tag") == "heading"}
    for span in re.findall(r"\*\*([^*\n]+)\*\*", body):
        if span not in heads:
            probs.append(f"bold on {span[:40]!r}: bold only the section labels")
    if "__" in body or re.sub(r"\*\*[^*\n]+\*\*", "", body).count("*"):
        probs.append("stray emphasis markup: only **Label.** section labels may be bold")
    for h in heads:
        if not re.search(r"(^|\n)(- )?\*\*" + re.escape(h) + r"\*\*", body):
            probs.append(f"section label not in bold at the start of its paragraph or item: {h!r}")
    if re.search(r"^\s*#", body, re.M) or re.search(r"^\s*\|.*\|\s*$", body, re.M) or "```" in body:
        probs.append("heading, table or code fence: use plain paragraphs and '- ' items")
    if re.search(r"^\s*\d+[.)]\s", body, re.M):
        probs.append("numbered list: use '- ' items (a leading '1.' is split off as its own sentence)")
    if re.search(r"</?[A-Za-z][^>]*>", body):
        probs.append("HTML tag")
    for hit in re.finditer(r";|:|--", re.sub(r'"[^"\n]*"', '""', body)):
        probs.append(f"'{hit.group(0)}' outside quotes: use a period or a joining word such as ', and' instead")
    texts = [ws(a.get("text", "")) for a in audit]
    for u in units(body):
        if ws(u) not in texts:
            probs.append(f"sentence without an audit entry (copy it exactly): {u[:90]!r}")
    bws = ws(body)
    for a in audit:
        t, tag, qs = a.get("text", ""), a.get("tag"), a.get("quotes", [])
        if tag not in TAGS:
            probs.append(f"unknown tag {tag!r} on {t[:60]!r} (use {', '.join(TAGS)})")
        if ws(t) not in bws:
            probs.append(f"audit entry not found in the draft: {t[:80]!r}")
        if tag in ("supported", "partly") and not qs:
            probs.append(f"{tag} sentence without quotes: {t[:80]!r}")
        if tag == "heading" and len(t.split()) > 6:
            probs.append(f"heading longer than 6 words: {t[:80]!r}")
        qtexts = [ws(q.get("text", "")) for q in qs if isinstance(q, dict)]
        for span in QSPAN.findall(fold_ascii(t)):
            if not any(ws(span) == qt or ws(span) in qt for qt in qtexts):
                probs.append(f"quoted span without a matching quote in its entry: {span[:70]!r}")
    return probs, body


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("draft")
    ap.add_argument("--max-chars", type=int, default=4400)
    a = ap.parse_args()
    probs, body = check(a.draft, a.max_chars)
    for p in probs:
        print("PROBLEM", p)
    print(f"{os.path.basename(a.draft)}: {len(body)} chars, {len(body.split())} words, "
          f"{len(units(body))} sentences, {len(probs)} problems")
    sys.exit(1 if probs else 0)


if __name__ == "__main__":
    main()
