import copy
import re

import frappe
from frappe import _

HEAD_LINES = 45

HEADING = re.compile(
    r"(?<![\w-])(gutschrift(?:s-?nummer|s-?nr\.?|s-?datum)?|rechnungs-?\s?korrektur(?:-?\s?nr\.?|-?\s?nummer)?|korrekturrechnung"
    r"|stornorechnung|storno-rechnung|credit\s?note|credit\s?memo|avoir)(?![\w-])",
    re.I,
)

IGNORE = re.compile(
    r"inklusive gutschriften|gutschriften und einzelverbindung|anteilige gutschrift|gutschrift bei rückgabe|nachträgliche gutschrift|"
    r"gutschrift aus|gutschrift für|monatliche gutschrift|einmalige gutschrift|azure-gutschrift|gutschrift/gebühren|"
    r"\(-\)\s*rechnungskorrektur|gutschrift erfolgt|gutschrift erhalten|als gutschrift|gutschrift wird|gutschrift über|absprache",
    re.I,
)

TOTAL_LINE = re.compile(
    r"(endbetrag|gesamtbetrag|gesamtsumme|rechnungsbetrag|zahlbetrag|gesamtpreis|total amount|amount due|summe brutto|bruttobetrag)",
    re.I,
)
NEG_AMOUNT = re.compile(r"(?:^|[\s:€])-\s?\d[\d.]*,\d\d(?!\d)|\d[\d.]*,\d\d-(?![\d,])")

CREDIT_NOTE_TYPES = ("creditnote", "credit note", "gutschrift")

PROMPT_RULES = """

### Document type (credit notes)
- Set InvoiceDetails.DocumentType to "CreditNote" if the document is a credit note, i.e. its title or number label says Gutschrift, Rechnungskorrektur, Korrekturrechnung, Stornorechnung, Credit Note or Credit Memo, or its final total is negative. Otherwise set "Invoice".
- A regular invoice that merely mentions a credit (e.g. "inklusive Gutschriften", a discount line) stays "Invoice".
- For credit notes, put the number of the original invoice the credit refers to into InvoiceDetails.ReferenceInvoiceNumber (labels like "zu Rechnung", "RA", "Bezug", "Original-Rechnung"), otherwise leave it empty.
- Report quantities, unit prices and totals with the sign printed on the document.
"""

SCHEMA_FIELDS = {
    "DocumentType": {"type": "string", "description": "Invoice or CreditNote"},
    "ReferenceInvoiceNumber": {"type": "string"},
}


def strip_constraints(node):
    if isinstance(node, dict):
        return {k: strip_constraints(v) for k, v in node.items() if k not in ("maxLength", "minLength", "pattern")}
    if isinstance(node, list):
        return [strip_constraints(v) for v in node]
    return node


def require_all(node):
    if isinstance(node, dict):
        node = {k: require_all(v) for k, v in node.items()}
        if node.get("type") == "object" and isinstance(node.get("properties"), dict):
            node["required"] = list(node["properties"])
        return node
    if isinstance(node, list):
        return [require_all(v) for v in node]
    return node


def extend_schema(schema):
    schema = strip_constraints(copy.deepcopy(schema or {}))
    details = schema.setdefault("properties", {}).setdefault("InvoiceDetails", {"type": "object", "properties": {}})
    details.setdefault("properties", {}).update(SCHEMA_FIELDS)
    return schema


def text_reasons(fulltext):
    reasons = []
    lines = (fulltext or "").splitlines()
    for line in lines[:HEAD_LINES]:
        if IGNORE.search(line):
            continue
        if HEADING.search(line):
            reasons.append(_("Document header: {0}").format(line.strip()[:80]))
            break
    for line in lines:
        if TOTAL_LINE.search(line) and NEG_AMOUNT.search(line):
            reasons.append(_("Negative total: {0}").format(line.strip()[:80]))
            break
    return reasons


def _float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def item_totals(data):
    items = ((data or {}).get("ItemsPurchased") or {}).get("ItemList") or []
    return [t for t in (_float(i.get("Total")) for i in items) if t is not None]


def ai_reasons(data):
    reasons = []
    details = (data or {}).get("InvoiceDetails") or {}
    if str(details.get("DocumentType") or "").strip().lower() in CREDIT_NOTE_TYPES:
        reasons.append(_("AI: document type credit note"))
    total = _float(((data or {}).get("FinancialSummary") or {}).get("TotalAmountDue"))
    if total is not None and total < 0:
        reasons.append(_("AI: negative total amount"))
    totals = item_totals(data)
    if totals and sum(totals) < 0:
        reasons.append(_("AI: negative sum of items"))
    return reasons


def classify(fulltext, data=None):
    reasons = ai_reasons(data) + text_reasons(fulltext)
    return bool(reasons), reasons


def return_line(quantity, unit_price, total, sign):
    amount = total * sign
    qty = -abs(quantity) if amount < 0 else abs(quantity)
    if not qty or not unit_price:
        return qty, 0.0, abs(unit_price), 0.0, 0.0
    rate = amount / qty
    gross = abs(unit_price) * qty
    discount_amount = (gross - amount) / qty
    discount_percentage = discount_amount / abs(unit_price) * 100
    return qty, rate, abs(unit_price), discount_amount, discount_percentage


def fold_opposite_lines(items, sign):
    def amount(item):
        return (_float(item.get("Total")) or 0.0) * sign

    main = [i for i in items if amount(i) < 0]
    other = [i for i in items if amount(i) >= 0 and amount(i) != 0]
    if not main or not other:
        return items
    target = dict(min(main, key=amount))
    quantity = abs(_float(target.get("Quantity")) or 1.0) or 1.0
    total = (_float(target.get("Total")) or 0.0) + sum(_float(i.get("Total")) or 0.0 for i in other)
    notes = "; ".join(f"{i.get('ItemName') or i.get('Description')}: {_float(i.get('Total')):.2f}" for i in other)
    target["Total"] = total
    target["UnitPrice"] = total / quantity * (1 if (_float(target.get("Quantity")) or 1.0) > 0 else -1)
    target["Description"] = f"{target.get('Description') or target.get('ItemName')} ({_('incl.')} {notes})"
    return [target if i is min(main, key=amount) else i for i in items if i not in other]


def return_sign(data):
    return -1 if sum(item_totals(data)) > 0 else 1


def find_reference_invoice(supplier, reference):
    reference = (reference or "").strip()
    if not reference:
        return None
    return frappe.db.get_value(
        "Purchase Invoice",
        {"supplier": supplier, "bill_no": reference, "docstatus": 1, "is_return": 0},
        "name",
    )


def paperless_fulltext(paperless_doc_name):
    if not paperless_doc_name or not frappe.db.exists("DocType", "Paperless Document"):
        return ""
    return frappe.db.get_value("Paperless Document", paperless_doc_name, "document_fulltext") or ""


def block_credit_note_as_invoice(doc, method=None):
    if doc.get("is_return") or doc.get("ai_not_a_credit_note"):
        return
    paperless_doc_name = doc.get("custom_paperless_document")
    if not paperless_doc_name:
        return
    reasons = text_reasons(paperless_fulltext(paperless_doc_name))
    if not reasons:
        return
    frappe.throw(
        _(
            "The linked document {0} looks like a credit note, but this Purchase Invoice is not a return:<br>{1}<br><br>"
            "Book it as a debit note (Is Return) with negative quantities. If the document really is an invoice, "
            "tick \"Document is not a credit note\" and submit again."
        ).format(get_link(paperless_doc_name), "<br>".join(frappe.utils.escape_html(r) for r in reasons)),
        title=_("Credit note booked as invoice?"),
    )


def get_link(paperless_doc_name):
    return frappe.utils.get_link_to_form("Paperless Document", paperless_doc_name)
