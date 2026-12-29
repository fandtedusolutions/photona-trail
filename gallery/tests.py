from django.test import SimpleTestCase
from django.template.loader import render_to_string

from .whatsapp import format_whatsapp_phone, combine_country_code_and_phone


class WhatsAppPhoneFormattingTests(SimpleTestCase):
    def test_format_whatsapp_phone_international_and_indian(self):
        # Indian numbers without '+' prefix
        self.assertEqual(format_whatsapp_phone('9876543210'), '919876543210')
        self.assertEqual(format_whatsapp_phone('09876543210'), '919876543210')
        self.assertEqual(format_whatsapp_phone('919876543210'), '919876543210')
        self.assertEqual(format_whatsapp_phone('+91 9876543210'), '919876543210')

        # International numbers with '+' prefix (including 10-digit totals!)
        self.assertEqual(format_whatsapp_phone('+6591234567'), '6591234567')
        self.assertEqual(format_whatsapp_phone('+9607123456'), '9607123456')
        self.assertEqual(format_whatsapp_phone('+971501234567'), '971501234567')
        self.assertEqual(format_whatsapp_phone('+14155551234'), '14155551234')
        self.assertEqual(format_whatsapp_phone('+447911123456'), '447911123456')
        self.assertEqual(format_whatsapp_phone('+33612345678'), '33612345678')

        # Empty / invalid
        self.assertIsNone(format_whatsapp_phone(''))
        self.assertIsNone(format_whatsapp_phone(None))

    def test_combine_country_code_and_phone(self):
        self.assertEqual(combine_country_code_and_phone('+91', '9876543210'), '+919876543210')
        self.assertEqual(combine_country_code_and_phone('+971', '0501234567'), '+971501234567')
        self.assertEqual(combine_country_code_and_phone('+65', '91234567'), '+6591234567')
        self.assertEqual(combine_country_code_and_phone('other', '612345678', '33'), '+33612345678')
        self.assertEqual(combine_country_code_and_phone('other', '0612345678', '+33'), '+33612345678')
        self.assertEqual(combine_country_code_and_phone('+91', ''), '')

    def test_country_code_select_partial_renders_other_option(self):
        html = render_to_string('gallery/_country_code_select.html')
        self.assertIn('value="+91"', html)
        self.assertIn('value="+971"', html)
        self.assertIn('value="other"', html)
        self.assertIn('name="custom_country_code"', html)

