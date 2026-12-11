# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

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

from wlhosted.integrations.snapshots import capture, queue_snapshot
from wlhosted.payments.models import Payment


@receiver(post_save, sender=Billing)
def billing_changed(instance, raw=False, **kwargs):
    if not raw:
        queue_snapshot(instance.pk)


@receiver(pre_delete, sender=Billing)
def billing_deleted(instance, **kwargs):
    if settings.PAYMENT_SNAPSHOT_ENABLED:
        capture(instance.pk, deleted=True)
        queue_snapshot(instance.pk)


@receiver(post_save, sender=Invoice)
@receiver(post_delete, sender=Invoice)
def invoice_changed(instance, raw=False, **kwargs):
    if not raw:
        queue_snapshot(instance.billing_id)


@receiver(post_save, sender=Payment)
@receiver(post_delete, sender=Payment)
def payment_changed(instance, using, raw=False, **kwargs):
    if not raw:
        queue_snapshot(instance.extra.get("billing"), using)


def queue_workspaces(workspaces):
    for pk in Billing.objects.filter(workspace_id__in=workspaces).values_list(
        "pk", flat=True
    ):
        queue_snapshot(pk)


@receiver(post_save, sender=Workspace)
def workspace_changed(instance, raw=False, **kwargs):
    if settings.PAYMENT_SNAPSHOT_ENABLED and not raw:
        queue_workspaces([instance.pk])


@receiver(pre_save, sender=Group)
@receiver(pre_save, sender=TeamMembership)
@receiver(pre_delete, sender=Group)
@receiver(pre_delete, sender=TeamMembership)
def remember_workspace(sender, instance, raw=False, **kwargs):
    if settings.PAYMENT_SNAPSHOT_ENABLED and instance.pk and not raw:
        field = (
            "defining_workspace_id"
            if sender is Group
            else "group__defining_workspace_id"
        )
        instance._previous_workspace = (
            sender.objects.filter(pk=instance.pk).values_list(field, flat=True).first()
        )


@receiver(post_delete, sender=Group)
@receiver(post_delete, sender=TeamMembership)
def membership_deleted(instance, **kwargs):
    if settings.PAYMENT_SNAPSHOT_ENABLED:
        queue_workspaces([getattr(instance, "_previous_workspace", None)])


@receiver(post_save, sender=Group)
@receiver(post_save, sender=TeamMembership)
def membership_changed(instance, raw=False, **kwargs):
    if settings.PAYMENT_SNAPSHOT_ENABLED and not raw:
        group = instance if isinstance(instance, Group) else instance.group
        queue_workspaces(
            [
                group.defining_workspace_id,
                getattr(instance, "_previous_workspace", None),
            ]
        )


@receiver(post_save, sender=User)
def administrator_changed(instance, raw=False, **kwargs):
    if (
        settings.PAYMENT_SNAPSHOT_ENABLED
        and not raw
        and getattr(instance, "_billing_admin_changed", False)
    ):
        queue_workspaces(
            instance.team_memberships.values("group__defining_workspace_id")
        )


@receiver(pre_delete, sender=Role)
@receiver(pre_delete, sender=Permission)
def role_deleted(sender, instance, **kwargs):
    if settings.PAYMENT_SNAPSHOT_ENABLED:
        groups = (
            Group.objects.filter(roles=instance)
            if sender is Role
            else Group.objects.filter(roles__permissions=instance)
        )
        queue_workspaces(groups.values("defining_workspace_id"))


@receiver(m2m_changed, sender=Group.roles.through)
@receiver(m2m_changed, sender=Role.permissions.through)
@receiver(m2m_changed, sender=TeamMembership.limit_languages.through)
@receiver(m2m_changed, sender=TeamMembership)
def permissions_changed(sender, instance, action, pk_set, **kwargs):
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
                Group.objects.filter(memberships__user=instance)
                if sender is TeamMembership
                else Group.objects.filter(roles=instance)
            )
        )
        queue_workspaces(groups.values("defining_workspace_id"))
    elif sender is Role.permissions.through:
        if isinstance(instance, Role):
            groups = Group.objects.filter(roles=instance)
        elif pk_set is None:
            groups = Group.objects.filter(roles__permissions=instance)
        else:
            groups = Group.objects.filter(roles__in=pk_set)
        queue_workspaces(groups.values("defining_workspace_id"))
    else:
        memberships = (
            TeamMembership.objects.filter(pk__in=pk_set)
            if pk_set is not None
            else TeamMembership.objects.filter(limit_languages=instance)
        )
        queue_workspaces(memberships.values("group__defining_workspace_id"))
