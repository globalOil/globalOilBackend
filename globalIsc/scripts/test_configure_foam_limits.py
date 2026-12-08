import unittest
from configure_foam_limits_via_api import build_criteria


class FoamCriteriaTests(unittest.TestCase):
    def test_empty_rows_are_omitted_and_partial_values_preserved(self):
        keys = ('espuma_seq_i', 'espuma_seq_ii', 'espuma_seq_iii')
        leaves = {key: [{'codigo': key + '_1'}, {'codigo': key + '_2'}] for key in keys}
        def item(name, values):
            return {'id': 1 if name == 'TDH' else 2, 'codigo': name, 'nombre': name,
                    'valores': [{'campo_info': {'codigo': k}, 'valor': v} for k, v in values.items()]}
        criteria, omitted = build_criteria([item('TDH', {}), item('HM', {'espuma_seq_i': '150/0'})], 7, leaves)
        self.assertEqual([row['nombre'] for row in criteria], ['HM'])
        self.assertEqual(criteria[0]['valores']['espuma_seq_i_2']['max_aceptable'], '0')
        self.assertEqual([row['nombre'] for row in omitted], ['TDH'])


if __name__ == '__main__':
    unittest.main()
