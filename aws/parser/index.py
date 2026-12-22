"""Fetch one fare route and enqueue subscribers whose TWD target is met."""

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError


QUEUE_URL = os.environ["QUEUE_URL"]
SUBSCRIPTIONS_TABLE = os.environ.get("SUBSCRIPTIONS_TABLE", "subscriptions")
SECRET_ID = os.environ.get("TRAVELPAYOUTS_SECRET_ID", "flight/travelpayouts")
USER_AGENT = "Mozilla/5.0 (compatible; flight-notifier/1.0)"
TAIPEI_TZ = timezone(timedelta(hours=8))
# Alerts continue this long after an unpaid renewal. Keep equal to ecpay/shared.py.
RENEWAL_GRACE_DAYS = int(os.environ.get("RENEWAL_GRACE_DAYS", "7"))

_dynamodb = boto3.resource("dynamodb")
_subscriptions = _dynamodb.Table(SUBSCRIPTIONS_TABLE)
_sqs = boto3.client("sqs")
_secrets = boto3.client("secretsmanager")


def next_month() -> str:
    # Lambda runs in UTC; "next month" is promised from the user's point of view.
    today = datetime.now(TAIPEI_TZ).date()
    year = today.year + (today.month == 12)
    month = 1 if today.month == 12 else today.month + 1
    return f"{year:04d}-{month:02d}"


def fetch_cheapest(origin: str, destination: str, month: str, token: str, currency: str):
    query = urllib.parse.urlencode(
        {
            "origin": origin,
            "destination": destination,
            "depart_date": month,
            "currency": currency,
            "token": token,
        }
    )
    request = urllib.request.Request(
        f"https://api.travelpayouts.com/v1/prices/cheap?{query}",
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            payload = json.loads(response.read())
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
        print(f"Travelpayouts {currency.upper()} request skipped: {type(error).__name__}")
        return None

    offers = (payload.get("data") or {}).get(destination) if payload.get("success") else None
    if not offers:
        return None

    best = min(offers.values(), key=lambda offer: offer["price"])
    return {
        "price": int(best["price"]),
        "currency": currency.upper(),
        "airline": best.get("airline"),
        "depart_date": best.get("departure_at"),
        "return_date": best.get("return_at"),
    }


def subscription_items(route: str):
    items = []
    scan_kwargs = {"FilterExpression": Attr("route").eq(route)}
    while True:
        page = _subscriptions.scan(**scan_kwargs)
        items.extend(page.get("Items", []))
        if "LastEvaluatedKey" not in page:
            return items
        scan_kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def period_end(subscriber: dict):
    try:
        end = datetime.fromisoformat(str(subscriber.get("current_period_end") or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return end if end.tzinfo else end.replace(tzinfo=timezone.utc)


def is_eligible(subscriber: dict) -> bool:
    status = subscriber.get("subscription_status")
    end = period_end(subscriber)
    now = datetime.now(timezone.utc)
    if status == "active":
        # Records without a period predate paid subscriptions. A lapsed one
        # stays "active" because ECPay may still collect and renew it.
        return end is None or now <= end + timedelta(days=RENEWAL_GRACE_DAYS)
    if status == "cancelled":
        if end and end >= now:
            return True
        try:
            _subscriptions.update_item(
                Key={"email": subscriber["email"], "route": subscriber["route"]},
                UpdateExpression="SET subscription_status=:expired, updated_at=:now",
                # The scan may be stale: never expire a route that was paid for
                # again in the meantime.
                ConditionExpression="subscription_status = :cancelled",
                ExpressionAttributeValues={
                    ":expired": "expired",
                    ":cancelled": "cancelled",
                    ":now": datetime.now(timezone.utc).isoformat(),
                },
            )
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
    return False


def handler(event, _context):
    origin = str(event["origin"]).upper()
    destination = str(event["destination"]).upper()
    route = str(event.get("route") or f"{origin}-{destination}").upper()
    token = json.loads(_secrets.get_secret_value(SecretId=SECRET_ID)["SecretString"])["token"]
    month = next_month()
    twd = fetch_cheapest(origin, destination, month, token, "twd")
    if not twd:
        print(f"no TWD fare for {route}; skipping")
        return {"ok": True, "route": route, "matched": 0}

    usd = fetch_cheapest(origin, destination, month, token, "usd")
    matched = 0
    for subscriber in subscription_items(route):
        if not is_eligible(subscriber):
            continue
        target_price = Decimal(str(subscriber["target_price"]))
        if target_price < Decimal(str(twd["price"])):
            continue
        message = {
            "email": subscriber["email"],
            "route": route,
            "plan_name": subscriber.get("plan_name"),
            "target_price": int(target_price),
            "cheapest": twd,
        }
        if usd:
            message["cheapest_usd"] = usd
        _sqs.send_message(QueueUrl=QUEUE_URL, MessageBody=json.dumps(message))
        matched += 1

    print(f"{route}: {twd['price']} TWD, matched={matched}")
    return {"ok": True, "route": route, "matched": matched}
