"""Assign display metadata only; never update financial source records or journals."""
import json
from django.core.management.base import BaseCommand
from django.db import transaction
from crm.services.financial_references import backfill_financial_references


class Command(BaseCommand):
    help = "Preview short reference coverage; --apply assigns immutable metadata without changing original records."

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')

    def handle(self, *args, **options):
        with transaction.atomic():
            result = backfill_financial_references(dry_run=not options['apply'])
        self.stdout.write(json.dumps(result, indent=2))
