import json
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

import stripe
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import Donation, Donor, MonthlyPlan

STRIPE_ON = override_settings(STRIPE_SECRET_KEY="sk_test_dummy", STRIPE_WEBHOOK_SECRET="whsec_dummy")
SIGNATURE_OK = mock.patch("stripe.Webhook.construct_event")

DONATE_FORM = {
    "frequency": "one_off", "amount": "20", "first_name": "Amina", "last_name": "Noori",
    "email": "amina@example.com", "consent": "on",
}


@STRIPE_ON
class CheckoutTests(TestCase):
    def post(self, **extra):
        return self.client.post(reverse("website:donate"), {**DONATE_FORM, **extra})

    def test_card_button_sends_donor_to_stripe(self):
        fake = SimpleNamespace(url="https://checkout.stripe.com/c/pay/test")
        with mock.patch("stripe.checkout.Session.create", return_value=fake) as create:
            response = self.post(pay="card")
        self.assertRedirects(response, fake.url, fetch_redirect_response=False)
        params = create.call_args.kwargs
        donor = Donor.objects.get(email="amina@example.com")
        self.assertEqual(params["mode"], "payment")
        self.assertEqual(params["allowed_payment_method_types"], ["card"])
        self.assertEqual(params["line_items"][0]["price_data"]["unit_amount"], 2000)
        self.assertEqual(params["metadata"], {"donor_id": str(donor.pk)})

    def test_monthly_uses_a_subscription(self):
        fake = SimpleNamespace(url="https://checkout.stripe.com/c/pay/test")
        with mock.patch("stripe.checkout.Session.create", return_value=fake) as create:
            self.post(pay="card", frequency="monthly")
        params = create.call_args.kwargs
        self.assertEqual(params["mode"], "subscription")
        self.assertEqual(params["line_items"][0]["price_data"]["recurring"], {"interval": "month"})

    def test_bank_button_skips_stripe(self):
        with mock.patch("stripe.checkout.Session.create") as create:
            response = self.post(pay="bank")
        create.assert_not_called()
        self.assertRedirects(response, reverse("website:thanks"))

    def test_stripe_error_keeps_donor_and_shows_message(self):
        with mock.patch("stripe.checkout.Session.create", side_effect=stripe.APIConnectionError("down")):
            response = self.post(pay="card")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Card payments aren")
        self.assertTrue(Donor.objects.filter(email="amina@example.com").exists())

    def test_donate_page_shows_card_button(self):
        self.assertContains(self.client.get(reverse("website:donate")), "Pay by card")

    @override_settings(STRIPE_SECRET_KEY="")
    def test_no_card_button_without_keys(self):
        self.assertNotContains(self.client.get(reverse("website:donate")), "Pay by card")


@STRIPE_ON
class WebhookTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.donor = Donor.objects.create(first_name="Amina", email="amina@example.com")

    def send(self, event_type, obj, created=1795000000):
        with SIGNATURE_OK:
            return self.client.post(
                reverse("stripe_webhook"),
                data=json.dumps({"type": event_type, "created": created, "data": {"object": obj}}),
                content_type="application/json", HTTP_STRIPE_SIGNATURE="t=1,v1=x",
            )

    def one_off_session(self):
        return {
            "id": "cs_1", "mode": "payment", "payment_status": "paid", "payment_intent": "pi_1",
            "amount_total": 2000, "customer": None, "metadata": {"donor_id": str(self.donor.pk)},
        }

    def monthly_session(self):
        return {
            "id": "cs_2", "mode": "subscription", "subscription": "sub_1", "amount_total": 1000,
            "customer": "cus_1", "metadata": {"donor_id": str(self.donor.pk)},
        }

    def invoice(self, invoice_id="in_1"):
        # Current Stripe API shape: subscription details live under "parent".
        return {
            "id": invoice_id, "amount_paid": 1000, "customer_email": "amina@example.com",
            "parent": {"subscription_details": {"subscription": "sub_1", "metadata": {"donor_id": str(self.donor.pk)}}},
        }

    def test_one_off_payment_is_recorded_once(self):
        self.send("checkout.session.completed", self.one_off_session())
        self.send("checkout.session.completed", self.one_off_session())  # Stripe retries are harmless
        donation = Donation.objects.get()
        self.assertEqual(donation.amount, Decimal("20.00"))
        self.assertEqual(donation.donor, self.donor)
        self.assertEqual(donation.method, Donation.Method.STRIPE)
        self.assertEqual(donation.kind, Donation.Kind.ONE_OFF)

    def test_monthly_plan_and_payments(self):
        self.send("checkout.session.completed", self.monthly_session())
        self.send("invoice.paid", self.invoice("in_1"))
        self.send("invoice.paid", self.invoice("in_2"))
        plan = MonthlyPlan.objects.get()
        self.assertEqual((plan.amount, plan.method, plan.donor), (Decimal("10.00"), "stripe", self.donor))
        self.assertEqual(plan.donations.count(), 2)
        self.donor.refresh_from_db()
        self.assertEqual(self.donor.stripe_customer_id, "cus_1")

    def test_invoice_before_checkout_event(self):
        self.send("invoice.paid", self.invoice())
        self.send("checkout.session.completed", self.monthly_session())
        self.assertEqual(MonthlyPlan.objects.count(), 1)
        self.assertEqual(Donation.objects.get().monthly_plan, MonthlyPlan.objects.get())

    def test_older_invoice_shape(self):
        invoice = {"id": "in_old", "amount_paid": 1000, "subscription": "sub_1",
                   "subscription_details": {"metadata": {"donor_id": str(self.donor.pk)}}}
        self.send("invoice.paid", invoice)
        self.assertEqual(Donation.objects.get().donor, self.donor)

    def test_cancelled_subscription(self):
        self.send("checkout.session.completed", self.monthly_session())
        self.send("customer.subscription.deleted", {"id": "sub_1"})
        plan = MonthlyPlan.objects.get()
        self.assertEqual(plan.status, MonthlyPlan.Status.CANCELLED)
        self.assertIsNotNone(plan.cancelled_on)

    def test_unknown_payer_becomes_new_donor(self):
        session = {**self.one_off_session(), "metadata": {},
                   "customer_details": {"email": "new@example.com", "name": "Sara Karimi"}}
        self.send("checkout.session.completed", session)
        donor = Donation.objects.get().donor
        self.assertEqual((donor.first_name, donor.last_name, donor.source), ("Sara", "Karimi", "website"))

    def test_bad_signature_is_rejected(self):
        response = self.client.post(
            reverse("stripe_webhook"), data="{}", content_type="application/json", HTTP_STRIPE_SIGNATURE="bad"
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Donation.objects.exists())
