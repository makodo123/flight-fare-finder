"""Handle ECPay's first successful recurring-payment callback."""

import json
import os
from datetime import datetime, timezone

import boto3
from botocore.exceptions import ClientError

from ecpay.shared import (
    callback_response,
    find_subscription,
    form_params,
    is_condition_failure,
    load_secret,
    period_end,
    secret_merchant_id,
    valid_check_mac,
)


TABLE_NAME = os.environ.get("TABLE_NAME", "subscriptions")
ECPAY_SECRET_ID = os.environ.get("ECPAY_SECRET_ID", "flight/ecpay")
STATUS_QUEUE_URL = os.environ.get("STATUS_QUEUE_URL", "")
_table = boto3.resource("dynamodb").Table(TABLE_NAME)
_sqs = boto3.client("sqs")
_secrets = boto3.client("secretsmanager")


def handler(event, _context):
    params = form_params(event)
    secret = load_secret(_secrets, ECPAY_SECRET_ID)
    if (
        not valid_check_mac(params, secret)
        or str(params.get("MerchantID", "")) != secret_merchant_id(secret)
        or str(params.get("RtnCode", "")) != "1"
        or str(params.get("SimulatePaid", "")) == "1"
    ):
        print("ECPay return ignored: validation or payment status did not pass")
        return callback_response()

    item = find_subscription(_table, params)
    if not item:
        print("ECPay return ignored: subscription was not found")
        return callback_response()
    email = item["email"]
    route = item["route"]
    now = datetime.now(timezone.utc)
    trade_no = str(params.get("MerchantTradeNo") or item.get("merchant_trade_no", ""))
    is_active = item.get("subscription_status") == "active"
    if is_active and item.get("merchant_trade_no") == trade_no:
        # ECPay retries callbacks. Keep the original period, but queue the
        # welcome event again in case the first attempt failed after the write;
        # the consumer de-duplicates by notification_id.
        end = item.get("current_period_end") or period_end(now)
    else:
        if is_active:
            print(f"WARNING: {route} already active on {item.get('merchant_trade_no')}; second agreement {trade_no} paid. Review for a refund")
        end = period_end(now)
        try:
            _table.update_item(
                Key={"email": email, "route": route},
                UpdateExpression="SET subscription_status=:active, current_period_end=:end, merchant_trade_no=:trade_no, updated_at=:now",
                # A late retry must not revive an agreement the user cancelled.
                ConditionExpression="attribute_not_exists(cancelled_trade_no) OR cancelled_trade_no <> :trade_no",
                ExpressionAttributeValues={
                    ":active": "active",
                    ":end": end,
                    ":trade_no": trade_no,
                    ":now": now.isoformat(),
                },
            )
        except ClientError as error:
            if not is_condition_failure(error):
                raise
            print("ECPay return ignored: this agreement was already cancelled")
            return callback_response()
    if STATUS_QUEUE_URL:
        _sqs.send_message(
            QueueUrl=STATUS_QUEUE_URL,
            MessageBody=json.dumps(
                {
                    "event_type": "welcome",
                    # The ECPay trade number is unique for each fresh checkout.
                    # It lets the consumer distinguish a re-subscription from
                    # a retry of an earlier callback for the same route.
                    "notification_id": trade_no,
                    "email": email,
                    "route": route,
                    "target_price": int(item["target_price"]),
                    "current_period_end": end,
                }
            ),
        )
    return callback_response()
