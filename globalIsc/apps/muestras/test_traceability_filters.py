from datetime import timedelta

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.misc.api.models.companies.index import Empresa
from apps.muestras.api.models.auditoria import EventoAuditoriaOperativa
from apps.users.api.models.index import User


class TraceabilityFiltersTests(TestCase):
    def setUp(self):
        self.company = Empresa.objects.create(nombre="Compañía trazabilidad")
        self.user = User.objects.create_user(email="traza@example.com", password="password", role=User.Role.GLOBAL, is_active=True)
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.first = EventoAuditoriaOperativa.objects.create(actor=self.user, empresa=self.company, tipo_entidad="muestra", entidad_id="M1", accion="zeta")
        self.second = EventoAuditoriaOperativa.objects.create(actor=self.user, empresa=self.company, tipo_entidad="muestra", entidad_id="M2", accion="alfa")
        EventoAuditoriaOperativa.objects.filter(pk=self.first.pk).update(creado_en=timezone.now() - timedelta(days=2))

    def test_sorting_happens_before_server_pagination(self):
        response = self.client.get("/api/lubrication/traceability/", {"orden": "accion", "page_size": 1})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["results"][0]["accion"], "alfa")
        response = self.client.get("/api/lubrication/traceability/", {"orden": "-accion", "page_size": 1})
        self.assertEqual(response.data["results"][0]["accion"], "zeta")

    def test_filters_match_summary_and_results(self):
        params = {"empresa": self.company.pk, "actor": self.user.pk, "fecha_desde": timezone.localdate().isoformat()}
        response = self.client.get("/api/lubrication/traceability/", params)
        summary = self.client.get("/api/lubrication/traceability/summary/", params)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["id"], self.second.pk)
        self.assertEqual(summary.data["total"], 1)

    def test_invalid_sort_falls_back_to_most_recent(self):
        response = self.client.get("/api/lubrication/traceability/", {"orden": "--accion"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["results"][0]["id"], self.second.pk)
