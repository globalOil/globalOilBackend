import unittest

from load_measurement_units_via_api import UNITS, seed_units


class FakeApi:
    def __init__(self):
        self.data = {"technical-catalogs/unit-categories/": [], "technical-catalogs/units/": []}

    def get(self, path, params):
        term = params["search"].casefold()
        return [row for row in self.data[path] if term in str(row.get("nombre", "")).casefold() or term in str(row.get("simbolo", "")).casefold()]

    def post(self, path, payload):
        row = {"id": len(self.data[path]) + 1, **payload}
        self.data[path].append(row)
        return row


class SeedMeasurementUnitsTests(unittest.TestCase):
    def test_repeated_run_does_not_duplicate_or_modify_existing_units(self):
        api = FakeApi()
        first = seed_units(api)
        second = seed_units(api)
        self.assertEqual(first["unidades_creadas"], len(UNITS))
        self.assertEqual(second["unidades_creadas"], 0)
        self.assertEqual(second["existentes"], len(UNITS))
        self.assertFalse(second["advertencias"])

    def test_does_not_reassign_existing_unit(self):
        api = FakeApi()
        api.data["technical-catalogs/units/"].append({"id": 1, "nombre": "Otra", "simbolo": "ppm", "categoria": 999, "activo": True})
        result = seed_units(api)
        self.assertEqual(api.data["technical-catalogs/units/"][0]["categoria"], 999)
        self.assertTrue(any("ppm" in warning for warning in result["advertencias"]))
