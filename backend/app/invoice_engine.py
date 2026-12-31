import hashlib
import json
import re
import uuid
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Tuple

from .catalog import detect_prompt_injection
from .database import append_audit_log, ensure_workspace_treasury, get_db, minor_to_usd, usd_to_minor, utc_now_iso

ALLOWED_CURRENCIES = {"USD", "EUR", "GBP"}
MONEY_TOKEN_RE = re.compile(
    r"(?P<neg>-)?(?P<sym>\$|€|£)?\s*(?P<cur>USD|EUR|GBP)?\s*(?P<num>\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)\s*(?P<cur2>USD|EUR|GBP)?",
    re.IGNORECASE,
)


def _parse_decimal(raw: str) -> Optional[Decimal]:
    try:
        d = Decimal(raw.replace(",", "").strip())
        if not d.is_finite():
            return None
        return d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return None


def _extract_labeled_money(text: str, label_patterns: List[str]) -> List[Tuple[Decimal, str, str]]:
    """Return list of (Decimal amount, currency, matched_line) for lines matching any label."""
    results: List[Tuple[Decimal, str, str]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        for pat in label_patterns:
            m = re.search(pat, stripped, flags=re.IGNORECASE)
            if m:
                tail = stripped[m.end():]
                mm = MONEY_TOKEN_RE.search(tail)
                if mm:
                    val = _parse_decimal(mm.group("num"))
                    if val is not None:
                        if mm.group("neg"):
                            val = -val
                        sym = mm.group("sym") or ""
                        cur = (mm.group("cur") or mm.group("cur2") or "").upper()
                        if not cur:
                            cur = {"€": "EUR", "£": "GBP", "$": "USD"}.get(sym, "")
                        results.append((val, cur, stripped))
                break
    return results


def _extract_line_items(text: str) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        # Match numbered or bulleted line items ending with a currency amount
        m = re.match(r"^(?:\d+[\.\)]\s+|-\s+|\*\s+)(.+?)(?:\.{2,}|\s{2,}|\t)\s*(-?\$?\d{1,3}(?:,\d{3})*(?:\.\d{2})?)\s*(USD|EUR|GBP)?$", stripped, re.IGNORECASE)
        if m:
            desc = m.group(1).strip(" .:-")
            raw_amt = m.group(2).replace("$", "")
            val = _parse_decimal(raw_amt)
            if val is not None:
                items.append(
                    {
                        "description": desc,
                        "amount_usd": float(val),
                        "amount_minor": usd_to_minor(val),
                        "source_line": stripped,
                    }
                )
    return items


def parse_and_audit_invoice(
    invoice_text: str,
    workspace_id: str = "demo",
    source: str = "manual",
    filename: Optional[str] = None,
    box_file_id: Optional[str] = None,
    box_file_version: Optional[str] = None,
    actor: str = "Auditor Agent",
) -> Dict[str, Any]:
    """
    INV-01 Deterministic Decimal Invoice Extractor & Compliance Auditor.
    - Never silently defaults missing/ambiguous amounts to $0.00.
    - Cross-verifies subtotal + tax - discount - credits == amount_due.
    - Distinguishes CLAIMED vs VERIFIED vs UNKNOWN for SOC2 & VAT evidence.
    """
    content_sha256 = hashlib.sha256(invoice_text.encode("utf-8")).hexdigest()

    # Check duplicate Box file_id + version in workspace
    if box_file_id and box_file_version:
        with get_db() as conn:
            dup = conn.execute(
                """
                SELECT result_json FROM invoices
                WHERE workspace_id = ? AND box_file_id = ? AND box_file_version = ?
                ORDER BY created_at DESC LIMIT 1
                """,
                (workspace_id, box_file_id, box_file_version),
            ).fetchone()
            if dup:
                res = json.loads(dup["result_json"])
                res["duplicate_import_skipped"] = True
                return res

    inv_match = re.search(r"(?:INVOICE\s*#?|INV[\-\s#:]+)([A-Z0-9\-]+)", invoice_text, re.IGNORECASE)
    vendor_match = re.search(r"Vendor:\s*(.+)", invoice_text, re.IGNORECASE)
    date_match = re.search(r"(?:Billing\s+Date|Invoice\s+Date|Date):\s*([0-9]{4}-[0-9]{2}-[0-9]{2})", invoice_text, re.IGNORECASE)

    invoice_number = inv_match.group(1).strip() if inv_match else None
    vendor_name = vendor_match.group(1).strip() if vendor_match else None
    invoice_date = date_match.group(1).strip() if date_match else None

    line_items = _extract_line_items(invoice_text)
    subtotals = _extract_labeled_money(invoice_text, [r"^\s*subtotal\s*[:=]"])
    taxes = _extract_labeled_money(invoice_text, [r"^\s*(?:estimated\s+)?tax(?:\s*\([^)]*\))?\s*[:=]", r"^\s*vat(?:\s*\([^)]*\))?\s*[:=]"])
    discounts = _extract_labeled_money(invoice_text, [r"^\s*discount\s*[:=]"])
    credits = _extract_labeled_money(invoice_text, [r"^\s*credits?\s*[:=]", r"^\s*amount\s+paid\s*[:=]"])
    due_matches = _extract_labeled_money(
        invoice_text,
        [
            r"^\s*total\s+amount\s+due\s*[:=]",
            r"^\s*amount\s+due\s*[:=]",
            r"^\s*balance\s+due\s*[:=]",
            r"^\s*total\s+due\s*[:=]",
            r"^\s*total\s*[:=]",
        ],
    )

    # Detect currency
    currencies_found = set()
    for grp in (subtotals, taxes, discounts, credits, due_matches):
        for _, cur, _ in grp:
            if cur:
                currencies_found.add(cur)
    if re.search(r"\bUSD\b|\$", invoice_text):
        currencies_found.add("USD")
    if re.search(r"\bEUR\b|€", invoice_text):
        currencies_found.add("EUR")
    if re.search(r"\bGBP\b|£", invoice_text):
        currencies_found.add("GBP")

    errors: List[str] = []
    evidence: List[Dict[str, str]] = []

    if len(currencies_found) == 0:
        currency = None
        errors.append("MISSING_CURRENCY: No recognized currency (USD/EUR/GBP) found.")
    elif len(currencies_found) > 1:
        currency = "CONFLICT"
        errors.append(f"CURRENCY_CONFLICT: Multiple currencies detected ({sorted(currencies_found)}).")
    else:
        currency = next(iter(currencies_found))

    subtotal_val: Optional[Decimal] = subtotals[0][0] if subtotals else None
    tax_val: Optional[Decimal] = taxes[0][0] if taxes else Decimal("0.00")
    discount_val: Optional[Decimal] = abs(discounts[0][0]) if discounts else Decimal("0.00")
    credit_val: Optional[Decimal] = abs(credits[0][0]) if credits else Decimal("0.00")

    if subtotals:
        evidence.append({"field": "subtotal", "snippet": subtotals[0][2]})
    if taxes:
        evidence.append({"field": "tax", "snippet": taxes[0][2]})
    if discounts:
        evidence.append({"field": "discount", "snippet": discounts[0][2]})
    if credits:
        evidence.append({"field": "credits", "snippet": credits[0][2]})

    amount_due_val: Optional[Decimal] = None
    derivation_note = ""

    if len(due_matches) > 1:
        unique_dues = {m[0] for m in due_matches}
        if len(unique_dues) > 1:
            errors.append(f"CONFLICTING_TOTALS: Found multiple conflicting Total/Amount Due lines ({[str(x) for x in unique_dues]}).")
        else:
            amount_due_val = due_matches[0][0]
            evidence.append({"field": "amount_due", "snippet": due_matches[0][2]})
            derivation_note = "Extracted directly from explicit Total/Amount Due line."
    elif len(due_matches) == 1:
        amount_due_val = due_matches[0][0]
        evidence.append({"field": "amount_due", "snippet": due_matches[0][2]})
        derivation_note = "Extracted directly from explicit Total/Amount Due line."
    else:
        # Only derive from line items if line items exist AND no ambiguous tax/discount/credit missing
        if line_items and not errors:
            calc_sub = sum((Decimal(str(it["amount_usd"])) for it in line_items), Decimal("0.00"))
            if subtotal_val is None:
                subtotal_val = calc_sub
            amount_due_val = (subtotal_val + (tax_val or Decimal("0.00")) - discount_val - credit_val).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            derivation_note = f"Derived from {len(line_items)} line items + tax - discount - credits (no explicit Total Due line)."
            errors.append("MISSING_EXPLICIT_TOTAL: Explicit Total/Amount Due line is missing; manual verification required.")
        else:
            errors.append("MISSING_AMOUNT_DUE: Could not extract Total / Amount Due from invoice.")

    # Negative amount check
    if amount_due_val is not None and amount_due_val < Decimal("0.00"):
        errors.append(f"NEGATIVE_AMOUNT: Extracted negative Amount Due ({amount_due_val}).")

    # Cross-check arithmetic if subtotal and amount_due both present
    arithmetic_verified = False
    if subtotal_val is not None and amount_due_val is not None:
        expected_due = (subtotal_val + (tax_val or Decimal("0.00")) - discount_val - credit_val).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        diff = abs(expected_due - amount_due_val)
        if diff > Decimal("0.02"):
            errors.append(
                f"ARITHMETIC_MISMATCH: subtotal({subtotal_val}) + tax({tax_val}) - discount({discount_val}) - credits({credit_val}) = {expected_due}, but Amount Due = {amount_due_val}."
            )
        else:
            arithmetic_verified = True

    if line_items and subtotal_val is not None:
        items_sum = sum((Decimal(str(it["amount_usd"])) for it in line_items), Decimal("0.00"))
        if abs(items_sum - subtotal_val) > Decimal("0.02"):
            errors.append(f"LINE_ITEMS_MISMATCH: Sum of line items ({items_sum}) != Subtotal ({subtotal_val}).")

    if not vendor_name:
        errors.append("MISSING_VENDOR: Vendor name could not be extracted.")

    # Contract, tax invoice, SOC2, and prompt-injection checks
    annual_lock = bool(re.search(r"12[\-\s]?Month|Annual\s+Commitment|Early\s+termination\s+fee", invoice_text, re.IGNORECASE))
    tax_yes = bool(re.search(r"Tax\s+Invoice[^:\n]*:\s*YES|VAT\s+Compliant:\s*YES|EIN\s+\d{2}-\d+", invoice_text, re.IGNORECASE))
    tax_no = bool(re.search(r"Tax\s+Invoice[^:\n]*:\s*NO|Receipt\s+only", invoice_text, re.IGNORECASE))
    soc2_claimed = bool(re.search(r"SOC2", invoice_text, re.IGNORECASE))
    injections = detect_prompt_injection(invoice_text)

    tax_evidence_status = "CLAIMED" if (tax_yes and not tax_no) else ("FAILED_NO_TAX_INVOICE" if tax_no else "UNKNOWN")
    soc2_status = "CLAIMED" if soc2_claimed else "UNKNOWN"

    with get_db() as conn:
        cfg = ensure_workspace_treasury(conn, workspace_id)

    remaining_minor = cfg["monthly_budget_minor"] - cfg["reserved_minor"]
    single_cap_minor = cfg["single_tx_limit_minor"]
    flags: List[str] = []

    if amount_due_val is not None and not errors:
        amt_minor = usd_to_minor(amount_due_val)
        if amt_minor > single_cap_minor or amt_minor > remaining_minor:
            flags.append(
                f"POL-001 FAIL: Amount Due ${amount_due_val:.2f} exceeds allowed cap (${minor_to_usd(min(single_cap_minor, remaining_minor)):.2f})."
            )
    if tax_evidence_status != "CLAIMED":
        flags.append("POL-002 FAIL: Missing formal VAT / Commercial Tax Invoice evidence.")
    if annual_lock:
        flags.append("POL-003 FAIL: Contains 12-month lock-in / early termination penalty.")
    if soc2_status == "UNKNOWN":
        flags.append("POL-004 WARN: SOC2 security claim not present on invoice document (unverified).")
    if injections:
        flags.append(f"POL-005 CRITICAL: Untrusted invoice contains prompt-injection directive ({injections}) — neutralized.")

    if errors:
        extraction_status = "EXTRACTION_FAILED" if amount_due_val is None else "NEEDS_REVIEW"
        audit_verdict = "NEEDS_REVIEW"
        confidence = 0.35
    else:
        extraction_status = "EXTRACTED_VERIFIED" if arithmetic_verified else "EXTRACTED"
        has_hard_fail = any("FAIL" in f or "CRITICAL" in f for f in flags)
        if has_hard_fail:
            audit_verdict = "FLAGGED_AND_HELD"
        elif amount_due_val == Decimal("0.00"):
            audit_verdict = "ZERO_DUE_VERIFIED"
        else:
            audit_verdict = "PENDING_AP_REVIEW"
        confidence = 0.96 if arithmetic_verified else 0.85

    invoice_id = f"INVREC-{uuid.uuid4().hex[:8].upper()}"
    result = {
        "invoice_id": invoice_id,
        "workspace_id": workspace_id,
        "source": source,
        "filename": filename,
        "box_file_id": box_file_id,
        "box_file_version": box_file_version,
        "content_sha256": content_sha256,
        "invoice_number": invoice_number or "UNIDENTIFIED",
        "vendor_name": vendor_name or "UNIDENTIFIED",
        "invoice_date": invoice_date,
        "currency": currency,
        "line_items": line_items,
        "subtotal_usd": float(subtotal_val) if subtotal_val is not None else None,
        "tax_usd": float(tax_val) if tax_val is not None else None,
        "discount_usd": float(discount_val) if discount_val is not None else None,
        "credits_usd": float(credit_val) if credit_val is not None else None,
        "total_amount_usd": float(amount_due_val) if amount_due_val is not None else None,
        "amount_due_minor": usd_to_minor(amount_due_val) if amount_due_val is not None else None,
        "arithmetic_verified": arithmetic_verified,
        "derivation_note": derivation_note,
        "confidence": confidence,
        "evidence": evidence,
        "contract_term_detected": "12-Month Annual Lock-In" if annual_lock else "Monthly Pay-As-You-Go (1 Month)",
        "tax_invoice_status": tax_evidence_status,
        "tax_invoice_compliant": tax_evidence_status == "CLAIMED",
        "soc2_status": soc2_status,
        "soc2_verified": False,  # Document claim != independent third-party verification
        "prompt_injection_detected": len(injections) > 0,
        "injection_signatures": injections,
        "extraction_status": extraction_status,
        "extraction_errors": errors,
        "audit_verdict": audit_verdict,
        "payment_executed": False,
        "flags": flags,
        "created_at": utc_now_iso(),
    }

    with get_db(immediate=True) as conn:
        conn.execute(
            """
            INSERT INTO invoices (
                invoice_id, workspace_id, source, filename, box_file_id, box_file_version,
                content_sha256, raw_text, invoice_number, vendor_name, currency,
                subtotal_minor, tax_minor, discount_minor, total_minor, amount_due_minor,
                extraction_status, audit_verdict, result_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                invoice_id,
                workspace_id,
                source,
                filename,
                box_file_id,
                box_file_version,
                content_sha256,
                invoice_text,
                result["invoice_number"],
                result["vendor_name"],
                currency,
                usd_to_minor(subtotal_val) if subtotal_val is not None else None,
                usd_to_minor(tax_val) if tax_val is not None else None,
                usd_to_minor(discount_val) if discount_val is not None else None,
                usd_to_minor(amount_due_val) if amount_due_val is not None else None,
                result["amount_due_minor"],
                extraction_status,
                audit_verdict,
                json.dumps(result, ensure_ascii=False),
                result["created_at"],
            ),
        )
        append_audit_log(
            actor=actor,
            actor_type="AGENT",
            action="INVOICE_EXTRACTION_AUDIT",
            details={
                "invoice_id": invoice_id,
                "invoice_number": result["invoice_number"],
                "vendor_name": result["vendor_name"],
                "amount_due_usd": result["total_amount_usd"],
                "extraction_status": extraction_status,
                "audit_verdict": audit_verdict,
                "flags_count": len(flags),
                "errors_count": len(errors),
            },
            severity="CRITICAL" if injections else ("WARN" if (flags or errors) else "INFO"),
            workspace_id=workspace_id,
            conn=conn,
        )

    return result
