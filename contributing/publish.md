# Contributing: publish after approval

Mode file of the `contributing` skill. The core
([SKILL.md](SKILL.md): Hard stops, privacy allowlist,
approval gate, file table) always applies. Every public action here needs the
partner's scoped approval (Hard stop #1). Recording an approval request is
only a handoff, never permission to send.

## The green light

Publish an `all_clear` record when the owner's instruction covers that work
under Hard stop #1. **Open PR** approves the displayed version; a clear chat
request to create the PR can also authorize preparing and publishing it.
Whichever surface carries the yes, re-read the canonical record immediately
before Send and use the same guarded submission path. A stale record returns
to **Review**, never publishes on stale evidence. Re-stage and re-review it,
then apply Hard stop #1 to decide whether the existing instruction still
covers publication. Do not stretch a version-pinned approval or automatically
ask again merely because review produced a new commit. A regular in-chat
approval resumes the agent; the button inside Contribute still sends directly.

The platform's Send endpoint:

1. claims the `prepared` record as `submitting`,
2. verifies `plan.head_sha` still equals the branch tip, `diff_sha256` still
   equals the stored `.diff`, and the canonical `base_sha..head_sha` branch diff
   hashes to the same value,
3. verifies the commit carries the Möbius Agent co-author trailer, unless the
   reviewed plan set `coauthor_trailer: false`,
4. pushes to the target repository itself when the connected owner owns it or
   has push permission there (the commit must already carry the owner's
   identity); otherwise normalizes the tip commit author/committer to the
   connected owner while preserving the reviewed diff, adapts the reviewed
   topic commit to a strictly-behind reusable fork without changing its default
   branch, proves the upstream merge result still matches the exact reviewed
   diff (a diverged fork stops untouched), and pushes to the owner's fork,
5. creates a PR at the approved stage with the approved `title` and `body_draft`,
6. best-effort applies the reviewed `labels` that exist in the target repo, and
7. records `url`, `number`, label outcome, and the published stage in the ledger.

If any preflight fails, the endpoint rolls the record back to `prepared` with
`last_submit_error`. Diagnose, repair within scope, and re-stage/re-review;
continue under the existing instruction when Hard stop #1 permits it. Stop
only for a genuinely missing decision or approval, not every failed preflight.

A record flipped to `abandoned` means the partner dropped it — never argue with
one, never resurrect it unasked. Dropping only an update on a public PR does not
abandon the record in engine mode (`lifecycle_writer`, [ledger.md](ledger.md)):
its PR stays open or draft and no update waits, so do not restage that update
unasked.

## Asking to publish in chat

Use the regular question block in the source chat for records no live
Contribute card in this chat names. Do not generate a Contribute Send block
for new handoffs. Already posted cards remain part of the chat, and the
newest one stays live: when a turn settles it re-reads the records it names,
follows `superseded_by` to their current version, and offers **Send** for
each one that is ready again. So when this chat's newest card names a record,
directly or through `superseded_by` (the card that sent a **Fix in chat**
request names its record), record no approval for it: tell the owner the card
will offer **Send** once this turn settles. A fresh handoff from
[prepare.md](prepare.md) is on no card and always uses the question block.
Never duplicate an in-flight send or an existing approval request. If this Möbius cannot record a
saved owner-only approval or lacks support for an exact publication binding,
use the existing control inside Contribute instead. Check
`GET /api/github/status` for `frozen_publication_binding.record_fields`
before offering approval and again before each write. If the check fails or
the field is not an array, do not send from chat.
A record set to go through the Möbius relay (`submission_mode: "mobius-bot"`)
is sent only from Contribute; do not offer it in chat.

For independent, `all_clear` records in the authorized preparation scope
that belong to this chat and can be sent now, and that no live card in this
chat names, summarize the proposed sends.
Do not offer held, failed, or still-unconfirmed work. Include the
reviewed titles, repositories, change sizes, any screenshots that will be
published, and links to the private reviews. Then record one `owner_input`
request of `kind: approval` per exact PR action. They appear together in the
regular question block, and the owner can approve some and leave others
private. Use a short stable request key; the canonical `work_key` is
`github:contribution:<record-id>:<action>:<reviewed-head>` (lowercase). Use the
exact claim already held for that action if one exists. Don't also show an
actionable Send card or request a second approval in Contribute.

- State the target repository and, for an update, the existing PR number.
  Label the affirmative option **Open draft PR**, **Open PR for review**, or
  **Update PR**, matching the action described. Use draft unless the owner
  asked for review-ready. Include **Not now**. Autopilot stays off unless
  separately and explicitly authorized.
- Before asking, save the frozen reviewed record and chosen action privately
  under this chat's working files (not the transient scratch folder, not a
  deliverable or media file). In the handoff retain the request key, record
  identity, and where the frozen proposal is kept. The record pins public
  text, target, head, review, diff and screenshots; never replace it with a
  later read after the owner has answered.
- On the owner's affirmative answer, re-read each approved record and the
  full privacy-checked diff, verify the live target and freshness, then use
  the guarded route below for that exact action. Pass the original frozen
  record as `expected_record` so the server refuses drift before writing.
  If the frozen proposal is unavailable or changed, do not send on that
  approval. Re-review before offering a materially changed proposal. An
  unanswered or deferred item stays private; release a declined claim.
- For independent approvals, report each outcome separately. If a response
  was lost or may have followed a push, inspect the saved attempt and live
  GitHub result; never send again to find out what happened. Do not ask the
  owner to confirm whether a send happened; read back the publication outcome.
- Existing stacks keep their phase-specific approvals in Contribute
  ([maintainer.md](maintainer.md)). Updates in ask-before-push Autopilot mode
  still require the owner's own **Update PR** press; a chat approval is not
  a substitute for that guard. Don't offer a second decision for those actions.

For a new PR, send the reviewed record to
`POST /api/github/contributions/<id>/<record-id>/submit` with
`expected_record`, `publication_stage` (`draft` or `ready`) and
`autopilot: false` unless authorized otherwise. Read back the result. For a
PR update use the route below. If the owner already explicitly gave exact
approval in chat, do not record a redundant request: use the same guarded
publication path.

A delegated helper cannot Send or Update PR, and cannot read
`GET /api/github/status`: those routes answer 403 by design, because they act
for, or disclose, the owner's GitHub connection. A helper may prepare, stage
and review up to `all_clear`. The top-level chat calls the guarded route, and
puts the connected `login` and the `screenshot_upload` result in the helper's
brief.

## Updating an existing PR after approval

A prepared `pr_update` record (built as in *Updating an existing open PR* in
[branch.md](branch.md), restaged, and `all_clear`) is published with the same
guarded call the **Update PR** button uses. When the owner's chat instruction
or saved approval covers the update, and it does not require the owner's own
press, use the original frozen record in the request:

```bash
mapi -X POST /api/github/contributions/<id>/<record-id>/update-existing \
  -H "Content-Type: application/json" -d @"$UPDATE_REQUEST"
```

`$UPDATE_REQUEST` names a private JSON file containing `expected_record` with
the reviewed snapshot.
It rechecks the reviewed head and diff and the live PR identity before the
fast-forward push, and returns the record at `open` with `last_updated_pr_at`.
Then confirm the PR's `headRefOid` equals `plan.head_sha`. The `/update`
route is the autopilot's own path and needs a live autopilot run; do not use
it for owner-approved updates.

## After it's sent: autopilot

When the partner sends a PR with autopilot on (the default), the platform records
a **grant** authorizing a background loop to answer reviews on that PR until it
merges or closes. You don't drive that here — the platform starts a fresh
"Autopilot: …" chat per PR and runs the `review-followup` skill there. If a
review comes in and you're asked to respond in such a chat, follow that skill,
not this one.

The record may carry an `autopilot` block (`enabled`, `state`, `rounds`, …). It
is a **display-only mirror** the platform writes; the real grant + claim live in
a platform DB row you can't see or write. Never treat the ledger block as
authorization, and never hand-edit it to start, stop, or fake a round — it does
nothing. Pause/Resume needs an explicit partner action, either through the
Contribute control or an unambiguous chat instruction to use that same guarded
operation.

Existing PR stacks, merging, and app publication with a post-merge connection are in
[maintainer.md](maintainer.md); legacy `mobius-bot` sends
are in [legacy-bot.md](legacy-bot.md).

## Commenting on an issue or discussion

For screenshot evidence on a tracked PR, prefer the reviewed Respond workflow:
`respond_result.py save` accepts `replies` and `screenshots` without a description
change. Read the app's `respond-result.md` for its exact input. Save against the
PR's current head with no new commits for a comment-only response. If the commits
go out another way (`update-existing`), save the result after that push: one
saved before it reads "Out of date" once the PR head moves, and offers no Post.
Use its recorded source chat (or the app's Respond chat), never another
conversation's identity. The owner reviews the images and exact reply in Contribute, then
**Post** confirms that result and wakes the same chat. Saving is private;
never call `post` before its exact approval. This does not require a second
contribution record or permission to rewrite the PR description.

Publish the approved `body_draft` word for word — it posts under the partner's name.

```bash
gh issue comment <issue-url> --body "<the approved text>"
```

Discussions use GraphQL (`gh` has no discussion-comment subcommand):

```bash
gh api graphql -f query='mutation($id: ID!, $body: String!) {
  addDiscussionComment(input: {discussionId: $id, body: $body}) { comment { url } } }' \
  -F id=<discussion-node-id> -F body="<the approved text>"
```

## Editing a PR's title or description

For a tracked PR, stage explicit desired `title` and/or `body_draft` (with
`screenshots` when needed), review that exact proposal, then use the guarded
`update-existing` path after approval. The preview shows the current and
proposed text. Send uploads the approved images and writes the text as
**Description edits** in [ledger.md](ledger.md) describes, including when to
prefer a reply and what a description write can still lose.

For an explicitly approved direct edit outside a tracked contribution, use
GitHub's direct pull-request update, not `gh pr edit`: the latter also reads
organization/project metadata and needs broader scopes. Send only the changed
fields. Record the exact attempted text before writing; if the response is
uncertain, read it back and do not replay automatically.

```bash
gh api --method PATCH repos/<owner>/<repo>/pulls/<number> \
  -f title="<the approved title>" -F body=@<file-with-the-approved-body>
```

## When something fails

| Symptom | What it means / what to do |
|---------|----------------------------|
| **403 "OAuth App access restrictions"** | The organization has not approved the Möbius GitHub app. Ask an organization owner to approve it, then reconnect through Contribute. |
| **`gh: command not found`** | Platform image too old; a platform update is needed. |
| **`git push fork` fails right after the fork** | Forks are created async — wait 2s and retry, up to 3×, before treating it as real. |
| **Push says `workflow` scope is required, but the reviewed diff does not change a workflow** | The reusable fork is stale and lacks an identical workflow file. Update Contribute and reconnect GitHub so the full PR scope set is granted, then retry the unchanged review. |
| **`gh pr edit` asks for `read:org`** | Expected with Contribute's scopes; nothing changed. Use the direct update in "Editing a PR's title or description" above rather than requesting a broader scope. |
| **Send says the co-author trailer is missing** | Re-commit with the trailer and re-review. If the target's policy forbids it or the owner asked to omit it, set `plan.coauthor_trailer: false` as described in [prepare.md](prepare.md) and re-review. |
| **A PR's CI checks failed** | Diagnose with `/data/platform/scripts/ci-failures.sh <owner/repo> <pr-number>` as described in [ci.md](ci.md), then repair privately and re-stage. |
