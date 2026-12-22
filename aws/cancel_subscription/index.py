"""Cancel an ECPay recurring subscription while preserving its paid period."""

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import boto3

from ecpay.shared import (
    check_mac_value,
    json_body,
    json_response,
    load_secret,
    period_end,
    public_subscription,
)
from session.shared import AuthError, verified_email


TABLE_NAME = os.environ.get("TABLE_NAME", "subscriptions")
ECPAY_SECRET_ID = os.environ.get("ECPAY_SECRET_ID", "flight/ecpay")
STATUS_QUEUE_URL = os.environ.get("STATUS_QUEUE_URL", "")
ECPAY_ACTION_URL = os.environ.get(
    "ECPAY_ACTION_URL", "https://payment-stage.ecpay.com.tw/Cashier/CreditCardPeriodAction"
)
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

    secret = load_secret(_secrets, ECPAY_SECRET_ID)
    if item.get("merchant_trade_no"):
        request_time = str(int(datetime.now(timezone.utc).timestamp()))
        params = {
            "MerchantID": str(secret.get("merchant_id") or secret.get("MerchantID")),
            "MerchantTradeNo": item["merchant_trade_no"],
            "Action": "Cancel",
            # ECPay rejects periodic-action calls outside its short validation
            # window. TimeStamp must also be included in CheckMacValue.
            "TimeStamp": request_time,
        }
        params["CheckMacValue"] = check_mac_value(params, secret)
        request = urllib.request.Request(
            ECPAY_ACTION_URL,
            data=urllib.parse.urlencode(params).encode("utf-8"),
            headers={"content-type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as result:
                raw_response = result.read().decode("utf-8", "replace")
            try:
                response_params = json.loads(raw_response)
            except json.JSONDecodeError:
                response_params = {
                    key: values[-1]
                    for key, values in urllib.parse.parse_qs(raw_response, keep_blank_values=True).items()
                }
            if not isinstance(response_params, dict):
                response_params = {}
            rtn_code = str(response_params.get("RtnCode", ""))
            if rtn_code != "1":
                rtn_message = str(response_params.get("RtnMsg", ""))[:160]
                print(f"ECPay cancellation declined: RtnCode={rtn_code}, RtnMsg={rtn_message}")
                return json_response(502, {"error": "ECPay could not cancel this subscription", "code": "cancel_failed"})
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as error:
            print(f"ECPay cancellation failed: {type(error).__name__}")
            return json_response(502, {"error": "ECPay could not cancel this subscription", "code": "cancel_failed"})

    now = datetime.now(timezone.utc)
    end = item.get("current_period_end") or period_end(now)
    _table.update_item(
        Key={"email": email, "route": route},
        UpdateExpression="SET subscription_status=:cancelled, current_period_end=:end, cancelled_at=:now, cancelled_trade_no=:trade_no, updated_at=:now",
        ExpressionAttributeValues={
            ":cancelled": "cancelled",
            ":end": end,
            ":trade_no": item.get("merchant_trade_no", ""),
            ":now": now.isoformat(),
        },
    )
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
