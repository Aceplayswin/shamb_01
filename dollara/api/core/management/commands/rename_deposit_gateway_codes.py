"""Move deposits saved under the pre-rename gateway codes to the new ones.

The gateways were renamed Paygate → Casypay ('paygate' → 'casypay') and
P2P·PAY → Mottupay ('p2ppay' → 'mottupay'). A deposit stores its gateway code
in ``transactions.payment_method`` and as ``channel`` in its ``notes`` JSON, and
the deposit flows look rows up by those values: the Mottupay webhook finds its
deposit by payment_method, and status polling routes on channel.

Runs on every deploy. Idempotent: once no row carries an old code it changes
nothing. ``updated_at`` is left alone, since this is a rename, not activity.

    python manage.py rename_deposit_gateway_codes --dry-run
    python manage.py rename_deposit_gateway_codes
"""

import json

from django.core.management.base import BaseCommand
from django.db.models import Q

from core.models import Transaction

RENAMED = {'paygate': 'casypay', 'p2ppay': 'mottupay'}


class Command(BaseCommand):
    help = 'Move deposits from the old gateway codes (paygate, p2ppay) to casypay / mottupay.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Count the rows that would change without changing them.',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']

        method_rows = 0
        for old, new in RENAMED.items():
            rows = Transaction.objects.filter(payment_method=old)
            method_rows += rows.count() if dry_run else rows.update(payment_method=new)

        # notes is free-form text holding JSON: narrow with a substring match,
        # then parse it so only the channel key changes.
        mentions_old = Q()
        for old in RENAMED:
            mentions_old |= Q(notes__contains=f'"{old}"')
        channel_rows = 0
        for tx in Transaction.objects.filter(mentions_old).only('id', 'notes').iterator():
            try:
                notes = json.loads(tx.notes)
            except (TypeError, ValueError):
                continue
            if not isinstance(notes, dict) or notes.get('channel') not in RENAMED:
                continue
            channel_rows += 1
            if not dry_run:
                notes['channel'] = RENAMED[notes['channel']]
                Transaction.objects.filter(id=tx.id).update(notes=json.dumps(notes))

        verb = 'would update' if dry_run else 'updated'
        self.stdout.write(self.style.SUCCESS(
            f'Deposit gateway codes: {verb} payment_method on {method_rows} row(s) '
            f'and notes.channel on {channel_rows} row(s).'
        ))
