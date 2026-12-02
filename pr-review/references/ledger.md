# Review ledger

Keep this short. It is a checkpoint, not a transcript or an automatic approval.
Do not import historical findings as current facts without checking freshness.

## Storage and follow-up rules

- Retain the compact ledger at `~/.agents/reviews/<owner>-<repo>/pr-<number>.md`
  (or an authorized task-workspace path if necessary; use a stable slug for
  local changes). Do not modify the reviewed repository merely for read-only
  review bookkeeping or broaden permissions to relocate notes.
- On a follow-up review, load the ledger, compare both base and head, and
  recheck conclusions affected by the delta—including changed callers or
  deployment.
- Keep stable finding IDs. Mark a finding resolved only after rechecking its
  trigger and affected behavior on the new revision.
- Preserve untested boundaries and reuse unaffected evidence with its revision
  and limits; do not restart the investigation without a reason.

```markdown
# <owner/repo> PR #<number>

PR: <URL>
Repository/checkout: <path>
Decision and scope: <what the user needs>
Reviewed: <date/time and timezone>
Base / head: <SHAs>
Working tree: <clean or relevant uncommitted changes>

## Verdict
<APPROVE / REQUEST CHANGES / INCOMPLETE, with reason>

## Consequential findings
<stable ID; severity; trigger; consequence; code; evidence status; disposition
(open / resolved / not reproduced / unresolved); revision and evidence for the
latest disposition; remaining verification boundary>

## Operation and design trace
<entry -> steps/handoffs -> observable result; external tool/peer-repo contracts checked>
<interruption/retry convergence, pre-mutation ordering, shared-surface sweep>
<security/secrets/gates and runbook/doc/PR-description consistency>
<existing alternative; why new machinery is necessary or can be removed>

## Performance assessment
<selected metric and why it matters; workload/scale and source; budget or unknown>
<before/after work and resource growth; effective guard; concrete trigger/impact;
measured / code-derived / unknown evidence, revision and limits; next check>
<omit detail when no material performance path changes>

## Claim verification
| Claim | Enforcing component / code | Distinguishing case and expected result | Evidence / gap |
| --- | --- | --- | --- |
| <required behavior> | <actual consumer, including relevant unchanged code> | <plausible violation; expected result from requirement or independent reference> | <executed / traced / unverified; covered revision, result and remaining boundary> |

## Executed checks
<command; commit/change tested; observed outcome; evidence path; limits>

## Reused evidence
<CI or retained result; exact code covered; relevant assertion; outcome; limits>

## Open assumptions and next step
<unverified deployment facts, remaining question, exact next useful action>

## Follow-up reviews
<date; previous base/head -> current base/head; changed scope if any; finding
IDs and affected requirements rechecked; unaffected evidence reused and why it
still applies; checks rerun and results; remaining blocker or next action>
```
