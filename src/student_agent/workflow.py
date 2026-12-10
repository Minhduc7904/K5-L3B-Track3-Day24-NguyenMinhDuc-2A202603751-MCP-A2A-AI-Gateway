"""Day 24 multi-agent complaint investigation (rules only, evidence first).

Flow of one case (every arrow is a trace event):

    coordinator --task_assigned--> order-agent     get_order, get_order_items
                --task_assigned--> payment-agent   get_payments
                --task_assigned--> refund-agent    get_refunds
                --task_assigned--> shipment-agent  get_shipment
                --task_assigned--> policy-agent    get_policy(topic)
    each specialist --tool_result_consumed--> --handoff--> coordinator
    coordinator drafts the output --task_assigned--> verifier --verification_completed-->

The customer message is only used to pick which specialists to ask; every conclusion
(issue, amount, responsible party) comes from MCP evidence and the policy text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .resilience import ResilientGateway
from .trace import TraceWriter

MONEY_TOLERANCE = 0.01
ORDER_ID_RE = re.compile(r"\b[0-9a-f]{32}\b")

# Confidence levels. They are deliberately coarse: the decision rules are deterministic,
# so confidence only expresses how complete the evidence is.
CONF_STRONG = 0.95  # all required evidence present, rule applies unambiguously
CONF_CONFLICT = 0.85  # rule applies but two sources disagreed (resolved by policy)
CONF_CLAIM_REJECTED = 0.9  # evidence contradicts the customer
CONF_INSUFFICIENT = 0.3  # order does not exist / required evidence missing
CONF_DEGRADED = 0.2  # a tool stayed unreachable or the verifier failed


# --------------------------------------------------------------------------- helpers


def _ts(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("T", " ").replace("Z", ""))


def _money(value: float) -> float:
    return round(value + 0.0, 2)


def classify_intent(message: str) -> str:
    """Coarse intent of the complaint, used only for routing (never as a fact)."""
    text = message.lower()
    if "refund" in text and ("canceled" in text or "cancelled" in text) and (
        "haven't received" in text or "where is" in text or "still" in text and "refund" in text
    ) and "charged" not in text:
        return "refund"
    if "never received" in text:
        return "not_received"
    if any(k in text for k in ("late", "after the promised", "delay")):
        return "late"
    if "unavailable" in text or "out of stock" in text:
        return "unavailable"
    if "canceled" in text or "cancelled" in text:
        return "canceled"
    if any(k in text for k in ("twice", "same charge", "double charge", "more than one charge",
                               "several payments")):
        return "multi_charge"
    if any(k in text for k in ("more than the price", "does not match", "overcharg")):
        return "overcharge"
    if any(k in text for k in ("charge", "payment", "paid", "amount")):
        return "payment"
    return "unknown"


@dataclass
class CaseContext:
    """Everything the coordinator learns about one case. Never shared across cases."""

    case_id: str
    gateway: ResilientGateway
    trace: TraceWriter
    received: list[str] = field(default_factory=list)  # every ref obtained in this case
    cited: list[str] = field(default_factory=list)  # refs that support the conclusion
    missing: list[str] = field(default_factory=list)  # tools that stayed unreachable

    # ---- trace helpers (observable events only, no reasoning text) ----
    intent: str = "unknown"

    def assign(self, agent: str, code: str) -> None:
        self.trace.emit(case_id=self.case_id, event_type="task_assigned", actor="coordinator",
                        target=agent, decision_code=code, attributes={"intent": self.intent})

    def handoff(self, agent: str, code: str, refs: list[str] | None = None) -> None:
        self.trace.emit(case_id=self.case_id, event_type="handoff", actor=agent,
                        target="coordinator", decision_code=code, evidence_refs=refs or None)

    async def fetch(self, agent: str, tool: str, **args: str) -> dict[str, Any] | None:
        """Call one MCP tool through the resilient gateway; None if it stayed unreachable."""
        outcome = await self.gateway.try_call(tool, case_id=self.case_id, **args)
        if not outcome.ok or outcome.evidence is None:
            # Reported by the specialist's handoff code (..._UNREACHABLE); no guessed data.
            self.missing.append(f"{tool}:{outcome.error_kind or 'unknown'}")
            return None
        evidence = outcome.evidence
        ref = evidence["evidence_ref"]
        if ref not in self.received:
            self.received.append(ref)
        self.trace.emit(case_id=self.case_id, event_type="tool_result_consumed", actor=agent,
                        tool_name=tool, evidence_refs=[ref])
        return evidence

    def cite(self, *evidences: dict[str, Any] | None) -> None:
        for ev in evidences:
            if ev is not None and ev["evidence_ref"] not in self.cited:
                self.cited.append(ev["evidence_ref"])


@dataclass
class Draft:
    primary_issue: str
    case_status: str
    confidence: float
    causes: list[str]
    parties: list[dict[str, Any]]
    refund_lines: list[dict[str, Any]] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    order_ids: list[str] = field(default_factory=list)
    item_ids: list[str] = field(default_factory=list)
    seller_ids: list[str] = field(default_factory=list)
    payment_refs: list[str] = field(default_factory=list)
    shipment_ids: list[str] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)


# --------------------------------------------------------------------------- specialists


async def order_agent(ctx: CaseContext, order_id: str, *, want_items: bool) -> dict[str, Any]:
    ctx.assign("order-agent", "LOOKUP_ORDER")
    order = await ctx.fetch("order-agent", "get_order", order_id=order_id)
    items = None
    if order is not None and order["data"].get("found", True) and want_items:
        items = await ctx.fetch("order-agent", "get_order_items", order_id=order_id)
    if order is None:
        code = "ORDER_UNREACHABLE"
    elif not order["data"].get("found", True):
        code = "ORDER_NOT_FOUND"
    else:
        code = f"ORDER_{str(order['data'].get('order_status', 'unknown')).upper()}"
    ctx.handoff("order-agent", code)
    return {"order": order, "items": items}


async def payment_agent(ctx: CaseContext, order_id: str,
                        items: dict[str, Any] | None) -> dict[str, Any]:
    ctx.assign("payment-agent", "CHECK_PAYMENTS")
    ev = await ctx.fetch("payment-agent", "get_payments", order_id=order_id)
    result: dict[str, Any] = {"evidence": ev, "finding": "UNREACHABLE"}
    if ev is None:
        ctx.handoff("payment-agent", "PAYMENTS_UNREACHABLE")
        return result
    payments = [p for p in ev["data"].get("payments", []) if p.get("status") == "captured"]
    captured = _money(sum(p["payment_value"] for p in payments))
    result.update(payments=payments, captured=captured)

    # duplicate capture: same authorization_id and same amount, captured more than once
    seen: dict[tuple[str, float], dict[str, Any]] = {}
    duplicates: list[dict[str, Any]] = []
    for p in payments:
        key = (p["authorization_id"], _money(p["payment_value"]))
        if key in seen:
            duplicates.append(p)
        else:
            seen[key] = p
    result["duplicates"] = duplicates

    expected = None
    if items is not None and items["data"].get("found", True):
        lines = items["data"].get("items", [])
        if lines:
            expected = _money(sum(i["price"] + i["freight_value"] for i in lines))
    result["expected"] = expected

    if not payments:
        finding = "NO_CAPTURE"
    elif duplicates:
        finding = "DUPLICATE_CAPTURE"
    elif expected is None:
        finding = "CAPTURED"
    elif captured - expected > MONEY_TOLERANCE:
        finding = "OVERCHARGE"
    elif abs(captured - expected) <= MONEY_TOLERANCE:
        finding = "SPLIT_VALID" if len(payments) > 1 else "SINGLE_VALID"
    else:
        finding = "UNDERCHARGE"
    result["finding"] = finding
    ctx.handoff("payment-agent", finding)
    return result


async def refund_agent(ctx: CaseContext, order_id: str, received_at: datetime | None) -> dict:
    ctx.assign("refund-agent", "CHECK_REFUNDS")
    ev = await ctx.fetch("refund-agent", "get_refunds", order_id=order_id)
    result: dict[str, Any] = {"evidence": ev, "finding": "UNREACHABLE", "refund": None}
    if ev is None:
        ctx.handoff("refund-agent", "REFUNDS_UNREACHABLE")
        return result
    refunds = ev["data"].get("refunds", [])
    failed = [r for r in refunds if r.get("status") == "failed"]
    pending = [r for r in refunds if r.get("status") == "pending"]
    if failed:
        result.update(finding="REFUND_FAILED", refund=failed[0])
    elif pending:
        r = pending[0]
        expected_by = _ts(r.get("expected_by"))
        within = expected_by is None or received_at is None or received_at <= expected_by
        result.update(finding="REFUND_PENDING_WITHIN_SLA" if within else "REFUND_PENDING_OVERDUE",
                      refund=r)
    elif refunds:
        result.update(finding="REFUND_" + str(refunds[0].get("status", "other")).upper(),
                      refund=refunds[0])
    else:
        result["finding"] = "NO_REFUND"
    ctx.handoff("refund-agent", result["finding"])
    return result


async def shipment_agent(ctx: CaseContext, order_id: str, order: dict[str, Any],
                         items: dict[str, Any] | None) -> dict[str, Any]:
    ctx.assign("shipment-agent", "CHECK_SHIPMENT")
    ev = await ctx.fetch("shipment-agent", "get_shipment", order_id=order_id)
    result: dict[str, Any] = {"evidence": ev, "finding": "UNREACHABLE", "conflicts": []}
    if ev is None:
        ctx.handoff("shipment-agent", "SHIPMENT_UNREACHABLE")
        return result
    ship = ev["data"]
    if not ship.get("found", True):
        result["finding"] = "SHIPMENT_NOT_FOUND"
        ctx.handoff("shipment-agent", result["finding"])
        return result
    o = order["data"]
    # Source conflicts between the order record and carrier tracking.
    pairs = [("delivered_at", "order_delivered_customer_date", "delivered_at"),
             ("handed_to_carrier_at", "order_delivered_carrier_date", "handed_to_carrier_at"),
             ("estimated_delivery_date", "order_estimated_delivery_date",
              "estimated_delivery_date")]
    for name, order_field, ship_field in pairs:
        a, b = o.get(order_field), ship.get(ship_field)
        if a and b and _ts(a) != _ts(b):
            result["conflicts"].append(name)

    delivered = _ts(ship.get("delivered_at"))
    estimated = _ts(ship.get("estimated_delivery_date") or o.get("order_estimated_delivery_date"))
    handed = _ts(ship.get("handed_to_carrier_at"))
    item_lines = items["data"].get("items", []) if items is not None else []
    limits = [_ts(i["shipping_limit_date"]) for i in item_lines if i.get("shipping_limit_date")]
    latest_limit = max(limits) if limits else _ts(ship.get("shipping_limit_date"))
    result.update(shipment=ship, delivered=delivered, estimated=estimated, handed=handed,
                  latest_limit=latest_limit)
    if delivered is None:
        result["finding"] = "NOT_DELIVERED"
    elif estimated is not None and delivered.date() > estimated.date():
        result["late_days"] = (delivered.date() - estimated.date()).days
        if handed is not None and latest_limit is not None and handed > latest_limit:
            result["finding"] = "LATE_SELLER_HANDOVER"
        else:
            result["finding"] = "LATE_IN_TRANSIT"
    else:
        result["finding"] = "ON_TIME"
    ctx.handoff("shipment-agent", result["finding"])
    return result


async def policy_agent(ctx: CaseContext, topic: str, decision: str) -> dict[str, Any] | None:
    ctx.assign("policy-agent", f"LOOKUP_POLICY_{topic.upper()}")
    ev = await ctx.fetch("policy-agent", "get_policy", topic=topic)
    if ev is not None:
        ctx.trace.emit(case_id=ctx.case_id, event_type="policy_decided", actor="policy-agent",
                       decision_code=decision, evidence_refs=[ev["evidence_ref"]])
    ctx.handoff("policy-agent", f"POLICY_{topic.upper()}" if ev else "POLICY_UNREACHABLE")
    return ev


# --------------------------------------------------------------------------- coordinator


def _item_entities(draft: Draft, items: dict[str, Any] | None) -> None:
    if items is None:
        return
    for line in items["data"].get("items", []):
        if line.get("item_id") and line["item_id"] not in draft.item_ids:
            draft.item_ids.append(line["item_id"])
        if line.get("seller_id") and line["seller_id"] not in draft.seller_ids:
            draft.seller_ids.append(line["seller_id"])


def _insufficient(ctx: CaseContext, order_id: str | None, cause: str,
                  confidence: float = CONF_INSUFFICIENT) -> Draft:
    return Draft("insufficient_evidence", "needs_investigation", confidence, [cause],
                 [{"party_type": "unknown", "party_id": None}],
                 actions=["ESCALATE_TO_MANUAL_REVIEW", "REQUEST_CUSTOMER_DETAILS"])


async def _canceled_or_unavailable(ctx: CaseContext, case: dict, order_id: str,
                                   order: dict, status: str) -> Draft:
    unavailable = status == "unavailable"
    received_at = _ts(case.get("received_at"))
    items = None
    if unavailable:
        # unavailable orders: items are part of the evidence (often an empty list)
        ctx.assign("order-agent", "LOOKUP_ITEMS")
        items = await ctx.fetch("order-agent", "get_order_items", order_id=order_id)
        ctx.handoff("order-agent", "ITEMS_EMPTY" if items and not items["data"].get("items")
                    else "ITEMS_FOUND")
    refund = await refund_agent(ctx, order_id, received_at)
    if refund["finding"] in ("REFUND_FAILED", "REFUND_PENDING_WITHIN_SLA",
                             "REFUND_PENDING_OVERDUE"):
        r = refund["refund"]
        sla = await policy_agent(ctx, "refund_sla", refund["finding"])
        if sla is None:
            ctx.cite(order, refund["evidence"])
            return _insufficient(ctx, order_id, "POLICY_UNREACHABLE", CONF_DEGRADED)
        ctx.cite(order, refund["evidence"], sla)
        draft_refs = [r["payment_reference"]] if r.get("payment_reference") else []
        if refund["finding"] == "REFUND_FAILED":
            amount = _money(r["amount"])
            return Draft("refund_failed", "action_required", CONF_STRONG,
                         ["REFUND_FAILED_AT_PAYMENT_PROVIDER",
                          f"REFUND_FAILURE_{str(r.get('failure_reason') or 'unknown').upper()}"],
                         [{"party_type": "payment_provider", "party_id": None}],
                         refund_lines=[{"reason_code": "REFUND_REISSUE", "amount_brl": amount,
                                        "entity_id": r["refund_id"]}],
                         actions=["REISSUE_REFUND", "NOTIFY_CUSTOMER"],
                         order_ids=[order_id], payment_refs=draft_refs)
        if refund["finding"] == "REFUND_PENDING_WITHIN_SLA":
            return Draft("refund_pending", "no_action", CONF_STRONG,
                         ["REFUND_PROCESSING_WITHIN_SLA"],
                         [{"party_type": "payment_provider", "party_id": None}],
                         actions=["INFORM_CUSTOMER_EXPECTED_REFUND_DATE"],
                         order_ids=[order_id], payment_refs=draft_refs)
        # pending past expected_by: still pending, but it needs a person to chase it
        return Draft("refund_pending", "needs_investigation", 0.6, ["REFUND_PENDING_PAST_SLA"],
                     [{"party_type": "payment_provider", "party_id": None}],
                     actions=["ESCALATE_REFUND_TO_PAYMENT_PROVIDER"],
                     order_ids=[order_id], payment_refs=draft_refs)

    payment = await payment_agent(ctx, order_id, None)
    if payment["evidence"] is None or refund["evidence"] is None:
        ctx.cite(order)
        return _insufficient(ctx, order_id, "PAYMENT_OR_REFUND_UNREACHABLE", CONF_DEGRADED)
    if payment["finding"] == "NO_CAPTURE":
        ctx.cite(order, payment["evidence"])
        return Draft("unsupported_claim", "no_action", CONF_CLAIM_REJECTED,
                     ["NO_CAPTURED_PAYMENT"], [],
                     actions=["INFORM_CUSTOMER_NO_CHARGE_FOUND"], order_ids=[order_id])
    policy = await policy_agent(ctx, "refund", "REFUND_FULL_CAPTURED_AMOUNT")
    if policy is None:
        ctx.cite(order, payment["evidence"])
        return _insufficient(ctx, order_id, "POLICY_UNREACHABLE", CONF_DEGRADED)
    amount = payment["captured"]
    issue = "unavailable_order_paid" if unavailable else "canceled_order_paid"
    cause = "ITEM_UNAVAILABLE_AFTER_PAYMENT" if unavailable else "ORDER_CANCELED_AFTER_PAYMENT"
    ctx.cite(order, items if unavailable else None, payment["evidence"], policy)
    draft = Draft(issue, "action_required", CONF_STRONG, [cause, "PAYMENT_CAPTURED_NOT_REFUNDED"],
                  [], refund_lines=[{"reason_code": "FULL_REFUND_CAPTURED_AMOUNT",
                                     "amount_brl": amount, "entity_id": order_id}],
                  actions=["REFUND_FULL_CAPTURED_AMOUNT", "NOTIFY_CUSTOMER"],
                  order_ids=[order_id],
                  payment_refs=[p["payment_reference"] for p in payment["payments"]])
    _item_entities(draft, items)
    if unavailable and draft.seller_ids:
        draft.parties = [{"party_type": "seller", "party_id": s} for s in draft.seller_ids]
    else:
        draft.parties = [{"party_type": "platform", "party_id": None}]
    return draft


async def _delivery(ctx: CaseContext, order_id: str, order: dict, items: dict | None,
                    intent: str) -> Draft:
    ship = await shipment_agent(ctx, order_id, order, items)
    if ship["evidence"] is None or items is None:
        ctx.cite(order)
        return _insufficient(ctx, order_id, "SHIPMENT_OR_ITEMS_UNREACHABLE", CONF_DEGRADED)
    if ship["finding"] in ("SHIPMENT_NOT_FOUND", "NOT_DELIVERED"):
        ctx.cite(order, ship["evidence"])
        return _insufficient(ctx, order_id, "NO_DELIVERY_RECORD")

    conflicts: list[dict[str, Any]] = []
    confidence = CONF_STRONG
    if ship["conflicts"]:
        src = await policy_agent(ctx, "data_sources", "CARRIER_TRACKING_AUTHORITATIVE")
        if src is not None:
            ctx.cite(src)
            for name in ship["conflicts"]:
                conflicts.append({"field": name, "sources": ["order", "shipment"],
                                  "selected_source": "shipment",
                                  "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE"})
        else:
            for name in ship["conflicts"]:
                conflicts.append({"field": name, "sources": ["order", "shipment"],
                                  "selected_source": None,
                                  "resolution_code": "UNRESOLVED_POLICY_UNREACHABLE"})
        confidence = CONF_CONFLICT

    policy = await policy_agent(ctx, "late_delivery", ship["finding"])
    if policy is None:
        ctx.cite(order, ship["evidence"])
        return _insufficient(ctx, order_id, "POLICY_UNREACHABLE", CONF_DEGRADED)
    shipment = ship["shipment"]
    if ship["finding"] == "ON_TIME":
        ctx.cite(order, ship["evidence"], policy)
        cause = "DELIVERED_BEFORE_CLAIMED" if intent == "not_received" else "DELIVERED_ON_TIME"
        draft = Draft("unsupported_claim", "no_action",
                      min(confidence, CONF_CLAIM_REJECTED), [cause], [],
                      actions=["INFORM_CUSTOMER_DELIVERY_RECORD"], order_ids=[order_id],
                      shipment_ids=[shipment["shipment_id"]], conflicts=conflicts)
        return draft

    ctx.cite(order, items, ship["evidence"], policy)
    freight = _money(sum(i["freight_value"] for i in items["data"].get("items", [])))
    draft = Draft("", "action_required", confidence, [], [],
                  refund_lines=[{"reason_code": "LATE_DELIVERY_FREIGHT_REFUND",
                                 "amount_brl": freight, "entity_id": order_id}],
                  actions=["REFUND_FREIGHT", "NOTIFY_CUSTOMER"], order_ids=[order_id],
                  shipment_ids=[shipment["shipment_id"]], conflicts=conflicts)
    _item_entities(draft, items)
    if ship["finding"] == "LATE_SELLER_HANDOVER":
        draft.primary_issue = "late_delivery_seller"
        draft.causes = ["SELLER_HANDED_TO_CARRIER_AFTER_SHIPPING_LIMIT", "LATE_DELIVERY"]
        # Only sellers whose own shipping limit passed before the carrier handover.
        handed = ship["handed"]
        late_sellers = list(dict.fromkeys(
            i["seller_id"] for i in items["data"].get("items", [])
            if i.get("seller_id") and _ts(i.get("shipping_limit_date")) is not None
            and handed > _ts(i["shipping_limit_date"])))
        draft.parties = [{"party_type": "seller", "party_id": s}
                         for s in (late_sellers or draft.seller_ids)]
        draft.actions.append("FLAG_SELLER_SLA_BREACH")
    else:
        draft.primary_issue = "late_delivery_logistics"
        draft.causes = ["CARRIER_TRANSIT_DELAY", "LATE_DELIVERY"]
        draft.parties = [{"party_type": "logistics_provider",
                          "party_id": shipment.get("carrier_id")}]
        draft.actions.append("FLAG_CARRIER_SLA_BREACH")
    return draft


async def _payments(ctx: CaseContext, order_id: str, order: dict, items: dict | None) -> Draft:
    payment = await payment_agent(ctx, order_id, items)
    if payment["evidence"] is None or items is None:
        ctx.cite(order)
        return _insufficient(ctx, order_id, "PAYMENTS_OR_ITEMS_UNREACHABLE", CONF_DEGRADED)
    finding = payment["finding"]
    pay_refs = [p["payment_reference"] for p in payment.get("payments", [])]
    if finding in ("NO_CAPTURE", "SINGLE_VALID", "CAPTURED", "UNDERCHARGE"):
        ctx.cite(order, items, payment["evidence"])
        return Draft("unsupported_claim", "no_action", CONF_CLAIM_REJECTED,
                     ["CAPTURED_AMOUNT_MATCHES_ORDER_TOTAL"], [],
                     actions=["INFORM_CUSTOMER_PAYMENT_RECORD"], order_ids=[order_id],
                     payment_refs=pay_refs)
    policy = await policy_agent(ctx, "payments", finding)
    if policy is None:
        ctx.cite(order, payment["evidence"])
        return _insufficient(ctx, order_id, "POLICY_UNREACHABLE", CONF_DEGRADED)
    if finding == "DUPLICATE_CAPTURE":
        ctx.cite(order, payment["evidence"], policy)
        dups = payment["duplicates"]
        lines = [{"reason_code": "DUPLICATE_CAPTURE_REFUND",
                  "amount_brl": _money(p["payment_value"]),
                  "entity_id": p["payment_reference"]} for p in dups]
        return Draft("duplicate_charge", "action_required", CONF_STRONG,
                     ["DUPLICATE_CAPTURE_SAME_AUTHORIZATION"],
                     [{"party_type": "payment_provider", "party_id": None}],
                     refund_lines=lines, actions=["REFUND_DUPLICATE_CAPTURE", "NOTIFY_CUSTOMER"],
                     order_ids=[order_id], payment_refs=pay_refs)
    if finding == "OVERCHARGE":
        ctx.cite(order, items, payment["evidence"], policy)
        diff = _money(payment["captured"] - payment["expected"])
        entity = pay_refs[0] if len(pay_refs) == 1 else order_id
        return Draft("payment_mismatch", "action_required", CONF_STRONG,
                     ["CAPTURED_TOTAL_ABOVE_ORDER_TOTAL"],
                     [{"party_type": "platform", "party_id": None}],
                     refund_lines=[{"reason_code": "OVERCHARGE_DIFFERENCE_REFUND",
                                    "amount_brl": diff, "entity_id": entity}],
                     actions=["REFUND_OVERCHARGE_DIFFERENCE", "NOTIFY_CUSTOMER"],
                     order_ids=[order_id], payment_refs=pay_refs)
    # SPLIT_VALID: several captures whose sum equals items price + freight
    ctx.cite(order, items, payment["evidence"], policy)
    return Draft("valid_split_payment", "no_action", CONF_STRONG,
                 ["SPLIT_PAYMENT_SUM_EQUALS_ORDER_TOTAL"], [],
                 actions=["INFORM_CUSTOMER_SPLIT_PAYMENT"], order_ids=[order_id],
                 payment_refs=pay_refs)


# --------------------------------------------------------------------------- verifier


def verify(ctx: CaseContext, output: dict[str, Any]) -> list[str]:
    """Return a list of failed invariant codes (empty = PASS). Never calls tools."""
    problems: list[str] = []
    fin = output["financial_resolution"]
    lines_total = _money(sum(line["amount_brl"] for line in fin["refund_lines"]))
    if abs(lines_total - fin["recommended_refund_brl"]) > 0.005:
        problems.append("REFUND_LINES_SUM_MISMATCH")
    status = output["assessment"]["case_status"]
    if status == "no_action" and fin["recommended_refund_brl"] > 0:
        problems.append("NO_ACTION_WITH_REFUND")
    if status == "action_required" and not output["resolution_actions"]:
        problems.append("ACTION_REQUIRED_WITHOUT_ACTION")
    if not output["evidence_refs"]:
        problems.append("NO_EVIDENCE_CITED")
    if any(ref not in ctx.received for ref in output["evidence_refs"]):
        problems.append("REF_NOT_RECEIVED_IN_CASE")
    issue = output["assessment"]["primary_issue"]
    conf = output["assessment"]["confidence"]
    if issue == "insufficient_evidence" and (conf > 0.5 or fin["recommended_refund_brl"] > 0):
        problems.append("INSUFFICIENT_EVIDENCE_TOO_CONFIDENT")
    if not 0 <= conf <= 1:
        problems.append("CONFIDENCE_OUT_OF_RANGE")
    sellers = set(output["affected_entities"]["seller_ids"])
    for party in output["root_cause_analysis"]["responsible_parties"]:
        if party["party_type"] == "seller" and party["party_id"] not in sellers:
            problems.append("SELLER_NOT_IN_EVIDENCE")
    if len(set(output["resolution_actions"])) != len(output["resolution_actions"]):
        problems.append("DUPLICATE_ACTIONS")
    return problems


def build_output(case_id: str, draft: Draft, refs: list[str]) -> dict[str, Any]:
    lines = [dict(line, amount_brl=_money(line["amount_brl"])) for line in draft.refund_lines]
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": case_id,
        "assessment": {"primary_issue": draft.primary_issue, "case_status": draft.case_status,
                       "confidence": draft.confidence},
        "affected_entities": {
            "order_ids": list(dict.fromkeys(draft.order_ids)),
            "item_ids": list(dict.fromkeys(draft.item_ids)),
            "seller_ids": list(dict.fromkeys(draft.seller_ids)),
            "payment_references": list(dict.fromkeys(draft.payment_refs)),
            "shipment_ids": list(dict.fromkeys(draft.shipment_ids)),
        },
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": c, "rank": i + 1}
                              for i, c in enumerate(draft.causes[:5])],
            "responsible_parties": draft.parties[:5],
        },
        "evidence_refs": refs[:30],
        "data_conflicts": draft.conflicts[:5],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": _money(sum(line["amount_brl"] for line in lines)),
            "refund_lines": lines,
        },
        "resolution_actions": list(dict.fromkeys(draft.actions))[:8],
    }


# --------------------------------------------------------------------------- entry point


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Coordinator: route the complaint to specialists, merge, verify, return the output."""
    cid = case["case_id"]
    ctx = CaseContext(cid, gateway, trace)
    message = case.get("customer_message", "")
    intent = classify_intent(message)
    order_ids = list(case.get("referenced_order_ids") or [])
    if not order_ids:
        order_ids = ORDER_ID_RE.findall(message)[:1]
    ctx.intent = intent

    if not order_ids:
        draft = _insufficient(ctx, None, "NO_ORDER_REFERENCED")
    else:
        order_id = order_ids[0]
        # Items are needed for totals (payments) and shipping limits (delivery).
        want_items = intent not in ("refund", "canceled", "unavailable")
        found = await order_agent(ctx, order_id, want_items=want_items)
        order, items = found["order"], found["items"]
        if order is None:
            draft = _insufficient(ctx, order_id, "ORDER_SOURCE_UNREACHABLE", CONF_DEGRADED)
        elif not order["data"].get("found", True):
            ctx.cite(order)  # evidence of absence
            draft = _insufficient(ctx, order_id, "ORDER_NOT_FOUND")
        else:
            status = str(order["data"].get("order_status", ""))
            if status in ("canceled", "unavailable"):
                draft = await _canceled_or_unavailable(ctx, case, order_id, order, status)
            elif intent in ("multi_charge", "overcharge", "payment"):
                draft = await _payments(ctx, order_id, order, items)
            elif intent in ("late", "not_received"):
                draft = await _delivery(ctx, order_id, order, items, intent)
            else:
                # Unclear complaint on a live order: check money first, then delivery.
                if items is None:
                    ctx.assign("order-agent", "LOOKUP_ITEMS")
                    items = await ctx.fetch("order-agent", "get_order_items", order_id=order_id)
                    ctx.handoff("order-agent", "ITEMS_FOUND" if items else "ITEMS_UNREACHABLE")
                draft = await _payments(ctx, order_id, order, items)
                if draft.primary_issue == "unsupported_claim":
                    ctx.cited.clear()
                    draft = await _delivery(ctx, order_id, order, items, intent)

    output = build_output(cid, draft, ctx.cited)

    ctx.assign("verifier", "VERIFY_DRAFT")
    problems = verify(ctx, output)
    if problems:
        # Downgrade, never "repair": keep only evidence that was really received.
        downgraded = _insufficient(ctx, None, problems[0], CONF_DEGRADED)
        downgraded.order_ids = draft.order_ids
        output = build_output(cid, downgraded, [r for r in ctx.cited if r in ctx.received])
        decision = "DOWNGRADED_" + problems[0]
    else:
        decision = "PASS"
    trace.emit(case_id=cid, event_type="verification_completed", actor="verifier",
               decision_code=decision[:80], evidence_refs=output["evidence_refs"] or None,
               attributes={"primary_issue": output["assessment"]["primary_issue"],
                           "missing_tools": len(ctx.missing)})
    return output
