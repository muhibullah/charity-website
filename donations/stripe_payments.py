"""Card payments through Stripe Checkout.

Donors pay on Stripe's own secure page, so card details never touch this site.
Stripe then calls `webhook` to say a payment went through, and we record it:

- one-off gift:  checkout.session.completed  -> Donation
- monthly gift:  checkout.session.completed  -> MonthlyPlan
                 invoice.paid (every month)  -> Donation linked to that plan
                 customer.subscription.deleted -> plan marked cancelled

Stripe may send an event more than once and in any order, so every handler is safe to repeat.
"""

import datetime
import json
from decimal import Decimal

import stripe
from django.conf import settings
from django.db import transaction
from django.http import HttpResponse, HttpResponseBadRequest
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .models import Donation, Donor, MonthlyPlan


def card_payments_enabled():
    return bool(settings.STRIPE_SECRET_KEY)


def create_checkout_session(*, donor, amount, monthly, success_url, cancel_url):
    """Start a Stripe Checkout payment and return the URL to send the donor to."""
    metadata = {"donor_id": str(donor.pk)}
    price_data = {
        "currency": "gbp",
        "unit_amount": int(amount * 100),
        "product_data": {"name": f"{'Monthly donation' if monthly else 'Donation'} to {settings.SITE_NAME}"},
    }
    params = {
        # Cards only (Apple Pay / Google Pay included): no "buy now, pay later" for donations,
        # and every payment is confirmed straight away.
        "allowed_payment_method_types": ["card"],
        "line_items": [{"price_data": price_data, "quantity": 1}],
        "customer_email": donor.email or None,
        "success_url": success_url,
        "cancel_url": cancel_url,
        "metadata": metadata,
    }
    if monthly:
        price_data["recurring"] = {"interval": "month"}
        params.update(mode="subscription", subscription_data={"metadata": metadata})
    else:
        params.update(mode="payment", submit_type="donate", payment_intent_data={"metadata": metadata})

    session = stripe.checkout.Session.create(api_key=settings.STRIPE_SECRET_KEY, **params)
    return session.url


@csrf_exempt
@require_POST
def webhook(request):
    if not settings.STRIPE_WEBHOOK_SECRET:
        return HttpResponseBadRequest("Stripe webhook secret is not set.")
    try:
        # Only used to check the signature; we read the payload as plain JSON below.
        stripe.Webhook.construct_event(
            request.body, request.headers.get("Stripe-Signature", ""), settings.STRIPE_WEBHOOK_SECRET
        )
    except (ValueError, stripe.SignatureVerificationError):
        return HttpResponseBadRequest("Invalid signature.")

    event = json.loads(request.body)
    handler = HANDLERS.get(event["type"])
    if handler:
        with transaction.atomic():
            handler(event["data"]["object"], _event_date(event))
    return HttpResponse("ok")


# --- Event handlers -----------------------------------------------------------

def _checkout_completed(session, received_on):
    donor = _find_donor(session.get("metadata"), _session_email(session), _session_name(session))
    if session.get("customer") and not donor.stripe_customer_id:
        donor.stripe_customer_id = session["customer"]
        donor.save(update_fields=["stripe_customer_id"])

    if session["mode"] == "subscription":
        _ensure_plan(session["subscription"], donor, _pounds(session["amount_total"]), received_on)
    elif session["mode"] == "payment" and session.get("payment_status") == "paid":
        _record_donation(
            stripe_id=session.get("payment_intent") or session["id"],
            donor=donor, amount=_pounds(session["amount_total"]),
            kind=Donation.Kind.ONE_OFF, received_on=received_on,
        )


def _invoice_paid(invoice, received_on):
    subscription_id, metadata = _invoice_subscription(invoice)
    if not subscription_id or not invoice.get("amount_paid"):
        return
    amount = _pounds(invoice["amount_paid"])
    plan = MonthlyPlan.objects.filter(stripe_subscription_id=subscription_id).first()
    if not plan:
        # The invoice can arrive before checkout.session.completed.
        donor = _find_donor(metadata, invoice.get("customer_email"), invoice.get("customer_name"))
        plan = _ensure_plan(subscription_id, donor, amount, received_on)
    _record_donation(
        stripe_id=invoice["id"], donor=plan.donor, amount=amount,
        kind=Donation.Kind.MONTHLY, received_on=received_on, plan=plan,
    )


def _subscription_deleted(subscription, received_on):
    for plan in MonthlyPlan.objects.filter(stripe_subscription_id=subscription["id"]).exclude(
        status=MonthlyPlan.Status.CANCELLED
    ):
        plan.status = MonthlyPlan.Status.CANCELLED
        plan.cancelled_on = received_on
        plan.save()


HANDLERS = {
    "checkout.session.completed": _checkout_completed,
    "invoice.paid": _invoice_paid,
    "customer.subscription.deleted": _subscription_deleted,
}


# --- Helpers ------------------------------------------------------------------

def _find_donor(metadata, email, name):
    """The donor who filled in our form (via metadata), else match by email, else a new donor."""
    donor_id = (metadata or {}).get("donor_id")
    donor = Donor.objects.filter(pk=donor_id).first() if donor_id and donor_id.isdigit() else None
    if not donor and email:
        donor = Donor.objects.filter(email__iexact=email).first()
    if not donor:
        first, _, last = (name or "Card donor").partition(" ")
        donor = Donor.objects.create(
            first_name=first, last_name=last, email=email or "", source=Donor.Source.WEBSITE,
            notes="Created automatically from a Stripe card payment.",
        )
    return donor


def _ensure_plan(subscription_id, donor, amount, started_on):
    plan, _ = MonthlyPlan.objects.get_or_create(
        stripe_subscription_id=subscription_id,
        defaults={
            "donor": donor, "amount": amount, "method": MonthlyPlan.Method.STRIPE,
            "day_of_month": min(started_on.day, 28), "started_on": started_on,
        },
    )
    return plan


def _record_donation(*, stripe_id, donor, amount, kind, received_on, plan=None):
    Donation.objects.get_or_create(
        stripe_payment_id=stripe_id,
        defaults={
            "donor": donor, "monthly_plan": plan, "amount": amount, "kind": kind,
            "method": Donation.Method.STRIPE, "status": Donation.Status.COMPLETED,
            "received_on": received_on, "reference": "Stripe card payment",
        },
    )


def _invoice_subscription(invoice):
    """Subscription id and metadata of an invoice (Stripe moved these fields in 2025, so check both places)."""
    details = (invoice.get("parent") or {}).get("subscription_details") or invoice.get("subscription_details") or {}
    subscription = details.get("subscription") or invoice.get("subscription")
    if isinstance(subscription, dict):
        subscription = subscription.get("id")
    return subscription, details.get("metadata") or {}


def _session_email(session):
    return (session.get("customer_details") or {}).get("email") or session.get("customer_email")


def _session_name(session):
    return (session.get("customer_details") or {}).get("name")


def _pounds(pence):
    return Decimal(pence) / 100


def _event_date(event):
    created = datetime.datetime.fromtimestamp(event.get("created", 0) or timezone.now().timestamp(), tz=datetime.UTC)
    return timezone.localdate(created)
