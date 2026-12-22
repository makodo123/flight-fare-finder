# Flight Price Notifier AWS functions

M1 keeps application data in DynamoDB and uses Supabase only for browser authentication.

- `parser/` fetches next month's cheapest Travelpayouts fare per configured route and sends target matches to SQS.
- `parser_wrapper/` loads `routes/flight-routes.json` from S3 and invokes each parser run asynchronously.
- `notification/` consumes SQS, de-duplicates alerts in DynamoDB, and sends transactional Resend email.
- `subscriptions/save/` prepares an ECPay recurring-credit-card checkout and only records `active` after a verified callback.
- `ecpay_return/` and `ecpay_period/` validate ECPay CheckMacValue callbacks; `ecpay_result/` only redirects the browser.
- `cancel_subscription/` cancels the recurring agreement and keeps the paid period in a grace state.
- `status_notification/` is the single consumer for welcome and cancellation emails.
- `session/` resolves the signed-in user from the Supabase access token. `ecpay/` holds the shared payment and response helpers.

Runtime credentials and external API keys are read only inside Lambda from AWS Secrets Manager. They are deliberately not included in this repository or browser environment variables.

The browser requires `VITE_FLIGHT_API_URL` to point at the deployed API Gateway HTTP API. It contains no credentials and must be configured in every Vercel environment before building.

ECPay callbacks are configured on the API Gateway HTTP API. The checkout Lambda uses `PUBLIC_API_BASE_URL` and `PUBLIC_SITE_URL`; do not hardcode deployment URLs in source.

## Packaging

`python aws/package.py` writes one zip per function to `aws/dist` (handler `index.handler`). Each contains its own `index.py` plus the shared packages it imports:

| Function                                                          | Needs                |
| ----------------------------------------------------------------- | -------------------- |
| `subscriptions/list`, `subscriptions/save`, `cancel_subscription` | `ecpay/`, `session/` |
| `ecpay_return`, `ecpay_period`, `ecpay_result`                    | `ecpay/`             |
| `parser`, `parser_wrapper`, `notification`, `status_notification` | nothing              |

## Authentication

`GET /subscriptions`, `POST /subscribe` and `POST /cancel` require `Authorization: Bearer <Supabase access token>`. The email always comes from the verified session; one sent in the query string or body is ignored. The three functions need these environment variables and refuse every request without them:

- `SUPABASE_URL`
- `SUPABASE_PUBLISHABLE_KEY` (the publishable key, never the service-role key)

Keep email confirmation enabled in Supabase. Without it, anyone can register an address they do not own.

The `flight/ecpay` secret must contain `amount`, the monthly fee in whole TWD. Checkout is refused when it is missing. `ECPAY_CHECKOUT_URL` defaults to ECPay's **test** environment. For production, set it to `https://payment.ecpay.com.tw/Cashier/AioCheckOut/V5` on `subscriptions/save`, `cancel_subscription`, `ecpay_return` and `ecpay_period`; the cancel and query addresses follow it. If `ECPAY_ACTION_URL` is already set on a function, it must point to the same environment.

Those four functions call ECPay, which took 4.5 seconds to stop an agreement in testing. Set their timeout to 29 seconds; the Lambda default of 3 seconds is too short.

## Unpaid renewals

An active subscription keeps receiving alerts for `RENEWAL_GRACE_DAYS` (default 7) after its period ends. Set the variable to the same value on `parser` and on every function that includes `ecpay/`, or leave it unset. The user is emailed when ECPay reports a failed charge.

After that, alerts pause but the record stays `active`, because ECPay may still collect the payment, which resumes alerts by itself. ECPay ends the agreement after six failed charges. Subscribing again stops the old agreement first, so two agreements never charge for one route. If ECPay does not confirm that, no new checkout is opened.

When two checkouts are paid for one route, the extra month is credited and the duplicate agreement is stopped. Search the logs for `MANUAL ACTION` to find duplicates that ECPay refused to stop.

## Deployment order

The website and the API changed together: neither works with the previous version of the other. Prepare step 1 in advance, then do steps 2 and 3 back to back. In between, signed-in users see an error instead of their routes; no data is changed and ECPay callbacks keep working.

1. API Gateway CORS: allow the site's origin, the `GET`, `POST` and `OPTIONS` methods, and the `authorization` and `content-type` headers.
2. The Lambda functions, with the new environment variables. This closes the previously open API.
3. The website.

## Tests

The tests run against an in-memory AWS and never contact ECPay, Resend, Supabase or Travelpayouts.

```sh
pip install -r aws/tests/requirements.txt
python -m unittest discover -s aws/tests
```
