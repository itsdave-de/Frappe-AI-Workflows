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

    def test_fold_opposite_lines(self):
        items = [
            {"ItemName": "Notebook", "Quantity": 1, "UnitPrice": 1524.03, "Total": 1524.03},
            {"ItemName": "Restocking", "Quantity": 1, "UnitPrice": -25, "Total": -25},
            {"ItemName": "Versicherung", "Quantity": 1, "UnitPrice": -11.58, "Total": -11.58},
        ]
        data = {"ItemsPurchased": {"ItemList": items}}
        folded = credit_note.fold_opposite_lines(items, credit_note.return_sign(data))
        self.assertEqual(len(folded), 1)
        self.assertAlmostEqual(folded[0]["Total"], 1487.45)
        qty, rate, *_ = credit_note.return_line(folded[0]["Quantity"], folded[0]["UnitPrice"], folded[0]["Total"], -1)
        self.assertEqual(qty, -1)
        self.assertAlmostEqual(rate, 1487.45)
        same = [{"Total": 10}, {"Total": 5}]
        self.assertEqual(credit_note.fold_opposite_lines(same, -1), same)
