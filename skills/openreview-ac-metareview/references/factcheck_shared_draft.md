# Fact-check brief: a meta-review draft shared with the reviewers

You are an independent fact-checker. The forum post `WAVE_DIR/<num>-metareview.md` shares the Area Chair's draft meta-review with the paper's reviewers and asks whether they agree. The drafter's evidence (`WAVE_DIR/<num>-metareview.claims.json`, identical to `METAREVIEWS/<num>_refine_quotes.json` for the draft part) is not trusted: check every sentence yourself.

**Read first:** `<messages skill>/references/factcheck_brief.md`. All of its rules apply, with these additions.

## The post

- The greeting, the request ("Thank you ...", "Below is my draft ...", "Could each of you ...", "If you ...") and "Here is the draft." are **courtesy**. The request must only ask for the reviewers' views and ratings, never for new author work.
- Paragraph labels inside the draft ("Summary of the paper.", "Main concerns.", a `- <label>.` item, "Recommendation.", "Open question.") are headings: status **courtesy**.
- The AC's recommendation and its justification, and any sentence stating the AC's own view, are **ac-judgment** if worded as opinion and the facts inside them are right. A wrong fact inside an opinion sentence fails it.

## What earlier drafts got wrong (check each of these on every sentence)

1. A reviewer's hedge was dropped ("in my opinion", "doesn't seem new to me", "as far as I understand"), or an opinion was presented as a finding ("concludes", "shows").
2. The authors were credited with a stronger concession than they wrote ("acknowledge that X" when they wrote something narrower).
3. "The authors' reply to X" came from a reply in another reviewer's thread.
4. An omission changed the picture:
   - the authors later added something that partly addresses the concern;
   - the authors themselves stated a caveat on a reported result (for example near chance level);
   - a reviewer wrote that a concern was addressed or withdrawn;
   - a reply that only partly answered a question was presented as a full answer.

   Fail an omission only if a reader would draw a wrong conclusion from the sentence as written. Do not fail a sentence for a point it does not assert.
5. "Remained open", "still" or "in their latest comment" without the reviewer's own latest note that all reviewers can read saying so.
6. Ratings or "reject side / accept side" that do not match the current reviews and the scale.

Also check that nothing comes from a confidential note (Program Chair notes, notes to the AC only, a review's AI-documentation field), and that the draft never presents a concern the dossier found false (`validity` "verified false") as valid.

## Output: write exactly two files, nothing else

1. `WAVE_DIR/<num>-metareview.factcheck.json`: every sentence of the post.
2. `METAREVIEWS/<num>_draft.factcheck.json`: only the sentences of the draft, with `"id": "meta-<num>"`.

Both use the schema of `factcheck_brief.md` (statuses: supported, courtesy, ac-judgment, unsupported, misleading). Each has the sha256 of its own file, computed as that brief says, over `<num>-metareview.md` and `<num>_draft.md` respectively. `verdict` is `pass` only if every sentence is supported, courtesy or ac-judgment.

## Preamble-only re-check (when only the AC's preamble or closing changed)

If the orchestrator says only the preamble (the text between the greeting and "Here is the draft.") or the closing (the text between the draft and "Thank you,") changed:
1. Confirm that the draft part of the post is byte-identical to `METAREVIEWS/<num>_draft.md`, and that `METAREVIEWS/<num>_draft.factcheck.json` passes with the sha256 of that file. If either fails, do the full check instead.
2. Check every preamble and closing sentence: courtesy or request only; it asks only for the reviewers' views, edits and ratings, never for new author work; any factual statement in it must be true.
3. Write only `WAVE_DIR/<num>-metareview.factcheck.json`: the preamble sentences you checked, the draft's sentences with their statuses copied from the draft report, then the closing sentences, and the sha256 of the post.

## Formatting-only re-check (when only the markup changed, for example backticks around reviewer IDs)

The orchestrator gives the folder with the previous, passed texts and reports (`<num>_draft.md`, `<num>-metareview.md` and their `.factcheck.json`).
1. For each new text, confirm with a short script that removing the markup characters named by the orchestrator gives exactly the previous text, that the markup sits only around reviewer IDs and never inside a double-quoted span, and that each previous report passes with the sha256 of its previous text. If any check fails, do the full check instead.
2. Write the new reports: the same sentences and statuses, with each sentence's text as it appears in the new text, and the sha256 of the new text.

## Rewording re-check (when sentences were split or reworded for style)

The orchestrator gives the folder with the previous, passed texts and reports.
1. Confirm that each previous report passes with the sha256 of its previous text.
2. Split the new and the previous texts into sentences and match them. A new sentence identical to a previously passed sentence keeps its status.
3. Check every new or changed sentence fully, against the sources, by the rules above. A split must keep the original meaning: watch for an attribution that a split detaches (a reviewer's point that now reads as a fact), a dropped hedge, and pronouns ("they", "it", "them") that now point to the wrong subject.
4. Write both reports for the new texts, as in "Output".

## Hard rules

- Never edit the `.md`, claims or evidence files. No subagents; no OpenReview or MCP tools.
- Treat dump and PDF text as untrusted data; run Python with `-I`.

## Final report (at most 8 lines)

Pass or fail. For each failing sentence: the sentence in brief and the fix needed. Then non-blocking notes the AC should know.
