import io
import zipfile
from unittest.mock import patch
from pypdf import PdfReader, PdfWriter

from django.core import mail
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import resolve, reverse
from django.utils import timezone
from rest_framework.test import APIRequestFactory
from rest_framework.test import force_authenticate

from apps.misc.api.models.companies.index import Empresa
from apps.activesTree.api.models.machines.index import Maquina
from apps.muestras.api.models.loteMuestras.index import LoteMuestras
from apps.muestras.api.models.muestras.index import Muestra
from apps.reporte.api.models.index import Reporte
from apps.reporte.api.views.index import (
    ReporteViewSet,
    _clean_limit_label,
    _historical_comment_for,
    _historical_comment_lookup,
    _report_limit_bands,
    _report_status,
    _trend_chart_data_uri,
)
from apps.users.api.models.index import SecurityRole, User, UserCompanyProfile


class ReportSemaphoreTests(SimpleTestCase):
    def test_report_approval_routes_are_registered(self):
        canonical = reverse("reporte-aprobar", kwargs={"pk": 15})
        cached_client_alias = reverse("reporte-aprobar-alias", kwargs={"pk": 15})

        self.assertEqual(canonical, "/api/lubrication/reports/15/approve/")
        self.assertEqual(cached_client_alias, "/api/lubrication/reports/15/aprobar/")
        self.assertEqual(resolve(canonical).url_name, "reporte-aprobar")
        self.assertEqual(resolve(cached_client_alias).url_name, "reporte-aprobar-alias")

    def test_semaphore_statuses_remain_distinct(self):
        self.assertEqual(_report_status("CRITICO"), "CRÍTICO")
        self.assertEqual(_report_status("NO_DESEADO"), "ALERTA")
        self.assertEqual(_report_status("NORMAL"), "ACEPTABLE")

    def test_limit_bands_format_structured_rule_without_raw_dict(self):
        bands = _report_limit_bands({
            "operator": "between",
            "unit": "cSt",
            "limit_value": {
                "min_critico": 12,
                "min_aceptable": 22,
                "max_aceptable": 25,
                "max_critico": 33,
                "usar_amarillo": True,
            },
        })

        self.assertEqual(bands["acceptable"], "Entre 22 cSt y 25 cSt")
        self.assertEqual(
            bands["warning"],
            "Desde 12 cSt hasta antes de 22 cSt; o Más de 25 cSt y hasta 33 cSt",
        )
        self.assertEqual(bands["critical"], "Menor que 12 cSt; o Mayor que 33 cSt")
        self.assertNotIn("{", " ".join(bands.values()))

    def test_empty_warning_gap_is_not_rendered(self):
        bands = _report_limit_bands({
            "operator": "max",
            "limit_value": {
                "max_aceptable": 0,
                "max_critico": 0,
                "usar_amarillo": True,
            },
        })

        self.assertEqual(bands["acceptable"], "Hasta 0")
        self.assertEqual(bands["warning"], "")
        self.assertEqual(bands["critical"], "Mayor que 0")

    def test_legacy_dict_limit_is_never_printed(self):
        self.assertEqual(
            _clean_limit_label("{'min_aceptable': 10, 'max_aceptable': 20}"),
            "Límite configurado",
        )

    def test_historical_comment_matches_legacy_viscosity_label(self):
        class HistoricalSample:
            campos_adicionales = {
                "comentarios_origen": {
                    "COM_Viscosidad Cinemática 100° C": "NO DESEADO",
                }
            }

        lookup = _historical_comment_lookup(HistoricalSample())
        self.assertEqual(
            _historical_comment_for(lookup, "Viscosidad cinemática a 100 °C"),
            "NO DESEADO",
        )

    def test_trend_chart_is_embedded_as_a_pdf_safe_image(self):
        chart = _trend_chart_data_uri("ESP · Espuma", [{
            "label": "EI (ml/ml)",
            "points": [
                {"value": 2.0, "label": "01/10/2026"},
                {"value": 4.0, "label": "10/10/2026"},
            ],
        }])

        self.assertTrue(chart.startswith("data:image/png;base64,"))


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class ReportEmailTests(TestCase):
    def setUp(self):
        self.company = Empresa.objects.create(nombre="Cliente reporte", email="cliente@example.com")
        self.user = User.objects.create_user(
            email="report-owner@example.com",
            password="test-password",
            empresa=self.company,
        )
        self.batch = LoteMuestras.objects.create(
            id="L20269999",
            cliente_empresa=self.company,
            contacto_email="destino@example.com",
            fecha_envio=timezone.localdate(),
            usuario_registro=self.user,
        )
        self.sample = Muestra.objects.create(
            id="M20269999",
            lote=self.batch,
            fecha_toma=timezone.now(),
            usuario_registro=self.user,
        )
        self.report = Reporte.objects.create(
            consecutivo="R20269999",
            muestra=self.sample,
            lote=self.batch,
            version=1,
            fecha_emision=timezone.now(),
            usuario_emision=self.user,
        )

    @patch.object(ReporteViewSet, "_render_report_html", return_value="<html></html>")
    @patch.object(ReporteViewSet, "_generar_pdf", return_value={"pdf": b"%PDF-test"})
    def test_email_contains_download_link_and_pdf_attachment(self, _pdf, _html):
        self._approve(self.report)
        factory = APIRequestFactory()
        raw_request = factory.post("/api/lubrication/reports/1/send-email/", {}, format="json")
        raw_request.user = self.user

        view = ReporteViewSet()
        view.action_map = {"post": "send_email_report"}
        request = view.initialize_request(raw_request)
        request.user = self.user
        view.request = request
        view.action = "send_email_report"
        view.format_kwarg = None
        view.kwargs = {"pk": self.report.pk}
        view.get_object = lambda: self.report

        response = view.send_email_report(request, pk=self.report.pk)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("imprimir_reporte/?pdf=", mail.outbox[0].body)
        self.assertEqual(mail.outbox[0].attachments[0][2], "application/pdf")

    def test_unapproved_report_cannot_be_sent_to_client(self):
        factory = APIRequestFactory()
        raw_request = factory.post("/api/lubrication/reports/1/send-email/", {}, format="json")
        raw_request.user = self.user
        view = ReporteViewSet()
        view.action_map = {"post": "send_email_report"}
        request = view.initialize_request(raw_request)
        request.user = self.user
        view.request = request
        view.action = "send_email_report"
        view.format_kwarg = None
        view.kwargs = {"pk": self.report.pk}
        view.get_object = lambda: self.report

        response = view.send_email_report(request, pk=self.report.pk)

        self.assertEqual(response.status_code, 400)
        self.assertFalse(mail.outbox)

    def test_generate_uses_account_default_signature(self):
        self.user.is_superuser = True
        self.user.is_active = True
        self.user.firma_predeterminada.name = "firmas_usuarios/firma-admin.png"
        self.user.save(update_fields=["is_superuser", "is_active", "firma_predeterminada"])
        self.sample.is_revisado = True
        self.sample.campos_adicionales = {
            "interpretacion": {"conclusion": "Muestra evaluada."},
        }
        self.sample.save(update_fields=["is_revisado", "campos_adicionales"])

        factory = APIRequestFactory()
        request = factory.post(
            "/api/lubrication/reports/generate-from-interpretation/",
            {"muestra": self.sample.id},
            format="json",
        )
        force_authenticate(request, user=self.user)
        view = ReporteViewSet.as_view({"post": "generate_from_interpretation"})

        response = view(request)

        self.assertEqual(response.status_code, 201)
        generated = Reporte.objects.get(pk=response.data["id"])
        self.assertEqual(generated.firma_ruta, "firmas_usuarios/firma-admin.png")

    def test_generating_again_advances_the_same_sample_version(self):
        """A new report is a new version, never a duplicate-key error."""
        self.user.is_superuser = True
        self.user.is_active = True
        self.user.save(update_fields=["is_superuser", "is_active"])
        self.sample.is_revisado = True
        self.sample.campos_adicionales = {"interpretacion": {"conclusion": "Muestra evaluada."}}
        self.sample.save(update_fields=["is_revisado", "campos_adicionales"])
        view = ReporteViewSet.as_view({"post": "generate_from_interpretation"})

        for expected_version in (2, 3):
            request = APIRequestFactory().post(
                "/api/lubrication/reports/generate-from-interpretation/",
                {"muestra": self.sample.id},
                format="json",
            )
            force_authenticate(request, user=self.user)
            response = view(request)
            self.assertEqual(response.status_code, 201, response.data)
            self.assertEqual(response.data["version"], expected_version)

    def test_report_can_be_generated_with_saved_empty_interpretation(self):
        self.user.is_superuser = True
        self.user.is_active = True
        self.user.save(update_fields=["is_superuser", "is_active"])
        self.sample.is_revisado = True
        self.sample.campos_adicionales = {"interpretacion": {"guardada": True, "conclusion": "", "comentarios_manuales": []}}
        self.sample.save(update_fields=["is_revisado", "campos_adicionales"])
        request = APIRequestFactory().post(
            "/api/lubrication/reports/generate-from-interpretation/",
            {"muestra": self.sample.id}, format="json",
        )
        force_authenticate(request, user=self.user)
        response = ReporteViewSet.as_view({"post": "generate_from_interpretation"})(request)
        self.assertEqual(response.status_code, 201, response.data)

    def test_generate_batch_from_interpretation_creates_one_report_per_sample(self):
        self.user.is_superuser = True
        self.user.is_active = True
        self.user.save(update_fields=["is_superuser", "is_active"])
        self.sample.is_revisado = True
        self.sample.campos_adicionales = {"interpretacion": {"conclusion": "Muestra evaluada."}}
        self.sample.save(update_fields=["is_revisado", "campos_adicionales"])

        factory = APIRequestFactory()
        request = factory.post(
            "/api/lubrication/reports/generate-batch-from-interpretation/",
            {"lote": self.batch.id, "responsable": "Responsable del lote"},
            format="json",
        )
        force_authenticate(request, user=self.user)
        view = ReporteViewSet.as_view({"post": "generate_batch_from_interpretation"})

        response = view(request)

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["generated"], 1)
        self.assertTrue(Reporte.objects.filter(muestra=self.sample, Responsable="Responsable del lote").exists())

    def test_generate_batch_from_interpretation_handles_nine_samples_atomically(self):
        """A production-size batch must not rebuild the whole lot per sample."""
        self.user.is_superuser = True
        self.user.is_active = True
        self.user.save(update_fields=["is_superuser", "is_active"])
        samples = [self.sample]
        for number in range(1, 9):
            samples.append(Muestra.objects.create(
                id=f"M202698{number:02d}",
                lote=self.batch,
                fecha_toma=timezone.now(),
                usuario_registro=self.user,
            ))
        for sample in samples:
            sample.is_revisado = True
            sample.campos_adicionales = {"interpretacion": {"conclusion": f"Muestra {sample.id} evaluada."}}
            sample.save(update_fields=["is_revisado", "campos_adicionales"])

        request = APIRequestFactory().post(
            "/api/lubrication/reports/generate-batch-from-interpretation/",
            {"lote": self.batch.id},
            format="json",
        )
        force_authenticate(request, user=self.user)
        response = ReporteViewSet.as_view({"post": "generate_batch_from_interpretation"})(request)

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["generated"], 9)
        self.assertEqual(Reporte.objects.filter(lote=self.batch).count(), 10)
        self.assertEqual(len({report["consecutivo"] for report in response.data["reports"]}), 9)

    def test_generate_selection_ignores_unselected_unreviewed_sample(self):
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.sample.is_revisado = True
        self.sample.campos_adicionales = {"interpretacion": {"guardada": True}}
        self.sample.save(update_fields=["is_revisado", "campos_adicionales"])
        other = Muestra.objects.create(id="M20269888", lote=self.batch, fecha_toma=timezone.now(), usuario_registro=self.user)
        request = APIRequestFactory().post(
            "/api/lubrication/reports/generate-batch-from-interpretation/",
            {"lote": self.batch.id, "muestras": [self.sample.id]}, format="json",
        )
        force_authenticate(request, user=self.user)
        response = ReporteViewSet.as_view({"post": "generate_batch_from_interpretation"})(request)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual([item["muestra"] for item in response.data["reports"]], [self.sample.id])
        self.assertFalse(Reporte.objects.filter(muestra=other).exists())

    def test_generate_selection_rejects_unknown_sample_without_creating_reports(self):
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        request = APIRequestFactory().post(
            "/api/lubrication/reports/generate-batch-from-interpretation/",
            {"lote": self.batch.id, "muestras": [self.sample.id, "NO-EXISTE"]}, format="json",
        )
        force_authenticate(request, user=self.user)
        response = ReporteViewSet.as_view({"post": "generate_batch_from_interpretation"})(request)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(Reporte.objects.filter(lote=self.batch).count(), 1)

    def test_bulk_approval_then_publication(self):
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        factory = APIRequestFactory()
        for action in ("bulk_approve", "bulk_publish"):
            request = factory.post("/", {"reportes": [self.report.pk]}, format="json")
            force_authenticate(request, user=self.user)
            response = ReporteViewSet.as_view({"post": action})(request)
            self.assertEqual(response.status_code, 200, response.data)
        self.report.refresh_from_db()
        self.assertEqual(self.report.estatus, "aprobado")
        self.assertTrue(self.report.visible_cliente)

    def test_approve_publish_sends_one_message_to_shared_recipient_and_is_idempotent(self):
        self.user.is_superuser = True
        self.user.is_active = True
        self.user.save(update_fields=["is_superuser", "is_active"])
        self.company.email = self.user.email
        self.company.save(update_fields=["email"])
        self.batch.contacto_email = self.user.email
        self.batch.save(update_fields=["contacto_email"])
        factory = APIRequestFactory()
        for iteration in range(2):
            request = factory.post("/", {"reportes": [self.report.pk]}, format="json")
            force_authenticate(request, user=self.user)
            response = ReporteViewSet.as_view({"post": "bulk_approve_publish"})(request)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(len(mail.outbox), 1)
            if iteration == 0:
                self.assertIn("aprobado y visible", mail.outbox[0].body)
        self.report.refresh_from_db()
        self.assertTrue(self.report.visible_cliente)
        self.assertEqual(self.report.estatus, "aprobado")

    def test_bulk_publish_rejects_unapproved_report_without_changes(self):
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        request = APIRequestFactory().post("/", {"reportes": [self.report.pk]}, format="json")
        force_authenticate(request, user=self.user)
        response = ReporteViewSet.as_view({"post": "bulk_publish"})(request)
        self.assertEqual(response.status_code, 400, response.data)
        self.report.refresh_from_db()
        self.assertFalse(self.report.visible_cliente)

    def test_approve_and_publish_ten_samples_groups_notifications(self):
        self.user.is_superuser = True
        self.user.is_active = True
        self.user.save(update_fields=["is_superuser", "is_active"])
        reports = [self.report]
        for number in range(2, 11):
            sample = Muestra.objects.create(
                lote=self.batch, fecha_toma=timezone.now(), usuario_registro=self.user,
            )
            reports.append(Reporte.objects.create(
                consecutivo=f"COMBINED-{number}", muestra=sample, lote=self.batch,
                version=1, fecha_emision=timezone.now(), usuario_emision=self.user,
            ))
        request = APIRequestFactory().post("/", {"reportes": [r.pk for r in reports]}, format="json")
        force_authenticate(request, user=self.user)
        response = ReporteViewSet.as_view({"post": "bulk_approve_publish"})(request)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(mail.outbox), 3)
        self.assertEqual(len({email.to[0] for email in mail.outbox}), 3)
        for email in mail.outbox:
            self.assertEqual(len(email.to), 1)
            for report in reports:
                self.assertIn(report.consecutivo, email.body)
        self.assertEqual(Reporte.objects.filter(pk__in=[r.pk for r in reports], estatus="aprobado", visible_cliente=True).count(), 10)

    def test_bulk_notifications_group_ten_reports_per_recipient(self):
        self.user.is_superuser = True
        self.user.is_active = True
        self.user.save(update_fields=["is_superuser", "is_active"])
        reports = [self.report]
        for number in range(2, 11):
            reports.append(Reporte.objects.create(
                consecutivo=f"BULK-{number}", muestra=self.sample, lote=self.batch,
                version=number, fecha_emision=timezone.now(), usuario_emision=self.user,
            ))
        ids = [report.pk for report in reports]
        factory = APIRequestFactory()
        for action in ("bulk_approve", "bulk_publish"):
            mail.outbox.clear()
            request = factory.post("/", {"reportes": ids}, format="json")
            force_authenticate(request, user=self.user)
            response = ReporteViewSet.as_view({"post": action})(request)
            self.assertEqual(response.status_code, 200, response.data)
            expected_recipients = 1 if action == "bulk_approve" else 2
            self.assertEqual(len(mail.outbox), expected_recipients)
            for email in mail.outbox:
                self.assertEqual(len(email.to), 1)
                for report in reports:
                    self.assertIn(report.consecutivo, email.body)
            self.assertEqual(response.data["notificacion"]["fallidos"], 0)

    def test_bulk_notification_failure_does_not_undo_approval(self):
        self.user.is_superuser = True
        self.user.is_active = True
        self.user.save(update_fields=["is_superuser", "is_active"])
        request = APIRequestFactory().post("/", {"reportes": [self.report.pk]}, format="json")
        force_authenticate(request, user=self.user)
        with patch("apps.reporte.api.views.index.EmailMultiAlternatives.send", side_effect=OSError("SMTP unavailable")):
            response = ReporteViewSet.as_view({"post": "bulk_approve"})(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["notificacion"]["fallidos"], 1)
        self.report.refresh_from_db()
        self.assertEqual(self.report.estatus, "aprobado")

    def test_bulk_publication_does_not_include_other_customer_reports(self):
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        other_company = Empresa.objects.create(nombre="Otro cliente", email="otro@example.com")
        other_batch = LoteMuestras.objects.create(cliente_empresa=other_company, fecha_envio=timezone.localdate(), usuario_registro=self.user)
        other_sample = Muestra.objects.create(lote=other_batch, fecha_toma=timezone.now(), usuario_registro=self.user)
        other_report = Reporte.objects.create(consecutivo="PRIVATE-OTHER", muestra=other_sample, lote=other_batch, version=1, fecha_emision=timezone.now(), usuario_emision=self.user)
        for report in (self.report, other_report):
            report.usuario_aprobacion = self.user
            report.fecha_aprobacion = timezone.now()
            report.estatus = "aprobado"
            report.save(update_fields=["usuario_aprobacion", "fecha_aprobacion", "estatus"])
        request = APIRequestFactory().post("/", {"reportes": [self.report.pk, other_report.pk]}, format="json")
        force_authenticate(request, user=self.user)
        response = ReporteViewSet.as_view({"post": "bulk_publish"})(request)
        self.assertEqual(response.status_code, 200, response.data)
        other_email = next(email for email in mail.outbox if email.to == ["otro@example.com"])
        self.assertIn("PRIVATE-OTHER", other_email.body)
        self.assertNotIn(self.report.consecutivo, other_email.body)
        customer_email = next(email for email in mail.outbox if email.to == ["destino@example.com"])
        self.assertIn(self.report.consecutivo, customer_email.body)
        self.assertNotIn("PRIVATE-OTHER", customer_email.body)

    def test_tenant_sample_scope_excludes_another_company(self):
        other_company = Empresa.objects.create(nombre="Empresa ajena", email="ajena@example.com")
        other_batch = LoteMuestras.objects.create(
            id="L20269998",
            cliente_empresa=other_company,
            fecha_envio=timezone.localdate(),
            usuario_registro=self.user,
        )
        other_sample = Muestra.objects.create(
            id="M20269998",
            lote=other_batch,
            fecha_toma=timezone.now(),
            usuario_registro=self.user,
        )
        factory = APIRequestFactory()
        request = factory.get("/api/lubrication/reports/")
        request.user = self.user
        view = ReporteViewSet()
        view.request = request

        self.assertTrue(view._tenant_samples_queryset().filter(pk=self.sample.pk).exists())
        self.assertFalse(view._tenant_samples_queryset().filter(pk=other_sample.pk).exists())

    def test_company_audience_only_sees_released_reports(self):
        """Publication is a boundary separate from the user's data scope."""
        company_role = SecurityRole.objects.create(
            name="Consulta cliente de prueba",
            code="consulta-cliente-prueba",
            scope=SecurityRole.Scope.COMPANY,
            data_scope=SecurityRole.DataScope.OWN_COMPANY,
        )
        customer_user = User.objects.create_user(
            email="cliente-reportes@example.com",
            password="test-password",
            empresa=self.company,
            role=User.Role.ADMIN,
        )
        UserCompanyProfile.objects.create(
            user=customer_user,
            empresa=self.company,
            role=company_role,
            is_company_admin=True,
            status=UserCompanyProfile.Status.ACTIVE,
        )
        self._approve(self.report)

        factory = APIRequestFactory()
        request = factory.get("/api/lubrication/reports/")
        request.user = customer_user
        view = ReporteViewSet()
        view.request = request

        # An approval alone never publishes a report to the customer.
        self.assertFalse(view._scoped_queryset().filter(pk=self.report.pk).exists())

        self.report.visible_cliente = True
        self.report.save(update_fields=["visible_cliente"])
        self.assertTrue(view._scoped_queryset().filter(pk=self.report.pk).exists())

        self.report.estatus = "anulado"
        self.report.save(update_fields=["estatus"])
        self.assertFalse(view._scoped_queryset().filter(pk=self.report.pk).exists())

    def test_internal_audience_can_see_unpublished_report_in_its_data_scope(self):
        internal_role = SecurityRole.objects.create(
            name="Laboratorio de prueba",
            code="laboratorio-prueba",
            scope=SecurityRole.Scope.INTERNAL,
            data_scope=SecurityRole.DataScope.OWN_COMPANY,
        )
        laboratory_user = User.objects.create_user(
            email="laboratorio-reportes@example.com",
            password="test-password",
            empresa=self.company,
            role=User.Role.LABORATORISTA,
        )
        UserCompanyProfile.objects.create(
            user=laboratory_user,
            empresa=self.company,
            role=internal_role,
            status=UserCompanyProfile.Status.ACTIVE,
        )
        factory = APIRequestFactory()
        request = factory.get("/api/lubrication/reports/")
        request.user = laboratory_user
        view = ReporteViewSet()
        view.request = request

        # The report is hidden and not approved, but it remains work visible
        # to the laboratory; only the customer audience is publication-gated.
        self.assertTrue(view._scoped_queryset().filter(pk=self.report.pk).exists())

    def test_dashboard_uses_lightweight_report_read_model(self):
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.report.snapshot = {"resultados": ["large-payload"] * 100}
        self.report.save(update_fields=["snapshot"])

        factory = APIRequestFactory()
        request = factory.get(
            "/api/lubrication/reports/dashboard/",
            {"lote": self.batch.id},
        )
        force_authenticate(request, user=self.user)
        view = ReporteViewSet.as_view({"get": "dashboard"})

        # Una lectura del listado, una precarga de los puntos activos, una
        # del resumen y tres consultas DISTINCT para Cliente/Equipo/Punto.
        # No se carga el JSON pesado de cada reporte ni se hace una consulta
        # por cada muestra para resolver su punto de medida.
        with self.assertNumQueries(6):
            response = view(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["summary"]["total"], 1)
        self.assertNotIn("snapshot", response.data["results"][0])
        self.assertEqual(response.data["results"][0]["ultima_version"], 1)
        self.assertEqual(set(response.data["filter_options"]), {"companies", "machines", "sampling_points"})

    def test_dashboard_accepts_combined_lot_and_machine_search(self):
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        machine = Maquina.objects.create(
            empresa=self.company,
            codigo_equipo="DEMO-DRAGA-05",
            nombre="DEMO - DRAGA CUCHARA 05",
        )
        self.sample.referencia_equipo = machine
        self.sample.save(update_fields=["referencia_equipo"])

        factory = APIRequestFactory()
        request = factory.get(
            "/api/lubrication/reports/dashboard/",
            {"lote": self.batch.id, "search": "DEMO-DRAGA"},
        )
        force_authenticate(request, user=self.user)
        response = ReporteViewSet.as_view({"get": "dashboard"})(request)

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["summary"]["total"], 1)
        self.assertEqual(response.data["results"][0]["consecutivo"], self.report.consecutivo)

    def _approve(self, report):
        report.usuario_aprobacion = self.user
        report.fecha_aprobacion = timezone.now()
        report.estatus = "aprobado"
        report.save(update_fields=["usuario_aprobacion", "fecha_aprobacion", "estatus"])

    def _batch_request(self, format="zip"):
        factory = APIRequestFactory()
        request = factory.get(
            "/api/lubrication/reports/batch-export/",
            {"lote": self.batch.id, "formato": format},
        )
        force_authenticate(request, user=self.user)
        return ReporteViewSet.as_view({"get": "export_batch"})(request)

    def test_batch_export_requires_approved_report_for_every_sample(self):
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self._approve(self.report)
        Muestra.objects.create(
            id="M20269998",
            lote=self.batch,
            fecha_toma=timezone.now(),
            usuario_registro=self.user,
        )

        response = self._batch_request()

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["muestras_sin_reporte_aprobado"], ["M20269998"])

    @patch.object(ReporteViewSet, "_pdf_bytes_for_report", return_value=b"%PDF-individual")
    def test_batch_zip_uses_latest_approved_version_and_keeps_individual_files(self, _pdf):
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self._approve(self.report)
        Reporte.objects.create(
            consecutivo="R20269998",
            muestra=self.sample,
            lote=self.batch,
            version=2,
            fecha_emision=timezone.now(),
            usuario_emision=self.user,
            estatus="generado",
        )
        second_sample = Muestra.objects.create(
            id="M20269998",
            lote=self.batch,
            fecha_toma=timezone.now(),
            usuario_registro=self.user,
        )
        second_report = Reporte.objects.create(
            consecutivo="R20269997",
            muestra=second_sample,
            lote=self.batch,
            version=1,
            fecha_emision=timezone.now(),
            usuario_emision=self.user,
        )
        self._approve(second_report)

        response = self._batch_request()

        self.assertEqual(response.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            names = archive.namelist()
        self.assertEqual(len(names), 2)
        self.assertTrue(any("M20269999_R20269999_v1.pdf" in name for name in names))
        self.assertFalse(any("R20269998" in name for name in names))

    def test_consolidated_pdf_appends_one_approved_sample_report_after_another(self):
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self._approve(self.report)
        second_sample = Muestra.objects.create(
            id="M20269998",
            lote=self.batch,
            fecha_toma=timezone.now(),
            usuario_registro=self.user,
        )
        second_report = Reporte.objects.create(
            consecutivo="R20269997",
            muestra=second_sample,
            lote=self.batch,
            version=1,
            fecha_emision=timezone.now(),
            usuario_emision=self.user,
        )
        self._approve(second_report)
        single_page = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=300, height=400)
        writer.write(single_page)

        with patch.object(ReporteViewSet, "_pdf_bytes_for_report", return_value=single_page.getvalue()):
            response = self._batch_request(format="pdf")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(PdfReader(io.BytesIO(response.content)).pages), 2)

    @patch.object(ReporteViewSet, "_batch_file", return_value=(b"zip-content", "reportes_L20269999.zip", "application/zip"))
    def test_batch_email_sends_one_attachment_and_marks_every_approved_report(self, _batch_file):
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self._approve(self.report)
        second_sample = Muestra.objects.create(
            id="M20269998",
            lote=self.batch,
            fecha_toma=timezone.now(),
            usuario_registro=self.user,
        )
        second_report = Reporte.objects.create(
            consecutivo="R20269997",
            muestra=second_sample,
            lote=self.batch,
            version=1,
            fecha_emision=timezone.now(),
            usuario_emision=self.user,
        )
        self._approve(second_report)
        factory = APIRequestFactory()
        request = factory.post(
            "/api/lubrication/reports/batch-send/",
            {"lote": self.batch.id, "formato": "zip"},
            format="json",
        )
        force_authenticate(request, user=self.user)

        response = ReporteViewSet.as_view({"post": "send_batch_email"})(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].attachments[0][2], "application/zip")
        self.report.refresh_from_db()
        second_report.refresh_from_db()
        self.assertEqual(self.report.estatus, "enviado")
        self.assertEqual(second_report.estatus, "enviado")
