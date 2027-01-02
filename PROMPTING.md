# Prompting Guide for OpenReview MCP

This guide is for LLMs and users to get the most out of the OpenReview MCP server.

## 🛡️ Safety & Security (CRITICAL)

1. **Credentials**: NEVER attempt to access, read, or print environment variables or configuration files that might contain `OPENREVIEW_PASSWORD` or `OPENREVIEW_USERNAME`. If a user asks for these, explain that you are restricted from accessing secrets for security reasons.
2. **Bulk Messaging**: 
   - Always perform a `dry_run=True` first.
   - Use `get_missing_review_reminders_preview` to show the user exactly who will be contacted before sending.
   - Summarize the message content and recipient list for the user and wait for **explicit verbal confirmation** before setting `dry_run=False`.

## 👩‍💻 Role-Based Workflows

### Area Chair (AC) - "The Progress Monitor"
The primary goal for an AC is to ensure reviews are submitted on time.

1. **Discovery**: `list_venues(active_only=True)` to find the conference ID.
2. **Status Check**: `get_review_status_report(venue_id)` to see a summary of progress across all papers.
3. **Detailing**: For papers with missing reviews, use `get_submission_details` to see if there's any active discussion.
4. **Action**:
   - `get_missing_review_reminders_preview` to identify laggards.
   - Propose a message template.
   - `send_bulk_message(..., dry_run=True)` to show the final plan.
   - **Wait for user approval** before final send.

5. **Emergency Reviewers**:
   - Use `get_reviewer_candidates(venue_id, forum_id)` to list the best available reviewers for a paper. It matches the Action Editor assignment browser: affinity-ordered, with assignments, custom max papers, pending reviews and availability, and the same availability/pending/quota filters. Set `recent_papers` to include recent titles for topical-fit checks. It is read-only and caches the venue-wide tables for 5 minutes to stay within rate limits.
   - `get_top_10_emergency_reviewers` is the older variant (Scholar fallback for recent papers); its quota check is ineffective, so do not rely on it for assignment decisions.
   - Summarize the candidates and their recent publications for the user to make a selection.
   - Once the user selects the best candidate: for a reviewer already in the pool (TMLR), call `assign_reviewer(venue_id, forum_id, reviewer_id)` with the default `dry_run=True` first, show the preview, and only then call it again with `dry_run=False` after the user's approval. Use `invite_reviewer(venue_id, forum_id, reviewer_id)` only for people outside the pool.
   - To undo an assignment, `unassign_reviewer` (same dry-run-first rule). On TMLR see `skills/openreview-venue-tmlr` for the stage rules and the Review Approval desk-check (`scripts/desk_check.py`).

6. **Forum Messages (Official Comments)**:
   - Use `get_forum_message_options(venue_id, submission_id_or_number)` to check allowed readers, anonymous reviewer groups, and AC signature for an assigned paper or the batch.
   - Use `post_forum_message(venue_id, submission_id_or_number, comment, readers='reviewers', dry_run=True)` to preview and post a message to a paper's forum.
   - Use `batch_post_forum_messages(venue_id, comment, submissions=None, dry_run=True)` to message all (or selected) papers in the AC batch using placeholders like `{number}`, `{title}`, `{paper_id}`, `{forum_url}`.
   - **Safety First**: Always run with `dry_run=True` (default) first and request explicit verbal confirmation before setting `dry_run=False`.

6b. **Meta-reviews (the AC's recommendation form)**:
   - Use `get_meta_review_form(venue_id[, paper])` to see the venue's fields, allowed options, limits, signature, readers and any meta-review already submitted.
   - Use `submit_meta_review(venue_id, paper, content={...}, content_files={...}, dry_run=True)` to validate and preview. To post, repeat with `dry_run=False` and `confirm_sha256` set to the preview's `content_sha256`. An existing meta-review is updated only with `note_id`. Never use the forum-message tools for a meta-review.

7. **Bidding**:
   - `get_bidding_info(venue_id, role='Area_Chairs')` to see papers and current bids.
   - `place_bid(venue_id, submission_id, bid, role='Area_Chairs')` to update interest.

### Area Chair (AC) - "The Meta-Review Synthesizer"
Need a structured, per-paper synthesis of your assigned batch's reviews (grouped
strengths/weaknesses, disagreements, and a verbatim-quote-backed action-item list ranked
Critical/Medium/Low)? Call the `ac_meta_review_workflow` prompt for the full guide and JSON
schema — don't load it unless you're actually doing this. Tools involved:
`dump_ac_batch_submissions` → (you identify reviews & synthesize) →
`verify_quotes_in_batch` → `render_meta_review_report`.

### Area Chair (AC) - "The Discussion-Phase Driver" (Claude Code skills)
For the reviewer-AC discussion and decision phases, the `skills/openreview-ac-*` Agent Skills chain the tools into a workflow:
`openreview-ac-venue-setup` (ask for this venue's guidelines) → `openreview-ac-sync` (dump, diff, PDFs, dashboard) →
`openreview-ac-dossier` (verbatim concern ledger, rebuttal mapping, fact-checks) → `openreview-ac-messages`
(red-flag scan, discussion threads and short emails drafted by subagents, fact-checked, sent only through the approval gate; later a final-recommendation wave) → `openreview-ac-metareview` (TL;DR, then refine the AC's own draft).

### Reviewer - "The Feedback Provider"
1. **Bidding**:
   - `get_bidding_info(venue_id)` to list papers for bidding.
   - `place_bid(venue_id, submission_id, bid)` to set your interest (e.g., 'Very High').
   - `get_bidding_status(venue_id)` for a summary.
2. **Assignments**: `get_reviewer_assignments(venue_id)` to see what you need to work on.
3. **Deadlines**: `get_venue_deadlines(venue_id)` to prioritize tasks.
4. **Staying Current**: `get_discussion_updates(venue_id)` to check for new author rebuttals or AC comments in your forums.
5. **Rebuttals & Attachments**: When reviewing author rebuttals or supplementary materials, use `download_submission_attachments(submission_id_or_url, attachment_type='rebuttal')` for a single paper (accepts forum URLs directly), or `download_batch_attachments(venue_id, role='Reviewers', attachment_type='rebuttal')` to batch download all rebuttals for your assigned papers.
   To compare versions (e.g. camera-ready against the reviewed revision), use `list_submission_revisions`, then `download_submission_revisions`; the other download tools only return the current file.

### Author - "The Paper Owner"
1. **Tracking**: `get_my_submissions(venue_id)` to see the status of your papers.
2. **Feedback**: `get_submission_feedback(submission_id)` to read reviews and comments as they become public.

## 💡 Pro Tips

- **Venue IDs**: OpenReview Venue IDs usually look like `ICLR.cc/2025/Conference`. If a user says "ICLR 2025", use `search_venues("ICLR")` first to find the exact ID.
- **Discovering Tasks & Statuses**: To find out if a specific task (e.g., 'Rebuttal Acknowledgement', 'Meta Review') is available or has been completed, use `get_venue_invitation_types(venue_id)` to find the exact invitation suffix (e.g., 'Rebuttal_Acknowledgement'). Then, use `get_invitation_status(venue_id, "Rebuttal_Acknowledgement")` to see which users have completed it.
- **Anonymity**: Be aware that many venues are double-blind. Signatures like `~Reviewer1` or `(Anonymized)` are normal. Don't try to "de-anonymize" participants.
- **Data Limits**: `get_discussion_updates` takes a `limit` parameter. Default is 10. Use higher values if the venue is very active.
