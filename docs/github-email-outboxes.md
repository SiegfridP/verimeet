# Gmail outbox processing with GitHub Actions

The `Process email outboxes` workflow runs every five minutes and supports **Run
workflow** on the repository's default branch. It uses Python 3.14 and the complete
pinned requirements, matching the Docker runtime. It runs verification first and
invitations second in a shared Django process. The worker processes up to five
rows per batch, with a maximum of two batches per outbox when the bounded
second-drain conditions are met. An operational failure in either command still
allows the other to run and fails the job. Setup, installation, Django startup,
per-command processing, and SMTP
submission timings are aggregate values. Processing time includes SMTP time.
The workflow setup timer starts on the runner, after initial provisioning.

## Setup

In repository **Settings → Secrets and variables → Actions → Repository secrets**,
add exactly these secrets (never paste values into a workflow, issue or log):

| Secret | Value |
| --- | --- |
| `GMAIL_ADDRESS` | Dedicated VeriMeet Gmail address; used as login and From address |
| `GMAIL_APP_PASSWORD` | Google App Password, not the account password; paste without display grouping spaces |
| `DATABASE_URL` | Same Neon database as Render, with the supplied TLS parameters retained |
| `DJANGO_SECRET_KEY` | Exact stable production key from Render; confirmation links depend on it |
| `SIGNING_KEY_ENCRYPTION_KEY` | Exact stable production Fernet key, required by existing startup validation |
| `GOOGLE_CLIENT_ID` | Same production Google client ID; required by existing startup validation |
| `GOOGLE_CLIENT_SECRET` | Same production Google client secret; required by existing startup validation |

The runner uses SMTP `smtp.gmail.com:587` with STARTTLS, a 20-second timeout,
`APPLICATION_ORIGIN=https://verimeet.onrender.com`, production security settings,
and database evidence. No Resend key or object-storage credentials are needed on
the runner. This does not change the Render web service's email backend.

1. Ensure the deployed database migrations already exist. This workflow never
   repairs or applies schema changes. Match default-branch code to deployed code.
2. Ensure the Neon connection policy permits the GitHub-hosted runner. Prefer a
   dedicated database role with only the permissions these processors require;
   no schema modification permission is needed. Do not print the connection URL.
3. After review, publish the workflow to the default branch through your normal
   process. Enable Actions and allow the two SHA-pinned official actions. Protect
   the default branch and require trusted review of workflow/code changes: these
   jobs have production secrets and database access. No PR trigger is configured.
4. Use **Actions → Process email outboxes → Run workflow** only with explicit
   approval for a controlled test against an isolated database and test
   recipients. A run sends any due rows in the database it connects to.
5. Inspect the aggregate submitted/retried/failed/cancelled/expired counts for both
   commands. A green workflow means the processors ran, not that every email was
   delivered: individual mail failures can be counted without a nonzero exit.
   Enable workflow-failure notifications and periodically inspect queue age and
   failed counts through authorized application diagnostics.

## Limits and recovery

Concurrency allows only one active run; scheduled/manual runs do not cancel an
active mail submission. Pending runs may be replaced by newer runs. Existing
database claims and 120-second leases remain the recovery mechanism for timeout,
cancellation or uncertain SMTP acceptance; delivery is at-least-once and duplicates
remain possible. Do not reset leases/tokens manually. The job has a ten-minute
limit and each batch is bounded to five rows; no unbounded loop is introduced.

GitHub schedules are best-effort, can be delayed/dropped, and are subject to Actions
minutes/billing limits. Public repositories can have schedules disabled after
inactivity. This is suitable for testing, not a guaranteed five-minute mail SLA.
Gmail account quotas, App Password eligibility and student-domain filtering still
apply. Do not enable debug logging or upload environment/message dumps as artifacts.
These two outboxes work independently of Render sleeping. Password-reset and other
direct web-request emails still use the web service's configured backend.

## Post-commit dispatch and rollout

Keep live dispatch disabled until the repository owner confirms permitted use
under their applicable GitHub agreement and verifies a hard zero-overage stop.
GitHub's published Actions terms restrict use to development and testing.
Routine production delivery needs confirmation even at low traffic, and the
same concern applies to scheduled production drains.

Configure these Render variables only after approval for the relevant environment:

| Variable | Value |
| --- | --- |
| `EMAIL_DISPATCH_ENABLED` | Defaults to disabled when absent. Use `true` only after the rollout gates are met. |
| `EMAIL_DISPATCH_REPOSITORY` | Fixed GitHub `owner/repository`. |
| `EMAIL_DISPATCH_REF` | Fixed default branch name, such as `main` if that is the default. |
| `EMAIL_DISPATCH_TOKEN` | Expiring fine-grained PAT, limited to that repository, with repository **Actions: Read and write**. GitHub includes mandatory **Metadata: Read-only**. Store as a Render secret and grant no additional permissions. |

The application sends one post-commit request with only the branch reference in
the body. It uses one-second connect and read timeouts, with no redirects or
automatic retries. A rejected or ambiguous request leaves the outbox row durable.
The callback runs on the web worker, so network waits can add response latency.

Both outboxes share an in-process limit of one attempted request per 60 seconds
and 20 attempts per UTC day. The application reserves the attempt before HTTP
and counts failures. Restarted workers, overlapping deploys, and multiple workers
have independent counters. A throttled or failed dispatch has no delayed
wake-up. The worker can check each successful outbox once more and drain up to
five eligible rows per outbox if the second pass starts within 40 seconds of
the runner setup timer. This reduces the cooldown race. Rows arriving after
the final check or beyond the batch limit still need the scheduled fallback
or an approved manual drain. Retries keep their existing backoff. The cutoff
limits when an extra pass can start. A slow send can still cross a rounded
billing minute, so keep the account-level zero-overage stop in place.

1. In the billing account that owns the repository, verify GitHub Free and keep
   **no valid payment method on file**. GitHub then blocks eligible metered use
   after the included quota. Enable included-usage alerts at 90% and 100%. If
   the owner already has a payment method, leave dispatch disabled until an
   enforceable account-wide Actions zero-overage stop is confirmed. A spending
   alert or app throttle alone cannot prevent charges.
2. Review existing usage before deploying. Every-five-minute polling can start
   8,640 jobs in 30 days before manual runs. At one rounded baseline Linux
   minute per job, private repository usage already exceeds GitHub Free's
   $12 shared compute allowance (2,000 equivalent baseline Linux minutes at
   $0.006/minute). Other eligible usage draws from the same allowance. Public
   standard runners have no per-minute charge, but remain subject to usage rules.
3. Deploy with dispatch disabled and retain the five-minute schedule. Benchmark
   in an approved isolated environment using controlled recipients and
   representative cache hits and misses. Compare commit-to-run start, job
   execution and rounded billing, settings/Django startup, per-command
   processing and SMTP acceptance. Track inbox arrival separately. Include a
   burst during cooldown, a late commit, and an SMTP retry.
4. After approval, enable dispatch with the current fallback for a monitored
   trial only if the account has sufficient included usage. The prepared
   schedule is `7 */2 * * *` (12 runs/day). Activate it separately only after
   approving a recovery plan for suppressed dispatches and SMTP failures. A
   two-hour sweep alone can delay ordinary mail by almost two hours or longer
   if a run is delayed, dropped, or backlogged. A shorter sweep with a verified
   compute budget is one option. A durable delayed wake-up needs separate
   design and approval.
5. To roll back dispatch, set `EMAIL_DISPATCH_ENABLED=false` and revoke the
   token if it is no longer needed or may have been exposed. If dispatch has
   already replaced the frequent sweep, restore an approved fallback first,
   subject to the spending cap. Keep outbox rows and leases intact. If quota
   blocks runs, rows remain queued subject to their existing expiry rules.
   Resume draining when permitted compute is available.

See [GitHub Actions terms](https://docs.github.com/en/site-policy/github-terms/github-terms-for-additional-products-and-features#actions),
[workflow dispatch permissions](https://docs.github.com/en/rest/actions/workflows#create-a-workflow-dispatch-event),
[GitHub Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions),
and [runner pricing](https://docs.github.com/en/billing/reference/actions-runner-pricing).

References: [GitHub scheduled events](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule),
[Google App Passwords](https://support.google.com/accounts/answer/185833),
[Gmail SMTP](https://developers.google.com/workspace/gmail/imap/imap-smtp).
