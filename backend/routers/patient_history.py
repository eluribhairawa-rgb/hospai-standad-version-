"""Per-patient history of one module (Bills & Payment, Pharmacy, Diagnostics, IP Discharge), shown inside the
Patient Journey page so staff do not have to leave it. Read only; each module needs that module's read permission."""
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from database import get_db
from deps import current_hospital_id, require_permissions
import legacy_sql
import security

router = APIRouter(prefix="/api", tags=["patient-history"])

MODULE_PERMISSION = {
    "bills": "billing.read",
    "pharmacy": "pharmacy.read",
    "diagnostics": "diag.read",
    "discharge": "billing.read",
    "consultations": "patients.read",
    "vitals": "patients.read",
    "patient360": "patients.read",
}
LIMIT = 300


def _fmt(v):
    if v is None:
        return ""
    if hasattr(v, "hour"):
        return v.isoformat(sep=" ", timespec="minutes")
    if hasattr(v, "isoformat"):
        return v.isoformat()
    if isinstance(v, Decimal):
        return format(v, "f")
    return v


def _section(cursor, title, columns, sql, params, note=None):
    cursor.execute(sql, tuple(params))
    rows = [[_fmt(c) for c in r] for r in cursor.fetchall()]
    return {
        "title": title,
        "columns": columns,
        "rows": rows,
        "note": note,
        "truncated": len(rows) >= LIMIT,
    }


def _bills_sections(cursor, patient_id: str, hospital_id: int) -> list[dict]:
    paid_for_expr = """CASE
        WHEN UPPER(COALESCE(i.module, '')) IN ('OP', 'CONSULTATION', 'APPOINTMENT') THEN 'Consultation'
        WHEN UPPER(COALESCE(i.module, '')) = 'PHARMACY' THEN 'Pharmacy'
        WHEN UPPER(COALESCE(i.module, '')) IN ('LAB', 'DIAGNOSTICS', 'RADIOLOGY') THEN 'Lab'
        WHEN UPPER(COALESCE(i.module, '')) = 'IP' THEN 'IP / Admission'
        ELSE COALESCE(i.module, 'Other')
    END"""
    bills_sec = _section(
        cursor,
        "Bills & Payments",
        ["Date", "Invoice", "Paid For", "Mode", "Payer", "Total", "Paid", "Credited", "Refunded", "Due", "Receipt", "Status"],
        f"""SELECT i.created_at,
                   i.invoice_no,
                   {paid_for_expr},
                   COALESCE(pay.modes, NULLIF(i.payment_mode, ''), '—'),
                   CASE
                       WHEN LOWER(COALESCE(pay.modes, i.payment_mode, '')) LIKE '%insurance%'
                            OR EXISTS (SELECT 1 FROM insurance_claims ic WHERE ic.invoice_id = i.id)
                       THEN 'Insurance'
                       ELSE 'Self'
                   END,
                   i.total_amount,
                   COALESCE(i.paid_amount, 0),
                   COALESCE(i.credited_amount, 0),
                   COALESCE(i.refunded_amount, 0),
                   i.due_amount,
                   COALESCE(pay.receipts, '—'),
                   CASE WHEN COALESCE(i.is_cancelled, FALSE) THEN 'cancelled' ELSE i.payment_status END
            FROM invoices i
            LEFT JOIN LATERAL (
                SELECT string_agg(DISTINCT ip.payment_mode, ', ') AS modes,
                       string_agg(COALESCE(ip.receipt_no, 'PMT-' || ip.id), ', ' ORDER BY ip.id) AS receipts
                FROM invoice_payments ip
                WHERE ip.invoice_id = i.id
            ) pay ON TRUE
            WHERE i.patient_id = ? AND i.hospital_id = ?
            ORDER BY i.created_at DESC
            LIMIT {LIMIT}""",
        (patient_id, hospital_id),
    )
    adv_sec = _section(
        cursor,
        "Advance deposits",
        ["Date", "Advance", "Mode", "Amount", "Used", "Refunded", "Status"],
        f"""SELECT created_at, advance_no, payment_mode, amount, allocated_amount, refunded_amount, status
            FROM patient_advances
            WHERE patient_id = ? AND hospital_id = ?
            ORDER BY created_at DESC
            LIMIT {LIMIT}""",
        (patient_id, hospital_id),
    )
    return [bills_sec] + ([adv_sec] if adv_sec["rows"] else [])


def _pharmacy_sales_section(cursor, patient_id: str, hospital_id: int, title: str = "Pharmacy sales") -> dict:
    return _section(
        cursor,
        title,
        ["Date", "Medicine", "Qty", "Unit price", "Amount", "GST / Tax", "Total", "Billing", "Invoice", "Payment"],
        f"""SELECT ps.sold_at, ps.medicine_name, ps.quantity, ps.unit_price, ps.amount,
                   CASE WHEN COALESCE(i.subtotal, 0) > 0 AND COALESCE(i.tax, 0) > 0
                        THEN (ps.amount / i.subtotal) * i.tax
                        ELSE 0
                   END AS gst_amount,
                   ps.amount + CASE WHEN COALESCE(i.subtotal, 0) > 0 AND COALESCE(i.tax, 0) > 0
                                    THEN (ps.amount / i.subtotal) * i.tax
                                    ELSE 0
                               END AS total_amount,
                   ps.billing_type, i.invoice_no, ps.payment_mode
            FROM pharmacy_sales ps
            LEFT JOIN invoices i ON i.id = ps.invoice_id AND i.hospital_id = ?
            WHERE ps.patient_id = ?
            ORDER BY ps.sold_at DESC
            LIMIT {LIMIT}""",
        (hospital_id, patient_id),
    )


def _prescriptions_section(cursor, patient_id: str, hospital_id: int, title: str = "Prescriptions written") -> dict:
    return _section(
        cursor,
        title,
        ["Date", "Prescription", "Doctor", "Diagnosis", "Medicines", "Dispense status"],
        f"""SELECT p.created_at, '#' || p.id, p.doctor_name, p.diagnosis,
                   (SELECT string_agg(m.medicine_name, ', ' ORDER BY m.id) FROM prescription_medicines m WHERE m.prescription_id = p.id),
                   p.dispense_status
            FROM prescriptions p
            WHERE p.patient_id = ?
            ORDER BY p.created_at DESC
            LIMIT {LIMIT}""",
        (patient_id,),
    )


def _diagnostics_section(cursor, patient_id: str, hospital_id: int, title: str = "Lab & imaging tests") -> dict:
    return _section(
        cursor,
        title,
        ["Date", "Order", "Test", "Department", "Amount", "Progress", "Report"],
        f"""SELECT o.created_at, o.order_no, oi.service_name, oi.department_type, oi.amount, oi.progress_status,
                   (SELECT r.status FROM diag_reports r WHERE r.order_item_id = oi.id ORDER BY r.version DESC LIMIT 1)
            FROM diag_orders o
            JOIN diag_order_items oi ON oi.order_id = o.id
            WHERE o.patient_id = ? AND oi.cancelled_at IS NULL
            ORDER BY o.created_at DESC, oi.id
            LIMIT {LIMIT}""",
        (patient_id,),
    )


def _consultations_section(cursor, patient_id: str, hospital_id: int, title: str = "Doctor Consultations & Appointments") -> dict:
    return _section(
        cursor,
        title,
        ["Date", "Token", "Visit Type", "Department", "Doctor", "Status", "Consultation Fee", "Started At", "Completed At", "Notes"],
        f"""SELECT appointment_date, COALESCE(token_no::text, '—'), visit_type, COALESCE(department, '—'),
                   COALESCE(doctor_name, '—'), status, consultation_fee,
                   consultation_started_at, consultation_completed_at, COALESCE(notes, '—')
            FROM appointments
            WHERE patient_id = ?
            ORDER BY appointment_date DESC
            LIMIT {LIMIT}""",
        (patient_id,),
    )


def _vitals_section(cursor, patient_id: str, hospital_id: int, title: str = "Patient Vitals & Clinical Measurements") -> dict:
    return _section(
        cursor,
        title,
        ["Recorded At", "BP", "Pulse (bpm)", "Temp (°F)", "SpO2 (%)", "RR (/min)", "Weight (kg)", "Height (cm)", "Pain (0-10)", "Blood Glucose", "Recorded By"],
        f"""SELECT COALESCE(recorded_at, record_time, created_at),
                   COALESCE(bp, '—'),
                   pulse,
                   temperature,
                   COALESCE(spo2, oxygen_saturation),
                   respiratory_rate,
                   weight,
                   height,
                   pain_score,
                   blood_sugar,
                   COALESCE(recorded_by, created_by, 'Clinical Staff')
            FROM patient_vitals
            WHERE patient_id = ? AND (hospital_id = ? OR hospital_id IS NULL)
            ORDER BY COALESCE(recorded_at, record_time, created_at) DESC
            LIMIT {LIMIT}""",
        (patient_id, hospital_id),
    )


def _admissions_section(cursor, patient_id: str, hospital_id: int, title: str = "Admissions and discharge billing") -> dict:
    admissions = _section(
        cursor,
        title,
        ["Admission", "Admitted", "Discharged", "Ward / Bed", "Doctor", "Final bill", "Total", "Paid", "Due"],
        f"""SELECT 'ADM-' || a.id, a.admission_date, a.discharge_date,
                   COALESCE(ba.ward, '') || CASE WHEN ba.bed_no IS NOT NULL THEN ' / ' || ba.bed_no ELSE '' END,
                   COALESCE(ba.assigned_doctor, ''), inv.invoice_no, inv.total_amount, inv.paid_amount, inv.due_amount
            FROM admissions a
            LEFT JOIN LATERAL (
                SELECT ward, bed_no, assigned_doctor FROM bed_allocations
                WHERE admission_id = a.id
                ORDER BY (status = 'active') DESC, allocated_at DESC LIMIT 1
            ) ba ON TRUE
            LEFT JOIN LATERAL (
                SELECT invoice_no, total_amount, paid_amount, due_amount FROM invoices
                WHERE admission_id = a.id AND module = 'IP' AND hospital_id = ? AND COALESCE(is_cancelled, FALSE) = FALSE
                ORDER BY created_at DESC LIMIT 1
            ) inv ON TRUE
            WHERE a.patient_id = ? AND (a.hospital_id = ? OR a.hospital_id IS NULL)
              AND COALESCE(a.notes, '') != 'Initial registration'
            ORDER BY a.admission_date DESC
            LIMIT {LIMIT}""",
        (hospital_id, patient_id, hospital_id),
    )
    for row in admissions["rows"]:
        row[2] = row[2] or "Admitted"
        row[5] = row[5] or "Not billed yet"
    return admissions


def _discharge_summaries_section(cursor, patient_id: str, hospital_id: int, title: str = "Discharge summaries") -> dict:
    return _section(
        cursor,
        title,
        ["Visit", "Status", "Version", "Prepared by", "Updated"],
        f"""SELECT encounter_label, status, current_version, created_by, updated_at
            FROM discharge_summaries
            WHERE patient_id = ? AND (hospital_id = ? OR hospital_id IS NULL)
            ORDER BY updated_at DESC
            LIMIT {LIMIT}""",
        (patient_id, hospital_id),
    )


@router.get("/patients/{patient_id}/module-history/{module}")
def patient_module_history(
    patient_id: str,
    module: str,
    db: Session = Depends(get_db),
    user: dict = Depends(require_permissions("patients.read")),
    hospital_id: int = Depends(current_hospital_id),
):
    permission = MODULE_PERMISSION.get(module)
    if not permission:
        raise HTTPException(status_code=400, detail="Unknown module.")
    user_perms = security.resolve_user_permissions(user)
    if permission not in user_perms:
        raise HTTPException(status_code=403, detail="You do not have permission to view this module's history.")

    hospital_id = int(hospital_id) if isinstance(hospital_id, int) else int((user or {}).get("hospital_id") or 1)

    with legacy_sql.get_connection(db) as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT 1 FROM patients WHERE patient_id = ? AND hospital_id = ?",
            (patient_id, hospital_id),
        )
        if not cursor.fetchone():
            raise HTTPException(status_code=404, detail="Patient not found.")

        if module == "bills":
            return {"title": "Bills & Payment history", "sections": _bills_sections(cursor, patient_id, hospital_id)}

        if module == "pharmacy":
            return {
                "title": "Pharmacy history",
                "sections": [
                    _pharmacy_sales_section(cursor, patient_id, hospital_id),
                    _prescriptions_section(cursor, patient_id, hospital_id),
                ],
            }

        if module == "diagnostics":
            return {
                "title": "Diagnostics history",
                "sections": [_diagnostics_section(cursor, patient_id, hospital_id)],
            }

        if module == "consultations":
            return {
                "title": "Consultations & Queue history",
                "sections": [_consultations_section(cursor, patient_id, hospital_id)],
            }

        if module == "vitals":
            return {
                "title": "Vitals & Measurements history",
                "sections": [_vitals_section(cursor, patient_id, hospital_id)],
            }

        if module == "discharge":
            return {
                "title": "IP Discharge history",
                "sections": [
                    _admissions_section(cursor, patient_id, hospital_id),
                    _discharge_summaries_section(cursor, patient_id, hospital_id),
                ],
            }

        # Patient 360: Complete end-to-end dossier, filtered by the caller's module read permissions
        sections = [
            _section(
                cursor,
                "1. Patient Demographics & Profile",
                ["Registered At", "UHID", "Name", "Age", "Gender", "Phone", "Address", "Email"],
                "SELECT created_at, patient_id, name, age, gender, phone, address, email FROM patients WHERE patient_id = ? AND hospital_id = ?",
                (patient_id, hospital_id),
            ),
            _consultations_section(cursor, patient_id, hospital_id, title="2. OP Consultations & Appointments"),
            _vitals_section(cursor, patient_id, hospital_id, title="3. Clinical Vitals & Triage Measurements"),
            _prescriptions_section(cursor, patient_id, hospital_id, title="4. Doctor Prescriptions & Medications"),
        ]

        if "diag.read" in user_perms:
            sections.append(_diagnostics_section(cursor, patient_id, hospital_id, title="5. Diagnostics (Lab & Radiology Orders)"))

        if "pharmacy.read" in user_perms:
            sections.append(_pharmacy_sales_section(cursor, patient_id, hospital_id, title="6. Pharmacy Dispensing & Sales (with GST)"))

        if "billing.read" in user_perms:
            sections.extend([
                _admissions_section(cursor, patient_id, hospital_id, title="7. Inpatient Admissions & Bed Stays"),
                _section(
                    cursor,
                    "8. Invoices & Billing Summary",
                    ["Date", "Invoice", "Module", "Total", "Paid", "Credited", "Refunded", "Due", "Status"],
                    f"""SELECT created_at, invoice_no, module, total_amount, COALESCE(paid_amount, 0),
                               COALESCE(credited_amount, 0), COALESCE(refunded_amount, 0), due_amount,
                               CASE WHEN COALESCE(is_cancelled, FALSE) THEN 'cancelled' ELSE payment_status END
                        FROM invoices
                        WHERE patient_id = ? AND hospital_id = ?
                        ORDER BY created_at DESC
                        LIMIT {LIMIT}""",
                    (patient_id, hospital_id),
                ),
                _section(
                    cursor,
                    "9. Payments & Receipts Received",
                    ["Date", "Invoice", "Mode", "Amount", "Receipt"],
                    f"""SELECT ip.created_at, i.invoice_no, ip.payment_mode, ip.amount, COALESCE(ip.receipt_no, 'PMT-' || ip.id)
                        FROM invoice_payments ip
                        JOIN invoices i ON i.id = ip.invoice_id
                        WHERE i.patient_id = ? AND i.hospital_id = ?
                        ORDER BY ip.created_at DESC
                        LIMIT {LIMIT}""",
                    (patient_id, hospital_id),
                ),
                _section(
                    cursor,
                    "10. Advance Deposits & Refunds",
                    ["Date", "Advance", "Mode", "Amount", "Used", "Refunded", "Status"],
                    f"""SELECT created_at, advance_no, payment_mode, amount, allocated_amount, refunded_amount, status
                        FROM patient_advances
                        WHERE patient_id = ? AND hospital_id = ?
                        ORDER BY created_at DESC
                        LIMIT {LIMIT}""",
                    (patient_id, hospital_id),
                ),
            ])

        sections.append(_discharge_summaries_section(cursor, patient_id, hospital_id, title="11. Discharge Summaries & Clinical Exit"))
        return {"title": "Patient 360 — Full Hospital Dossier", "sections": sections}
