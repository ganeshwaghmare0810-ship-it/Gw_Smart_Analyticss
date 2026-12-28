"""
GW Analytics - Email Notification Dispatcher
============================================
Handles automated notifications:
- Registration Welcome
- Login Alert
- Payment & Dashboard Purchase Receipt
- Payment Failure
- Access Expiry Reminder
- Renewal Confirmation
- Refund Confirmation
- Password Reset

Features:
- Non-blocking background thread dispatch
- Persistent file audit logging (email_notifications.log)
- Brevo HTTPS API (BREVO_API_KEY) or SMTP, with fallback to local log delivery
"""

import html as _html
import json
import os
import smtplib
import threading
import urllib.request
from datetime import datetime
from email.message import EmailMessage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from pathlib import Path
from typing import Any, Dict, Optional

BASE_DIR = Path(__file__).resolve().parent
try:
    from dotenv import load_dotenv
    load_dotenv(BASE_DIR / ".env")
except ImportError:
    pass

LOG_FILE = BASE_DIR / "email_notifications.log"

SMTP_HOST = os.getenv("GW_SMTP_HOST") or os.getenv("SMTP_HOST", "")
SMTP_PORT = int(os.getenv("GW_SMTP_PORT") or os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("GW_SMTP_USER") or os.getenv("SMTP_USERNAME", "")
SMTP_PASS = os.getenv("GW_SMTP_PASS") or os.getenv("SMTP_PASSWORD", "")
SENDER_EMAIL = os.getenv("GW_SENDER_EMAIL") or SMTP_USER
SENDER_NAME = os.getenv("SMTP_FROM_NAME", "GW Smart Analytics")
SUPPORT_EMAIL = os.getenv("GW_SUPPORT_EMAIL", "gwsmartanalytics0810@gmail.com")


def _public_base_url() -> str:
    return os.getenv("GW_PUBLIC_BASE_URL", "https://gw-smart-analyticss.onrender.com").rstrip("/")


def _smtp_ready() -> bool:
    return bool(
        SMTP_HOST
        and SMTP_USER
        and SMTP_PASS
        and SMTP_PASS != "replace_with_google_app_password"
    )


BREVO_API_KEY = os.getenv("BREVO_API_KEY", "").strip()
BREVO_URL = "https://api.brevo.com/v3/smtp/email"


def _email_ready() -> bool:
    if BREVO_API_KEY:
        return bool(SENDER_EMAIL)
    return _smtp_ready()


def _send_via_brevo(to_email: str, subject: str, body_text: str,
                    body_html: Optional[str] = None, reply_to: Optional[str] = None):
    """Sends over HTTPS (port 443). Raises OSError if Brevo does not accept the mail."""
    payload = {
        "sender": {"name": SENDER_NAME, "email": SENDER_EMAIL},
        "to": [{"email": to_email}],
        "subject": subject,
        "textContent": body_text,
    }
    if body_html:
        payload["htmlContent"] = body_html
    if reply_to:
        payload["replyTo"] = {"email": reply_to}
    req = urllib.request.Request(
        BREVO_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"api-key": BREVO_API_KEY, "Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15):
        pass


def send_contact_message(name: str, sender_email: str, subject: str, message: str):
    """Delivers a contact form submission to the configured support inbox."""
    if not _email_ready():
        raise RuntimeError(
            "Email delivery is not configured. Set BREVO_API_KEY and GW_SENDER_EMAIL, or the SMTP settings."
        )

    mail = EmailMessage()
    mail["Subject"] = f"[GW Smart Analytics] {subject}"
    mail["From"] = formataddr((SENDER_NAME, SENDER_EMAIL or SMTP_USER))
    mail["To"] = SUPPORT_EMAIL
    mail["Reply-To"] = sender_email
    mail.set_content(
        f"New message from the GW Smart Analytics contact form.\n\n"
        f"Name: {name}\n"
        f"Reply email: {sender_email}\n"
        f"Subject: {subject}\n\n"
        f"Message:\n{message}\n"
    )

    try:
        if BREVO_API_KEY:
            _send_via_brevo(SUPPORT_EMAIL, mail["Subject"], mail.get_content(), reply_to=sender_email)
        else:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as smtp:
                smtp.starttls()
                smtp.login(SMTP_USER, SMTP_PASS)
                smtp.send_message(mail)
    except (OSError, smtplib.SMTPException) as error:
        print(f"[GW EMAIL Warning] Contact message failed: {error}")
        raise RuntimeError("The contact message could not be sent.") from error

    _log_email_to_file(SUPPORT_EMAIL, mail["Subject"], mail.get_content(), "SENT via SMTP")


def _log_email_to_file(to_email: str, subject: str, body_text: str, status: str):
    """Appends dispatched email details to email_notifications.log for verification."""
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"\n[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] [{status}]\n")
            f.write(f"TO: {to_email}\n")
            f.write(f"SUBJECT: {subject}\n")
            f.write(f"MESSAGE:\n{body_text.strip()}\n")
            f.write("-" * 60 + "\n")
    except Exception as e:
        print(f"[Mailer Log Error] {e}")


def _dispatch_worker(to_email: str, subject: str, body_text: str, body_html: Optional[str] = None):
    """Background worker that attempts SMTP transmission, falling back to audit logging."""
    if not to_email:
        return

    if BREVO_API_KEY and SENDER_EMAIL:
        try:
            _send_via_brevo(to_email, subject, body_text, body_html)
            _log_email_to_file(to_email, subject, body_text, "SENT via Brevo")
            return
        except Exception as e:
            print(f"[GW EMAIL Brevo Warning] Delivery failed: {e}. Saved to local audit log.")
    elif _smtp_ready():
        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = f"{SENDER_NAME} <{SENDER_EMAIL}>"
            msg["To"] = to_email

            msg.attach(MIMEText(body_text, "plain", "utf-8"))
            if body_html:
                msg.attach(MIMEText(body_html, "html", "utf-8"))

            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=12) as server:
                server.starttls()
                server.login(SMTP_USER, SMTP_PASS)
                server.sendmail(SENDER_EMAIL, [to_email], msg.as_string())

            _log_email_to_file(to_email, subject, body_text, "SENT via SMTP")
            return
        except Exception as e:
            print(f"[GW EMAIL SMTP Warning] Delivery failed: {e}. Saved to local audit log.")

    _log_email_to_file(to_email, subject, body_text, "DISPATCHED (Audit Log)")


def send_async_email(to_email: str, subject: str, body_text: str, body_html: Optional[str] = None):
    """Spawns an asynchronous daemon thread to deliver email without blocking web request."""
    thread = threading.Thread(
        target=_dispatch_worker,
        args=(to_email, subject, body_text, body_html),
        daemon=True,
    )
    thread.start()


def _wrap_html(title: str, badge_text: str, badge_bg: str, badge_fg: str, content_html: str, cta_url: str = "", cta_label: str = "") -> str:
    cta_block = ""
    if cta_url and cta_label:
        cta_block = (
            f'<div style="text-align:center;margin:24px 0;">'
            f'<a href="{_html.escape(cta_url)}" style="background:linear-gradient(135deg,#0d47a1,#4f46e5);color:#fff;'
            f'padding:12px 28px;text-decoration:none;border-radius:10px;font-weight:bold;display:inline-block;">'
            f'{_html.escape(cta_label)}</a></div>'
        )
    return f"""
    <div style="font-family:Inter,Segoe UI,Arial,sans-serif;max-width:620px;margin:auto;padding:28px;border:1px solid #e2e8f0;border-radius:14px;background:#ffffff;color:#0f172a;">
      <div style="display:flex;justify-content:space-between;align-items:center;border-bottom:2px solid #eef2ff;padding-bottom:14px;margin-bottom:18px;">
        <h2 style="color:#0f172a;margin:0;font-size:20px;">GW Smart Analytics</h2>
        <span style="background:{badge_bg};color:{badge_fg};padding:5px 12px;border-radius:999px;font-weight:700;font-size:11px;">{_html.escape(badge_text)}</span>
      </div>
      <h3 style="margin:0 0 12px;color:#1e3a8a;">{_html.escape(title)}</h3>
      {content_html}
      {cta_block}
      <hr style="border:none;border-top:1px solid #e2e8f0;margin:22px 0;">
      <p style="font-size:12px;color:#64748b;margin:0;text-align:center;">
        GW Smart Analytics • AI Business Intelligence Platform • {_html.escape(_public_base_url())}
      </p>
    </div>
    """


def send_registration_notification(user_name: str, to_email: str, user_uuid: str = ""):
    base_url = _public_base_url()
    subject = "Welcome to GW Smart Analytics"
    body_text = (
        f"Hello {user_name},\n\n"
        "Welcome to GW Smart Analytics!\n"
        "Your account has been created successfully.\n"
        f"Account UUID: {user_uuid or 'Assigned'}\n\n"
        f"Sign in anytime at: {base_url}/login.html\n\n"
        "Warm Regards,\nTeam GW Smart Analytics\n"
    )
    body_html = _wrap_html(
        "Welcome to GW Smart Analytics",
        "ACCOUNT CREATED",
        "#dbeafe",
        "#1e40af",
        f"<p>Hello <b>{_html.escape(user_name)}</b>,</p>"
        "<p>Your GW Smart Analytics account is ready. Upload datasets, build AI dashboards, and export analytical reports.</p>"
        + (f"<p style='font-size:12px;color:#475569;'><b>Account ID:</b> <code>{_html.escape(user_uuid)}</code></p>" if user_uuid else ""),
        f"{base_url}/login.html",
        "Sign In to Your Account",
    )
    send_async_email(to_email, subject, body_text, body_html)


def send_login_notification(user_name: str, to_email: str):
    """Sends automated login alert email."""
    base_url = _public_base_url()
    subject = "Login Alert - Gw Smart Analytics"
    body_text = f"""Hello {user_name},

You have successfully logged in to Gw Smart Analytics. Welcome to Gw Smart Analytics.

Your session is now active. You can explore dashboards, analytics, and sales intelligence tools.

Date & Time: {datetime.now().strftime('%d %b %Y, %I:%M %p')}
Platform: GW Smart Analytics ({base_url})

If this wasn't you, please reset your password immediately.

Warm Regards,
Team GW Smart Analytics
"""
    body_html = _wrap_html(
        "New Account Sign-In",
        "LOGIN ALERT",
        "#dcfce7",
        "#166534",
        "<div style='padding:14px;background:#f0fdf4;border-left:4px solid #16a34a;border-radius:6px;margin-bottom:16px;'>"
        "<p style='margin:0;color:#166534;font-weight:700;'>You have successfully logged in to Gw Smart Analytics. Welcome to Gw Smart Analytics.</p>"
        "</div>"
        f"<p>Hello <b>{_html.escape(user_name)}</b>, your session is active across your devices.</p>"
        f"<p style='font-size:13px;color:#64748b;'><b>Time:</b> {datetime.now().strftime('%d %b %Y, %I:%M %p')}</p>",
        f"{base_url}/my-dashboards.html",
        "Open My Dashboards",
    )
    send_async_email(to_email, subject, body_text, body_html)


def send_payment_notification(user_name: str, to_email: str, receipt: Dict[str, Any]):
    """Sends automatic payment & receipt email."""
    base_url = _public_base_url()
    subject = f"Payment Receipt {receipt.get('receipt_no', '')} - GW Smart Analytics"
    amount_str = str(receipt.get("amount", "₹99.00"))
    plan_str = str(receipt.get("plan", "Dashboard Access (30 Days)"))
    valid_until = str(receipt.get("valid_until", "30 Days from purchase"))
    txn_id = str(receipt.get("transaction_id", receipt.get("payment_id", "N/A")))
    dash_name = str(receipt.get("dashboard_name") or "Analytics Dashboard")
    dash_id = str(receipt.get("dashboard_id") or "")
    order_id = str(receipt.get("order_id") or "")

    body_text = f"""Dear {user_name},

You have successfully bought Gw Smart Analytics dashboard access. Enjoy your journey.

--- PAYMENT & RECEIPT DETAILS ---
Receipt Number: {receipt.get('receipt_no', 'GW-REC')}
Order ID: {order_id or 'N/A'}
Transaction ID: {txn_id}
Dashboard: {dash_name} ({dash_id or 'Account Plan'})
Plan: {plan_str}
Amount Paid: {amount_str}
Interactive Access Valid Until: {valid_until}
Report Downloads: Permanent access for purchased dashboard files
Payment Method: {receipt.get('method', 'Cashfree')}

Open My Dashboards: {base_url}/my-dashboards.html
View Payment History: {base_url}/payment-history.html

Best Regards,
GW Smart Analytics Team
"""
    body_html = _wrap_html(
        "Payment Confirmed & Receipt Issued",
        "PAID & VERIFIED",
        "#dcfce7",
        "#166534",
        f"<p>Dear <b>{_html.escape(user_name)}</b>, thank you for your purchase! Your dashboard is unlocked for 30 days of interactive access, and your saved reports remain downloadable permanently.</p>"
        "<table style='width:100%;border-collapse:collapse;background:#f8fafc;border-radius:8px;overflow:hidden;margin:14px 0;'>"
        f"<tr><td style='padding:9px 12px;color:#64748b;font-size:13px;'>Receipt No</td><td style='padding:9px 12px;font-weight:700;'>{_html.escape(str(receipt.get('receipt_no', 'N/A')))}</td></tr>"
        f"<tr><td style='padding:9px 12px;color:#64748b;font-size:13px;'>Dashboard</td><td style='padding:9px 12px;font-weight:700;'>{_html.escape(dash_name)}</td></tr>"
        + (f"<tr><td style='padding:9px 12px;color:#64748b;font-size:13px;'>Dashboard ID</td><td style='padding:9px 12px;font-family:monospace;font-size:12px;'>{_html.escape(dash_id)}</td></tr>" if dash_id else "")
        + f"<tr><td style='padding:9px 12px;color:#64748b;font-size:13px;'>Transaction ID</td><td style='padding:9px 12px;font-family:monospace;font-size:12px;'>{_html.escape(txn_id)}</td></tr>"
        f"<tr><td style='padding:9px 12px;color:#64748b;font-size:13px;'>Amount Paid</td><td style='padding:9px 12px;font-weight:700;color:#15803d;'>{_html.escape(amount_str)}</td></tr>"
        f"<tr><td style='padding:9px 12px;color:#64748b;font-size:13px;'>Interactive Access Until</td><td style='padding:9px 12px;font-weight:700;'>{_html.escape(valid_until)}</td></tr>"
        "</table>",
        f"{base_url}/my-dashboards.html",
        "Open My Dashboards",
    )
    send_async_email(to_email, subject, body_text, body_html)


def send_payment_failure_notification(user_name: str, to_email: str, dashboard_name: str, dashboard_id: str, order_id: str, reason: str = "Payment was not completed."):
    base_url = _public_base_url()
    subject = f"Payment Failed for {dashboard_name} - GW Smart Analytics"
    body_text = (
        f"Hello {user_name},\n\n"
        f"Your payment attempt for '{dashboard_name}' (Dashboard ID: {dashboard_id}, Order ID: {order_id}) did not complete.\n"
        f"Reason: {reason}\n\n"
        "No access was charged/granted. You can retry payment anytime at:\n"
        f"{base_url}/payment.html?dashboard_id={dashboard_id}\n"
    )
    body_html = _wrap_html(
        "Payment Not Completed",
        "PAYMENT FAILED",
        "#fee2e2",
        "#b91c1c",
        f"<p>Hello <b>{_html.escape(user_name)}</b>,</p>"
        f"<p>Your payment attempt for <b>{_html.escape(dashboard_name)}</b> (Order <code>{_html.escape(order_id)}</code>) failed or was cancelled.</p>"
        f"<p style='color:#64748b;font-size:13px;'>Details: {_html.escape(reason)}</p>",
        f"{base_url}/payment.html?dashboard_id={dashboard_id}",
        "Retry Payment",
    )
    send_async_email(to_email, subject, body_text, body_html)


def send_renewal_confirmation(user_name: str, to_email: str, receipt: Dict[str, Any]):
    base_url = _public_base_url()
    subject = f"Dashboard Access Renewed - {receipt.get('dashboard_name', 'GW Smart Analytics')}"
    body_text = (
        f"Hello {user_name},\n\n"
        f"Interactive access for '{receipt.get('dashboard_name', 'Dashboard')}' has been renewed for 30 days.\n"
        f"New Expiry Date: {receipt.get('valid_until')}\n"
        f"Receipt No: {receipt.get('receipt_no')}\n"
        f"Amount Paid: {receipt.get('amount')}\n\n"
        f"Open My Dashboards: {base_url}/my-dashboards.html\n"
    )
    body_html = _wrap_html(
        "30-Day Dashboard Access Renewed",
        "RENEWAL CONFIRMED",
        "#dbeafe",
        "#1e40af",
        f"<p>Hello <b>{_html.escape(user_name)}</b>,</p>"
        f"<p>Interactive access for <b>{_html.escape(str(receipt.get('dashboard_name', 'Dashboard')))}</b> has been extended by 30 days until <b>{_html.escape(str(receipt.get('valid_until', '')))}</b>.</p>"
        f"<p>Receipt: <b>{_html.escape(str(receipt.get('receipt_no', '')))}</b> • Amount: <b>{_html.escape(str(receipt.get('amount', '')))}</b></p>",
        f"{base_url}/my-dashboards.html",
        "Open Dashboard",
    )
    send_async_email(to_email, subject, body_text, body_html)


def send_access_expiry_reminder(user_name: str, to_email: str, dashboard_name: str, dashboard_id: str, days_left: int, expires_at: str):
    base_url = _public_base_url()
    subject = f"Interactive Access Expiring Soon: {dashboard_name} - GW Smart Analytics"
    body_text = (
        f"Hello {user_name},\n\n"
        f"Your 30-day interactive dashboard access for '{dashboard_name}' ({dashboard_id}) expires in {days_left} day(s) on {expires_at}.\n"
        "Your purchased report files will remain permanently downloadable, and you can renew interactive access anytime.\n"
        f"Renew here: {base_url}/payment.html?dashboard_id={dashboard_id}&renew=1\n"
    )
    body_html = _wrap_html(
        "Interactive Dashboard Access Reminder",
        "EXPIRY REMINDER",
        "#fef3c7",
        "#92400e",
        f"<p>Hello <b>{_html.escape(user_name)}</b>,</p>"
        f"<p>Your interactive access for <b>{_html.escape(dashboard_name)}</b> expires in <b>{days_left} day(s)</b> ({_html.escape(expires_at)}).</p>"
        "<p>Your purchased report downloads remain permanently yours. Renew anytime for another 30 days of interactive exploration.</p>",
        f"{base_url}/payment.html?dashboard_id={dashboard_id}&renew=1",
        "Renew Access",
    )
    send_async_email(to_email, subject, body_text, body_html)


def send_refund_confirmation(user_name: str, to_email: str, order_id: str, refund_id: str, amount_str: str, status: str):
    base_url = _public_base_url()
    subject = f"Refund Update ({status}) - Order {order_id}"
    body_text = (
        f"Hello {user_name},\n\n"
        f"A refund for Cashfree Order {order_id} has been recorded with status: {status}.\n"
        f"Refund ID: {refund_id}\n"
        f"Refund Amount: {amount_str}\n\n"
        f"View Payment History: {base_url}/payment-history.html\n"
    )
    body_html = _wrap_html(
        "Refund Status Update",
        f"REFUND {status}",
        "#ede9fe",
        "#5b21b6",
        f"<p>Hello <b>{_html.escape(user_name)}</b>,</p>"
        f"<p>Refund <code>{_html.escape(refund_id)}</code> for Order <code>{_html.escape(order_id)}</code> is currently <b>{_html.escape(status)}</b>.</p>"
        f"<p>Amount: <b>{_html.escape(amount_str)}</b></p>",
        f"{base_url}/payment-history.html",
        "View Payment History",
    )
    send_async_email(to_email, subject, body_text, body_html)


def send_password_reset_email(user_name: str, to_email: str, reset_token: str):
    base_url = _public_base_url()
    reset_url = f"{base_url}/reset-password.html?token={reset_token}"
    subject = "Reset Your Password - GW Smart Analytics"
    body_text = (
        f"Hello {user_name},\n\n"
        "We received a request to reset your GW Smart Analytics password.\n"
        f"Reset link (valid for 30 minutes): {reset_url}\n"
        f"Or enter reset code: {reset_token}\n\n"
        "If you did not request this, you can safely ignore this email.\n"
    )
    body_html = _wrap_html(
        "Password Reset Request",
        "SECURITY",
        "#e0f2fe",
        "#0369a1",
        f"<p>Hello <b>{_html.escape(user_name)}</b>,</p>"
        "<p>Click the button below to set a new password. This link expires in 30 minutes.</p>"
        f"<p style='font-size:12px;color:#475569;'>Reset token: <code>{_html.escape(reset_token)}</code></p>",
        reset_url,
        "Reset Password",
    )
    send_async_email(to_email, subject, body_text, body_html)
