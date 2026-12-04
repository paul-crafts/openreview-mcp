# Call-to-action templates for sharing a meta-review draft with the reviewers

`share_draft.py` wraps each draft in a forum post: greeting, preamble, "Here is the draft.", the draft, closing, sign-off.
The preamble and the closing are the AC's own words. They are looked up in this order (the first that exists wins):

1. `--preamble` / `--closing` on the command line;
2. `<ws>/ac_discussion/metareviews/<num>_preamble.md` / `<num>_closing.md` (one paper);
3. `<ws>/ac_discussion/metareviews/preamble.md` / `closing.md` (the AC's default for the batch);
4. these templates: `preamble.md` and `closing.md`, or `preamble_open.md` and `closing_open.md` when the draft has an
   "Open question." paragraph instead of a recommendation (the post then asks each reviewer for theirs).

Show the AC the templates before the first wave and save their edits as `metareviews/preamble.md` and `closing.md`.
Style: plain ASCII, US spelling, no semicolons, colons or double dashes, requests only (never new author work).
