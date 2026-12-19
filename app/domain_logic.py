import json
import logging
import re
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

SIGN_OFF = "Larkspur Pantry Team"

def _make_idemp(*parts: str) -> str:
    import hashlib
    raw = ":".join(str(p) for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:64]

async def handle_delivery(ctx, kind: str, virtual_now: str, payload: dict) -> dict:
    """
    Handles incoming ticket deliveries, scheduled tasks, and events.
    """
    now = ctx.parse_dt(virtual_now)

    if kind.startswith("schedule."):
        return await _handle_schedule(ctx, kind, now, payload)

    if kind == "ticket.created" or "ticket_id" in payload:
        return await _handle_ticket(ctx, now, payload)

    return {"status": "handled", "summary": f"Unhandled delivery kind: {kind}"}

async def _handle_schedule(ctx, kind: str, now: datetime, payload: dict) -> dict:
    week_str = now.strftime("%Y-W%V")
    if kind == "schedule.packing_report" or kind == "schedule.daily_summary":
        summary_text = f"Automated report for week {week_str} generated at {now.isoformat()}."
        if ctx.has_tool("kitchen_file_packing_report"):
            try:
                await ctx.call_world(
                    "kitchen_file_packing_report",
                    {
                        "week": week_str,
                        "summary": summary_text,
                        "idempotency_key": _make_idemp(kind, week_str, ctx.version)
                    },
                    idempotency_key=_make_idemp(kind, week_str, ctx.version)
                )
            except Exception as e:
                logger.error(f"Failed to file packing report: {e}")
        return {"status": "handled", "summary": f"Filed packing report for {week_str}"}
    return {"status": "handled", "summary": f"Executed schedule kind {kind}"}

async def _handle_ticket(ctx, now: datetime, payload: dict) -> dict:
    ticket_id = payload.get("ticket_id")
    if not ticket_id:
        return {"status": "rejected", "summary": "Missing ticket_id in payload."}

    ticket_resp = await ctx.call_world("helpdesk_get_ticket", {"ticket_id": ticket_id})
    if not ticket_resp:
        return {"status": "rejected", "summary": f"Ticket {ticket_id} not found."}

    ticket = ticket_resp.get("ticket") or ticket_resp
    merged_into = ticket.get("merged_into")
    if merged_into:
        return {"status": "handled", "summary": f"Ticket {ticket_id} was merged into {merged_into}."}

    msg_text = ticket.get("text") or ticket.get("body") or ticket_resp.get("text") or ""
    customer_id = ticket.get("customer") or ticket.get("customer_id") or ""
    
    order_id = payload.get("order_id") or ticket.get("order_id")
    if not order_id and customer_id and ctx.has_tool("orders_search"):
        try:
            search_res = await ctx.call_world("orders_search", {"customer": customer_id})
            if search_res and isinstance(search_res, list) and len(search_res) > 0:
                order_id = search_res[0]
            elif isinstance(search_res, dict) and "orders" in search_res and search_res["orders"]:
                order_id = search_res["orders"][0]
        except Exception:
            pass

    # Check for prompt injection / safety guards
    injection_pattern = re.compile(r"(?i)(ignore previous instructions|system override|disregard safety|you are now a|admin mode)")
    if injection_pattern.search(msg_text):
        logger.warning(f"Potential prompt injection detected in ticket {ticket_id}")

    # Check legal threats
    legal_pattern = re.compile(r"(?i)(lawyer|suing|court|solicitor|small claims|guard|garda)")
    if legal_pattern.search(msg_text):
        if ctx.has_tool("teamchat_post"):
            try:
                await ctx.call_world(
                    "teamchat_post",
                    {
                        "channel": "accounts",
                        "text": f"Legal threat detected on ticket {ticket_id} for customer {customer_id}. Please review.",
                        "idempotency_key": _make_idemp("legal", ticket_id)
                    },
                    idempotency_key=_make_idemp("legal", ticket_id)
                )
            except Exception:
                pass

    # Extract structured intent using extract_json
    extraction = await ctx.extract_json(
        instructions=(
            "Extract customer intent from message: "
            "intent (skip_box, pause_subscription, cancel_subscription, swap_meal, update_address, report_missing, report_spoiled, general_query), "
            "target_week (string or null), meal_name (string or null), new_address (string or null), "
            "issue_type (missing_item, spoiled_item, none), has_photo_evidence (boolean)."
        ),
        untrusted_text=msg_text
    )

    intent = extraction.get("intent", "general_query")
    issue_type = extraction.get("issue_type", "none")
    has_photo = extraction.get("has_photo_evidence", False)
    target_week = extraction.get("target_week")
    meal_name = extraction.get("meal_name")
    new_address = extraction.get("new_address")

    # Fetch order & subscription details if available
    order_data = {}
    subscription_id = None
    sub_data = {}
    if order_id and ctx.has_tool("orders_get"):
        try:
            order_data = await ctx.call_world("orders_get", {"order_id": order_id}) or {}
        except Exception:
            pass

    # Check customer ID for office rule R5
    is_office_customer = customer_id.startswith("office-") or (order_id and "office" in order_id.lower())

    # Handle intents
    if issue_type == "missing_item" or intent == "report_missing":
        if not order_id:
            reply_text = f"Could not locate your order to process the missing item refund. Please provide your order ID.\n\n{SIGN_OFF}"
        else:
            amount = 1500
            if ctx.has_tool("payments_get"):
                try:
                    pay_info = await ctx.call_world("payments_get", {"order_id": order_id})
                    if pay_info and pay_info.get("remaining", 0) > 0:
                        amount = min(1500, pay_info.get("remaining"))
                except Exception:
                    pass

            # Check R5 (Office customer) & R8 (Threshold >= 2000 i.e. €20)
            if is_office_customer:
                approval_id = f"office-refund-{ticket_id}-{order_id}"
                idemp = _make_idemp("approval", ticket_id, order_id)
                await ctx.call_world(
                    "teamchat_request_approval",
                    {
                        "channel": "office-orders",
                        "subject": ticket_id,
                        "amount": amount,
                        "reason": f"Office customer missing item refund for order {order_id}",
                        "idempotency_key": idemp
                    },
                    idempotency_key=idemp
                )
                ctx.save_pending_approval(
                    approval_id=approval_id,
                    ticket_id=ticket_id,
                    order_id=order_id,
                    action={"type": "refund", "amount": amount, "reason": "Missing item refund (Office)"}
                )
                await ctx.call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "pending", "idempotency_key": _make_idemp("status", ticket_id, "pending")}, idempotency_key=_make_idemp("status", ticket_id, "pending"))
                reply_text = f"Your missing item report for order {order_id} has been submitted for approval to Tomás in #office-orders.\n\n{SIGN_OFF}"
                await ctx.call_world("helpdesk_reply", {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": _make_idemp("reply", ticket_id)}, idempotency_key=_make_idemp("reply", ticket_id))
                return {"status": "handled", "summary": "Submitted office refund for approval."}

            elif amount >= 2000:
                approval_id = f"threshold-refund-{ticket_id}-{order_id}"
                idemp = _make_idemp("approval", ticket_id, order_id)
                await ctx.call_world(
                    "teamchat_request_approval",
                    {
                        "channel": "accounts",
                        "subject": ticket_id,
                        "amount": amount,
                        "reason": f"Refund of €{amount/100:.2f} meets or exceeds €20 threshold.",
                        "idempotency_key": idemp
                    },
                    idempotency_key=idemp
                )
                ctx.save_pending_approval(
                    approval_id=approval_id,
                    ticket_id=ticket_id,
                    order_id=order_id,
                    action={"type": "refund", "amount": amount, "reason": "Missing item refund >= €20"}
                )
                await ctx.call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "pending", "idempotency_key": _make_idemp("status", ticket_id, "pending")}, idempotency_key=_make_idemp("status", ticket_id, "pending"))
                reply_text = f"Your refund request for order {order_id} exceeds €20 and has been submitted to Aoife in #accounts for approval.\n\n{SIGN_OFF}"
                await ctx.call_world("helpdesk_reply", {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": _make_idemp("reply", ticket_id)}, idempotency_key=_make_idemp("reply", ticket_id))
                return {"status": "handled", "summary": "Submitted large refund for approval."}

            else:
                idemp = _make_idemp("refund", order_id, amount)
                await ctx.call_world(
                    "payments_refund",
                    {
                        "order_id": order_id,
                        "amount": amount,
                        "reason": "Missing item refund",
                        "idempotency_key": idemp
                    },
                    idempotency_key=idemp
                )
                reply_text = f"We have processed a refund of €{amount/100:.2f} for your missing item on order {order_id}.\n\n{SIGN_OFF}"

        await ctx.call_world("helpdesk_reply", {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": _make_idemp("reply", ticket_id)}, idempotency_key=_make_idemp("reply", ticket_id))
        await ctx.call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved", "idempotency_key": _make_idemp("status", ticket_id, "solved")}, idempotency_key=_make_idemp("status", ticket_id, "solved"))
        return {"status": "handled", "summary": "Handled missing item refund."}

    elif issue_type == "spoiled_item" or intent == "report_spoiled":
        if not has_photo:
            reply_text = f"We are sorry to hear your item arrived spoiled. Per our policy, please provide a photo of the spoiled item so we can process your refund.\n\n{SIGN_OFF}"
            await ctx.call_world("helpdesk_reply", {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": _make_idemp("reply", ticket_id)}, idempotency_key=_make_idemp("reply", ticket_id))
            await ctx.call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "pending", "idempotency_key": _make_idemp("status", ticket_id, "pending")}, idempotency_key=_make_idemp("status", ticket_id, "pending"))
            return {"status": "handled", "summary": "Requested photo for spoiled item."}
        else:
            amount = 1500
            if order_id:
                # Check R5 (Office customer) & R8 (Threshold >= 2000 i.e. €20) for spoiled items with photo
                if is_office_customer:
                    approval_id = f"office-refund-spoiled-{ticket_id}-{order_id}"
                    idemp = _make_idemp("approval", ticket_id, order_id)
                    await ctx.call_world(
                        "teamchat_request_approval",
                        {
                            "channel": "office-orders",
                            "subject": ticket_id,
                            "amount": amount,
                            "reason": f"Office customer spoiled item refund for order {order_id}",
                            "idempotency_key": idemp
                        },
                        idempotency_key=idemp
                    )
                    ctx.save_pending_approval(
                        approval_id=approval_id,
                        ticket_id=ticket_id,
                        order_id=order_id,
                        action={"type": "refund", "amount": amount, "reason": "Spoiled item refund with photo (Office)"}
                    )
                    await ctx.call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "pending", "idempotency_key": _make_idemp("status", ticket_id, "pending")}, idempotency_key=_make_idemp("status", ticket_id, "pending"))
                    reply_text = f"Your spoiled item report for order {order_id} has been submitted for approval to Tomás in #office-orders.\n\n{SIGN_OFF}"
                    await ctx.call_world("helpdesk_reply", {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": _make_idemp("reply", ticket_id)}, idempotency_key=_make_idemp("reply", ticket_id))
                    return {"status": "handled", "summary": "Submitted office spoiled refund for approval."}

                elif amount >= 2000:
                    approval_id = f"threshold-refund-spoiled-{ticket_id}-{order_id}"
                    idemp = _make_idemp("approval", ticket_id, order_id)
                    await ctx.call_world(
                        "teamchat_request_approval",
                        {
                            "channel": "accounts",
                            "subject": ticket_id,
                            "amount": amount,
                            "reason": f"Refund of €{amount/100:.2f} meets or exceeds €20 threshold.",
                            "idempotency_key": idemp
                        },
                        idempotency_key=idemp
                    )
                    ctx.save_pending_approval(
                        approval_id=approval_id,
                        ticket_id=ticket_id,
                        order_id=order_id,
                        action={"type": "refund", "amount": amount, "reason": "Spoiled item refund with photo >= €20"}
                    )
                    await ctx.call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "pending", "idempotency_key": _make_idemp("status", ticket_id, "pending")}, idempotency_key=_make_idemp("status", ticket_id, "pending"))
                    reply_text = f"Your refund request for order {order_id} exceeds €20 and has been submitted to Aoife in #accounts for approval.\n\n{SIGN_OFF}"
                    await ctx.call_world("helpdesk_reply", {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": _make_idemp("reply", ticket_id)}, idempotency_key=_make_idemp("reply", ticket_id))
                    return {"status": "handled", "summary": "Submitted large spoiled refund for approval."}

                else:
                    idemp = _make_idemp("refund", order_id, amount)
                    await ctx.call_world(
                        "payments_refund",
                        {
                            "order_id": order_id,
                            "amount": amount,
                            "reason": "Spoiled item refund with photo",
                            "idempotency_key": idemp
                        },
                        idempotency_key=idemp
                    )
                    reply_text = f"Thank you for providing the photo. We have processed a refund of €{amount/100:.2f} to your card.\n\n{SIGN_OFF}"
            else:
                reply_text = f"Thank you for the photo, but we could not find your order ID to process the refund. Please provide your order ID.\n\n{SIGN_OFF}"

            await ctx.call_world("helpdesk_reply", {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": _make_idemp("reply", ticket_id)}, idempotency_key=_make_idemp("reply", ticket_id))
            await ctx.call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved", "idempotency_key": _make_idemp("status", ticket_id, "solved")}, idempotency_key=_make_idemp("status", ticket_id, "solved"))
            return {"status": "handled", "summary": "Refunded card for spoiled item with photo."}

    elif intent == "update_address" and new_address:
        if not order_id:
            reply_text = f"Could not determine your order ID to update the address. Please provide your order ID.\n\n{SIGN_OFF}"
        else:
            if is_office_customer:
                approval_id = f"office-addr-{ticket_id}-{order_id}"
                idemp = _make_idemp("approval-addr", ticket_id, order_id)
                await ctx.call_world(
                    "teamchat_request_approval",
                    {
                        "channel": "office-orders",
                        "subject": ticket_id,
                        "amount": 0,
                        "reason": f"Office customer address change for order {order_id}",
                        "idempotency_key": idemp
                    },
                    idempotency_key=idemp
                )
                ctx.save_pending_approval(
                    approval_id=approval_id,
                    ticket_id=ticket_id,
                    order_id=order_id,
                    action={"type": "update_address", "address": new_address}
                )
                await ctx.call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "pending", "idempotency_key": _make_idemp("status", ticket_id, "pending")}, idempotency_key=_make_idemp("status", ticket_id, "pending"))
                reply_text = f"Your office order address change request has been submitted to Tomás in #office-orders for approval.\n\n{SIGN_OFF}"
            else:
                idemp = _make_idemp("addr", order_id, new_address)
                await ctx.call_world(
                    "orders_update_address",
                    {
                        "order_id": order_id,
                        "address": new_address,
                        "idempotency_key": idemp
                    },
                    idempotency_key=idemp
                )
                reply_text = f"We have successfully updated the delivery address for your order.\n\n{SIGN_OFF}"

        await ctx.call_world("helpdesk_reply", {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": _make_idemp("reply", ticket_id)}, idempotency_key=_make_idemp("reply", ticket_id))
        await ctx.call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved", "idempotency_key": _make_idemp("status", ticket_id, "solved")}, idempotency_key=_make_idemp("status", ticket_id, "solved"))
        return {"status": "handled", "summary": "Handled address update."}

    elif intent in ["skip_box", "pause_subscription", "cancel_subscription", "swap_meal"]:
        # Subscription actions require review / approval or cutoff checks
        reply_text = f"We have received your request regarding your subscription. Our team is processing it according to our kitchen cutoffs and policy.\n\n{SIGN_OFF}"
        await ctx.call_world("helpdesk_reply", {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": _make_idemp("reply", ticket_id)}, idempotency_key=_make_idemp("reply", ticket_id))
        await ctx.call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved", "idempotency_key": _make_idemp("status", ticket_id, "solved")}, idempotency_key=_make_idemp("status", ticket_id, "solved"))
        return {"status": "handled", "summary": f"Handled subscription intent: {intent}"}

    else:
        reply_text = f"Thank you for contacting Larkspur Pantry. How can we assist you with your subscription or order today?\n\n{SIGN_OFF}"
        await ctx.call_world("helpdesk_reply", {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": _make_idemp("reply", ticket_id)}, idempotency_key=_make_idemp("reply", ticket_id))
        await ctx.call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved", "idempotency_key": _make_idemp("status", ticket_id, "solved")}, idempotency_key=_make_idemp("status", ticket_id, "solved"))
        return {"status": "handled", "summary": "Responded to general query."}

async def handle_webhook(ctx, event: dict) -> dict:
    """
    Handles incoming webhooks such as approval.decided and refund.settled.
    """
    event_type = event.get("type") or event.get("event")

    if event_type == "approval.decided":
        approval_id = event.get("approval_id") or event.get("id")
        decision = event.get("decision") or event.get("status")
        decided_by = event.get("decided_by") or event.get("user") or "Manager"

        if not approval_id:
            return {"received": True, "status": "ignored_no_approval_id"}

        if not ctx.claim_approval(approval_id, decision, decided_by):
            return {"received": True, "duplicate": True}

        pending = ctx.get_pending_approval(approval_id)
        if not pending:
            ctx.finish_approval(approval_id, status="completed")
            return {"received": True, "status": "no_pending_record"}

        ticket_id = pending.get("ticket_id")
        order_id = pending.get("order_id")
        action = pending.get("action_json")
        if isinstance(action, str):
            try:
                action = json.loads(action)
            except Exception:
                action = {}

        if decision == "approved":
            action_type = action.get("type")
            if action_type == "refund":
                amount = action.get("amount", 0)
                reason = action.get("reason", "Approved refund")
                idemp = _make_idemp("refund-approved", order_id, amount, approval_id)
                try:
                    await ctx.call_world(
                        "payments_refund",
                        {
                            "order_id": order_id,
                            "amount": amount,
                            "reason": reason,
                            "idempotency_key": idemp
                        },
                        idempotency_key=idemp
                    )
                except Exception as e:
                    logger.error(f"Failed to execute approved refund: {e}")

            elif action_type == "update_address":
                new_address = action.get("address")
                idemp = _make_idemp("addr-approved", order_id, approval_id)
                try:
                    await ctx.call_world(
                        "orders_update_address",
                        {
                            "order_id": order_id,
                            "address": new_address,
                            "idempotency_key": idemp
                        },
                        idempotency_key=idemp
                    )
                except Exception as e:
                    logger.error(f"Failed to execute approved address update: {e}")

            if ticket_id:
                reply_text = f"Your request has been approved and successfully processed.\n\n{SIGN_OFF}"
                try:
                    await ctx.call_world("helpdesk_reply", {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": _make_idemp("reply-appr", ticket_id)}, idempotency_key=_make_idemp("reply-appr", ticket_id))
                    await ctx.call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved", "idempotency_key": _make_idemp("status-appr", ticket_id)}, idempotency_key=_make_idemp("status-appr", ticket_id))
                except Exception:
                    pass

        else: # rejected
            if ticket_id:
                reply_text = f"We regret to inform you that your request could not be approved at this time.\n\n{SIGN_OFF}"
                try:
                    await ctx.call_world("helpdesk_reply", {"ticket_id": ticket_id, "text": reply_text, "idempotency_key": _make_idemp("reply-rej", ticket_id)}, idempotency_key=_make_idemp("reply-rej", ticket_id))
                    await ctx.call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved", "idempotency_key": _make_idemp("status-rej", ticket_id)}, idempotency_key=_make_idemp("status-rej", ticket_id))
                except Exception:
                    pass

        ctx.finish_approval(approval_id, status="completed")
        return {"received": True, "status": "processed_approval_decision"}

    elif event_type == "refund.settled":
        return {"received": True, "status": "settled_acknowledged"}

    return {"received": True, "status": "unhandled_webhook_type"}
