from django.test import TestCase

from apps.activesTree.api.models.index import Lubricante
from apps.muestras.api.serializers.loteMuestras.index import LoteMuestrasCreateSerializer


class LubricantIntakeTests(TestCase):
    def setUp(self):
        self.lubricant = Lubricante.objects.create(nombre="Global Oil ISO 68", fabricante="Global Oil", referencia="ISO 68")
        self.serializer = LoteMuestrasCreateSerializer()

    def resolve(self, manufacturer, reference):
        return self.serializer._resolve_lubricant(None, {"campos_adicionales": {"fabricante": manufacturer}, "referencia_marca": reference})

    def test_existing_pair_is_reused_ignoring_case_and_surrounding_spaces(self):
        data = self.resolve(" gLobal Oil ", " iso 68 ")
        self.assertEqual(Lubricante.objects.count(), 1)
        self.assertEqual(data["campos_adicionales"]["lubricante_catalogo_id"], self.lubricant.pk)
        self.assertEqual(data["campos_adicionales"]["fabricante"], "Global Oil")
        self.assertEqual(data["referencia_marca"], "ISO 68")

    def test_new_reference_reuses_known_manufacturer_spelling(self):
        data = self.resolve("global oil", "ISO 100")
        self.assertEqual(Lubricante.objects.count(), 2)
        self.assertEqual(data["campos_adicionales"]["fabricante"], "Global Oil")
        self.assertEqual(data["referencia_marca"], "ISO 100")

    def test_new_manufacturer_and_reference_are_created(self):
        data = self.resolve("Otro fabricante", "Nueva referencia")
        self.assertTrue(Lubricante.objects.filter(pk=data["campos_adicionales"]["lubricante_catalogo_id"], fabricante="Otro fabricante", referencia="Nueva referencia").exists())
