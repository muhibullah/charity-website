# Card payments with Stripe

Donors pay on Stripe's secure page; the money goes to your bank account a few days later.
Each payment is recorded automatically in the admin (**Money in → Donations**, method "Card (Stripe)"),
and monthly card gifts appear under **Monthly plans**.

Until the keys below are added, the Donate page simply hides the card option — nothing breaks.

---

## 1. Create your Stripe account (you)

1. Go to **https://dashboard.stripe.com/register** and sign up.
2. You can start in **test mode** straight away — no ID or bank details needed yet.
   Test mode uses fake cards and moves no real money.

## 2. Get the test keys

In the Stripe dashboard, make sure **Test mode** is switched on (top right), then:

1. **Secret key:** Developers → **API keys** → copy the **Secret key** (starts with `sk_test_`).
2. **Webhook** (how Stripe tells the website a payment went through):
   Developers → **Webhooks** → **Add endpoint**
   - Endpoint URL: `https://yaawar.eu.pythonanywhere.com/stripe/webhook/`
   - Events to send: `checkout.session.completed`, `invoice.paid`, `customer.subscription.deleted`
   - Save, then copy the **Signing secret** (starts with `whsec_`).

Keep both secret — never post them in WhatsApp, email or chat.

## 3. Add the keys to the live site (you, in a PythonAnywhere Bash console)

```bash
cd ~/charity-website
nano .env
```

Add these two lines at the bottom with your own values, then press **Ctrl+O**, **Enter**, **Ctrl+X** to save:

```
STRIPE_SECRET_KEY=sk_test_...
STRIPE_WEBHOOK_SECRET=whsec_...
```

Then update the code and reload:

```bash
git pull
.venv/bin/pip install -r requirements.txt
.venv/bin/python manage.py collectstatic --noinput
```

Click **Reload** on the **Web** tab.

## 4. Test it

On the Donate page choose an amount, fill in the form and click **Pay by card**. Use Stripe's test card:

- Card number: `4242 4242 4242 4242`
- Any future expiry date, any 3-digit CVC, any postcode

After paying you should land on the Thank-you page, and within a minute the donation appears in the admin.
Try both **Just once** and **Every month**.

## 5. Go live (real money)

1. In Stripe, click **Activate account** and fill in your details: photo ID, address and the bank
   account for payouts. As a group that isn't a registered charity, sign up as an individual.
2. Switch the dashboard to **Live mode** and repeat step 2 (live keys start with `sk_live_`;
   the live webhook needs its own endpoint and signing secret).
3. Replace both lines in `.env` with the live values and click **Reload**.

---

## Everyday questions

- **A donor wants to stop their monthly card gift:** Stripe dashboard → **Subscriptions** → find them →
  **Cancel**. The website marks their monthly plan as cancelled automatically.
- **Refunds:** Stripe dashboard → **Payments** → the payment → **Refund**. Then set that donation's
  status to **Refunded** in the admin, so the website totals stay correct.
- **Fees:** Stripe takes its fee before paying out, so a £10 gift arrives as roughly £9.65.
  The admin records the full £10 the donor gave.
