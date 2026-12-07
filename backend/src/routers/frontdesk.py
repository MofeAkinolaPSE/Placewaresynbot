"""
Frontdesk Workflow Router — ACE
=========================================
Implements the walk-in customer intake workflow:
  Walk-in Registration → Invoice Creation → QC Check → Finance Approval → Executive Notification

Endpoints:
  POST /frontdesk/walk-ins            – Register a walk-in
  GET  /frontdesk/walk-ins            – List today's walk-ins
  GET  /frontdesk/walk-ins/{id}       – Get a single walk-in with full status
  POST /frontdesk/walk-ins/{id}/invoice   – Create invoice from walk-in
  POST /frontdesk/invoices/{id}/qc        – Submit QC check result
  POST /frontdesk/invoices/{id}/finance   – Finance approval / rejection
  POST /frontdesk/invoices/{id}/notify    – Notify CEO/CFO (post-approval)
"""

from __future__ import annotations

import logging
import datetime as dt
import re
import uuid
from typing import Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from src.db import db, audit_event
from src.middleware import verify_jwt, require_role, require_any_role
from src.constants import BOT_BRAND, COMPLIANCE_QA_ROLES
from src.services.realtime import realtime_hub

# Roles allowed to hand a finance-approved invoice off to Logistics.
# No require_roles() (OR-logic, multi-role) helper exists in middleware.py —
# checked manually below, same as every other role check in this file.
_DELIVERY_ROLES = {"admin", "finance", "ops"}


def _require_frontdesk_qc(request: Request) -> dict:
    """QC gate for the invoice pipeline. require_role() only does an exact
    single-role match, which meant this endpoint accepted "quality_assurance"
    but not the "qa" alias -- inconsistent with qc.py's own _require_qc,
    which already treats them as equivalent (COMPLIANCE_QA_ROLES). Mirrors
    that precedent instead of re-diverging."""
    payload = verify_jwt(request)
    roles = set(payload.get("roles") or [])
    if not (roles & COMPLIANCE_QA_ROLES):
        raise HTTPException(status_code=403, detail="Quality assurance role required")
    return payload


def _signer_name(user: dict, typed: Optional[str] = None) -> str:
    """The name that signs a check: the person's own account (HR profile name, else email)."""
    uid = user.get("sub")
    try:
        from src.services.people import names_for
        name = names_for([uid]).get(str(uid))
        if name:
            return name
    except Exception:
        pass
    return (typed or "").strip() or user.get("email") or str(uid)


def _notify_roles(roles: set, title: str, body: str, path: str, actor: Optional[str], kind: str = "frontdesk",
                  subject: Optional[tuple] = None) -> None:
    """In-app notification (inbox + bell) to everyone holding one of these roles who works in this branch."""
    try:
        from src import branch
        from src.fin.db import tx, q
        from src.services.staff_workspace import notify, resolve_subject
        e = branch.current()
        with tx() as conn:
            if e:
                ids = [r["id"] for r in q(conn, f"""SELECT u.id::text AS id FROM placeware_users u
                                                   WHERE u.is_active AND u.roles && %s AND {branch.users_sql('u')}""",
                                          (list(roles), e, e))]
            else:
                ids = [r["id"] for r in q(conn, "SELECT id::text AS id FROM placeware_users WHERE is_active AND roles && %s",
                                          (list(roles),))]
            if subject:
                resolve_subject(conn, *subject)   # an earlier "waiting for you" about the same record gives way to this one
            notify(conn, ids, kind, "action", branch.tag(title, e), body, "path", branch.link(path, e), actor,
                   subject_type=subject[0] if subject else None, subject_id=subject[1] if subject else None, branch_id=e)
    except Exception as exc:  # a notification must never block the workflow
        logger.warning("frontdesk notification failed: %s", exc)


def grand_total(inv: dict) -> float:
    """What the customer is billed: goods - discount + delivery + tax. The database keeps it as
    frontdesk_invoices.grand_total (migration 148); this covers a row built before it was read back."""
    if inv.get("grand_total") is not None:
        return round(float(inv["grand_total"]), 2)
    return round(float(inv.get("total_amount") or 0) - float(inv.get("discount_amount") or 0)
                 + float(inv.get("delivery_charge") or 0) + float(inv.get("tax_amount") or 0), 2)


# Who signs off an invoice: Finance, and the CFO/CEO (management) and admins who approve when Finance is away.
FINANCE_APPROVERS = {"finance", "management", "admin"}


def _notify_finance_waiting(created: dict, actor_id: Optional[str], modified: bool = False) -> None:
    """A new invoice goes straight to Finance (the client dropped the QC stage, 6 Nov): everyone who can
    approve it is told - in the bell and, on a phone with notifications on, as a push notification."""
    who = created.get("company_name") or created.get("customer_name") or "a customer"
    number = created.get("invoice_number") or ""
    _notify_roles(FINANCE_APPROVERS,
                  f"Invoice {number} for {who} {'was changed and ' if modified else ''}is waiting for your approval",
                  f"Total ₦{grand_total(created):,.2f}. Approve it to post it to ACE Books.",
                  # opens the invoice itself (its panel, with Approve), not just the register
                  f"/finance/books/sales?tab=register&open=frontdesk:{created.get('id')}" if created.get("id") else "/finance/books/sales?tab=register",
                  actor_id, kind="finance_approval",
                  subject=("frontdesk_invoice", str(created["id"])) if created.get("id") else None)


def _release_frontdesk_numbers(walk_in_id: str, actor: Optional[str]) -> None:
    """A cancelled request that holds the last invoice number gives it back, so the next invoice
    takes it and no number is skipped (the cancelled request is renamed "<number>-VOID")."""
    try:
        from src.fin import numbering, sales
        from src.fin.context import system_context
        from src.fin.db import q, tx
        with tx() as conn:
            ctx = system_context(conn, actor=str(actor or "frontdesk"))
            for r in q(conn, """SELECT id::text AS id, invoice_number FROM frontdesk_invoices
                                WHERE walk_in_id::text=%s AND status='cancelled' AND invoice_number IS NOT NULL""", (str(walk_in_id),)):
                sales.clear_invoice_notifications(conn, r["invoice_number"])
                numbering.release_if_last(conn, ctx, "SALES_INVOICE", r["invoice_number"], "frontdesk_invoices", "invoice_number",
                                          r["id"], check_frontdesk=False)
    except Exception as exc:
        logger.warning("releasing the invoice number of a cancelled request failed: %s", exc)


def _notify_users(user_ids: list, title: str, body: str, path: str, actor: Optional[str], kind: str = "frontdesk") -> None:
    try:
        from src import branch
        from src.fin.db import tx
        from src.services.staff_workspace import notify
        with tx() as conn:
            notify(conn, user_ids, kind, "info", branch.tag(title), body, "path", branch.link(path), actor,
                   branch_id=branch.current())
    except Exception as exc:
        logger.warning("frontdesk notification failed: %s", exc)


async def _broadcast_frontdesk(event: str, invoice_id: str, walk_in_id: str | None, status: str) -> None:
    """Best-effort realtime push so a QC/Finance/Ops queue view (InvoicesTab)
    can auto-refresh without polling. Never allowed to fail the request."""
    try:
        await realtime_hub.broadcast("frontdesk_updates", {
            "event": event,
            "invoice_id": invoice_id,
            "walk_in_id": walk_in_id,
            "status": status,
        })
    except Exception:
        logger.debug("frontdesk_updates broadcast failed (non-fatal)", exc_info=True)

logger = logging.getLogger(__name__)


def push_frontdesk(event: str, invoice_id: Optional[str] = None, walk_in_id: Optional[str] = None, status: Optional[str] = None) -> None:
    """Live update for every Frontdesk / QC / Finance / Customer Workspace screen - they refresh without a reload."""
    try:
        realtime_hub.broadcast_threadsafe("frontdesk_updates", {"event": event, "invoice_id": invoice_id, "walk_in_id": walk_in_id, "status": status})
    except Exception:
        logger.debug("frontdesk_updates push failed (non-fatal)", exc_info=True)


from src import branch as _branch  # noqa: E402  (Lagos / Abuja - src/branch.py)

router = APIRouter(prefix="/frontdesk", tags=["Frontdesk"])

# ---------------------------------------------------------------------------
# Walk-in status machine
# ---------------------------------------------------------------------------

WALK_IN_STATUSES = {
    "arrived",
    "invoiced",
    "qc_pending",
    "qc_passed",
    "qc_failed",
    "finance_pending",
    "finance_approved",
    "finance_rejected",
    "completed",
    "cancelled",
}

# The invoice statuses Finance can still approve or reject. There is no QC stage any more (client, 6 Nov): a new
# invoice waits at finance_pending. The old QC statuses stay decidable for a request raised before the change.
FINANCE_DECIDABLE = ("finance_pending", "finance_rejected", "draft", "qc_pending", "qc_passed", "qc_failed")

WALK_IN_TRANSITIONS: dict[str, set[str]] = {
    "arrived":          {"invoiced", "finance_pending", "cancelled"},
    "invoiced":         {"finance_pending", "qc_pending", "cancelled"},
    "qc_pending":       {"qc_passed", "qc_failed", "finance_pending", "finance_approved", "finance_rejected", "cancelled"},
    "qc_passed":        {"finance_pending", "finance_approved", "finance_rejected", "cancelled"},
    "qc_failed":        {"qc_pending", "finance_pending", "finance_approved", "finance_rejected", "cancelled"},
    "finance_pending":  {"finance_approved", "finance_rejected", "cancelled"},
    "finance_approved": {"completed"},
    "finance_rejected": {"finance_pending", "cancelled"},
    "completed":        set(),
    "cancelled":        set(),
}

# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------

class WalkInCreateIn(BaseModel):
    customer_name:  str = Field(..., min_length=2, max_length=200)
    company_name:   Optional[str] = Field(None, max_length=200)
    contact_phone:  Optional[str] = None
    email:          Optional[str] = None
    has_appointment: bool = Field(default=False)
    purpose:        str = Field(..., min_length=3, max_length=500,
                                description="Why the customer is visiting")
    products_requested: Optional[list[str]] = None
    notes:          Optional[str] = None


class InvoiceCreateIn(BaseModel):
    items: list[dict] = Field(
        ...,
        description="List of invoice line items: [{product, quantity, unit_price, batch_number?, manufacture_date?, expiry_date?}]",
    )
    payment_method: str = Field(default="cash",
                                description="cash | transfer | credit")
    notes: Optional[str] = None
    billing_address:  Optional[str] = None
    shipping_address: Optional[str] = None
    customer_po:      Optional[str] = None
    payment_terms:    str = Field(default="Due on Receipt")
    shipping_method:  Optional[str] = None
    tax_amount:       float = Field(default=0, ge=0)
    # Charged to the customer for delivering the goods; posts to Other Income (40800) in ACE Books.
    delivery_charge:  float = Field(default=0, ge=0)
    # Discount allowed on the whole request; posts to Sales Discount (49000) in ACE Books.
    discount_amount:  float = Field(default=0, ge=0)


class QCCheckIn(BaseModel):
    passed:         bool
    # The signature is the signed-in QC person's own name (from their account); a typed name is
    # only kept for old clients and ignored when the account has a name.
    inspector_name: Optional[str] = None
    notes:          Optional[str] = None
    batch_numbers:  Optional[list[str]] = None


class FinanceApprovalIn(BaseModel):
    approved:       bool
    approver_name:  Optional[str] = None
    reason:         Optional[str] = None


class NotifyExecutiveIn(BaseModel):
    message: Optional[str] = None   # override default notification text


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now() -> str:
    return dt.datetime.utcnow().isoformat() + "Z"


_TERMS_DAYS_RE = re.compile(r"Net\s+(\d+)", re.IGNORECASE)


def _next_invoice_number() -> Optional[str]:
    """The next number in the client's invoice sequence (continues Sage: 53542 -> 53543). The
    same number becomes the ACE Books invoice when Finance approves it. None -> the old default."""
    try:
        from src.fin.context import resolve_entity
        from src.fin.db import tx
        from src.fin.numbering import next_number
        with tx() as conn:
            return next_number(conn, resolve_entity(conn, None), "SALES_INVOICE")
    except Exception as exc:  # never block Frontdesk on numbering...
        from src.fin.errors import FinError
        if isinstance(exc, FinError) and "not set yet" in str(getattr(exc, "message", exc)):
            # ...except a branch whose numbers are not set up: never give it a made-up number
            raise HTTPException(status_code=409, detail=exc.message)
        logger.warning("invoice numbering unavailable, using the default: %s", exc)
        return None


def _due_date_from_terms(terms: str, from_dt: dt.datetime) -> Optional[str]:
    """Computed once at invoice-creation time and stored (frontdesk_invoices.
    due_date), not recomputed on read -- an issued invoice's due date must
    never move if the payment-terms taxonomy changes later."""
    m = _TERMS_DAYS_RE.search(terms or "")
    if not m:
        return None
    days = int(m.group(1))
    return (from_dt.date() + dt.timedelta(days=days)).isoformat()


def _extract_line_item(item: dict) -> tuple[str, float, float, dict]:
    """Shared item-line extraction/validation for create_invoice and
    quick_request -- was previously duplicated verbatim in both handlers;
    extending it (for batch_number/manufacture_date/expiry_date) in only one
    place instead of two, matching drift risk already flagged elsewhere in
    this file. Raises HTTPException(400) on invalid input, same messages as
    before."""
    product    = str(item.get("product", "")).strip()
    quantity   = float(item.get("quantity", 1))
    unit_price = float(item.get("unit_price", 0))
    if not product:
        raise HTTPException(status_code=400, detail="Each item must have a 'product' field")
    if quantity <= 0 or unit_price < 0:
        raise HTTPException(status_code=400, detail="Item quantity must be > 0 and unit_price >= 0")
    line_total = round(quantity * unit_price, 2)
    extra = {}
    # sku is what lets dispatch deduct the right item from inventory; without
    # persisting it here the field never reaches the stored invoice and stock
    # deduction falls back to name matching.
    for key in ("batch_number", "manufacture_date", "expiry_date", "sku"):
        val = item.get(key)
        extra[key] = str(val).strip() or None if val else None
    return product, quantity, unit_price, {
        "product": product, "quantity": quantity, "unit_price": unit_price,
        "line_total": line_total, **extra,
    }


def _transition_walk_in(walk_in_id: str, new_status: str, actor: Optional[str] = None) -> dict:
    """Apply a validated status transition to a walk-in record."""
    resp = db.table("frontdesk_walk_ins").select("id,status").eq("id", walk_in_id).limit(1).execute()
    rows = resp.data or []
    if not rows:
        raise HTTPException(status_code=404, detail="Walk-in not found")

    current = rows[0]["status"]
    allowed = WALK_IN_TRANSITIONS.get(current, set())
    if new_status not in allowed and new_status != current:
        raise HTTPException(
            status_code=409,
            detail=f"Transition not allowed: {current} → {new_status}. Allowed: {sorted(allowed)}",
        )

    db.table("frontdesk_walk_ins").update(
        {"status": new_status, "updated_at": _now()}
    ).eq("id", walk_in_id).execute()

    try:
        audit_event(
            f"frontdesk_{new_status}",
            {"walk_in_id": walk_in_id, "from": current, "to": new_status},
            actor_id=actor,
            event_class="frontdesk",
            action="status_transition",
            subject_type="walk_in",
            subject_id=walk_in_id,
        )
    except Exception:
        pass

    return {"walk_in_id": walk_in_id, "from": current, "to": new_status}


# ---------------------------------------------------------------------------
# 1. Register a walk-in
# ---------------------------------------------------------------------------

@router.post("/walk-ins", status_code=201)
def register_walk_in(
    payload: WalkInCreateIn,
    user: dict = Depends(verify_jwt),
):
    """Register a customer walk-in and start the frontdesk workflow."""
    walk_in_id = str(uuid.uuid4())
    actor_id = user.get("sub")

    row = {
        "id":                  walk_in_id,
        "customer_name":       payload.customer_name,
        "company_name":        payload.company_name,
        "contact_phone":       payload.contact_phone,
        "email":               payload.email,
        "has_appointment":     payload.has_appointment,
        "purpose":             payload.purpose,
        "products_requested":  payload.products_requested or [],
        "notes":               payload.notes,
        "status":              "arrived",
        "registered_by":       actor_id,
        "created_at":          _now(),
        "updated_at":          _now(),
    }

    try:
        resp = db.table("frontdesk_walk_ins").insert(row).execute()
        created = (resp.data or [row])[0]
    except Exception as exc:
        logger.error("Walk-in registration error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to register walk-in")

    try:
        audit_event(
            "frontdesk_walk_in_registered",
            {"walk_in_id": walk_in_id, "customer": payload.customer_name},
            actor_id=actor_id,
            event_class="frontdesk",
            action="register",
            subject_type="walk_in",
            subject_id=walk_in_id,
        )
    except Exception:
        pass

    push_frontdesk("walk_in_registered", None, walk_in_id, "arrived")
    return {"status": "registered", "walk_in": created}


# ---------------------------------------------------------------------------
# 2. List today's walk-ins
# ---------------------------------------------------------------------------

@router.get("/walk-ins")
def list_walk_ins(
    date: Optional[str] = Query(default=None, description="YYYY-MM-DD, defaults to today"),
    status: Optional[str] = Query(default=None),
    limit: int = Query(default=50, le=200),
    _u=Depends(verify_jwt),
):
    """List walk-ins for the given date (defaults to today)."""
    if date:
        try:
            target_date = dt.date.fromisoformat(date)
        except ValueError:
            raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
    else:
        target_date = dt.date.today()

    day_start = dt.datetime.combine(target_date, dt.time.min).isoformat() + "Z"
    day_end   = dt.datetime.combine(target_date, dt.time.max).isoformat() + "Z"

    try:
        q = (
            db.table("frontdesk_walk_ins")
            .select("id,customer_name,contact_phone,purpose,products_requested,status,notes,created_at,updated_at")
            .gte("created_at", day_start)
            .lte("created_at", day_end)
        )
        if status:
            q = q.eq("status", status)
        resp = q.order("created_at", desc=False).limit(limit).execute()
        rows = resp.data or []
    except Exception as exc:
        logger.error("Walk-in list error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to list walk-ins")

    return {"date": target_date.isoformat(), "count": len(rows), "walk_ins": rows}


# ---------------------------------------------------------------------------
# 3. Get single walk-in with full status (including linked invoices)
# ---------------------------------------------------------------------------

@router.get("/walk-ins/{walk_in_id}")
def get_walk_in(
    walk_in_id: str,
    _u=Depends(verify_jwt),
):
    """Return a walk-in record with any linked invoice and QC/finance decisions."""
    try:
        resp = db.table("frontdesk_walk_ins").select("*").eq("id", walk_in_id).limit(1).execute()
        rows = resp.data or []
    except Exception as exc:
        logger.error("Walk-in fetch error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to fetch walk-in")

    if not rows:
        raise HTTPException(status_code=404, detail="Walk-in not found")

    walk_in = rows[0]

    # Fetch linked invoices
    invoices: list[dict] = []
    try:
        inv_resp = (
            db.table("frontdesk_invoices")
            .select("id,total_amount,payment_method,status,qc_passed,finance_approved,created_at")
            .eq("walk_in_id", walk_in_id)
            .execute()
        )
        invoices = inv_resp.data or []
    except Exception:
        pass

    return {"walk_in": walk_in, "invoices": invoices}


# ---------------------------------------------------------------------------
# 4. Create invoice from walk-in
# ---------------------------------------------------------------------------

@router.post("/walk-ins/{walk_in_id}/invoice", status_code=201)
async def create_invoice(
    walk_in_id: str,
    payload: InvoiceCreateIn,
    user: dict = Depends(verify_jwt),
):
    """Create a frontdesk invoice for a walk-in customer; it goes straight to Finance for approval."""
    actor_id = user.get("sub")

    # Validate walk-in exists and is in 'arrived' state
    try:
        wi_resp = db.table("frontdesk_walk_ins").select("id,status,customer_name,company_name").eq("id", walk_in_id).limit(1).execute()
        walk_in_rows = wi_resp.data or []
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Failed to fetch walk-in")

    if not walk_in_rows:
        raise HTTPException(status_code=404, detail="Walk-in not found")

    walk_in = walk_in_rows[0]
    if walk_in["status"] not in ("arrived", "invoiced"):
        raise HTTPException(
            status_code=409,
            detail=f"Cannot invoice a walk-in in '{walk_in['status']}' status",
        )

    # Validate and compute line items
    line_items: list[dict] = []
    total_amount = 0.0
    for item in payload.items:
        _product, _qty, _price, line_item = _extract_line_item(item)
        total_amount += line_item["line_total"]
        line_items.append(line_item)
    line_items = _fill_batch_details(line_items)
    _refuse_unsellable(line_items)

    invoice_id = str(uuid.uuid4())
    created_at = _now()
    inv_row = {
        "id":             invoice_id,
        "walk_in_id":     walk_in_id,
        "customer_name":  walk_in["customer_name"],
        "company_name":   walk_in.get("company_name"),
        "items":          line_items,
        "total_amount":   round(total_amount, 2),
        "payment_method": payload.payment_method,
        "notes":          payload.notes,
        "billing_address":  payload.billing_address,
        "shipping_address": payload.shipping_address,
        "customer_po":      payload.customer_po,
        "payment_terms":    payload.payment_terms,
        "due_date":         _due_date_from_terms(payload.payment_terms, dt.datetime.utcnow()),
        "shipping_method":  payload.shipping_method,
        "tax_amount":       round(payload.tax_amount, 2),
        "delivery_charge":  round(payload.delivery_charge, 2),
        "discount_amount":  round(min(payload.discount_amount, total_amount), 2),
        # Straight to Finance: the client dropped the QC stage (6 Nov).
        "status":         "finance_pending",
        "qc_passed":      None,
        "finance_approved": None,
        "created_by":     actor_id,
        "created_at":     created_at,
        "updated_at":     created_at,
    }
    number = _next_invoice_number()
    if number:
        inv_row["invoice_number"] = number

    try:
        resp = db.table("frontdesk_invoices").insert(inv_row).execute()
        created = (resp.data or [inv_row])[0]
    except Exception as exc:
        logger.error("Invoice creation error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to create invoice")

    # Advance walk-in status
    try:
        _transition_walk_in(walk_in_id, "finance_pending", actor_id)
    except Exception as exc:
        logger.warning("Walk-in status transition failed after invoice creation: %s", exc)

    try:
        audit_event(
            "frontdesk_invoice_created",
            {"invoice_id": invoice_id, "walk_in_id": walk_in_id, "total": total_amount},
            actor_id=actor_id,
            event_class="frontdesk",
            action="create_invoice",
            subject_type="invoice",
            subject_id=invoice_id,
        )
    except Exception:
        pass

    created["grand_total"] = grand_total(created)
    await _broadcast_frontdesk("invoice_finance_pending", invoice_id, walk_in_id, "finance_pending")
    _notify_finance_waiting(created, actor_id)

    return {"status": "created", "invoice": created}


# ---------------------------------------------------------------------------
# 5. QC Check
# ---------------------------------------------------------------------------

@router.post("/invoices/{invoice_id}/qc")
async def submit_qc(
    invoice_id: str,
    payload: QCCheckIn,
    user: dict = Depends(_require_frontdesk_qc),
):
    """
    Submit a QC check result for an invoice.
    Passing advances the walk-in to finance_pending; failing sets qc_failed.
    """
    actor_id = user.get("sub")

    try:
        inv_resp = (db.table("frontdesk_invoices")
                    .select("id,walk_in_id,status,created_by,invoice_number,company_name,customer_name,total_amount")
                    .eq("id", invoice_id).limit(1).execute())
        inv_rows = inv_resp.data or []
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Failed to fetch invoice")

    if not inv_rows:
        raise HTTPException(status_code=404, detail="Invoice not found")

    inv = inv_rows[0]
    walk_in_id = inv["walk_in_id"]
    if inv.get("status") not in ("qc_pending", "qc_failed"):
        raise HTTPException(status_code=409, detail="This invoice is not waiting for a QC check")
    if inv.get("created_by") and str(inv["created_by"]) == str(actor_id):
        raise HTTPException(status_code=403, detail="You raised this invoice, so a QC colleague has to check it. "
                                                    "It is in their Quality Control queue and they have been notified.")
    signer = _signer_name(user, payload.inspector_name)

    qc_update = {
        "qc_passed":       payload.passed,
        "qc_inspector":    signer,
        "qc_inspector_id": actor_id,
        "qc_notes":        payload.notes,
        "qc_batch_numbers": payload.batch_numbers or [],
        "qc_checked_at":   _now(),
        # On pass, go straight to finance_pending (not the intermediate
        # "qc_passed" value) — qc_passed=True above already records the QC
        # outcome for the badge/finance-precondition check; the frontend's
        # role-aware action panel needs status itself to reach
        # finance_pending so the Finance form actually appears.
        "status":          "finance_pending" if payload.passed else "qc_failed",
        "updated_at":      _now(),
    }

    try:
        saved = (db.table("frontdesk_invoices").update(qc_update).eq("id", invoice_id)
                 .in_("status", ["qc_pending", "qc_failed"]).execute().data or [])
    except Exception as exc:
        logger.error("QC update error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to save QC result")
    if not saved:  # voided in the same moment
        raise HTTPException(status_code=409, detail="This invoice is not waiting for a QC check")

    # Advance walk-in
    new_wi_status = "finance_pending" if payload.passed else "qc_failed"
    try:
        _transition_walk_in(walk_in_id, new_wi_status, actor_id)
    except Exception as exc:
        logger.warning("Walk-in transition after QC failed: %s", exc)

    try:
        audit_event(
            "frontdesk_qc_checked",
            {"invoice_id": invoice_id, "passed": payload.passed, "inspector": signer},
            actor_id=actor_id,
            event_class="frontdesk",
            action="qc_check",
            outcome="pass" if payload.passed else "fail",
            subject_type="invoice",
            subject_id=invoice_id,
        )
    except Exception:
        pass

    await _broadcast_frontdesk(
        "invoice_finance_pending" if payload.passed else "invoice_qc_failed",
        invoice_id, walk_in_id, qc_update["status"],
    )
    who = inv.get("company_name") or inv.get("customer_name") or "a customer"
    number = inv.get("invoice_number") or ""
    if payload.passed:
        _notify_roles({"finance"}, f"Invoice {number} for {who} passed QC - ready for your approval",
                      f"Checked by {signer}. Approve it to post it to ACE Books.", "/frontdesk", actor_id, kind="finance_approval")
    if inv.get("created_by"):
        _notify_users([str(inv["created_by"])],
                      f"Invoice {number} {'passed' if payload.passed else 'FAILED'} QC",
                      f"Checked by {signer}." + (f" Notes: {payload.notes}" if payload.notes else ""), "/frontdesk", actor_id, kind="qc_result")

    return {
        "invoice_id": invoice_id,
        "qc_passed":  payload.passed,
        "walk_in_status": new_wi_status,
    }


# ---------------------------------------------------------------------------
# 6. Finance Approval
# ---------------------------------------------------------------------------

@router.post("/invoices/{invoice_id}/finance")
async def finance_approval(
    invoice_id: str,
    payload: FinanceApprovalIn,
    # Finance, or the CFO/CEO (management) signing off when Finance is away - from a phone too (admin always passes)
    user: dict = Depends(require_any_role("finance", "management")),
):
    """
    Finance approves or rejects an invoice raised by Frontdesk (no QC stage since 6 Nov).
    Approval completes the walk-in workflow; rejection returns to finance_pending.
    """
    actor_id = user.get("sub")

    try:
        inv_resp = db.table("frontdesk_invoices").select("id,walk_in_id,qc_passed,status").eq("id", invoice_id).limit(1).execute()
        inv_rows = inv_resp.data or []
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Failed to fetch invoice")

    if not inv_rows:
        raise HTTPException(status_code=404, detail="Invoice not found")

    inv = inv_rows[0]
    # A screen that has not refreshed must not bring a voided invoice back or post it twice
    if inv.get("status") == "cancelled":
        raise HTTPException(status_code=409, detail="This invoice was voided - it can no longer be approved")
    if inv.get("status") not in FINANCE_DECIDABLE:
        raise HTTPException(status_code=409, detail="Finance has already approved this invoice")

    walk_in_id = inv["walk_in_id"]
    new_status = "finance_approved" if payload.approved else "finance_rejected"

    fin_update = {
        "finance_approved":  payload.approved,
        "finance_approver":  _signer_name(user, payload.approver_name),
        "finance_approver_id": actor_id,
        "finance_reason":    payload.reason,
        "finance_decided_at": _now(),
        "status":            new_status,
        "updated_at":        _now(),
    }

    try:
        saved = (db.table("frontdesk_invoices").update(fin_update).eq("id", invoice_id)
                 .in_("status", list(FINANCE_DECIDABLE)).execute().data or [])
    except Exception as exc:
        logger.error("Finance approval error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to save finance decision")
    if not saved:  # voided or decided by someone else in the same moment
        raise HTTPException(status_code=409, detail="This invoice has just changed - refresh and check it again")

    # Advance walk-in
    wi_new_status = "finance_approved" if payload.approved else "finance_rejected"
    try:
        _transition_walk_in(walk_in_id, wi_new_status, actor_id)
    except Exception as exc:
        logger.warning("Walk-in transition after finance decision failed: %s", exc)

    try:
        audit_event(
            "frontdesk_finance_decision",
            {"invoice_id": invoice_id, "approved": payload.approved, "approver": payload.approver_name},
            actor_id=actor_id,
            event_class="frontdesk",
            action="finance_approval",
            outcome="approved" if payload.approved else "rejected",
            reason_code=payload.reason or ("approved" if payload.approved else "rejected"),
            subject_type="invoice",
            subject_id=invoice_id,
        )
    except Exception:
        pass

    # the "waiting for your approval" items about this invoice are done - for every approver, at once
    try:
        from starlette.concurrency import run_in_threadpool as _rt
        from src.services.staff_workspace import sweep_resolved
        await _rt(sweep_resolved)
    except Exception as exc:
        logger.warning("clearing approval notifications failed: %s", exc)
    await _broadcast_frontdesk(
        "invoice_finance_approved" if payload.approved else "invoice_finance_rejected",
        invoice_id, walk_in_id, new_status,
    )

    # Operations -> accounting: an approved sale posts itself to ACE Books
    # (AR, revenue, COGS, stock). Runs in its own transaction and never blocks
    # this workflow; failures are queued for Finance to retry.
    books = None
    if payload.approved:
        from starlette.concurrency import run_in_threadpool
        from src.fin.integrations import post_frontdesk_invoice
        books = await run_in_threadpool(post_frontdesk_invoice, invoice_id, actor_id or "frontdesk", True)
        # the screens refreshed on the approval above; refresh them again now the invoice is in the books
        await _broadcast_frontdesk("invoice_posted", invoice_id, walk_in_id, new_status)

    return {
        "invoice_id":   invoice_id,
        "approved":     payload.approved,
        "walk_in_status": wi_new_status,
        "books": books,
    }


# ---------------------------------------------------------------------------
# 7. Notify CEO/CFO
# ---------------------------------------------------------------------------

@router.post("/invoices/{invoice_id}/notify")
def notify_executive(
    invoice_id: str,
    payload: NotifyExecutiveIn,
    user: dict = Depends(require_role("finance")),
):
    """
    Send an email notification to CEO/CFO about a completed and finance-approved invoice.
    Recipients configured via EXECUTIVE_NOTIFY_EMAILS env var (comma-separated).
    """
    actor_id = user.get("sub")

    import os
    recipients_raw = os.getenv("EXECUTIVE_NOTIFY_EMAILS", "")
    recipients = [r.strip() for r in recipients_raw.split(",") if r.strip()]

    if not recipients:
        return {"status": "skipped", "reason": "EXECUTIVE_NOTIFY_EMAILS not configured"}

    # Fetch invoice + walk-in details
    try:
        inv_resp = (
            db.table("frontdesk_invoices")
            .select("id,walk_in_id,customer_name,total_amount,grand_total,payment_method,finance_approved,items")
            .eq("id", invoice_id).limit(1).execute()
        )
        inv_rows = inv_resp.data or []
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Failed to fetch invoice")

    if not inv_rows:
        raise HTTPException(status_code=404, detail="Invoice not found")

    inv = inv_rows[0]

    if not inv.get("finance_approved"):
        raise HTTPException(
            status_code=409,
            detail="Invoice must be finance-approved before executive notification",
        )

    message = payload.message or (
        f"Walk-in sale completed for {inv.get('customer_name', 'N/A')}.\n"
        f"Invoice #{invoice_id[:8]}... | Total: \u20a6{grand_total(inv):,.2f} "
        f"| Payment: {inv.get('payment_method', 'N/A')}\n\n"
        f"Approved by Finance.\n\n"
        f"This is an automated notification from {BOT_BRAND} Frontdesk System."
    )

    subject = f"[{BOT_BRAND}] Walk-in Sale Approved — {inv.get('customer_name', 'N/A')}"
    sent: list[str] = []
    errors: list[str] = []

    try:
        from src.services.messaging import send_email
        for recipient in recipients:
            try:
                send_email(recipient, subject, message)
                sent.append(recipient)
            except Exception as e:
                errors.append(f"{recipient}: {e}")
    except Exception as exc:
        logger.error("Executive notification import error: %s", exc)
        raise HTTPException(status_code=500, detail="Messaging service unavailable")

    # Mark walk-in as completed
    try:
        _transition_walk_in(inv["walk_in_id"], "completed", actor_id)
    except Exception:
        pass

    try:
        audit_event(
            "frontdesk_executive_notified",
            {"invoice_id": invoice_id, "recipients": sent, "errors": errors},
            actor_id=actor_id,
            event_class="frontdesk",
            action="notify_executive",
            subject_type="invoice",
            subject_id=invoice_id,
        )
    except Exception:
        pass

    return {
        "invoice_id":  invoice_id,
        "notified":    sent,
        "errors":      errors,
        "walk_in_status": "completed",
    }


# ---------------------------------------------------------------------------
# 7b. Send for Delivery — hands a finance-approved invoice off to Logistics
#     (backend/src/routers/logistics.py). Writes to `deliveries` directly
#     (service-to-service) rather than calling POST /logistics/deliveries
#     over HTTP: that endpoint is `ops`-role-gated, and `finance` does not
#     implicitly satisfy `ops` under this app's role model (no role
#     hierarchy beyond the `admin` superrole — see middleware.py).
# ---------------------------------------------------------------------------

def _resolve_item_sku(item: dict) -> Optional[str]:
    """Find the inventory SKU for an invoice line.

    Invoice lines historically stored only a free-text `product`, so the
    frontdesk UI now captures `sku` from the inventory autocomplete it
    already queries. Older invoices won't have it, so fall back to an exact
    catalogue name match rather than guessing -- a wrong SKU silently
    decrements the wrong product, which is worse than not decrementing.
    """
    sku = str(item.get("sku") or "").strip()
    if sku:
        return sku

    product = str(item.get("product") or "").strip()
    if not product:
        return None
    try:
        # v_inventory is the canonical sku+name catalogue (sage_items_snapshot
        # names its columns item_id/item_name and has one row per import
        # batch, so it would both fail to resolve and return duplicates).
        # Staff often type the sku itself ("TYPHIM (P)") rather than the
        # catalogue name ("TYPHIM"), so try sku before name.
        exact = (
            db.table("v_inventory").select("sku,name")
            .ilike("sku", product).limit(2).execute()
        ).data or []
        for r in exact:
            if str(r.get("sku") or "").lower() == product.lower():
                return r.get("sku")

        rows = (
            db.table("v_inventory").select("sku,name")
            .ilike("name", product).limit(5).execute()
        ).data or []
        # A unique name match only. Anything ambiguous is left for a human --
        # a wrong sku silently decrements the wrong product.
        skus = {r.get("sku") for r in rows if r.get("sku")}
        if len(skus) == 1:
            return skus.pop()
        if len(skus) > 1:
            logger.warning("Ambiguous product %r matches %d skus", product, len(skus))
    except Exception as exc:
        logger.warning("SKU lookup failed for %r: %s", product, exc)
    return None


def _fill_batch_details(items: list) -> list:
    """Show each line's batch details as stored in ACE Books (Stock > Batch numbers & dates).

    The batch number printed on the pack and the manufacture date are entered once per batch;
    every invoice that sells that batch then shows them. What was typed on the line itself wins;
    only blanks are filled. The batch is the one the line names (by its number, pack number or
    Sage lot) or, when the line names none, the product's only batch / its nearest-expiry batch.
    """
    try:
        wanted = {}
        for it in items or []:
            if isinstance(it, dict):
                sku = _resolve_item_sku(it)
                if sku:
                    wanted[id(it)] = sku
        if not wanted:
            return items
        rows = (
            db.table("fin_batches")
            .select("sku,batch_number,lot_code,pack_batch_number,manufacture_date,expiry_date,status")
            .in_("sku", sorted(set(wanted.values()))).execute()
        ).data or []
    except Exception as exc:
        logger.warning("Batch details lookup failed: %s", exc)
        return items
    by_sku: dict = {}
    for r in rows:
        by_sku.setdefault(r["sku"], []).append(r)
    today = dt.date.today().isoformat()
    for it in items:
        sku = wanted.get(id(it))
        cands = by_sku.get(sku) or []
        if not cands:
            continue
        typed = str(it.get("batch_number") or "").strip().lower()
        b = None
        if typed:
            b = next((c for c in cands if typed in {str(c.get(k) or "").strip().lower()
                                                     for k in ("batch_number", "pack_batch_number", "lot_code")}), None)
        elif len(cands) == 1:
            b = cands[0]
        else:
            live = [c for c in cands if c.get("status") == "AVAILABLE" and str(c.get("expiry_date") or "9999") >= today]
            b = min(live, key=lambda c: str(c.get("expiry_date") or "9999")) if live else None
        if not b:
            continue
        if b.get("pack_batch_number"):
            it["pack_batch_number"] = b["pack_batch_number"]
        if not it.get("manufacture_date") and b.get("manufacture_date"):
            it["manufacture_date"] = str(b["manufacture_date"])[:10]
        if not it.get("expiry_date") and b.get("expiry_date"):
            it["expiry_date"] = str(b["expiry_date"])[:10]
    return items


def _refuse_unsellable(items: list, exclude_invoice_id: Optional[str] = None) -> None:
    """An invoice may only sell stock the books can ship (client, 6 Nov): a lot with nothing left, an expired,
    recalled or quarantined lot, or a batch number that is not one of the product's batches in stock is refused
    here - otherwise Finance's approval fails to post later ("only 0 on hand in batch ..."). Stock already
    promised on other invoices waiting for Finance counts as taken. Products ACE Books does not keep stock
    for (and a books outage) are let through, so Frontdesk is never blocked by the check itself."""
    wanted: dict[str, float] = {}
    lines = []
    unknown = []
    for it in items or []:
        sku = _resolve_item_sku(it)
        if not sku:
            unknown.append(it.get("product"))
            continue
        wanted[sku] = wanted.get(sku, 0.0) + float(it.get("quantity") or 0)
        lines.append((it, sku))
    try:
        from src.fin.db import q as fq, tx
        from src.fin.maintain import PENDING_REQUEST
        with tx() as conn:
            # Each branch sells only its own items (the database shows this branch's products only)
            if not fq(conn, "SELECT 1 FROM fin_products WHERE product_type='INVENTORY' LIMIT 1"):
                if items and len(_branch.all_branches()) > 1:
                    raise HTTPException(status_code=409, detail=f"{_branch.branch_label(_branch.current()) or 'This branch'}'s items are "
                                                               "not set up in ACE yet - its stock must be loaded before Frontdesk can invoice")
                return
            if unknown:
                raise HTTPException(status_code=400, detail=f"'{unknown[0]}' is not an item in stock - pick it from the list")
            if not wanted:
                return
            known = {r["sku"]: r["product_type"] for r in fq(conn, "SELECT sku, product_type FROM fin_products WHERE sku = ANY(%s)",
                                                             (list(wanted),))}
            missing = [k for k in wanted if k not in known]
            if missing:
                raise HTTPException(status_code=400, detail=f"'{missing[0]}' is not an item in this branch's stock - pick it from the list")
            stocked = {k for k, t in known.items() if t == "INVENTORY"}
            if not stocked:
                return
            batches = fq(conn, """SELECT b.sku, b.batch_number, b.pack_batch_number, b.lot_code, b.status, b.expiry_date,
                                         COALESCE((SELECT SUM(l.qty_remaining) FROM fin_cost_layers l WHERE l.batch_id=b.id), 0) AS qty
                                  FROM fin_batches b WHERE b.sku = ANY(%s)""", (list(stocked),))
            free = {r["sku"]: float(r["qty"] or 0) for r in fq(conn, """
                SELECT l.sku, SUM(l.qty_remaining) AS qty FROM fin_cost_layers l LEFT JOIN fin_batches b ON b.id=l.batch_id
                WHERE l.sku = ANY(%s) AND l.qty_remaining > 0
                  AND (b.id IS NULL OR (b.status='AVAILABLE' AND (b.expiry_date IS NULL OR b.expiry_date >= current_date)))
                GROUP BY l.sku""", (list(stocked),))}
            held = {r["sku"]: float(r["qty"] or 0) for r in fq(conn, """
                SELECT it->>'sku' AS sku, SUM(COALESCE(NULLIF(it->>'quantity','')::numeric, 0)) AS qty
                FROM frontdesk_invoices f, jsonb_array_elements(f.items) it
                WHERE f.status = ANY(%s) AND it->>'sku' = ANY(%s) AND f.id::text <> %s
                GROUP BY it->>'sku'""", (list(PENDING_REQUEST), list(stocked), str(exclude_invoice_id or "")))}
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("stock check for a new invoice skipped: %s", exc)
        return
    today = dt.date.today()
    for it, sku in lines:
        if sku not in stocked:
            continue
        typed = str(it.get("batch_number") or "").strip().lower()
        if typed:
            b = next((b for b in batches if b["sku"] == sku and typed in {str(b.get(k) or "").strip().lower()
                                                                           for k in ("batch_number", "pack_batch_number", "lot_code")}), None)
            if not b:
                raise HTTPException(status_code=409, detail=f"Batch {it['batch_number']} is not a batch of {it.get('product')} in stock. "
                                                            "Pick the item from the list, or leave the batch blank to ship the first to expire.")
            if b["expiry_date"] and b["expiry_date"] < today:
                raise HTTPException(status_code=409, detail=f"Batch {it['batch_number']} of {it.get('product')} expired on {b['expiry_date']} - it can't be sold")
            if b["status"] != "AVAILABLE":
                raise HTTPException(status_code=409, detail=f"Batch {it['batch_number']} of {it.get('product')} is {str(b['status']).lower()} - it can't be sold")
            if float(b["qty"] or 0) <= 0:
                raise HTTPException(status_code=409, detail=f"Batch {it['batch_number']} of {it.get('product')} has no stock left")
    for sku, qty in wanted.items():
        if sku not in stocked:
            continue
        can_sell = free.get(sku, 0.0) - held.get(sku, 0.0)
        if qty > can_sell + 1e-9:
            name = next((it.get("product") for it, s in lines if s == sku), sku)
            raise HTTPException(status_code=409, detail=(f"{name} is out of stock or expired - pick a lot that is in stock"
                                                         if can_sell <= 0 else
                                                         f"Only {can_sell:g} of {name} can be sold (in stock, in date, not held on other invoices) - you asked for {qty:g}"))


def _record_dispatch_stock_events(
    items: list, reference: str, actor_id: Optional[str]
) -> list[str]:
    """Write one SALE event per dispatched line item.

    Never raises: a delivery that physically went out must still be recorded
    as dispatched even if the stock write fails. Problems come back as
    warnings so they surface instead of disappearing. Double-decrement on a
    retry is prevented by the unique (reference, sku) index from migration
    112, whose violation is treated as success -- the event is already there.
    """
    from src.services.inventory import record_inventory_event

    warnings: list[str] = []
    for item in items or []:
        qty = float(item.get("quantity") or 0)
        if qty <= 0:
            continue
        sku = _resolve_item_sku(item)
        if not sku:
            warnings.append(
                f"no inventory match for '{item.get('product')}' - stock not adjusted"
            )
            continue
        try:
            # Goods have already physically left, so never block the dispatch
            # -- but surface an oversell instead of silently driving stock
            # negative. Expect these while the Sage baseline is stale: many
            # SKUs read 0 despite being physically present.
            try:
                on_hand = (
                    db.table("v_inventory").select("current_stock")
                    .eq("sku", sku).limit(1).execute()
                ).data or []
                available = float(on_hand[0].get("current_stock") or 0) if on_hand else 0.0
                if qty > available:
                    warnings.append(
                        f"{sku}: dispatched {qty:g} but only {available:g} on record"
                    )
            except Exception:
                pass

            record_inventory_event(
                sku=sku,
                change=-abs(qty),
                event_type="SALE",
                reference=reference,
                user_id=actor_id or "system",
            )
        except Exception as exc:
            if "uq_inventory_events_sale_ref_sku" in str(exc) or "duplicate key" in str(exc).lower():
                logger.info("Stock already deducted for %s / %s", reference, sku)
                continue
            logger.error("Stock deduction failed for %s / %s: %s", reference, sku, exc)
            warnings.append(f"stock not adjusted for {sku}")
    return warnings


@router.post("/invoices/{invoice_id}/send-for-delivery")
async def send_for_delivery(
    invoice_id: str,
    user_payload: dict = Depends(verify_jwt),
):
    """Create a Logistics delivery record from a finance-approved invoice."""
    roles = {str(r).lower() for r in (user_payload.get("roles") or [])}
    if not roles & _DELIVERY_ROLES:
        raise HTTPException(status_code=403, detail="Requires finance, ops, or admin role")
    actor_id = user_payload.get("sub")

    try:
        inv_resp = (
            db.table("frontdesk_invoices")
            .select("id,walk_in_id,invoice_number,customer_name,company_name,items,status,delivery_id")
            .eq("id", invoice_id).limit(1).execute()
        )
        inv_rows = inv_resp.data or []
    except Exception:
        raise HTTPException(status_code=500, detail="Failed to fetch invoice")

    if not inv_rows:
        raise HTTPException(status_code=404, detail="Invoice not found")

    inv = inv_rows[0]

    if inv["status"] == "dispatched" and inv.get("delivery_id"):
        raise HTTPException(status_code=409, detail="Invoice has already been sent for delivery")
    if inv["status"] != "finance_approved":
        raise HTTPException(
            status_code=409,
            detail=f"Invoice must be finance_approved before dispatch (currently '{inv['status']}')",
        )

    # contact_phone lives on the walk-in, not the invoice
    contact_phone = None
    try:
        wi_resp = (
            db.table("frontdesk_walk_ins").select("contact_phone")
            .eq("id", inv["walk_in_id"]).limit(1).execute()
        )
        wi_rows = wi_resp.data or []
        if wi_rows:
            contact_phone = wi_rows[0].get("contact_phone")
    except Exception:
        pass

    items = inv.get("items") or []
    items_summary = ", ".join(
        f"{it.get('product', '?')} x{it.get('quantity', 0)}" for it in items
    ) or None
    total_quantity = sum(float(it.get("quantity") or 0) for it in items) or None

    delivery_row = {
        "id": str(uuid.uuid4()),
        "reference": inv.get("invoice_number"),
        "customer_id": None,  # frontdesk walk-ins have no customers-table row to reference
        "address": {
            "customer_name": inv.get("customer_name"),
            "company_name": inv.get("company_name"),
            "contact_phone": contact_phone,
            "items_summary": items_summary,
        },
        "quantity": total_quantity,
        "status": "unassigned",
        "source": "frontdesk_walk_in",
        "source_ref_id": invoice_id,
        "created_at": _now(),
    }

    try:
        db.table("deliveries").insert(delivery_row).execute()
    except Exception as exc:
        logger.error("Delivery creation error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to create delivery record")

    # Goods have physically left -- take them out of stock. Until this
    # existed, a full qc -> finance -> dispatch run left current_stock
    # completely untouched, so every inventory figure was only as fresh as
    # the last Sage CSV import.
    stock_warnings = _record_dispatch_stock_events(
        items, inv.get("invoice_number") or invoice_id, actor_id
    )

    now = _now()
    try:
        db.table("frontdesk_invoices").update({
            "status": "dispatched",
            "delivery_id": delivery_row["id"],
            "dispatched_at": now,
            "updated_at": now,
        }).eq("id", invoice_id).execute()
    except Exception as exc:
        logger.error("Invoice dispatch-status update error: %s", exc)
        raise HTTPException(status_code=500, detail="Delivery created, but failed to update invoice status")

    try:
        audit_event(
            "frontdesk_invoice_dispatched",
            {"invoice_id": invoice_id, "delivery_id": delivery_row["id"]},
            actor_id=actor_id,
            event_class="frontdesk",
            action="send_for_delivery",
            subject_type="invoice",
            subject_id=invoice_id,
        )
    except Exception:
        pass

    await _broadcast_frontdesk("invoice_dispatched", invoice_id, inv["walk_in_id"], "dispatched")

    return {
        "invoice_id": invoice_id,
        "delivery_id": delivery_row["id"],
        "status": "dispatched",
        "stock_warnings": stock_warnings,
    }


# ---------------------------------------------------------------------------
# 8. Search returning clients
#    Fuzzy search across past walk-ins by name, company, or phone.
# ---------------------------------------------------------------------------

@router.get("/clients/search")
def search_clients(
    q: str = Query(..., min_length=2, description="Name, company, or phone fragment"),
    limit: int = Query(default=10, le=50),
    _u=Depends(verify_jwt),
):
    """
    Search historical walk-ins to identify returning clients.
    Returns distinct clients (latest visit per unique phone/name).
    """
    term = q.strip().lower()
    try:
        # LocalDBClient's TableQuery has no .or_() (discovered via live
        # verification — this endpoint 500'd on every call). It only
        # supports PostgREST-style filters that map to a single AND'd WHERE
        # clause. Mirrors ar_receipts.py's list endpoint: fetch a bounded
        # candidate set, filter across columns in Python.
        resp = (
            db.table("frontdesk_walk_ins")
            .select("id,customer_name,company_name,contact_phone,email,purpose,status,created_at")
            .order("created_at", desc=True)
            .limit(500)
            .execute()
        )
        all_rows = resp.data or []
    except Exception as exc:
        logger.error("Client search error: %s", exc)
        raise HTTPException(status_code=500, detail="Search failed")

    rows = [
        r for r in all_rows
        if term in (r.get("customer_name") or "").lower()
        or term in (r.get("company_name") or "").lower()
        or term in (r.get("contact_phone") or "").lower()
        or term in (r.get("email") or "").lower()
    ]

    # De-duplicate by phone (keep most recent visit)
    seen: set[str] = set()
    unique: list[dict] = []
    for r in rows:
        key = (r.get("contact_phone") or r["customer_name"]).lower()
        if key not in seen:
            seen.add(key)
            unique.append(r)

    unique = unique[:limit]
    return {"query": q, "count": len(unique), "clients": unique}


# ---------------------------------------------------------------------------
# 9. Returning client history
#    Full visit history, all invoices, total spend for a given walk-in id.
# ---------------------------------------------------------------------------

@router.get("/clients/{walk_in_id}/history")
def client_history(
    walk_in_id: str,
    _u=Depends(verify_jwt),
):
    """
    Full history for a returning client identified by any of their walk-in IDs.
    Returns all past visits and invoices matched by phone or name.
    """
    try:
        wi_resp = db.table("frontdesk_walk_ins").select("*").eq("id", walk_in_id).limit(1).execute()
        wi_rows = wi_resp.data or []
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Failed to fetch walk-in")

    if not wi_rows:
        raise HTTPException(status_code=404, detail="Walk-in not found")

    anchor = wi_rows[0]
    phone = anchor.get("contact_phone")
    name  = anchor["customer_name"]

    # Find all visits by same phone (if available) or name
    try:
        if phone:
            all_resp = (
                db.table("frontdesk_walk_ins")
                .select("id,customer_name,company_name,purpose,products_requested,status,created_at")
                .eq("contact_phone", phone)
                .order("created_at", desc=True)
                .execute()
            )
        else:
            all_resp = (
                db.table("frontdesk_walk_ins")
                .select("id,customer_name,company_name,purpose,products_requested,status,created_at")
                .ilike("customer_name", name)
                .order("created_at", desc=True)
                .execute()
            )
        all_visits = all_resp.data or []
    except Exception:
        all_visits = [anchor]

    # Fetch all invoices for these visits
    visit_ids = [v["id"] for v in all_visits]
    invoices: list[dict] = []
    if visit_ids:
        try:
            inv_resp = (
                db.table("frontdesk_invoices")
                .select("id,invoice_number,walk_in_id,total_amount,grand_total,payment_method,status,items,created_at")
                .in_("walk_in_id", visit_ids)
                .order("created_at", desc=True)
                .execute()
            )
            invoices = inv_resp.data or []
        except Exception:
            pass

    total_spend = sum(grand_total(i) for i in invoices if i.get("status") in ("completed", "finance_approved", "dispatched"))
    visit_count = len(all_visits)

    return {
        "client": {
            "name":    name,
            "company": anchor.get("company_name"),
            "phone":   phone,
            "email":   anchor.get("email"),
        },
        "visit_count":  visit_count,
        "total_spend":  round(total_spend, 2),
        "visits":       all_visits,
        "invoices":     invoices,
    }


# ---------------------------------------------------------------------------
# 10. List all invoices (filterable)
# ---------------------------------------------------------------------------

@router.get("/invoices")
def list_invoices(
    status: Optional[str] = Query(default=None),
    date_from: Optional[str] = Query(default=None, description="YYYY-MM-DD"),
    date_to:   Optional[str] = Query(default=None, description="YYYY-MM-DD"),
    q: Optional[str] = Query(default=None, description="Search customer name"),
    limit: int = Query(default=100, le=500),
    _u=Depends(verify_jwt),
):
    """List all invoices with optional status/date/customer filters."""
    try:
        query = db.table("frontdesk_invoices").select(
            "id,invoice_number,walk_in_id,customer_name,company_name,"
            "total_amount,grand_total,tax_amount,delivery_charge,discount_amount,payment_method,status,qc_passed,finance_approved,"
            "created_at,updated_at"
        )
        if status:
            query = query.eq("status", status)
        if date_from:
            query = query.gte("created_at", date_from)
        if date_to:
            d = dt.date.fromisoformat(date_to)
            query = query.lte("created_at", (d + dt.timedelta(days=1)).isoformat())
        if q:
            query = query.ilike("customer_name", f"%{q}%")

        resp = query.order("created_at", desc=True).limit(limit).execute()
        rows = resp.data or []
    except Exception as exc:
        logger.error("Invoice list error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to list invoices")

    return {"count": len(rows), "invoices": rows}


# Stages that need someone to act on them: they stay at the top of All Invoices whatever day they were raised
_WAITING = ("AWAITING_QC", "AWAITING_FINANCE", "QC_FAILED", "REJECTED")
_STATUS_GROUPS = {"open": ("OPEN", "POSTED", "PARTIALLY_PAID"), "paid": ("PAID",), "void": ("VOID",), "credit": ("CREDIT",),
                  "awaiting_qc": ("AWAITING_QC", "QC_FAILED"), "awaiting_finance": ("AWAITING_FINANCE", "REJECTED"), "not_posted": ("NOT_POSTED",)}


@router.get("/invoices/recent")
def recent_invoices(
    days: int = Query(default=30, ge=1, le=800),
    limit: int = Query(default=20, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    status: Optional[str] = Query(default=None),
    q: Optional[str] = Query(default=None),
    include_void: bool = Query(default=False),
    _u=Depends(verify_jwt),
):
    """All Invoices: the Invoice register's own list (Sage's, ACE Books' and Frontdesk's invoices, from the same
    function, so the two always agree) - what is waiting for QC or Finance first, whatever day it was raised,
    then the most recent. A search looks back two years. Open to every signed-in role, read-only."""
    from src.fin import ledger_reports
    from src.fin.context import resolve_entity
    from src.fin.db import q as fq, q1 as fq1, tx
    today = dt.date.today()
    since = today - dt.timedelta(days=(730 if q else days - 1))
    with tx() as conn:
        e = resolve_entity(conn, None)
        reg = ledger_reports.invoice_register(conn, e, since, today, q or None)
        rows = list(reg["rows"])
        older = fq1(conn, """SELECT MIN((created_at AT TIME ZONE 'Africa/Lagos')::date) AS d FROM frontdesk_invoices
                             WHERE status IN ('draft','qc_pending','qc_failed','qc_passed','finance_pending','finance_rejected')""")["d"]
        if older and older < since:
            rows += [r for r in ledger_reports.invoice_register(conn, e, older, since - dt.timedelta(days=1), q or None)["rows"]
                     if r["status"] in _WAITING]
        # an invoice raised on Frontdesk keeps its Frontdesk panel (QC, Finance, dispatch) after it posts
        ace = [r["invoice_id"] for r in rows if r.get("invoice_id") and r["source"] == "frontdesk"]
        twin = {r["id"]: r["fid"] for r in fq(conn, """SELECT id::text AS id, source_id AS fid FROM fin_sales_invoices
                                                       WHERE id::text = ANY(%s) AND source_type='FRONTDESK'""", (ace,))} if ace else {}
        for r in rows:
            r["frontdesk_id"] = r.get("frontdesk_id") or twin.get(r.get("invoice_id"))
        fids = [r["frontdesk_id"] for r in rows if r["frontdesk_id"]]
        stage = {r["id"]: r["status"] for r in fq(conn, "SELECT id::text AS id, status FROM frontdesk_invoices WHERE id::text = ANY(%s)", (fids,))} if fids else {}
    for r in rows:
        r["frontdesk_status"] = stage.get(r["frontdesk_id"])
    waiting = [r for r in rows if r["status"] in _WAITING]
    # newest first as the register has it, with what needs acting on above the rest
    rows.sort(key=lambda r: r["status"] not in _WAITING)
    shown = rows
    if status:
        wanted = _STATUS_GROUPS.get(status, (status.upper(),))
        shown = [r for r in shown if r["status"] in wanted]
    elif not include_void:
        shown = [r for r in shown if r["status"] != "VOID"]
    return {
        "rows": shown[offset:offset + limit], "count": len(shown), "days": days, "date_from": since, "date_to": today,
        "summary": {"invoices": sum(1 for r in reg["rows"] if r["kind"] == "invoice" and r["status"] != "VOID"), "total": reg["total"],
                    "open": reg["open"], "voided": sum(1 for r in rows if r["status"] == "VOID"),
                    "pending_qc": sum(1 for r in waiting if r["status"] in ("AWAITING_QC", "QC_FAILED")),
                    "pending_finance": sum(1 for r in waiting if r["status"] in ("AWAITING_FINANCE", "REJECTED"))},
    }


@router.get("/invoices/booked")
def booked_invoice(invoice_id: Optional[str] = Query(default=None), number: Optional[str] = Query(default=None), _u=Depends(verify_jwt)):
    """An invoice that was not raised on Frontdesk (Sage's or ACE Books' own), read-only, for All Invoices."""
    from src.fin import ledger_reports, sales
    from src.fin.context import resolve_entity
    from src.fin.db import q1 as fq1, tx
    from src.fin.errors import FinError
    with tx() as conn:
        e = resolve_entity(conn, None)
        inv = fq1(conn, "SELECT id::text AS id, is_opening, invoice_number FROM fin_sales_invoices WHERE id::text=%s AND legal_entity_id=%s",
                  (invoice_id, e)) if invoice_id else None
        try:
            if inv and not inv["is_opening"]:
                d = sales.get_invoice(conn, e, inv["id"])
                return {"number": d["invoice_number"], "date": d["invoice_date"], "customer": d["customer_name"], "total": d["total"],
                        "balance": d["balance_due"], "raised_in": "ACE Books",
                        "lines": [{"description": l.get("description") or l.get("sku"), "sku": l.get("sku"), "quantity": l.get("quantity"),
                                   "unit_price": l.get("unit_price"), "amount": l.get("line_total"), "batch": l.get("shipped_pack") or l.get("shipped_lot"),
                                   "expiry": l.get("shipped_expiry")} for l in d["lines"]]}
            ref = (inv["invoice_number"] if inv else number or "").split("/")[0]
            if not ref:
                raise HTTPException(status_code=400, detail="Say which invoice")
            d = ledger_reports.sage_invoice(conn, e, ref)
            return {"number": d["invoice_number"], "date": d["invoice_date"], "customer": d["customer_name"], "total": d.get("total"),
                    "balance": d.get("balance"), "raised_in": "Sage",
                    "lines": [{"description": l.get("description") or l.get("product_name"), "sku": l.get("sku"), "quantity": l.get("quantity"),
                               "unit_price": l.get("unit_price"), "amount": l.get("amount"), "batch": l.get("pack_batch_number") or l.get("lot_code"),
                               "expiry": l.get("expiry_date")} for l in d["lines"]]}
        except FinError as exc:
            raise HTTPException(status_code=404, detail=exc.message)


# ---------------------------------------------------------------------------
# 11. Get single invoice with full detail
# ---------------------------------------------------------------------------

@router.get("/invoices/{invoice_id}")
def get_invoice(
    invoice_id: str,
    _u=Depends(verify_jwt),
):
    """Return full invoice detail including walk-in context."""
    try:
        resp = db.table("frontdesk_invoices").select("*").eq("id", invoice_id).limit(1).execute()
        rows = resp.data or []
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Failed to fetch invoice")

    if not rows:
        raise HTTPException(status_code=404, detail="Invoice not found")

    invoice = rows[0]

    # Fetch walk-in context
    walk_in = None
    if invoice.get("walk_in_id"):
        try:
            wi_resp = (
                db.table("frontdesk_walk_ins")
                .select("id,customer_name,company_name,contact_phone,email,purpose,created_at,customer_id")
                .eq("id", invoice["walk_in_id"])
                .limit(1)
                .execute()
            )
            wi_rows = wi_resp.data or []
            walk_in = wi_rows[0] if wi_rows else None
        except Exception:
            pass

    # "Customer ID" on the printed invoice -- resolved here rather than
    # stored, since customers.customer_code can change and the walk-in's
    # customer_id link (migration 100) is the only reliable source. Best-
    # effort: falls back to "WALK-IN" in the frontend when absent (older
    # create_invoice-path walk-ins have no customer link at all).
    if walk_in and walk_in.get("customer_id"):
        try:
            cust_resp = db.table("customers").select("customer_code").eq("id", walk_in["customer_id"]).limit(1).execute()
            cust_rows = cust_resp.data or []
            if cust_rows:
                walk_in["customer_code"] = cust_rows[0].get("customer_code")
        except Exception:
            pass

    # "Sales Rep" (meta row) and "Prepared by" (signature block) both
    # resolve from the same created_by actor -- placeware_users has no name
    # column at all (confirmed), so email (or its local-part) is the best
    # identity available in this schema today. placeware_staff is not a
    # reliable link (near-empty, per an earlier round's findings).
    if invoice.get("created_by"):
        try:
            from src.db import get_user_by_id
            creator = get_user_by_id(invoice["created_by"])
            if creator:
                invoice["created_by_email"] = creator.get("email")
            # "Prepared by" prints the person's name from HR (User Access creates the profile)
            from src.services.people import names_for
            nm = names_for([invoice["created_by"]]).get(str(invoice["created_by"]))
            if nm and "@" not in nm:
                invoice["created_by_name"] = nm
        except Exception:
            pass

    # "Delivered" signature-block name on the printed invoice -- resolved
    # from the rider actually assigned to this invoice's delivery, same
    # "resolve at read time from an existing link" pattern as customer_code
    # above. No signature capture here yet (that's a separate, later round);
    # this only supplies the name to print above the blank ink line.
    if invoice.get("delivery_id"):
        try:
            del_resp = db.table("deliveries").select("assigned_rider").eq("id", invoice["delivery_id"]).limit(1).execute()
            del_rows = del_resp.data or []
            rider_id = del_rows[0].get("assigned_rider") if del_rows else None
            if rider_id:
                rider_resp = db.table("riders").select("name").eq("id", rider_id).limit(1).execute()
                rider_rows = rider_resp.data or []
                if rider_rows:
                    invoice["delivered_by"] = rider_rows[0].get("name")
        except Exception:
            pass

    invoice["items"] = _fill_batch_details(invoice.get("items") or [])
    try:
        from src.fin.db import q1 as _fq1, tx as _ftx
        with _ftx() as conn:
            ace = _fq1(conn, """SELECT id::text AS id FROM fin_sales_invoices WHERE source_type='FRONTDESK' AND source_id=%s
                               AND status <> 'VOID' LIMIT 1""", (str(invoice["id"]),))
        invoice["ace_invoice_id"] = ace["id"] if ace else None
    except Exception:
        invoice["ace_invoice_id"] = None
    return {"invoice": invoice, "walk_in": walk_in}


@router.get("/invoices/{invoice_id}/history")
def get_invoice_history(
    invoice_id: str,
    _u=Depends(verify_jwt),
):
    """Full lifecycle trail for one invoice (create -> QC -> finance ->
    dispatch -> delivery-confirmed), sourced from placeware_audit_logs.

    Every transition in this file already called audit_event(subject_type=
    "invoice", subject_id=invoice_id) -- the data was always being written,
    it just had no query endpoint reading it back, so staff had no way to
    see an invoice's movement anywhere in the UI. Chronological (oldest
    first), unlike most audit views in this app which show newest-first,
    since this reads as a timeline of what happened to this one invoice.
    """
    from src.constants import TABLE_AUDIT_LOGS
    try:
        resp = (
            db.table(TABLE_AUDIT_LOGS)
            .select("event_type,action,outcome,actor_id,actor_role,created_at,details")
            .eq("subject_type", "invoice")
            .eq("subject_id", invoice_id)
            .order("created_at", desc=False)
            .execute()
        )
        events = resp.data or []
    except Exception as exc:
        logger.error("Invoice history fetch error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to fetch invoice history")

    return {"invoice_id": invoice_id, "events": events}


# ---------------------------------------------------------------------------
# 12. Real-time stock check
#    Checks placeware_stock_cache for current quantity levels.
# ---------------------------------------------------------------------------

@router.get("/stock-check")
def stock_check(
    products: str = Query(..., description="Comma-separated product names or SKUs"),
    _u=Depends(verify_jwt),
):
    """
    Check real-time stock availability for a list of product names.
    Used during invoice creation to surface low/out-of-stock alerts.
    """
    product_list = [p.strip() for p in products.split(",") if p.strip()]
    if not product_list:
        raise HTTPException(status_code=400, detail="No products specified")
    if len(product_list) > 20:
        raise HTTPException(status_code=400, detail="Maximum 20 products per check")

    results: list[dict] = []

    for product in product_list:
        item_result: dict = {
            "product":    product,
            "sku":        None,
            "name":       None,
            "quantity":   None,
            "status":     "unknown",  # in_stock | low_stock | out_of_stock | unknown
            "unit_cost":  None,
        }

        try:
            # Search stock cache by name (case-insensitive), falling back to
            # SKU if no name match. Two queries, not .or_() — LocalDBClient's
            # TableQuery doesn't implement it (see search_clients() above,
            # where the same call pattern 500'd every time in live testing).
            resp = (
                db.table("placeware_stock_cache")
                .select("sku,name,quantity,unit_cost")
                .ilike("name", f"%{product}%")
                .limit(1)
                .execute()
            )
            rows = resp.data or []
            if not rows:
                resp = (
                    db.table("placeware_stock_cache")
                    .select("sku,name,quantity,unit_cost")
                    .ilike("sku", f"%{product}%")
                    .limit(1)
                    .execute()
                )
                rows = resp.data or []

            if rows:
                row = rows[0]
                qty = float(row.get("quantity") or 0)
                item_result.update({
                    "sku":       row.get("sku"),
                    "name":      row.get("name"),
                    "quantity":  qty,
                    "unit_cost": float(row.get("unit_cost") or 0),
                    "status":    (
                        "in_stock"    if qty > 10 else
                        "low_stock"   if qty > 0  else
                        "out_of_stock"
                    ),
                })
        except Exception as exc:
            logger.warning("Stock check error for '%s': %s", product, exc)

        results.append(item_result)

    return {"products": results}


# ---------------------------------------------------------------------------
# 13. Daily reports
#    Volume, revenue, top requested products, and pending approvals.
# ---------------------------------------------------------------------------

@router.get("/reports/daily")
def daily_report(
    date: Optional[str] = Query(default=None, description="YYYY-MM-DD, defaults to today"),
    _u=Depends(verify_jwt),
):
    """Daily frontdesk operational report."""
    if date:
        try:
            target_date = dt.date.fromisoformat(date)
        except ValueError:
            raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
    else:
        # "today" is Lagos's day (the server runs on UTC)
        target_date = (dt.datetime.utcnow() + dt.timedelta(hours=1)).date()

    # the Lagos day (UTC+1) as UTC bounds
    day_start = (dt.datetime.combine(target_date, dt.time.min) - dt.timedelta(hours=1)).isoformat() + "Z"
    day_end   = (dt.datetime.combine(target_date, dt.time.max) - dt.timedelta(hours=1)).isoformat() + "Z"

    # Walk-ins today
    walk_ins: list[dict] = []
    try:
        wi_resp = (
            db.table("frontdesk_walk_ins")
            .select("id,customer_name,company_name,status,products_requested,created_at")
            .gte("created_at", day_start)
            .lte("created_at", day_end)
            .execute()
        )
        walk_ins = wi_resp.data or []
    except Exception as exc:
        logger.error("Daily report walk-in query error: %s", exc)

    # Invoices today
    invoices: list[dict] = []
    try:
        inv_resp = (
            db.table("frontdesk_invoices")
            .select("id,walk_in_id,invoice_number,total_amount,discount_amount,delivery_charge,tax_amount,status,items,payment_method,created_at")
            .gte("created_at", day_start)
            .lte("created_at", day_end)
            .execute()
        )
        invoices = inv_resp.data or []
    except Exception as exc:
        logger.error("Daily report invoice query error: %s", exc)

    # Compute summary stats - from the invoices themselves (a walk-in's own status lags its invoice, and
    # quick requests from Customer Workspace have no visit to count)
    # Revenue = sales of goods less discount allowed, as ACE Books reports sales (the delivery charge is
    # other income, 40800; sales tax is not revenue). Counted once Finance approves (when it is posted).
    def _sales(inv: dict) -> float:
        return float(inv.get("total_amount") or 0) - float(inv.get("discount_amount") or 0)
    approved = ("finance_approved", "dispatched", "completed")
    total_revenue = sum(_sales(inv) for inv in invoices if inv.get("status") in approved)
    # what is waiting is waiting whenever it was raised - not only today's
    queue: list[dict] = []
    try:
        queue = (db.table("frontdesk_invoices").select("id,status")
                 .in_("status", ["draft", "qc_pending", "qc_passed", "qc_failed", "finance_pending"]).execute().data or [])
    except Exception as exc:
        logger.error("Daily report queue query error: %s", exc)
    pending_qc       = 0  # no QC stage since 6 Nov
    pending_finance  = len(queue)
    completed_today  = sum(1 for inv in invoices if inv.get("status") in approved)

    # each visit opens its invoice from the queue
    by_visit = {}
    for inv in invoices:
        if inv.get("walk_in_id") and (inv["walk_in_id"] not in by_visit or inv.get("status") != "cancelled"):
            by_visit[inv["walk_in_id"]] = inv
    for wi in walk_ins:
        inv = by_visit.get(wi["id"])
        if inv:
            wi["invoice_id"] = inv["id"]
            wi["invoice_number"] = inv.get("invoice_number")
            wi["invoice_total"] = round(float(inv.get("total_amount") or 0) - float(inv.get("discount_amount") or 0)
                                        + float(inv.get("delivery_charge") or 0) + float(inv.get("tax_amount") or 0), 2)
            wi["invoice_status"] = inv.get("status")

    # Top requested products (from walk-in products_requested + invoice items)
    product_counts: dict[str, int] = {}
    for wi in walk_ins:
        for p in (wi.get("products_requested") or []):
            name = p.strip()
            if name:
                product_counts[name] = product_counts.get(name, 0) + 1
    for inv in invoices:
        for item in (inv.get("items") or []):
            if isinstance(item, dict):
                name = str(item.get("product") or "").strip()
                if name:
                    product_counts[name] = product_counts.get(name, 0) + 1

    top_products = sorted(
        [{"product": k, "count": v} for k, v in product_counts.items()],
        key=lambda x: x["count"],
        reverse=True,
    )[:10]

    return {
        "date":              target_date.isoformat(),
        "walk_in_count":     len(walk_ins),
        "invoice_count":     sum(1 for inv in invoices if inv.get("status") != "cancelled"),
        "total_revenue":     round(total_revenue, 2),
        "pending_qc":        pending_qc,
        "pending_finance":   pending_finance,
        "completed_today":   completed_today,
        "top_products":      top_products,
        "walk_ins":          walk_ins,
        "invoices":          invoices,
    }


# ---------------------------------------------------------------------------
# 13. Cancel a walk-in
#    Allowed from any non-terminal status per the state machine.
# ---------------------------------------------------------------------------

@router.post("/walk-ins/{walk_in_id}/cancel", status_code=200)
def cancel_walk_in(
    walk_in_id: str,
    reason: Optional[str] = Body(default=None, embed=True),
    user=Depends(verify_jwt),
):
    """Cancel a walk-in visit. Allowed from any non-terminal status."""
    actor_id = user.get("sub") if isinstance(user, dict) else str(user)

    try:
        resp = (
            db.table("frontdesk_walk_ins")
            .select("id,status")
            .eq("id", walk_in_id)
            .limit(1)
            .execute()
        )
        rows = resp.data or []
    except Exception as exc:
        logger.error("Cancel walk-in fetch error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to fetch walk-in")

    if not rows:
        raise HTTPException(status_code=404, detail="Walk-in not found")

    current_status = rows[0]["status"]
    allowed = WALK_IN_TRANSITIONS.get(current_status, set())
    if "cancelled" not in allowed:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot cancel a walk-in with status '{current_status}'"
        )

    now = dt.datetime.utcnow().isoformat() + "Z"
    update_data: dict = {"status": "cancelled", "updated_at": now}
    if reason:
        update_data["notes"] = reason

    try:
        db.table("frontdesk_walk_ins").update(update_data).eq("id", walk_in_id).execute()
    except Exception as exc:
        logger.error("Cancel walk-in update error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to cancel walk-in")

    # Also cancel any draft/pending invoice
    try:
        db.table("frontdesk_invoices").update(
            {"status": "cancelled", "updated_at": now}
        ).eq("walk_in_id", walk_in_id).in_("status", [
            "draft", "qc_pending", "qc_passed", "qc_failed", "finance_pending", "finance_rejected"
        ]).execute()
    except Exception:
        pass
    _release_frontdesk_numbers(walk_in_id, actor_id)

    try:
        audit_event(
            "frontdesk_walk_in_cancelled",
            {"reason": reason, "previous_status": current_status},
            actor_id=actor_id,
            event_class="frontdesk",
            action="cancel_walk_in",
            subject_type="walk_in",
            subject_id=walk_in_id,
        )
    except Exception:
        pass

    push_frontdesk("walk_in_cancelled", None, walk_in_id, "cancelled")
    return {"walk_in_id": walk_in_id, "status": "cancelled"}


@router.get("/ship-methods")
def ship_methods(_u=Depends(verify_jwt)):
    """The "Ship via" choices for invoice forms (maintained in Maintain -> Shipping methods)."""
    default = ["Airborne", "Courier", "Hand Delivery", "Cust. Pickup", "UPS Ground", "UPS Red", "UPS Blue", "US Mail", "Fed-EX", "Best Way"]
    try:
        from src.fin.db import q1, tx
        with tx() as conn:
            r = q1(conn, "SELECT ship_methods FROM fin_settings ORDER BY legal_entity_id LIMIT 1")
        return {"methods": (r or {}).get("ship_methods") or default}
    except Exception:
        return {"methods": default}


class InvoiceModifyIn(BaseModel):
    items: list[dict]
    delivery_charge: Optional[float] = Field(default=None, ge=0)
    discount_amount: Optional[float] = Field(default=None, ge=0)
    reason: str = Field(..., min_length=3, max_length=500)


@router.put("/invoices/{invoice_id}/items", status_code=200)
def modify_invoice(invoice_id: str, payload: InvoiceModifyIn, user=Depends(verify_jwt)):
    """Modify an invoice Finance has not approved yet: add, remove or change items, the delivery charge or the
    discount. The total is worked out again and it waits for Finance again (a rejected invoice goes back to
    Finance's queue). Once approved it is an ACE Books invoice - modified there (Add items /
    Return / remove items), which changes what the customer owes."""
    actor_id = user.get("sub") if isinstance(user, dict) else str(user)
    roles = set((user.get("roles") or []) if isinstance(user, dict) else [])
    if not roles & {"admin", "finance", "management", "frontdesk", "sales"}:
        raise HTTPException(status_code=403, detail="Frontdesk, sales or finance modify invoices")
    try:
        rows = db.table("frontdesk_invoices").select("*").eq("id", invoice_id).limit(1).execute().data or []
    except Exception:
        raise HTTPException(status_code=500, detail="Failed to fetch invoice")
    if not rows:
        raise HTTPException(status_code=404, detail="Invoice not found")
    inv = rows[0]
    if inv["status"] in ("finance_approved", "dispatched", "completed"):
        raise HTTPException(status_code=409, detail="This invoice is approved and in ACE Books - modify it there (Add items / Return / remove items)")
    if inv["status"] == "cancelled":
        raise HTTPException(status_code=409, detail="This invoice is void")
    if not payload.items:
        raise HTTPException(status_code=400, detail="An invoice needs at least one item - void it instead")
    line_items: list[dict] = []
    total = 0.0
    for item in payload.items:
        _p, _q, _u, li = _extract_line_item(item)
        total += li["line_total"]
        line_items.append(li)
    line_items = _fill_batch_details(line_items)
    _refuse_unsellable(line_items, exclude_invoice_id=invoice_id)
    back_to_finance = inv["status"] != "finance_pending"
    upd = {"items": line_items, "total_amount": round(total, 2), "updated_at": _now()}
    if payload.delivery_charge is not None:
        upd["delivery_charge"] = round(payload.delivery_charge, 2)
    if payload.discount_amount is not None:
        upd["discount_amount"] = round(min(payload.discount_amount, total), 2)
    if back_to_finance:
        upd.update({"status": "finance_pending"})
    try:
        db.table("frontdesk_invoices").update(upd).eq("id", invoice_id).execute()
    except Exception as exc:
        logger.error("Modify invoice error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to modify invoice")
    try:
        audit_event("frontdesk_invoice_modified", {"reason": payload.reason, "before_total": inv.get("total_amount"), "after_total": round(total, 2),
                                                   "items_before": len(inv.get("items") or []), "items_after": len(line_items), "back_to_finance": back_to_finance},
                    actor_id=actor_id, event_class="frontdesk", action="modify_invoice", subject_type="frontdesk_invoice", subject_id=invoice_id)
    except Exception:
        pass
    if back_to_finance and inv.get("walk_in_id"):
        try:
            _transition_walk_in(inv["walk_in_id"], "finance_pending", actor_id)
        except Exception as exc:
            logger.warning("Walk-in transition after modify failed: %s", exc)
    after = {**inv, **upd, "grand_total": None}
    _notify_finance_waiting(after, actor_id, modified=True)
    push_frontdesk("invoice_modified", invoice_id, inv.get("walk_in_id"), upd.get("status", inv["status"]))
    return {"invoice_id": invoice_id, "total_amount": round(total, 2), "grand_total": grand_total(after),
            "status": upd.get("status", inv["status"]), "back_to_finance": back_to_finance}


@router.post("/invoices/{invoice_id}/void", status_code=200)
def void_frontdesk_invoice(
    invoice_id: str,
    reason: str = Body(..., embed=True),
    user=Depends(verify_jwt),
):
    """Void a Frontdesk invoice wherever it is in QC -> Finance -> dispatch, and everywhere it shows.

    Not yet approved: the request is cancelled (leaves the QC queue, Frontdesk and Customer Workspace)
    and its number is given back if it was the last one. Already approved / posted: the ACE Books
    invoice is voided - stock and postings reversed - which voids this request with it. Finance,
    management or admin; whoever raised it may void it while it has not reached Finance approval."""
    actor_id = user.get("sub") if isinstance(user, dict) else str(user)
    roles = set((user.get("roles") or []) if isinstance(user, dict) else [])
    reason = (reason or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="Say why this invoice is being voided")
    from src.fin.context import system_context
    from src.fin.db import q1, tx
    from src.fin.errors import FinError
    from src.fin import sales
    with tx() as conn:
        inv = q1(conn, """SELECT id::text AS id, walk_in_id::text AS walk_in_id, invoice_number, status, created_by::text AS created_by
                          FROM frontdesk_invoices WHERE id::text=%s FOR UPDATE""", (invoice_id,))
        if not inv:
            raise HTTPException(status_code=404, detail="Invoice not found")
        if inv["status"] == "cancelled":
            raise HTTPException(status_code=409, detail="This invoice is already void")
        approved = inv["status"] in ("finance_approved", "dispatched", "completed")
        finance = bool(roles & {"admin", "finance", "management"})
        # Frontdesk voids what it raised until Finance approves it; after that it is in the books and finance voids it
        frontdesk = bool(roles & {"frontdesk", "sales"}) or inv["created_by"] == str(actor_id)
        if not finance and not (not approved and frontdesk):
            raise HTTPException(status_code=403, detail="This invoice is approved and in the books - finance voids it")
        ctx = system_context(conn, actor=str(actor_id))
        ace = q1(conn, """SELECT id::text AS id FROM fin_sales_invoices WHERE legal_entity_id=%s AND status <> 'VOID'
                          AND ((source_type='FRONTDESK' AND source_id=%s) OR invoice_number=%s) LIMIT 1""",
                 (ctx.entity_id, inv["id"], inv["invoice_number"]))
        try:
            if ace:
                sales.void_invoice(conn, ctx, ace["id"], reason)        # voids this request too
            else:
                sales.void_frontdesk_twin(conn, ctx, {"id": inv["id"], "invoice_number": inv["invoice_number"],
                                                      "source_type": "FRONTDESK", "source_id": inv["id"], "voided_at": None}, reason)
        except FinError as e:
            raise HTTPException(status_code=409, detail=e.message)
    if inv["walk_in_id"]:
        _release_frontdesk_numbers(inv["walk_in_id"], actor_id)
    try:
        audit_event("frontdesk_invoice_voided", {"reason": reason, "previous_status": inv["status"], "posted": bool(ace)},
                    actor_id=actor_id, event_class="frontdesk", action="void_invoice", subject_type="frontdesk_invoice",
                    subject_id=invoice_id)
    except Exception:
        pass
    push_frontdesk("invoice_voided", invoice_id, inv["walk_in_id"], "cancelled")
    return {"invoice_id": invoice_id, "status": "cancelled", "ace_invoice_voided": bool(ace)}


# ---------------------------------------------------------------------------
# 14. Quick Request — Centralized Customer Workspace
#    Given an existing customers.id, creates BOTH the walk-in row and the
#    invoice row in one call, inserted directly at qc_pending (bypasses
#    _transition_walk_in()'s arrived->invoiced dance -- see comment below).
# ---------------------------------------------------------------------------

_DEFAULT_PAYMENT_TERMS = "Due on Receipt"


def _customer_billing_address(contact_details: dict) -> Optional[str]:
    """Build a Bill To line from the customer's stored contact details.
    Most records keep the city inline in the address already, so only append
    it when it isn't there."""
    address = str((contact_details or {}).get("address") or "").strip()
    city = str((contact_details or {}).get("city") or "").strip()
    if not address:
        return city or None
    if city and city.lower() not in address.lower():
        return f"{address}, {city}"
    return address


def _customer_terms(metadata: dict, payment_terms_days) -> Optional[str]:
    terms = str((metadata or {}).get("terms") or "").strip()
    if terms:
        return terms
    if payment_terms_days is not None:
        return f"Net {payment_terms_days} Days"
    return None


class QuickRequestIn(BaseModel):
    items: list[dict] = Field(
        ...,
        description="List of invoice line items: [{product, quantity, unit_price, batch_number?, manufacture_date?, expiry_date?}]",
    )
    payment_method: str = Field(default="cash", description="cash | transfer | credit")
    notes: Optional[str] = None
    purpose: str = Field(default="Customer workspace request", max_length=500)
    billing_address:  Optional[str] = None
    shipping_address: Optional[str] = None
    customer_po:      Optional[str] = None
    payment_terms:    str = Field(default="Due on Receipt")
    shipping_method:  Optional[str] = None
    tax_amount:       float = Field(default=0, ge=0)
    # Charged to the customer for delivering the goods; posts to Other Income (40800) in ACE Books.
    delivery_charge:  float = Field(default=0, ge=0)
    # Discount allowed on the whole request; posts to Sales Discount (49000) in ACE Books.
    discount_amount:  float = Field(default=0, ge=0)


@router.post("/customers/{customer_id}/quick-request", status_code=201)
async def quick_request(
    customer_id: int,
    payload: QuickRequestIn,
    user_payload: dict = Depends(verify_jwt),
):
    """Raise a new invoice request for an already-identified CRM customer,
    from the Centralized Customer Workspace's 'Make New Request' action.
    Role gate matches register_walk_in's existing precedent (any
    authenticated user) -- there is no frontdesk/sales/reception role in
    this app's vocabulary to gate it more tightly with.
    """
    actor_id = user_payload.get("sub") if isinstance(user_payload, dict) else str(user_payload)

    try:
        cust_resp = (
            db.table("customers")
            .select("id,name,contact_details,metadata,payment_terms_days")
            .eq("id", customer_id).limit(1).execute()
        )
        cust_rows = cust_resp.data or []
    except Exception as exc:
        logger.error("Quick-request customer fetch error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to fetch customer")

    if not cust_rows:
        raise HTTPException(status_code=404, detail="Customer not found")
    cust = cust_rows[0]
    cd = cust.get("contact_details") or {}
    meta = cust.get("metadata") or {}

    # Fall back to what we already know about this customer when the caller
    # left these blank, so every client of this endpoint gets an accurate
    # invoice -- not just the Customer Workspace form that prefills them.
    # due_date is derived from payment_terms below, so an unset terms value
    # silently produced a wrong due date as well.
    billing_address = (payload.billing_address or "").strip() or _customer_billing_address(cd)
    shipping_address = (payload.shipping_address or "").strip() or billing_address
    payment_terms = payload.payment_terms
    if payment_terms == _DEFAULT_PAYMENT_TERMS:
        payment_terms = _customer_terms(meta, cust.get("payment_terms_days")) or payment_terms

    line_items: list[dict] = []
    total_amount = 0.0
    for item in payload.items:
        _product, _qty, _price, line_item = _extract_line_item(item)
        total_amount += line_item["line_total"]
        line_items.append(line_item)
    line_items = _fill_batch_details(line_items)
    _refuse_unsellable(line_items)

    now = _now()
    walk_in_id = str(uuid.uuid4())
    walk_in_row = {
        "id":                  walk_in_id,
        "customer_id":         customer_id,
        "customer_name":       cust.get("name") or "Unknown",
        "company_name":        None,
        "contact_phone":       cd.get("phone"),
        "email":               cd.get("email"),
        "has_appointment":     False,
        "purpose":             payload.purpose,
        "products_requested":  [it["product"] for it in line_items],
        "notes":               payload.notes,
        # Inserted directly at its target status (no transition history is kept on INSERT): straight to
        # Finance, as the client dropped the QC stage (6 Nov).
        "status":              "finance_pending",
        "registered_by":       actor_id,
        "created_at":          now,
        "updated_at":          now,
    }
    try:
        db.table("frontdesk_walk_ins").insert(walk_in_row).execute()
    except Exception as exc:
        logger.error("Quick-request walk-in insert error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to create request")

    invoice_id = str(uuid.uuid4())
    inv_row = {
        "id":               invoice_id,
        "walk_in_id":       walk_in_id,
        "customer_name":    walk_in_row["customer_name"],
        "company_name":     None,
        "items":            line_items,
        "total_amount":     round(total_amount, 2),
        "payment_method":   payload.payment_method,
        "notes":            payload.notes,
        "billing_address":  billing_address,
        "shipping_address": shipping_address,
        "customer_po":      payload.customer_po,
        "payment_terms":    payment_terms,
        "due_date":         _due_date_from_terms(payment_terms, dt.datetime.utcnow()),
        "shipping_method":  payload.shipping_method,
        "tax_amount":       round(payload.tax_amount, 2),
        "delivery_charge":  round(payload.delivery_charge, 2),
        "discount_amount":  round(min(payload.discount_amount, total_amount), 2),
        "status":           "finance_pending",
        "qc_passed":        None,
        "finance_approved": None,
        "created_by":       actor_id,
        "created_at":       now,
        "updated_at":       now,
    }
    number = _next_invoice_number()
    if number:
        inv_row["invoice_number"] = number
    try:
        resp = db.table("frontdesk_invoices").insert(inv_row).execute()
        created = (resp.data or [inv_row])[0]
    except Exception as exc:
        logger.error("Quick-request invoice insert error: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to create invoice")

    try:
        audit_event(
            "frontdesk_quick_request_created",
            {"invoice_id": invoice_id, "walk_in_id": walk_in_id, "customer_id": customer_id, "total": total_amount},
            actor_id=actor_id,
            event_class="frontdesk",
            action="quick_request",
            subject_type="invoice",
            subject_id=invoice_id,
        )
    except Exception:
        pass

    created["grand_total"] = grand_total(created)
    await _broadcast_frontdesk("invoice_finance_pending", invoice_id, walk_in_id, "finance_pending")
    _notify_finance_waiting(created, actor_id)

    return {"status": "created", "invoice": created, "walk_in_id": walk_in_id}

