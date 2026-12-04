"""Core financial integrity, exact-decimal accounting, unified double-entry
ledger, invoice versioning, refund approval, credit notes, and reconciliation.
"""
from __future__ import annotations

import hashlib
import json
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

import legacy_sql
from legacy_queries import current_ist_datetime

D_ZERO = Decimal("0")

VALID_PAYMENT_MODES = {
    "cash",
    "card",
    "upi",
    "bank",
    "bank_transfer",
    "net_banking",
    "razorpay",
    "cheque",
    "mixed_payment",
    "advance_allocation",
}

FINANCIAL_INVOICE_FIELDS = {
    "subtotal",
    "tax",
    "discount",
    "total_amount",
    "paid_amount",
    "due_amount",
    "advance_amount",
    "refunded_amount",
    "credited_amount",
    "payment_status",
    "is_cancelled",
}


def to_dec(val: Any) -> Decimal:
    """Parse any numeric/string value into an exact Decimal without rounding."""
    if val is None or val == "":
        return D_ZERO
    if isinstance(val, Decimal):
        return val
    try:
        return Decimal(str(val).strip())
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"Invalid decimal amount: {val}") from exc


def dec_str(val: Any) -> str:
    """Return exact non-scientific decimal string representation."""
    return format(to_dec(val), "f")


def _payload_hash(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def _serialize_monetary_fields(row: dict) -> dict:
    """Convert Decimal fields in a DB row dict to exact decimal strings for JSON."""
    out = dict(row)
    for k, v in list(out.items()):
        if isinstance(v, Decimal):
            out[k] = format(v, "f")
    return out


# ==============================================================================
# 1. UNIFIED DOUBLE-ENTRY FINANCIAL LEDGER (IMMUTABLE)
# ==============================================================================

def post_ledger_pair(
    cursor,
    *,
    hospital_id: int,
    entry_type: str,
    debit_account: str,
    credit_account: str,
    amount: Decimal,
    reference_type: str,
    reference_id: int,
    invoice_id: int | None = None,
    patient_id: str | None = None,
    payment_mode: str | None = None,
    transaction_ref: str | None = None,
    description: str = "",
    actor: str = "system",
) -> tuple[str, str]:
    """Insert a balanced debit + credit pair into financial_ledger."""
    amt = to_dec(amount)
    if amt <= D_ZERO:
        raise HTTPException(status_code=400, detail="Ledger entry amount must be greater than zero.")

    cursor.execute("SELECT COUNT(*) AS cnt FROM financial_ledger")
    seq = int(cursor.fetchone()["cnt"] or 0) + 1
    ts = current_ist_datetime().strftime("%y%m%d%H%M%S")
    dr_no = f"LDG-{ts}-{seq:06d}-DR"
    cr_no = f"LDG-{ts}-{seq + 1:06d}-CR"

    cursor.execute(
        """
        INSERT INTO financial_ledger (
            hospital_id, entry_no, entry_type, account_code,
            debit_amount, credit_amount, reference_type, reference_id,
            invoice_id, patient_id, payment_mode, transaction_ref, description, created_by
        ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            hospital_id, dr_no, entry_type, debit_account,
            dec_str(amt), reference_type, reference_id,
            invoice_id, patient_id, payment_mode, transaction_ref, description, actor,
        ),
    )
    cursor.execute(
        """
        INSERT INTO financial_ledger (
            hospital_id, entry_no, entry_type, account_code,
            debit_amount, credit_amount, reference_type, reference_id,
            invoice_id, patient_id, payment_mode, transaction_ref, description, created_by
        ) VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            hospital_id, cr_no, entry_type, credit_account,
            dec_str(amt), reference_type, reference_id,
            invoice_id, patient_id, payment_mode, transaction_ref, description, actor,
        ),
    )
    return dr_no, cr_no


def prevent_ledger_mutation():
    """Explicitly reject any attempt to edit or delete posted ledger entries."""
    raise HTTPException(
        status_code=403,
        detail="Posted financial ledger entries are immutable and cannot be modified or deleted. Use a reversal or adjustment entry.",
    )


def list_ledger_entries(
    db: Session,
    hospital_id: int,
    invoice_id: int | None = None,
    entry_type: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 200,
) -> dict:
    with legacy_sql.get_connection(db) as conn:
        cursor = conn.cursor()
        clauses = ["hospital_id = ?"]
        params: list[Any] = [hospital_id]
        if invoice_id is not None:
            clauses.append("invoice_id = ?")
            params.append(invoice_id)
        if entry_type:
            clauses.append("entry_type = ?")
            params.append(entry_type)
        if date_from:
            clauses.append("DATE(created_at) >= ?")
            params.append(date_from)
        if date_to:
            clauses.append("DATE(created_at) <= ?")
            params.append(date_to)
        where_sql = " AND ".join(clauses)
        cursor.execute(
            f"SELECT * FROM financial_ledger WHERE {where_sql} ORDER BY id DESC LIMIT ?",
            tuple(params + [limit]),
        )
        rows = [_serialize_monetary_fields(dict(r)) for r in cursor.fetchall()]

        cursor.execute(
            f"SELECT COALESCE(SUM(debit_amount), 0) AS total_debits, COALESCE(SUM(credit_amount), 0) AS total_credits FROM financial_ledger WHERE {where_sql}",
            tuple(params),
        )
        totals = cursor.fetchone()
        total_debits = to_dec(totals["total_debits"])
        total_credits = to_dec(totals["total_credits"])
        return {
            "entries": rows,
            "total_debits": dec_str(total_debits),
            "total_credits": dec_str(total_credits),
            "is_balanced": total_debits == total_credits,
        }


# ==============================================================================
# 2. INVOICE INTEGRITY, VERSIONING, CORRECTION, CANCELLATION & DELETE GUARD
# ==============================================================================

def record_invoice_version(
    cursor,
    *,
    hospital_id: int,
    invoice_id: int,
    action: str,
    reason: str | None,
    actor: str,
) -> int:
    cursor.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,))
    inv = cursor.fetchone()
    if not inv:
        raise HTTPException(status_code=404, detail="Invoice not found.")
    inv_dict = _serialize_monetary_fields(dict(inv))
    next_version = int(inv_dict.get("version") or 0) + 1
    cursor.execute("UPDATE invoices SET version = ? WHERE id = ?", (next_version, invoice_id))
    inv_dict["version"] = next_version
    cursor.execute(
        """
        INSERT INTO invoice_versions (hospital_id, invoice_id, version, action, snapshot_json, reason, changed_by)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (hospital_id, invoice_id, next_version, action, json.dumps(inv_dict, default=str), reason, actor),
    )
    return next_version


def get_invoice_history(db: Session, hospital_id: int, invoice_id: int) -> dict:
    with legacy_sql.get_connection(db) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM invoices WHERE id = ? AND hospital_id = ?", (invoice_id, hospital_id))
        inv = cursor.fetchone()
        if not inv:
            raise HTTPException(status_code=404, detail="Invoice not found.")
        cursor.execute(
            "SELECT * FROM invoice_versions WHERE invoice_id = ? AND hospital_id = ? ORDER BY version DESC",
            (invoice_id, hospital_id),
        )
        versions = [dict(r) for r in cursor.fetchall()]
        cursor.execute(
            "SELECT * FROM invoice_payments WHERE invoice_id = ? ORDER BY id ASC",
            (invoice_id,),
        )
        payments = [_serialize_monetary_fields(dict(r)) for r in cursor.fetchall()]
        cursor.execute(
            "SELECT * FROM credit_notes WHERE invoice_id = ? AND hospital_id = ? ORDER BY id DESC",
            (invoice_id, hospital_id),
        )
        credit_notes = [_serialize_monetary_fields(dict(r)) for r in cursor.fetchall()]
        return {
            "invoice": _serialize_monetary_fields(dict(inv)),
            "versions": versions,
            "payments": payments,
            "credit_notes": credit_notes,
        }


def update_invoice_metadata_only(db: Session, hospital_id: int, invoice_id: int, data: dict, user: dict) -> dict:
    """Allow updating non-financial metadata only; reject direct modification of posted financial balances."""
    blocked = sorted(k for k in data.keys() if k in FINANCIAL_INVOICE_FIELDS)
    if blocked:
        raise HTTPException(
            status_code=400,
            detail=f"Direct modification of posted financial fields ({', '.join(blocked)}) is not allowed. Use payment, correction, credit note, or cancellation endpoints.",
        )

    actor = user.get("username") or "system"
    with legacy_sql.get_connection(db) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM invoices WHERE id = ? AND hospital_id = ? FOR UPDATE", (invoice_id, hospital_id))
        existing = cursor.fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Invoice not found.")
        if existing["is_cancelled"]:
            raise HTTPException(status_code=409, detail="Cancelled invoices cannot be edited.")

        cursor.execute(
            """
            UPDATE invoices
            SET patient_id = ?,
                module = ?,
                doctor_name = ?,
                clinic_name = ?,
                referral_source = ?
            WHERE id = ? AND hospital_id = ?
            """,
            (
                data.get("patient_id", existing["patient_id"]),
                str(data.get("module", existing["module"])).upper(),
                data.get("doctor_name", existing["doctor_name"]),
                data.get("clinic_name", existing["clinic_name"]),
                data.get("referral_source", existing["referral_source"]),
                invoice_id,
                hospital_id,
            ),
        )
        version = record_invoice_version(
            cursor,
            hospital_id=hospital_id,
            invoice_id=invoice_id,
            action="metadata_updated",
            reason=str(data.get("reason") or "Metadata updated"),
            actor=actor,
        )
        conn.commit()
        return {"status": "ok", "invoice_id": invoice_id, "version": version}


def correct_invoice_controlled(db: Session, hospital_id: int, invoice_id: int, data: dict, user: dict) -> dict:
    """Controlled invoice financial correction with mandatory reason, version tracking, and ledger adjustment."""
    reason = str(data.get("reason") or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="A correction reason is required.")

    actor = user.get("username") or "system"
    with legacy_sql.get_connection(db) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM invoices WHERE id = ? AND hospital_id = ? FOR UPDATE", (invoice_id, hospital_id))
        inv = cursor.fetchone()
        if not inv:
            raise HTTPException(status_code=404, detail="Invoice not found.")
        if inv["is_cancelled"]:
            raise HTTPException(status_code=409, detail="Cannot correct a cancelled invoice.")

        old_total = to_dec(inv["total_amount"])
        new_subtotal = to_dec(data.get("subtotal", inv["subtotal"]))
        new_tax = to_dec(data.get("tax", inv["tax"]))
        new_discount = to_dec(data.get("discount", inv["discount"]))
        new_total = to_dec(data.get("total_amount", new_subtotal + new_tax - new_discount))
        if new_total < D_ZERO:
            raise HTTPException(status_code=400, detail="Corrected total_amount cannot be negative.")

        paid = to_dec(inv["paid_amount"])
        adv = to_dec(inv["advance_amount"])
        ref = to_dec(inv["refunded_amount"])
        cred = to_dec(inv.get("credited_amount") or 0)
        net_settled = max(D_ZERO, paid + adv + cred - ref)
        new_due = max(D_ZERO, new_total - net_settled)
        new_status = "paid" if new_due == D_ZERO else ("partial" if net_settled > D_ZERO else "due")

        cursor.execute(
            """
            UPDATE invoices
            SET subtotal = ?, tax = ?, discount = ?, total_amount = ?, due_amount = ?, payment_status = ?
            WHERE id = ? AND hospital_id = ?
            """,
            (dec_str(new_subtotal), dec_str(new_tax), dec_str(new_discount), dec_str(new_total), dec_str(new_due), new_status, invoice_id, hospital_id),
        )

        delta = new_total - old_total
        if delta > D_ZERO:
            post_ledger_pair(
                cursor,
                hospital_id=hospital_id,
                entry_type="adjustment",
                debit_account="1100-ACCOUNTS-RECEIVABLE",
                credit_account="4000-HOSPITAL-REVENUE",
                amount=delta,
                reference_type="invoice",
                reference_id=invoice_id,
                invoice_id=invoice_id,
                patient_id=inv["patient_id"],
                description=f"Invoice correction (+): {reason}",
                actor=actor,
            )
        elif delta < D_ZERO:
            post_ledger_pair(
                cursor,
                hospital_id=hospital_id,
                entry_type="adjustment",
                debit_account="4000-HOSPITAL-REVENUE",
                credit_account="1100-ACCOUNTS-RECEIVABLE",
                amount=abs(delta),
                reference_type="invoice",
                reference_id=invoice_id,
                invoice_id=invoice_id,
                patient_id=inv["patient_id"],
                description=f"Invoice correction (-): {reason}",
                actor=actor,
            )

        version = record_invoice_version(
            cursor,
            hospital_id=hospital_id,
            invoice_id=invoice_id,
            action="corrected",
            reason=reason,
            actor=actor,
        )
        conn.commit()
        return {
            "status": "ok",
            "invoice_id": invoice_id,
            "version": version,
            "total_amount": dec_str(new_total),
            "due_amount": dec_str(new_due),
            "payment_status": new_status,
        }


def cancel_or_reverse_invoice(db: Session, hospital_id: int, invoice_id: int, reason: str, user: dict) -> dict:
    clean_reason = str(reason or "").strip()
    if not clean_reason:
        raise HTTPException(status_code=400, detail="A cancellation reason is required.")

    actor = user.get("username") or "system"
    with legacy_sql.get_connection(db) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM invoices WHERE id = ? AND hospital_id = ? FOR UPDATE", (invoice_id, hospital_id))
        inv = cursor.fetchone()
        if not inv:
            raise HTTPException(status_code=404, detail="Invoice not found.")
        if inv["is_cancelled"]:
            raise HTTPException(status_code=409, detail="Invoice is already cancelled.")

        net_paid = to_dec(inv["paid_amount"]) - to_dec(inv["refunded_amount"])
        if net_paid > D_ZERO:
            raise HTTPException(
                status_code=409,
                detail="Cannot cancel an invoice with active unrefunded payments. Process a refund or credit note first.",
            )

        total_amt = to_dec(inv["total_amount"])
        cursor.execute(
            """
            UPDATE invoices
            SET is_cancelled = TRUE,
                cancelled_at = CURRENT_TIMESTAMP,
                cancelled_by = ?,
                cancellation_reason = ?,
                due_amount = 0,
                payment_status = 'cancelled'
            WHERE id = ? AND hospital_id = ?
            """,
            (actor, clean_reason, invoice_id, hospital_id),
        )
        if total_amt > D_ZERO:
            post_ledger_pair(
                cursor,
                hospital_id=hospital_id,
                entry_type="reversal",
                debit_account="4000-HOSPITAL-REVENUE",
                credit_account="1100-ACCOUNTS-RECEIVABLE",
                amount=total_amt,
                reference_type="invoice",
                reference_id=invoice_id,
                invoice_id=invoice_id,
                patient_id=inv["patient_id"],
                description=f"Invoice cancellation: {clean_reason}",
                actor=actor,
            )
        version = record_invoice_version(
            cursor,
            hospital_id=hospital_id,
            invoice_id=invoice_id,
            action="cancelled",
            reason=clean_reason,
            actor=actor,
        )
        conn.commit()
        return {"status": "cancelled", "invoice_id": invoice_id, "version": version}


def delete_invoice_safe(db: Session, hospital_id: int, invoice_id: int) -> bool:
    """Prevent deletion of any invoice with financial transactions."""
    with legacy_sql.get_connection(db) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM invoices WHERE id = ? AND hospital_id = ? FOR UPDATE", (invoice_id, hospital_id))
        inv = cursor.fetchone()
        if not inv:
            return False

        for tbl, col in (
            ("invoice_payments", "invoice_id"),
            ("receipt_invoice_allocations", "invoice_id"),
            ("advance_allocations", "invoice_id"),
            ("refund_requests", "invoice_id"),
            ("credit_notes", "invoice_id"),
            ("financial_ledger", "invoice_id"),
        ):
            cursor.execute(f"SELECT 1 FROM {tbl} WHERE {col} = ? LIMIT 1", (invoice_id,))
            if cursor.fetchone():
                raise HTTPException(
                    status_code=409,
                    detail="Cannot delete an invoice that has financial transactions. Cancel or reverse it instead.",
                )

        if (
            to_dec(inv["paid_amount"]) > D_ZERO
            or to_dec(inv["advance_amount"]) > D_ZERO
            or to_dec(inv["refunded_amount"]) > D_ZERO
            or to_dec(inv.get("credited_amount") or 0) > D_ZERO
        ):
            raise HTTPException(
                status_code=409,
                detail="Cannot delete an invoice with settled, credited, or refunded balances.",
            )

        cursor.execute("DELETE FROM invoice_versions WHERE invoice_id = ?", (invoice_id,))
        if inv["invoice_no"]:
            cursor.execute("DELETE FROM diagnostics WHERE invoice_no = ?", (inv["invoice_no"],))
        cursor.execute("DELETE FROM invoices WHERE id = ? AND hospital_id = ?", (invoice_id, hospital_id))
        deleted = cursor.rowcount > 0
        conn.commit()
        return deleted


# ==============================================================================
# 3. ATOMIC PAYMENT MANAGEMENT (EXACT DECIMALS + IDEMPOTENCY + LEDGER)
# ==============================================================================

def record_payment_atomic(
    db: Session,
    hospital_id: int,
    invoice_id: int,
    data: dict,
    user: dict,
    idempotency_key: str | None = None,
) -> dict:
    amount = to_dec(data.get("amount"))
    if amount <= D_ZERO:
        raise HTTPException(status_code=400, detail="Payment amount must be greater than zero.")

    mode = str(data.get("payment_mode") or "cash").strip().lower()
    if mode not in VALID_PAYMENT_MODES:
        raise HTTPException(status_code=400, detail=f"Unsupported payment mode: {mode}")

    actor = user.get("username") or "system"
    gateway_ref = str(data.get("gateway_ref") or "").strip() or None
    idem_key = (idempotency_key or data.get("idempotency_key") or "").strip() or None

    with legacy_sql.get_connection(db) as conn:
        cursor = conn.cursor()
        if idem_key:
            cursor.execute(
                "SELECT id, amount, payment_mode FROM invoice_payments WHERE hospital_id = ? AND idempotency_key = ?",
                (hospital_id, idem_key),
            )
            dup = cursor.fetchone()
            if dup:
                return {
                    "payment_id": dup["id"],
                    "amount": dec_str(dup["amount"]),
                    "payment_mode": dup["payment_mode"],
                    "idempotent_replay": True,
                }

        cursor.execute("SELECT * FROM invoices WHERE id = ? AND hospital_id = ? FOR UPDATE", (invoice_id, hospital_id))
        inv = cursor.fetchone()
        if not inv:
            raise HTTPException(status_code=404, detail="Invoice not found.")
        if inv["is_cancelled"]:
            raise HTTPException(status_code=409, detail="Cannot record payment against a cancelled invoice.")

        total_amt = to_dec(inv["total_amount"])
        paid_before = to_dec(inv["paid_amount"])
        adv_amt = to_dec(inv["advance_amount"])
        ref_amt = to_dec(inv["refunded_amount"])
        cred_amt = to_dec(inv.get("credited_amount") or 0)
        due_before = max(D_ZERO, total_amt - max(D_ZERO, paid_before + adv_amt + cred_amt - ref_amt))

        if due_before <= D_ZERO:
            raise HTTPException(status_code=409, detail="This invoice is already fully settled.")
        if amount > due_before:
            raise HTTPException(
                status_code=400,
                detail=f"Payment amount {dec_str(amount)} exceeds remaining invoice balance {dec_str(due_before)}.",
            )

        paid_total = paid_before + amount
        due_total = max(D_ZERO, total_amt - max(D_ZERO, paid_total + adv_amt + cred_amt - ref_amt))
        status = "paid" if due_total == D_ZERO else "partial"

        cursor.execute(
            """
            INSERT INTO invoice_payments (
                hospital_id, invoice_id, amount, payment_mode, gateway_ref,
                converted_from_mode, converted_to_mode, idempotency_key, created_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING id
            """,
            (
                hospital_id, invoice_id, dec_str(amount), mode, gateway_ref,
                data.get("converted_from_mode"), data.get("converted_to_mode"),
                idem_key, actor,
            ),
        )
        payment_id = cursor.fetchone()["id"]

        cursor.execute(
            "UPDATE invoices SET paid_amount = ?, due_amount = ?, payment_status = ? WHERE id = ? AND hospital_id = ?",
            (dec_str(paid_total), dec_str(due_total), status, invoice_id, hospital_id),
        )

        if str(inv["module"] or "").upper() in ("LAB", "DIAGNOSTICS", "DIAGNOSTIC") and inv["invoice_no"]:
            cursor.execute(
                "UPDATE diagnostics SET paid_amount = ?, due_amount = ?, status = ?, payment_mode = ? WHERE invoice_no = ?",
                (dec_str(paid_total), dec_str(due_total), status, mode, inv["invoice_no"]),
            )

        debit_acct = "1010-CASH-DRAWER" if mode == "cash" else "1020-BANK-GATEWAY"
        post_ledger_pair(
            cursor,
            hospital_id=hospital_id,
            entry_type="payment",
            debit_account=debit_acct,
            credit_account="1100-ACCOUNTS-RECEIVABLE",
            amount=amount,
            reference_type="invoice_payment",
            reference_id=payment_id,
            invoice_id=invoice_id,
            patient_id=inv["patient_id"],
            payment_mode=mode,
            transaction_ref=gateway_ref,
            description=f"Payment against {inv['invoice_no']}",
            actor=actor,
        )

        record_invoice_version(
            cursor,
            hospital_id=hospital_id,
            invoice_id=invoice_id,
            action="payment",
            reason=f"Payment #{payment_id} ({mode})",
            actor=actor,
        )
        conn.commit()
        return {
            "payment_id": payment_id,
            "invoice_id": invoice_id,
            "amount": dec_str(amount),
            "paid_amount": dec_str(paid_total),
            "due_amount": dec_str(due_total),
            "payment_status": status,
        }


def create_invoice_and_payment_atomic(
    db: Session,
    hospital_id: int,
    invoice_data: dict,
    payment_data: dict | None,
    user: dict,
    idempotency_key: str | None = None,
) -> dict:
    """Create invoice + optional initial payment + ledger entries in a single atomic transaction."""
    actor = user.get("username") or "system"
    subtotal = to_dec(invoice_data.get("subtotal", 0))
    tax = to_dec(invoice_data.get("tax", 0))
    discount = to_dec(invoice_data.get("discount", 0))
    total_amount = to_dec(invoice_data.get("total_amount", 0))
    if total_amount < D_ZERO:
        raise HTTPException(status_code=400, detail="total_amount cannot be negative.")

    pay_amt = to_dec((payment_data or {}).get("amount", 0))
    if payment_data and pay_amt <= D_ZERO:
        raise HTTPException(status_code=400, detail="Payment amount must be greater than zero.")
    if pay_amt > total_amount:
        raise HTTPException(status_code=400, detail="Initial payment cannot exceed invoice total.")

    pay_mode = str((payment_data or {}).get("payment_mode") or "cash").strip().lower()
    if payment_data and pay_mode not in VALID_PAYMENT_MODES:
        raise HTTPException(status_code=400, detail=f"Unsupported payment mode: {pay_mode}")

    idem_key = (idempotency_key or (payment_data or {}).get("idempotency_key") or "").strip() or None

    with legacy_sql.get_connection(db) as conn:
        cursor = conn.cursor()
        if idem_key:
            cursor.execute(
                "SELECT id, invoice_id, amount FROM invoice_payments WHERE hospital_id = ? AND idempotency_key = ?",
                (hospital_id, idem_key),
            )
            dup = cursor.fetchone()
            if dup:
                return {
                    "invoice_id": dup["invoice_id"],
                    "payment_id": dup["id"],
                    "amount": dec_str(dup["amount"]),
                    "idempotent_replay": True,
                }

        due_amount = max(D_ZERO, total_amount - pay_amt)
        status = "paid" if (total_amount > D_ZERO and due_amount == D_ZERO) else ("partial" if pay_amt > D_ZERO else "due")

        cursor.execute(
            """
            INSERT INTO invoices (
                hospital_id, invoice_no, patient_id, module, doctor_name, clinic_name, referral_source,
                subtotal, tax, discount, total_amount, paid_amount, due_amount, payment_status, created_by,
                advance_amount, refunded_amount, credited_amount
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0)
            RETURNING id
            """,
            (
                hospital_id,
                invoice_data["invoice_no"],
                invoice_data.get("patient_id"),
                str(invoice_data.get("module") or "OP").upper(),
                invoice_data.get("doctor_name"),
                invoice_data.get("clinic_name"),
                invoice_data.get("referral_source"),
                dec_str(subtotal),
                dec_str(tax),
                dec_str(discount),
                dec_str(total_amount),
                dec_str(pay_amt),
                dec_str(due_amount),
                status,
                actor,
            ),
        )
        invoice_id = cursor.fetchone()["id"]

        if total_amount > D_ZERO:
            post_ledger_pair(
                cursor,
                hospital_id=hospital_id,
                entry_type="invoice_post",
                debit_account="1100-ACCOUNTS-RECEIVABLE",
                credit_account="4000-HOSPITAL-REVENUE",
                amount=total_amount,
                reference_type="invoice",
                reference_id=invoice_id,
                invoice_id=invoice_id,
                patient_id=invoice_data.get("patient_id"),
                description=f"Invoice {invoice_data['invoice_no']} posted",
                actor=actor,
            )

        payment_id = None
        if payment_data and pay_amt > D_ZERO:
            gw_ref = str(payment_data.get("gateway_ref") or "").strip() or None
            cursor.execute(
                """
                INSERT INTO invoice_payments (
                    hospital_id, invoice_id, amount, payment_mode, gateway_ref,
                    converted_from_mode, converted_to_mode, idempotency_key, created_by
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                RETURNING id
                """,
                (
                    hospital_id, invoice_id, dec_str(pay_amt), pay_mode, gw_ref,
                    payment_data.get("converted_from_mode"), payment_data.get("converted_to_mode"),
                    idem_key, actor,
                ),
            )
            payment_id = cursor.fetchone()["id"]
            debit_acct = "1010-CASH-DRAWER" if pay_mode == "cash" else "1020-BANK-GATEWAY"
            post_ledger_pair(
                cursor,
                hospital_id=hospital_id,
                entry_type="payment",
                debit_account=debit_acct,
                credit_account="1100-ACCOUNTS-RECEIVABLE",
                amount=pay_amt,
                reference_type="invoice_payment",
                reference_id=payment_id,
                invoice_id=invoice_id,
                patient_id=invoice_data.get("patient_id"),
                payment_mode=pay_mode,
                transaction_ref=gw_ref,
                description=f"Initial payment against {invoice_data['invoice_no']}",
                actor=actor,
            )

        record_invoice_version(
            cursor,
            hospital_id=hospital_id,
            invoice_id=invoice_id,
            action="created",
            reason="Invoice created",
            actor=actor,
        )
        conn.commit()
        return {
            "invoice_id": invoice_id,
            "invoice_no": invoice_data["invoice_no"],
            "payment_id": payment_id,
            "total_amount": dec_str(total_amount),
            "paid_amount": dec_str(pay_amt),
            "due_amount": dec_str(due_amount),
            "payment_status": status,
        }


# ==============================================================================
# 4. INVOICE REFUND WORKFLOW (MAKER-CHECKER + REVERSALS + LEDGER)
# ==============================================================================

def _get_approval_rule(cursor, hospital_id: int, operation_type: str) -> tuple[Decimal, bool]:
    cursor.execute(
        "SELECT auto_approve_limit, maker_checker_required FROM financial_approval_config WHERE hospital_id = ? AND operation_type = ?",
        (hospital_id, operation_type),
    )
    row = cursor.fetchone()
    if not row:
        return D_ZERO, True
    return to_dec(row["auto_approve_limit"]), bool(row["maker_checker_required"])


def request_invoice_refund(
    db: Session,
    hospital_id: int,
    payload: dict,
    user: dict,
    idempotency_key: str | None = None,
) -> dict:
    invoice_id = payload.get("invoice_id")
    payment_id = payload.get("original_payment_id")
    amount = to_dec(payload.get("amount"))
    reason = str(payload.get("reason") or "").strip()
    refund_method = str(payload.get("refund_method") or "cash").strip().lower()
    notes = str(payload.get("notes") or "").strip()

    if not invoice_id:
        raise HTTPException(status_code=400, detail="invoice_id is required.")
    if amount <= D_ZERO:
        raise HTTPException(status_code=400, detail="Refund amount must be greater than zero.")
    if not reason:
        raise HTTPException(status_code=400, detail="Refund reason is required.")

    actor = user.get("username") or "system"
    idem_key = (idempotency_key or payload.get("idempotency_key") or "").strip() or None

    with legacy_sql.get_connection(db) as conn:
        cursor = conn.cursor()
        if idem_key:
            cursor.execute(
                "SELECT id, refund_no, status, amount FROM refund_requests WHERE hospital_id = ? AND idempotency_key = ?",
                (hospital_id, idem_key),
            )
            dup = cursor.fetchone()
            if dup:
                return {
                    "refund_id": dup["id"],
                    "refund_no": dup["refund_no"],
                    "status": dup["status"],
                    "amount": dec_str(dup["amount"]),
                    "idempotent_replay": True,
                }

        cursor.execute("SELECT * FROM invoices WHERE id = ? AND hospital_id = ? FOR UPDATE", (invoice_id, hospital_id))
        inv = cursor.fetchone()
        if not inv:
            raise HTTPException(status_code=404, detail="Invoice not found.")

        if payment_id:
            cursor.execute(
                "SELECT * FROM invoice_payments WHERE id = ? AND invoice_id = ?",
                (payment_id, invoice_id),
            )
            pay_row = cursor.fetchone()
            if not pay_row or to_dec(pay_row["amount"]) <= D_ZERO:
                raise HTTPException(status_code=404, detail="Original payment not found for this invoice.")

        paid_amt = to_dec(inv["paid_amount"])
        refunded_amt = to_dec(inv["refunded_amount"])
        cursor.execute(
            """
            SELECT COALESCE(SUM(amount), 0) AS pending
            FROM refund_requests
            WHERE invoice_id = ? AND hospital_id = ? AND status IN ('awaiting_approval', 'approved') AND is_reversed = FALSE
            """,
            (invoice_id, hospital_id),
        )
        pending_amt = to_dec(cursor.fetchone()["pending"])
        eligible = max(D_ZERO, paid_amt - refunded_amt - pending_amt)
        if amount > eligible:
            raise HTTPException(
                status_code=409,
                detail=f"Requested refund {dec_str(amount)} exceeds eligible paid amount {dec_str(eligible)}.",
            )

        cursor.execute("SELECT COUNT(*) AS cnt FROM refund_requests")
        seq = int(cursor.fetchone()["cnt"] or 0) + 1
        refund_no = f"RF-{seq:05d}"

        cursor.execute(
            """
            INSERT INTO refund_requests (
                hospital_id, refund_no, patient_id, invoice_id, original_payment_id,
                refund_type, amount, reason, refund_method, notes, status, requested_by, idempotency_key
            ) VALUES (?, ?, ?, ?, ?, 'invoice_payment', ?, ?, ?, ?, 'awaiting_approval', ?, ?)
            RETURNING id
            """,
            (
                hospital_id, refund_no, inv["patient_id"], invoice_id, payment_id,
                dec_str(amount), reason, refund_method, notes, actor, idem_key,
            ),
        )
        refund_id = cursor.fetchone()["id"]
        conn.commit()
        return {
            "refund_id": refund_id,
            "refund_no": refund_no,
            "status": "awaiting_approval",
            "amount": dec_str(amount),
            "eligible_remaining": dec_str(eligible - amount),
        }


def approve_refund_with_maker_checker(db: Session, hospital_id: int, refund_id: int, user: dict) -> dict:
    actor = user.get("username") or "system"
    with legacy_sql.get_connection(db) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM refund_requests WHERE id = ? AND hospital_id = ? FOR UPDATE", (refund_id, hospital_id))
        req = cursor.fetchone()
        if not req:
            raise HTTPException(status_code=404, detail="Refund request not found.")
        if req["status"] != "awaiting_approval":
            raise HTTPException(status_code=409, detail=f"Cannot approve refund in status '{req['status']}'.")

        _, maker_checker = _get_approval_rule(cursor, hospital_id, "refund")
        if maker_checker and req["requested_by"] == actor:
            raise HTTPException(
                status_code=403,
                detail="Maker-checker policy: you cannot approve a refund request you created.",
            )

        cursor.execute(
            "UPDATE refund_requests SET status = 'approved', approved_by = ?, approved_at = CURRENT_TIMESTAMP WHERE id = ? AND hospital_id = ?",
            (actor, refund_id, hospital_id),
        )
        conn.commit()
        return {"success": True, "refund_id": refund_id, "status": "approved", "approved_by": actor}


def pay_invoice_refund(db: Session, hospital_id: int, refund_id: int, payment_ref: str, user: dict) -> dict:
    actor = user.get("username") or "system"
    with legacy_sql.get_connection(db) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM refund_requests WHERE id = ? AND hospital_id = ? FOR UPDATE", (refund_id, hospital_id))
        req = cursor.fetchone()
        if not req:
            raise HTTPException(status_code=404, detail="Refund request not found.")
        if req["status"] != "approved":
            raise HTTPException(status_code=409, detail=f"Refund request is '{req['status']}', expected 'approved'.")

        amt = to_dec(req["amount"])
        inv_id = req["invoice_id"]
        if not inv_id:
            raise HTTPException(status_code=400, detail="Refund request is not linked to an invoice.")

        cursor.execute("SELECT * FROM invoices WHERE id = ? AND hospital_id = ? FOR UPDATE", (inv_id, hospital_id))
        inv = cursor.fetchone()
        if not inv:
            raise HTTPException(status_code=404, detail="Linked invoice not found.")

        paid_amt = to_dec(inv["paid_amount"])
        ref_amt = to_dec(inv["refunded_amount"])
        if amt > max(D_ZERO, paid_amt - ref_amt):
            raise HTTPException(status_code=409, detail="Refund exceeds remaining refundable paid balance.")

        # Active cashier session (if open)
        cursor.execute(
            "SELECT id FROM cashier_sessions WHERE cashier_username = ? AND status = 'open' ORDER BY opened_at DESC LIMIT 1",
            (actor,),
        )
        sess = cursor.fetchone()
        session_id = sess["id"] if sess else None

        now_ist = current_ist_datetime()
        cursor.execute("SELECT COUNT(*) AS cnt FROM financial_receipts")
        rcp_seq = int(cursor.fetchone()["cnt"] or 0) + 1
        voucher_no = f"VCH-{now_ist.strftime('%y%m%d%H%M%S')}-{rcp_seq:04d}"

        cursor.execute(
            """
            INSERT INTO financial_receipts (hospital_id, receipt_no, receipt_type, patient_id, total_amount, cashier_session_id, notes, created_by)
            VALUES (?, ?, 'refund_voucher', ?, ?, ?, ?, ?)
            RETURNING id
            """,
            (hospital_id, voucher_no, req["patient_id"], dec_str(amt), session_id, f"Refund payout for {req['refund_no']}", actor),
        )
        voucher_id = cursor.fetchone()["id"]

        mode = str(req["refund_method"] or "cash").strip().lower()
        if mode not in VALID_PAYMENT_MODES:
            mode = "cash"
        cursor.execute(
            "INSERT INTO receipt_payment_lines (receipt_id, payment_mode, amount, transaction_ref) VALUES (?, ?, ?, ?)",
            (voucher_id, mode if mode != "bank" else "bank_transfer", dec_str(amt), payment_ref or ""),
        )

        # Negative payment entry linked to original invoice
        cursor.execute(
            """
            INSERT INTO invoice_payments (hospital_id, invoice_id, amount, payment_mode, gateway_ref, created_by)
            VALUES (?, ?, ?, ?, ?, ?)
            RETURNING id
            """,
            (hospital_id, inv_id, dec_str(-amt), mode, f"REFUND:{req['refund_no']}", actor),
        )

        new_refunded = ref_amt + amt
        total_amt = to_dec(inv["total_amount"])
        adv_amt = to_dec(inv["advance_amount"])
        cred_amt = to_dec(inv.get("credited_amount") or 0)
        net_settled = max(D_ZERO, paid_amt + adv_amt + cred_amt - new_refunded)
        new_due = max(D_ZERO, total_amt - net_settled)
        new_status = "refunded" if new_refunded >= paid_amt else ("paid" if new_due == D_ZERO else "partial")

        cursor.execute(
            "UPDATE invoices SET refunded_amount = ?, due_amount = ?, payment_status = ? WHERE id = ? AND hospital_id = ?",
            (dec_str(new_refunded), dec_str(new_due), new_status, inv_id, hospital_id),
        )

        if mode == "cash" and session_id:
            cursor.execute(
                "UPDATE cashier_sessions SET cash_refunded = cash_refunded + ? WHERE id = ?",
                (dec_str(amt), session_id),
            )

        credit_acct = "1010-CASH-DRAWER" if mode == "cash" else "1020-BANK-GATEWAY"
        post_ledger_pair(
            cursor,
            hospital_id=hospital_id,
            entry_type="refund",
            debit_account="1100-ACCOUNTS-RECEIVABLE",
            credit_account=credit_acct,
            amount=amt,
            reference_type="refund_request",
            reference_id=refund_id,
            invoice_id=inv_id,
            patient_id=req["patient_id"],
            payment_mode=mode,
            transaction_ref=payment_ref or voucher_no,
            description=f"Refund {req['refund_no']} paid ({voucher_no})",
            actor=actor,
        )

        cursor.execute(
            """
            UPDATE refund_requests
            SET status = 'paid', paid_by = ?, paid_at = CURRENT_TIMESTAMP,
                payment_ref = ?, voucher_receipt_id = ?, cashier_session_id = ?
            WHERE id = ? AND hospital_id = ?
            """,
            (actor, payment_ref, voucher_id, session_id, refund_id, hospital_id),
        )
        record_invoice_version(
            cursor,
            hospital_id=hospital_id,
            invoice_id=inv_id,
            action="refund",
            reason=f"Refund {req['refund_no']} paid",
            actor=actor,
        )
        conn.commit()
        return {
            "success": True,
            "refund_id": refund_id,
            "voucher_no": voucher_no,
            "amount": dec_str(amt),
            "status": "paid",
        }


def reverse_paid_refund(db: Session, hospital_id: int, refund_id: int, reason: str, user: dict) -> dict:
    clean_reason = str(reason or "").strip()
    if not clean_reason:
        raise HTTPException(status_code=400, detail="A reversal reason is required.")
    actor = user.get("username") or "system"

    with legacy_sql.get_connection(db) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM refund_requests WHERE id = ? AND hospital_id = ? FOR UPDATE", (refund_id, hospital_id))
        req = cursor.fetchone()
        if not req:
            raise HTTPException(status_code=404, detail="Refund request not found.")
        if req["status"] != "paid":
            raise HTTPException(status_code=409, detail="Only paid refunds can be reversed.")
        if req["is_reversed"]:
            raise HTTPException(status_code=409, detail="This refund has already been reversed.")

        amt = to_dec(req["amount"])
        inv_id = req["invoice_id"]
        if inv_id:
            cursor.execute("SELECT * FROM invoices WHERE id = ? AND hospital_id = ? FOR UPDATE", (inv_id, hospital_id))
            inv = cursor.fetchone()
            if inv:
                new_ref = max(D_ZERO, to_dec(inv["refunded_amount"]) - amt)
                paid_amt = to_dec(inv["paid_amount"])
                adv_amt = to_dec(inv["advance_amount"])
                cred_amt = to_dec(inv.get("credited_amount") or 0)
                total_amt = to_dec(inv["total_amount"])
                net_settled = max(D_ZERO, paid_amt + adv_amt + cred_amt - new_ref)
                new_due = max(D_ZERO, total_amt - net_settled)
                new_status = "paid" if new_due == D_ZERO else ("partial" if net_settled > D_ZERO else "due")
                cursor.execute(
                    "UPDATE invoices SET refunded_amount = ?, due_amount = ?, payment_status = ? WHERE id = ? AND hospital_id = ?",
                    (dec_str(new_ref), dec_str(new_due), new_status, inv_id, hospital_id),
                )
                cursor.execute(
                    """
                    INSERT INTO invoice_payments (hospital_id, invoice_id, amount, payment_mode, gateway_ref, is_reversal, created_by)
                    VALUES (?, ?, ?, ?, ?, TRUE, ?)
                    """,
                    (hospital_id, inv_id, dec_str(amt), str(req["refund_method"] or "cash").lower(), f"REVERSAL:{req['refund_no']}", actor),
                )
                record_invoice_version(
                    cursor,
                    hospital_id=hospital_id,
                    invoice_id=inv_id,
                    action="reversed",
                    reason=f"Refund {req['refund_no']} reversed: {clean_reason}",
                    actor=actor,
                )

        mode = str(req["refund_method"] or "cash").strip().lower()
        debit_acct = "1010-CASH-DRAWER" if mode == "cash" else "1020-BANK-GATEWAY"
        post_ledger_pair(
            cursor,
            hospital_id=hospital_id,
            entry_type="reversal",
            debit_account=debit_acct,
            credit_account="1100-ACCOUNTS-RECEIVABLE",
            amount=amt,
            reference_type="refund_reversal",
            reference_id=refund_id,
            invoice_id=inv_id,
            patient_id=req["patient_id"],
            payment_mode=mode,
            transaction_ref=req["refund_no"],
            description=f"Reversal of refund {req['refund_no']}: {clean_reason}",
            actor=actor,
        )

        cursor.execute(
            """
            UPDATE refund_requests
            SET is_reversed = TRUE, reversed_by = ?, reversed_at = CURRENT_TIMESTAMP, reversal_reason = ?
            WHERE id = ? AND hospital_id = ?
            """,
            (actor, clean_reason, refund_id, hospital_id),
        )
        conn.commit()
        return {"success": True, "refund_id": refund_id, "is_reversed": True, "amount": dec_str(amt)}


# ==============================================================================
# 5. CREDIT NOTE MANAGEMENT (SEQUENTIAL + GST + STATUS WORKFLOW + LEDGER)
# ==============================================================================

def create_credit_note(
    db: Session,
    hospital_id: int,
    payload: dict,
    user: dict,
    idempotency_key: str | None = None,
) -> dict:
    invoice_id = payload.get("invoice_id")
    reason = str(payload.get("reason") or "").strip()
    if not invoice_id:
        raise HTTPException(status_code=400, detail="invoice_id is required.")
    if not reason:
        raise HTTPException(status_code=400, detail="reason is required.")

    subtotal = to_dec(payload.get("subtotal"))
    gst_rate = to_dec(payload.get("gst_rate", 0))
    cgst_amt = to_dec(payload.get("cgst_amount", 0))
    sgst_amt = to_dec(payload.get("sgst_amount", 0))
    igst_amt = to_dec(payload.get("igst_amount", 0))

    if gst_rate > D_ZERO and cgst_amt == D_ZERO and sgst_amt == D_ZERO and igst_amt == D_ZERO:
        half_rate = gst_rate / Decimal("200")
        cgst_amt = subtotal * half_rate
        sgst_amt = subtotal * half_rate

    gst_amount = cgst_amt + sgst_amt + igst_amt
    total_amount = to_dec(payload.get("total_amount")) if payload.get("total_amount") not in (None, "") else (subtotal + gst_amount)
    if subtotal <= D_ZERO and total_amount > D_ZERO:
        subtotal = total_amount - gst_amount
    if total_amount <= D_ZERO:
        raise HTTPException(status_code=400, detail="Credit note total_amount must be greater than zero.")

    initial_status = "pending_approval" if payload.get("submit") else "draft"
    actor = user.get("username") or "system"
    idem_key = (idempotency_key or payload.get("idempotency_key") or "").strip() or None

    with legacy_sql.get_connection(db) as conn:
        cursor = conn.cursor()
        if idem_key:
            cursor.execute(
                "SELECT * FROM credit_notes WHERE hospital_id = ? AND idempotency_key = ?",
                (hospital_id, idem_key),
            )
            dup = cursor.fetchone()
            if dup:
                return _serialize_monetary_fields(dict(dup))

        cursor.execute("SELECT * FROM invoices WHERE id = ? AND hospital_id = ? FOR UPDATE", (invoice_id, hospital_id))
        inv = cursor.fetchone()
        if not inv:
            raise HTTPException(status_code=404, detail="Original invoice not found.")
        if inv["is_cancelled"]:
            raise HTTPException(status_code=409, detail="Cannot create a credit note for a cancelled invoice.")

        cursor.execute(
            """
            SELECT COALESCE(SUM(total_amount), 0) AS active_cn
            FROM credit_notes
            WHERE invoice_id = ? AND hospital_id = ? AND status != 'cancelled'
            """,
            (invoice_id, hospital_id),
        )
        active_cn = to_dec(cursor.fetchone()["active_cn"])
        eligible = max(D_ZERO, to_dec(inv["total_amount"]) - active_cn)
        if total_amount > eligible:
            raise HTTPException(
                status_code=409,
                detail=f"Credit note amount {dec_str(total_amount)} exceeds eligible invoice amount {dec_str(eligible)}.",
            )

        cursor.execute("SELECT COUNT(*) AS cnt FROM credit_notes")
        seq = int(cursor.fetchone()["cnt"] or 0) + 1
        cn_no = f"CN-{current_ist_datetime().strftime('%Y')}-{seq:05d}"

        cursor.execute(
            """
            INSERT INTO credit_notes (
                hospital_id, credit_note_no, invoice_id, patient_id,
                subtotal, gst_rate, cgst_amount, sgst_amount, igst_amount, gst_amount, total_amount,
                reason, notes, status, created_by, idempotency_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING *
            """,
            (
                hospital_id, cn_no, invoice_id, inv["patient_id"],
                dec_str(subtotal), dec_str(gst_rate), dec_str(cgst_amt), dec_str(sgst_amt), dec_str(igst_amt), dec_str(gst_amount), dec_str(total_amount),
                reason, str(payload.get("notes") or "").strip(), initial_status, actor, idem_key,
            ),
        )
        cn = dict(cursor.fetchone())
        cursor.execute(
            "INSERT INTO credit_note_history (credit_note_id, from_status, to_status, reason, actor) VALUES (?, NULL, ?, ?, ?)",
            (cn["id"], initial_status, reason, actor),
        )
        conn.commit()
        return _serialize_monetary_fields(cn)


def transition_credit_note(
    db: Session,
    hospital_id: int,
    credit_note_id: int,
    action: str,
    reason: str | None,
    user: dict,
) -> dict:
    actor = user.get("username") or "system"
    clean_reason = str(reason or "").strip()

    with legacy_sql.get_connection(db) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM credit_notes WHERE id = ? AND hospital_id = ? FOR UPDATE", (credit_note_id, hospital_id))
        cn = cursor.fetchone()
        if not cn:
            raise HTTPException(status_code=404, detail="Credit note not found.")

        cur_status = cn["status"]
        inv_id = cn["invoice_id"]
        total_amt = to_dec(cn["total_amount"])

        if action == "submit":
            if cur_status != "draft":
                raise HTTPException(status_code=409, detail=f"Cannot submit credit note in status '{cur_status}'.")
            new_status = "pending_approval"
            cursor.execute("UPDATE credit_notes SET status = ? WHERE id = ?", (new_status, credit_note_id))

        elif action == "approve":
            if cur_status not in ("draft", "pending_approval"):
                raise HTTPException(status_code=409, detail=f"Cannot approve credit note in status '{cur_status}'.")
            _, maker_checker = _get_approval_rule(cursor, hospital_id, "credit_note")
            if maker_checker and cn["created_by"] == actor:
                raise HTTPException(status_code=403, detail="Maker-checker policy: you cannot approve a credit note you created.")
            new_status = "approved"
            cursor.execute(
                "UPDATE credit_notes SET status = ?, approved_by = ?, approved_at = CURRENT_TIMESTAMP WHERE id = ?",
                (new_status, actor, credit_note_id),
            )

        elif action == "issue":
            if cur_status != "approved":
                raise HTTPException(status_code=409, detail="Credit note must be approved before issuing.")
            cursor.execute("SELECT * FROM invoices WHERE id = ? AND hospital_id = ? FOR UPDATE", (inv_id, hospital_id))
            inv = cursor.fetchone()
            if not inv:
                raise HTTPException(status_code=404, detail="Linked invoice not found.")

            new_credited = to_dec(inv.get("credited_amount") or 0) + total_amt
            inv_total = to_dec(inv["total_amount"])
            if new_credited > inv_total:
                raise HTTPException(status_code=409, detail="Issuing this credit note would exceed the invoice total.")

            paid = to_dec(inv["paid_amount"])
            adv = to_dec(inv["advance_amount"])
            ref = to_dec(inv["refunded_amount"])
            net_settled = max(D_ZERO, paid + adv + new_credited - ref)
            new_due = max(D_ZERO, inv_total - net_settled)
            inv_status = "paid" if new_due == D_ZERO else ("partial" if net_settled > D_ZERO else "due")

            cursor.execute(
                "UPDATE invoices SET credited_amount = ?, due_amount = ?, payment_status = ? WHERE id = ? AND hospital_id = ?",
                (dec_str(new_credited), dec_str(new_due), inv_status, inv_id, hospital_id),
            )
            post_ledger_pair(
                cursor,
                hospital_id=hospital_id,
                entry_type="credit_note",
                debit_account="4100-SALES-RETURNS-CREDITS",
                credit_account="1100-ACCOUNTS-RECEIVABLE",
                amount=total_amt,
                reference_type="credit_note",
                reference_id=credit_note_id,
                invoice_id=inv_id,
                patient_id=cn["patient_id"],
                transaction_ref=cn["credit_note_no"],
                description=f"Credit note {cn['credit_note_no']} issued",
                actor=actor,
            )
            record_invoice_version(
                cursor,
                hospital_id=hospital_id,
                invoice_id=inv_id,
                action="credit_note",
                reason=f"Credit note {cn['credit_note_no']} issued",
                actor=actor,
            )
            new_status = "issued"
            cursor.execute(
                "UPDATE credit_notes SET status = ?, issued_by = ?, issued_at = CURRENT_TIMESTAMP WHERE id = ?",
                (new_status, actor, credit_note_id),
            )

        elif action == "cancel":
            if cur_status == "cancelled":
                raise HTTPException(status_code=409, detail="Credit note is already cancelled.")
            if not clean_reason:
                raise HTTPException(status_code=400, detail="A cancellation reason is required.")
            if cur_status == "issued":
                cursor.execute("SELECT * FROM invoices WHERE id = ? AND hospital_id = ? FOR UPDATE", (inv_id, hospital_id))
                inv = cursor.fetchone()
                if inv:
                    new_credited = max(D_ZERO, to_dec(inv.get("credited_amount") or 0) - total_amt)
                    inv_total = to_dec(inv["total_amount"])
                    paid = to_dec(inv["paid_amount"])
                    adv = to_dec(inv["advance_amount"])
                    ref = to_dec(inv["refunded_amount"])
                    net_settled = max(D_ZERO, paid + adv + new_credited - ref)
                    new_due = max(D_ZERO, inv_total - net_settled)
                    inv_status = "paid" if new_due == D_ZERO else ("partial" if net_settled > D_ZERO else "due")
                    cursor.execute(
                        "UPDATE invoices SET credited_amount = ?, due_amount = ?, payment_status = ? WHERE id = ? AND hospital_id = ?",
                        (dec_str(new_credited), dec_str(new_due), inv_status, inv_id, hospital_id),
                    )
                    post_ledger_pair(
                        cursor,
                        hospital_id=hospital_id,
                        entry_type="reversal",
                        debit_account="1100-ACCOUNTS-RECEIVABLE",
                        credit_account="4100-SALES-RETURNS-CREDITS",
                        amount=total_amt,
                        reference_type="credit_note",
                        reference_id=credit_note_id,
                        invoice_id=inv_id,
                        patient_id=cn["patient_id"],
                        transaction_ref=cn["credit_note_no"],
                        description=f"Credit note {cn['credit_note_no']} cancelled: {clean_reason}",
                        actor=actor,
                    )
                    record_invoice_version(
                        cursor,
                        hospital_id=hospital_id,
                        invoice_id=inv_id,
                        action="reversed",
                        reason=f"Credit note {cn['credit_note_no']} cancelled: {clean_reason}",
                        actor=actor,
                    )
            new_status = "cancelled"
            cursor.execute(
                "UPDATE credit_notes SET status = ?, cancelled_by = ?, cancelled_at = CURRENT_TIMESTAMP, cancellation_reason = ? WHERE id = ?",
                (new_status, actor, clean_reason, credit_note_id),
            )
        else:
            raise HTTPException(status_code=400, detail=f"Unsupported credit note action: {action}")

        cursor.execute(
            "INSERT INTO credit_note_history (credit_note_id, from_status, to_status, reason, actor) VALUES (?, ?, ?, ?, ?)",
            (credit_note_id, cur_status, new_status, clean_reason or action, actor),
        )
        conn.commit()
        cursor.execute("SELECT * FROM credit_notes WHERE id = ?", (credit_note_id,))
        return _serialize_monetary_fields(dict(cursor.fetchone()))


def list_credit_notes(db: Session, hospital_id: int, invoice_id: int | None = None, status: str | None = None) -> list[dict]:
    with legacy_sql.get_connection(db) as conn:
        cursor = conn.cursor()
        clauses = ["cn.hospital_id = ?"]
        params: list[Any] = [hospital_id]
        if invoice_id is not None:
            clauses.append("cn.invoice_id = ?")
            params.append(invoice_id)
        if status:
            clauses.append("cn.status = ?")
            params.append(status)
        cursor.execute(
            f"""
            SELECT cn.*, inv.invoice_no,
                   TRIM(COALESCE(p.name, '') || ' ' || COALESCE(p.last_name, '')) AS patient_name
            FROM credit_notes cn
            JOIN invoices inv ON inv.id = cn.invoice_id
            LEFT JOIN patients p ON p.patient_id = cn.patient_id
            WHERE {' AND '.join(clauses)}
            ORDER BY cn.id DESC
            """,
            tuple(params),
        )
        return [_serialize_monetary_fields(dict(r)) for r in cursor.fetchall()]


def get_credit_note(db: Session, hospital_id: int, credit_note_id: int) -> dict:
    with legacy_sql.get_connection(db) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT cn.*, inv.invoice_no,
                   TRIM(COALESCE(p.name, '') || ' ' || COALESCE(p.last_name, '')) AS patient_name
            FROM credit_notes cn
            JOIN invoices inv ON inv.id = cn.invoice_id
            LEFT JOIN patients p ON p.patient_id = cn.patient_id
            WHERE cn.id = ? AND cn.hospital_id = ?
            """,
            (credit_note_id, hospital_id),
        )
        cn = cursor.fetchone()
        if not cn:
            raise HTTPException(status_code=404, detail="Credit note not found.")
        cursor.execute(
            "SELECT * FROM credit_note_history WHERE credit_note_id = ? ORDER BY id ASC",
            (credit_note_id,),
        )
        out = _serialize_monetary_fields(dict(cn))
        out["history"] = [dict(r) for r in cursor.fetchall()]
        return out


# ==============================================================================
# 6. AUTOMATIC RECONCILIATION & DISCREPANCY REPORT
# ==============================================================================

def get_reconciliation_report(db: Session, hospital_id: int) -> dict:
    with legacy_sql.get_connection(db) as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT id, invoice_no, total_amount, paid_amount, advance_amount, refunded_amount, credited_amount, due_amount, is_cancelled
            FROM invoices
            WHERE hospital_id = ?
            """,
            (hospital_id,),
        )
        invoices = cursor.fetchall()
        discrepancies: list[dict] = []

        for inv in invoices:
            inv_id = inv["id"]
            if inv["is_cancelled"]:
                continue
            total = to_dec(inv["total_amount"])
            paid = to_dec(inv["paid_amount"])
            adv = to_dec(inv["advance_amount"])
            ref = to_dec(inv["refunded_amount"])
            cred = to_dec(inv.get("credited_amount") or 0)
            due = to_dec(inv["due_amount"])
            expected_due = max(D_ZERO, total - max(D_ZERO, paid + adv + cred - ref))
            if due != expected_due:
                discrepancies.append({
                    "type": "invoice_due_mismatch",
                    "invoice_id": inv_id,
                    "invoice_no": inv["invoice_no"],
                    "recorded_due": dec_str(due),
                    "expected_due": dec_str(expected_due),
                    "difference": dec_str(due - expected_due),
                })

            cursor.execute(
                "SELECT COALESCE(SUM(amount), 0) AS net_pay FROM invoice_payments WHERE invoice_id = ?",
                (inv_id,),
            )
            net_pay = to_dec(cursor.fetchone()["net_pay"])
            expected_net = paid - ref
            if net_pay != expected_net and net_pay != D_ZERO:
                discrepancies.append({
                    "type": "payment_ledger_mismatch",
                    "invoice_id": inv_id,
                    "invoice_no": inv["invoice_no"],
                    "invoice_net_paid": dec_str(expected_net),
                    "payments_sum": dec_str(net_pay),
                    "difference": dec_str(expected_net - net_pay),
                })

        cursor.execute(
            "SELECT COALESCE(SUM(debit_amount), 0) AS dr, COALESCE(SUM(credit_amount), 0) AS cr FROM financial_ledger WHERE hospital_id = ?",
            (hospital_id,),
        )
        ldg = cursor.fetchone()
        total_dr = to_dec(ldg["dr"])
        total_cr = to_dec(ldg["cr"])
        if total_dr != total_cr:
            discrepancies.append({
                "type": "ledger_imbalance",
                "total_debits": dec_str(total_dr),
                "total_credits": dec_str(total_cr),
                "difference": dec_str(total_dr - total_cr),
            })

        return {
            "hospital_id": hospital_id,
            "invoices_checked": len(invoices),
            "ledger_total_debits": dec_str(total_dr),
            "ledger_total_credits": dec_str(total_cr),
            "ledger_balanced": total_dr == total_cr,
            "discrepancy_count": len(discrepancies),
            "discrepancies": discrepancies,
            "is_reconciled": len(discrepancies) == 0,
        }
