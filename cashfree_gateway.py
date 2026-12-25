"""Small server-side Cashfree PG client; credentials never leave this module."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
from datetime import date
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

SUPPORTED_CURRENCIES = {"INR", "USD"}
BASE_DIR = Path(__file__).resolve().parent
logger = logging.getLogger(__name__)

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None

_ENV_FILE = BASE_DIR / ".env"
_ENV_FILE_LOADED = bool(load_dotenv and load_dotenv(_ENV_FILE, override=False))
if load_dotenv:
    load_dotenv(BASE_DIR / "env", override=False)


class CashfreeError(Exception):
    def __init__(self, message: str, status_code: int = 502, code: str = "CASHFREE_ERROR"):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def mode() -> str:
    value = (os.getenv("CASHFREE_ENV") or "sandbox").strip().lower()
    if value in {"sandbox", "test"}:
        return "sandbox"
    if value in {"production", "prod", "live"}:
        return "production"
    return "invalid"


def client_id() -> str:
    candidates = (
        os.getenv("CASHFREE_CLIENT_ID", ""),
        os.getenv("CASHFREE_APP_ID", ""),
    )
    real = [str(value or "").strip() for value in candidates if str(value or "").strip()]
    for value in real:
        if not _placeholder(value):
            return value
    return real[0] if real else ""


def client_secret() -> str:
    candidates = (
        os.getenv("CASHFREE_CLIENT_SECRET", ""),
        os.getenv("CASHFREE_SECRET_KEY", ""),
    )
    real = [str(value or "").strip() for value in candidates if str(value or "").strip()]
    for value in real:
        if not _placeholder(value):
            return value
    return real[0] if real else ""


def webhook_secret() -> str:
    """Return the dedicated Cashfree webhook signing secret.

    Never substitute the API client secret: webhook signatures use the
    webhook signing secret configured for the endpoint in Cashfree.
    """
    configured = (os.getenv("CASHFREE_WEBHOOK_SECRET") or "").strip()
    return "" if _placeholder(configured) else configured


def api_version() -> str:
    return (os.getenv("CASHFREE_API_VERSION") or "2025-01-01").strip()


def env_file_loaded() -> bool:
    return _ENV_FILE_LOADED


def _placeholder(value: str) -> bool:
    normalized = str(value or "").strip().upper()
    if not normalized:
        return True
    return normalized.startswith(("YOUR_", "REPLACE_", "TEST_GW_")) or "SMART_ANALYTICS" in normalized


def configuration_validation() -> dict[str, Any]:
    """Central, secret-safe configuration validation used by all backend paths."""
    cid = client_id()
    secret = client_secret()
    selected_mode = mode()
    version = api_version()
    issues = []

    if not cid:
        issues.append("Client ID is missing")
    elif _placeholder(cid):
        issues.append("Client ID is empty or still a placeholder")

    if not secret:
        issues.append("Client secret is missing")
    elif _placeholder(secret):
        issues.append("Client secret is empty or still a placeholder")

    if selected_mode == "invalid":
        issues.append("CASHFREE_ENV must be sandbox or production")

    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", version):
            raise ValueError
        date.fromisoformat(version)
    except ValueError:
        issues.append("CASHFREE_API_VERSION must be a valid date in YYYY-MM-DD format")

    if cid and secret and not _placeholder(cid) and not _placeholder(secret) and selected_mode != "invalid":
        if selected_mode == "sandbox" and secret.lower().startswith("cfsk_ma_prod_"):
            issues.append("A production secret key is configured while CASHFREE_ENV=sandbox")
        if selected_mode == "production" and secret.lower().startswith("cfsk_ma_test_"):
            issues.append("A sandbox secret key is configured while CASHFREE_ENV=production")

    return {
        "configured": not issues,
        "mode": selected_mode,
        "api_version": version,
        "app_id_present": bool(cid and not _placeholder(cid)),
        "secret_present": bool(secret and not _placeholder(secret)),
        "env_file_loaded": env_file_loaded(),
        "issues": issues,
    }


def is_configured() -> bool:
    return bool(configuration_validation()["configured"])


def international_configured_flag() -> bool:
    """Server flag indicating whether Cashfree international (USD) settlement is enabled."""
    return os.getenv("CASHFREE_INTERNATIONAL_ENABLED", "0").strip().lower() in {"1", "true", "yes", "enabled"}


def _base_url() -> str:
    raw_env = os.getenv("CASHFREE_ENV", "sandbox").strip().lower()
    if raw_env in {"sandbox", "test"}:
        return "https://sandbox.cashfree.com/pg"
    if raw_env in {"production", "prod", "live"}:
        return "https://api.cashfree.com/pg"
    raise CashfreeError("CASHFREE_ENV must be sandbox or production.", 503, "INVALID_ENV")


def _extract_error_details(error: HTTPError) -> tuple[str, str]:
    raw_message = ""
    raw_code = ""
    try:
        body = error.read(64 * 1024).decode("utf-8", errors="replace")
        parsed = json.loads(body) if body else {}
        if isinstance(parsed, dict):
            raw_message = str(parsed.get("message") or parsed.get("error_description") or "").strip()
            raw_code = str(parsed.get("code") or parsed.get("type") or "").strip()
    except Exception:
        pass
    finally:
        try:
            error.close()
        except Exception:
            pass
    return raw_message, raw_code


def _request(method: str, path: str, body: dict[str, Any] | None = None, idempotency_key: str = "") -> Any:
    if not is_configured():
        raise CashfreeError(
            "Cashfree API credentials are not configured on the server. "
            "Set valid CASHFREE_CLIENT_ID and CASHFREE_CLIENT_SECRET in the project .env file "
            "(or use the supported CASHFREE_APP_ID and CASHFREE_SECRET_KEY aliases).",
            503,
            "CASHFREE_NOT_CONFIGURED",
        )

    headers = {
        "accept": "application/json",
        "content-type": "application/json",
        "x-api-version": api_version(),
        "x-client-id": client_id(),
        "x-client-secret": client_secret(),
    }
    if idempotency_key:
        headers["x-idempotency-key"] = idempotency_key

    data = json.dumps(body, separators=(",", ":")).encode("utf-8") if body is not None else None
    request = Request(_base_url() + path, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=20) as response:
            response_body = response.read(2 * 1024 * 1024)
        logger.info("Cashfree API request succeeded (mode=%s).", mode())
    except HTTPError as error:
        status = getattr(error, "code", 502) or 502
        cf_message, cf_code = _extract_error_details(error)
        logger.warning(
            "Cashfree API request failed (mode=%s, http_status=%s, code=%s).",
            mode(),
            status,
            cf_code or "unavailable",
        )
        lower_msg = f"{cf_code} {cf_message}".lower()
        if any(
            token in lower_msg
            for token in ("currency", "international", "usd", "cross border", "cross-border", "settlement")
        ):
            raise CashfreeError(
                "International (USD) payment is not enabled or settlement configuration is missing on this Cashfree merchant account. "
                "Please enable international payments in Cashfree Merchant Dashboard or pay in INR (₹99).",
                422,
                "INTERNATIONAL_NOT_SUPPORTED",
            ) from None
        if status in {401, 403}:
            raise CashfreeError(
                "Cashfree authentication failed. Check the client ID, client secret, and CASHFREE_ENV "
                "for the selected environment.",
                502,
                "CASHFREE_AUTH_ERROR",
            ) from None
        safe_msg = cf_message or "Cashfree rejected the payment request."
        raise CashfreeError(safe_msg, 502 if status >= 500 else 400, cf_code or "CASHFREE_REJECTED") from None
    except (TimeoutError, URLError, OSError) as error:
        logger.warning("Cashfree API could not be reached (mode=%s).", mode())
        raise CashfreeError("Cashfree could not be reached. Please retry.", 503, "CASHFREE_UNREACHABLE") from error

    try:
        return json.loads(response_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CashfreeError("Cashfree returned an invalid response.", 502, "CASHFREE_INVALID_JSON") from error


def create_order(
    order_id: str,
    amount: float,
    customer_id: str,
    customer_email: str,
    customer_phone: str,
    return_url: str,
    currency: str = "INR",
    customer_name: str = "",
    notify_url: str = "",
    order_note: str = "GW Smart Analytics dashboard and report",
) -> dict[str, Any]:
    normalized_currency = str(currency or "INR").strip().upper()
    if normalized_currency not in SUPPORTED_CURRENCIES:
        raise CashfreeError(f"Unsupported currency: {normalized_currency}", 400, "UNSUPPORTED_CURRENCY")
    if normalized_currency == "USD" and not international_configured_flag():
        raise CashfreeError(
            "International (USD) payments are not enabled for this merchant configuration. Please use INR (₹99).",
            422,
            "INTERNATIONAL_NOT_SUPPORTED",
        )

    if mode() == "production" and not str(return_url).lower().startswith("https://"):
        raise CashfreeError(
            "Cashfree production requires an https return URL. Set GW_PUBLIC_BASE_URL to your public "
            "https domain (or an https tunnel such as ngrok), or use sandbox keys with CASHFREE_ENV=sandbox.",
            400,
            "HTTPS_REQUIRED",
        )
    if notify_url and not str(notify_url).lower().startswith("https://"):
        notify_url = ""  # Cashfree rejects non-https webhook URLs

    customer_details: dict[str, Any] = {
        "customer_id": str(customer_id),
        "customer_email": customer_email,
        "customer_phone": customer_phone,
    }
    if customer_name:
        customer_details["customer_name"] = customer_name[:100]

    order_meta: dict[str, Any] = {"return_url": return_url}
    if notify_url:
        order_meta["notify_url"] = notify_url

    payload: dict[str, Any] = {
        "order_id": order_id,
        "order_amount": round(float(amount), 2),
        "order_currency": normalized_currency,
        "customer_details": customer_details,
        "order_meta": order_meta,
        "order_note": order_note[:250],
    }

    result = _request("POST", "/orders", payload, idempotency_key=order_id)
    if not isinstance(result, dict):
        raise CashfreeError("Cashfree returned an invalid order response.", 502)
    return result


def create_payment_link(
    link_id: str,
    amount: float,
    customer_email: str,
    customer_phone: str,
    customer_name: str,
    return_url: str,
    notify_url: str,
    purpose: str,
    notes: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Create a single-use Cashfree Payment Link for a server-priced purchase."""
    if not link_id or len(link_id) > 50 or not all(ch.isalnum() or ch in "-_" for ch in link_id):
        raise CashfreeError("Invalid Cashfree payment link reference.", 400, "INVALID_LINK_ID")
    if float(amount) <= 0:
        raise CashfreeError("Payment amount must be positive.", 400, "INVALID_AMOUNT")
    phone = "".join(ch for ch in str(customer_phone) if ch.isdigit())[-10:]
    if len(phone) < 10:
        raise CashfreeError("A valid customer phone is required for Cashfree Payment Links.", 400, "INVALID_PHONE")
    payload: dict[str, Any] = {
        "link_id": link_id,
        "link_amount": round(float(amount), 2),
        "link_currency": "INR",
        "link_purpose": str(purpose)[:250],
        "link_partial_payments": False,
        "customer_details": {
            "customer_name": str(customer_name or "Customer")[:100],
            "customer_email": str(customer_email or "")[:254],
            "customer_phone": phone,
            "country_code": "+91",
        },
        "link_meta": {"return_url": return_url, "notify_url": notify_url},
        "link_notify": {"send_email": False, "send_sms": False},
        "link_notes": {str(k)[:50]: str(v)[:200] for k, v in (notes or {}).items()},
    }
    result = _request("POST", "/links", payload, idempotency_key=link_id)
    if not isinstance(result, dict):
        raise CashfreeError("Cashfree returned an invalid payment link response.", 502)
    return result


def fetch_payment_link(link_id: str) -> dict[str, Any]:
    """Fetch authoritative Payment Link details from Cashfree."""
    result = _request("GET", f"/links/{quote(link_id, safe='')}")
    if not isinstance(result, dict):
        raise CashfreeError("Cashfree returned an invalid payment link response.", 502)
    return result


def fetch_payment_link_orders(link_id: str) -> list[dict[str, Any]]:
    """List the Cashfree orders associated with one Payment Link."""
    result = _request("GET", f"/links/{quote(link_id, safe='')}/orders")
    if not isinstance(result, list):
        raise CashfreeError("Cashfree returned an invalid payment link orders response.", 502)
    return [item for item in result if isinstance(item, dict)]


def fetch_order(order_id: str) -> dict[str, Any]:
    result = _request("GET", f"/orders/{quote(order_id, safe='')}")
    if not isinstance(result, dict):
        raise CashfreeError("Cashfree returned an invalid order response.", 502)
    return result


def fetch_order_payments(order_id: str) -> list[dict[str, Any]]:
    result = _request("GET", f"/orders/{quote(order_id, safe='')}/payments")
    if not isinstance(result, list):
        raise CashfreeError("Cashfree returned an invalid payment response.", 502)
    return [payment for payment in result if isinstance(payment, dict)]


def create_refund(
    order_id: str,
    refund_id: str,
    refund_amount: float,
    refund_note: str = "Refund initiated by GW Smart Analytics administrator",
    refund_speed: str = "STANDARD",
) -> dict[str, Any]:
    payload = {
        "refund_amount": round(float(refund_amount), 2),
        "refund_id": refund_id,
        "refund_note": refund_note[:250],
        "refund_speed": refund_speed if refund_speed in {"STANDARD", "INSTANT"} else "STANDARD",
    }
    result = _request(
        "POST",
        f"/orders/{quote(order_id, safe='')}/refunds",
        payload,
        idempotency_key=refund_id,
    )
    if not isinstance(result, dict):
        raise CashfreeError("Cashfree returned an invalid refund response.", 502)
    return result


def fetch_refund(order_id: str, refund_id: str) -> dict[str, Any]:
    result = _request(
        "GET",
        f"/orders/{quote(order_id, safe='')}/refunds/{quote(refund_id, safe='')}",
    )
    if not isinstance(result, dict):
        raise CashfreeError("Cashfree returned an invalid refund response.", 502)
    return result


def verify_webhook_signature(timestamp: str, signature: str, raw_body: bytes) -> bool:
    secret = webhook_secret()
    timestamp = str(timestamp or "").strip()
    if not secret or not timestamp.isdigit() or len(timestamp) not in {10, 13} or not signature:
        return False
    expected = base64.b64encode(
        hmac.new(
            secret.encode("utf-8"),
            timestamp.encode("utf-8") + raw_body,
            hashlib.sha256,
        ).digest()
    ).decode("ascii")
    return hmac.compare_digest(expected, signature)
