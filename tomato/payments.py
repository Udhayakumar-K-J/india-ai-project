import hashlib
import hmac
import re
import time
from typing import Annotated

from fastapi import APIRouter, Header, Request
from pydantic import ValidationError

from .db import one, record
from .errors import Problem
from .models import PaymentReceipt, Webhook

router = APIRouter(tags=["Payments"])


def verify(secret, signature, body):
    match = re.fullmatch(r"t=(\d{1,12}),\s*v1=([a-fA-F0-9]{64})", signature, flags=re.ASCII)
    invalid = Problem(401, "invalid_signature", "Invalid or expired webhook signature")
    if not match:
        raise invalid
    timestamp, supplied = match.groups()
    if abs(int(time.time()) - int(timestamp)) > 300:
        raise invalid
    signed = timestamp.encode("ascii") + b"." + body
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, supplied.lower()):
        raise invalid


@router.post(
    "/payments/webhook",
    response_model=PaymentReceipt,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Webhook"}}},
        }
    },
)
async def webhook(
    request: Request, signature: Annotated[str, Header(alias="X-Signature", max_length=200)]
):
    """Sign the exact wire bytes. Duplicate event IDs and duplicate payments return 409."""
    state = request.app.state
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 16384:
            raise Problem(413, "payload_too_large", "Webhook exceeds 16 KiB")
        body.extend(chunk)
    verify(state.cfg.webhook_secret, signature, bytes(body))
    try:
        event = Webhook.model_validate_json(body)
    except ValidationError as exc:
        raise Problem(422, "validation_error", "Invalid payment event") from exc
    oid = event.data.order_id
    async with state.pool.connection() as conn:
        order = await one(
            conn, "SELECT status,total,paid_at FROM orders WHERE id=%s FOR UPDATE", (oid,)
        )
        if not order:
            raise Problem(404, "not_found", "Unknown payment order")
        if order["paid_at"]:
            raise Problem(409, "payment_replay", "Payment already processed")
        if order["status"] != "PLACED" or order["total"] != event.data.amount:
            raise Problem(409, "payment_mismatch", "Order is not payable for this amount")
        saved = await one(
            conn,
            """INSERT INTO payments(event_id,order_id,amount) VALUES (%s,%s,%s)
                         ON CONFLICT DO NOTHING RETURNING received_at""",
            (event.id, oid, event.data.amount),
        )
        if not saved:
            raise Problem(409, "payment_replay", "Payment event already processed")
        await conn.execute("UPDATE orders SET paid_at=%s WHERE id=%s", (saved["received_at"], oid))
        await record(conn, oid, "PAID")
    return {"received": True, "order_id": oid}
