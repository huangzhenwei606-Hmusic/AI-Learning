import ast
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
import re
import unittest


source = Path(__file__).with_name('invoice_message_documents.py').read_text()
node = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == 'invoice_message_amount')
namespace = dict(Decimal=Decimal, ROUND_HALF_UP=ROUND_HALF_UP, re=re)
exec(compile(ast.Module(body=[node], type_ignores=[]), 'invoice_message_documents.py', 'exec'), namespace)
amount_text = namespace['invoice_message_amount']


class InvoiceMessageAmountTest(unittest.TestCase):
    def test_tuition_plus_cancellation_fee_preserves_owner_text(self):
        text = 'Hi Sylvia Lai,\nAmount due: $750.00\nPackage: 10 lessons from 12/26\ntracking: https://docs.google.com/example'
        self.assertEqual(amount_text(text, {'total': Decimal('772.50')}), text.replace('$750.00', '$772.50'))

    def test_partial_payment_and_split_payer_document(self):
        self.assertEqual(amount_text('Amount due: $750.00', {'total': '386.25', 'paid_amount': '100'}), 'Amount due: $286.25')

    def test_paid_and_overpaid_never_request_more_money(self):
        for doc in [{'total': 772.5, 'paid': True}, {'total': 772.5, 'paid_amount': 800}]:
            self.assertEqual(amount_text('Amount due: $750.00', doc), 'Amount due: $0.00')

    def test_sms_inline_amount_and_multiple_amounts(self):
        text = 'Invoice #370. Amount due: $750.00. Zelle: 650977125. Fee $22.50'
        self.assertEqual(amount_text(text, {'total': '772.50'}), text.replace('$750.00', '$772.50'))

    def test_missing_amount_gets_explicit_total(self):
        self.assertEqual(amount_text('Custom note', {'total': '1250'}), 'Custom note\n\nAmount due: $1,250.00')


if __name__ == '__main__':
    unittest.main()
