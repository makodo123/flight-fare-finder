"""Return the browser to the static app without changing subscription state."""

import os
import re
import urllib.parse

from ecpay.shared import form_params


SITE_URL = os.environ.get("PUBLIC_SITE_URL", "").rstrip("/")


def handler(event, _context):
    # Display hints only. The verified server-to-server callback is what
    # activates a subscription, so these unsigned values are never trusted.
    params = form_params(event or {})
    query = {"purchase": "success" if str(params.get("RtnCode", "1")) == "1" else "failed"}
    route = str(params.get("CustomField2", ""))
    if re.fullmatch(r"[A-Z]{3}-[A-Z]{3}", route):
        query["route"] = route
    return {
        "statusCode": 302,
        "headers": {
            "location": f"{SITE_URL}/app?{urllib.parse.urlencode(query)}",
            "cache-control": "no-store",
        },
        "body": "",
    }
