"""Cancel an ECPay recurring subscription while preserving its paid period."""

import json
import os
from datetime import datetime, timezone

import boto3
from botocore.exceptions import ClientError

from ecpay.shared import (
    is_condition_failure,
    json_body,
    json_response,
    load_secret,
    period_end,
    public_subscription,
    stop_agreement,
)
from session.shared import AuthError, verified_email


TABLE_NAME = os.environ.get("TABLE_NAME", "subscriptions")
ECPAY_SECRET_ID = os.environ.get("ECPAY_SECRET_ID", "flight/ecpay")
STATUS_QUEUE_URL = os.environ.get("STATUS_QUEUE_URL", "")
_table = boto3.resource("dynamodb").Table(TABLE_NAME)
_sqs = boto3.client("sqs")
_secrets = boto3.client("secretsmanager")


def handler(event, _context):
    try:
        email = verified_email(event)
    except AuthError as error:
        return json_response(error.status, error.payload)
    try:
        route = str(json_body(event).get("route", "")).strip().upper()
    except ValueError:
        return json_response(400, {"error": "invalid cancellation payload", "code": "invalid_request"})
    if not route:
        return json_response(400, {"error": "route is required", "code": "invalid_request"})
    item = _table.get_item(Key={"email": email, "route": route}).get("Item")
    if not item:
        return json_response(404, {"error": "subscription not found", "code": "not_found"})
    if item.get("subscription_status") == "cancelled":
        return json_response(200, public_subscription(item))
    if item.get("subscription_status") != "active":
        # Nothing has been paid for, so there is no agreement to stop and no
        # paid period to preserve.
        return json_response(409, {"error": "subscription is not active", "code": "not_active"})

    trade_no = item.get("merchant_trade_no")
    if trade_no and not stop_agreement(trade_no, load_secret(_secrets, ECPAY_SECRET_ID)):
        return json_response(502, {"error": "ECPay could not cancel this subscription", "code": "cancel_failed"})

    now = datetime.now(timezone.utc)
    end = item.get("current_period_end") or period_end(now)
    values = {":cancelled": "cancelled", ":end": end, ":now": now.isoformat()}
    update = "SET subscription_status=:cancelled, current_period_end=:end, cancelled_at=:now, updated_at=:now"
    condition = "attribute_not_exists(merchant_trade_no)"
    if trade_no:
        # Remembered so that late callbacks cannot revive it. The condition
        # catches a different agreement being paid while ECPay was answering.
        update += " ADD closed_trade_nos :closed"
        condition = "merchant_trade_no = :trade_no"
        values.update({":closed": {trade_no}, ":trade_no": trade_no})
    try:
        _table.update_item(
            Key={"email": email, "route": route},
            UpdateExpression=update,
            ConditionExpression=condition,
            ExpressionAttributeValues=values,
        )
    except ClientError as error:
        if not is_condition_failure(error):
            raise
        return json_response(409, {"error": "subscription changed; reload and try again", "code": "conflict"})
    if STATUS_QUEUE_URL:
        _sqs.send_message(
            QueueUrl=STATUS_QUEUE_URL,
            MessageBody=json.dumps(
                {
                    "event_type": "cancel",
                    # Distinguishes cancelling a later re-subscription from a
                    # retry of this event, so each one is confirmed by email.
                    "notification_id": item.get("merchant_trade_no", ""),
                    "email": email,
                    "route": route,
                    "current_period_end": end,
                }
            ),
        )
    return json_response(
        200,
        public_subscription(
            {
                **item,
                "subscription_status": "cancelled",
                "current_period_end": end,
                "updated_at": now.isoformat(),
            }
        ),
    )
