from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from apps.marketplace.models import ImportBatch


class Command(BaseCommand):
    help = "Удаляет до 100 просроченных неподтверждённых импортов за запуск."

    def handle(self, *args, **options):
        with transaction.atomic():
            expired = (
                ImportBatch.objects.filter(expires_at__lte=timezone.now())
                .exclude(status=ImportBatch.Status.APPLIED)
                .order_by("expires_at", "pk")
            )
            ids = list(
                expired.select_for_update(skip_locked=True).values_list("pk", flat=True)[:100]
            )
            ImportBatch.objects.filter(pk__in=ids).delete()
        self.stdout.write(f"Удалено пакетов: {len(ids)}")
