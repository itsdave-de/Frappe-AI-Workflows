# Copyright (c) 2024, itsdave GmbH and contributors
# For license information, please see license.txt

import json
import re
import frappe
from frappe import _
import random
import string
from frappe.model.document import Document
from frappe.utils.password import get_decrypted_password
from frappe.utils import getdate, validate_email_address, today, get_link_to_form
from frappe.utils.file_lock import LockTimeoutError
from frappe.utils.synchronization import filelock
from openai import OpenAI
from erpnext.controllers.accounts_controller import get_taxes_and_charges

from ai_workflows.ai_workflows.doctype.ai_query import credit_note

if 'frappe_goes_paperless' in frappe.get_installed_apps():
    from frappe_goes_paperless.frappe_goes_paperless.tools import get_paperless_settings


class AIQuery(Document):
    pass


WORKFLOW_INTERFACE = "itsdave_workflows"
STRICT_RULES = "\n- Every field is required in the output. Use an empty string for unknown text fields and 0 for unknown numbers."

# Fallbacks, falls im AI-Datensatz kein Modell hinterlegt ist.
DEFAULT_MODEL_STRUCTURED = "gpt-4o-2024-08-06"
DEFAULT_MODEL_CHAT = "chatgpt-4o-latest"


# Get settings from AI doctype settings
def get_ai_settings(doc_ai):
    doc_ai = frappe.get_doc("AI", doc_ai)

    api_key = get_decrypted_password(
        doctype="AI", name=doc_ai.name, fieldname="api_key", raise_exception=False
    )
    return api_key


def get_ai_client(ai_name):
    """OpenAI-Client aus dem AI-Datensatz — inkl. optionalem eigenem Endpoint.

    Das Feld `endpoint` trägt in Altbeständen einen Hinweistext statt einer URL;
    deshalb wird es nur als base_url verwendet, wenn es wie eine URL aussieht.
    """
    doc_ai = frappe.get_doc("AI", ai_name)
    kwargs = {"api_key": get_ai_settings(ai_name)}
    endpoint = (doc_ai.endpoint or "").strip()
    if endpoint.startswith("http"):
        kwargs["base_url"] = endpoint
    return OpenAI(**kwargs), doc_ai


def run_workflow_llm(doc_ai, instructions, fulltext, schema):
    if "itsdave_workflows" not in frappe.get_installed_apps():
        frappe.throw(_("Interface {0} needs the app itsdave_workflows.").format(WORKFLOW_INTERFACE))
    from itsdave_workflows.itsdave_workflows.llm import client as llm
    from itsdave_workflows.itsdave_workflows.monatsabschluss import _llm_cfg

    model = doc_ai.model_structured or doc_ai.model
    provider, model, api_key, base_url = _llm_cfg({"model": model} if model else None)
    return llm.run_structured(
        provider,
        model,
        "You extract purchase invoice data from OCR text into JSON. Follow the user's rules exactly.",
        f"{instructions}{STRICT_RULES}\n\n<document>\n{fulltext or ''}\n</document>",
        credit_note.require_all(schema),
        api_key=api_key,
        base_url=base_url,
        max_tokens=16000,
        timeout=300,
    )


def drop_empty(value):
    if isinstance(value, dict):
        return {k: drop_empty(v) for k, v in value.items() if v not in (None, "")}
    if isinstance(value, list):
        return [drop_empty(v) for v in value if v not in (None, "")]
    return value


def get_country(code_country):
    # Get country by code
    country = frappe.db.get_value("Country", {"code": code_country.lower()})
    return country


@frappe.whitelist()
def call_ai(ai, prompt, doc, background=True):
    # Universal AI
    print("Starting function to get ai ...")
    if background == "false":
        background = False
    # Get AI
    try:
        doc_ai = frappe.get_doc("AI", ai)
    except frappe.DoesNotExistError:
        return "AI not found!"
    if doc_ai.interface == WORKFLOW_INTERFACE:
        return use_openai(doc, prompt, doc_ai.name, False)
    if doc_ai.interface == "openAI":
        if background:
            jobId = frappe.enqueue(
                "frappe_goes_paperless.frappe_goes_paperless.doctype.paperless_document.paperless_document.use_openai",
                queue="short",
                now=False,
                doc=doc,
                prompt=prompt,
                ai_config=doc_ai.name,
                background=True,
            )
            return jobId
        else:
            do_ai = use_openai(doc, prompt, doc_ai.name, False)
            if do_ai:
                return do_ai


def use_openai(doc, prompt, ai_name, background=True):
    print("Initiate get ai data ...")

    doc_ai = frappe.get_doc("AI", ai_name)
    client = None if doc_ai.interface == WORKFLOW_INTERFACE else get_ai_client(ai_name)[0]
    doc = json.loads(doc) if isinstance(doc, str) else doc

    # get prompt
    prompt = frappe.get_doc("AI Prompt", prompt)
    # check AI mode
    if prompt.ai_output_mode == "Structured Output (JSON)":
        instructions = prompt.long_text_fnbe
        json_schema = (
            json.loads(prompt.json_scema)
            if type(prompt.json_scema) == str
            else prompt.json_scema
        )
        if prompt.for_doctype == "Purchase Invoice":
            instructions = f"{instructions}{credit_note.PROMPT_RULES}"
            json_schema = credit_note.extend_schema(json_schema)
        effective_prompt = f"{instructions}\n\n{doc.get('document_fulltext')}"
    if prompt.ai_output_mode == "Structured Output (JSON)" and client is None:
        resp = json.dumps(drop_empty(run_workflow_llm(doc_ai, instructions, doc.get("document_fulltext"), json_schema)))
    elif client is None:
        frappe.throw(_("Interface {0} only supports structured output prompts.").format(WORKFLOW_INTERFACE))
    elif prompt.ai_output_mode == "Structured Output (JSON)":
        chat_response = client.chat.completions.create(
            model=(doc_ai.model_structured or doc_ai.model or DEFAULT_MODEL_STRUCTURED),
            messages=[
                {
                    "role": "system",
                    "content": "You are a wizard that generates invoice details in JSON format.",
                },
                {"role": "user", "content": effective_prompt},
            ],
            functions=[
                {
                    "name": "generate_invoice",
                    "description": "Generates an invoice based on the provided schema.",
                    "parameters": json_schema,
                }
            ],
            function_call={"name": "generate_invoice"},
        )
        if chat_response.choices:
            function_call = chat_response.choices[0].message.function_call
            if function_call:
                resp = function_call.arguments
            else:
                resp = ""
        else:
            resp = ""
    # else if AI mode is Chat or None
    else:
        # concat fulltext and prompt
        effective_prompt = f"{prompt.long_text_fnbe}\n\n{doc.get('document_fulltext')}"
        # init chat
        chat_completion = client.chat.completions.create(
            messages=[
                {
                    "role": "user",
                    "content": effective_prompt,
                }
            ],
            model=(doc_ai.model or DEFAULT_MODEL_CHAT),
        )
        if chat_completion.choices:
            resp = chat_completion.choices[0].message.content
        else:
            resp = ""

    # add doctype AI Query
    new_query = frappe.new_doc("AI Query")
    new_query.document_type = prompt.for_doctype
    new_query.paperless_doc = doc.get("name")
    new_query.ai = ai_name
    new_query.ai_prompt_template = prompt.name
    new_query.effective_prompt = effective_prompt
    new_query.ai_response = resp.strip() if resp else ""

    json_pattern = r"\{.*\}"
    if resp is not None:
        matches = re.findall(json_pattern, resp, re.DOTALL)
    else:
        matches = []
    if matches:
        json_content = matches[0]
        try:
            data = json.loads(json_content)
            formatted_json = json.dumps(data, indent=2)
            new_query.ai_response_json = formatted_json
        except json.JSONDecodeError as e:
            new_query.ai_response_json = f"Error on decode JSON: {e}"
    else:
        new_query.ai_response_json = "The content is not in JSON format"
    # save query ai
    new_query.save()
    # Load document paperless and set status
    doc_paperless = frappe.get_doc("Paperless Document", doc.get("name"))
    doc_paperless.status = "AI-Response-Received"
    doc_paperless.save()
    frappe.db.commit()
    # Return success
    if background:
        frappe.publish_realtime(
            "msgprint_end", "Response received successfully, fields updated!"
        )
        return True
    else:
        return f'AI query sucessfull. <a href="{frappe.utils.get_url()}/app/ai-query/{new_query.name}">Check out response</a>.'

def normalize_tax_id(tax_id):
    return "".join((tax_id or "").split()).upper() or None


def get_own_tax_ids():
    return {normalize_tax_id(t) for t in frappe.get_all("Company", pluck="tax_id") if t}


def find_supplier(tax_id, supplier_name):
    candidates = []
    if tax_id:
        candidates = frappe.db.sql(
            """select name, disabled from `tabSupplier`
            where upper(replace(ifnull(tax_id, ''), ' ', '')) = %s
            order by disabled, creation""",
            tax_id,
            as_dict=True,
        )
    if not candidates and supplier_name:
        candidates = frappe.get_all(
            "Supplier",
            filters={"supplier_name": supplier_name},
            fields=["name", "disabled"],
            order_by="disabled asc, creation asc",
        )
    if not candidates and supplier_name:
        candidates = frappe.db.sql(
            """select pi.supplier as name, s.disabled
            from `tabPurchase Invoice` pi
            join `tabSupplier` s on s.name = pi.supplier
            where pi.supplier_name = %s and pi.docstatus = 1
            order by s.disabled, pi.posting_date desc
            limit 1""",
            supplier_name,
            as_dict=True,
        )
    if not candidates:
        return None
    if candidates[0].disabled:
        frappe.throw(
            _("Supplier {0} matches this invoice but is disabled. Enable it or select the correct supplier manually.").format(
                get_link_to_form("Supplier", candidates[0].name)
            ),
            title=_("Supplier disabled"),
        )
    return candidates[0].name


@frappe.whitelist()
def create_supplier(doc):
    doc = json.loads(doc)

    # Extract JSON data
    json_data = doc.get("ai_response_json")
    if not isinstance(json_data, str):
        return "Invalid JSON format"
    try:
        json_data = json.loads(json_data)
    except:
        return "Invalid JSON format"

    invoice_details = json_data.get("InvoiceDetails")
    supplier_ust_id = normalize_tax_id(invoice_details.get("SupplierUstId"))
    supplier_name = invoice_details.get("SupplierName")

    if supplier_ust_id in get_own_tax_ids():
        supplier_ust_id = None

    supplier = find_supplier(supplier_ust_id, supplier_name)
    if supplier:
        supplier = frappe.get_doc("Supplier", supplier)

    if not supplier:
        # Create a new supplier if not found
        supplier = frappe.get_doc(
            {
                "doctype": "Supplier",
                "supplier_name": supplier_name,
                "tax_id": supplier_ust_id,  # Save the SupplierUstId as tax_id
                "supplier_group": "",
                "supplier_type": "Company",
            }
        )
        supplier.insert()
        print(f"Supplier '{supplier.supplier_name}' created successfully!")
        return_msg = "Supplier created successfully"
    else:
        if supplier_ust_id and not supplier.tax_id:
            supplier.tax_id = supplier_ust_id
            supplier.save()
        return_msg = "Supplier already exists, updated successfully"

    # Update AI Query with supplier
    ai_query_doc = frappe.get_doc("AI Query", doc.get("name"))
    ai_query_doc.supplier = supplier.name
    ai_query_doc.save()


    # Create or update Address
    supplier = create_or_update_address(supplier, invoice_details)

    # Create or update Contact with the address reference
    supplier = create_or_update_contact(supplier, invoice_details, supplier.supplier_primary_address)

    # Commit database and return message
    supplier.save()

    return return_msg


def _linked_names(doctype, supplier_name):
    return frappe.get_all(
        "Dynamic Link",
        filters={
            "parenttype": doctype,
            "link_doctype": "Supplier",
            "link_name": supplier_name,
        },
        pluck="parent",
    )


def _norm(value):
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def create_or_update_contact(supplier, invoice_details, address_name):
    person = (invoice_details.get("SupplierContactPerson") or "").strip()
    contact_phone = (invoice_details.get("SupplierContactPhone") or "").strip()
    contact_email = (invoice_details.get("SupplierContactEmail") or "").strip()
    if contact_email and not validate_email_address(contact_email):
        contact_email = ""

    parts = person.split(" ", 1) if person else []
    first_name = parts[0] if parts else supplier.supplier_name
    last_name = parts[1] if len(parts) > 1 else ""

    linked = _linked_names("Contact", supplier.name)
    contact_name = None
    if linked and contact_email:
        contact_name = frappe.db.get_value(
            "Contact Email",
            {"parent": ["in", linked], "parenttype": "Contact", "email_id": contact_email},
            "parent",
        )
    if linked and not contact_name and person:
        for row in frappe.get_all("Contact", filters={"name": ["in", linked]}, fields=["name", "first_name", "last_name"]):
            if _norm(row.first_name) == _norm(first_name) and _norm(row.last_name) == _norm(last_name):
                contact_name = row.name
                break
    if linked and not contact_name and not person and not contact_email:
        contact_name = supplier.supplier_primary_contact if supplier.supplier_primary_contact in linked else linked[0]

    if not contact_name:
        contact = frappe.new_doc("Contact")
        contact.first_name = first_name
        contact.last_name = last_name
        contact.company_name = supplier.supplier_name
        contact.address = address_name
        contact.append("links", {"link_doctype": "Supplier", "link_name": supplier.name})
        if contact_phone:
            contact.append("phone_nos", {"phone": contact_phone, "is_primary_phone": 1})
        if contact_email:
            contact.append("email_ids", {"email_id": contact_email, "is_primary": 1})
        contact.insert()
        contact_name = contact.name
    else:
        contact = frappe.get_doc("Contact", contact_name)
        changed = False
        if address_name and not contact.address:
            contact.address = address_name
            changed = True
        if contact_phone and not any(p.phone == contact_phone for p in contact.phone_nos):
            contact.append("phone_nos", {"phone": contact_phone, "is_primary_phone": 0 if contact.phone_nos else 1})
            changed = True
        if contact_email and not any(e.email_id == contact_email for e in contact.email_ids):
            contact.append("email_ids", {"email_id": contact_email, "is_primary": 0 if contact.email_ids else 1})
            changed = True
        if changed:
            contact.save()

    if not supplier.supplier_primary_contact or supplier.supplier_primary_contact not in _linked_names("Contact", supplier.name):
        supplier.supplier_primary_contact = contact_name
    return supplier


def create_or_update_address(supplier, invoice_details):
    data = invoice_details.get("SupplierAddress") or {}
    street = (data.get("Street") or "").strip()
    city = (data.get("City") or "").strip()
    pincode = (data.get("PostalCode") or "").strip()
    country = get_country(data.get("Country"))

    linked = _linked_names("Address", supplier.name)
    address_name = None
    if linked:
        for row in frappe.get_all("Address", filters={"name": ["in", linked]}, fields=["name", "address_line1", "pincode"]):
            if _norm(row.address_line1) == _norm(street) and _norm(row.pincode) == _norm(pincode):
                address_name = row.name
                break

    if not address_name and street:
        address_doc = frappe.new_doc("Address")
        address_doc.address_title = supplier.supplier_name
        address_doc.address_line1 = street
        address_doc.city = city
        address_doc.pincode = pincode
        address_doc.country = country
        address_doc.append("links", {"link_doctype": "Supplier", "link_name": supplier.name})
        address_doc.insert()
        address_name = address_doc.name
        linked.append(address_name)

    if address_name and (not supplier.supplier_primary_address or supplier.supplier_primary_address not in linked):
        supplier.supplier_primary_address = address_name
    return supplier


@frappe.whitelist()
def create_purchase_invoice(doc):
    doc = json.loads(doc)
    lock_key = re.sub(r"[^\w-]", "_", doc.get("paperless_doc") or doc.get("name") or "")
    try:
        with filelock(f"ai_query_pinv_{lock_key}", timeout=10):
            frappe.db.commit()
            ensure_no_invoice_for_paperless_doc(doc.get("paperless_doc"), doc.get("name"))
            return _create_purchase_invoice(doc)
    except LockTimeoutError:
        frappe.throw(
            _("A Purchase Invoice is already being created for this Paperless Document. Please wait and reload the page."),
            title=_("Invoice is being created"),
        )


def get_invoice_for_paperless_doc(paperless_doc_name, ai_query_name=None):
    candidates = []
    if ai_query_name:
        candidates.append(frappe.db.get_value("AI Query", ai_query_name, "document"))
    if paperless_doc_name:
        frappe_doctype, frappe_document = frappe.db.get_value(
            "Paperless Document", paperless_doc_name, ["frappe_doctype", "frappe_document"]
        ) or (None, None)
        if frappe_doctype == "Purchase Invoice":
            candidates.append(frappe_document)
        if frappe.get_meta("Purchase Invoice").has_field("custom_paperless_document"):
            candidates += frappe.get_all(
                "Purchase Invoice",
                filters={"custom_paperless_document": paperless_doc_name, "is_return": 0},
                pluck="name",
            )
        candidates += frappe.get_all(
            "AI Query",
            filters={"paperless_doc": paperless_doc_name, "document": ["is", "set"]},
            pluck="document",
        )
    for name in dict.fromkeys(c for c in candidates if c):
        if frappe.db.get_value("Purchase Invoice", name, "docstatus") in (0, 1):
            return name


def ensure_no_invoice_for_paperless_doc(paperless_doc_name, ai_query_name=None):
    existing = get_invoice_for_paperless_doc(paperless_doc_name, ai_query_name)
    if not existing:
        return
    invoice_link = get_link_to_form("Purchase Invoice", existing)
    if paperless_doc_name:
        message = _(
            "Paperless Document {0} already has Purchase Invoice {1}. No second invoice will be created. "
            "If the existing invoice is wrong, cancel it or delete the draft first."
        ).format(get_link_to_form("Paperless Document", paperless_doc_name), invoice_link)
    else:
        message = _(
            "AI Query {0} already has Purchase Invoice {1}. No second invoice will be created. "
            "If the existing invoice is wrong, cancel it or delete the draft first."
        ).format(get_link_to_form("AI Query", ai_query_name), invoice_link)
    frappe.throw(message, title=_("Invoice already exists"))


def _create_purchase_invoice(doc):
    # Get JSON data
    json_data_str = doc.get("ai_response_json")

    # Validate JSON format
    if not isinstance(json_data_str, str):
        frappe.throw("Invalid JSON format")
    try:
        json_data = json.loads(json_data_str)
    except json.JSONDecodeError:
        frappe.throw("Invalid JSON format")

    try:
        # Extract necessary fields
        supplier_name = doc.get("supplier")
        invoice_details = json_data.get("InvoiceDetails", {})
        items_purchased = json_data.get("ItemsPurchased", {}).get("ItemList", [])
        payment_information = json_data.get("PaymentInformation", {})

        # Check for missing mandatory keys
        if not supplier_name:
            frappe.throw("Supplier name is missing in the request.")

        if not invoice_details:
            frappe.throw("Invoice details are missing in the JSON data.")

        if not items_purchased:
            frappe.throw("Items purchased are missing in the JSON data.")

        if "InvoiceNumber" not in invoice_details:
            frappe.throw("InvoiceNumber is missing in the InvoiceDetails.")

        if "InvoiceDate" not in invoice_details:
            frappe.throw("InvoiceDate is missing in the InvoiceDetails.")

        # Get supplier from database
        supplier = frappe.db.get_value("Supplier", {"name": supplier_name})
        if not supplier:
            frappe.throw(f"Supplier '{supplier_name}' does not exist.")

        supplier_doc = frappe.get_doc("Supplier", supplier)

        # Check if Purchase Invoice already exists for this InvoiceNumber and Supplier, ignoring canceled invoices
        existing_purchase_invoice = frappe.db.exists(
            "Purchase Invoice",
            {
                "bill_no": invoice_details["InvoiceNumber"],
                "supplier": supplier_doc.name,
                "docstatus": ["!=", 2],  # Exclude canceled invoices
            },
        )
        if existing_purchase_invoice:
            frappe.msgprint(
                f"Purchase Invoice with Invoice Number '{invoice_details['InvoiceNumber']}' already exists for supplier '{supplier_doc.name}'."
            )
            return

       # Extract due date and posting date
        invoice_date = invoice_details.get("InvoiceDate")
        due_date = payment_information.get("PaymentDueDate", invoice_date)

        # Validate and parse invoice_date
        try:
            invoice_date_parsed = getdate(invoice_date)
        except Exception:
            frappe.msgprint(f"Invalid InvoiceDate '{invoice_date}', using current date.")
            invoice_date = today()
            invoice_date_parsed = getdate(invoice_date)

        # Validate and parse due_date
        try:
            due_date_parsed = getdate(due_date)
        except Exception:
            frappe.msgprint(f"Invalid PaymentDueDate '{due_date}', using current date.")
            due_date = today()
            due_date_parsed = getdate(due_date)

        # Ensure due_date is not before invoice_date
        if due_date_parsed < invoice_date_parsed:
            due_date = invoice_date

        is_credit_note, credit_note_reasons = credit_note.classify(
            credit_note.paperless_fulltext(doc.get("paperless_doc")), json_data
        )
        line_sign = credit_note.return_sign(json_data)
        reference_number = (invoice_details.get("ReferenceInvoiceNumber") or "").strip()
        reference_invoice = credit_note.find_reference_invoice(supplier_doc.name, reference_number)

        purchase_invoice = frappe.get_doc(
            {
                "doctype": "Purchase Invoice",
                "supplier": supplier_doc.name,
                "due_date": due_date,
                "bill_no": invoice_details["InvoiceNumber"],
                "bill_date": invoice_details["InvoiceDate"],
                "is_return": 1 if is_credit_note else 0,
                "items": [],
            }
        )
        if is_credit_note and reference_number:
            purchase_invoice.remarks = _("Credit note for invoice {0}").format(reference_number) + (
                f" ({reference_invoice})" if reference_invoice else ""
            )
        # Get destination Item Group for new Items
        item_group = frappe.db.get_single_value(
            "AI Workflow Purchase Invoice Settings", "default_item_group"
        )

        if is_credit_note:
            items_purchased = credit_note.fold_opposite_lines(items_purchased, line_sign)

        # Check and add items to the Purchase Invoice
        for item in items_purchased:

            item_number = item.get("ItemNumber", None)
            # If ItemNumber is missing, generate a new one
            if not item_number:
                item_number = generate_item_number()

            # Ensure the item exists, create if not
            item_doc_name = create_or_get_item(
                item_number,
                item["ItemName"],
                item["Description"],
                supplier_doc.name,
                item_group=item_group,
            )
            item_doc = frappe.get_doc("Item", item_doc_name)

            if is_credit_note:
                quantity, calculated_rate, unit_price, discount_amount, discount_percentage = credit_note.return_line(
                    float(item["Quantity"]), float(item["UnitPrice"]), float(item["Total"]), line_sign
                )
                po_item = create_purchase_invoice_doc_item(item_doc.name, quantity, item_doc.stock_uom, unit_price)
                po_item.discount_amount = discount_amount
                po_item.discount_percentage = discount_percentage
                po_item.rate = calculated_rate
                po_item.amount = calculated_rate * quantity
                po_item.base_rate = calculated_rate
                po_item.base_amount = po_item.amount
                purchase_invoice.append("items", po_item)
                continue

            # Check if quantity and unit price are zero
            if float(item["Quantity"]) == 0 or float(item["UnitPrice"]) == 0:
                calculated_rate = 0
                discount_amount = 0
                discount_percentage = 0
            else:
                # Calculate the rate per unit after discount
                calculated_rate = float(item["Total"]) / float(item["Quantity"])

                # Calculate the discount amount
                discount_amount = (
                    float(item["UnitPrice"]) * float(item["Quantity"])
                ) - float(item["Total"])

                # Calculate the discount percentage
                discount_percentage = (
                    discount_amount
                    / (float(item["UnitPrice"]) * float(item["Quantity"]))
                ) * 100

            # Create a Purchase Invoice Item entry
            po_item = create_purchase_invoice_doc_item(
                item_doc.name,
                float(item["Quantity"]),
                item_doc.stock_uom,
                calculated_rate,
            )

            # Set the price_list_rate to the UnitPrice
            po_item.price_list_rate = float(item["UnitPrice"])

            # Set the discount_amount
            po_item.discount_amount = discount_amount

            # Set the discount_percentage
            po_item.discount_percentage = discount_percentage

            # Set the rate after discount
            po_item.rate = calculated_rate

            # Calculate and set the amount and base_amount fields
            po_item.amount = calculated_rate * float(item["Quantity"])
            po_item.base_rate = calculated_rate  # Assuming base currency is the same
            po_item.base_amount = po_item.amount  # Assuming base currency is the same

            # Add the item to the Purchase Invoice without checking for duplicates
            purchase_invoice.append("items", po_item)

        # Save the Purchase Invoice, which fills taxes_and_charges
        purchase_invoice.insert()

        # Check if the InvoiceDate is different from today's date, and set posting_date if so
        if getdate(purchase_invoice.posting_date) != getdate(
            invoice_details["InvoiceDate"]
        ):
            # If different, enable set_posting_time and update posting_date
            purchase_invoice.set_posting_time = 1
            purchase_invoice.posting_date = invoice_details["InvoiceDate"]
            purchase_invoice.save()

        if not is_credit_note:
            # --- Begin code to handle PaymentMethod and Payment Schedule ---

            # Extract PaymentMethod from payment_information
            payment_method_string = payment_information.get("PaymentMethod")

            # Translate PaymentMethod using AI Workflow Payment Terms Assignment
            payment_term = None
            ai_settings = frappe.get_single("AI Workflow Purchase Invoice Settings")
            if ai_settings.payment_terms_assignments:
                for assignment in ai_settings.payment_terms_assignments:
                    if (
                        assignment.ai_response_paymentmethod_string.lower().strip()
                        == payment_method_string.lower().strip()
                    ):
                        payment_term = assignment.payment_term
                        break

            if not payment_term:
                frappe.throw(
                    f"No payment term found for payment method '{payment_method_string}'"
                )

            # Validate that payment_term exists
            if not frappe.db.exists("Payment Term", payment_term):
                frappe.throw(f"Payment Term '{payment_term}' does not exist in the system.")

            # Set allocate_payment_based_on_payment_terms to 1
            purchase_invoice.allocate_payment_based_on_payment_terms = 1

            # Clear existing payment schedule entries
            purchase_invoice.set("payment_schedule", [])

            # Calculate payment_amount
            payment_amount = purchase_invoice.grand_total  # Assuming full amount

            # Get due_date
            due_date =  purchase_invoice.due_date or payment_information.get("PaymentDueDate")

            # Create payment schedule entry
            payment_schedule_entry = {
                "doctype": "Payment Schedule",
                "payment_term": payment_term,
                "due_date": due_date,
                "invoice_portion": 100,
                "payment_amount": payment_amount,
            }
            purchase_invoice.append("payment_schedule", payment_schedule_entry)

            # Save the purchase_invoice with the new payment schedule
            purchase_invoice.save()

        # --- End code to handle PaymentMethod and Payment Schedule ---

        # Apply Purchase Taxes and Charges Template
        if purchase_invoice.taxes_and_charges:
            taxes_and_charges = get_taxes_and_charges(
                "Purchase Taxes and Charges Template",
                purchase_invoice.taxes_and_charges,
            )
            purchase_invoice.set("taxes", taxes_and_charges)
        
        #Link to Paperless Document
        paperless_doc_name = doc.get("paperless_doc")
        if paperless_doc_name:
            purchase_invoice.custom_paperless_document = paperless_doc_name

        purchase_invoice.save()

        if is_credit_note:
            purchase_invoice.add_comment(
                "Comment",
                _("Booked as credit note (return) because: {0}").format(
                    "; ".join(frappe.utils.escape_html(r) for r in credit_note_reasons)
                ),
            )

        # If paperless app is installed:
        if "frappe_goes_paperless" in frappe.get_installed_apps():
            # Attach link to paperless preview
            paperless_document_id = frappe.db.get_value(
                "Paperless Document",
                {"name": doc.get("paperless_doc")},
                "paperless_document_id",
            )
            if paperless_document_id:
                paperless_server, _token = get_paperless_settings()
                file_url = (
                    f"{paperless_server}/api/documents/{paperless_document_id}/preview/"
                )
                if not frappe.db.exists(
                    "File",
                    {
                        "file_url": file_url,
                        "attached_to_doctype": "Purchase Invoice",
                        "attached_to_name": purchase_invoice.name,
                    },
                ):
                    file_doc = frappe.new_doc("File")
                    file_doc.file_url = file_url
                    file_doc.file_name = "View Document"
                    file_doc.is_private = 1
                    file_doc.attached_to_doctype = "Purchase Invoice"
                    file_doc.attached_to_name = purchase_invoice.name
                    file_doc.save()

        # Update AI Query with the Purchase Invoice document
        ai_query_doc = frappe.get_doc("AI Query", doc.get("name"))
        ai_query_doc.document = purchase_invoice.name
        ai_query_doc.save()

        # Commit changes to the database
        frappe.db.commit()
        return purchase_invoice.name

    except KeyError as e:
        frappe.throw(f"Missing key in JSON data: {str(e)}")

    except Exception as e:
        frappe.throw(f"An unexpected error occurred: {str(e)}")




ITEM_CODE_FROM_NAMING_RULE = "neu"


def create_or_get_item(
    supplier_item_code,
    item_name,
    item_description,
    supplier_name,
    item_group="All Item Groups",
    stock_uom="Stk",
):
    # Check if the supplier's item code is already linked to any existing item
    linked_item = frappe.db.get_value(
        "Item Supplier",
        {"supplier_part_no": supplier_item_code, "supplier": supplier_name},
        "parent",
    )

    if linked_item:
        # If it is linked, return the existing item
        print(
            f"Item with supplier's item code '{supplier_item_code}' already exists as '{linked_item}'."
        )
        return linked_item

    # If not linked, create a new item
    item = frappe.get_doc(
        {
            "doctype": "Item",
            "item_code": ITEM_CODE_FROM_NAMING_RULE,
            "item_name": item_name,
            "description": item_description,
            "item_group": item_group,
            "stock_uom": stock_uom,
            "is_stock_item": 1,  # Set as a stock item
            "include_item_in_manufacturing": 0,
            "supplier_items": [
                {"supplier": supplier_name, "supplier_part_no": supplier_item_code}
            ],
        }
    )
    item.insert()
    frappe.db.commit()
    print(
        f"Item '{item.item_code}' created successfully with supplier's item code '{supplier_item_code}'!"
    )
    return item.name


def create_purchase_invoice_doc_item(item_code, qty, uom, price_list_rate):
    return frappe.get_doc(
        {
            "doctype": "Purchase Invoice Item",
            "item_code": item_code,
            "qty": qty,
            "uom": uom,
            "price_list_rate": price_list_rate,
        }
    )

def update_paperless_document_status(doc, method):
    """
    Updates the matching Paperless Document when a Purchase Invoice is submitted or canceled.
    """
    paperless_doc_name = doc.custom_paperless_document
    if not paperless_doc_name:
        frappe.msgprint("No Paperless Document linked to this Purchase Invoice.")
        return

    try:
        paperless_doc = frappe.get_doc("Paperless Document", paperless_doc_name)
    except frappe.DoesNotExistError:
        frappe.throw(f"Paperless Document '{paperless_doc_name}' not found.")
        return

    if method == "on_submit":
        current = paperless_doc.frappe_document
        if (
            paperless_doc.frappe_doctype == "Purchase Invoice"
            and current
            and current != doc.name
            and frappe.db.get_value("Purchase Invoice", current, "docstatus") in (0, 1)
        ):
            frappe.throw(
                _("Paperless Document {0} is already linked to Purchase Invoice {1}. This invoice will not be submitted.").format(
                    get_link_to_form("Paperless Document", paperless_doc_name),
                    get_link_to_form("Purchase Invoice", current),
                ),
                title=_("Paperless Document already booked"),
            )
        # Update fields upon submission
        paperless_doc.status = "Workflow Successful"
        paperless_doc.frappe_doctype = "Purchase Invoice"
        paperless_doc.frappe_document = doc.name
    elif method == "on_cancel":
        if paperless_doc.frappe_document not in (None, "", doc.name):
            return
        # Update status upon cancellation
        paperless_doc.status = "Destination Document Cancelled"
        # Optionally clear fields
        # paperless_doc.frappe_doctype = ""
        # paperless_doc.frappe_document = ""
    else:
        # Handle other methods if necessary
        pass

    # Save changes
    paperless_doc.save(ignore_permissions=True)

def generate_item_number():
    # Generate a random combination of 10 digits and letters
    random_part = ''.join(random.choices(string.ascii_uppercase + string.digits, k=10))
    return f"AI-{random_part}"


def validate_unique_paperless_document(doc, method=None):
    paperless_doc_name = doc.get("custom_paperless_document")
    if not paperless_doc_name or doc.get("is_return"):
        return
    other = frappe.db.get_value(
        "Purchase Invoice",
        {
            "custom_paperless_document": paperless_doc_name,
            "name": ["!=", doc.name],
            "docstatus": ["!=", 2],
            "is_return": 0,
        },
        "name",
    )
    if other:
        frappe.throw(
            _("Paperless Document {0} already belongs to Purchase Invoice {1}. If this is a different invoice, clear the Paperless Document field.").format(
                get_link_to_form("Paperless Document", paperless_doc_name),
                get_link_to_form("Purchase Invoice", other),
            ),
            title=_("Paperless Document already in use"),
        )
