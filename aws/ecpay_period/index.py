"""Handle ECPay recurring-period callbacks and renew valid subscriptions."""

import json
import os
from datetime import datetime, timezone

import boto3
from botocore.exceptions import ClientError

from ecpay.shared import (
    add_months,
    callback_response,
    find_subscription,
    form_params,
    grace_period_end,
    is_condition_failure,
    load_secret,
    parse_time,
    secret_merchant_id,
    stop_agreement,
    valid_check_mac,
)


TABLE_NAME = os.environ.get("TABLE_NAME", "subscriptions")
ECPAY_SECRET_ID = os.environ.get("ECPAY_SECRET_ID", "flight/ecpay")
STATUS_QUEUE_URL = os.environ.get("STATUS_QUEUE_URL", "")
_table = boto3.resource("dynamodb").Table(TABLE_NAME)
_sqs = boto3.client("sqs")
_secrets = boto3.client("secretsmanager")


def notify(event_type, item, notification_id, end):
    if STATUS_QUEUE_URL:
        _sqs.send_message(
            QueueUrl=STATUS_QUEUE_URL,
            MessageBody=json.dumps(
                {
                    "event_type": event_type,
                    "notification_id": notification_id,
                    "email": item["email"],
                    "route": item["route"],
                    "target_price": int(item["target_price"]),
                    "current_period_end": end,
                }
            ),
        )


def handler(event, _context):
    params = form_params(event)
    secret = load_secret(_secrets, ECPAY_SECRET_ID)
    if (
        not valid_check_mac(params, secret)
        or str(params.get("MerchantID", "")) != secret_merchant_id(secret)
        or str(params.get("SimulatePaid", "")) == "1"
        or not params.get("RtnCode")
    ):
        print("ECPay period ignored: validation did not pass")
        return callback_response()
    item = find_subscription(_table, params)
    if not item:
        print("ECPay period ignored: subscription was not found")
        return callback_response()

    now = datetime.now(timezone.utc)
    current_trade_no = item.get("merchant_trade_no", "")
    trade_no = str(params.get("MerchantTradeNo") or current_trade_no)
    is_active = item.get("subscription_status") == "active"
    if trade_no in (item.get("closed_trade_nos") or set()):
        print("ECPay period ignored: this agreement was already stopped")
        return callback_response()

    if str(params["RtnCode"]) != "1":
        # Nothing is written: the unpaid period runs into the grace period by
        # itself, and a later successful charge renews it.
        print(f"ECPay renewal failed: RtnCode={params['RtnCode']}")
        grace_end = grace_period_end(item)
        if is_active and trade_no == current_trade_no and grace_end:
            notify("renewal_failed", item, f"{trade_no}-{item['current_period_end']}", grace_end.isoformat())
        return callback_response()

    exec_times = int(params.get("ExecTimes", "0") or 0)
    successful_times = int(params.get("TotalSuccessTimes", "0") or 0)
    ended = exec_times > 0 and successful_times >= exec_times
    # TotalSuccessTimes is stable for retries of the same renewal and advances
    # for each successfully paid period.
    payment_id = f"{trade_no}-{successful_times}"
    if successful_times and item.get("last_payment_id") == payment_id:
        # A retry: keep the period, but queue the email again in case that is
        # what failed. The consumer de-duplicates by notification_id.
        notify("welcome", item, payment_id, item.get("current_period_end"))
        return callback_response()

    close_other = ""
    current_end = parse_time(item.get("current_period_end")) or now
    if ended:
        end = item.get("current_period_end")
    elif successful_times > 1:
        # Every renewal buys one more month, on top of any time still left.
        end = add_months(max(now, current_end)).isoformat()
    else:
        # The first charge is credited by ecpay_return.
        end = max(add_months(now), current_end).isoformat()
    values = {
        ":status": "expired" if ended else "active",
        ":now": now.isoformat(),
        ":trade_no": trade_no,
        ":payment_id": payment_id,
    }
    if is_active and current_trade_no and trade_no != current_trade_no:
        # A duplicate agreement is still charging. Credit the month it paid for
        # and stop it; the current agreement stays in place.
        end = add_months(max(now, current_end)).isoformat()
        values[":status"] = "active"
        if stop_agreement(trade_no, secret):
            close_other = " ADD closed_trade_nos :closed"
            values[":closed"] = {trade_no}
        else:
            print(f"MANUAL ACTION: duplicate agreement {trade_no} for {item['route']} could not be stopped")
        values[":current"] = current_trade_no
    else:
        # Renewing also makes this the agreement that "cancel" will stop.
        values[":current"] = trade_no
    values[":end"] = end
    try:
        _table.update_item(
            Key={"email": item["email"], "route": item["route"]},
            UpdateExpression=(
                "SET subscription_status=:status, current_period_end=:end, merchant_trade_no=:current, "
                "last_payment_id=:payment_id, updated_at=:now" + close_other
            ),
            # A late retry must not revive an agreement the user cancelled.
            ConditionExpression="attribute_not_exists(closed_trade_nos) OR NOT contains(closed_trade_nos, :trade_no)",
            ExpressionAttributeValues=values,
        )
    except ClientError as error:
        if not is_condition_failure(error):
            raise
        print("ECPay period ignored: this agreement was already stopped")
        return callback_response()
    if values[":status"] == "active":
        notify("welcome", item, payment_id, end)
    return callback_response()
