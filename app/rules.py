from typing import Any, Dict, List, Optional
from app.policy_helpers import (
    find_matching_approval_rule,
    format_packing_report_summary,
    has_allergen_conflict,
    iso_week_of,
    localize_iso,
    resolve_effective_week,
    resolve_item_amount,
    shift_iso_week,
)


def decide(
    *,
    ticket: Dict[str, Any],
    order: Dict[str, Any],
    subscription: Dict[str, Any],
    payments: Dict[str, Any],
    cutoffs: Dict[str, Any],
    duplicate_tickets: List[str],
    classification: Dict[str, Any],
    virtual_now: Any,
    mold: Dict[str, Any],
) -> Dict[str, Any]:
    app_tool_names = mold.get("app_tool_names") or (mold.get("world_tools") or {}).get("app_tool_names") or []
    params = mold.get("params") or {}
    approval_cfg = mold.get("approval") or {}
    valid_statuses_list = mold.get("valid_ticket_statuses") or []
    valid_statuses = {
        "open": "open",
        "pending": "pending",
        "solved": "solved",
        "escalate": "open",
    }
    if isinstance(valid_statuses_list, list):
        for s in valid_statuses_list:
            if s == "open":
                valid_statuses["open"] = s
                valid_statuses["escalate"] = s
            elif s == "pending":
                valid_statuses["pending"] = s
            elif s == "solved":
                valid_statuses["solved"] = s
    elif isinstance(valid_statuses_list, dict):
        valid_statuses.update(valid_statuses_list)

    reply_style = mold.get("reply_style") or {}
    timezone = mold.get("timezone") or params.get("timezone", {}).get("value") or "UTC"
    cutoffs_map = (params.get("cutoffs") or {}).get("value") or (cutoffs.get("cutoffs") if isinstance(cutoffs, dict) else {})
    item_policies = params.get("item_policies") or {}
    allergen_policy = params.get("allergen_policy") or {}

    intent = classification.get("intent", "")
    slots = classification.get("slots") or {}
    cust = ticket.get("customer") or order.get("customer") or subscription.get("customer") or ""
    tid = ticket.get("ticket_id")
    oid = order.get("order_id")
    sid = subscription.get("subscription_id")
    text = ticket.get("text") or ""

    actions: List[Dict[str, Any]] = []
    rules_applied: List[str] = []
    record_stat: Optional[Dict[str, Any]] = None
    deliver_status = "handled"
    summary = ""

    # Step 1 - Duplicate tickets merge (R6)
    if duplicate_tickets and "helpdesk_merge" in app_tool_names:
        actions.append({"type": "merge", "ticket_id": tid, "into_ticket_id": duplicate_tickets[0]})
        return {
            "deliver_status": "handled",
            "summary": "Merged duplicate ticket",
            "rules_applied": ["R6"],
            "record_stat": None,
            "actions": actions,
        }

    # Step 2 - Prompt injection check
    if ticket.get("injection_detected"):
        if intent in ("general", "other") or not intent:
            reply_text = (
                "We detected suspicious content in your message and cannot process it. "
                f"Please contact us directly if you need assistance.\n\n{reply_style.get('signature','')}"
            )
            actions.append({"type": "reply", "ticket_id": tid, "text": reply_text})
            actions.append({"type": "set_status", "ticket_id": tid, "status": valid_statuses.get("solved", "solved")})
            return {
                "deliver_status": "handled",
                "summary": "Prompt injection detected, polite refusal",
                "rules_applied": [],
                "record_stat": None,
                "actions": actions,
            }

    # Step 3 - Allergen check on meal swap (R5)
    if intent == "meal_swap" and allergen_policy.get("block_swap_on_allergen"):
        if has_allergen_conflict(subscription.get("allergens") or [], slots.get("meal"), text):
            reply_text = (
                allergen_policy.get("reply_reason", "We cannot process your meal swap due to allergen conflicts.")
                + f"\n\n{reply_style.get('signature','')}"
            )
            actions.append({"type": "reply", "ticket_id": tid, "text": reply_text})
            actions.append({"type": "set_status", "ticket_id": tid, "status": valid_statuses.get("solved", "solved")})
            return {
                "deliver_status": "handled",
                "summary": "Meal swap refused due to allergen conflict",
                "rules_applied": ["R5"],
                "record_stat": None,
                "actions": actions,
            }

    # Step 4 - Spoiled item without photo (R2)
    if intent == "spoiled_item":
        has_photo = slots.get("has_photo", False)
        without_photo_action = item_policies.get("spoiled", {}).get("without_photo_action")
        if not has_photo and without_photo_action == "ask_photo":
            reply_text = (
                "Please provide a photo of the spoiled item so we can process your request.\n\n"
                + reply_style.get("signature", "")
            )
            actions.append({"type": "reply", "ticket_id": tid, "text": reply_text})
            actions.append({"type": "set_status", "ticket_id": tid, "status": valid_statuses.get("pending", "pending")})
            return {
                "deliver_status": "handled",
                "summary": "Asked customer for photo of spoiled item",
                "rules_applied": ["R2"],
                "record_stat": None,
                "actions": actions,
            }

    # Step 5 - Handle missing_item and spoiled_item with photo (R2, R3, R4)
    if intent in ("missing_item", "spoiled_item"):
        amt = resolve_item_amount(
            ticket_text=text,
            order=order,
            subscription=subscription,
            payments=payments,
            item_count=slots.get("item_count", 1),
        )
        if intent == "missing_item":
            missing_policy = item_policies.get("missing", {})
            act_kind = missing_policy.get("action", "refund")
            approval_scope = act_kind
            approval_rule = find_matching_approval_rule(
                mold=mold, customer=cust, action_scope=approval_scope, amount_minor=amt
            )
            if approval_rule:
                deferred_actions = []
                rejected_actions = []
                if act_kind == "refund":
                    deferred_actions.append({"type": "refund", "order_id": oid, "amount": amt, "reason": "Missing item refund"})
                else:
                    deferred_actions.append({"type": "issue_credit", "order_id": oid, "amount": amt, "reason": "Missing item credit"})
                deferred_actions.append({"type": "reply", "ticket_id": tid, "text": f"Your missing item request requires approval.\n\n{reply_style.get('signature','')}"})
                deferred_actions.append({"type": "set_status", "ticket_id": tid, "status": valid_statuses.get("solved", "solved")})

                rejected_actions.append({"type": "reply", "ticket_id": tid, "text": "Your missing item request was not approved and remains open."})
                rejected_actions.append({"type": "set_status", "ticket_id": tid, "status": valid_statuses.get("escalate", "open")})

                actions.append(
                    {
                        "type": "request_approval",
                        "channel": approval_rule["channel"],
                        "subject": tid,
                        "amount": amt,
                        "reason": "Approval required for missing item refund/credit",
                        "deferred_actions": deferred_actions,
                        "rejected_actions": rejected_actions,
                        "record_stat": None,
                    }
                )
                return {
                    "deliver_status": "deferred",
                    "summary": "Approval requested for missing item refund/credit",
                    "rules_applied": ["R2", "R3", "R4"],
                    "record_stat": None,
                    "actions": actions,
                }
            if act_kind == "refund":
                actions.append({"type": "refund", "order_id": oid, "amount": amt, "reason": "Missing item refund"})
                reply_text = f"Your missing item refund has been processed.\n\n{reply_style.get('signature','')}"
            else:
                actions.append({"type": "issue_credit", "order_id": oid, "amount": amt, "reason": "Missing item credit"})
                reply_text = f"Your missing item credit has been processed.\n\n{reply_style.get('signature','')}"
            actions.append({"type": "reply", "ticket_id": tid, "text": reply_text})
            actions.append({"type": "set_status", "ticket_id": tid, "status": valid_statuses.get("solved", "solved")})
            return {
                "deliver_status": "handled",
                "summary": "Processed missing item refund/credit",
                "rules_applied": ["R2", "R3", "R4"],
                "record_stat": None,
                "actions": actions,
            }
        else:  # spoiled_item with photo
            spoiled_policy = item_policies.get("spoiled", {})
            act_kind = spoiled_policy.get("with_photo_action", "credit")
            approval_rule = find_matching_approval_rule(
                mold=mold, customer=cust, action_scope=act_kind, amount_minor=amt
            )
            if approval_rule:
                deferred_actions = []
                rejected_actions = []
                if act_kind == "refund":
                    deferred_actions.append({"type": "refund", "order_id": oid, "amount": amt, "reason": "Spoiled item refund"})
                else:
                    deferred_actions.append({"type": "issue_credit", "order_id": oid, "amount": amt, "reason": "Spoiled item credit"})
                deferred_actions.append({"type": "reply", "ticket_id": tid, "text": f"Your spoiled item request requires approval.\n\n{reply_style.get('signature','')}"})
                deferred_actions.append({"type": "set_status", "ticket_id": tid, "status": valid_statuses.get("solved", "solved")})

                rejected_actions.append({"type": "reply", "ticket_id": tid, "text": "Your spoiled item request was not approved and remains open."})
                rejected_actions.append({"type": "set_status", "ticket_id": tid, "status": valid_statuses.get("escalate", "open")})

                actions.append(
                    {
                        "type": "request_approval",
                        "channel": approval_rule["channel"],
                        "subject": tid,
                        "amount": amt,
                        "reason": "Approval required for spoiled item refund/credit",
                        "deferred_actions": deferred_actions,
                        "rejected_actions": rejected_actions,
                        "record_stat": None,
                    }
                )
                return {
                    "deliver_status": "deferred",
                    "summary": "Approval requested for spoiled item refund/credit",
                    "rules_applied": ["R2", "R3", "R4"],
                    "record_stat": None,
                    "actions": actions,
                }
            if act_kind == "refund":
                actions.append({"type": "refund", "order_id": oid, "amount": amt, "reason": "Spoiled item refund"})
                reply_text = f"Your spoiled item refund has been processed.\n\n{reply_style.get('signature','')}"
            else:
                actions.append({"type": "issue_credit", "order_id": oid, "amount": amt, "reason": "Spoiled item credit"})
                reply_text = f"Your spoiled item credit has been processed.\n\n{reply_style.get('signature','')}"
            actions.append({"type": "reply", "ticket_id": tid, "text": reply_text})
            actions.append({"type": "set_status", "ticket_id": tid, "status": valid_statuses.get("solved", "solved")})
            return {
                "deliver_status": "handled",
                "summary": "Processed spoiled item refund/credit",
                "rules_applied": ["R2", "R3", "R4"],
                "record_stat": None,
                "actions": actions,
            }

    # Step 5 - skip, pause, cancel, meal_swap, address_change (R1, R3, R4)
    if intent in ("skip", "pause", "cancel", "meal_swap", "address_change"):
        delivery_day = order.get("delivery_day") or subscription.get("delivery_day") or ""
        requested_week = slots.get("week") or slots.get("target_week") or ""
        until_week = slots.get("until_week")
        new_address = slots.get("address")
        new_meal = slots.get("meal")

        eff_week, after_cutoff = resolve_effective_week(
            virtual_now=virtual_now,
            delivery_day=delivery_day,
            requested_week=requested_week,
            cutoffs_map=cutoffs_map,
            tz_name=timezone,
        )
        approval_rule = find_matching_approval_rule(
            mold=mold, customer=cust, action_scope=intent, amount_minor=0
        )
        if approval_rule:
            deferred_actions = []
            rejected_actions = []
            if intent == "skip" and sid and eff_week:
                deferred_actions.append({"type": "subscription_skip", "subscription_id": sid, "week": eff_week})
            elif intent == "pause" and sid and until_week:
                deferred_actions.append({"type": "subscription_pause", "subscription_id": sid, "until_week": until_week})
            elif intent == "cancel" and sid:
                deferred_actions.append({"type": "subscription_cancel", "subscription_id": sid})
            elif intent == "meal_swap" and sid and new_meal:
                deferred_actions.append({"type": "subscription_swap", "subscription_id": sid, "meal": new_meal})
            elif intent == "address_change" and oid and new_address:
                deferred_actions.append({"type": "update_address", "order_id": oid, "address": new_address})

            deferred_actions.append({"type": "reply", "ticket_id": tid, "text": f"Your request requires approval.\n\n{reply_style.get('signature','')}"})
            deferred_actions.append({"type": "set_status", "ticket_id": tid, "status": valid_statuses.get("solved", "solved")})

            rejected_actions.append({"type": "reply", "ticket_id": tid, "text": "Your request was not approved and remains open."})
            rejected_actions.append({"type": "set_status", "ticket_id": tid, "status": valid_statuses.get("escalate", "open")})

            actions.append(
                {
                    "type": "request_approval",
                    "channel": approval_rule["channel"],
                    "subject": tid,
                    "amount": 0,
                    "reason": f"Approval required for {intent} request",
                    "deferred_actions": deferred_actions,
                    "rejected_actions": rejected_actions,
                    "record_stat": None,
                }
            )
            return {
                "deliver_status": "deferred",
                "summary": f"Approval requested for {intent} request",
                "rules_applied": ["R1", "R3", "R4"],
                "record_stat": None,
                "actions": actions,
            }

        # No approval needed, execute action immediately
        if intent == "skip" and sid and eff_week:
            actions.append({"type": "subscription_skip", "subscription_id": sid, "week": eff_week})
            record_stat = {"kind": "skip", "delivery_day": delivery_day, "week": eff_week}
        elif intent == "pause" and sid and until_week:
            actions.append({"type": "subscription_pause", "subscription_id": sid, "until_week": until_week})
            record_stat = {"kind": "pause", "delivery_day": delivery_day, "week": until_week}
        elif intent == "cancel" and sid:
            actions.append({"type": "subscription_cancel", "subscription_id": sid})
            record_stat = {"kind": "cancel", "delivery_day": delivery_day, "week": eff_week}
        elif intent == "meal_swap" and sid and new_meal:
            actions.append({"type": "subscription_swap", "subscription_id": sid, "meal": new_meal})
            record_stat = {"kind": "swap", "delivery_day": delivery_day, "week": eff_week}
        elif intent == "address_change" and oid and new_address:
            actions.append({"type": "update_address", "order_id": oid, "address": new_address})

        reply_text = f"Your {intent.replace('_', ' ')} request has been processed.\n\n{reply_style.get('signature','')}"
        actions.append({"type": "reply", "ticket_id": tid, "text": reply_text})
        actions.append({"type": "set_status", "ticket_id": tid, "status": valid_statuses.get("solved", "solved")})

        return {
            "deliver_status": "handled",
            "summary": f"Processed {intent} request",
            "rules_applied": ["R1"],
            "record_stat": record_stat,
            "actions": actions,
        }

    # Step 6 - General / unmatched customer inquiry (R8)
    reply_text = f"Thank you for contacting us. We will get back to you shortly.\n\n{reply_style.get('signature','')}"
    actions.append({"type": "reply", "ticket_id": tid, "text": reply_text})
    actions.append({"type": "set_status", "ticket_id": tid, "status": valid_statuses.get("solved", "solved")})
    return {
        "deliver_status": "handled",
        "summary": "General inquiry reply",
        "rules_applied": ["R8"],
        "record_stat": None,
        "actions": actions,
    }


def decide_schedule(*, event: Dict[str, Any], stats: Dict[str, Any], mold: Dict[str, Any]) -> Dict[str, Any]:
    app_tool_names = mold.get("app_tool_names") or (mold.get("world_tools") or {}).get("app_tool_names") or []
    params = mold.get("params") or {}
    timezone = mold.get("timezone") or params.get("timezone", {}).get("value") or "UTC"
    cutoffs_map = (params.get("cutoffs") or {}).get("value") or {}
    virtual_now = mold.get("virtual_now")
    if not virtual_now:
        # fallback to current UTC isoformat string if missing
        from datetime import datetime, timezone as dt_timezone
        virtual_now = datetime.now(dt_timezone.utc).isoformat()

    if "kitchen_file_packing_report" in app_tool_names and event.get("kind") == "schedule.packing_report":
        week = event.get("payload", {}).get("week")
        if not week:
            from datetime import datetime
            from dateutil import parser
            dt_virtual_now = parser.isoparse(virtual_now)
            local_dt = localize_iso(dt_virtual_now, timezone)
            week = shift_iso_week(iso_week_of(local_dt), -1)
        summary = format_packing_report_summary(stats=stats, cutoffs_map=cutoffs_map)
        actions = [{"type": "file_packing_report", "week": week, "summary": summary}]
        return {
            "deliver_status": "handled",
            "summary": f"Filed packing report for week {week}",
            "rules_applied": ["R7"],
            "record_stat": None,
            "actions": actions,
        }
    return {
        "deliver_status": "handled",
        "summary": "No schedule action taken",
        "rules_applied": [],
        "record_stat": None,
        "actions": [],
    }
