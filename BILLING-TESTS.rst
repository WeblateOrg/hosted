Step 08 billing integration tests
================================

Run from the Hosted checkout. Use the same Linux development packages
as the billing workflow, including PostgreSQL client tools, gettext,
libicu-dev and the invoice rendering libraries. Install uv and use Python
3.13 or 3.14. Allow loopback connections. Set PGHOST, PGPORT, PGUSER and
PGPASSWORD for a disposable PostgreSQL instance with CREATEDB. The defaults
are 127.0.0.1, 5432 and postgres. A local socket directory also works.
Do not use production settings, data, payment keys or a shared database role.

The default checkout paths are this repository and its siblings website
and weblate. Override them with --hosted, --website and --weblate.
An omitted ref uses the working tree including local edits. An explicit
ref must resolve in its local Git repository. The runner checks it out
in a private temporary clone. Fetch PR heads into local refs first.

.. code-block:: console

   git -C ../website fetch origin pull/NUMBER/head:refs/heads/candidate
   python3 scripts/billing_integration.py smoke --website-ref candidate
   python3 scripts/billing_integration.py full --scenario test_notice

The default runner creates temporary uv environments from the application
lockfiles and installs time-machine in each. Hosted imports the selected
core source ahead of the installed distribution and checks its location
and policy version. For local iteration only, --hosted-python and
--website-python accept prepared interpreter paths with the development
dependencies and time-machine 2.19.0. These overrides also apply to previous
revisions. Use the default environments for candidate verification.

The runner migrates two template databases, runs website sync_packages
and clones each database per scenario. Hosted uses the website database
directly through payments_db. The applications exchange signed messages
through threaded loopback WSGI servers. Test commands run in the same
Django processes. The coordinator advances UTC time on both sides and
invokes scheduled tasks directly. Hosted uses eager Celery with a memory
broker, so tasks dispatched with .delay() run inline. These gates do not
test broker delivery, live Celery workers or beat scheduling. No Redis,
OIDC service, real SMTP server or payment account is needed for these gates.
The ordinary Hosted CI suite retains its Redis service.

Gates and deployment candidates
-------------------------------

* **contract** runs the existing merged-release producer and consumer
  plus signed live exchanges and lost-release recovery. Missing release
  output, missing required tests, skips and empty selections fail the run.
* **smoke** covers migration, automatic payment and recovery plus first
  purchase with retained and withdrawn consent.
* **full** includes contracts, all lifecycle and failure scenarios, and the
  website's test_hosted modules on PostgreSQL. The normal repository suites
  retain detailed core policy, billing lock and Hosted unit tests.
* **compatibility** starts each combination of previous and candidate
  applications on clean schemas. It seeds historical payments and invoice
  evidence, registers the pair, checks legacy snapshots, upgrades previous
  workers and populated databases in website-first order, then transfers
  authority and renews. Each combination separately runs a due local
  renewal through the website payment endpoint with rollout switches at
  their defaults. Another case preserves a due Step 06 reservation across
  both upgrades. Every worker checks declared and effective defaults before
  scenario configuration. The gate includes restart and pause recovery.

The baseline is Hosted 49fc1d8d and website 13474f1d9 with policy-capable
core fdd768e5561. Mixed releases exchange snapshots with activity disabled.
Do not run older workers on databases after ownership transfer. A pause
keeps cancellation, settlement, publication and notification recovery live.

For a deployment, use a reviewed harness commit. Record the three candidate
SHAs and the three previous deployment SHAs. Run both commands and compare
the resolved SHAs in the log against the deployment manifest.

.. code-block:: console

   python3 scripts/billing_integration.py full \
     --hosted-ref "$HOSTED" --website-ref "$WEBSITE" --weblate-ref "$CORE"
   python3 scripts/billing_integration.py compatibility \
     --hosted-ref "$HOSTED" --website-ref "$WEBSITE" --weblate-ref "$CORE" \
     --previous-hosted-ref "$OLD_HOSTED" --previous-website-ref "$OLD_WEBSITE" \
     --previous-weblate-ref "$OLD_CORE"

Do not accept dirty checkouts, --scenario filters or skipped requirements
as deployment evidence. The script itself always comes from the launching
checkout. In GitHub Actions use **Billing integration** manual dispatch.
The hosted input selects both the test runner and the Hosted application.
Use full commit IDs for deployment or refs/pull/NUMBER/head for a PR.
The previous commit objects must be reachable in the full checkout.

Relevant Hosted PRs run contract and smoke against a pinned website revision
that includes the clean-install community package fix. Update that pin when
adopting a new baseline. The weekly workflow runs full and compatibility
against the main branches of website and core.
Website PRs call the reusable workflow at a reviewed Hosted commit and pass
the same SHA as the Hosted checkout. Keep the two pins in sync.

Public checkouts use contents read with checkout credential persistence
disabled. No secrets are passed to PRs. If a dependency becomes private,
the public gate will fail checkout. Run trusted revisions locally with
authorized checkouts or provision a separate protected job for reviewed
SHAs using a read-only GitHub App limited to those repositories. Isolate
source retrieval from execution, remove checkout credentials and never
expose private source or credentials to an untrusted PR. Do not execute
PR code in pull_request_target.

Acceptance and runbook mapping
------------------------------

Follow the Hosted README and website HOSTED-SYNC.md sections named below.
Names beginning with test_ identify pytest cases in the Hosted scenarios
unless a repository module is named.

* **06 registration and activation**. test_deferred, test_split_payers,
  test_outstanding, test_purchase and test_contract check identity,
  owner association, complete inventory transfer, preview, apply, verify,
  replay and first purchase. test_snapshot_recovery removes an owner
  after an outage. Website test_hosted_checkout covers Libre, termination,
  expired trials, draft reuse, ambiguous obligations and late transfers.
* **06 release and recovery**. test_release loses a committed reply and
  executes queued resolution. The paired WebsiteReleaseContract and
  WebsiteContractTest cover the four resolution outcomes and merged
  history. Website test_hosted_release and Hosted ReleaseRecoveryTest
  cover races, invalidation, deleted workspaces and conflicting aliases.
* **06 purchases and publication**. test_plans, test_prepaid, test_vat
  and test_renewal compare plan changes, prepaid coverage, invoiced EUR
  totals, discount and VAT, acknowledgements and recovery. Hosted
  EntitlementTest covers grace, expiry and queued removal.
* **07 authority and consent**. test_without_consent, test_purchase,
  test_cancel_after_submit, test_interrupted and test_merge check
  historical parents, withdrawal, cancellation and immutable authority.
  A payment received after cancellation retired its authorization stays
  accepted with a paid invoice and a checkout review flag. It grants no
  coverage pending manual review. If cancellation follows processing but
  precedes publication, the single extension must reach Hosted. Neither
  case can submit another charge.
  Weblate billing/test_policy.py and billing/test_locks.py guard the
  local policy and reservation race. Hosted CheckoutTest covers browser
  returns and legacy payment ownership.
* **07 renewal and reconciliation**. test_renewal requires one provider
  POST using the original parent, lookup of the same child after restart,
  one processed receipt and paid invoice, one extension, a pending
  publication after outage, durable Hosted application after a lost reply
  and equal acknowledged revisions after replay. Historical payments,
  invoices and the unrelated control must survive. test_failure,
  test_retry_limit and test_concurrent cover missing authorization,
  uncertainty, annual boundaries, backoff, exhaustion, allowlists,
  concurrent schedulers and competing manual checkout. The winner holds
  its transaction open after inserting a payment until PostgreSQL confirms
  the other transaction is blocked. Both checkout orderings must settle
  one payment and publish one coverage extension.
* **07 activity, notices and CRM**. test_conflict, test_project, test_notice
  and test_failure cover activity suppression, empty workspaces, stale
  evidence, failed dispatch, recovery, cancellation and independent
  interaction and attachment retries. A successful customer warning
  starts the deadline and must appear only once. Website
  test_hosted_recurring and test_hosted_checkout_concurrency exercise
  detailed generation, reminder, merge, locking and archive races.

Adding scenarios and diagnosing failures
-----------------------------------------

Add a pytest function to scripts/billing/scenarios.py. Use the pair
fixture and the existing reserve or transfer helper. Put Django operations
in hosted.py or website.py. Generate inventory and signed payloads with
the applications. Pass identifiers and observations over the private
worker pipes. Keep assertions independent of implementation calculations.
Advance pair.now for deadlines and use bounded barriers for races.
Give parameters stable IDs and add each required variant to the manifest
in scripts/billing_integration.py. Unfiltered gates check collected IDs
and completed JUnit cases. Missing, duplicate, skipped or expected-failure
cases invalidate acceptance evidence.

Reproduce the failing pytest ID with --scenario and the logged revisions.
The log identifies each application operation and prints the recovery
summary. Inspect the first worker traceback and the expected and actual
state. Temporary databases, signing material, provider journal, inventories,
messages and attachments are discarded on normal exit. Do not upload
these files. After an interrupted local run inspect the disposable server
for abandoned s8_ and step08_ databases before reusing it.

Remaining manual sandbox checks
-------------------------------

The ThePay adapter inspects prepared requests and simulates payment
creation, saved authorization, errors, timeouts and detail lookup. It
does not verify provider credentials, mandate validity, 3-D Secure, webhook
authenticity or delivery, refunds, actual settlement timing or bank feeds.
A missing lookup after an uncertain submission remains a review hold.
Never clear the submission claim to force another charge.

Verify real sandbox authorization, delayed callbacks, refunds and bank
reconciliation with the provider. Review historical payer and discount
evidence and exceptions manually. Check OIDC, localized navigation and
invoice downloads, HTTPS, proxy and firewall configuration, worker rollout
and draining, beat cadence, monitoring, mail delivery, CRM permissions and
storage durability on the deployment. Worker tests restart at committed
boundaries. They cannot establish exactly-once SMTP delivery across a crash
after acceptance. Check mail logs before manual replay. Production transfer
still requires explicit approval.
