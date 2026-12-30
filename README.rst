Hosted Weblate customizations
=============================

.. image:: https://github.com/WeblateOrg/hosted/actions/workflows/test.yml/badge.svg
   :target: https://github.com/WeblateOrg/hosted/actions/workflows/test.yml

.. image:: https://codecov.io/gh/WeblateOrg/hosted/branch/main/graph/badge.svg
   :target: https://codecov.io/gh/WeblateOrg/hosted

These customizations are used on the `Hosted Weblate service
<https://weblate.org/hosting/>`_.

You can use them as an example of how to customize `Weblate
<https://weblate.org/>`_, but they are not intended for general use.

If you think something should be part of Weblate, please open an issue.

.. image:: https://s.weblate.org/cdn/Logo-Darktext-borders.png
   :target: https://weblate.org/
   :alt: Weblate
   :height: 55px

Part of `Weblate <https://weblate.org/>`_ — a privacy-respecting localization platform built on open-source foundations.

Hosted billing snapshot rollout
-------------------------------

Deploy the website schema and signed POST /api/hosted/ endpoint described
in WeblateOrg/website's HOSTED-SYNC.md first. Verify both deployments use the
same shared payments database, PAYMENT_SECRET, and synchronized clocks. Deploy
the Hosted migrations to the default database and update all web, Celery worker
and beat processes. To deploy both releases ahead of cutover, set
``PAYMENT_HOSTED_PRE_CUTOVER_COMPATIBILITY=True`` in website settings before
starting any web or management process on the new release. It defaults to
false. Keep ``PAYMENT_SNAPSHOT_ENABLED=False`` and ``PAYMENT_CHECKOUT_PAUSED=False``
on Hosted during this period. Customers can continue purchasing while operators
audit the inventory.

#. Run the inventory on Hosted before the maintenance window. Transfer the resulting
   file to the website operator and run the audit using the release containing the
   cutover commands. The website command can run as a separate management process
   before switching the serving website release. Both commands are read-only.

   .. code-block:: sh

      weblate hosted_cutover inventory --format=json > hosted-inventory.json
      python manage.py hosted_cutover audit --hosted-inventory hosted-inventory.json --format=json > audit.json

   Deploy the website release with signed billing lookups before enabling the
   updated Hosted workers. Export a fresh version 3 inventory. The report
   summary counts unpaid active Libre hosting, trials and never-paid terminated
   billings separately. Inspect the remaining ``new_customer`` entries and
   outstanding payments. Unfinished attempts alone do not trigger background
   registration. Deferred billings first register at checkout. An existing website
   link or processed payment keeps a billing in synchronization, including
   after trial expiry. Previously registered trials retain their service and
   customer IDs. An unresolved outstanding payment blocks creation of a fresh
   customer. Before cutover, drain queued ThePay notifications on the website
   with ``process_payments``. Preview ``cleanup_services --payments-only`` and
   apply with ``--delete`` or wait for the weekly run. Export a fresh inventory
   and use ``hosted_cutover payments --hosted-inventory hosted-inventory.json``
   on the website to review remaining attempts before merging customers.

   Both website modes write the complete report before returning a nonzero status
   for blocking findings. Omit the format option for a human-readable report.
   Treat reports as internal: they contain payment UUIDs that may grant access
   to grandfathered payments.

#. Resolve historical findings. For ``multiple_payers``, follow the website's
   `payer reconciliation procedure <https://github.com/WeblateOrg/website/blob/main/HOSTED-SYNC.md#review-multiple-payers>`_
   to distinguish duplicate customer records from payments by different customers.
   Wait until checkout is paused before merging confirmed duplicates in CRM.

   Deploy the website payment classification changes before updating Hosted.
   The inventory retains rejected and cancelled attempts for diagnosis.
   These attempts alone do not establish a payer or prevent deferral.
   Investigate a failed payment recorded as successful, a positive invoice
   without a recoverable payer, or an unusable recurring pointer on a
   nonterminated billing before cutover. Check the original payment and
   recurring links in the website reconciliation report before editing history.

   The inventory labels each UUID by its source:
   billing history, the recurring pointer, or an invoice. The website also checks
   processed billing tags and recurring-payment links. If a successful Hosted
   payment event identifies a missing UUID, review the billing, payer and origin.
   Copy only approved entries from the audit's ``review_references`` array into
   ``reviewed.json``, for example
   ``[{"billing": 42, "payment": "12345678-1234-4234-8234-123456789abc", "customer": 17}]``.
   Preview and then apply the same file on Hosted:

   .. code-block:: sh

      weblate hosted_cutover recover --reviewed reviewed.json
      weblate hosted_cutover recover --reviewed reviewed.json --apply

   Recovery rechecks live evidence and appends verified references under a billing
   lock. Investigate unavailable or conflicting payments, paid billings without
   evidence and incompatible customer origins with the website operator. An
   incompatible origin blocks checkout and recurrence for the affected billing.

#. Set ``PAYMENT_CHECKOUT_PAUSED=True`` across Hosted web instances, drain requests
   already in flight, then repeat the inventory and audit. Leave ``PAYMENT_ENABLED``
   at its deployed value. Payment returns, settlement and automatic recurrence
   continue. Finish open checkouts, reconcile pending provider attempts, wait
   for ordinary accepted payments to settle, and review outstanding website
   invoices. Manually reconcile payments marked for review before cutover.
   Configure the same reviewed ``PAYMENT_LEGACY_PAYMENT_IDS`` on both applications
   for outstanding legacy payments that must retain access; remove them after
   settlement. Hosted checks the signed-in original payer on return. A listed
   UUID grants bearer access to the payment on the website. For a
   website-only billing, confirm deletion in Hosted before replaying the last
   snapshot as terminated, unpaid and without administrators. Use a strictly newer
   snapshot timestamp and sign the replay as documented in HOSTED-SYNC.md.

#. With checkout still paused and the reviewed exception lists in place, set
   ``PAYMENT_HOSTED_PRE_CUTOVER_COMPATIBILITY=False`` across the website deployment,
   including the process running verification. Wait for all website instances
   to pick up the setting. Then enable
   ``PAYMENT_SNAPSHOT_ENABLED`` on Hosted web, worker and beat processes. Run
   ``weblate sync_hosted_billings`` and wait for queued snapshots, including
   terminated billings with existing links or payment evidence. Wait for deletion
   acknowledgements, then export and transfer a fresh inventory and run this
   check on the website:

   .. code-block:: sh

      python manage.py hosted_cutover verify --hosted-inventory hosted-inventory.json

   Verification checks customer associations, acknowledgement timestamps,
   ownership and deletion state, outstanding payments and legacy exceptions.
   It requires an inventory generated within the last 15 minutes. A pending
   first sign-in is informational; a known identity missing its grant needs
   attention. Settlement, recurrence and administrator changes can overtake
   the export. Retry with a fresh inventory. If timestamps still differ,
   synchronize the affected billing and wait for acknowledgement. Resolve
   persistent payer and ownership conflicts and unacknowledged deletions.
   Export and transfer a fresh inventory, then rerun the website verification
   command above. Keep checkout paused while resolving verification failures
   after synchronization starts. Restore ``PAYMENT_CHECKOUT_PAUSED=False`` only after
   ``hosted_cutover verify`` exits successfully on that inventory.

During rollout, measure daily reconciliation time and lookup latency. Inspect
the PostgreSQL execution plan with buffer statistics for a representative
200-ID payment lookup with no matches before changing the schedule or adding
a payment metadata index.

Retry an individual billing with ``weblate sync_hosted_billings BILLING_ID``.
Monitor worker errors and association conflict logs. When a linked billing reports
``payment_customer_conflict``,
compare the logged customer ID with the payer IDs of the referenced payments.
Correct the association or historical references with the website operator and
rerun synchronization for that billing. Hosted immediately resends the operational
snapshot with empty payment references so administrator removals can proceed.
Daily reconciliation refreshes usage and permissions and retries durable deletion
snapshots. Preserve the integrations sync table across deploys.

Before merging a former Hosted customer into a Dedicated or Support customer,
run ``weblate sync_hosted_billings BILLING_ID`` for each affected billing.
Wait for delivery and export a fresh inventory. Confirm that each billing is
terminated, its ``customer_id`` identifies the source customer, and
``acknowledged_at`` matches the new ``snapshot_at``. Resolve any discrepancy
before merging. Keep the Dedicated or Support customer as the destination.
Only its owners and invitations survive.

After the merge, repeat synchronization and the acknowledgement check for
each transferred service. Verify the destination customer ID in the fresh
inventory. If a migrated billing becomes active or starts a trial, review
``migration_reactivated`` with the website operator before enabling checkout.
Confirm the customer's intent, payer origin and access to all related
services. Correct unintended reactivations in Hosted. Keep website ownership
in place until the review is complete and rerun verification after resolution.

Hosted processes payments and recurrence. Before CRM staff issue a Hosted
renewal invoice, verify its EUR amount, period and plan and confirm the linked
customer has the Hosted origin. The invoice payment keeps its fixed total and
later plan-priced renewals calculate applicable VAT.

Commercial and access changes queue delivery after commit. Usage-only changes
can take until the daily reconciliation to appear. Newly granted owners may
need to sign in and retry after synchronization. Removals take effect on the
website when it accepts the updated administrator set.

Keep failed initial checkouts available for retry. Before manually removing an
abandoned terminated billing, verify it has no projects, invoices, historical
payment references or outstanding shared payments. Delete through Django and
verify the website acknowledged the final snapshot with empty administrators.

Interactive checkout on an existing synchronized billing requires an active
human user with an unrestricted workspace team membership granting
``workspace.edit_members``. Global billing administrators and superusers need
that membership too. A new billing grants its purchaser workspace ownership.

Blocked trial upgrades
~~~~~~~~~~~~~~~~~~~~~~

For HTTP 409 ``outstanding_payment``, keep the trial billing and its projects
together. A checkout started before migration can block registration even
when the trial has no invoices. Background synchronization skips these
unlinked trials. Check the current evidence in the website Django shell,
substituting the original trial billing ID for ``42``.

.. code-block:: python

   from weblate_web.hosted_association import registration_evidence
   from weblate_web.payments.models import Payment

   billing = 42
   print(registration_evidence([billing]))
   for payment in Payment.objects.filter(extra__billing__in=[billing, str(billing)]):
       print(payment.created, payment.get_state_display(), payment.backend,
             payment.customer_id, payment.extra.get("period"), payment.invoice,
             payment.draft_invoice_id, payment.paid_invoice_id, payment.repeat_id)

Match each attempt to the Hosted payment initiation log and the private
website payment report. Check for provider activity, notifications, invoice
links and settlement holds. Reconcile pending or accepted payments first.
For an intended legacy purchase, follow the reviewed access procedure above
and resume the original checkout. For confirmed abandoned, unstarted attempts,
record cancellation on the website after review. Preserve the payment records.
When the lookup returns ``none``, retry checkout on the original trial.
If it returns ``history`` or ``linked``, synchronize the billing and verify
coverage before asking the customer to pay.

Coordinated staging acceptance
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Record the Hosted and website revisions, test time, and observed result for
each check. Use a shared staging payments database, test payment backend, OIDC
sign-in, and running synchronization workers.

* Complete a first purchase, including a retry after association lookup fails.
  Confirm one billing, one authoritative customer, and one settled payment.
* Buy for an existing billing and verify the shared customer ID is reused.
* Grant workspace administration, synchronize, and complete checkout as the
  new owner. Sign in from the website payment URL and verify the return URL
  identifies the same payment.
* Remove the last qualifying membership for that customer. Verify Hosted
  denies initiation and return immediately, then verify website access is
  denied once the revocation snapshot is acknowledged.
* Settle a CRM-issued renewal and verify Hosted extends the paid period once.
* Run a scheduled repeat without a browser session and verify Hosted settles it.
* Complete an inventoried legacy payment as the original payer during cutover.

Website-managed billing entitlements
------------------------------------

Hosted accepts complete commercial entitlement snapshots at
``POST /hosted/api/entitlements/``. The website owns the subscription and
purchased period. Hosted enforces the local plan and handles grace and removal.
This endpoint does not create billings, plans, customers, payments or invoices.

Sign the following JSON object with Django and send the resulting string as
the ``payload`` form field over HTTPS. Both deployments must share
``PAYMENT_SECRET`` and synchronized clocks. Signatures expire after five minutes.

.. code-block:: json

   {
     "version": 1,
     "billing": 42,
     "service": 123,
     "subscription": 456,
     "revision": 17,
     "plan": "40k",
     "state": "active",
     "paid_until": "2027-01-15T00:00:00Z"
   }

.. code-block:: python

   from django.conf import settings
   from django.core import signing

   form = {
       "payload": signing.dumps(
           snapshot,
           key=settings.PAYMENT_SECRET,
           salt="weblate.hosted.entitlement",
       )
   }

Version 1 requires exactly these fields. Identifiers and revisions are positive
integers. Use the existing Hosted billing primary key and the canonical slug
of a paid plan. Free plans bypass payment expiry in Weblate core.
The first accepted snapshot binds the billing to the website service. Replacing
the subscription within that service continues the billing's revision sequence.
Increase the revision for every change. Gaps are allowed.

For ``active`` and ``expired``, supply the purchased end excluding grace in
``paid_until``. Use an ISO 8601 timestamp with a date, time, optional fractional
seconds (up to six digits) and either ``Z`` or a numeric offset such as ``+01:00``.
Both states use the active Hosted lifecycle. Core calculates paid status
from the timestamp and its configured grace period. Normal removal scheduling
continues after grace. A paid renewal cancels pending removal.

Send JSON ``null`` for ``paid_until`` on ``terminated`` so no purchased time or
grace remains available. Explicit termination marks the billing
terminated and clears pending removal without deleting projects. A newer
active entitlement can reactivate the billing. Hosted workers recheck the
removal deadline under lock before processing queued billing removals.
Entitlements cannot undo project deletions already dispatched by a worker.

Responses and retries
~~~~~~~~~~~~~~~~~~~~~

HTTP 200 returns the applied identifiers and status.

.. code-block:: json

   {"billing": 42, "service": 123, "revision": 17, "status": "applied"}

An identical replay returns ``"status": "unchanged"`` without writing data
when the billing still matches the entitlement. Hosted verifies external
payment mode, paid plan slug, purchased end and lifecycle. Normal expiry,
grace, scheduled removal and completed removal after grace are allowed.
For a lost acknowledgement, sign the same snapshot again. JSON key order
does not matter. Preserve all values, including the timestamp representation.

Errors include ``error`` and ``retryable``. Conflicts include ``current_revision``.

.. code-block:: json

   {"error": "stale_revision", "retryable": false, "current_revision": 18}

* HTTP 400 reports ``invalid_payload``, ``unsupported_version``,
  ``invalid_state``, ``invalid_paid_until`` or ``free_plan``.
* HTTP 403 reports ``invalid_signature`` for missing, invalid or expired signatures.
* HTTP 404 reports ``unknown_billing`` (including deleted billings) or
  ``unknown_plan``.
* HTTP 405 reports ``method_not_allowed`` for non-POST requests.
* HTTP 409 reports ``stale_revision`` for older snapshots,
  ``revision_conflict`` for different content at the current revision,
  ``service_conflict`` for attempted reassignment at a higher revision or
  ``entitlement_drift`` when replay detects a changed billing. This includes
  a renamed plan slug. The website reports drift as ``revision_conflict``
  and blocks publication. Compare the stored snapshot and actual billing
  with the website record before clearing the block. Replaying a revision
  never repairs drift. A newer valid revision applies the complete snapshot.
* HTTP 503 reports ``entitlements_disabled``, ``not_configured`` (missing secret),
  ``merge_history_changed`` (the billing family changed repeatedly while
  acquiring locks) or ``application_failed``. These failures are retryable.
  Back off and sign the same revision again after recovery. Failed
  transactions leave the previous revision intact.

Do not automatically retry HTTP 4xx responses. Discard stale snapshots, resolve
conflicts and correct invalid data or signing configuration before resending.

Rollout
~~~~~~~

**Use test billings only.** This procedure tests the receiver alone.
For manual checkout use the reservation and activation sequence below before
enabling publication. Keep publication disabled in production until website
automatic renewal and cancellation migration are complete, financial evidence
has been reviewed, coordinated tests pass and operators approve cutover.

#. Deploy the integrations migration on the default database and update all
   Hosted processes. Leave ``PAYMENT_ENTITLEMENT_ENABLED=False`` (the default).
   This switch is independent of ``PAYMENT_SNAPSHOT_ENABLED``.
#. Verify the website service mapping, local plan slugs, shared secret and
   clocks. Review outstanding purchases and renewals for the selected billings.
   Hosted blocks new purchases, payment resumption and automatic renewals for
   external billings even when delivery is disabled. Local billings and new
   customers can continue checking out without a global checkout pause.
   Owners retain access to historical payments and invoices.
#. Enable ``PAYMENT_ENTITLEMENT_ENABLED`` on Hosted web instances. Deliver a
   first snapshot for a test billing and verify its external payment mode,
   plan, paid status and revision. Replay it and verify ``unchanged`` before
   expanding delivery. Monitor conflicts and retryable failures.
#. Only accepted snapshots convert billings. Hosted recurring payment runs
   skip external billings. To pause delivery, disable the switch. Existing
   external billings remain external and their paid periods continue to age.
   Preserve the entitlement state table and resume with the latest snapshots.

Late Hosted payments
~~~~~~~~~~~~~~~~~~~~

A payment started before conversion can still settle through the payment
provider. Hosted leaves it ``ACCEPTED`` and sets
``Payment.extra["hosted_reconciliation_required"]`` to ``true``. The customer
sees a review message. Neither the return page nor the periodic worker will
apply the payment to the billing, create an invoice or retry settlement.

Run ``weblate hosted_cutover inventory --format=json`` and filter
``outstanding`` for ``reconciliation_required: true``. This boolean reports
the review flag for each payment. Older version 3 exports omit the field.
An unflagged accepted payment may still be awaiting Hosted processing.
The text inventory also shows whether reconciliation is required.
Use the private inventory to identify the payment and billing and verify
the review flag. Reconcile the purchase with the website subscription
and provider records before resolving the payment manually. Retain the
financial evidence. Clearing the flag alone does not grant hosting time.

Keep the Hosted queued-removal guard until every worker runs a Weblate core
release that rechecks external removal deadlines under lock and the minimum
supported core version includes that fix.

Subscription reconstruction export
----------------------------------

While Hosted still manages billing, export its historical evidence for the
website subscription reconstruction command. Run either command on Hosted
and protect the output as financial data.

.. code-block:: console

   weblate hosted_cutover subscriptions > hosted-subscriptions.json
   weblate hosted_cutover subscriptions 42 57 > selected-subscriptions.json

Without IDs the command exports all existing billings, including terminated,
Libre and trial billings. Selected IDs are deduplicated and sorted. An unknown
ID fails the command before output begins. Use only a successfully completed
export because the command streams one JSON document to standard output.

This read-only export checks referenced UUIDs against the shared payments
database in batches. Contaminated references appear as invalid sources.
It does not send
snapshots, contact the website or change billing authority. Continue routine
snapshot synchronization separately. The version 3 cutover inventory remains
the input for audit and verification, including deleted billing records.

Version 1 format
~~~~~~~~~~~~~~~~

The JSON object contains ``version`` (1), ``generated_at``,
``time_zone``, ``snapshots_enabled``, ``plans`` and ``billings``. The website
uses Hosted's Django ``TIME_ZONE`` for invoice calendar boundaries. Generate
a fresh export if the file lacks ``time_zone``. The ``plans`` object maps
decimal Hosted plan ID strings to slugs, including unpublished plans. The
website uses it to interpret historical Hosted plan IDs in payment metadata.
Keep unknown IDs for manual review. A billing's current plan cannot establish
the plan used for a past purchase.

Each entry in ``billings`` contains the following evidence.

* ``id``, ``workspace_id``, ``plan_id``, ``plan`` (slug), ``state``,
  ``payment_mode``, ``is_libre``, the stored ``paid`` flag and nullable
  ``expiry`` and ``removal`` timestamps describe the current billing.
* ``customer_id``, ``snapshot_at`` and ``acknowledged_at`` come from the
  Hosted synchronization record and can be null. All timestamps use ISO 8601
  with a UTC offset. Before applying reconstruction, compare the export time
  and acknowledged snapshot with the website's latest service snapshot.
  Investigate missing or mismatched acknowledgements and regenerate stale
  exports after synchronization.
* ``recurring_payment`` is the current payment UUID or null. ``references``
  maps normalized UUIDs to lists of sources such as ``billing.all``,
  ``billing.recurring``, ``invoice:123`` and ``event:456``. ``received``
  lists UUIDs from receipt events. A reference alone can indicate an attempt
  or cancellation. ``invalid_sources`` identifies malformed evidence and
  ``unresolved_sources`` identifies invoices or payment events without a
  usable reference. The website resolves UUIDs against its payments database
  and checks payment status, ownership and missing records. A missing
  recurring key is normal. A present key with an empty, null or otherwise
  invalid value adds ``billing.recurring`` to ``invalid_sources``.
* ``inactive_recurring_notification`` and ``inactive_recurring_disable`` are
  nullable timestamps for the inactivity notice and planned cancellation.
  The recurring UUID can remain present until the deadline. Reconcile any
  pending cancellation before transferring renewal authority.
* ``invoices`` contains every local invoice ordered by ``start``, ``end``
  and ``id``. Each includes ``payment`` (UUID or null), ``ref``, ``amount``
  and ``currency``. Both dates are **inclusive** calendar dates in
  ``YYYY-MM-DD`` form. For example, 2024-02-01 through 2024-02-29 covers
  all of February. Only the website should convert to an exclusive end,
  if needed, by adding one day. Gaps remain gaps.
* ``events`` is ordered by ``timestamp`` and local ``id``. Each entry has
  an ``event`` name and, when recorded, ``payment_id``, ``plan_id``,
  ``old_plan_id``, ``new_plan_id``, ``period``, ``automatic``, ``outcome``
  and ``review_required``. Period codes are ``m`` (monthly), ``q``
  (quarterly), ``b`` (six months) and ``y`` (yearly). Payment, plan change,
  termination and recurring disablement events retain their original order.
  Hosted does not always record reactivation explicitly. A later receipt
  alone does not establish reactivation or a new invoice period.

When reviewing the event history, account for these transitions.

* A ``merged`` event records ``source_billing_id`` and ``target_billing_id``
  when available. Follow the sequence of merges when payment metadata
  references an earlier billing. Invoices, references and logs move to the
  destination. Billing names are omitted.
* ``inactive_recurring_scheduled``, ``inactive_recurring_cleared`` and
  ``disabled_recurring`` preserve ``notification`` and ``planned_disable``
  timestamps when recorded. Clearing a schedule leaves renewal enabled.
* ``automatic_termination`` identifies the final billing termination marker
  from the removal task. Individual project removals are excluded.

Website checkout and manual subscriptions (step 06)
----------------------------------------------------

**Sandbox workspaces only.** A reservation freezes local purchases, plan
changes and repeat charges. It grants no coverage. The billing remains local
until Hosted commits a matching commercial entitlement. Existing trial,
Libre and purchased access follow the normal expiry, grace, limits and
removal rules during the transition. A delayed payment cannot reverse
project deletion already dispatched by a worker.

Deployment and prerequisites
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

#. Deploy the website checkout branch and migrations to all website workers.
   Run ``./manage.py sync_packages``. Keep both ``HOSTED_CHECKOUT_ENABLED``
   and ``HOSTED_ENTITLEMENTS_ENABLED`` false and both allowlists empty.
   Disable pre-cutover compatibility. Use isolated databases, sandbox payment
   providers, test OIDC accounts and synchronized clocks.
#. Deploy Weblate core with the policy interface below before reserving.
   Install the Hosted integrations migration on the default database and
   update every Hosted web, scheduler and worker process. Drain older workers.
   This release needs no shared payment schema changes.
#. Leave ``PAYMENT_WEBSITE_CHECKOUT_ENABLED=False`` (default) in production.
   The existing ``PAYMENT_SNAPSHOT_ENABLED``, ``PAYMENT_ENTITLEMENT_ENABLED``
   and ``PAYMENT_CHECKOUT_PAUSED`` switches remain independent. Ownership
   checks and durable reservations apply even when checkout is disabled.
   Never roll back to workers that ignore the reservation table.
#. On staging set ``PAYMENT_WEBSITE_URL`` to the trusted HTTPS website base
   (default ``https://weblate.org``) for snapshot and user sync and localized
   subscription links. Configure the separate legacy ``PAYMENT_REDIRECT_URL``
   for the sandbox too. Verify both installations use the same test payments
   database and ``PAYMENT_SECRET``. Set the website ``HOSTED_ENTITLEMENTS_API``
   to the staging Hosted receiver. Enable Hosted snapshots, the receiver
   and website checkout on staging. Only the operator command reserves a
   workspace.

Required Weblate core interface
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The current Weblate 2026.12.2 release lacks the following interface.
Reservation refuses to run with ``core_policy_required`` until core exposes
``weblate.billing.models.BILLING_POLICY_VERSION = 1`` and the deployment sets
``BILLING_POLICY = "wlhosted.integrations.authority"``. Core must import this
optional provider at runtime and retain existing behavior when unconfigured.

* Call ``allows_local(billing)`` after locking and reloading the billing
  before commercial mutations. Cover detail POSTs, plan and Libre changes,
  termination, extensions, recurring cancellation, both sides of merges in
  primary key order, billing and invoice admin writes and bulk actions.
  Reject stale forms. Keep normal workspace membership and invoice access.
* Guard renewal messages, inactivity checks, scheduled cancellation and
  termination-time clearing of recurring references with the same predicate.
  Continue trial and Libre lifecycle checks, paid expiry and removal.
  Recheck current removal deadlines and coverage under lock before dispatch.
* In billing detail, status and overview templates use ``authority(billing)``
  (local, reserved, external or inconsistent). For protected billings hide
  local payment forms, recurring badges and commercial actions. Offer the
  link from ``checkout_url(billing, user)`` only when present and otherwise
  show a translatable unavailable state. Keep the existing permission checks.
  The Hosted checkout view also handles bookmarked billing selectors.

Select and activate a test workspace
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Use the Hosted billing ID (42 below). Record the website service ID (123)
returned by registration separately from the customer ID. Registration
synchronously posts a complete signed snapshot even for a deferred trial,
Libre or terminated workspace. It does not initiate a payment. Skip
registration if the current association is already fully acknowledged.

.. code-block:: console

   weblate hosted_checkout register --billing 42 --reason "Step 06 sandbox" --apply
   weblate hosted_checkout status --billing 42 --format=json
   weblate hosted_cutover inventory --format=json
   weblate hosted_checkout reserve --billing 42 --service 123 --reason "Step 06 sandbox" --format=json
   weblate hosted_checkout reserve --billing 42 --service 123 --reason "Step 06 sandbox" --apply
   weblate hosted_checkout status --billing 42 --format=json

Mutating commands preview by default. Review the identities, workspace UUID,
administrators, payment families and current plan. Resolve pending payments,
unpaid invoices, open quotes, ambiguous payers and provider attempts before
proceeding. The website performs the invoice and quote checks at activation.
Do not treat a successful Hosted reservation as clearance to activate.

Expect ``would_reserve``, then ``reserved``. A repeated reservation for the
same pair returns ``already_reserved``. Compare ``snapshot_at`` with
``acknowledged_at`` and the website service snapshot. Retry synchronization
with ``weblate sync_hosted_billings 42``. Resolve any association conflicts
before continuing. Review ``CheckoutAudit`` and retain the reservation and
sync records across restarts.

For merged billings, select the final destination. Hosted walks structured
merge events backwards in the same order as website reconstruction. For
example, transfers from 40 to 41 and then 41 to 42 allow legacy payments
tagged with 40 or 41 on billing 42. The payment must belong to the same
customer. Leave the original tags and recurring authorizations intact.
Check the full subscription export for conflicting destinations, missing
identifiers, remaining source history and customer mismatches. An emptied
source can retain documented rejected attempts only if they are final and
require no review. Reconcile outstanding payments on every source before
reservation. Hosted checks the evidence again on first entitlement delivery
and during release preparation and confirmation.

For a missing source, verify the retained deletion snapshot for the same
billing and customer, or find a processed payment tagged with the source
ID in the destination's payment, invoice or receipt references. Proof for
40 follows the documented path through 41 to 42. A separate missing source
merged into 42 needs independent proof. A merge event alone cannot establish
that a deleted billing had no commercial history. Resolve
``unverified_merge_source`` by investigating the original transfer and
recovering the missing records. Contradictory deletion or payer evidence
blocks the transition even when a transferred payment exists.

A ``noncanonical_billing_tag`` finding means a payment record identifies
this billing or a merge source using a spelling the website cannot verify.
Check outstanding ``NEW``, ``PENDING`` and ``ACCEPTED`` payments as well as
historical records.
For billing 42, the website accepts the integer ``42`` and string ``"42"``.
Hosted also discovers legacy strings with leading zeroes or non-ASCII
decimal digits, including excessive padding that makes a tag invalid for
local routing. Review the original payment, payer, recurring family and
transfer records in the shared database. Preserve the original tag and
keep the transition paused until the discrepancy is reconciled with the
website. Repeat the dry run before applying. If release was already
confirmed, keep the pending UUID and repeat recovery after reconciliation.

Hosted checks aliases once per cutover recovery batch and again for each
individual financial transition. Before adding an index, measure the alias
query on a production-sized staging copy with representative payment
metadata. Compare the execution time and buffers read for the batch.

An accepted Hosted payment with an explicitly invalid billing ID remains
accepted with ``hosted_reconciliation_required`` set. Locate the original
tag in the outstanding inventory and reconcile it manually. An absent tag
can still identify a historical initial purchase.

Hosted also holds an accepted payment when the billing is linked to a
different, verified Hosted customer. Compare both customer records with
the website association and provider evidence.

If the association is missing, disputed or points to an unavailable
customer, check the payment in the outstanding inventory.

* **Held payments** (``reconciliation_required: true``) require manual
  reconciliation. The worker skips them even after synchronization
  corrects the association.
* **Unflagged payments** are eligible for automatic retry when
  ``hosted_reconciliation_required`` is absent or false in ``Payment.extra``.
  Check the latest snapshot acknowledgement and run
  ``weblate sync_hosted_billings 42`` with the affected billing ID.
  Once the association matches the payer, verify settlement on the next
  worker run.

The rejection worker and browser return both lock the Hosted billing
before the shared payment. If the Hosted log committed but writing the
payment marker failed, rerun the worker. It checks for the existing log
before recording the rejection. A rejected payment with an invalid billing
tag gets a single error log with a hashed reference and the terminal
``billing_rejection_logged`` marker. Investigate it without attributing
the rejection to a workspace.

Every reserved snapshot on ``POST /api/hosted/`` includes the positive JSON
integer ``"website_checkout_service": 123`` (maximum 2147483647). Unreserved
snapshots omit it. The existing ``weblate.hosted`` signing salt, fresh
signatures, strictly increasing capture timestamps and complete administrator
replacement remain in effect. An acknowledgement confirms association and
timestamp only. The authenticated website landing page decides availability
and checks customer ownership. Hosted links there explicitly using the
locale and billing ID, for example ``/en/subscription/hosted/42/``.
Automatic redirects could loop while the website still sees local authority.

Export a fresh complete inventory privately after the reservation is
acknowledged. Copy the completed file securely to the website environment.

.. code-block:: console

   umask 077
   weblate hosted_cutover subscriptions > hosted-subscriptions.json

Run the following on the website. For commercial history require verified
``synchronized`` reconstruction, matching dates, discounts and recurring
source. For a first purchase verify empty commercial history and the
expected ``deferred`` result. Skip reconstruction writes for empty history.
Never create a placeholder subscription or publish a free plan.

.. code-block:: console

   ./manage.py reconstruct_hosted_subscriptions --hosted-inventory hosted-subscriptions.json --billing 42
   ./manage.py reconstruct_hosted_subscriptions --hosted-inventory hosted-subscriptions.json --billing 42 --apply
   ./manage.py reconstruct_hosted_subscriptions --hosted-inventory hosted-subscriptions.json --billing 42 --verify
   ./manage.py activate_hosted_checkout --service 123 --billing 42 --hosted-inventory hosted-subscriptions.json --reason "Step 06 sandbox"
   ./manage.py activate_hosted_checkout --service 123 --billing 42 --hosted-inventory hosted-subscriptions.json --reason "Step 06 sandbox" --apply

Require ``would_activate`` before applying. Review blocking findings and
regenerate stale exports. Once activated, enable website entitlement
publication with ``HOSTED_ENTITLEMENTS_ALLOWLIST = {(123, 42)}`` and
``HOSTED_ENTITLEMENTS_ENABLED = True``. Run
``./manage.py reconcile_hosted_entitlements --service 123``. Expect
``missing`` until a first purchase settles. For commercial history confirm
the acknowledged revision and an external snapshot before proceeding.
Enable ``HOSTED_CHECKOUT_ALLOWLIST = {(123, 42)}`` and
``HOSTED_CHECKOUT_ENABLED = True`` last.

Coordinated acceptance test
~~~~~~~~~~~~~~~~~~~~~~~~~~~

#. Repeat the procedure with a fresh trial, Libre workspace, eligible
   terminated workspace and a reconstructed paid workspace. Compare with
   an unreserved control. Sign in as an owner, test an unrelated user and
   revoke an administrator. Verify both systems remove access after sync.
#. Use the website landing page to buy monthly 40k. Leave a draft pending,
   resume it and settle once. Run ``./manage.py process_payments`` and the
   entitlement reconciliation command. Confirm exactly one website invoice,
   one website subscription, a matching service and revision in Hosted
   ``BillingEntitlementState``, external payment mode and matching limits.
   Verify the website receives the external snapshot. Compare exclusive
   purchased end times in UTC and check grace independently.
#. Renew manually, then switch to annual billing. Verify each period starts
   at the preceding purchased end. Upgrade to 160k during the paid period
   and verify immediate limits with the original end date. Purchase a
   scheduled downgrade to 40k. Confirm the higher tier remains until the
   recorded boundary. Advance the sandbox clock consistently and reconcile
   to verify the new tier and purchased end.
#. Drop an entitlement response after Hosted commits. Run the website
   pending reconciliation every minute and full reconciliation every five
   minutes. Confirm replay returns ``unchanged``, revision history survives
   and the website acknowledges the external snapshot. Check a late bank
   transfer, expiration, grace, queued removal and a renewal before removal.
#. Verify the original Hosted invoice count, payment list and recurring
   authorization remain unchanged. Confirm no repeat charge, cancellation
   or competing renewal notice. Pause checkout and download old invoices.

Payment ownership, pause and recovery
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Website purchases use ``hosted_checkout: true``, ``hosted_billing``, ``service``
and website subscription or upgrade metadata. They omit ``billing``.
Hosted-origin customers can have both kinds of payment. A missing billing
key alone does not distinguish an initial legacy purchase. Investigate
conflicting ownership markers in the shared records without altering them.
Never import a website receipt into Hosted history. Website settlement
reviews use ``details["hosted_checkout_review"]``.

Late legacy receipts remain accepted with the Hosted reconciliation flag
described above. A ``HostedSettlement`` row records coverage committed before
the separate payment database commits. If the second commit fails, rerun
the pending payment worker. It verifies the receipt and finishes the state
change without repeating coverage. Compare provider, invoice and receipt
records before manually resolving any discrepancy.

Pause new purchases on every website worker by removing the checkout pair
or disabling checkout. Keep publication running for valid in-flight payments.
Disabling Hosted website checkout hides links and prevents new reservations.
It cannot recall website requests. For inconsistent authority pause publication
too, preserve the financial lock and compare service, workspace, customer,
revision, payment and invoice evidence. Repair synchronization and retry.
Never clear a reservation, entitlement or recurring pointer manually.

Coordinated release before activation
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Only use release on an abandoned, unactivated pair excluded from both website
allowlists. Deploy the website release endpoint before applying a release.
Unsupported deployments retain the reservation.

.. code-block:: console

   weblate hosted_checkout release --billing 42 --service 123 --reason "Sandbox abandoned"
   weblate hosted_checkout release --billing 42 --service 123 --reason "Sandbox abandoned" --apply

The preview checks Hosted evidence only. All requests use the same signed
snapshot endpoint. The first sends ``check_checkout_release`` containing
``billing``, ``service_id``, ``customer_id``, ``workspace_id`` and ``reserved_at``
(the acknowledged reservation snapshot timestamp). Require HTTP 200 with
``{"can_release": true, "release_recovery": 1}`` before persisting a pending
release. Hosted sends this preflight without holding database locks.
It locks the rows again and rechecks the reservation, workspace, payer, service, acknowledged
timestamp and financial evidence. If anything changed, inspect the current
state before retrying. Preflight alone never authorizes local checkout.
The second request sends ``release_checkout`` with those fields, a persistent UUID
``release_id`` and ``snapshot``, a newer complete unreserved snapshot.

The website must serialize the final check with activation, payment creation
and publication under its Hosted sync and service locks. Reject mismatches,
deletion, activation, any publication attempt, possible acceptance, payment
initiation or unresolved obligations. Atomically store the unreserved
snapshot and release receipt. Return HTTP 200 with ``released: true``,
the matching ``release_id``, ``billing``, ``service_id``, ``customer_id`` and
the accepted ``snapshot_at``. Replaying an ID must be idempotent and allow
newer complete snapshots for administrator revocations without releasing
a later reservation. Reject stale timestamps. Keep Hosted locked until
this explicit acknowledgement passes local revalidation.

Release recovery
~~~~~~~~~~~~~~~~

Deploy recovery support on every website worker before starting new releases.
Keep signed synchronization enabled even if checkout is paused. The website
must advertise integer ``release_recovery: 1`` alongside ``can_release: true``.
Older installations can still receive retries of an existing release UUID.
Upgrade them promptly to restore independent administrator synchronization.

Inspect the reservation and its audit trail on Hosted. Compare the website
service, customer, workspace, billing and reservation timestamp before
retrying. The following commands use an example test pair.

.. code-block:: console

   weblate hosted_checkout status --billing 42 --format json
   weblate hosted_checkout recover --billing 42 --service 123 --reason "Verify abandoned checkout" --format json
   weblate hosted_checkout recover --billing 42 --service 123 --reason "Verify abandoned checkout" --format json --apply

The preview checks for a pending release locally. Applying recovery asks the
website to establish a terminal decision. This can permanently invalidate an
uncommitted release request. Recovery cannot initiate a new release. Inspect
``release_pending``, ``release_id`` and ``release_outcome`` in the status output.

* **Unknown**. Keep the reservation. A timeout, malformed reply or HTTP
  conflict alone cannot establish what committed. Check connectivity and
  retry recovery. To retry the original release on an older deployment,
  first confirm it is still pending and repeat the original release command.
* **Rejected**. Hosted records the website decision in ``CheckoutAudit`` and
  clears only the pending intent. Verify that the billing remains reserved.
  Resolve the underlying refusal before intentionally starting a fresh
  release with a new UUID and a new preflight.
* **Activated or published**. Keep local checkout disabled. Verify the
  activation and publication records on the website. Run
  ``./manage.py reconcile_hosted_entitlements --dry-run --billing 42`` there.
  Review any failed delivery before using ``--billing 42 --retry-failed``.
  Only an accepted commercial entitlement changes Hosted authority to external.
* **Confirmed**. The website accepted release but Hosted financial checks
  still block local checkout. Review the cutover inventory, merge evidence,
  outstanding obligations and reconciliation holds. Reconcile them and
  repeat recovery using the same pending UUID.
* **Released**. Verify that the release is no longer pending, both systems
  show local authority, the latest snapshot is acknowledged and the website
  reservation marker is absent.

If the billing was deleted during release, ``status`` reports ``deleted``.
Use the same recovery command with the original billing and service IDs.
Hosted sends the retained deletion snapshot with an empty administrator list.
Verify the acknowledgement and the ``release_deleted`` audit entry. The lock
and pending UUID remain permanently in place. If ``missing_release_snapshot``
is reported, investigate the missing deletion evidence before retrying.

During recovery, remove a test administrator and run
``weblate sync_hosted_billings 42``. Verify the newer acknowledged timestamp,
the complete administrator list on the website and removal of access derived
from that workspace. Check other legitimate ownership grants separately.
If the website is unreachable, keep checkout paused and verify revocation
after connectivity returns. Never delete reservations or audit records,
clear a release UUID manually or modify payment tags to force a transition.

Website recovery contract and integration tests
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Hosted sends ``resolve_checkout_release`` to the same signed endpoint with
the ``weblate.hosted`` salt. It takes the same fields as ``release_checkout``.
Its complete snapshot **retains** ``website_checkout_service``. The original
``reserved_at`` and release UUID remain fixed across newer snapshots. On
HTTP 200 echo all six identity fields and the accepted snapshot timestamp.
An example response follows.

.. code-block:: json

   {
     "billing": 42,
     "service_id": 123,
     "customer_id": 5678,
     "workspace_id": "223b925e-a4d2-48f0-ac89-7b6e796aaeb1",
     "reserved_at": "2026-12-01T10:00:00+00:00",
     "release_id": "b98ccc6c-81a2-42ba-bd4b-876301fd1aa6",
     "snapshot_at": "2026-12-01T10:05:00+00:00",
     "outcome": "rejected",
     "invalidated": true
   }

Serialize resolution with final release, activation, payment creation,
publication and ordinary synchronization. Check identity and generation
under the website locks. Atomically apply one of the following decisions
and the complete administrator replacement and workspace update.

* If the matching release committed, return ``released`` with
  ``invalidated: false``. Omit the marker when storing the snapshot.
  Preserve the receipt even if a later financial obligation appears.
* Otherwise permanently invalidate this UUID before returning ``rejected``,
  ``activated`` or ``published`` with ``invalidated: true``. Keep the marker.
  Reject every delayed final release for that UUID. A missing receipt
  without durable invalidation is insufficient evidence.
* If identity, generation or the decision cannot be established, fail closed.
  Reject conflicting same-timestamp payloads, stale snapshots and earlier
  releases against later reservations. Identical retries must be idempotent.
  A newer snapshot for the same decision can revoke administrators despite
  financial holds. Preserve deletion tombstones and never recreate a service.

Before advertising support, race both requests against activation and
publication. Replay a rejected UUID after a new reservation. Lose a committed
acknowledgement, then remove an administrator and resolve with a newer
snapshot. Verify the owner list, stored marker, immutable decision and
absence of duplicate reports. Test outstanding payments appearing between
website acceptance and Hosted confirmation. Match the fixtures in
``ReleaseRecoveryTest`` and ``ConcurrentCheckoutTest``.

Website PR `#4792 <https://github.com/WeblateOrg/website/pull/4792>`_
includes historical merge validation as of ``cc691ac40``. The website
checks source tags and obligations against the verified reconstruction's
``merged_billings`` for the same billing, workspace, service and customer.
Synchronize and acknowledge a fresh reserved snapshot so the website has
the reservation payment IDs. Deploy the website recovery migration and
handler as well. Merge validation alone does not provide recovery.

Run the paired test from Hosted with both development environments installed.
It uses the website's Django test database and synthetic signed requests.
The first command group captures real website responses for a 40 to 41 to
42 transfer. The Hosted test compares its outgoing requests and validates
the responses, including duplicate delivery and all four recovery decisions.
A website missing recovery support will fail this readiness check.

.. code-block:: console

   (
     HOSTED_RELEASE_CONTRACT=$(mktemp) || exit 1
     export HOSTED_RELEASE_CONTRACT
     trap 'rm -f "$HOSTED_RELEASE_CONTRACT"' EXIT
     script="$PWD/scripts/website_release_contract.py"
     (cd ../website-checkout && env -u CI_DATABASE DJANGO_SETTINGS_MODULE=weblate_web.settings_test PYTHONPATH="$PWD" .venv/bin/python -m pytest --no-cov -c pyproject.toml "$script::WebsiteReleaseContract::test_contract") &&
       uv run pytest wlhosted/integrations/test_checkout.py::WebsiteContractTest
   )

Production activation requires step 07 recurring and cancellation migration,
reviewed financial evidence, completed cross-repository tests and explicit
operator approval. No bulk transition is provided.

Website recurring payments (step 07)
-------------------------------------

Use the website's ``HOSTED-SYNC.md`` step 07 runbook with sandbox credentials.
Keep the core version 1 policy and step 06 reservations on every process.
Local billings retain the existing checkout, automatic charges and reminders.
A reservation stops local repeats under the billing lock. External billings
stay external through delivery failures and feature pauses. Hosted enforces
the plan, grace period and removal deadlines throughout.

Deploy the website migration ``0069_hosted_recurring`` and compatible
snapshot receiver first. Deploy all Hosted web, worker and beat processes,
run ``weblate migrate`` and drain older workers. The new
``PAYMENT_RECURRING_ACTIVITY_ENABLED`` setting defaults to false. Enable it
on staging with signed snapshots and restart beat and workers. Every five
minutes Hosted queues fresh external snapshots. For an external reservation
with matching identity, the optional ``recurring_activity`` object contains
version 1, applied service, subscription and revision, project presence,
project administrator presence, pending cancellation, inactivity and notice
days, and the core inactivity findings with their original timestamps.
Workspace owners and project administrators are different checks.

After step 06 activation and acknowledged external publication, run on Hosted:

.. code-block:: console

   weblate sync_hosted_billings 42
   weblate hosted_checkout status --billing 42 --format=json
   umask 077
   weblate hosted_cutover subscriptions > hosted-subscriptions.json

Wait for matching snapshot and acknowledgement timestamps before exporting.
Transfer the complete private export securely. On the website allowlist
``(123, 42)`` for recurring billing, leave automatic execution off, and run:

.. code-block:: console

   ./manage.py activate_hosted_recurring --service 123 --billing 42 --hosted-inventory hosted-subscriptions.json --reason "Step 07 sandbox" --format=json
   ./manage.py activate_hosted_recurring --service 123 --billing 42 --hosted-inventory hosted-subscriptions.json --reason "Step 07 sandbox" --format=json --apply

Require a clean preview. The website owns cancellation, inactivity warnings
and renewal notifications after transfer, including when charges are paused.
Keep the website management link available to authorized workspace owners.
A stale or missing snapshot, no projects, or no project administrators blocks
charging. Inactivity pauses charging immediately. Recovery clears the pause
and continued inactivity through the notice deadline disables renewal.

Verify against two PostgreSQL databases with sandbox providers. Run
``./manage.py recurring_payments`` twice on the isolated website and
``./manage.py process_payments`` after simulating provider acceptance.
Check exactly one renewal and one new entitlement. The website child has
``hosted_checkout``, ``hosted_automatic``, ``hosted_generation``, ``service``,
``subscription`` and ``hosted_billing`` metadata. It references the original
card payment but has no legacy ``billing`` tag. Hosted workers must ignore
it in all states. Never edit the original payment or restore a cancelled
authorization from the historical pointer.

Pause new submissions with ``HOSTED_RECURRING_ENABLED = False`` on the
website. Continue signed synchronization, settlement and reconciliation.
Investigate stale snapshots with the status and sync commands above. Check
late legacy receipts for reconciliation holds. Resend failed entitlements
from the website with
``./manage.py reconcile_hosted_entitlements --billing 42 --retry-failed``.
Never remove billing locks or roll back to workers that process website
children. Production conversion still requires explicit approval.

Recurring activity troubleshooting
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The five-minute refresh selects external billings with a reservation and
applied entitlement. Ordinary reconciliation continues for every billing.
Use ``weblate hosted_checkout status --billing 42 --format=json`` to check
the service, customer and acknowledgement. Compare the reservation,
workspace, applied revision and subscription with the website publication.
Check the plan, payment mode, lifecycle state and external paid end against
the applied payload. Drift suppresses activity without changing coverage.
A completed removal still follows the normal entitlement replay rules.

In the sandbox, introduce a payment belonging to another payer. Verify
that the conflict retry sends administrators and an empty payment list
without activity, and that website renewal preparation stops immediately.
Check ``BillingSyncState.association_conflict``. Reconcile the association
before running ``weblate sync_hosted_billings 42`` again. Confirm a clean
acknowledgement, then capture a fresh snapshot with the same command.
Never edit the conflict flag or replay cached activity. Missing evidence
blocks charges immediately and stopped updates expire after 15 minutes.

Owners can withdraw website consent before transfer. A website rejection
allows another attempt after at least 24 hours, with three failures per
authorization and renewal boundary. Uncertain submissions require provider
lookup. Keep ``./manage.py recurring_payments`` running on the website
during a charge pause. It retries failed notices after 1, 2, 4 and 7 days.
Check the website activation replay report for exhausted notices. The
inactivity deadline starts only after successful customer notification.

Coordinated billing verification (step 08)
------------------------------------------

Run the automated gates before the step 06 and 07 sandbox procedures.
Use three sibling checkouts, Python 3.13 or 3.14, uv and a disposable local
PostgreSQL server with permission to create databases. From Hosted run:

.. code-block:: console

   python3 scripts/billing_integration.py contract
   python3 scripts/billing_integration.py smoke
   python3 scripts/billing_integration.py full
   python3 scripts/billing_integration.py compatibility

See the `integration guide <BILLING-TESTS.rst>`_ for revision selection,
the verification matrix, failure diagnostics and remaining sandbox checks.
The gates use synthetic payments. They do not authorize deployment.
