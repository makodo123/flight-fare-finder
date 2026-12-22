"""List the subscriptions that belong to the signed-in user."""

import os

import boto3
from boto3.dynamodb.conditions import Key

from ecpay.shared import json_response, public_subscription
from session.shared import AuthError, verified_email


TABLE_NAME = os.environ.get("TABLE_NAME", "subscriptions")
_table = boto3.resource("dynamodb").Table(TABLE_NAME)


def handler(event, _context):
    try:
        email = verified_email(event)
    except AuthError as error:
        return json_response(error.status, error.payload)
    result = _table.query(KeyConditionExpression=Key("email").eq(email))
    return json_response(200, {"items": [public_subscription(item) for item in result.get("Items", [])]})
