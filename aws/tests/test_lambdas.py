"""Regression tests for the Lambda handlers against an in-memory AWS (moto).

    pip install -r aws/tests/requirements.txt
    python -m unittest discover -s aws/tests
"""

import html
import importlib.util
import io
import json
import os
import re
import sys
import unittest
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.update(
    AWS_DEFAULT_REGION="us-east-1",
    AWS_ACCESS_KEY_ID="testing",
    AWS_SECRET_ACCESS_KEY="testing",
    PUBLIC_API_BASE_URL="https://api.test",
    PUBLIC_SITE_URL="https://site.test",
    SUPABASE_URL="https://auth.test",
    SUPABASE_PUBLISHABLE_KEY="sb_publishable_test",
)

import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402

SECRET = {"merchant_id": "3002607", "hash_key": "testkeytestkey12", "hash_iv": "testiv0testiv012"}
ROUTE = "TPE-TYO"
FUTURE = (datetime.now(timezone.utc) + timedelta(days=20)).isoformat()
PAST = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()


def load(path):
    spec = importlib.util.spec_from_file_location(path.replace("/", "_"), ROOT / path / "index.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeResponse(io.BytesIO):
    status = 200


class LambdaTest(unittest.TestCase):
    def setUp(self):
        aws = mock_aws()
        aws.start()
        self.addCleanup(aws.stop)
        ddb = boto3.resource("dynamodb")

        def table(name, keys):
            return ddb.create_table(
                TableName=name,
                BillingMode="PAY_PER_REQUEST",
                KeySchema=[{"AttributeName": k, "KeyType": t} for k, t in zip(keys, ("HASH", "RANGE"))],
                AttributeDefinitions=[{"AttributeName": k, "AttributeType": "S"} for k in keys],
            )

        self.table = table("subscriptions", ("email", "route"))
        self.history = table("notification_history", ("pk", "sent_at"))
        self.sqs = boto3.client("sqs")
        self.queue = self.sqs.create_queue(QueueName="q")["QueueUrl"]
        os.environ["STATUS_QUEUE_URL"] = os.environ["QUEUE_URL"] = self.queue
        self.secrets = boto3.client("secretsmanager")
        self.secrets.create_secret(Name="flight/ecpay", SecretString=json.dumps({**SECRET, "amount": "100"}))
        self.secrets.create_secret(Name="flight/resend", SecretString='{"from":"a@x.tw","api_key":"k"}')
        self.secrets.create_secret(Name="flight/travelpayouts", SecretString='{"token":"t"}')

        self.users = {"tok-me": "me@x.tw"}
        self.auth_error = None
        self.ecpay_reply = b"RtnCode=1"
        self.outbound = []
        patcher = mock.patch("urllib.request.urlopen", self.urlopen)
        patcher.start()
        self.addCleanup(patcher.stop)

    def urlopen(self, request, timeout=None):
        self.outbound.append(request)
        if request.full_url.startswith("https://auth.test"):
            if self.auth_error:
                raise self.auth_error
            token = request.get_header("Authorization").removeprefix("Bearer ")
            if token not in self.users:
                raise urllib.error.HTTPError(request.full_url, 403, "bad jwt", {}, io.BytesIO())
            return FakeResponse(json.dumps({"email": self.users[token]}).encode())
        if "ecpay.com.tw" in request.full_url:
            return FakeResponse(self.ecpay_reply)
        raise AssertionError(f"unexpected request {request.full_url}")

    # helpers -----------------------------------------------------------------
    def put(self, email="me@x.tw", **fields):
        item = {"email": email, "route": ROUTE, "target_price": Decimal(9000), "merchant_trade_no": "T1",
                "current_period_end": FUTURE, "subscription_status": "active", **fields}
        self.table.put_item(Item=item)

    def item(self, email="me@x.tw"):
        return self.table.get_item(Key={"email": email, "route": ROUTE}).get("Item")

    def messages(self):
        reply = self.sqs.receive_message(QueueUrl=self.queue, MaxNumberOfMessages=10)
        return [json.loads(m["Body"]) for m in reply.get("Messages", [])]

    def call(self, path, body=None, token="tok-me", raw=None, **event):
        headers = {"authorization": f"Bearer {token}"} if token else {}
        reply = load(path).handler({"headers": headers, "body": raw if raw is not None else json.dumps(body or {}), **event}, None)
        return reply["statusCode"], reply["body"]

    def save(self, price=9000, **kw):
        return self.call("subscriptions/save", {"route": ROUTE, "target_price": price}, **kw)

    def callback(self, path, **params):
        from ecpay.shared import check_mac_value
        params = {"MerchantID": SECRET["merchant_id"], "RtnCode": "1", "CustomField1": "me@x.tw",
                  "CustomField2": ROUTE, "MerchantTradeNo": "T1", **params}
        params["CheckMacValue"] = check_mac_value(params, SECRET)
        reply = load(path).handler({"body": urllib.parse.urlencode(params)}, None)
        self.assertEqual(reply["body"], "1|OK")

    # authentication ----------------------------------------------------------
    def test_requests_without_a_valid_session_are_rejected(self):
        self.put()
        for path in ("subscriptions/list", "subscriptions/save", "cancel_subscription"):
            for token in (None, "forged"):
                with self.subTest(path=path, token=token):
                    status, _ = self.call(path, {"email": "me@x.tw", "route": ROUTE, "target_price": 1}, token=token,
                                          queryStringParameters={"email": "me@x.tw"})
                    self.assertEqual(status, 401)
        self.assertEqual(self.item()["target_price"], 9000)
        self.assertEqual(self.item()["subscription_status"], "active")

    def test_claimed_email_is_ignored(self):
        self.put("victim@x.tw")
        _, body = self.call("subscriptions/list", queryStringParameters={"email": "victim@x.tw"})
        self.assertEqual(json.loads(body)["items"], [])
        status, _ = self.call("cancel_subscription", {"email": "victim@x.tw", "route": ROUTE})
        self.assertEqual(status, 404)
        self.call("subscriptions/save", {"email": "victim@x.tw", "route": ROUTE, "target_price": 5})
        self.assertEqual(self.item("victim@x.tw")["target_price"], 9000)

    def test_auth_fails_closed(self):
        with mock.patch.dict(os.environ, SUPABASE_URL=""):
            self.assertEqual(self.call("subscriptions/list")[0], 500)
        for error in (urllib.error.URLError("down"), TimeoutError()):
            self.auth_error = error
            self.assertEqual(self.call("subscriptions/list")[0], 503)

    # listing and saving ------------------------------------------------------
    def test_list_returns_only_public_fields(self):
        self.put()
        _, body = self.call("subscriptions/list")
        self.assertEqual(json.loads(body)["items"], [{"email": "me@x.tw", "route": ROUTE, "target_price": 9000,
                         "currency": "TWD", "subscription_status": "active", "current_period_end": FUTURE}])

    def test_invalid_input_is_a_400(self):
        for raw in ("[]", "null", '"x"', "{", "{}"):
            with self.subTest(raw=raw):
                self.assertEqual(self.call("subscriptions/save", raw=raw)[0], 400)
                self.assertEqual(self.call("cancel_subscription", raw=raw)[0], 400)
        for price in ("1e999", "NaN", "9.9", "0", "-1", "true", "null", '""', '"abc"', "[]", "1000001", "9" * 40):
            with self.subTest(price=price):
                raw = f'{{"route":"{ROUTE}","target_price":{price}}}'
                self.assertEqual(self.call("subscriptions/save", raw=raw)[0], 400)
        self.assertEqual(self.call("subscriptions/save", {"route": "TPE-NYC", "target_price": 1})[0], 400)
        self.assertIsNone(self.item())

    def test_price_limits_are_inclusive(self):
        for price in (1, 1_000_000, "9000"):
            self.assertEqual(self.save(price)[0], 200)

    def test_new_checkout_charges_the_configured_amount(self):
        status, body = self.save(30000)
        self.assertEqual(status, 200)
        fields = dict(re.findall(r'name="(.*?)" value="(.*?)"', body))
        self.assertEqual((fields["TotalAmount"], fields["PeriodAmount"]), ("100", "100"))
        self.assertLessEqual(len(fields["MerchantTradeNo"]), 20)
        self.assertEqual(self.item()["subscription_status"], "pending_payment")

    def test_missing_amount_never_charges_the_fare_target(self):
        for amount in ({}, {"amount": ""}, {"amount": "0"}, {"amount": "abc"}):
            self.secrets.put_secret_value(SecretId="flight/ecpay", SecretString=json.dumps({**SECRET, **amount}))
            self.assertEqual(self.save(30000)[0], 500)
        self.assertIsNone(self.item())

    def test_active_target_update_needs_no_payment(self):
        self.put()
        status, body = self.save(8000)
        self.assertEqual((status, json.loads(body)["target_price"]), (200, 8000))
        self.assertEqual(self.item()["merchant_trade_no"], "T1")

    def test_abandoned_resubscription_keeps_the_paid_grace_period(self):
        self.put(subscription_status="cancelled", cancelled_trade_no="T1")
        self.assertIn("<form", self.save()[1])
        item = self.item()
        self.assertEqual((item["subscription_status"], item["current_period_end"]), ("cancelled", FUTURE))
        # ...and paying for the new agreement still activates it.
        self.callback("ecpay_return", MerchantTradeNo=item["merchant_trade_no"])
        self.assertEqual(self.item()["subscription_status"], "active")

    def test_expired_grace_needs_payment(self):
        self.put(subscription_status="cancelled", current_period_end=PAST)
        self.save()
        self.assertEqual(self.item()["subscription_status"], "pending_payment")

    def test_save_does_not_undo_a_concurrent_change(self):
        for before, after in (("active", "cancelled"), ("pending_payment", "active")):
            with self.subTest(before=before, after=after):
                self.put(subscription_status=before)
                module = load("subscriptions/save")
                stale = {"Item": self.item()}
                self.put(subscription_status=after)
                with mock.patch.object(module._table, "get_item", return_value=stale):
                    reply = module.handler({"headers": {"authorization": "Bearer tok-me"},
                                            "body": json.dumps({"route": ROUTE, "target_price": 5})}, None)
                self.assertEqual(reply["statusCode"], 409)
                self.assertEqual((self.item()["subscription_status"], self.item()["merchant_trade_no"]), (after, "T1"))

    # payment callbacks -------------------------------------------------------
    def test_email_cannot_smuggle_fields_into_the_signature(self):
        self.users["tok-evil"] = f"x&customfield2={ROUTE}&merchantid=3002607&rtncode=1&z=@evil.tw"
        status, body = self.save(token="tok-evil")
        self.assertEqual((status, json.loads(body)["code"]), (400, "unsupported_email"))
        from ecpay.shared import assert_signable
        for value in ("a&RtnCode=1", "a=b", "a\nb"):
            with self.assertRaises(ValueError):
                assert_signable({"CustomField1": value})

    def test_signed_checkout_cannot_be_replayed_as_a_payment(self):
        _, body = self.save()
        fields = {k: html.unescape(v) for k, v in re.findall(r'name="(.*?)" value="(.*?)"', body)}
        for extra in ({}, {"RtnCode": "1"}):
            load("ecpay_return").handler({"body": urllib.parse.urlencode({**fields, **extra})}, None)
            self.assertEqual(self.item()["subscription_status"], "pending_payment")

    def test_unpaid_or_simulated_callbacks_are_ignored(self):
        self.put(subscription_status="pending_payment")
        for path in ("ecpay_return", "ecpay_period"):
            for params in ({"RtnCode": "0"}, {"SimulatePaid": "1"}, {"MerchantID": "1"}):
                self.callback(path, **params)
                self.assertEqual(self.item()["subscription_status"], "pending_payment")
        load("ecpay_return").handler({}, None)
        self.assertEqual(self.messages(), [])

    def test_repeated_callback_does_not_extend_the_period(self):
        self.put(subscription_status="pending_payment", current_period_end="")
        self.callback("ecpay_return")
        end = self.item()["current_period_end"]
        self.callback("ecpay_return")
        self.assertEqual(self.item()["current_period_end"], end)
        ids = {m["notification_id"] for m in self.messages()}
        self.assertEqual(ids, {"T1"})

    def test_late_callbacks_do_not_revive_a_cancelled_agreement(self):
        self.put()
        self.assertEqual(self.call("cancel_subscription", {"route": ROUTE})[0], 200)
        self.messages()
        self.callback("ecpay_return")
        self.callback("ecpay_period", ExecTimes="999", TotalSuccessTimes="2")
        self.assertEqual(self.item()["subscription_status"], "cancelled")
        self.assertEqual(self.messages(), [])

    def test_renewal_extends_the_period(self):
        self.put(current_period_end=PAST)
        self.callback("ecpay_period", ExecTimes="999", TotalSuccessTimes="2")
        self.assertGreater(self.item()["current_period_end"], FUTURE)
        self.assertEqual(self.messages()[0]["notification_id"], "T1-2")

    def test_callback_lookup_by_trade_number_reads_every_page(self):
        from ecpay.shared import find_subscription
        table = mock.Mock()
        table.scan.side_effect = [{"Items": [{"merchant_trade_no": "A"}, {}], "LastEvaluatedKey": 1},
                                  {"Items": [{"merchant_trade_no": "B"}]}]
        self.assertEqual(find_subscription(table, {"MerchantTradeNo": "B"}), {"merchant_trade_no": "B"})
        self.assertIsNone(find_subscription(table, {}))

    def test_browser_return_reports_failure_and_rejects_odd_routes(self):
        def location(**params):
            return load("ecpay_result").handler({"body": urllib.parse.urlencode(params)}, None)["headers"]["location"]
        self.assertEqual(location(RtnCode="1", CustomField2=ROUTE), f"https://site.test/app?purchase=success&route={ROUTE}")
        self.assertEqual(location(RtnCode="10100058"), "https://site.test/app?purchase=failed")
        self.assertEqual(location(CustomField2="x\r\nset-cookie: a"), "https://site.test/app?purchase=success")

    # cancelling --------------------------------------------------------------
    def test_cancel_is_repeatable(self):
        self.put()
        for _ in range(2):
            status, body = self.call("cancel_subscription", {"route": ROUTE})
            self.assertEqual((status, json.loads(body)["subscription_status"]), (200, "cancelled"))
            self.assertEqual(json.loads(body)["current_period_end"], FUTURE)
        self.assertEqual(len(self.messages()), 1)

    def test_cancel_failure_leaves_the_subscription_active(self):
        self.put()
        for reply in (b"RtnCode=0&RtnMsg=no", b"[]", b"", b"<html>"):
            self.ecpay_reply = reply
            self.assertEqual(self.call("cancel_subscription", {"route": ROUTE})[0], 502)
        self.assertEqual(self.item()["subscription_status"], "active")

    def test_unpaid_subscription_cannot_be_cancelled_into_free_service(self):
        for status in ("pending_payment", "expired"):
            self.put(subscription_status=status)
            self.assertEqual(self.call("cancel_subscription", {"route": ROUTE})[0], 409)
            self.assertEqual(self.item()["subscription_status"], status)

    # email -------------------------------------------------------------------
    def test_each_cancellation_is_confirmed_once_with_a_readable_date(self):
        module, sent = load("status_notification"), []
        with mock.patch.object(module, "send_email", lambda *args: sent.append(args) or True):
            for trade_no in ("T1", "T1", "T2"):
                module.handler({"Records": [{"body": json.dumps({
                    "event_type": "cancel", "notification_id": trade_no, "email": "me@x.tw", "route": ROUTE,
                    "current_period_end": "2027-01-22T20:00:00.123456+00:00"})}]}, None)
        self.assertEqual(len(sent), 2)
        self.assertIn("2027/01/23", sent[0][3])  # Taipei calendar date
        self.assertNotIn("+00:00", sent[0][3] + sent[0][4])

    def test_alert_deduplication(self):
        module, sent = load("notification"), []
        def alert(price):
            module.handler({"Records": [{"body": json.dumps({"email": "me@x.tw", "route": ROUTE, "target_price": 9000,
                "cheapest": {"price": price, "depart_date": "2027-01-05T10:00:00Z", "return_date": "2027-01-09T10:00:00Z"}})}]}, None)
        with mock.patch.object(module, "send_email", lambda *args: sent.append(args) or True):
            for price in (9000, 8900, 6900):
                alert(price)
        self.assertEqual([args[2].split("NT$")[1][:5] for args in sent], ["9,000", "6,900"])
        self.assertIn("/search/TPE0501TYO0901", sent[0][4])

    # fare parser -------------------------------------------------------------
    def run_parser(self, price=9000):
        module = load("parser")
        with mock.patch.object(module, "fetch_cheapest", lambda *a: {"price": price, "currency": a[-1].upper()}):
            return module.handler({"origin": "tpe", "destination": "tyo"}, None)["matched"]

    def test_parser_matches_only_paid_subscribers_at_or_below_target(self):
        self.put("a@x.tw")
        self.put("low@x.tw", target_price=Decimal(8999))
        self.put("grace@x.tw", subscription_status="cancelled")
        self.put("naive@x.tw", subscription_status="cancelled", current_period_end="2099-01-01T00:00:00")
        self.put("over@x.tw", subscription_status="cancelled", current_period_end=PAST)
        self.put("unpaid@x.tw", subscription_status="pending_payment")
        self.assertEqual(self.run_parser(), 3)
        self.assertEqual(self.item("over@x.tw")["subscription_status"], "expired")

    def test_parser_does_not_expire_a_route_that_was_just_paid(self):
        module = load("parser")
        self.put()
        self.assertFalse(module.is_eligible({"email": "me@x.tw", "route": ROUTE, "subscription_status": "cancelled",
                                             "current_period_end": PAST}))
        self.assertEqual(self.item()["subscription_status"], "active")

    def test_parser_handles_empty_provider_data(self):
        module = load("parser")
        for payload in ({"success": True, "data": None}, {"success": True, "data": {}}, {"success": False}):
            with mock.patch("urllib.request.urlopen", lambda *a, **k: FakeResponse(json.dumps(payload).encode())):
                self.assertIsNone(module.fetch_cheapest("TPE", "TYO", "2027-01", "t", "twd"))

    def test_next_month_uses_taipei_time_and_rolls_the_year(self):
        module = load("parser")
        for utc, expected in (("2026-12-10T00:00", "2027-01"), ("2026-10-31T17:00", "2026-12"), ("2026-10-31T15:00", "2026-11")):
            moment = datetime.fromisoformat(utc).replace(tzinfo=timezone.utc)
            with mock.patch.object(module, "datetime") as fake:
                fake.now.side_effect = lambda tz, moment=moment: moment.astimezone(tz)
                self.assertEqual(module.next_month(), expected)


if __name__ == "__main__":
    unittest.main()
