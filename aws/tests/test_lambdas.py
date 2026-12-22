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
START = datetime.now(timezone.utc)


def days(count, **more):
    return (START + timedelta(days=count, **more)).isoformat()


FUTURE = days(20)
PAST = days(-1)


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
        self.agreement_status = "1"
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
        if request.full_url == "https://payment-stage.ecpay.com.tw/Cashier/QueryCreditCardPeriodInfo":
            trade_no = urllib.parse.parse_qs(request.data.decode())["MerchantTradeNo"][0]
            return FakeResponse(json.dumps({"MerchantTradeNo": trade_no, "ExecStatus": self.agreement_status}).encode())
        if request.full_url == "https://payment-stage.ecpay.com.tw/Cashier/CreditCardPeriodAction":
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
                         "currency": "TWD", "subscription_status": "active", "current_period_end": FUTURE,
                         "grace_period_end": days(27)}])

    def test_invalid_input_is_a_400(self):
        self.assertEqual(self.call("subscriptions/save", raw="%%%", isBase64Encoded=True)[0], 400)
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
        self.put(subscription_status="cancelled", closed_trade_nos={"T1"})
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

    # renewal grace -----------------------------------------------------------
    def stopped(self):
        return [urllib.parse.parse_qs(r.data.decode())["MerchantTradeNo"][0] for r in self.outbound
                if r.full_url.endswith("CreditCardPeriodAction")]

    def test_unpaid_renewal_keeps_alerts_for_exactly_seven_days(self):
        for end, expected in ((days(-7, minutes=5), 1), (days(-7, minutes=-5), 0), (days(-60), 0), (days(1), 1), ("", 1)):
            with self.subTest(end=end):
                self.put(current_period_end=end)
                self.assertEqual(self.run_parser(), expected)
                # ECPay may still collect, so the record itself is not closed.
                self.assertEqual(self.item()["subscription_status"], "active")

    def test_parser_and_shared_grace_settings_agree(self):
        from ecpay import shared
        self.assertEqual((load("parser").RENEWAL_GRACE_DAYS, shared.RENEWAL_GRACE_DAYS), (7, 7))

    def test_target_can_change_during_grace_without_paying(self):
        self.put(current_period_end=days(-6))
        self.assertEqual(json.loads(self.save(8000)[1])["target_price"], 8000)
        self.assertEqual(self.stopped(), [])

    def test_resubscribing_after_grace_stops_the_old_agreement_first(self):
        self.put(current_period_end=days(-8))
        status, body = self.save()
        self.assertEqual(status, 200)
        self.assertIn("<form", body)
        item = self.item()
        self.assertEqual(self.stopped(), ["T1"])
        self.assertEqual((item["subscription_status"], item["closed_trade_nos"]), ("pending_payment", {"T1"}))
        # A late success for the old agreement cannot activate the unpaid one.
        self.callback("ecpay_period", ExecTimes="999", TotalSuccessTimes="3")
        self.assertEqual(self.item()["subscription_status"], "pending_payment")

    def test_no_second_agreement_while_the_first_may_still_charge(self):
        self.put(current_period_end=days(-8))
        self.ecpay_reply = b"RtnCode=0"
        for agreement_status in ("1", "3", "None"):
            self.agreement_status = agreement_status
            self.assertEqual(self.save()[0], 502)
        self.assertEqual((self.item()["subscription_status"], self.item()["merchant_trade_no"]), ("active", "T1"))
        # ECPay ends an agreement by itself after six failed charges.
        self.agreement_status = "0"
        self.assertIn("<form", self.save()[1])

    def test_missing_price_does_not_stop_the_old_agreement(self):
        self.put(current_period_end=days(-8))
        self.secrets.put_secret_value(SecretId="flight/ecpay", SecretString=json.dumps(SECRET))
        self.assertEqual(self.save()[0], 500)
        self.assertEqual(self.stopped(), [])

    def test_late_renewal_restores_a_lapsed_subscription(self):
        self.put(current_period_end=days(-8))
        self.callback("ecpay_period", ExecTimes="999", TotalSuccessTimes="2")
        self.assertGreater(self.item()["current_period_end"], FUTURE)
        self.assertEqual(self.run_parser(), 1)

    def test_failed_renewal_is_reported_once_per_period(self):
        self.put(current_period_end=PAST)
        for _ in range(2):
            self.callback("ecpay_period", RtnCode="10100252", ExecTimes="999", TotalSuccessTimes="1")
        self.assertEqual(self.item()["current_period_end"], PAST)
        queued = self.messages()
        self.assertEqual({m["event_type"] for m in queued}, {"renewal_failed"})
        self.assertEqual({m["current_period_end"] for m in queued}, {days(6)})
        module, sent = load("status_notification"), []
        with mock.patch.object(module, "send_email", lambda *args: sent.append(args) or True):
            for message in queued:
                module.handler({"Records": [{"body": json.dumps(message)}]}, None)
        self.assertEqual(len(sent), 1)
        self.assertIn("續扣未成功", sent[0][2])
        self.assertNotIn("+00:00", sent[0][3])

    def test_failed_renewal_of_another_agreement_sends_nothing(self):
        self.put(subscription_status="cancelled")
        self.callback("ecpay_period", RtnCode="10100252")
        self.put()
        self.callback("ecpay_period", RtnCode="10100252", MerchantTradeNo="T9")
        self.assertEqual(self.messages(), [])

    def test_cancelling_during_grace_ends_service_now(self):
        self.put(current_period_end=PAST)
        self.assertEqual(self.call("cancel_subscription", {"route": ROUTE})[0], 200)
        self.assertEqual(self.run_parser(), 0)
        module, sent = load("status_notification"), []
        with mock.patch.object(module, "send_email", lambda *args: sent.append(args) or True):
            module.handler({"Records": [{"body": json.dumps(self.messages()[0])}]}, None)
        self.assertIn("已停止", sent[0][3])
        self.assertNotIn("會持續到", sent[0][3])

    # duplicate agreements ----------------------------------------------------
    def test_paying_twice_keeps_one_agreement_and_credits_both_months(self):
        self.put(paid_trade_nos={"T1"})
        self.callback("ecpay_return", MerchantTradeNo="T2")
        item = self.item()
        self.assertEqual((item["merchant_trade_no"], item["closed_trade_nos"], self.stopped()), ("T2", {"T1"}, ["T1"]))
        self.assertGreater(item["current_period_end"], days(45))
        for trade_no in ("T1", "T2"):  # retries of either payment change nothing
            self.callback("ecpay_return", MerchantTradeNo=trade_no)
        self.assertEqual(self.item(), item)

    def test_duplicate_that_cannot_be_stopped_does_not_flip_back(self):
        self.put(paid_trade_nos={"T1"})
        self.ecpay_reply = b"RtnCode=0"
        self.callback("ecpay_return", MerchantTradeNo="T2")
        item = self.item()
        self.callback("ecpay_return", MerchantTradeNo="T1")
        self.assertEqual(self.item(), item)
        # Its next charge is credited and stopping it is tried again.
        self.ecpay_reply = b"RtnCode=1"
        self.callback("ecpay_period", MerchantTradeNo="T1", ExecTimes="999", TotalSuccessTimes="2")
        renewed = self.item()
        self.assertEqual((renewed["merchant_trade_no"], renewed["closed_trade_nos"]), ("T2", {"T1"}))
        self.assertGreater(renewed["current_period_end"], item["current_period_end"])

    def test_repeated_renewal_callback_is_credited_once(self):
        self.put(current_period_end=PAST)
        for _ in range(2):
            self.callback("ecpay_period", ExecTimes="999", TotalSuccessTimes="2")
            end = self.item()["current_period_end"]
            self.assertLess(end, days(32))
        self.assertEqual({m["current_period_end"] for m in self.messages()}, {end})

    def test_renewal_keeps_a_month_credited_earlier(self):
        # Paid twice, so 30 days were left when the next charge arrived.
        self.put(current_period_end=days(30), paid_trade_nos={"T1"})
        self.callback("ecpay_period", ExecTimes="999", TotalSuccessTimes="2")
        self.assertGreater(self.item()["current_period_end"], days(57))
        self.assertLess(self.item()["current_period_end"], days(62))

    def test_period_callback_for_the_first_charge_adds_nothing(self):
        # ReturnURL already credited it; a missing counter must not add up either.
        for times in ("1", "", "0"):
            end = days(31)
            self.put(current_period_end=end, paid_trade_nos={"T1"})
            for _ in range(2):
                self.callback("ecpay_period", ExecTimes="999", TotalSuccessTimes=times)
            self.assertLess(self.item()["current_period_end"], days(32))
            self.assertGreaterEqual(self.item()["current_period_end"], end)

    def test_every_stopped_agreement_stays_stopped(self):
        self.put(closed_trade_nos={"T0"})
        self.call("cancel_subscription", {"route": ROUTE})
        for trade_no in ("T0", "T1"):
            self.callback("ecpay_return", MerchantTradeNo=trade_no)
            self.callback("ecpay_period", MerchantTradeNo=trade_no, ExecTimes="999", TotalSuccessTimes="2")
        self.assertEqual(self.item()["subscription_status"], "cancelled")

    def test_cancel_after_an_unrecorded_success_can_be_completed(self):
        self.put()
        self.ecpay_reply, self.agreement_status = b"RtnCode=90100149", "0"
        self.assertEqual(self.call("cancel_subscription", {"route": ROUTE})[0], 200)

    def test_agreement_status_of_another_order_is_not_trusted(self):
        from ecpay import shared
        with mock.patch.object(shared, "_ecpay_post", side_effect=[{"RtnCode": "0"}, {"MerchantTradeNo": "T2", "ExecStatus": "0"}]):
            self.assertFalse(shared.stop_agreement("T1", SECRET))

    def test_genuine_ecpay_sandbox_signature(self):
        # Recorded from a payment on ECPay's public sandbox (merchant 3002607,
        # with the keys published in its developer documentation).
        from ecpay.shared import form_params, valid_check_mac
        sandbox = {"merchant_id": "3002607", "hash_key": "pwFHCqoQZGmho4w6", "hash_iv": "EkRm7iFT261dpevs"}
        body = ("CustomField1=traveler%40example.com&CustomField2=TPE-TYO&CustomField3=&CustomField4=&MerchantID=3002607"
                "&MerchantTradeNo=FP261222151027506fe4&PaymentDate=2026%2F12%2F22+23%3A10%3A49&PaymentType=Credit_CreditCard"
                "&PaymentTypeChargeFee=8&RtnCode=1&RtnMsg=Succeeded&SimulatePaid=0&StoreID=&TradeAmt=300"
                "&TradeDate=2026%2F12%2F22+23%3A10%3A28&TradeNo=2612222310287293"
                "&CheckMacValue=798CA15755BD3211759D0ABEE4E4695FC2C0555CAD3A410C89230762B939CD12")
        self.assertTrue(valid_check_mac(form_params({"body": body}), sandbox))
        self.assertFalse(valid_check_mac(form_params({"body": body.replace("TradeAmt=300", "TradeAmt=1")}), sandbox))

    def test_cancel_detects_a_concurrent_payment(self):
        self.put()
        module = load("cancel_subscription")
        stale = {"Item": self.item()}
        self.put(merchant_trade_no="T2")
        with mock.patch.object(module._table, "get_item", return_value=stale):
            reply = module.handler({"headers": {"authorization": "Bearer tok-me"}, "body": json.dumps({"route": ROUTE})}, None)
        self.assertEqual((reply["statusCode"], self.item()["subscription_status"]), (409, "active"))

    def test_action_url_follows_the_checkout_environment(self):
        import importlib
        from ecpay import shared
        self.addCleanup(importlib.reload, shared)
        with mock.patch.dict(os.environ, ECPAY_CHECKOUT_URL="https://payment.ecpay.com.tw/Cashier/AioCheckOut/V5"):
            importlib.reload(shared)
            self.assertEqual((shared.ACTION_URL, shared.QUERY_URL), (
                "https://payment.ecpay.com.tw/Cashier/CreditCardPeriodAction",
                "https://payment.ecpay.com.tw/Cashier/QueryCreditCardPeriodInfo"))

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
        self.put(subscription_status="pending_payment", current_period_end="")
        for path in ("ecpay_return", "ecpay_period"):
            for params in ({"RtnCode": "0"}, {"SimulatePaid": "1"}, {"MerchantID": "1"}):
                self.callback(path, **params)
                self.assertEqual(self.item()["subscription_status"], "pending_payment")
        for body in ("", "CheckMacValue=%C3%A9&RtnCode=1", "CheckMacValue="):
            for path in ("ecpay_return", "ecpay_period"):
                self.assertEqual(load(path).handler({"body": body}, None)["body"], "1|OK")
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
