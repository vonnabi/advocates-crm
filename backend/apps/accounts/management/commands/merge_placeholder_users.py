"""Fold auto-created "placeholder" users into the real account with the same name.

Picking an employee as responsible by name used to create a login-less duplicate
user ("crm_<hash>") whenever the employee's own account had an email-derived
username. The duplicate then owned the case or task, so the employee could not see
their own work. `config.api.user_for_name` no longer creates such duplicates; this
command repairs data that already has them: everything pointing at the placeholder
is moved to the real account and the placeholder is deactivated (not deleted).

    python manage.py merge_placeholder_users            # dry run: only prints the plan
    python manage.py merge_placeholder_users --apply    # writes the changes

Safe to re-run: with nothing left to merge it changes nothing.
"""

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db import transaction

from apps.accounts.models import UserProfile
from apps.cases.models import CaseMember
from config.api import account_for_display_name, case_member_role, is_placeholder_user, user_name


def duplicate_pairs():
    """(placeholder, real account) for every placeholder whose name has a real account."""
    pairs = []
    for placeholder in get_user_model().objects.order_by("id"):
        if not is_placeholder_user(placeholder):
            continue
        account = account_for_display_name(user_name(placeholder))
        if account and account.pk != placeholder.pk and not is_placeholder_user(account):
            pairs.append((placeholder, account))
    return pairs


def merge_user(placeholder, account, apply):
    """Move every reference from `placeholder` to `account`; return {"Model.field": rows}."""
    moved = {}
    for relation in get_user_model()._meta.related_objects:
        if relation.one_to_one or relation.many_to_many:
            continue  # the placeholder keeps its own profile, which is deactivated below
        model, field_name = relation.related_model, relation.field.name
        rows = model._default_manager.filter(**{field_name: placeholder})
        count = rows.count()
        if not count:
            continue
        moved[f"{model._meta.label}.{field_name}"] = count
        if not apply:
            continue
        if model is CaseMember:
            # (case, user) is unique: where the account is already on the case, its own
            # membership stays and the placeholder's row is dropped.
            own_case_ids = list(CaseMember.objects.filter(user=account).values_list("case_id", flat=True))
            rows.filter(case_id__in=own_case_ids).delete()
            rows.update(user=account, role=case_member_role(account))
        else:
            rows.update(**{field_name: account})
    if apply:
        placeholder.is_active = False
        placeholder.save(update_fields=["is_active"])
        UserProfile.objects.filter(user=placeholder).update(is_active_member=False)
    return moved


class Command(BaseCommand):
    help = "Move cases/tasks from auto-created duplicate users to the real account with the same name."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write the changes (default: dry run).")

    def handle(self, *args, **options):
        apply = options["apply"]
        merged = 0
        with transaction.atomic():
            for placeholder, account in duplicate_pairs():
                plan = merge_user(placeholder, account, apply=False)
                if not plan and not placeholder.is_active:
                    continue  # already merged on an earlier run
                if apply:
                    merge_user(placeholder, account, apply=True)
                merged += 1
                verb = "MERGED" if apply else "WOULD MERGE"
                self.stdout.write(
                    f"{verb} «{user_name(placeholder)}»: {placeholder.username} (id {placeholder.id})"
                    f" → {account.username} (id {account.id})"
                )
                for label, count in sorted(plan.items()):
                    self.stdout.write(f"    {label}: {count}")
        if not merged:
            self.stdout.write("Nothing to merge: no placeholder duplicates of real accounts.")
        elif not apply:
            self.stdout.write("Dry run — nothing was changed. Re-run with --apply to write.")
