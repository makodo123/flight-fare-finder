"""Create or update a paid recurring route subscription through ECPay."""

import html
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import boto3
from botocore.exceptions import ClientError

from ecpay.shared import (
    CHECKOUT_URL,
    assert_signable,
    check_mac_value,
    is_condition_failure,
    is_lapsed,
    json_body,
    json_response,
    load_secret,
    parse_time,
    public_subscription,
    secret_merchant_id,
    stop_agreement,
)
from session.shared import AuthError, verified_email


TABLE_NAME = os.environ.get("TABLE_NAME", "subscriptions")
ECPAY_SECRET_ID = os.environ.get("ECPAY_SECRET_ID", "flight/ecpay")
API_BASE_URL = os.environ.get("PUBLIC_API_BASE_URL", "").rstrip("/")
SITE_URL = os.environ.get("PUBLIC_SITE_URL", "").rstrip("/")
PLANS = {
    "TPE-TYO": {"plan_name": "tokyo", "origin": "TPE", "destination": "TYO"},
    "TPE-SEL": {"plan_name": "seoul", "origin": "TPE", "destination": "SEL"},
    "TPE-LON": {"plan_name": "london", "origin": "TPE", "destination": "LON"},
}
_table = boto3.resource("dynamodb").Table(TABLE_NAME)
_secrets = boto3.client("secretsmanager")
TAIPEI_TZ = timezone(timedelta(hours=8))
MAX_TARGET_PRICE = 1_000_000
# "&" and "=" are legal in email addresses but unsafe in a signed ECPay message.
SAFE_EMAIL = re.compile(r"[^\s&=<>\"]+@[^\s&=<>\"@]+")


def next_trade_no():
    return f"FP{datetime.now(timezone.utc):%y%m%d%H%M%S}{secrets.token_hex(3)}"[:20]


def current_status(item):
    status = item.get("subscription_status")
    if status in {"active", "pending_payment", "cancelled", "expired"}:
        return status
    return "expired"


def is_cancelled_in_grace(item):
    if current_status(item) != "cancelled":
        return False
    end = parse_time(item.get("current_period_end"))
    return end is not None and end >= datetime.now(timezone.utc)


def close_lapsed(item, now):
    """Record that a lapsed agreement was stopped; False if it changed meanwhile."""
    trade_no = item.get("merchant_trade_no")
    values = {":expired": "expired", ":active": "active", ":end": item["current_period_end"], ":now": now}
    update = "SET subscription_status=:expired, updated_at=:now"
    if trade_no:
        update += " ADD closed_trade_nos :closed"
        values[":closed"] = {trade_no}
    try:
        _table.update_item(
            Key={"email": item["email"], "route": item["route"]},
            UpdateExpression=update,
            # A successful late renewal moves current_period_end.
            ConditionExpression="subscription_status = :active AND current_period_end = :end",
            ExpressionAttributeValues=values,
        )
    except ClientError as error:
        if is_condition_failure(error):
            return False
        raise
    return True


def parse_target_price(value):
    """Accept whole TWD amounts only; raise ValueError for anything else."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("target_price must be a number")
    if isinstance(value, float) and not value.is_integer():
        raise ValueError("target_price must be a whole number")
    price = int(value)
    if not 1 <= price <= MAX_TARGET_PRICE:
        raise ValueError("target_price is out of range")
    return price


def subscription_amount(secret):
    """The monthly fee. Never fall back to the fare target: that is not a price."""
    try:
        amount = int(str(secret.get("amount", "")).strip())
    except ValueError:
        return None
    return str(amount) if amount > 0 else None


def update_target(email, route, target_price, now):
    """Change only the target of an active agreement; False if it is no longer active."""
    try:
        _table.update_item(
            Key={"email": email, "route": route},
            UpdateExpression="SET target_price=:target_price, updated_at=:now",
            ConditionExpression="subscription_status = :active",
            ExpressionAttributeValues={
                ":target_price": Decimal(target_price),
                ":now": now,
                ":active": "active",
            },
        )
    except ClientError as error:
        if is_condition_failure(error):
            return False
        raise
    return True


def checkout_form(email, route, amount, secret, now):
    merchant_trade_no = next_trade_no()
    params = {
        "MerchantID": secret_merchant_id(secret),
        "MerchantTradeNo": merchant_trade_no,
        "MerchantTradeDate": now.astimezone(TAIPEI_TZ).strftime("%Y/%m/%d %H:%M:%S"),
        "PaymentType": "aio",
        "TotalAmount": amount,
        "TradeDesc": "Flight Price Notifier subscription",
        "ItemName": f"Flight Price Notifier {route} monthly subscription",
        "ReturnURL": f"{API_BASE_URL}/ecpay-return",
        "ChoosePayment": "Credit",
        "EncryptType": "1",
        "OrderResultURL": f"{API_BASE_URL}/ecpay-result",
        # ECPay custom fields hold 50 characters. For longer addresses the
        # callback falls back to looking the trade number up.
        "CustomField1": email if len(email) <= 50 else "",
        "CustomField2": route,
        "CustomField3": "",
        "CustomField4": "",
        "PeriodAmount": amount,
        "PeriodType": "M",
        "Frequency": "1",
        "ExecTimes": "999",
        "PeriodReturnURL": f"{API_BASE_URL}/ecpay-period",
    }
    assert_signable(params)
    params["CheckMacValue"] = check_mac_value(params, secret)
    hidden = "".join(
        f'<input type="hidden" name="{html.escape(str(key), quote=True)}" value="{html.escape(str(value), quote=True)}">'
        for key, value in params.items()
    )
    document = (
        "<!doctype html><html lang=\"zh-Hant\"><head><meta charset=\"utf-8\">"
        "<title>前往付款頁 / Redirecting to payment</title></head><body>"
        f'<form method="post" action="{html.escape(CHECKOUT_URL, quote=True)}">{hidden}</form>'
        "<p>正在前往綠界付款頁… / Redirecting to secure payment…</p><script>document.forms[0].submit();</script>"
        "</body></html>"
    )
    return merchant_trade_no, document


def conflict():
    return json_response(409, {"error": "subscription changed; reload and try again", "code": "conflict"})


def handler(event, _context):
    try:
        email = verified_email(event)
    except AuthError as error:
        return json_response(error.status, error.payload)
    if not SAFE_EMAIL.fullmatch(email):
        return json_response(400, {"error": "this email address cannot be used for payment", "code": "unsupported_email"})
    try:
        payload = json_body(event)
        route = str(payload.get("route", "")).strip().upper()
        target_price = parse_target_price(payload.get("target_price"))
        if route not in PLANS:
            raise ValueError("unsupported route")
    except ValueError:
        return json_response(
            400,
            {
                "error": f"a supported route and a whole target_price from 1 to {MAX_TARGET_PRICE} are required",
                "code": "invalid_request",
            },
        )

    existing = _table.get_item(Key={"email": email, "route": route}).get("Item") or {}
    plan = PLANS[route]
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()

    # A cancelled agreement must always start a fresh ECPay checkout, even
    # while its already-paid period remains usable.  Only an active agreement
    # can update its target price without collecting a new payment, and only
    # until the grace period for an unpaid renewal is over.
    lapsed = is_lapsed(existing, now)
    if current_status(existing) == "active" and not lapsed:
        if not update_target(email, route, target_price, now_iso):
            return conflict()
        return json_response(
            200, public_subscription({**existing, "target_price": target_price, "updated_at": now_iso})
        )

    secret = load_secret(_secrets, ECPAY_SECRET_ID)
    amount = subscription_amount(secret)
    if not amount:
        print(f"{ECPAY_SECRET_ID} has no positive integer 'amount'; refusing to start a checkout")
        return json_response(500, {"error": "subscription price is not configured", "code": "price_not_configured"})
    if lapsed:
        # ECPay may still retry the old card. Never open a second agreement
        # while the first one can charge.
        trade_no = existing.get("merchant_trade_no")
        if trade_no and not stop_agreement(trade_no, secret):
            return json_response(502, {"error": "ECPay could not stop the previous agreement", "code": "cancel_failed"})
        if not close_lapsed(existing, now_iso):
            return conflict()
    merchant_trade_no, document = checkout_form(email, route, amount, secret, now)
    # Opening a checkout is not a payment. Someone re-subscribing during a paid
    # grace period keeps it even if they abandon the payment page.
    status = "cancelled" if is_cancelled_in_grace(existing) else "pending_payment"
    try:
        _table.update_item(
            Key={"email": email, "route": route},
            UpdateExpression=(
                "SET plan_name=:plan_name, origin=:origin, destination=:destination, "
                "target_price=:target_price, currency=:currency, subscription_status=:status, "
                "merchant_trade_no=:trade_no, updated_at=:now, created_at=if_not_exists(created_at,:now)"
            ),
            # A payment callback may have activated the route since the read.
            ConditionExpression="attribute_not_exists(subscription_status) OR subscription_status <> :active",
            ExpressionAttributeValues={
                ":plan_name": plan["plan_name"],
                ":origin": plan["origin"],
                ":destination": plan["destination"],
                ":target_price": Decimal(target_price),
                ":currency": "TWD",
                ":status": status,
                ":trade_no": merchant_trade_no,
                ":now": now_iso,
                ":active": "active",
            },
        )
    except ClientError as error:
        if is_condition_failure(error):
            return conflict()
        raise
    return {
        "statusCode": 200,
        "headers": {"content-type": "text/html; charset=utf-8", "cache-control": "no-store"},
        "body": document,
    }
