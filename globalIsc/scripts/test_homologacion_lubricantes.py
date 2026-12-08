import unittest

from etl_global_oil_domain import homologate_lubricant
from load_historic_samples_via_api import sample_payload


class LubricantHomologationTests(unittest.TestCase):
    def test_confirmed_product_uses_homologated_values_and_preserves_source(self):
        payload = sample_payload({'LUBRICANTE': 'MAXGEAR ISO 320', 'FECHA': '2025-01-01'}, 1, [])
        self.assertEqual(payload['referencia_marca'], 'MAXGEAR ISO VG 320')
        self.assertEqual(payload['campos_adicionales']['fabricante'], 'Global Oil')
        self.assertEqual(payload['campos_adicionales']['lubricante_origen'], 'MAXGEAR ISO 320')

    def test_unknown_manufacturer_does_not_use_candidate(self):
        payload = sample_payload({'LUBRICANTE': 'GEAR 320', 'FECHA': '2025-01-01'}, 1, [])
        self.assertEqual(payload['referencia_marca'], 'GEAR ISO VG 320')
        self.assertIsNone(payload['campos_adicionales']['fabricante'])

    def test_ambiguous_reference_and_unmatched_are_preserved(self):
        source = 'MAXFLUID ISO 46 HM MAXFLUID ISO-L HM-ISO 100'
        payload = sample_payload({'LUBRICANTE': source, 'FECHA': '2025-01-01'}, 1, [])
        self.assertEqual(payload['referencia_marca'], source)
        self.assertIsNone(homologate_lubricant('UN PRODUCTO NO LISTADO'))


if __name__ == '__main__':
    unittest.main()
