import base64
import io
import json
import json
import logging
import os
import re
import unicodedata
import uuid
import zipfile
from collections import defaultdict
from datetime import date, datetime, time
from decimal import Decimal
from uuid import UUID
from urllib.parse import urlparse

from django.conf import settings
from django.core.files.storage import default_storage
from django.core.mail import EmailMultiAlternatives
from backend.email_templates import transactional_email_html
from django.db import transaction
from django.db.models import Count, Max, OuterRef, Prefetch, Q, Subquery
from django.http import HttpResponse
from django.template import Context, Template
from django.template.loader import get_template
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from xhtml2pdf import pisa
from pypdf import PdfReader, PdfWriter
from apps.utils.pagination import StandardResultsSetPagination
from permissions import ActionPermissionMixin, DenyReadOnlyWrite, HasSecurityPermission

from apps.muestras.api.models.muestras.index import Muestra
from apps.muestras.api.models.loteMuestras.index import LoteMuestras
from apps.activesTree.api.models.index import AsignacionPuntoMuestreo
from apps.reporte.api.models.index import Reporte, ReporteEnvio
from apps.reporte.api.serializers.index import (
    CreateReporteSerializer,
    ReporteSerializer,
    ReporteSummarySerializer,
)
from apps.resultado.api.views.index import (
    _active_result_for,
    _flatten_payload_values,
    _safe_json_loads,
    _sample_tests_for_lote,
)
from apps.resultado.api.models.index import VersionInterpretacion
from apps.users.api.models.index import User
from apps.users.api.data_scope import scope_queryset, scope_released_reports_queryset
from apps.users.api.services import audit_user_action, user_has_permission
from apps.muestras.services.operational_audit import record_operational_event
from apps.reporte.report_list_cache import get_report_list, set_report_list
from PIL import Image, ImageDraw, ImageFont, UnidentifiedImageError

logger = logging.getLogger(__name__)


def _user_name(user):
    if not user:
        return None
    full_name = f"{getattr(user, 'first_name', '')} {getattr(user, 'last_name', '')}".strip()
    return full_name or getattr(user, "email", None) or str(user)


def _interpretation_from_sample(muestra):
    extra = muestra.campos_adicionales or {}
    if not isinstance(extra, dict):
        return {}
    return extra.get("interpretacion", {}) or {}


def _historical_comment_key(value):
    """Normalize an OA analysis label so it can match its ``COM_<field>``.

    Historical workbooks use accents, degree symbols and occasional spacing
    variants (for example, ``Viscosidad Cinemática 100° C``).  The raw
    laboratory comment remains the source of truth, so matching is tolerant
    without altering the comment value itself.
    """
    text = re.sub(r"\b(?:a|de|del)\b", " ", str(value or ""), flags=re.IGNORECASE)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(char for char in text if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]", "", text.casefold())


def _historical_comment_lookup(muestra):
    extra = getattr(muestra, "campos_adicionales", None) or {}
    raw_comments = extra.get("comentarios_origen", {}) if isinstance(extra, dict) else {}
    if not isinstance(raw_comments, dict):
        return {}
    return {
        _historical_comment_key(column.removeprefix("COM_")): str(value).strip()
        for column, value in raw_comments.items()
        if str(column).startswith("COM_")
        and not re.fullmatch(r"COM_\d+", str(column))
        and str(value or "").strip()
    }


def _historical_comment_for(lookup, *labels):
    for label in labels:
        comment = lookup.get(_historical_comment_key(label))
        if comment:
            return comment
    return ""


def _configured_predefined_comments(interpretation):
    """Return the saved editorial comments of an interpretation.

    ``comentarios_predefinidos_configurados`` identifies interpretations saved
    through the current Technical Comments screen.  It must not make an older,
    otherwise valid interpretation disappear from a report: the report is a
    snapshot and legacy records remain printable and sendable.  The flag only
    tells the editor where the selection originated.
    """
    comments = (
        interpretation.get("selected_predefined_comments")
        or interpretation.get("comentarios_predefinidos")
        or interpretation.get("predefined_comments")
        or []
    )
    return [comment for comment in comments if isinstance(comment, str) and comment.strip()]


def _has_interpretation(muestra):
    data = _interpretation_from_sample(muestra)
    if data.get("estado") == "requiere_revision":
        return False
    return bool(
        data.get("guardada")
        or data.get("conclusion")
        or data.get("comentario_proveedor")
        or _configured_predefined_comments(data)
        or data.get("comentarios_manuales")
    )


def _interpretation_version_for_report(muestra, user):
    """Return the immutable interpretation version used by a report.

    Old samples may have interpretation JSON saved before versioning existed.
    Their first report receives an explicitly marked legacy version instead of
    silently losing the source used to generate it.
    """
    version = (
        VersionInterpretacion.objects.filter(muestra=muestra)
        .order_by("-version")
        .first()
    )
    if version:
        return version

    interpretation = _interpretation_from_sample(muestra)
    if not interpretation:
        return None
    return VersionInterpretacion.objects.create(
        muestra=muestra,
        version=1,
        contenido=interpretation,
        motivo="Versionado inicial de una interpretación existente.",
        origen="legado",
        creado_por=user,
    )


def _mark_lote_reported_if_ready(lote):
    """Close a batch only when every active sample has been delivered.

    A generated or merely approved report is still an internal artifact.  The
    batch is finished when every active sample has a non-annulled report that
    was actually published to the client or sent by email.
    """
    if not lote:
        return
    active_samples = lote.muestras.filter(estado_operativo="activa")
    total = active_samples.count()
    delivered = Q(reportes__visible_cliente=True) | Q(reportes__fecha_envio__isnull=False)
    reported = active_samples.filter(
        delivered,
        reportes__fecha_aprobacion__isnull=False,
        reportes__usuario_aprobacion__isnull=False,
    ).exclude(reportes__estatus="anulado").distinct().count()
    if total and reported == total:
        if lote.estado != "reportado":
            lote.estado = "reportado"
            update_fields = ["estado"]
            if hasattr(lote, "fecha_actualizacion"):
                update_fields.append("fecha_actualizacion")
            lote.save(update_fields=update_fields)
    elif lote.estado == "reportado":
        # A report can later be withdrawn or annulled after an invalidation.
        # Never leave the lot terminal in that case.
        lote.recalcular_estado(save=True)


def _json_safe(value):
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, UUID):
        return str(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _format_report_date(value):
    if not value:
        return ""
    try:
        if isinstance(value, str):
            # ISO string
            return value[:10]
        return value.strftime("%d/%m/%Y")
    except Exception:
        return str(value)


def _trend_chart_data_uri(title, series):
    """Build a self-contained PNG chart that xhtml2pdf can render reliably.

    The report renderer deliberately does not call the web application while
    producing a PDF.  Embedding a small PNG also keeps an immutable visual
    snapshot with the report instead of relying on a future chart endpoint.
    """
    width, height = 760, 270
    left, top, right, bottom = 58, 35, 18, 44
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default()
    colors = ["#d71920", "#1368aa", "#20a35a", "#9b51e0", "#e67e22", "#008b8b"]

    values = [point["value"] for item in series for point in item["points"]]
    if not values:
        return ""
    minimum, maximum = min(values), max(values)
    if minimum == maximum:
        padding = max(1, abs(minimum) * 0.1)
        minimum -= padding
        maximum += padding
    else:
        padding = (maximum - minimum) * 0.08
        minimum -= padding
        maximum += padding

    chart_width = width - left - right
    chart_height = height - top - bottom
    draw.text((left, 10), title, fill="#111111", font=font)
    draw.line((left, top, left, top + chart_height), fill="#666666", width=1)
    draw.line((left, top + chart_height, left + chart_width, top + chart_height), fill="#666666", width=1)
    for step in range(5):
        y = top + (chart_height * step / 4)
        value = maximum - ((maximum - minimum) * step / 4)
        draw.line((left, y, left + chart_width, y), fill="#e5e7eb", width=1)
        draw.text((3, y - 5), f"{value:.2f}", fill="#555555", font=font)

    total_points = max(len(item["points"]) for item in series)
    for series_index, item in enumerate(series):
        points = item["points"]
        color = colors[series_index % len(colors)]
        coordinates = []
        for index, point in enumerate(points):
            x = left + (chart_width * index / max(total_points - 1, 1))
            y = top + chart_height - ((point["value"] - minimum) / (maximum - minimum) * chart_height)
            coordinates.append((x, y))
        if len(coordinates) > 1:
            draw.line(coordinates, fill=color, width=2)
        for x, y in coordinates:
            draw.ellipse((x - 3, y - 3, x + 3, y + 3), fill=color)

        legend_y = top + 4 + (series_index * 13)
        draw.rectangle((left + chart_width - 178, legend_y, left + chart_width - 171, legend_y + 7), fill=color)
        draw.text((left + chart_width - 166, legend_y - 2), item["label"][:28], fill="#222222", font=font)

    labels = series[0]["points"]
    if labels:
        draw.text((left, height - 25), labels[0]["label"][:14], fill="#555555", font=font)
        draw.text((left + chart_width - 88, height - 25), labels[-1]["label"][:14], fill="#555555", font=font)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return f"data:image/png;base64,{base64.b64encode(buffer.getvalue()).decode('ascii')}"


def _report_trend_charts(muestra, selected_tests):
    """Return compact numeric trends for the report's selected tests only."""
    if not selected_tests or not muestra.lote_id:
        return []

    from apps.activesTree.api.models.index import AsignacionPuntoMuestreo
    from apps.muestras.api.models.pruebasMuestra.index import PruebaMuestra

    related_samples = Muestra.objects.filter(lote__cliente_empresa=muestra.lote.cliente_empresa)
    point_assignment = (
        AsignacionPuntoMuestreo.objects.filter(muestra=muestra, activa=True)
        .select_related("punto_muestreo")
        .first()
    )
    scope_label = "punto de medición"
    if point_assignment:
        related_samples = related_samples.filter(
            asignaciones_punto_muestreo__punto_muestreo_id=point_assignment.punto_muestreo_id,
            asignaciones_punto_muestreo__activa=True,
        )
    elif muestra.referencia_equipo_id:
        scope_label = "máquina"
        related_samples = related_samples.filter(referencia_equipo_id=muestra.referencia_equipo_id)
    else:
        scope_label = "equipo"
        related_samples = related_samples.filter(equipo_placa=muestra.equipo_placa)

    sample_ids = list(related_samples.order_by("-fecha_toma", "-id").values_list("id", flat=True)[:100])
    rows = (
        PruebaMuestra.objects.filter(
            muestra_id__in=sample_ids,
            estado_asignacion="confirmada",
            prueba__acronimo__in=selected_tests,
            resultados__isnull=False,
        )
        .select_related("muestra", "prueba")
        .prefetch_related("resultados")
        .distinct()
        .order_by("muestra__fecha_toma", "muestra_id", "prueba__acronimo")
    )
    grouped = defaultdict(lambda: defaultdict(list))
    titles = {}
    for row in rows:
        result = _active_result_for(row)
        payload = _safe_json_loads(result.resultado) if result else {}
        for item in _flatten_payload_values(payload):
            raw_value = item.get("value")
            try:
                value = float(str(raw_value).replace(",", "."))
            except (TypeError, ValueError):
                continue
            field_label = item.get("componente_nombre") or item.get("label") or item.get("key") or "Valor"
            unit = item.get("unidad") or ""
            key = f"{field_label} ({unit})" if unit else field_label
            grouped[row.prueba.acronimo][key].append({
                "value": value,
                "label": row.muestra.fecha_toma.strftime("%d/%m/%Y") if row.muestra.fecha_toma else row.muestra_id,
            })
            titles[row.prueba.acronimo] = row.prueba.nombre_variable or row.prueba.acronimo

    charts = []
    for acronym in selected_tests:
        fields = grouped.get(acronym, {})
        series = [{"label": label, "points": points} for label, points in fields.items() if points]
        if not series:
            continue
        title = f"{acronym} · {titles.get(acronym, acronym)}"
        image = _trend_chart_data_uri(title, series)
        if image:
            charts.append({"title": title, "scope": scope_label, "image": image})
    return charts


def _split_result_for_report(result_text):
    text = str(result_text or "").strip()
    if "·" in text:
        return [part.strip() for part in text.split("·") if part.strip()]
    return [text] if text else ["-"]


def _clean_limit_label(label):
    if isinstance(label, dict):
        return "Límite configurado"
    text = str(label or "").strip()
    if not text:
        return "-"
    if "{" in text and "}" in text:
        return "Límite configurado"
    normalized = text.upper()
    if normalized in ["-", "NO_EVALUABLE", "SIN_LIMITE", "SIN LIMITE", "SIN INFORMACION TECNICA", "SIN_INFORMACION_TECNICA"]:
        return "-"
    replacements = {
        "secuencia_1_ei": "EI",
        "secuencia_1_fi": "FI",
        "secuencia_2_eii": "EII",
        "secuencia_2_fii": "FII",
        "secuencia_3_eiii": "EIII",
        "secuencia_3_fiii": "FIII",
        "ptochispa_ptochispa_valor_minimo": "Punto de chispa",
        "viscosidad_viscosidad_min": "Viscosidad mín.",
        "viscosidad_viscosidad_max": "Viscosidad máx.",
        "viscosidad_viscosidad": "Viscosidad",
    }
    for old, new in replacements.items():
        text = text.replace(old, new)
    return text


def _report_comment_class(comment):
    if comment == "CRÍTICO":
        return "critical"
    if comment == "ALERTA":
        return "warning"
    if comment in ["NO EVALUABLE", "SIN EVALUAR", "INFORMATIVO"]:
        return "neutral"
    if comment in ["NO DESEADO", "NO_DESEADO", "ALERTA"]:
        return "warning"
    if comment in ["NORMAL", "ACEPTABLE"]:
        return "normal"
    return "pending"


def _report_status(value, passed=None):
    status = str(value or "").strip().upper().replace(" ", "_")
    if status in ["CRITICO", "CRÍTICO"]:
        return "CRÍTICO"
    if status in ["NO_DESEADO", "FUERA_DE_LIMITE", "ALERTA"]:
        return "ALERTA"
    if status in ["NORMAL", "OK", "ACEPTABLE"]:
        return "ACEPTABLE"
    if status == "INFORMATIVO":
        return "INFORMATIVO"
    if status in [
        "SIN_LIMITE",
        "SIN_LÍMITE",
        "SIN_INFO_TECNICA",
        "SIN_INFORMACION_TECNICA",
        "NO_EVALUABLE",
        "SIN_RESULTADO",
    ]:
        return "SIN EVALUAR"
    if passed is True:
        return "ACEPTABLE"
    if passed is False:
        return "ALERTA"
    return "PENDIENTE"


def _report_operator(operator):
    return {
        "max": "<=",
        "warn_max": "<=",
        "min": ">=",
        "warn_min": ">=",
        "eq": "=",
        "neq": "!=",
        "scale_max": "<=",
        "scale_min": ">=",
    }.get(operator or "", operator or "")


def _report_range(minimum, maximum, unit=""):
    suffix = f" {unit}" if unit else ""
    if minimum not in [None, ""] and maximum not in [None, ""]:
        return f"Entre {minimum}{suffix} y {maximum}{suffix}"
    if minimum not in [None, ""]:
        return f"Desde {minimum}{suffix}"
    if maximum not in [None, ""]:
        return f"Hasta {maximum}{suffix}"
    return ""


def _ordered_gap(start, end):
    if start in [None, ""] or end in [None, ""]:
        return False
    try:
        return Decimal(str(start)) < Decimal(str(end))
    except Exception:
        return str(start) != str(end)


def _report_limit_bands(detail):
    value = detail.get("limit_value")
    unit = detail.get("unit") or ""
    # Snapshots created before the current evaluator sometimes persisted the
    # structured criterion as JSON text.  Rendering that text verbatim made a
    # report expose implementation keys (max_aceptable, usar_amarillo, ...)
    # instead of a readable technical range.
    if isinstance(value, str):
        candidate = value.strip()
        if candidate.startswith("{") and candidate.endswith("}"):
            try:
                parsed_value = json.loads(candidate)
            except (TypeError, ValueError, json.JSONDecodeError):
                parsed_value = None
            if isinstance(parsed_value, dict):
                value = parsed_value
    if isinstance(value, dict):
        acceptable = _report_range(value.get("min_aceptable"), value.get("max_aceptable"), unit)
        if not acceptable and value.get("valor_esperado") not in [None, ""]:
            acceptable = f"Debe ser {value['valor_esperado']}{f' {unit}' if unit else ''}"

        warning = []
        suffix = f" {unit}" if unit else ""
        if value.get("usar_amarillo") and _ordered_gap(value.get("min_critico"), value.get("min_aceptable")):
            warning.append(
                f"Desde {value['min_critico']}{suffix} hasta antes de {value['min_aceptable']}{suffix}"
            )
        if value.get("usar_amarillo") and _ordered_gap(value.get("max_aceptable"), value.get("max_critico")):
            warning.append(
                f"Más de {value['max_aceptable']}{suffix} y hasta {value['max_critico']}{suffix}"
            )

        critical = []
        if value.get("min_critico") not in [None, ""]:
            critical.append(f"Menor que {value['min_critico']}{suffix}")
        if value.get("max_critico") not in [None, ""]:
            critical.append(f"Mayor que {value['max_critico']}{suffix}")
        return {
            "acceptable": acceptable or "Criterio técnico configurado",
            "warning": "; o ".join(warning),
            "critical": "; o ".join(critical),
        }

    display_value = detail.get("limit_value_label")
    if display_value in [None, ""]:
        display_value = value
    if display_value in [None, ""]:
        return {"acceptable": "Sin límite técnico", "warning": "", "critical": ""}
    suffix = f" {unit}" if unit else ""
    operator = detail.get("operator")
    operator_label = {
        "max": "Hasta",
        "warn_max": "Hasta",
        "scale_max": "Hasta",
        "min": "Desde",
        "warn_min": "Desde",
        "scale_min": "Desde",
        "eq": "Debe ser",
        "neq": "Distinto de",
    }.get(operator, _report_operator(operator))
    return {
        "acceptable": f"{operator_label} {display_value}{suffix}".strip(),
        "warning": "",
        "critical": "",
    }


def _report_recipient_emails(reporte):
    lote = reporte.lote or getattr(reporte.muestra, "lote", None)
    empresa = getattr(lote, "cliente_empresa", None) if lote else None
    emails = []

    # Principal: correo de contacto del lote/muestra cargada por el cliente.
    for value in [
        getattr(lote, "contacto_email", None),
        getattr(empresa, "email", None),
        getattr(empresa, "correo", None),
        getattr(empresa, "contacto_email", None),
    ]:
        if value:
            for item in str(value).replace(";", ",").split(","):
                item = item.strip()
                if item and item not in emails:
                    emails.append(item)
    return emails


def _notify_report_transitions(reports, *, publish):
    """Send one message per recipient, containing only their reports."""
    grouped = {}
    without_recipient = 0
    for report in reports:
        if publish:
            recipients = _report_recipient_emails(report)
        else:
            owner = report.usuario_emision
            internal = owner.is_superuser or owner.is_staff or owner.role in (User.Role.GLOBAL, User.Role.LABORATORISTA, User.Role.OPERARIO)
            recipients = [owner.email] if internal and owner.is_active and owner.email else []
        if not recipients:
            without_recipient += 1
        for email in recipients:
            key = email.strip().casefold()
            grouped.setdefault(key, []).append(report)

    failed = 0
    for recipient, items in grouped.items():
        subject = "Reportes disponibles en la plataforma" if publish else "Reportes aprobados"
        intro = "Los siguientes reportes están disponibles para consulta:" if publish else "Se aprobaron los siguientes reportes:"
        lines = [f"- {item.consecutivo} v{item.version} · muestra {item.muestra_id}" for item in items]
        url = f"{settings.FRONTEND_URL.rstrip('/')}/reportes"
        message = "\n".join([intro, *lines, "", f"Consultar reportes: {url}"])
        try:
            email = EmailMultiAlternatives(subject, message, settings.DEFAULT_FROM_EMAIL, [recipient])
            email.attach_alternative(transactional_email_html(subject, message, url, "Ver reportes"), "text/html")
            if email.send(fail_silently=False) != 1:
                raise RuntimeError("El servidor no aceptó la notificación.")
        except Exception:
            failed += 1
            logger.exception("No se pudo enviar la notificación de transición de reportes")
    return {"correos": len(grouped) - failed, "fallidos": failed, "sin_destinatario": without_recipient}


def _notify_approved_and_published(approved, published):
    """One message per address, even when it receives both kinds of event."""
    grouped = {}
    missing = 0
    for reports, kind in ((approved, "aprobado"), (published, "visible")):
        for report in reports:
            if kind == "visible":
                recipients = _report_recipient_emails(report)
            else:
                owner = report.usuario_emision
                internal = owner.is_superuser or owner.is_staff or owner.role in (User.Role.GLOBAL, User.Role.LABORATORISTA, User.Role.OPERARIO)
                recipients = [owner.email] if internal and owner.is_active and owner.email else []
            if not recipients:
                missing += 1
            for address in recipients:
                per_report = grouped.setdefault(address.strip().casefold(), {})
                item = per_report.setdefault(report.pk, {"report": report, "events": set()})
                item["events"].add(kind)
    failed = 0
    for address, items in grouped.items():
        lines = []
        for item in items.values():
            report = item["report"]
            state = "aprobado y visible" if len(item["events"]) == 2 else next(iter(item["events"]))
            lines.append(f"- {report.consecutivo} v{report.version} · muestra {report.muestra_id}: {state}")
        url = f"{settings.FRONTEND_URL.rstrip('/')}/reportes"
        subject = "Actualización de reportes"
        message = "\n".join(["Se actualizaron los siguientes reportes:", *lines, "", f"Consultar reportes: {url}"])
        try:
            email = EmailMultiAlternatives(subject, message, settings.DEFAULT_FROM_EMAIL, [address])
            email.attach_alternative(transactional_email_html(subject, message, url, "Ver reportes"), "text/html")
            if email.send(fail_silently=False) != 1:
                raise RuntimeError("El servidor no aceptó la notificación.")
        except Exception:
            failed += 1
            logger.exception("No se pudo enviar la notificación de reportes aprobados y publicados")
    return {"correos": len(grouped) - failed, "fallidos": failed, "sin_destinatario": missing}


MAX_SIGNATURE_BYTES = 2 * 1024 * 1024
ALLOWED_SIGNATURE_FORMATS = {"PNG": ".png", "JPEG": ".jpg"}


def _normalise_signature_path(value):
    """Return a storage-relative signature path, rejecting traversal and foreign URLs."""
    if not value or not isinstance(value, str):
        return ""
    parsed = urlparse(value)
    if parsed.scheme or parsed.netloc:
        return ""
    path = parsed.path.removeprefix(getattr(settings, "MEDIA_URL", "/media/")).lstrip("/")
    normalised = os.path.normpath(path).replace("\\", "/")
    if normalised.startswith("../") or normalised == "..":
        return ""
    if not normalised.startswith(("firmas/", "firmas_usuarios/")):
        return ""
    return normalised


def _validate_signature_image(content):
    if not content or len(content) > MAX_SIGNATURE_BYTES:
        raise ValidationError({"firma": "La firma debe ser una imagen de máximo 2 MB."})
    try:
        image = Image.open(io.BytesIO(content))
        image.verify()
        extension = ALLOWED_SIGNATURE_FORMATS.get(image.format)
    except (UnidentifiedImageError, OSError, ValueError):
        extension = None
    if not extension:
        raise ValidationError({"firma": "Solo se permiten imágenes PNG o JPEG válidas."})
    return extension


def _save_signature_base64(data_url, user):
    if not data_url:
        return ""
    if not isinstance(data_url, str) or "base64," not in data_url:
        return ""
    try:
        header, encoded = data_url.split("base64,", 1)
        if not header.lower().startswith("data:image/"):
            return ""
        content = base64.b64decode(encoded, validate=True)
        extension = _validate_signature_image(content)
        filename = f"firma_dibujada_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}{extension}"
        saved_path = default_storage.save(os.path.join("firmas", str(user.pk), filename), io.BytesIO(content))
        return getattr(settings, "MEDIA_URL", "/media/") + saved_path
    except (ValueError, ValidationError):
        return ""
    except Exception:
        logger.exception("No se pudo guardar firma dibujada")
        return ""


def _default_signature_path(user):
    signature = getattr(user, "firma_predeterminada", None)
    return _normalise_signature_path(getattr(signature, "name", "")) if signature else ""


class ReporteViewSet(ActionPermissionMixin, viewsets.ModelViewSet):
    pagination_class = StandardResultsSetPagination
    permission_classes = [IsAuthenticated, DenyReadOnlyWrite, HasSecurityPermission]
    permission_action_map = {
        "list": "reportes.ver",
        "retrieve": "reportes.ver",
        "dashboard": "reportes.ver",
        "create": "reportes.generar",
        "generate_from_interpretation": "reportes.generar",
        "generate_batch_from_interpretation": "reportes.generar",
        "preview_from_interpretation": "reportes.previsualizar",
        "imprimir_reporte": "reportes.descargar_pdf",
        "export_batch": "reportes.descargar_pdf",
        "destroy": "reportes.generar",
        "publish_client": "reportes.publicar_cliente",
        "unpublish_client": "reportes.despublicar_cliente",
        "send_email_report": "reportes.enviar_email",
        "send_batch_email": "reportes.enviar_email",
        "versions": "reportes.ver_versiones",
        "upload_signature": "reportes.subir_firma",
        "aprobar": "reportes.aprobar",
        "bulk_approve": "reportes.aprobar",
        "bulk_publish": "reportes.publicar_cliente",
        "bulk_approve_publish": "reportes.aprobar",
        "enviar_aprobacion": "reportes.enviar_email",
        "annul": "reportes.anular",
    }
    queryset = Reporte.objects.select_related(
        "muestra",
        "muestra__lote",
        "lote",
        "lote__cliente_empresa",
        "usuario_emision",
        "usuario_aprobacion",
        "usuario_envio",
    ).prefetch_related(
        Prefetch(
            "envios",
            queryset=ReporteEnvio.objects.select_related("enviado_por", "destinatario_usuario"),
        ),
        # A report belongs to one sample.  Keep its active measurement point
        # available in the lightweight library response without an N+1 query.
        Prefetch(
            "muestra__asignaciones_punto_muestreo",
            queryset=AsignacionPuntoMuestreo.objects.filter(activa=True).select_related("punto_muestreo"),
            to_attr="active_point_assignments",
        ),
    )

    def list(self, request, *args, **kwargs):
        cached_payload, version = get_report_list(request)
        if cached_payload is not None:
            return Response(cached_payload)
        response = super().list(request, *args, **kwargs)
        if response.status_code == 200:
            set_report_list(request, response.data, version)
        return response

    def _scoped_queryset(self):
        """Reports visible to the caller before applying library filters.

        The report library must not depend on ``maquinas.ver`` or
        ``activos.ver`` merely to populate its filters.  A laboratorist who
        can consult reports can therefore filter the reports already in their
        permitted data scope without gaining permission to administer assets.
        """
        latest_version = (
            Reporte.objects.filter(muestra_id=OuterRef("muestra_id"))
            .order_by("-version")
            .values("version")[:1]
        )
        queryset = self.queryset.annotate(
            ultima_version_value=Subquery(latest_version)
        )
        return scope_released_reports_queryset(
            queryset,
            self.request.user,
            "lote__cliente_empresa_id",
        )

    def _dashboard_filter_options(self):
        """Return report-derived filter values under exactly the same scope."""
        queryset = self._scoped_queryset()

        companies = list(
            queryset.exclude(lote__cliente_empresa_id__isnull=True)
            .order_by("lote__cliente_empresa_id", "lote__cliente_empresa__nombre")
            .values("lote__cliente_empresa_id", "lote__cliente_empresa__nombre")
            .distinct()
        )
        machines = list(
            queryset.exclude(muestra__referencia_equipo_id__isnull=True)
            .order_by(
                "muestra__referencia_equipo_id",
                "muestra__referencia_equipo__nombre",
                "muestra__referencia_equipo__codigo_equipo",
            )
            .values(
                "muestra__referencia_equipo_id",
                "muestra__referencia_equipo__nombre",
                "muestra__referencia_equipo__codigo_equipo",
            )
            .distinct()
        )
        sampling_points = list(
            queryset.filter(muestra__asignaciones_punto_muestreo__activa=True)
            .exclude(muestra__asignaciones_punto_muestreo__punto_muestreo_id__isnull=True)
            .order_by(
                "muestra__asignaciones_punto_muestreo__punto_muestreo_id",
                "muestra__asignaciones_punto_muestreo__punto_muestreo__nombre",
            )
            .values(
                "muestra__asignaciones_punto_muestreo__punto_muestreo_id",
                "muestra__asignaciones_punto_muestreo__punto_muestreo__nombre",
                "muestra__asignaciones_punto_muestreo__punto_muestreo__codigo",
                "muestra__asignaciones_punto_muestreo__punto_muestreo__maquina_id",
            )
            .distinct()
        )

        return {
            "companies": [
                {"id": row["lote__cliente_empresa_id"], "nombre": row["lote__cliente_empresa__nombre"]}
                for row in companies
            ],
            "machines": [
                {
                    "id": row["muestra__referencia_equipo_id"],
                    "nombre": row["muestra__referencia_equipo__nombre"],
                    "codigo_equipo": row["muestra__referencia_equipo__codigo_equipo"],
                }
                for row in machines
            ],
            "sampling_points": [
                {
                    "id": row["muestra__asignaciones_punto_muestreo__punto_muestreo_id"],
                    "nombre": row["muestra__asignaciones_punto_muestreo__punto_muestreo__nombre"],
                    "codigo": row["muestra__asignaciones_punto_muestreo__punto_muestreo__codigo"],
                    "maquina_id": row["muestra__asignaciones_punto_muestreo__punto_muestreo__maquina_id"],
                }
                for row in sampling_points
            ],
        }

    def get_queryset(self):
        queryset = self._scoped_queryset()

        muestra_id = self.request.query_params.get("muestra")
        lote_id = self.request.query_params.get("lote")
        empresa_id = self.request.query_params.get("empresa")
        client_id = self.request.query_params.get("client_id")
        machine_id = self.request.query_params.get("machine_id")
        sampling_point_id = self.request.query_params.get("sampling_point_id")
        estado = self.request.query_params.get("estado")
        visible_cliente = self.request.query_params.get("visible_cliente")
        fecha_generacion_desde = self.request.query_params.get("fecha_generacion_desde")
        fecha_generacion_hasta = self.request.query_params.get("fecha_generacion_hasta")
        fecha_envio_desde = self.request.query_params.get("fecha_envio_desde")
        fecha_envio_hasta = self.request.query_params.get("fecha_envio_hasta")
        search = self.request.query_params.get("search")

        if muestra_id:
            queryset = queryset.filter(muestra_id=muestra_id)
        if lote_id:
            queryset = queryset.filter(lote_id=lote_id)
        if empresa_id or client_id:
            queryset = queryset.filter(lote__cliente_empresa_id=empresa_id or client_id)
        if machine_id:
            queryset = queryset.filter(muestra__referencia_equipo_id=machine_id)
        if sampling_point_id:
            queryset = queryset.filter(
                muestra__asignaciones_punto_muestreo__punto_muestreo_id=sampling_point_id,
                muestra__asignaciones_punto_muestreo__activa=True,
            )
        if estado:
            queryset = queryset.filter(estatus=estado)
        if visible_cliente in ["true", "false"]:
            queryset = queryset.filter(visible_cliente=visible_cliente == "true")
        if fecha_generacion_desde:
            queryset = queryset.filter(fecha_generacion__date__gte=fecha_generacion_desde)
        if fecha_generacion_hasta:
            queryset = queryset.filter(fecha_generacion__date__lte=fecha_generacion_hasta)
        if fecha_envio_desde:
            queryset = queryset.filter(fecha_envio__date__gte=fecha_envio_desde)
        if fecha_envio_hasta:
            queryset = queryset.filter(fecha_envio__date__lte=fecha_envio_hasta)
        if search:
            queryset = queryset.filter(
                Q(consecutivo__icontains=search)
                | Q(muestra__id__icontains=search)
                | Q(lote__id__icontains=search)
                | Q(lote__cliente_empresa__nombre__icontains=search)
                | Q(lote__cliente_ocasional_nombre__icontains=search)
                | Q(muestra__referencia_equipo__nombre__icontains=search)
                | Q(muestra__referencia_equipo__codigo_equipo__icontains=search)
                | Q(muestra__asignaciones_punto_muestreo__punto_muestreo__nombre__icontains=search)
                | Q(muestra__asignaciones_punto_muestreo__punto_muestreo__codigo__icontains=search)
            )

        return queryset.distinct()

    def _tenant_samples_queryset(self):
        """Return samples visible to the caller, including tenant isolation."""
        queryset = Muestra.objects.select_related(
            "lote", "lote__cliente_empresa", "lote__tipo_gestion", "referencia_equipo"
        )
        return scope_queryset(queryset, self.request.user, "lote__cliente_empresa_id")

    def _tenant_batches_queryset(self):
        queryset = LoteMuestras.objects.select_related("cliente_empresa")
        return scope_queryset(queryset, self.request.user, "cliente_empresa_id")

    def get_serializer_class(self):
        if self.action in ["create", "update", "partial_update"]:
            return CreateReporteSerializer
        return ReporteSerializer

    def perform_create(self, serializer):
        muestra = serializer.validated_data.get("muestra")
        lote = serializer.validated_data.get("lote")
        if muestra and not self._tenant_samples_queryset().filter(pk=muestra.pk).exists():
            self.permission_denied(self.request, message="No tiene acceso a la muestra indicada.")
        if lote and not self._tenant_batches_queryset().filter(pk=lote.pk).exists():
            self.permission_denied(self.request, message="No tiene acceso al lote indicado.")
        if muestra and lote and muestra.lote_id != lote.pk:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({"lote": "El lote no corresponde a la muestra indicada."})
        now = timezone.now()
        reporte = serializer.save(usuario_emision=self.request.user, fecha_emision=now, fecha_generacion=now)
        record_operational_event(
            actor=self.request.user,
            action="reporte.creado_manual",
            entity_type="reporte",
            entity_id=reporte.id,
            entity_label=f"{reporte.consecutivo} v{reporte.version}",
            lote=reporte.lote,
            muestra=reporte.muestra,
            reporte=reporte,
            detail="Reporte creado mediante el endpoint directo.",
            after={
                "consecutivo": reporte.consecutivo,
                "version": reporte.version,
                "estatus": reporte.estatus,
                "with_limites": reporte.with_limites,
            },
        )

    def update(self, request, *args, **kwargs):
        return Response(
            {"detail": "Los reportes generados no se editan directamente. Modifique la interpretacion y genere una nueva version."},
            status=status.HTTP_405_METHOD_NOT_ALLOWED,
        )

    def partial_update(self, request, *args, **kwargs):
        return self.update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        return Response(
            {"detail": "Use la acción Anular reporte e indique el motivo. Los reportes no se eliminan."},
            status=status.HTTP_405_METHOD_NOT_ALLOWED,
        )

    @action(detail=True, methods=["post"], url_path="annul")
    def annul(self, request, pk=None):
        reporte = self.get_object()
        if reporte.estatus == "anulado":
            return Response({"detail": "El reporte ya está anulado."}, status=status.HTTP_409_CONFLICT)
        if reporte.estatus == "enviado" or reporte.fecha_envio or reporte.visible_cliente:
            return Response(
                {"detail": "Un reporte enviado o publicado no se anula directamente. Genere una versión sustitutiva y publíquela."},
                status=status.HTTP_409_CONFLICT,
            )
        reason = str(request.data.get("reason") or "").strip()
        if not reason:
            return Response({"reason": ["Indique el motivo de anulación."]}, status=status.HTTP_400_BAD_REQUEST)
        previous_status = reporte.estatus
        reporte.estatus = "anulado"
        reporte.notas_internas = "\n".join(filter(None, [reporte.notas_internas, f"[Anulación] {reason}"]))
        reporte.save(update_fields=["estatus", "notas_internas"])
        audit_user_action(request, "report.annulled", metadata={"report_id": reporte.pk})
        record_operational_event(
            actor=request.user,
            action="reporte.anulado",
            entity_type="reporte",
            entity_id=reporte.id,
            entity_label=f"{reporte.consecutivo} v{reporte.version}",
            lote=reporte.lote,
            muestra=reporte.muestra,
            reporte=reporte,
            detail="Reporte anulado.",
            reason=reason,
            before={"estatus": previous_status},
            after={"estatus": "anulado"},
        )
        return Response({"detail": "Reporte anulado."})

    def _build_snapshot(self, muestra, request_user, tests=None):
        lote = muestra.lote
        interpretation = _interpretation_from_sample(muestra)
        if tests is None:
            tests = [item for item in _sample_tests_for_lote(lote) if item["muestra"] == muestra.id] if lote else []
        historical_comments = _historical_comment_lookup(muestra)
        tests = [
            {
                **item,
                "comentario_historico": _historical_comment_for(
                    historical_comments,
                    (item.get("prueba") or {}).get("nombre_variable"),
                    (item.get("prueba") or {}).get("acronimo"),
                ),
            }
            for item in tests
        ]
        equipo = getattr(muestra, "referencia_equipo", None)
        empresa = getattr(lote, "cliente_empresa", None) if lote else None
        point_assignment = (
            AsignacionPuntoMuestreo.objects.filter(muestra=muestra, activa=True)
            .select_related("punto_muestreo")
            .first()
        )
        punto_muestreo = getattr(point_assignment, "punto_muestreo", None)
        # Historical OA exports call the measurement-point code "PLACA".
        # A registered point clears the sample's manual plate by design, so
        # take the displayed plate from that assigned point first.
        point_code = getattr(punto_muestreo, "codigo", None) or (muestra.campos_adicionales or {}).get("codigo_punto_origen")

        comments = {
            "predefinidos": _configured_predefined_comments(interpretation),
            "manuales": interpretation.get("comentarios_manuales") or [],
            "conclusion": interpretation.get("conclusion") or interpretation.get("comentario_proveedor") or "",
        }

        return {
            "generated_at": timezone.now().isoformat(),
            "generated_by": {
                "id": getattr(request_user, "id", None),
                "name": _user_name(request_user),
                "email": getattr(request_user, "email", None),
            },
            "empresa": {
                "id": getattr(empresa, "id", None),
                "nombre": getattr(empresa, "nombre", None) or getattr(lote, "cliente_ocasional_nombre", None),
                "nit": getattr(empresa, "nit", None),
                "direccion": getattr(empresa, "direccion", None),
                "telefono": getattr(empresa, "telefono", None),
                "email": getattr(empresa, "email", None),
                "contacto_email": getattr(lote, "contacto_email", None),
            },
            "lote": {
                "id": getattr(lote, "id", None),
                "tipo_gestion": getattr(getattr(lote, "tipo_gestion", None), "nombre", None),
                "fecha_recepcion": str(getattr(lote, "fecha_recepcion", "") or ""),
                "fecha_envio_muestras": str(getattr(lote, "fecha_envio", "") or ""),
                "contacto_email": getattr(lote, "contacto_email", None),
                "contacto_nombre": getattr(lote, "contacto_nombre", None),
            },
            "muestra": {
                "id": muestra.id,
                "fecha_toma": muestra.fecha_toma.isoformat() if muestra.fecha_toma else None,
                "tipo_muestra": muestra.tipo_muestra,
                "condicion": muestra.condicion,
                "referencia_marca": muestra.referencia_marca,
                "contacto_cliente": muestra.contacto_cliente,
                "equipo_placa": point_code or muestra.equipo_placa,
                "periodo_servicio_aceite": muestra.periodo_servicio_aceite,
                "unidad_periodo_aceite": muestra.unidad_periodo_aceite,
                "periodo_servicio_equipo": muestra.periodo_servicio_equipo,
                "unidad_periodo_equipo": muestra.unidad_periodo_equipo,
            },
            "equipo": {
                "id": getattr(equipo, "id", None),
                "nombre": getattr(equipo, "nombre", None) or getattr(equipo, "name", None) or muestra.equipo_placa,
                "codigo": getattr(equipo, "codigo_equipo", None) or getattr(equipo, "codigo", None),
            },
            "punto_muestreo": {
                "id": getattr(punto_muestreo, "id", None),
                "nombre": getattr(punto_muestreo, "nombre", None),
                "codigo": point_code,
            },
            "resultados": tests,
            "comentarios": comments,
            "graficas": {
                "activas": interpretation.get("graficas_activas", False),
                "seleccionadas": interpretation.get("graficas_seleccionadas") or [],
                # El informe almacena la imagen ya renderizada. Así la gráfica
                # representa exactamente el histórico disponible al emitirlo.
                "charts": _report_trend_charts(
                    muestra,
                    interpretation.get("graficas_seleccionadas") or [],
                ) if interpretation.get("graficas_activas", False) else [],
            },
            "interpretacion": interpretation,
        }

    def _next_version(self, muestra_id):
        last = (
            Reporte.objects
            .filter(muestra_id=muestra_id)
            .order_by("-version")
            .values_list("version", flat=True)
            .first()
        )
        return (last or 0) + 1

    def _create_from_interpretation(self, muestra, request, *, tests=None, version=None, interpretation_version=None, responsable=None):
        version = version or self._next_version(muestra.id)
        interpretation_version = interpretation_version or _interpretation_version_for_report(muestra, request.user)
        snapshot = self._build_snapshot(muestra, request.user, tests=tests)
        snapshot["version"] = version
        if interpretation_version:
            snapshot["interpretacion_version"] = {
                "id": interpretation_version.id,
                "version": interpretation_version.version,
                "origen": interpretation_version.origen,
            }
        snapshot = _json_safe(snapshot)
        comments = snapshot.get("comentarios", {})

        firma_ruta = request.data.get("firma_ruta") or request.data.get("firma")
        firma_base64 = request.data.get("firma_base64")
        if not firma_ruta and firma_base64:
            firma_ruta = _save_signature_base64(firma_base64, request.user)
        if not firma_ruta:
            firma_ruta = _default_signature_path(request.user)
        firma_ruta = _normalise_signature_path(firma_ruta)
        responsable = responsable or request.data.get("responsable") or _user_name(request.user)

        return Reporte.objects.create(
            muestra=muestra,
            lote=muestra.lote,
            version=version,
            snapshot=snapshot,
            interpretacion_version=interpretation_version,
            fecha_emision=timezone.now(),
            fecha_generacion=timezone.now(),
            usuario_emision=request.user,
            comentarios="\n".join((comments.get("predefinidos") or []) + (comments.get("manuales") or [])),
            conclusiones=comments.get("conclusion", ""),
            firma_ruta=firma_ruta,
            Responsable=responsable,
            estatus="generado",
            visible_cliente=False,
        )

    @action(detail=False, methods=["post"], url_path="generate-from-interpretation")
    def generate_from_interpretation(self, request):
        muestra_id = request.data.get("muestra") or request.data.get("muestra_id")
        if not muestra_id:
            return Response({"detail": "Debe enviar la muestra."}, status=status.HTTP_400_BAD_REQUEST)

        # A report may be generated from this screen while a batch generation
        # is still finishing.  Lock the sample row, just as the batch flow
        # does, so both paths serialize the next version calculation instead
        # of trying to insert the same (muestra, version) pair.
        with transaction.atomic():
            muestra = (
                self._tenant_samples_queryset()
                .select_related(None)
                .select_for_update(of=("self",))
                .filter(pk=muestra_id)
                .first()
            )
            if not muestra:
                return Response({"detail": "Muestra no encontrada."}, status=status.HTTP_404_NOT_FOUND)
            if muestra.estado_operativo != "activa":
                return Response({"detail": "No puede generar un reporte para una muestra invalidada."}, status=status.HTTP_409_CONFLICT)
            if not muestra.is_revisado:
                return Response({"detail": "No puede generar reporte: la muestra aun no esta revisada."}, status=status.HTTP_400_BAD_REQUEST)
            if not _has_interpretation(muestra):
                return Response({"detail": "No puede generar reporte: primero guarde una interpretación válida de la muestra."}, status=status.HTTP_400_BAD_REQUEST)

            reporte = self._create_from_interpretation(muestra, request)
            _mark_lote_reported_if_ready(muestra.lote)
        audit_user_action(request, "report.generated", metadata={"report_id": reporte.pk, "sample_id": muestra.pk})
        record_operational_event(
            actor=request.user,
            action="reporte.generado",
            entity_type="reporte",
            entity_id=reporte.id,
            entity_label=f"{reporte.consecutivo} v{reporte.version}",
            lote=reporte.lote,
            muestra=muestra,
            reporte=reporte,
            detail="Reporte generado desde interpretación.",
            metadata={
                "version": reporte.version,
                "interpretacion_version": reporte.interpretacion_version_id,
            },
            after={"estatus": reporte.estatus, "version": reporte.version},
        )
        return Response(ReporteSerializer(reporte, context=self.get_serializer_context()).data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=["post"], url_path="generate-batch-from-interpretation")
    def generate_batch_from_interpretation(self, request):
        lote_id = request.data.get("lote") or request.data.get("lote_id")
        selected_samples = request.data.get("muestras")
        if selected_samples is not None and (not isinstance(selected_samples, list) or not selected_samples or any(not isinstance(item, str) or not item.strip() for item in selected_samples)):
            return Response({"detail": "Seleccione al menos una muestra válida."}, status=status.HTTP_400_BAD_REQUEST)
        responsables_por_muestra = request.data.get("responsables_por_muestra") or {}
        if not isinstance(responsables_por_muestra, dict):
            raise ValidationError({"responsables_por_muestra": "Debe ser un objeto {muestra: responsable}."})
        if not lote_id:
            return Response({"detail": "Debe enviar el lote."}, status=status.HTTP_400_BAD_REQUEST)
        with transaction.atomic():
            # El lote y sus muestras se bloquean durante la generación. Evita
            # crear dos versiones concurrentes y, sobre todo, hace que el
            # resultado sea atómico: o nacen todos los reportes o ninguno.
            # El queryset de alcance trae relaciones opcionales; bloquearlas
            # también hace que PostgreSQL rechace FOR UPDATE sobre un LEFT JOIN.
            # Solo necesitamos serializar la fila del lote.
            lote = (
                self._tenant_batches_queryset()
                .select_related(None)
                .select_for_update(of=("self",))
                .filter(pk=lote_id)
                .first()
            )
            if not lote:
                return Response({"detail": "Lote no encontrado."}, status=status.HTTP_404_NOT_FOUND)
            samples_query = (
                self._tenant_samples_queryset()
                .select_related(None)
                .select_for_update(of=("self",))
                .filter(lote=lote, estado_operativo="activa")
            )
            if selected_samples is not None:
                samples_query = samples_query.filter(pk__in=selected_samples)
            samples = list(samples_query.order_by("id"))
            if selected_samples is not None and {str(sample.pk) for sample in samples} != set(selected_samples):
                return Response({"detail": "Hay muestras inexistentes, inactivas o fuera del lote."}, status=status.HTTP_400_BAD_REQUEST)
            if not samples:
                return Response({"detail": "El lote no contiene muestras activas."}, status=status.HTTP_400_BAD_REQUEST)
            not_reviewed = [sample.id for sample in samples if not sample.is_revisado]
            without_interpretation = [sample.id for sample in samples if not _has_interpretation(sample)]
            if not_reviewed or without_interpretation:
                return Response({
                    "detail": "No se puede generar el lote completo hasta que todas las muestras estén revisadas y tengan contenido de interpretación guardado.",
                    "muestras_sin_revision": not_reviewed,
                    "muestras_sin_interpretacion": without_interpretation,
                }, status=status.HTTP_400_BAD_REQUEST)

            # Antes se reconstruía y evaluaba TODO el lote por cada muestra.
            # Con nueve muestras eso multiplicaba consultas, serialización y
            # evaluación de límites por nueve. Se prepara una vez y se divide.
            tests_by_sample = defaultdict(list)
            for test in _sample_tests_for_lote(lote):
                tests_by_sample[test["muestra"]].append(test)

            latest_report_versions = {
                row["muestra_id"]: row["latest_version"]
                for row in Reporte.objects.filter(muestra__in=samples)
                .values("muestra_id")
                .annotate(latest_version=Max("version"))
            }
            latest_interpretations = {}
            for interpretation in (
                VersionInterpretacion.objects.filter(muestra__in=samples)
                .order_by("muestra_id", "-version", "-id")
            ):
                latest_interpretations.setdefault(interpretation.muestra_id, interpretation)

            reports = []
            for sample in samples:
                reports.append(self._create_from_interpretation(
                    sample,
                    request,
                    tests=tests_by_sample.get(sample.id, []),
                    version=(latest_report_versions.get(sample.id) or 0) + 1,
                    interpretation_version=latest_interpretations.get(sample.id),
                    responsable=responsables_por_muestra.get(sample.id),
                ))
            _mark_lote_reported_if_ready(lote)
        audit_user_action(request, "report.batch_generated", metadata={"batch_id": lote.pk, "report_count": len(reports)})
        record_operational_event(
            actor=request.user,
            action="lote.reportes_generados",
            entity_type="lote",
            entity_id=lote.id,
            entity_label=lote.id,
            lote=lote,
            detail="Reportes individuales generados desde las interpretaciones del lote.",
            metadata={"reportes_generados": len(reports), "reportes": [report.id for report in reports]},
            after={"estado": lote.estado},
        )
        return Response({
            "detail": f"Se generaron {len(reports)} reportes individuales para el lote {lote.id}.",
            "generated": len(reports),
            "reports": [
                {"id": report.id, "muestra": report.muestra_id, "consecutivo": report.consecutivo, "version": report.version}
                for report in reports
            ],
        }, status=status.HTTP_201_CREATED)


    @action(detail=False, methods=["get"], url_path="preview-from-interpretation")
    def preview_from_interpretation(self, request):
        muestra_id = request.query_params.get("muestra") or request.query_params.get("muestra_id")
        if not muestra_id:
            return Response({"detail": "Debe enviar la muestra."}, status=status.HTTP_400_BAD_REQUEST)

        muestra = self._tenant_samples_queryset().filter(pk=muestra_id).first()
        if not muestra:
            return Response({"detail": "Muestra no encontrada."}, status=status.HTTP_404_NOT_FOUND)

        snapshot = self._build_snapshot(muestra, request.user)
        audit_user_action(request, "report.previewed", metadata={"sample_id": muestra.pk})
        temp = Reporte(
            muestra=muestra,
            lote=muestra.lote,
            version=self._next_version(muestra.id),
            snapshot=snapshot,
            fecha_emision=timezone.now(),
            fecha_generacion=timezone.now(),
            usuario_emision=request.user,
            consecutivo="VISTA-PREVIA",
            Responsable=_user_name(request.user),
            firma_ruta=_default_signature_path(request.user),
        )
        html_content = self._render_report_html(temp)
        pdf_result = self._generar_pdf(html_content)
        if pdf_result.get("error"):
            return Response({"error": True, "message": pdf_result["error"]}, status=500)

        response = HttpResponse(pdf_result["pdf"], content_type="application/pdf")
        response["Content-Disposition"] = 'inline; filename="vista_previa_reporte.pdf"'
        response["Cache-Control"] = "private, no-store"
        return response

    @action(detail=False, methods=["get"], url_path="dashboard")
    def dashboard(self, request):
        queryset = self.get_queryset()
        # This endpoint is a read model for the library, not a report-detail
        # endpoint. Avoid loading delivery rows and large JSON snapshots.
        reportes = ReporteSummarySerializer(
            queryset.prefetch_related(None).defer(
                "snapshot",
                "comentarios",
                "conclusiones",
                "notas_internas",
                "firma_ruta",
            )[:300],
            many=True,
            context=self.get_serializer_context(),
        ).data
        summary = queryset.aggregate(
            total=Count("pk", distinct=True),
            enviados=Count(
                "pk",
                filter=Q(estatus="enviado") | Q(fecha_envio__isnull=False),
                distinct=True,
            ),
            pendientes_envio=Count(
                "pk",
                filter=Q(fecha_envio__isnull=True) & ~Q(estatus="enviado"),
                distinct=True,
            ),
            visibles_cliente=Count(
                "pk", filter=Q(visible_cliente=True), distinct=True
            ),
        )

        return Response({
            "summary": summary,
            # La interfaz agrupa por lote; no construimos bloques por empresa ni
            # recorremos nuevamente todo el queryset para producirlos.
            "groups": [],
            "results": reportes,
            "filter_options": self._dashboard_filter_options(),
        })

    def _bulk_report_action(self, request, publish=False):
        ids = request.data.get("reportes")
        if not isinstance(ids, list) or not ids or any(type(item) is not int or item <= 0 for item in ids):
            return Response({"detail": "Seleccione reportes válidos."}, status=400)
        with transaction.atomic():
            reports = list(self._scoped_queryset().select_related(None).select_for_update(of=("self",)).filter(pk__in=ids))
            if len(reports) != len(set(ids)):
                return Response({"detail": "Uno o más reportes no existen o no están disponibles."}, status=400)
            if any(report.estatus == "anulado" or report.muestra.estado_operativo != "activa" for report in reports):
                return Response({"detail": "No se pueden procesar reportes anulados o con muestras invalidadas."}, status=409)
            if publish and any(not report.fecha_aprobacion or not report.usuario_aprobacion_id for report in reports):
                return Response({"detail": "Todos los reportes seleccionados deben estar aprobados antes de publicarlos."}, status=400)
            now = timezone.now()
            changed = []
            for report in reports:
                if publish:
                    if report.visible_cliente:
                        continue
                    report.visible_cliente = True
                    report.save(update_fields=["visible_cliente"])
                    ReporteEnvio.objects.create(reporte=report, canal="app", enviado_por=request.user, estado="enviado")
                else:
                    if report.fecha_aprobacion and report.usuario_aprobacion_id:
                        continue
                    report.usuario_aprobacion = request.user
                    report.fecha_aprobacion = now
                    report.estatus = "aprobado"
                    report.save(update_fields=["usuario_aprobacion", "fecha_aprobacion", "estatus"])
                changed.append(report)
                record_operational_event(
                    actor=request.user, action="reporte.publicado_cliente" if publish else "reporte.aprobado",
                    entity_type="reporte", entity_id=report.id, entity_label=f"{report.consecutivo} v{report.version}",
                    lote=report.lote, muestra=report.muestra, reporte=report,
                    detail="Reporte publicado en grupo." if publish else "Reporte aprobado en grupo.",
                )
            if publish:
                for lote in {report.lote for report in reports if report.lote_id}:
                    _mark_lote_reported_if_ready(lote)
        notification = _notify_report_transitions(changed, publish=publish)
        return Response({"detail": f"Se procesaron {len(reports)} reportes.", "procesados": len(reports), "notificacion": notification})

    @action(detail=False, methods=["post"], url_path="bulk-approve")
    def bulk_approve(self, request):
        return self._bulk_report_action(request)

    @action(detail=False, methods=["post"], url_path="bulk-publish")
    def bulk_publish(self, request):
        return self._bulk_report_action(request, publish=True)

    @action(detail=False, methods=["post"], url_path="bulk-approve-publish")
    def bulk_approve_publish(self, request):
        if not user_has_permission(request.user, "reportes.publicar_cliente"):
            return Response({"detail": "No tiene permiso para publicar reportes."}, status=403)
        ids = request.data.get("reportes")
        if not isinstance(ids, list) or not ids or any(type(item) is not int or item <= 0 for item in ids):
            return Response({"detail": "Seleccione reportes válidos."}, status=400)
        approved, published = [], []
        with transaction.atomic():
            reports = list(self._scoped_queryset().select_related(None).select_for_update(of=("self",)).filter(pk__in=ids))
            if len(reports) != len(set(ids)):
                return Response({"detail": "Uno o más reportes no existen o no están disponibles."}, status=400)
            if any(report.estatus == "anulado" or report.muestra.estado_operativo != "activa" for report in reports):
                return Response({"detail": "No se pueden procesar reportes anulados o con muestras invalidadas."}, status=409)
            now = timezone.now()
            for report in reports:
                if not report.fecha_aprobacion or not report.usuario_aprobacion_id:
                    report.usuario_aprobacion = request.user
                    report.fecha_aprobacion = now
                    report.estatus = "aprobado"
                    report.save(update_fields=["usuario_aprobacion", "fecha_aprobacion", "estatus"])
                    approved.append(report)
                    record_operational_event(actor=request.user, action="reporte.aprobado", entity_type="reporte", entity_id=report.id, entity_label=f"{report.consecutivo} v{report.version}", lote=report.lote, muestra=report.muestra, reporte=report, detail="Reporte aprobado en grupo.")
                if not report.visible_cliente:
                    report.visible_cliente = True
                    report.save(update_fields=["visible_cliente"])
                    published.append(report)
                    ReporteEnvio.objects.create(reporte=report, canal="app", enviado_por=request.user, estado="enviado")
                    record_operational_event(actor=request.user, action="reporte.publicado_cliente", entity_type="reporte", entity_id=report.id, entity_label=f"{report.consecutivo} v{report.version}", lote=report.lote, muestra=report.muestra, reporte=report, detail="Reporte publicado en grupo.")
            for lote in {report.lote for report in published if report.lote_id}:
                _mark_lote_reported_if_ready(lote)
        notification = _notify_approved_and_published(approved, published)
        return Response({"detail": f"Se procesaron {len(reports)} reportes.", "procesados": len(reports), "notificacion": notification})

    @action(detail=True, methods=["post"], url_path="publish-client")
    def publish_client(self, request, pk=None):
        reporte = self.get_object()
        if reporte.estatus == "anulado" or reporte.muestra.estado_operativo != "activa":
            return Response({"detail": "No puede publicarse un reporte anulado o cuya muestra fue invalidada."}, status=status.HTTP_409_CONFLICT)
        if not reporte.fecha_aprobacion or not reporte.usuario_aprobacion_id:
            return Response(
                {"detail": "El reporte debe estar aprobado antes de publicarlo al cliente."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if reporte.visible_cliente:
            data = dict(ReporteSerializer(reporte, context=self.get_serializer_context()).data)
            data["notificacion"] = {"correos": 0, "fallidos": 0, "sin_destinatario": 0}
            return Response(data)
        reporte.visible_cliente = True
        reporte.save(update_fields=["visible_cliente"])
        _mark_lote_reported_if_ready(reporte.lote)
        ReporteEnvio.objects.create(reporte=reporte, canal="app", enviado_por=request.user, estado="enviado")
        record_operational_event(
            actor=request.user,
            action="reporte.publicado_cliente",
            entity_type="reporte",
            entity_id=reporte.id,
            entity_label=f"{reporte.consecutivo} v{reporte.version}",
            lote=reporte.lote,
            muestra=reporte.muestra,
            reporte=reporte,
            detail="Reporte publicado para consulta del cliente.",
            before={"visible_cliente": False},
            after={"visible_cliente": True},
        )
        data = dict(ReporteSerializer(reporte, context=self.get_serializer_context()).data)
        data["notificacion"] = _notify_report_transitions([reporte], publish=True)
        return Response(data)

    @action(detail=True, methods=["post"], url_path="unpublish-client")
    def unpublish_client(self, request, pk=None):
        reporte = self.get_object()
        was_visible = reporte.visible_cliente
        reporte.visible_cliente = False
        reporte.save(update_fields=["visible_cliente"])
        _mark_lote_reported_if_ready(reporte.lote)
        record_operational_event(
            actor=request.user,
            action="reporte.ocultado_cliente",
            entity_type="reporte",
            entity_id=reporte.id,
            entity_label=f"{reporte.consecutivo} v{reporte.version}",
            lote=reporte.lote,
            muestra=reporte.muestra,
            reporte=reporte,
            detail="Reporte retirado de la consulta del cliente.",
            before={"visible_cliente": was_visible},
            after={"visible_cliente": False},
        )
        return Response(ReporteSerializer(reporte, context=self.get_serializer_context()).data)

    @action(detail=True, methods=["post"], url_path="send-email")
    def send_email_report(self, request, pk=None):
        reporte = self.get_object()
        if reporte.estatus == "anulado" or reporte.muestra.estado_operativo != "activa":
            return Response({"detail": "No puede enviarse un reporte anulado o cuya muestra fue invalidada."}, status=status.HTTP_409_CONFLICT)
        if not reporte.fecha_aprobacion or not reporte.usuario_aprobacion_id:
            return Response(
                {"detail": "El reporte debe estar aprobado antes de enviarlo al cliente."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # No se pide correo manual en frontend. El backend usa el correo asociado al lote/muestra.
        # Aun así se acepta override opcional para pruebas internas o reenvíos especiales.
        recipients = request.data.get("recipients") or request.data.get("destinatarios") or []
        if isinstance(recipients, str):
            recipients = [item.strip() for item in recipients.split(",") if item.strip()]
        if not recipients:
            recipients = _report_recipient_emails(reporte)

        if not recipients:
            return Response(
                {"detail": "No hay contacto_email asociado al lote/muestra ni correo de empresa."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        subject = f"Reporte {reporte.consecutivo} - muestra {reporte.muestra_id}"
        message = request.data.get("message") or (
            f"Se ha generado el reporte {reporte.consecutivo} versión {reporte.version} "
            f"para la muestra {reporte.muestra_id}. Puede consultarlo en la plataforma."
        )

        download_url = request.build_absolute_uri(
            f"/api/lubrication/reports/imprimir_reporte/?pdf={reporte.id}"
        )
        message = f"{message}\n\nDescargar reporte: {download_url}"

        estado = "enviado"
        error = None
        try:
            pdf_result = self._generar_pdf(self._render_report_html(reporte))
            if pdf_result.get("error"):
                raise RuntimeError(pdf_result["error"])

            email = EmailMultiAlternatives(
                subject,
                message,
                getattr(settings, "DEFAULT_FROM_EMAIL", None),
                recipients,
            )
            email.attach_alternative(transactional_email_html(subject, message, download_url, "Consultar reporte"), "text/html")
            email.attach(
                f"{reporte.consecutivo}_v{reporte.version}.pdf",
                pdf_result["pdf"],
                "application/pdf",
            )
            email.send(fail_silently=False)
        except Exception as exc:
            estado = "fallido"
            error = str(exc)
            logger.exception("No se pudo enviar reporte por correo")

        reporte.fecha_envio = timezone.now()
        reporte.usuario_envio = request.user
        if estado == "enviado":
            reporte.estatus = "enviado"
            reporte.visible_cliente = True
        reporte.save(update_fields=["fecha_envio", "usuario_envio", "estatus", "visible_cliente"])

        for email in recipients:
            ReporteEnvio.objects.create(
                reporte=reporte,
                canal="email",
                destinatario_email=email,
                enviado_por=request.user,
                estado=estado,
                error=error,
            )

        if estado == "fallido":
            record_operational_event(
                actor=request.user,
                action="reporte.envio_fallido",
                entity_type="reporte",
                entity_id=reporte.id,
                entity_label=f"{reporte.consecutivo} v{reporte.version}",
                lote=reporte.lote,
                muestra=reporte.muestra,
                reporte=reporte,
                detail="No se pudo enviar el reporte por correo.",
                metadata={"destinatarios": len(recipients)},
            )
            return Response({"detail": "No se pudo enviar el correo.", "error": error}, status=status.HTTP_502_BAD_GATEWAY)

        record_operational_event(
            actor=request.user,
            action="reporte.enviado_correo",
            entity_type="reporte",
            entity_id=reporte.id,
            entity_label=f"{reporte.consecutivo} v{reporte.version}",
            lote=reporte.lote,
            muestra=reporte.muestra,
            reporte=reporte,
            detail="Reporte enviado por correo.",
            metadata={"destinatarios": len(recipients)},
            after={"estatus": reporte.estatus, "visible_cliente": reporte.visible_cliente},
        )
        _mark_lote_reported_if_ready(reporte.lote)

        return Response({
            "detail": "Reporte enviado.",
            "recipients": recipients,
            "reporte": ReporteSerializer(reporte, context=self.get_serializer_context()).data,
        })

    def _approved_reports_for_batch(self, lote_id):
        lote = LoteMuestras.objects.filter(pk=lote_id).prefetch_related("muestras").first()
        if not lote:
            return None, [], []

        accessible = self.get_queryset().filter(lote_id=lote_id)
        if not accessible.exists() and not (self.request.user.is_superuser or self.request.user.role == User.Role.GLOBAL):
            return None, [], []

        reports = []
        missing = []
        for muestra in lote.muestras.filter(estado_operativo="activa").order_by("id"):
            reporte = (
                accessible
                .filter(
                    muestra_id=muestra.id,
                    fecha_aprobacion__isnull=False,
                    usuario_aprobacion__isnull=False,
                )
                .exclude(estatus="anulado")
                .order_by("-version", "-id")
                .first()
            )
            if reporte:
                reports.append(reporte)
            else:
                missing.append(muestra.id)
        return lote, reports, missing

    def _batch_reports_or_response(self, lote_id):
        lote, reports, missing = self._approved_reports_for_batch(lote_id)
        if not lote:
            return None, None, Response({"detail": "Lote no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        if missing:
            return None, None, Response(
                {
                    "detail": "El lote solo puede exportarse o enviarse cuando todas sus muestras tienen un reporte aprobado.",
                    "muestras_sin_reporte_aprobado": missing,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not reports:
            return None, None, Response({"detail": "El lote no tiene reportes aprobados."}, status=status.HTTP_400_BAD_REQUEST)
        return lote, reports, None

    def _pdf_bytes_for_report(self, reporte):
        result = self._generar_pdf(self._render_report_html(reporte))
        if result.get("error"):
            raise RuntimeError(result["error"])
        return result["pdf"]

    def _batch_file(self, lote, reports, file_format):
        rendered = [(report, self._pdf_bytes_for_report(report)) for report in reports]
        if file_format == "zip":
            output = io.BytesIO()
            with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for report, pdf in rendered:
                    archive.writestr(
                        f"{report.muestra_id}_{report.consecutivo}_v{report.version}.pdf",
                        pdf,
                    )
            return output.getvalue(), f"reportes_{lote.id}.zip", "application/zip"

        writer = PdfWriter()
        for _, pdf in rendered:
            reader = PdfReader(io.BytesIO(pdf))
            for page in reader.pages:
                writer.add_page(page)
        output = io.BytesIO()
        writer.write(output)
        return output.getvalue(), f"reportes_{lote.id}.pdf", "application/pdf"

    @action(detail=False, methods=["get"], url_path="batch-export")
    def export_batch(self, request):
        lote_id = request.query_params.get("lote")
        file_format = str(request.query_params.get("formato") or "pdf").lower()
        if not lote_id:
            return Response({"detail": "El parámetro lote es obligatorio."}, status=status.HTTP_400_BAD_REQUEST)
        if file_format not in ["pdf", "zip"]:
            return Response({"detail": "El formato debe ser pdf o zip."}, status=status.HTTP_400_BAD_REQUEST)

        lote, reports, error_response = self._batch_reports_or_response(lote_id)
        if error_response:
            return error_response
        try:
            content, filename, content_type = self._batch_file(lote, reports, file_format)
        except Exception:
            logger.exception("No se pudo generar el archivo consolidado del lote")
            return Response({"detail": "No se pudo generar el archivo del lote."}, status=500)

        response = HttpResponse(content, content_type=content_type)
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Cache-Control"] = "private, no-store"
        return response

    @action(detail=False, methods=["post"], url_path="batch-send")
    def send_batch_email(self, request):
        lote_id = request.data.get("lote")
        file_format = str(request.data.get("formato") or "pdf").lower()
        if not lote_id:
            return Response({"detail": "El lote es obligatorio."}, status=status.HTTP_400_BAD_REQUEST)
        if file_format not in ["pdf", "zip"]:
            return Response({"detail": "El formato debe ser pdf o zip."}, status=status.HTTP_400_BAD_REQUEST)

        lote, reports, error_response = self._batch_reports_or_response(lote_id)
        if error_response:
            return error_response
        recipients = request.data.get("recipients") or request.data.get("destinatarios") or []
        if isinstance(recipients, str):
            recipients = [item.strip() for item in recipients.split(",") if item.strip()]
        if not recipients:
            recipients = _report_recipient_emails(reports[0])
        if not recipients:
            return Response({"detail": "El lote no tiene un correo de contacto asociado."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            content, filename, content_type = self._batch_file(lote, reports, file_format)
            subject = f"Reportes aprobados del lote {lote.id}"
            message = request.data.get("message") or f"Se adjuntan los reportes aprobados de las {len(reports)} muestras del lote {lote.id}."
            email = EmailMultiAlternatives(
                subject,
                message,
                getattr(settings, "DEFAULT_FROM_EMAIL", None),
                recipients,
            )
            email.attach_alternative(transactional_email_html(subject, message), "text/html")
            email.attach(filename, content, content_type)
            email.send(fail_silently=False)
        except Exception as exc:
            logger.exception("No se pudo enviar el lote de reportes")
            for report in reports:
                for recipient in recipients:
                    ReporteEnvio.objects.create(
                        reporte=report, canal="email", destinatario_email=recipient,
                        enviado_por=request.user, estado="fallido", error=str(exc),
                    )
            record_operational_event(
                actor=request.user,
                action="lote.envio_reportes_fallido",
                entity_type="lote",
                entity_id=lote.id,
                entity_label=lote.id,
                lote=lote,
                detail="No se pudo enviar por correo el paquete de reportes del lote.",
                metadata={"reportes": len(reports), "destinatarios": len(recipients)},
            )
            return Response({"detail": "No se pudo enviar el lote."}, status=status.HTTP_502_BAD_GATEWAY)

        now = timezone.now()
        for report in reports:
            report.fecha_envio = now
            report.usuario_envio = request.user
            report.estatus = "enviado"
            report.visible_cliente = True
            report.save(update_fields=["fecha_envio", "usuario_envio", "estatus", "visible_cliente"])
            for recipient in recipients:
                ReporteEnvio.objects.create(
                    reporte=report, canal="email", destinatario_email=recipient,
                    enviado_por=request.user, estado="enviado",
                )
        _mark_lote_reported_if_ready(lote)
        record_operational_event(
            actor=request.user,
            action="lote.reportes_enviados_correo",
            entity_type="lote",
            entity_id=lote.id,
            entity_label=lote.id,
            lote=lote,
            detail="Paquete de reportes del lote enviado por correo.",
            metadata={"reportes": len(reports), "destinatarios": len(recipients), "formato": file_format},
            after={"estado": lote.estado},
        )
        return Response({
            "detail": "Lote de reportes enviado.",
            "lote": lote.id,
            "formato": file_format,
            "muestras": [report.muestra_id for report in reports],
            "recipients": recipients,
        })

    @action(detail=True, methods=["get"], url_path="versions")
    def versions(self, request, pk=None):
        reporte = self.get_object()
        versions = (
            self._scoped_queryset()
            .filter(muestra_id=reporte.muestra_id)
            .select_related("muestra", "lote", "lote__cliente_empresa", "usuario_emision", "usuario_envio")
            .order_by("-version")
        )
        return Response(ReporteSerializer(versions, many=True, context=self.get_serializer_context()).data)

    @action(detail=True, methods=["post"])
    def aprobar(self, request, pk=None):
        reporte = self.get_object()
        if reporte.estatus == "anulado" or reporte.muestra.estado_operativo != "activa":
            return Response({"detail": "No se puede aprobar un reporte anulado o de una muestra invalidada."}, status=409)
        if reporte.fecha_aprobacion and reporte.usuario_aprobacion_id:
            data = dict(ReporteSerializer(reporte, context=self.get_serializer_context()).data)
            data["notificacion"] = {"correos": 0, "fallidos": 0, "sin_destinatario": 0}
            return Response(data)
        previous_status = reporte.estatus
        reporte.usuario_aprobacion = request.user
        reporte.fecha_aprobacion = timezone.now()
        reporte.estatus = "aprobado"
        reporte.save(update_fields=["usuario_aprobacion", "fecha_aprobacion", "estatus"])
        audit_user_action(request, "report.approved", metadata={"report_id": reporte.pk})
        record_operational_event(
            actor=request.user,
            action="reporte.aprobado",
            entity_type="reporte",
            entity_id=reporte.id,
            entity_label=f"{reporte.consecutivo} v{reporte.version}",
            lote=reporte.lote,
            muestra=reporte.muestra,
            reporte=reporte,
            detail="Reporte aprobado.",
            before={"estatus": previous_status},
            after={"estatus": "aprobado"},
        )
        data = dict(ReporteSerializer(reporte, context=self.get_serializer_context()).data)
        data["notificacion"] = _notify_report_transitions([reporte], publish=False)
        return Response(data)

    @action(detail=True, methods=["post"])
    def enviar_aprobacion(self, request, pk=None):
        reporte = self.get_object()
        previous_status = reporte.estatus
        reporte.estatus = "pendiente_aprobacion"
        reporte.save(update_fields=["estatus"])
        record_operational_event(
            actor=request.user,
            action="reporte.enviado_aprobacion",
            entity_type="reporte",
            entity_id=reporte.id,
            entity_label=f"{reporte.consecutivo} v{reporte.version}",
            lote=reporte.lote,
            muestra=reporte.muestra,
            reporte=reporte,
            detail="Reporte enviado a aprobación interna.",
            before={"estatus": previous_status},
            after={"estatus": "pendiente_aprobacion"},
        )
        return Response(ReporteSerializer(reporte, context=self.get_serializer_context()).data)

    @action(detail=True, methods=["get"])
    def firma_base64(self, request, pk=None):
        reporte = self.get_object()
        if not reporte.firma_ruta:
            return Response({"error": "No hay firma disponible"}, status=404)
        try:
            file_path = reporte.firma_ruta.replace("/media/", "") if reporte.firma_ruta.startswith("/media/") else reporte.firma_ruta
            if not default_storage.exists(file_path):
                return Response({"error": "Archivo de firma no encontrado"}, status=404)
            with default_storage.open(file_path, "rb") as file:
                encoded = base64.b64encode(file.read()).decode("utf-8")
                mime = "image/jpeg" if file_path.lower().endswith((".jpg", ".jpeg")) else "image/png"
                return Response({
                    "firma_base64": f"data:{mime};base64,{encoded}",
                    "mime_type": mime,
                    "file_name": os.path.basename(file_path),
                })
        except Exception:
            logger.exception("Error leyendo firma")
            return Response({"error": "No se pudo leer la firma."}, status=500)

    @action(detail=False, methods=["post"], url_path="upload-signature")
    def upload_signature(self, request):
        if "file" not in request.FILES:
            return Response({"error": "No se encontro ningun archivo en la solicitud"}, status=status.HTTP_400_BAD_REQUEST)
        file = request.FILES["file"]
        if file.content_type not in {"image/png", "image/jpeg"}:
            return Response({"error": "El archivo debe ser una imagen"}, status=status.HTTP_400_BAD_REQUEST)
        if file.size > MAX_SIGNATURE_BYTES:
            return Response({"error": "El archivo no puede ser mayor a 2MB"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            extension = _validate_signature_image(file.read())
            file.seek(0)
        except ValidationError as exc:
            return Response(exc.detail, status=status.HTTP_400_BAD_REQUEST)

        filename = f"firma_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}{extension}"
        saved_path = default_storage.save(os.path.join("firmas", str(request.user.pk), filename), file)
        pending = list(request.session.get("pending_signature_paths", []))[-9:]
        pending.append(saved_path)
        request.session["pending_signature_paths"] = pending
        request.session.modified = True
        audit_user_action(request, "report.signature_uploaded", metadata={"path": saved_path})
        file_url = getattr(settings, "MEDIA_URL", "/media/") + saved_path
        return Response({"message": "Firma guardada exitosamente", "filePath": file_url, "fileName": filename, "savedPath": saved_path}, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=["get"])
    def imprimir_reporte(self, request):
        reporte_id = request.query_params.get("pdf")
        if not reporte_id:
            return Response({"error": True, "message": 'Parametro "pdf" requerido'}, status=400)

        if str(reporte_id).startswith("M"):
            reporte = self.get_queryset().filter(muestra_id=reporte_id).order_by("-version").first()
        else:
            try:
                reporte = self.get_queryset().filter(id=int(reporte_id)).first()
            except ValueError:
                reporte = self.get_queryset().filter(consecutivo=reporte_id).first()

        if not reporte:
            return Response({"error": True, "message": "Reporte no encontrado"}, status=404)

        html_content = self._render_report_html(reporte)
        pdf_result = self._generar_pdf(html_content)
        if pdf_result.get("error"):
            return Response({"error": True, "message": pdf_result["error"]}, status=500)

        response = HttpResponse(pdf_result["pdf"], content_type="application/pdf")
        response["Content-Disposition"] = f'inline; filename="reporte_{reporte.consecutivo}_v{reporte.version}.pdf"'
        response["Cache-Control"] = "private, no-store"
        return response

    def _render_report_html(self, reporte):
        snapshot = reporte.snapshot or {}
        context = self._snapshot_to_template_context(reporte, snapshot)

        template_paths = [
            os.path.join(settings.BASE_DIR, "apps", "media", "templates", "globalreport.html"),
            os.path.join(settings.BASE_DIR, "templates", "globalreport.html"),
            "globalreport.html",
        ]
        for template_path in template_paths:
            try:
                template = get_template(template_path)
                return template.render(context)
            except Exception:
                continue

        fallback = Template("""
        <html>
          <head>
            <style>
              body { font-family: Arial, sans-serif; font-size: 11px; }
              table { width: 100%; border-collapse: collapse; }
              th, td { border: 1px solid #111; padding: 5px; }
              th { background: #eee; }
              h1, h2 { text-align: center; }
            </style>
          </head>
          <body>
            <h1>ORDEN DE ANALISIS</h1>
            <h2>{{ consecutivo }} - Version {{ version }}</h2>
            <p><b>Cliente:</b> {{ empresa }}</p>
            <p><b>Muestra:</b> {{ muestra.id }}</p>
            <table>
              <thead><tr><th>Analisis</th><th>Metodo</th><th>Resultado</th><th>Unidades</th><th>Limite</th><th>Comentario</th></tr></thead>
              <tbody>
              {% for p in pruebas_estructuradas %}
                <tr>
                  <td>{{ p.prueba.nombre }}</td>
                  <td>{{ p.prueba.metodo_referencia }}</td>
                  <td>{{ p.valor }}</td>
                  <td>{{ p.unidad }}</td>
                  <td>{{ p.limite }}</td>
                  <td>{{ p.estatus }}</td>
                </tr>
              {% endfor %}
              </tbody>
            </table>
            <h3>COMENTARIOS</h3>
            <ol>{% for c in comentarios_lista %}<li>{{ c }}</li>{% endfor %}</ol>
            <h3>CONCLUSIONES</h3>
            <p>{{ conclusiones }}</p>
          </body>
        </html>
        """)
        return fallback.render(Context(context))

    def _result_structure_rows(self, item, nombre, metodo, unidad, parent_limit, parent_estado, historical_comments=None):
        evaluation = item.get("evaluacion_limite") or {}
        details = item.get("limite_detalles") or evaluation.get("details") or []
        result_outcomes = (
            evaluation.get("result_outcomes")
            or (evaluation.get("raw") or {}).get("result_outcomes")
            or []
        )
        historical_comment = item.get("comentario_historico") or _historical_comment_for(
            historical_comments or {},
            nombre,
            (item.get("prueba") or {}).get("acronimo"),
        )
        fallback_row = {
            "id": item.get("id"),
            "analisis": nombre,
            "subanalisis": "",
            "metodo": metodo,
            "resultado": item.get("resultado_resumen") or "-",
            "unidad": unidad,
            "limite": parent_limit,
            "comentario": historical_comment or parent_estado,
            "comentario_class": _report_comment_class(historical_comment or parent_estado),
            "comentario_detalle": "",
            "campos": [],
        }
        if not details:
            return [fallback_row]

        result_configuration = item.get("configuracion_resultados") or {}
        authored_results = (item.get("prueba") or {}).get("resultados") or []

        def normalized(value):
            return str(value or "").strip().casefold()

        def authored_result_for(group):
            result_id = group.get("result_id")
            label = normalized(group.get("label"))
            for configured_result in authored_results:
                if result_id and str(configured_result.get("id")) == str(result_id):
                    return configured_result
                if label and label in {
                    normalized(configured_result.get("nombre")),
                    normalized(configured_result.get("acronimo")),
                }:
                    return configured_result
            return None

        def result_unit(result_id, result_label):
            candidates = []
            for key, config in result_configuration.items():
                if not isinstance(config, dict):
                    continue
                configured_id = config.get("resultado_id")
                configured_label = str(config.get("resultado") or "").strip().casefold()
                if result_id and str(configured_id or key) == str(result_id):
                    candidates.append(config.get("unidad"))
                elif result_label and configured_label == str(result_label).strip().casefold():
                    candidates.append(config.get("unidad"))
            return next((value for value in candidates if value not in [None, ""]), "")

        def clean_group_label(label, index):
            text = str(label or "").strip()
            replacements = {
                "Secuencia 1": "Secuencia I",
                "Secuencia 2": "Secuencia II",
                "Secuencia 3": "Secuencia III",
                "secuencia 1": "Secuencia I",
                "secuencia 2": "Secuencia II",
                "secuencia 3": "Secuencia III",
            }
            for old, new in replacements.items():
                text = text.replace(old, new)
            return text or "Resultado"

        groups = []
        group_map = {}
        for index, detail in enumerate(details):
            key = detail.get("result_id") or detail.get("result_label") or detail.get("division_label") or "__default__"
            if key not in group_map:
                group_map[key] = {
                    "key": key,
                    "result_id": detail.get("result_id"),
                    "label": detail.get("result_label") or detail.get("division_label") or "Resultado",
                    "fields": [],
                }
                groups.append(group_map[key])
            field_status = _report_status(detail.get("estado") or detail.get("status"), detail.get("passed"))
            field_label = _clean_limit_label(
                detail.get("field_label") or detail.get("field") or detail.get("componente") or "Resultado"
            )
            value = (
                detail.get("resultado_valor_label")
                if detail.get("resultado_valor_label") not in [None, ""]
                else detail.get("value_label")
            )
            if value in [None, ""]:
                value = detail.get("resultado_valor") if detail.get("resultado_valor") not in [None, ""] else detail.get("value")
            field_unit = (
                result_unit(detail.get("result_id"), detail.get("result_label") or detail.get("division_label"))
                or detail.get("unit")
                or unidad
            )
            group_map[key]["fields"].append({
                "component_id": detail.get("component_id") or detail.get("componente_id"),
                "label": field_label,
                "resultado": value if value not in [None, ""] else "-",
                "unidad": field_unit if field_unit not in [None, ""] else "-",
                "status": field_status,
                "comentario_historico": _historical_comment_for(
                    historical_comments or {}, field_label, detail.get("field"), detail.get("componente")
                ),
                "status_class": _report_comment_class(field_status),
                "reason": detail.get("reason") or "",
                **_report_limit_bands(detail),
            })

        rows = []
        for index, group in enumerate(groups):
            fields = group["fields"]
            authored_result = authored_result_for(group)
            authored_components = []
            if authored_result:
                for division in authored_result.get("divisiones") or []:
                    authored_components.extend(division.get("componentes") or [])

            component_order = {
                str(component.get("id")): position
                for position, component in enumerate(authored_components)
                if component.get("id") is not None
            }
            label_order = {
                normalized(component.get("acronimo") or component.get("nombre")): position
                for position, component in enumerate(authored_components)
            }
            fields.sort(key=lambda field: (
                component_order.get(str(field.get("component_id")), 10000),
                label_order.get(normalized(field.get("label")), 10000),
            ))

            field_by_component = {
                str(field.get("component_id")): field
                for field in fields
                if field.get("component_id") is not None
            }
            field_by_label = {normalized(field.get("label")): field for field in fields}
            display_tokens = []
            if authored_result:
                for division_index, division in enumerate(authored_result.get("divisiones") or []):
                    if division_index:
                        display_tokens.append({"type": "break", "value": ""})
                    disposition = division.get("disposicion") or []
                    if not disposition:
                        for component_index, component in enumerate(division.get("componentes") or []):
                            if component_index:
                                display_tokens.append({"type": "separator", "value": " / "})
                            disposition.append({
                                "tipo": "componente",
                                "componente_id": component.get("id"),
                                "valor": component.get("acronimo") or component.get("nombre"),
                            })
                    for token in disposition:
                        if token.get("tipo") == "separador":
                            display_tokens.append({"type": "separator", "value": token.get("valor") or " / "})
                            continue
                        field = field_by_component.get(str(token.get("componente_id")))
                        if not field:
                            field = field_by_label.get(normalized(token.get("valor")))
                        if field:
                            display_tokens.append({"type": "field", "field": field})
            # An omitted component must not leave leading, trailing or doubled
            # separators in the report's authored composite layout.
            cleaned_tokens = []
            for token in display_tokens:
                if token["type"] == "field":
                    cleaned_tokens.append(token)
                elif cleaned_tokens and cleaned_tokens[-1]["type"] == "field":
                    cleaned_tokens.append(token)
            if cleaned_tokens and cleaned_tokens[-1]["type"] != "field":
                cleaned_tokens.pop()
            display_tokens = cleaned_tokens
            if not display_tokens:
                for field_index, field in enumerate(fields):
                    if field_index:
                        display_tokens.append({"type": "separator", "value": " / "})
                    display_tokens.append({"type": "field", "field": field})

            states = [field["status"] for field in fields]
            hierarchy_outcome = next((
                outcome for outcome in result_outcomes
                if (
                    group.get("result_id")
                    and str(outcome.get("result_id")) == str(group.get("result_id"))
                ) or (
                    str(outcome.get("label") or "").strip().casefold()
                    == str(group.get("label") or "").strip().casefold()
                )
            ), None)
            hierarchy_status = _report_status(
                (hierarchy_outcome or {}).get("estado"),
                (hierarchy_outcome or {}).get("passed"),
            ) if hierarchy_outcome else None
            source_comments = [field["comentario_historico"] for field in fields if field.get("comentario_historico")]
            unique_source_comments = list(dict.fromkeys(source_comments))
            if historical_comment:
                estado = historical_comment
            elif len(unique_source_comments) == 1:
                estado = unique_source_comments[0]
            elif len(unique_source_comments) > 1:
                estado = "MIXTO"
            elif hierarchy_status:
                estado = hierarchy_status
            elif "CRÍTICO" in states:
                estado = "CRÍTICO"
            elif "ALERTA" in states:
                estado = "ALERTA"
            elif "ACEPTABLE" in states:
                estado = "ACEPTABLE"
            elif "INFORMATIVO" in states:
                estado = "INFORMATIVO"
            else:
                estado = parent_estado

            group_label = clean_group_label(group.get("label"), index)
            subanalysis = group_label if len(groups) > 1 or group_label.strip().lower() != str(nombre).strip().lower() else ""
            dominant = [field["label"] for field in fields if field["status"] == estado]
            result_parts = [
                f"{field['label']}: {field['resultado']}" if len(fields) > 1 else str(field["resultado"])
                for field in fields
            ]
            rows.append({
                "id": f"{item.get('id')}-{index}",
                "analisis": nombre,
                "subanalisis": subanalysis,
                "metodo": metodo,
                "resultado": " / ".join(result_parts) if result_parts else "-",
                "unidad": (
                    (authored_result or {}).get("unidad_medida")
                    or (fields[0]["unidad"] if fields else unidad)
                ),
                "limite": " / ".join(field["acceptable"] for field in fields) if fields else parent_limit,
                "limite_aceptable": " | ".join(
                    f"{field['label']}: {field['acceptable']}" if len(fields) > 1 else field["acceptable"]
                    for field in fields if field.get("acceptable")
                ),
                "limite_alerta": " | ".join(
                    f"{field['label']}: {field['warning']}" if len(fields) > 1 else field["warning"]
                    for field in fields if field.get("warning")
                ),
                "limite_critico": " | ".join(
                    f"{field['label']}: {field['critical']}" if len(fields) > 1 else field["critical"]
                    for field in fields if field.get("critical")
                ),
                "comentario": estado,
                "comentario_class": _report_comment_class(estado),
                "comentario_detalle": ", ".join(dominant),
                "campos": fields,
                "display_tokens": display_tokens,
            })
        return rows

    def _snapshot_to_template_context(self, reporte, snapshot):
        muestra = snapshot.get("muestra", {})
        empresa = snapshot.get("empresa", {})
        equipo = snapshot.get("equipo", {})
        comentarios = snapshot.get("comentarios", {})
        resultados = snapshot.get("resultados", [])
        historical_comments = _historical_comment_lookup(reporte.muestra)

        pruebas = []
        for raw_item in resultados:
            item = {
                **raw_item,
                "comentario_historico": raw_item.get("comentario_historico") or _historical_comment_for(
                    historical_comments,
                    (raw_item.get("prueba") or {}).get("nombre_variable"),
                    (raw_item.get("prueba") or {}).get("acronimo"),
                ),
            }
            prueba = item.get("prueba", {})
            nombre = prueba.get("nombre_variable") or prueba.get("acronimo") or "-"
            metodo = item.get("metodo_codigo") or item.get("metodo") or "-"
            unidad = item.get("unidad") or prueba.get("unidad_medida") or "-"
            limite = _clean_limit_label(item.get("limite_resumen") or (item.get("evaluacion_limite") or {}).get("summary") or "-")
            estado = self._estado_reporte(item.get("estado_limite"))

            pruebas.extend(self._result_structure_rows(item, nombre, metodo, unidad, limite, estado, historical_comments))

        comments = (comentarios.get("predefinidos") or []) + (comentarios.get("manuales") or [])
        conclusion = comentarios.get("conclusion") or reporte.conclusiones or ""
        trend_charts = (
            (snapshot.get("graficas") or {}).get("charts") or []
        )

        firma_url = getattr(reporte, "firma_ruta", None) or ""
        firma_src = ""
        if firma_url:
            firma_path = firma_url
            if firma_path.startswith(getattr(settings, "MEDIA_URL", "/media/")):
                firma_path = firma_path.replace(getattr(settings, "MEDIA_URL", "/media/"), "", 1)
            if firma_path.startswith("/media/"):
                firma_path = firma_path.replace("/media/", "", 1)
            if firma_path.startswith("/"):
                firma_path = firma_path.lstrip("/")
            try:
                if default_storage.exists(firma_path):
                    with default_storage.open(firma_path, "rb") as fh:
                        raw = fh.read()
                    ext = os.path.splitext(firma_path)[1].lower()
                    mime = "image/jpeg" if ext in [".jpg", ".jpeg"] else "image/png"
                    firma_src = f"data:{mime};base64,{base64.b64encode(raw).decode('utf-8')}"
                else:
                    firma_src = firma_url
            except Exception:
                firma_src = firma_url

        logo_global = f"/media/templates/{settings.REPORT_LOGO_FILENAME}"
        logo_report = "/media/templates/icon-report.png"

        return {
            "reporte_info": {
                "consecutivo": reporte.consecutivo,
                "version": reporte.version,
                "fecha_emision": reporte.fecha_emision.strftime("%d/%m/%Y") if reporte.fecha_emision else "N/A",
                "comentarios": "\n".join(comments),
                "conclusiones": conclusion,
                "responsable": getattr(reporte, "Responsable", None) or _user_name(reporte.usuario_emision) or "Responsable",
                "estatus": reporte.estatus,
                "with_limites": reporte.with_limites,
                "logo_global": logo_global,
                "logo_report": logo_report,
                "firma_url": firma_src,
                "firma_historica_no_verificada": firma_path.startswith("firmas_usuarios/historicas/") if firma_url else False,
            },
            "muestra_info": muestra,
            "equipo_info": equipo,
            "empresa_info": empresa,
            "lubricante_info": {"nombre_comercial": muestra.get("referencia_marca") or "N/A"},
            "pruebas_estructuradas": pruebas,
            "observaciones": "\n".join(comments) or "No hay comentarios registrados",
            "comentarios_lista": comments or ["No hay comentarios registrados"],
            "conclusiones": conclusion or "No hay conclusiones registradas",
            "responsable": getattr(reporte, "Responsable", None) or _user_name(reporte.usuario_emision) or "Responsable",
            "empresa": empresa.get("nombre") or "N/A",
            "consecutivo": reporte.consecutivo,
            "version": reporte.version,
            "fecha_emision": reporte.fecha_emision.strftime("%d/%m/%Y") if reporte.fecha_emision else "N/A",
            "muestra": muestra,
            "fecha_toma": _format_report_date(muestra.get("fecha_toma")),
            "logo_global": logo_global,
            "trend_charts": trend_charts,
        }

    def _estado_reporte(self, estado_limite):
        return _report_status(estado_limite)

    def _generar_pdf(self, html_content):
        pdf_file = io.BytesIO()
        try:
            def fetch_resources(uri, rel):
                """Resuelve recursos locales y permite imágenes embebidas en data URI."""
                if not uri:
                    return ""

                parsed = urlparse(uri)

                # Las firmas se embeben como data:image/...;base64,... .
                # xhtml2pdf puede procesarlas directamente; no deben convertirse
                # en una ruta vacía por tener un scheme.
                if parsed.scheme == "data":
                    return uri

                # No permitimos que la generación del PDF haga peticiones HTTP/HTTPS.
                if parsed.scheme or parsed.netloc:
                    logger.warning("Recurso remoto ignorado al generar PDF: %s", uri)
                    return ""

                path = parsed.path.lstrip("/")
                if path.startswith("./"):
                    path = path[2:]

                media_root = str(settings.MEDIA_ROOT)
                base_dir = str(settings.BASE_DIR)
                report_templates_dir = os.path.join(base_dir, "apps", "media", "templates")

                candidates = []
                if path.startswith("static/"):
                    candidates.append(
                        os.path.join(str(settings.STATIC_ROOT), path.removeprefix("static/"))
                    )
                if path.startswith("media/"):
                    media_path = path.removeprefix("media/")
                    candidates.extend([
                        os.path.join(media_root, media_path),
                        os.path.join(report_templates_dir, media_path.removeprefix("templates/")),
                    ])

                # globalreport.html usa recursos relativos para su identidad visual.
                candidates.extend([
                    os.path.join(report_templates_dir, path),
                    os.path.join(media_root, path),
                    os.path.join(base_dir, path),
                ])

                for full_path in candidates:
                    normalized = os.path.normpath(full_path)
                    if os.path.isfile(normalized):
                        return normalized

                logger.warning(
                    "No se encontró recurso para PDF: uri=%s rel=%s candidates=%s",
                    uri,
                    rel,
                    candidates,
                )
                return ""

            pisa_status = pisa.CreatePDF(
                html_content,
                dest=pdf_file,
                encoding="UTF-8",
                link_callback=fetch_resources,
            )
            if pisa_status.err:
                logger.error("xhtml2pdf reportó %s error(es) al generar el PDF", pisa_status.err)
                return {"error": f"Error generando PDF: {pisa_status.err}"}

            content = pdf_file.getvalue()
            if not content or not content.startswith(b"%PDF"):
                logger.error("xhtml2pdf no produjo un PDF válido (bytes=%s)", len(content or b""))
                return {"error": "El generador no produjo un PDF válido."}

            return {"pdf": content}
        except Exception:
            logger.exception("Error generando PDF")
            return {"error": "No se pudo generar el PDF."}
        finally:
            pdf_file.close()
