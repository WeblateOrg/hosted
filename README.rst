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
   for accepted payments to settle, and review outstanding website invoices.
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
