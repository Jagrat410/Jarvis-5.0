"""Optional Stripe checkout, payment verification, and confirmed onboarding."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from typing import Callable


class BillingError(RuntimeError):
    """Raised when billing configuration or a payment event is invalid."""


class BillingGateway:
    def __init__(
        self,
        *,
        stripe_module=None,
        environ=None,
    ) -> None:
        self._stripe = stripe_module
        self._environ = environ if environ is not None else os.environ

    def request_price_creation(
        self,
        product_name: str,
        unit_amount: int,
        currency: str = "usd",
        *,
        interval: str = "month",
        gateway=None,
    ):
        product_name = str(product_name or "").strip()
        if not product_name or len(product_name) > 120:
            raise BillingError("Product name must contain 1-120 characters.")
        if isinstance(unit_amount, bool) or not isinstance(unit_amount, int) or unit_amount < 50:
            raise BillingError("Price must be an integer of at least 50 minor currency units.")
        currency = str(currency or "").strip().lower()
        if not re.fullmatch(r"[a-z]{3}", currency):
            raise BillingError("Currency must be a three-letter ISO code.")
        interval = str(interval or "").strip().lower()
        if interval not in {"month", "year"}:
            raise BillingError("Recurring interval must be month or year.")
        gateway = gateway or self._action_gateway()
        return gateway.request_confirmed_external(
            "create Stripe product price",
            f"Create {product_name} at {unit_amount} {currency.upper()} per {interval}.",
            lambda: self._create_price(product_name, unit_amount, currency, interval),
        )

    def request_checkout_link(
        self,
        price_id: str,
        success_url: str,
        cancel_url: str,
        *,
        gateway=None,
    ):
        price_id = str(price_id or "").strip()
        if not price_id.startswith("price_"):
            raise BillingError("A Stripe price ID is required.")
        for url in (success_url, cancel_url):
            if not str(url).startswith("https://"):
                raise BillingError("Checkout return URLs must use HTTPS.")
        gateway = gateway or self._action_gateway()
        return gateway.request_confirmed_external(
            "create Stripe checkout link",
            f"Create a hosted checkout session for price {price_id}.",
            lambda: self._create_checkout_link(price_id, success_url, cancel_url),
        )

    def _create_checkout_link(
        self,
        price_id: str,
        success_url: str,
        cancel_url: str,
    ) -> str:
        stripe = self._stripe_module()
        stripe.api_key = self._required_env("STRIPE_SECRET_KEY")
        session = stripe.checkout.Session.create(
            mode="subscription",
            line_items=[{"price": price_id, "quantity": 1}],
            success_url=success_url,
            cancel_url=cancel_url,
        )
        url = getattr(session, "url", None)
        if not url:
            raise BillingError("Stripe returned no checkout URL.")
        return str(url)

    def _create_price(self, product_name, unit_amount, currency, interval) -> str:
        stripe = self._stripe_module()
        stripe.api_key = self._required_env("STRIPE_SECRET_KEY")
        product = stripe.Product.create(name=product_name)
        price = stripe.Price.create(
            product=product.id,
            unit_amount=unit_amount,
            currency=currency,
            recurring={"interval": interval},
        )
        return str(price.id)

    def verify_payment_event(self, payload: bytes, signature: str) -> dict:
        stripe = self._stripe_module()
        secret = self._required_env("STRIPE_WEBHOOK_SECRET")
        try:
            event = stripe.Webhook.construct_event(
                payload,
                str(signature or ""),
                secret,
            )
        except Exception as exc:
            raise BillingError(f"Stripe webhook verification failed: {exc}") from exc
        event_type = self._value(event, "type")
        data = self._value(event, "data", {})
        obj = self._value(data, "object", {})
        if event_type != "checkout.session.completed":
            return {"paid": False, "reason": f"Ignored event type: {event_type}"}
        if self._value(obj, "payment_status") != "paid":
            return {"paid": False, "reason": "Checkout session is not marked paid."}
        customer_email = self._value(obj, "customer_email")
        if not customer_email:
            customer_details = self._value(obj, "customer_details", {})
            customer_email = self._value(customer_details, "email")
        if not customer_email:
            raise BillingError("Verified paid event did not include a buyer email.")
        session_id = str(self._value(obj, "id") or "")
        if not session_id:
            raise BillingError("Verified paid event did not include a checkout session ID.")
        signing_key = self._required_env("JARVIS_LICENSE_SIGNING_KEY").encode("utf-8")
        license_digest = hmac.new(
            signing_key,
            session_id.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return {
            "paid": True,
            "customer_email": str(customer_email),
            "checkout_session_id": session_id,
            "license_key": f"JRV-{license_digest[:32].upper()}",
        }

    def request_onboarding_delivery(
        self,
        payment: dict,
        download_url: str,
        quickstart: str,
        mailer: Callable,
        *,
        gateway=None,
    ):
        if not payment.get("paid") or not payment.get("license_key"):
            raise BillingError("A verified, paid checkout is required for onboarding.")
        if not str(download_url).startswith("https://") or not callable(mailer):
            raise BillingError("A secure download URL and configured mailer are required.")
        message = {
            "to": payment["customer_email"],
            "license_key": payment["license_key"],
            "download_url": download_url,
            "quickstart": str(quickstart),
        }
        gateway = gateway or self._action_gateway()
        return gateway.request_confirmed_external(
            "email buyer onboarding",
            f"Email the verified buyer at {payment['customer_email']} their license, "
            "download link, and quickstart.",
            lambda: mailer(message),
        )

    def _stripe_module(self):
        if self._stripe is not None:
            return self._stripe
        try:
            import stripe
        except ImportError as exc:
            raise BillingError(
                "Stripe is optional; install requirements-business.txt in the isolated environment."
            ) from exc
        self._stripe = stripe
        return stripe

    def _required_env(self, name: str) -> str:
        value = str(self._environ.get(name, "")).strip()
        if not value:
            raise BillingError(f"Missing required environment variable: {name}")
        return value

    @staticmethod
    def _value(value, key, default=None):
        if isinstance(value, dict):
            return value.get(key, default)
        return getattr(value, key, default)

    @staticmethod
    def _action_gateway():
        from core.action_gateway import ActionGateway

        return ActionGateway()
