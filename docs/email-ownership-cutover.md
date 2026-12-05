# Email ownership cutover

Run the PostgreSQL race suite before scheduling cutover. Rehearse each migration and the remediation manifest on an isolated, disposable copy. Restrict preflight output and manifests to the operators approving the changes. A manifest can contain a new invitation recipient. Keep it outside source control.

## Preflight and approval

1. In Render service settings, set Auto-Deploy to Off and verify that no deployment is active or queued. Turning off deployments leaves the old instance serving requests. This release's Docker startup runs every pending migration before Gunicorn starts. Do the staged migration from a separately authorized operator workstation using the approved code and its own Neon credentials. Render Free provides no shell, one-off jobs, or paid pre-deploy hook for this sequence. [Render deploy settings](https://render.com/docs/deploys) · [Render Free limits](https://render.com/docs/free)
2. Disable the GitHub Actions email-outboxes workflow in the Actions UI so scheduled and manual dispatches stop. Check for other consumers and prevent their starts. Wait for in-progress runs and submissions to finish and cancel queued runs. Confirm no active worker run remains and inspect processing leases on Neon. Previously submitted messages may still arrive.
3. Suspend the old Render web service if the owner can keep it suspended through staged migration and select the approved image before restoring connectivity. Verify the old instance has stopped in Render, its public origin cannot reach the application, and both active and idle-in-transaction database sessions from old writers have drained. If suspension, resume behavior, or traffic isolation cannot be demonstrated, use a separately authorized Neon credential fence: with a distinct operator login, deny new logins to the old app and worker database roles, drain then terminate remaining sessions for those specific roles, and verify old credentials fail and no sessions remain. Use a distinct approved runtime login for the new version if resuming Render could start the old image. Confirm the operator can still connect and has the required DDL permissions. A shared login must be separated or rotated under a tested procedure first. An unverifiable writer freeze is a deployment blocker.
4. Verify the Neon target out of band and take a backup after draining writes. Verify restore on an isolated target, including account credentials, provider associations, sessions, delivery records, Team memberships, and evidence references. Confirm working username/password credentials and Django Admin privileges for an email-less Global Admin. Keep the existing Django `changepassword` operator recovery path available.
5. Apply only the migration that adds remediation support, then run fresh read-only preflight. These examples assume an already verified disposable database target.

   ```powershell
   .\venv\Scripts\python.exe -B manage.py migrate accounts 0011_email_ownership_state
   .\venv\Scripts\python.exe -B manage.py remediate_email_ownership --dry-run
   ```

   Preflight emits counts, stable IDs, keyed fingerprints, and duplicate account groups. A missing email on an ordinary legacy account is an allowed migration state. Unsupported formats block cleanup and installation of the constraints. Resolve them through separate owner review. Never infer ownership from the verification flag.

6. Have the operator approve each account and invitation action against the latest fingerprints. For a pair of controlled test accounts, an example manifest is:

   ```json
   {
     "actions": [
       {"id": 101, "expected": "fingerprint-from-preflight", "action": "reset"},
       {"id": 102, "expected": "fingerprint-from-preflight", "action": "google_hold",
        "source_user_id": 101, "source_address_id": 9001}
     ],
     "invitations": []
   }
   ```

   Omit `source_address_id` to select the approved source account's current compatibility mirror. Add invitation actions only with explicit approval and the preflight invitation ID and fingerprint plus `reissue_to`. The old invitation is revoked and audited and a replacement enters the existing invitation outbox. Leave unaffected invitations alone. An already applied or stale manifest fails its expected-state checks.

7. Apply the reviewed manifest while writers are stopped. Re-run read-only preflight to check the result, then apply the ownership constraints and verify the schema.

   ```powershell
   .\venv\Scripts\python.exe -B manage.py remediate_email_ownership --apply-manifest approved-email-actions.json --confirm-writers-paused
   .\venv\Scripts\python.exe -B manage.py remediate_email_ownership --dry-run
   .\venv\Scripts\python.exe -B manage.py migrate accounts 0012_email_ownership_constraints
   .\venv\Scripts\python.exe -B manage.py check_email_ownership
   .\venv\Scripts\python.exe -B manage.py remediate_email_ownership --dry-run
   ```

   The Google hold and traditional release occur in one transaction. The hold occupies the one authoritative ownership row on the approved Google account, with workspace use blocked until fresh verified Google authentication presents that address on the preserved UID. Existing verification and recovery links for changed users lose authority. The traditional account signs in with its existing username and password and verifies a different address.

   To release a stranded hold, obtain fresh preflight and approve an action with that account's `id`, `expected` fingerprint, and `"action": "google_release_hold"`. Use the same writer freeze and manifest command. The action removes only the unverified hold and its reservation state, revokes affected grants and sessions, and preserves the Google UID. The account remains blocked until the UID presents a fresh, available, verified Google address. Once released, any eligible claimant may acquire the former address through the normal uniqueness rules.

## Reopen and validate

- Confirm `check_email_ownership` passes and preflight shows no duplicates, noncanonical values, multiple rows, or unexplained mirror mismatches. Verify all preexisting Google-linked accounts without fresh proof are marked reconciliation-required. They retain their email rows, but their email cannot authorize recovery or ordinary workspace access. Cached provider metadata is informational.
- Keep the old writers fenced. Select the approved commit for a manual Render deployment. Before admitting traffic, verify the new image and administrative login in the isolated operator environment against the migrated target under the approved cutover access. Restore runtime connectivity only for the approved version, verify that Django startup has no pending ownership migrations, and immediately verify the administrative dashboard and authentication on the live origin. If the existing service cannot isolate the old image or safely stage the new one behind the fence, stop the cutover until the operator has a tested credential handoff.
- Compare stable IDs, roles, provider UIDs, memberships, documents, keys, signatures, and historical reference counts with the preflight snapshot.
- Confirm Global Admin dashboard and Django Admin access before admitting ordinary traffic.
- Confirm the held address cannot be claimed by traditional registration or another Google UID. Reclaim through fresh authentication as the bound Google UID. Sign in as the reset traditional account and verify a different email.
- Confirm verified-owner password reset, explicit invitation acceptance, PNG onboarding, and an existing signing QR/document verification workflow. Resume email workers once the new app and schema are active.
- PostgreSQL and SQLite enforce one row per user, case-insensitive uniqueness, primary ownership, and the lowercase ASCII storage shape with a single nonempty `@` split. The application validates full email syntax and IDNA canonicalization, proof, provider ownership, mirror synchronization, and request access. Invalid ownership fails closed and is reported by preflight. Treat raw SQL and unapproved bulk writes as operator-level access.
- Future migrations that rebuild Allauth's EmailAddress table must recreate the application-owned objects and run `check_email_ownership`. For a database already at `0012`, an authorized operator can restore missing objects with `check_email_ownership --restore-missing --confirm-writers-paused`. It checks canonical data before recreation and refuses to overwrite incorrectly defined objects.

## Rollback limits

Keep writers paused during rollback. Migration `0012` can remove its indexes and checks. Removing constraints does not restore addresses, sessions, invitations, or email grants consumed by cleanup. A restore before reopening can recover pre-cutover state at the backup boundary. Once users have made new writes, reconcile forward or follow a deliberately approved restore plan that accounts for those writes. Previously submitted email cannot be recalled. Invalidate or replace affected grants through the ownership workflow.

## Disposable PostgreSQL race suite

Use the existing local target and role in the guarded runner instructions. Set `VERIMEET_PG_TEST_PASSWORD` using the SecureString procedure in [the runner guide](postgres-concurrency-tests.md). Confirm that the named database is disposable. The run migrates and flushes it.

```powershell
.\venv\Scripts\python.exe -B -m accounts.run_postgres_department_tests --check-config
try {
    .\venv\Scripts\python.exe -B -m accounts.run_postgres_department_tests --run --confirm-disposable verimeet_concurrency_test accounts.test_postgres_email_ownership
    if ($LASTEXITCODE -ne 0) { throw "PostgreSQL race suite failed ($LASTEXITCODE)" }
}
finally {
    Remove-Item Env:VERIMEET_PG_TEST_PASSWORD -ErrorAction SilentlyContinue
}
```
