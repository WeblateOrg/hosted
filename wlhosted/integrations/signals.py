# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING

from django.conf import settings
from django.db.models.signals import (
    m2m_changed,
    post_delete,
    post_save,
    pre_delete,
    pre_save,
)
from django.dispatch import receiver
from weblate.auth.models import Group, Permission, Role, TeamMembership, User
from weblate.billing.models import Billing, Invoice
from weblate.workspaces.models import Workspace

from wlhosted.integrations.ownership import Owner, ownership, payment_billing_id
from wlhosted.integrations.snapshots import capture, queue_snapshot
from wlhosted.payments.models import Payment

if TYPE_CHECKING:
    from collections.abc import Iterable
    from uuid import UUID

    from django.db.models import Model
    from weblate.lang.models import Language


@receiver(post_save, sender=Billing)
def billing_changed(
    instance: Billing,
    raw: bool = False,
    update_fields: frozenset[str] | None = None,
    **kwargs: object,
) -> None:
    # Core adds "paid" to update_fields if the renewal changes payment status.
    # The purchased end timestamp itself is absent from outgoing snapshots.
    if not raw and update_fields != {"external_paid_until"}:
        queue_snapshot(instance.pk)


@receiver(pre_delete, sender=Billing)
def billing_deleted(instance: Billing, **kwargs: object) -> None:
    if settings.PAYMENT_SNAPSHOT_ENABLED:
        capture(instance.pk, deleted=True)
        queue_snapshot(instance.pk)


@receiver(post_save, sender=Invoice)
@receiver(post_delete, sender=Invoice)
def invoice_changed(instance: Invoice, raw: bool = False, **kwargs: object) -> None:
    if not raw:
        queue_snapshot(instance.billing_id)


@receiver(post_save, sender=Payment)
@receiver(post_delete, sender=Payment)
def payment_changed(
    instance: Payment, using: str, raw: bool = False, **kwargs: object
) -> None:
    if not raw and ownership(instance) == Owner.HOSTED:
        queue_snapshot(payment_billing_id(instance.extra.get("billing")), using)


def queue_workspaces(workspaces: Iterable[UUID | None]) -> None:
    for pk in Billing.objects.filter(workspace_id__in=workspaces).values_list(
        "pk", flat=True
    ):
        queue_snapshot(pk)


@receiver(post_save, sender=Workspace)
def workspace_changed(instance: Workspace, raw: bool = False, **kwargs: object) -> None:
    if settings.PAYMENT_SNAPSHOT_ENABLED and not raw:
        queue_workspaces([instance.pk])


@receiver(pre_save, sender=Group)
@receiver(pre_save, sender=TeamMembership)
@receiver(pre_delete, sender=Group)
@receiver(pre_delete, sender=TeamMembership)
def remember_workspace(
    sender: type[Group | TeamMembership],
    instance: Group | TeamMembership,
    raw: bool = False,
    **kwargs: object,
) -> None:
    if settings.PAYMENT_SNAPSHOT_ENABLED and instance.pk and not raw:
        field = (
            "defining_workspace_id"
            if sender is Group
            else "group__defining_workspace_id"
        )
        instance._previous_workspace = (  # type: ignore[union-attr]  # Stash the pre-save workspace for post_save.
            sender.objects.filter(pk=instance.pk).values_list(field, flat=True).first()
        )


@receiver(post_delete, sender=Group)
@receiver(post_delete, sender=TeamMembership)
def membership_deleted(instance: Group | TeamMembership, **kwargs: object) -> None:
    if settings.PAYMENT_SNAPSHOT_ENABLED:
        queue_workspaces([getattr(instance, "_previous_workspace", None)])


@receiver(post_save, sender=Group)
@receiver(post_save, sender=TeamMembership)
def membership_changed(
    instance: Group | TeamMembership, raw: bool = False, **kwargs: object
) -> None:
    if settings.PAYMENT_SNAPSHOT_ENABLED and not raw:
        group = instance if isinstance(instance, Group) else instance.group
        queue_workspaces(
            [
                group.defining_workspace_id,
                getattr(instance, "_previous_workspace", None),
            ]
        )


@receiver(post_save, sender=User)
def administrator_changed(instance: User, raw: bool = False, **kwargs: object) -> None:
    if (
        settings.PAYMENT_SNAPSHOT_ENABLED
        and not raw
        and getattr(instance, "_billing_admin_changed", False)
    ):
        queue_workspaces(
            instance.team_memberships.values_list(
                "group__defining_workspace_id", flat=True
            )
        )


@receiver(pre_delete, sender=Role)
@receiver(pre_delete, sender=Permission)
def role_deleted(
    sender: type[Role | Permission], instance: Role | Permission, **kwargs: object
) -> None:
    if settings.PAYMENT_SNAPSHOT_ENABLED:
        groups = (
            Group.objects.filter(roles__pk=instance.pk)
            if isinstance(instance, Role)
            else Group.objects.filter(roles__permissions__pk=instance.pk)
        )
        queue_workspaces(groups.values_list("defining_workspace_id", flat=True))


@receiver(m2m_changed, sender=Group.roles.through)
@receiver(m2m_changed, sender=Role.permissions.through)
@receiver(m2m_changed, sender=TeamMembership.limit_languages.through)
@receiver(m2m_changed, sender=TeamMembership)
def permissions_changed(
    sender: type[Model],
    instance: Group | Role | Permission | User | TeamMembership | Language,
    action: str,
    pk_set: set[int] | None,
    **kwargs: object,
) -> None:
    # Django sends the pre-change signal inside the M2M transaction. Collect
    # targets while clear/remove relationships are still queryable.
    if not settings.PAYMENT_SNAPSHOT_ENABLED or action not in {
        "pre_add",
        "pre_remove",
        "pre_clear",
    }:
        return
    if isinstance(instance, Group):
        queue_workspaces([instance.defining_workspace_id])
    elif isinstance(instance, TeamMembership):
        queue_workspaces([instance.group.defining_workspace_id])
    elif sender in (TeamMembership, Group.roles.through):
        groups = (
            Group.objects.filter(pk__in=pk_set)
            if pk_set is not None
            else (
                Group.objects.filter(memberships__user__pk=instance.pk)
                if sender is TeamMembership
                else Group.objects.filter(roles__pk=instance.pk)
            )
        )
        queue_workspaces(groups.values_list("defining_workspace_id", flat=True))
    elif sender is Role.permissions.through:
        if isinstance(instance, Role):
            groups = Group.objects.filter(roles__pk=instance.pk)
        elif pk_set is None:
            groups = Group.objects.filter(roles__permissions__pk=instance.pk)
        else:
            groups = Group.objects.filter(roles__in=pk_set)
        queue_workspaces(groups.values_list("defining_workspace_id", flat=True))
    else:
        memberships = (
            TeamMembership.objects.filter(pk__in=pk_set)
            if pk_set is not None
            else TeamMembership.objects.filter(limit_languages__pk=instance.pk)
        )
        queue_workspaces(
            memberships.values_list("group__defining_workspace_id", flat=True)
        )
