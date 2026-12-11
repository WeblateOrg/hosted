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
and beat processes. Keep PAYMENT_SNAPSHOT_ENABLED false until cutover.

Before enabling checkout, pause new payment initiation, finish or inventory
outstanding Hosted payments and website renewals, and recover missing historical
payment references. Set PAYMENT_LEGACY_PAYMENT_IDS on both deployments to the explicit collection
of outstanding Hosted payment UUID strings that should retain payer-based
authorization. Review legacy payer mismatches before listing those payments.
Deploy the website owner checks before enabling snapshots. Remove entries after
settlement.
Compare website-linked Hosted billing IDs against Hosted's inventory before
initialization. For pre-existing website-only IDs verify deletion with Hosted
and replay the website's last snapshot as terminated, unpaid and with no
administrators using a newer timestamp and the documented signature.

Enable PAYMENT_SNAPSHOT_ENABLED and run ``weblate sync_hosted_billings``.
This queues registration for all billings, including terminated ones. Verify
worker completion, customer IDs, historical payers and customer origins before
reopening checkout. Resolve conflicting associations with the website operator.
An incompatible origin blocks checkout and recurrence for that billing.
Retry an individual billing with ``weblate sync_hosted_billings BILLING_ID``.
Monitor worker errors and association conflict logs. When a linked billing reports
``payment_customer_conflict``,
compare the logged customer ID with the payer IDs of the referenced payments.
Correct the association or historical references with the website operator and
rerun synchronization for that billing. Hosted immediately resends the operational
snapshot with empty payment references so administrator removals can proceed.
Daily reconciliation refreshes usage and permissions and retries durable deletion
snapshots. Preserve the integrations sync table across deploys.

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
