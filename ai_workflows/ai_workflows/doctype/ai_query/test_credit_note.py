from frappe.tests import UnitTestCase

from ai_workflows.ai_workflows.doctype.ai_query import credit_note


class TestCreditNote(UnitTestCase):
    def test_headings(self):
        for text in (
            "Muster GmbH\nGUTSCHRIFT 4711\nPos Menge",
            "Rechnungskorrektur Nr. SG0815",
            "RECHNUNGSKORREKTUR-NR. 123456",
            "RECHNUNGS-KORREKTUR 99887766",
            "Gutschriftsnummer: XY0001",
            "Credit Note CN-1",
        ):
            self.assertTrue(credit_note.classify(text)[0], text)

    def test_invoices_mentioning_credits(self):
        for text in (
            "RECHNUNG 4711\nBetrag inklusive Gutschriften\nGesamtbetrag 119,00 EUR",
            "Rechnung\nAnteilige Gutschrift Tarifwechsel -5,00\nRechnungsbetrag 50,00",
            "Rechnung 12\nDie Gutschrift erfolgt mit der nächsten Rechnung",
        ):
            self.assertFalse(credit_note.classify(text)[0], text)

    def test_negative_total(self):
        self.assertTrue(credit_note.classify("Beleg 1\nZahlbetrag: 97,06- €")[0])
        self.assertTrue(credit_note.classify("Beleg 1\nGesamtbetrag -12,50 EUR")[0])
        self.assertFalse(credit_note.classify("Beleg 1\nGesamtbetrag 12,50 EUR")[0])

    def test_ai_data(self):
        self.assertTrue(credit_note.classify("", {"InvoiceDetails": {"DocumentType": "CreditNote"}})[0])
        self.assertTrue(credit_note.classify("", {"FinancialSummary": {"TotalAmountDue": -10}})[0])
        self.assertFalse(credit_note.classify("", {"InvoiceDetails": {"DocumentType": "Invoice"}, "FinancialSummary": {"TotalAmountDue": 10}})[0])

    def test_return_lines(self):
        data = {"ItemsPurchased": {"ItemList": [{"Total": 100}, {"Total": 4.21}]}}
        sign = credit_note.return_sign(data)
        qty, rate, price, disc, pct = credit_note.return_line(2, 50, 100, sign)
        self.assertEqual((qty, rate, price), (-2, 50, 50))
        qty, rate, price, disc, pct = credit_note.return_line(-2, 60, -100, credit_note.return_sign({"ItemsPurchased": {"ItemList": [{"Total": -100}]}}))
        self.assertEqual((qty, rate, price, disc), (-2, 50, 60, 10))

    def test_schema(self):
        schema = credit_note.extend_schema({"type": "object", "properties": {"InvoiceDetails": {"type": "object", "properties": {"InvoiceNumber": {"type": "string"}}}}})
        props = schema["properties"]["InvoiceDetails"]["properties"]
        self.assertIn("DocumentType", props)
        self.assertIn("InvoiceNumber", props)
