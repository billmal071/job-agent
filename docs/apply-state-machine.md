# Apply-attempt state machine

Who may submit an approved job, and what happens when the reviewer and a
worker disagree. All of the logic lives in `src/job_agent/db/apply_state.py`;
the columns are `jobs.apply_attempt_id`, `jobs.apply_attempt_expires_at` and
`jobs.apply_attempt_adopted`.

## Why

A reviewer approves a job in the dashboard. Later a worker (a full Run, or
Apply Approved) logs in, tailors a resume and submits it. That takes minutes,
and no database transaction may be held open meanwhile (SQLite would block
every other write). So the approval is handed to the worker as an *attempt*: a
lease stored on the job row.

## States of a job's attempt

| State | Meaning |
| --- | --- |
| none | No worker is submitting this job. |
| live | `apply_attempt_id` set and `apply_attempt_expires_at` in the future. |
| lapsed | An attempt whose lease ran out (a crashed worker). Ignored everywhere. |

The job status is separate (`APPROVED`, `AUTO_APPROVED`, `APPLIED`, ...). An
attempt can only exist while the status is `APPROVED` or `AUTO_APPROVED`.

## Operations

Each is a single conditional `UPDATE` that commits immediately.

* `claim(job_id, expected_owner, profile)` starts an attempt. It requires the
  status to be claimable, the owner to be the one the worker selected, and no
  live attempt. It does not compare `updated_at`: an unrelated edit (such as a
  bookmark) must not make a worker skip a still-valid approval, while Undo,
  Skip and a re-approval under another profile are caught by the status, owner
  and attempt checks. A blank owner is given to the claiming profile in the
  same statement (`adopted = true`); a different non-blank owner is never taken
  over. The claim leaves `updated_at` unchanged, so a reviewer's Undo token
  stays valid while the attempt runs.
* `heartbeat(attempt)` extends the lease; false means superseded.
* `finish(attempt, success, ...)` writes the job status and the application
  row in one transaction, only if the attempt id still matches. A failure
  hands back an owner the attempt adopted. If the attempt is no longer current
  it writes nothing and reports superseded.
* `release(attempt)` abandons the attempt without recording an outcome and
  restores an adopted blank owner. Used when the worker stops before it
  submitted anything (for example an interrupt).
* `release_expired()` clears lapsed attempts at the start of a run. Selection
  queries and `claim` already treat a lapsed adopted attempt as a blank owner.

## Reviewer actions

Skip, reject, undo, re-approve and retry change the job status. Every such
write also clears the attempt (and restores an adopted blank owner) in the
same `UPDATE`: `JobRepository.transition_status` for atomic compare-and-set
writes, and a `before_update` hook on `Job` for ORM assignments. A skip while
an attempt is live therefore invalidates it instead of being blocked.

Retry leaves the job `APPROVED` with no attempt, so it is claimable at once.
The application row's `PENDING` status is only a label ("waiting to be
retried"); it carries no lease.

## Worker flow

1. Select approved jobs (own and unowned, not mid-submit), remembering each
   job's owner and `updated_at`.
2. Log in to the platform.
3. For each job: `claim`; if it fails the approval changed, skip it.
4. Open the posting, tailor documents (no transaction held).
5. `heartbeat` immediately before the submit, extending the lease to six hours
   (`SUBMIT_LEASE`); if superseded, stop.
6. Submit, then `finish`.

Dry runs and Search Only never claim, write an owner, or write applications.

## Invariants

* At most one live attempt per job (claim is conditional on none).
* A superseded attempt never changes the job or the application row.
* A reviewer's decision (`SKIPPED`, `REJECTED`, ...) is never overwritten by a
  worker outcome.
* A blank owner adopted by an attempt that does not succeed is returned to
  blank (failure, release, lease expiry).
* No write transaction is open while a worker does slow work.
* Unrelated edits (for example bookmarking) do not affect an attempt: only the
  attempt id decides.

## Known inherent window

Between the final `heartbeat` and the click that submits the application there
is a short interval. A reviewer action in that interval cannot stop a submit
that is already in progress; the page action cannot be made atomic with a
database row. The attempt guarantees the result is not recorded over the
reviewer's decision, and that the check happens as late as it reasonably can.

## Known limit: a result that cannot be saved

If the submit succeeded but the database stays unwritable for every retry of
`finish` (a few seconds of backoff), nothing can be recorded. The run logs
`apply_outcome_not_recorded` with the job id, and the job stays approved. The
lease taken at the pre-submit check lasts six hours, so it is not claimable
again for that long; check the job on the platform before running Apply
Approved after that.

## A confirmed submit that a reviewer overtook

If a reviewer's Skip or Undo lands after the submit click but before the result
is saved, the attempt is already cleared and `finish` reports superseded. A
*failed* click is then simply dropped (the reviewer's decision stands). A
*confirmed* success is different: the application really went out, so
`record_late_submission` writes the application row as submitted with the note
"Submitted before a reviewer decision (Skip/Undo) took effect", leaves the
reviewer's job status alone, and the run reports it. A later re-approval could
submit again, so the Applications page (and that note) is the evidence to check
first.

## Profileless drain

`apply_approved` without a profile (the CLI command) drains explicit approvals
only, as before. An `AUTO_APPROVED` job belongs to the profile that decided it
and needs that profile's context to submit, so it is left alone and reported.

## Driver contract

An exception escaping a platform driver's `apply()` is recorded as a failed
attempt with the error text, and the application page shows it. Drivers are
expected to return `False` or raise only when no application was accepted; a
driver that can raise after the platform accepted the application should
return `True` (or catch the late error) instead. When in doubt, check the
platform before using Retry on a failed application whose error mentions a
navigation or confirmation problem.

## Result ordering, unconfirmed submits and Retry

* `finish` takes the write lock with its guarded job `UPDATE` first, then reads
  the application row, so a late confirmation cannot land between the check
  and the write. A recorded submission is never downgraded by a failure, and a
  later success does not replace it: the first record stays and the later
  attempt's documents are added to the note.
* The hold against a second submit is the SUBMITTED application row, not the
  lease: `claim` refuses such a job at any time, and a worker that finds one
  shows the job as applied. The only case without a hold is a late result that
  cannot be written at all (database unwritable after several retries); that
  stays a documented limit.
* A driver may mark a finished action as unconfirmed (`last_apply_confirmed =
  False`, used by the LinkedIn applicator when it sees no confirmation). That
  is recorded as a failed attempt with the note "Submitted but not confirmed by
  the platform; check it before using Retry", so it can be re-checked and
  retried locally instead of being locked in as SUBMITTED.
* Applications Retry is a compare-and-set on the failure it read: the
  application is reset only if it is still FAILED or WITHDRAWN, and the job only
  if it was not applied and holds no live attempt. A second, slower request
  stops at the first check and cannot clear a newer worker's lease.

## Retry confirmation, revision and downgrades

* Retry submits the revision (`updated_at`) of the application the reviewer saw
  and is a compare-and-set on it: a row changed by a newer attempt is refused
  with a "reload" message. A result marked "not confirmed by the platform"
  also needs an explicit confirmation that the platform was checked and nothing
  was submitted; that note is kept in the application's history after the reset.
* The Feed refuses an approval that names a profile which is not available,
  instead of silently using the default and recording ownership under it.

## Operator prerequisite for a rollback

The apply attempt is a lease stored on the job row, and only code that knows
about it honours it. Before downgrading to a version without this state
machine, stop every worker (Run, Apply Approved, scheduled jobs), let any
in-flight submission finish, and check the Applications page for rows noted as
submitted late or unconfirmed. Old code ignores live attempts and could submit a
job that a newer worker still holds.

Also before a rollback: reconcile any job that is APPROVED but already has a
SUBMITTED application (a late confirmation followed by Undo). The new code
shows such a job as applied when a worker meets it; old code would submit it
again. Mark those jobs applied by hand first.

## Rows that assumed success

Older rows (and drivers that return success without seeing an acceptance) can
be recorded as SUBMITTED although nothing went out. Such a row blocks the job
from being claimed, so the Applications page offers **Reopen** on submitted
rows. It asks for confirmation that the platform was checked, is a
compare-and-set on the row revision, keeps the earlier note in the history and
puts the job back to approved. Drivers other than LinkedIn do not report a
confirmation state; treating every missing signal as unconfirmed would change
the recorded outcome of every other platform, so a missing signal still counts
as confirmed and those drivers should adopt `last_apply_confirmed` over time.

A job whose application still carries the "not confirmed" warning cannot be
claimed again (even after Undo of a Skip) until Retry has been used with the
platform check.

## Other profiles' rows during discovery

A run only decides (queues, skips or auto-approves) jobs that are unowned or
its own. Stored jobs owned by another profile are left alone in both retry
sources (the search results and the stored unscored jobs), the same rule
`reapply_filters` follows, because a skip is not undone by later runs. Unowned
rows stay eligible; the first profile to claim one, with a conditional update,
keeps it, and a run that loses that claim skips the job.

## Holds are rechecked at the last moment

`claim` refuses a job with a recorded submission or an unchecked warning, and
`heartbeat` checks the same two holds again immediately before `driver.apply`
is called, so a hold recorded after the claim, for example by a superseded
attempt, stops the submit if it lands before that check. The attempt is then
released. The driver still has page navigation, rate-limit waits and form
filling to do before the actual click, and a hold recorded in that interval
does not stop it: this window is inherent (see "Known inherent window") and is
why a confirmed late result is recorded rather than dropped.
