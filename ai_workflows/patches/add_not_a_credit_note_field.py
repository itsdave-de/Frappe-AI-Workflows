from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def execute():
    create_custom_fields(
        {
            "Purchase Invoice": [
                {
                    "fieldname": "ai_not_a_credit_note",
                    "label": "Document is not a credit note",
                    "fieldtype": "Check",
                    "insert_after": "is_return",
                    "depends_on": "eval:!doc.is_return && doc.custom_paperless_document",
                    "description": "Confirms that the linked document is an invoice although it looks like a credit note.",
                    "no_copy": 1,
                    "print_hide": 1,
                    "module": "AI Workflows",
                }
            ]
        },
        update=True,
    )
