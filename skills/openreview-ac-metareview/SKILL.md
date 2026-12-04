---
name: openreview-ac-metareview
description: Support an Area Chair's OpenReview meta-review - a verbatim-quote TL;DR per paper, fact-checked drafts when the AC asks for them (summary, valid concerns, discussion outcome, justification), edited on the review page and shared with each paper's reviewers in one forum post with a call to action (agree, disagree, suggest edits), and a sentence-by-sentence audit of the AC's own draft (supported/unsupported/contradicted, missing critical concerns, score or recommendation mismatches, venue requirements, anonymity, tone) with phrase-level edits. Use when the user asks to write, draft, help with, summarize for, share with reviewers, or check a meta-review or decision justification.
---

# OpenReview AC: meta-review TL;DR and refine

**The meta-review is the AC's own assessment.** The default is: give the TL;DR, the AC writes, and you audit with phrase-level edits (section 2). **Write a draft only when the AC asks for one** (section 1b). The recommendation and every evaluative sentence stay the AC's call: mark them "AC judgment" in the evidence file and say they are proposals. The venue's policy on LLM help for ACs is often not in the profile: remind the AC to check it before posting.

Inputs: `venue_profile.md` (meta-review fields, length, deadline, policies), the latest dump, and the paper's dossier JSON. Run `openreview-ac-sync` first, and `openreview-ac-dossier` if the dossier is stale.

Paths below are relative to this skill's base directory (the folder holding this SKILL.md); expand them to absolute paths before running. `D` = `<base>/../openreview-ac-dossier/scripts/`, `R` = `<base>/references/` and `S` = `<base>/scripts/`. If `D/verify_quotes.py` does not exist, stop and ask the user to install all five `openreview-ac-*` skills side by side.

## Rules

- Do not use the MCP prompt `ac_meta_review_workflow` or the tool `render_meta_review_report`. Their schema needs free-text "claims" (paraphrase), and its quote objects are not checked by `verify_quotes.py`.
- **Submit the meta-review only with `submit_meta_review`** (section 3), never with `post_forum_message` or `batch_post_forum_messages`: that would post an Official_Comment that reviewers can read. Showing a draft to the reviewers on purpose is a different act, and goes through `openreview-ac-messages` (section 1b).
- Every quote you show comes from a JSON file that `verify_quotes.py` checked.

## 1. TL;DR (per paper, or the papers the user names)

1. Write `ac_discussion/metareviews/<num>_tldr.json` in the `tldr` shape from `<base>/../openreview-ac-dossier/references/dossier_schema.md`. Use about 10 lines, each a label (at most 5 words) plus verbatim quotes, in this order:
   1. Lean, with the final ratings.
   2. Contribution: 1 or 2 strength quotes from different reviewers.
   3. Each decision crux: quotes from both sides.
   4. Unresolved Critical and Major concerns: the reviewer quote plus their latest follow-up, or "no reply".
   5. Rebuttal effect: score-change sentences and concession quotes.
   6. Where the discussion ended: the latest reviewer or AC-thread quotes.
2. Reuse quotes from the dossier where possible, then check and render:
   ```
   python3 -I D/verify_quotes.py --dump-dir <dump> --pdf-text-dir <ws>/ac_discussion/pdf_text <tldr>.json
   python3 -I D/render_dossier.py <tldr>.json
   ```
3. Show the rendered markdown. Tell the user to write their draft in `ac_discussion/metareviews/<num>_draft.md`, or to paste it.

## 1b. Drafts, shared with the reviewers for agreement (when the AC asks)

The flow that worked on ICLR 2027: draft every paper, share each draft in one forum post per paper that asks the reviewers to agree, disagree or suggest edits, let the AC review everything on the review page, then send.

**Before drafting, ask the AC** for the recommendation of every paper on the borderline (propose, lean, or leave open). For a paper left open, an "Open question." paragraph replaces the recommendation, and the post asks each reviewer for theirs.

**Style the AC settled on** (the brief and `S/check_draft.py` enforce most of it):
- labels in bold, `**Summary of the paper.**`, `**Strengths.**`, `**Main concerns.**` (or `**Remaining limitations.**` for an accept), `**Rebuttal and discussion.**`, `**Recommendation.**`, and `- **Label.**` for each concern; no other bold;
- reviewer IDs in backticks (`` `Rv1a` ``) outside quotes; quotes verbatim, never touched;
- no semicolons, colons or double dashes outside quotes; US spelling; no explanation of the rating scale; specific wording ("restates the link to distillation as a local, first-order result", not "the theory was narrowed");
- when editing, change as little as possible: no restructuring, no filler ("In their view,", "The claim is that").

**Steps**
1. **Draft** with one `general-purpose` subagent per paper, in parallel: `R/draft_brief.md` plus the values it lists, and paper-specific notes (confidential notes to avoid, comments the dossier predates, a reviewer's lone position).
2. **Call to action.** The default preamble and closing are in `R/share_templates/` (see its README). Show them to the AC before the first wave. Save the AC's version as `metareviews/preamble.md` and `closing.md`, and per paper as `<num>_preamble.md` / `<num>_closing.md`.
3. **Build and check every post in one command.** `python3 -I S/prepare_shares.py --ac-dir ac_discussion --dump-dir <dump> --wave-dir ac_discussion/messages/wave<k>_<date>`. It runs the draft lint and the quote check, builds each post (greeting, preamble, "Here is the draft.", draft, closing, sign-off), records thank-you-only author replies, then assembles the wave and runs `verify --no-factcheck`. Fix what it reports.
4. **Fact-check** with one fresh subagent per paper or two (a fast model is fine), using `R/factcheck_shared_draft.md`. It writes the draft and post reports. Fix, rebuild with `prepare_shares.py --nums <num>`, and re-check until both pass; never override a verdict. For later edits, use the brief's cheaper re-checks: preamble-or-closing-only, formatting-only (markup), or rewording (changed sentences only, against the archived passed version). Archive the passed texts and reports before each edit.
5. **Review page.** Run `verify` (records the posts), rebuild the dashboard, and give the AC the `review_server.py` link. Each paper has one card: the post's preamble, the draft and the closing, all editable, with one Satisfied / Needs changes verdict. Read the input with `S/feedback.py --ac-dir ac_discussion`, apply edits (`<num>_draft.edited.md`, `<num>_preamble.edited.md`, `<num>_closing.edited.md`) through steps 3 and 4, then `feedback.py --resolve meta-<num> --note "..."`. A card the AC marked Satisfied before a later change goes back to "addressed" for a re-check.
6. **Send** only on the AC's "send <num>-metareview ...", with `openreview-ac-messages` step 5: re-sync and diff, verify, approve, send-plan, gate. Then one paper at a time, `print-args --id <id> --dry-run`, a dry run with exactly those arguments, the real call, and `log-sent`. Leave a pause between posts to stay clear of rate limits. Afterwards pull the forum once more (with a longer `delay`) and run `python3 -I <messages skill>/scripts/check_posted.py <wave>.json --dump-dir <dump>`: every post must match its verified text. If the AC posted one by hand, `log-sent` it and note the difference in `sent_log.md`.
7. Keep reviewer-only material out of every draft: Program Chair notes (for example AI-use flags), confidential author notes, reviewers' AI use, sharp remarks. Say in your report when a concern rests on a review with such a flag, and whether the paper itself confirms the concern.

**The AC posts the final meta-review** in the Meta_Review form. A shared draft is a forum message, never a meta-review tool call.

## 2. Refine the AC's draft

1. Follow `R/refine_checklist.md`. First write `ac_discussion/metareviews/<num>_refine_quotes.json`:
   ```jsonc
   {"ref": "<dump stem>", "audit": [{"sentence": 1, "tag": "supported", "quotes": [Q]}],
    "gaps": [{"concern": "C2", "label": "...", "quotes": [Q]}]}
   ```
2. Verify it with `D/verify_quotes.py`.
3. Then write `ac_discussion/metareviews/<num>_refine.md`, copying the quotes from that JSON. It contains:
   1. the sentence audit table;
   2. coverage gaps;
   3. consistency issues;
   4. venue requirements;
   5. anonymity and tone;
   6. suggested edits.

**Edits are phrase-level only.** Each one changes at most a phrase inside an existing sentence of the AC's. No new sentences, no rewritten paragraphs. For a coverage gap, list the concern ID, its label and its quotes, and let the AC write the sentence.

Iterate as the user revises. Re-run only the audit rows for the sentences that changed.

## 3. Final

The meta-review goes into the paper's Meta_Review form, which differs between venues. Two MCP tools handle it for any venue (they read the form from the invitation, so no field name is hard-coded):

1. `get_meta_review_form(venue_id)` lists every assigned paper with its form status (open, closes, already submitted, the short values of the existing note such as the recommendation). With a paper number it returns the fields (type, required, allowed options, length limits), the signature, the readers and the existing note. Read it first, and write the form's fields into `venue_profile.md`.
2. `submit_meta_review(venue_id, paper, content={field: value}, content_files={field: path})`. For the long text, point `content_files` at the AC's final file (for example `<num>_metareview_final.md`) so the exact verified text is posted. The structured fields (recommendation, confidence) come from the AC, never from you: ask when the form has options that the final text does not settle (for example "borderline, leaning reject" must become one of the form's options).
   - **Dry run first** (the default). Show the AC the full text, `signature`, `readers`, the form's close date and the `content_sha256`, and resolve every item in `errors`.
   - **Post only after the AC's explicit "submit <ids>"** (or an explicit yes to the previewed values), with `dry_run=False` and `confirm_sha256` set to the approved dry run's hash. One paper per call, and never for withdrawn or desk-rejected papers (the tool refuses them too).
   - **Mind the rate limits.** Dry runs and posts go one at a time, never in parallel. Wait about 45 seconds between posts (a foreground `sleep` is blocked, so start `sleep 45` as a background command and continue when it finishes). Post the odd paper first (for example one where the AC says a meta-review already exists) to learn early if the server refuses. On the first error, including a 429, stop and report instead of retrying.
   - A paper takes one meta-review. If one exists (the AC may have pasted one by hand), the dry run says so and returns its id: ask whether to replace it, then repeat with `note_id`.
3. After posting, call `get_meta_review_form(venue_id, paper)` and compare the stored text with the file, word for word.

If the tools are not available (the MCP server needs a restart after an update), the AC pastes the text into the form themselves. Offer a last check of the length limit and required fields against the venue profile either way.
