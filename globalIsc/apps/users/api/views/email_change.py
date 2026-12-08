"""Verified email changes for an account owner or a global administrator."""
import logging
from urllib.parse import urlencode

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.users.api.models.index import User
from apps.users.api.services import audit_user_action
from apps.users.api.session_security import revoke_user_sessions
from backend.email_templates import transactional_email_html

logger = logging.getLogger(__name__)
SALT = "users.change-email.v1"
TOKEN_AGE_SECONDS = 24 * 60 * 60


class RequestEmailChange(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        try:
            target_id = serializers.IntegerField(min_value=1).run_validation(request.data.get("usuario") or request.user.pk)
        except serializers.ValidationError:
            return Response({"detail": "Usuario inválido."}, status=400)
        target = get_object_or_404(User, pk=target_id, is_active=True)
        own_account = target.pk == request.user.pk
        if not own_account and not (request.user.is_superuser or request.user.role == User.Role.GLOBAL):
            return Response({"detail": "Solo el administrador global puede solicitar el cambio para otra cuenta."}, status=403)
        if own_account and not request.user.check_password(str(request.data.get("password") or "")):
            return Response({"detail": "La contraseña actual es incorrecta."}, status=400)
        field = serializers.EmailField(max_length=254)
        try:
            new_email = field.run_validation(request.data.get("email")).strip().lower()
        except serializers.ValidationError:
            return Response({"detail": "Ingrese un correo válido."}, status=400)
        if new_email.casefold() == target.email.casefold():
            return Response({"detail": "El nuevo correo coincide con el actual."}, status=400)
        if User.objects.filter(email__iexact=new_email).exclude(pk=target.pk).exists():
            return Response({"detail": "El correo ya está asociado a otra cuenta."}, status=400)
        throttle_key = f"email-change:{request.user.pk}:{target.pk}"
        if not cache.add(throttle_key, 1, timeout=60):
            return Response({"detail": "Espere un minuto antes de solicitar otro enlace."}, status=429)
        token = signing.dumps({"user_id": target.pk, "old_email": target.email, "new_email": new_email,
                               "epoch": target.session_epoch, "requested_by": request.user.pk}, salt=SALT, compress=True)
        url = f"{settings.FRONTEND_URL.rstrip('/')}/users/confirmEmailChange?{urlencode({'token': token})}"
        subject = "Confirme el cambio de correo"
        message = f"Se solicitó usar este correo para una cuenta de la plataforma. Confirme el cambio en el enlace:\n{url}\n\nEl enlace vence en 24 horas. Si no esperaba esta solicitud, ignore el mensaje."
        try:
            sent = send_mail(subject, message, settings.DEFAULT_FROM_EMAIL, [new_email], fail_silently=False,
                             html_message=transactional_email_html(subject, message, url, "Confirmar correo"))
            if sent != 1:
                raise RuntimeError("El servidor no aceptó el mensaje")
        except Exception:
            cache.delete(throttle_key)
            logger.exception("No se pudo enviar la confirmación de cambio de correo")
            return Response({"detail": "No se pudo enviar la confirmación; el correo actual no cambió."}, status=502)
        audit_user_action(request, "users.email_change_requested", target_user=target, metadata={"nuevo_correo": new_email})
        return Response({"detail": "Enviamos un enlace al nuevo correo. La dirección actual seguirá activa hasta que se confirme."})


class ConfirmEmailChange(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        try:
            data = signing.loads(str(request.data.get("token") or ""), salt=SALT, max_age=TOKEN_AGE_SECONDS)
            if not isinstance(data, dict):
                raise signing.BadSignature()
        except (signing.BadSignature, ValueError, TypeError):
            return Response({"detail": "El enlace no es válido o venció."}, status=400)
        try:
            with transaction.atomic():
                user = User.objects.select_for_update().filter(pk=data.get("user_id"), is_active=True).first()
                if not user or user.email != data.get("old_email") or user.session_epoch != data.get("epoch"):
                    return Response({"detail": "El enlace ya fue usado o dejó de ser válido."}, status=400)
                new_email = serializers.EmailField(max_length=254).run_validation(data.get("new_email"))
                if User.objects.filter(email__iexact=new_email).exclude(pk=user.pk).exists():
                    return Response({"detail": "El correo ya está asociado a otra cuenta."}, status=400)
                old_email = user.email
                user.email = new_email
                user.email_verified = True
                user.save(update_fields=["email", "email_verified"])
                revoke_user_sessions(user)
                audit_user_action(request, "users.email_changed", target_user=user,
                                  metadata={"correo_anterior": old_email, "nuevo_correo": new_email, "solicitado_por": data.get("requested_by")})
        except (IntegrityError, serializers.ValidationError):
            return Response({"detail": "No se pudo aplicar el cambio de correo."}, status=400)
        return Response({"detail": "Correo actualizado. Inicie sesión con la nueva dirección."}, status=status.HTTP_200_OK)
