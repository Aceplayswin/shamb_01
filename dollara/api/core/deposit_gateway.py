"""Wallet deposit via Casypay (create order → hosted checkout → verify).

Mirrors the merchant checkout structure: the API signs the order, fetches the
per-order Razorpay payload, and on Casypay success queues the deposit for
admin approval. The wallet is credited only when an admin confirms — same as
manual deposits (verify, status poll, or merchant callback never credit).
"""

from __future__ import annotations

import json
import logging
import re
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.utils import timezone

from core import casypay, services
from core.models import Transaction, User, Wallet
from core.casypay import CasypayError
from tenants.state import tenant_atomic

logger = logging.getLogger('casypay')

MIN_GATEWAY_DEPOSIT = Decimal('100')
CASYPAY_CHANNEL = 'casypay'
MOTTUPAY_CHANNEL = 'mottupay'
MANUAL_CHANNEL = 'manual'


# --- Payment option registry ----------------------------------------------
# What the deposit page's picker offers. `flow` tells the web app what to do:
#   'widget'   = open the Razorpay popup with the returned payload (Casypay)
#   'redirect' = send the player to the returned checkoutUrl (Mottupay)
#   'manual'   = show our receiving account, collect UTR + screenshot, and
#                queue the deposit for an admin to verify
# Every option listed in DEPOSIT_GATEWAYS is returned; `available` is False
# when it is not set up yet, and the page shows it greyed out.


def _manual_methods_exist() -> bool:
    from core.backoffice_models import PaymentMethod

    try:
        return PaymentMethod.objects.filter(is_active=True, supports_deposit=True).exists()
    except Exception:
        # A database that missed the payment_methods migration: not set up.
        logger.exception('manual deposit methods lookup failed')
        return False


def _gateway_catalog() -> dict:
    from core import mottupay

    pg = getattr(settings, 'CASYPAY', {}) or {}
    p2p = getattr(settings, 'MOTTUPAY', {}) or {}
    manual = getattr(settings, 'MANUAL_DEPOSIT', {}) or {}
    return {
        CASYPAY_CHANNEL: {
            'name': pg.get('LABEL') or 'Casypay',
            'description': pg.get('DESCRIPTION') or 'Pay in a secure checkout window',
            'flow': 'widget',
            'icon': 'card',
            'available': lambda: bool(
                str(pg.get('KEY_ID') or '').strip() and str(pg.get('KEY_SECRET') or '').strip()
            ),
        },
        MOTTUPAY_CHANNEL: {
            'name': p2p.get('LABEL') or 'Mottupay',
            'description': p2p.get('DESCRIPTION')
            or 'Pay from your UPI app or bank, then enter the UTR',
            'flow': 'redirect',
            'icon': 'upi',
            'available': mottupay.is_configured,
        },
        MANUAL_CHANNEL: {
            'name': manual.get('LABEL') or 'Manual Payment',
            'description': manual.get('DESCRIPTION')
            or 'Pay to our account, then submit the UTR and a screenshot',
            'flow': 'manual',
            'icon': 'manual',
            'available': _manual_methods_exist,
        },
    }


def available_gateways() -> list[dict]:
    """Every payment option in DEPOSIT_GATEWAYS order, flagged `available`.

    No secrets: only labels, the flow and whether the option is set up.
    """
    catalog = _gateway_catalog()
    out = []
    for code in getattr(settings, 'DEPOSIT_GATEWAYS', [CASYPAY_CHANNEL]):
        entry = catalog.get(code)
        if not entry or any(g['code'] == code for g in out):
            continue
        out.append(
            {
                'code': code,
                'name': entry['name'],
                'description': entry['description'],
                'flow': entry['flow'],
                'icon': entry['icon'],
                'available': bool(entry['available']()),
                'minAmount': float(MIN_GATEWAY_DEPOSIT),
            }
        )
    return out


def resolve_gateway(code: str | None) -> str:
    """The checkout gateway to use: the one asked for, else the first usable.

    Manual payment is not a checkout — it is submitted with a UTR and a
    screenshot (deposit_manual.submit).
    """
    usable = [
        g['code'] for g in available_gateways() if g['available'] and g['flow'] != 'manual'
    ]
    if not code:
        if not usable:
            raise CasypayError('No online payment method is available right now.', status=503)
        return usable[0]
    wanted = str(code).strip().lower()
    if wanted == MANUAL_CHANNEL:
        raise ValueError('Manual payments are submitted with your UTR and a screenshot.')
    if wanted not in usable:
        raise ValueError('That payment method is not available. Please choose another.')
    return wanted


def _notes(tx: Transaction) -> dict:
    raw = tx.notes or ''
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


def _save_notes(tx: Transaction, extra: dict) -> None:
    merged = {**_notes(tx), **extra}
    tx.notes = json.dumps(merged)
    tx.save(update_fields=['notes', 'updated_at'])


def _customer_phone(user: User) -> str:
    digits = re.sub(r'\D', '', user.phone or '')
    if len(digits) > 10:
        digits = digits[-10:]
    if len(digits) != 10 or digits[0] not in '6789':
        raise ValueError('A valid 10-digit mobile number is required to pay.')
    return digits


def _customer_name(user: User) -> str:
    name = (user.full_name or user.username or 'Player').strip()
    return name[:80] or 'Player'


def _parse_amount(amount) -> Decimal:
    try:
        value = Decimal(str(amount))
    except (InvalidOperation, TypeError):
        raise ValueError('Amount must be greater than zero')
    if value <= 0:
        raise ValueError('Amount must be greater than zero')
    if value < MIN_GATEWAY_DEPOSIT:
        raise ValueError(f'Minimum deposit is ₹{MIN_GATEWAY_DEPOSIT}')
    return value


def _cancel_inflight_gateway(user_id: int) -> None:
    Transaction.objects.filter(
        user_id=user_id,
        type=Transaction.TxType.DEPOSIT,
        status=Transaction.Status.PROCESSING,
    ).update(status=Transaction.Status.CANCELLED, updated_at=timezone.now())


def _manual_pending(user_id: int) -> bool:
    return Transaction.objects.filter(
        user_id=user_id,
        type=Transaction.TxType.DEPOSIT,
        status=Transaction.Status.PENDING,
    ).exists()


def _order_id_for(tx: Transaction) -> str:
    stored = _notes(tx).get('merchantOrderId')
    if stored:
        return str(stored)
    if tx.reference_number:
        return tx.reference_number
    return f'DEP-{tx.id}'


def _to_public_status(tx: Transaction) -> str:
    if tx.status == Transaction.Status.COMPLETED:
        return 'success'
    if tx.status in (
        Transaction.Status.FAILED,
        Transaction.Status.REJECTED,
        Transaction.Status.CANCELLED,
    ):
        return 'failed'
    # Paid at the gateway but not yet credited — admin must approve first.
    if tx.status == Transaction.Status.PENDING and _notes(tx).get('paymentVerified'):
        return 'awaiting_approval'
    return 'pending'


def start_checkout(
    user_id: int,
    amount,
    *,
    payment_method: str | None = None,
    affiliate_ref: str | None = None,
    affiliate_sub: str | None = None,
    affiliate_click_id=None,
    client_ip: str | None = None,
) -> dict:
    services._require_player(user_id)
    value = _parse_amount(amount)
    if _manual_pending(user_id):
        raise ValueError(services.PENDING_DEPOSIT_MESSAGE)

    user = User.objects.get(id=user_id)
    phone = _customer_phone(user)
    name = _customer_name(user)
    Wallet.objects.get_or_create(user_id=user_id, defaults={'currency': 'INR'})

    with tenant_atomic():
        Wallet.objects.select_for_update().get(user_id=user_id)
        if _manual_pending(user_id):
            raise ValueError(services.PENDING_DEPOSIT_MESSAGE)
        _cancel_inflight_gateway(user_id)
        tx = Transaction.objects.create(
            user_id=user_id,
            type=Transaction.TxType.DEPOSIT,
            amount=value,
            currency='INR',
            status=Transaction.Status.PROCESSING,
            payment_method=(payment_method or CASYPAY_CHANNEL)[:50],
        )

    order_id = f'DEP-{tx.id}'
    redirect_url = f'{settings.WEB_URL.rstrip("/")}/deposit?tx={tx.id}'
    try:
        created = casypay.initiate_payment(
            customer_name=name,
            customer_phone=phone,
            amount=value,
            order_id=order_id,
            redirect_url=redirect_url,
            remark1=f'Wallet deposit #{tx.id}',
        )
        payment_url = created.get('paymentUrl') or ''
        if not payment_url:
            raise CasypayError('Gateway did not return a payment URL.', status=502)
        hosted = casypay.fetch_checkout(payment_url)
    except CasypayError:
        tx.status = Transaction.Status.FAILED
        tx.error_message = 'Gateway did not accept the deposit order.'[:500]
        tx.save(update_fields=['status', 'error_message', 'updated_at'])
        raise
    except Exception as exc:
        tx.status = Transaction.Status.FAILED
        tx.error_message = str(exc)[:500]
        tx.save(update_fields=['status', 'error_message', 'updated_at'])
        raise CasypayError(str(exc) or 'Failed to initiate payment.', status=502) from exc

    checkout = hosted.get('checkout') if isinstance(hosted, dict) else None
    if not isinstance(checkout, dict):
        checkout = {}
    byte_id = created.get('referenceId') or hosted.get('byteTransactionId')
    merchant_order_id = created.get('orderId') or hosted.get('merchantOrderId') or order_id

    tx.reference_number = str(merchant_order_id)
    tx.provider_payment_id = str(byte_id) if byte_id else None
    tx.notes = json.dumps(
        {
            'channel': CASYPAY_CHANNEL,
            'merchantOrderId': merchant_order_id,
            'byteTransactionId': byte_id,
            'razorpayOrderId': (checkout or {}).get('order_id'),
            'paymentUrl': created.get('paymentUrl'),
        }
    )
    tx.save(
        update_fields=[
            'reference_number',
            'provider_payment_id',
            'notes',
            'updated_at',
        ]
    )

    if affiliate_ref or affiliate_click_id:
        try:
            from core import affiliate_services

            affiliate_services.ensure_deposit_attribution(
                user_id,
                affiliate_ref,
                affiliate_sub,
                affiliate_click_id,
                ip=client_ip,
                phone=user.phone,
            )
        except Exception:
            logger.exception('ensure_deposit_attribution failed for user %s', user_id)

    if not checkout.get('key') or not checkout.get('order_id'):
        raise CasypayError('Gateway did not return a checkout payload.', status=502)

    return {
        'success': True,
        'gateway': CASYPAY_CHANNEL,
        'flow': 'widget',
        'transactionId': tx.id,
        'orderId': order_id,
        'checkout': checkout,
        'byteTransactionId': byte_id,
        'paymentUrl': created.get('paymentUrl'),
    }


def _queue_for_admin_if_needed(tx: Transaction, *, utr: str | None = None) -> Transaction:
    """Record gateway payment success and leave the deposit PENDING for admin.

    Does not credit the wallet — that happens only via services.confirm_deposit
    when an admin approves, matching the manual deposit path.
    """
    extra = {'paymentVerified': True}
    if utr:
        extra['utr'] = utr
    if not _notes(tx).get('verifiedAt'):
        extra['verifiedAt'] = timezone.now().isoformat()
    _save_notes(tx, extra)
    tx.refresh_from_db()

    if tx.status == Transaction.Status.COMPLETED:
        return tx
    if tx.status == Transaction.Status.PENDING:
        return tx
    if tx.status == Transaction.Status.REJECTED:
        return tx

    # PROCESSING, or a late success after abandon/fail — put in the admin queue.
    tx.status = Transaction.Status.PENDING
    update_fields = ['status', 'updated_at']
    if tx.error_message:
        tx.error_message = None
        update_fields.append('error_message')
    tx.save(update_fields=update_fields)
    tx.refresh_from_db()
    return tx


def _mark_failed(tx: Transaction, message: str | None = None) -> Transaction:
    if tx.status in (
        Transaction.Status.COMPLETED,
        Transaction.Status.FAILED,
        Transaction.Status.REJECTED,
        Transaction.Status.CANCELLED,
    ):
        return tx
    # Already paid and waiting on admin — do not overwrite with a late failure.
    if tx.status == Transaction.Status.PENDING and _notes(tx).get('paymentVerified'):
        return tx
    tx.status = Transaction.Status.FAILED
    if message:
        tx.error_message = str(message)[:500]
        tx.save(update_fields=['status', 'error_message', 'updated_at'])
    else:
        tx.save(update_fields=['status', 'updated_at'])
    return tx


def verify_checkout(
    user_id: int,
    *,
    transaction_id: int,
    byte_transaction_id: str | None,
    razorpay_order_id: str | None,
    razorpay_payment_id: str | None,
    razorpay_signature: str | None,
) -> dict:
    services._require_player(user_id)
    tx = Transaction.objects.get(
        id=transaction_id,
        user_id=user_id,
        type=Transaction.TxType.DEPOSIT,
    )
    notes = _notes(tx)
    byte_id = byte_transaction_id or notes.get('byteTransactionId') or tx.provider_payment_id
    if not byte_id or not razorpay_order_id or not razorpay_payment_id or not razorpay_signature:
        raise ValueError('Payment verification details are incomplete.')

    verification = casypay.verify_payment(
        byte_transaction_id=str(byte_id),
        razorpay_order_id=razorpay_order_id,
        razorpay_payment_id=razorpay_payment_id,
        razorpay_signature=razorpay_signature,
    )
    _save_notes(
        tx,
        {
            'razorpayPaymentId': razorpay_payment_id,
            'verifiedAt': timezone.now().isoformat(),
        },
    )
    tx.refresh_from_db()
    status = str((verification or {}).get('status') or '').lower()
    if status == 'success':
        tx = _queue_for_admin_if_needed(tx)
    return {
        'success': True,
        'status': _to_public_status(tx),
        'transactionId': tx.id,
    }


def abandon_checkout(user_id: int, transaction_id: int) -> dict:
    services._require_player(user_id)
    with tenant_atomic():
        tx = Transaction.objects.select_for_update().get(
            id=transaction_id,
            user_id=user_id,
            type=Transaction.TxType.DEPOSIT,
        )
        if tx.status == Transaction.Status.PROCESSING:
            tx.status = Transaction.Status.CANCELLED
            tx.save(update_fields=['status', 'updated_at'])
    return {'success': True, 'status': _to_public_status(tx), 'transactionId': tx.id}


def _refresh_from_gateway(tx: Transaction) -> Transaction:
    if tx.status != Transaction.Status.PROCESSING:
        return tx
    if _notes(tx).get('channel') == MOTTUPAY_CHANNEL:
        from core import deposit_mottupay

        return deposit_mottupay.refresh(tx)
    merchant_order_id = _order_id_for(tx)
    try:
        live = casypay.get_order_status(merchant_order_id)
    except CasypayError:
        return tx
    api_status = str((live or {}).get('status') or '').lower()
    utr = (live or {}).get('utr')
    if api_status == 'paid':
        return _queue_for_admin_if_needed(tx, utr=str(utr) if utr else None)
    if api_status in ('failed', 'refunded'):
        return _mark_failed(tx, api_status)
    return tx


def get_checkout_status(user_id: int, transaction_id: int) -> dict:
    services._require_player(user_id)
    tx = Transaction.objects.get(
        id=transaction_id,
        user_id=user_id,
        type=Transaction.TxType.DEPOSIT,
    )
    tx = _refresh_from_gateway(tx)
    notes = _notes(tx)
    return {
        'success': True,
        'gateway': notes.get('channel') or tx.payment_method or CASYPAY_CHANNEL,
        'transactionId': tx.id,
        'orderId': _order_id_for(tx),
        'amount': float(tx.amount),
        'status': _to_public_status(tx),
        'utr': notes.get('utr'),
    }


def handle_callback(order_id: str | None, status: str | None, utr: str | None = None) -> dict:
    if not order_id:
        return {'received': True}
    tx = (
        Transaction.objects.filter(
            type=Transaction.TxType.DEPOSIT,
            reference_number=order_id,
        ).first()
        or Transaction.objects.filter(
            type=Transaction.TxType.DEPOSIT,
            notes__contains=str(order_id),
        ).first()
    )
    if tx is None and str(order_id).startswith('DEP-'):
        try:
            tx_id = int(str(order_id).split('-', 1)[1])
            tx = Transaction.objects.filter(id=tx_id, type=Transaction.TxType.DEPOSIT).first()
        except (TypeError, ValueError):
            tx = None
    logger.info('casypay-callback order=%s status=%s utr=%s', order_id, status, utr or '-')
    if tx is None:
        return {'received': True}
    # This callback is unsigned; Mottupay deposits settle only through their
    # own signed webhook or a GET /orders lookup.
    if _notes(tx).get('channel') == MOTTUPAY_CHANNEL:
        return {'received': True}
    if str(status or '').upper() == 'SUCCESS':
        _queue_for_admin_if_needed(tx, utr=str(utr) if utr else None)
    elif str(status or '').upper() in ('FAILED', 'FAILURE'):
        _mark_failed(tx, str(status))
    return {'received': True}
