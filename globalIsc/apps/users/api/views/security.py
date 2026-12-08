from django.db.models import Q
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from apps.users.api.models.index import (
    SecurityPermission,
    SecurityRole,
    User,
    UserAuditLog,
    UserCompanyProfile,
    UserDataScopeCompany,
    UserInvitation,
)
from apps.users.api.serializers.index import (
    SecurityPermissionSerializer,
    SecurityRoleSerializer,
    UserAuditLogSerializer,
    UserBlockSerializer,
    UserCompanyProfileSerializer,
    UserDataScopeCompanySerializer,
    UserInvitationAcceptSerializer,
    UserInvitationSerializer,
    UserInviteCreateSerializer,
    UserSerializer,
)
from apps.users.api.services import (
    accept_invitation,
    audit_user_action,
    create_invitation,
    seed_default_permissions,
    send_invitation_email,
    user_has_permission,
    is_role_assignable_by,
)
from apps.users.api.session_security import revoke_user_sessions


class GlobalOrPermissionMixin:
    required_permission = None

    def _is_global(self):
        user = self.request.user
        return bool(user and user.is_authenticated and (user.is_superuser or user.role == User.Role.GLOBAL))

    def _has_required_permission(self, permission_code=None):
        if self._is_global():
            return True
        return user_has_permission(self.request.user, permission_code or self.required_permission)

    def check_security_permission(self, permission_code=None):
        if not self._has_required_permission(permission_code):
            self.permission_denied(self.request, message="No tiene permisos para esta accion.")


class SecurityPermissionViewSet(GlobalOrPermissionMixin, viewsets.ReadOnlyModelViewSet):
    # A permission that was retired must never be offered by the role editor.
    # Otherwise the browser can submit its code again and the serializer rightly
    # rejects it as inactive, which used to surface as "Permisos inexistentes".
    queryset = SecurityPermission.objects.filter(active=True).order_by("module", "action")
    serializer_class = SecurityPermissionSerializer
    permission_classes = [IsAuthenticated]
    required_permission = "permisos.ver_matriz"
    filterset_fields = ["module", "active"]
    search_fields = ["module", "action", "code", "description"]

    def list(self, request, *args, **kwargs):
        self.check_security_permission("permisos.ver_matriz")
        return super().list(request, *args, **kwargs)

    @action(detail=False, methods=["post"], url_path="seed-defaults")
    def seed_defaults(self, request):
        self.check_security_permission("permisos.editar_matriz")
        seed_default_permissions()
        audit_user_action(request, "permissions.seed_defaults", detail="Permisos base sincronizados")
        return Response({"status": "Permisos base sincronizados"})


class SecurityRoleViewSet(GlobalOrPermissionMixin, viewsets.ModelViewSet):
    queryset = SecurityRole.objects.prefetch_related("role_permissions__permission").all()
    serializer_class = SecurityRoleSerializer
    permission_classes = [IsAuthenticated]
    filterset_fields = ["scope", "active", "editable"]
    search_fields = ["name", "code", "description"]

    def get_queryset(self):
        queryset = super().get_queryset()
        if self._is_global():
            return queryset
        # Admins de empresa solo necesitan ver roles asignables de empresa.
        return queryset.filter(scope=SecurityRole.Scope.COMPANY, active=True)

    permission_by_action = {
        "list": "roles.ver",
        "retrieve": "roles.ver",
        "create": "roles.crear",
        "update": "roles.editar",
        "partial_update": "roles.editar",
        "destroy": "roles.eliminar",
        "assignable": "usuarios.invitar",
        "matrix": "permisos.ver_matriz",
        "role_matrix": "permisos.ver_matriz",
        "update_matrix": "permisos.editar_matriz",
        "reactivate": "roles.editar",
    }

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self.check_security_permission(self.permission_by_action.get(self.action, "roles.ver"))

    def perform_create(self, serializer):
        if not self._is_global():
            self.permission_denied(self.request, message="Solo DATAIA Oil Lab puede crear roles.")
        role = serializer.save()
        audit_user_action(self.request, "roles.create", detail=f"Rol creado: {role.code}", metadata={"role_id": role.id})

    def perform_update(self, serializer):
        if not self._is_global():
            self.permission_denied(self.request, message="Solo DATAIA Oil Lab puede editar roles.")
        role = serializer.save()
        audit_user_action(self.request, "roles.update", detail=f"Rol actualizado: {role.code}", metadata={"role_id": role.id})

    def destroy(self, request, *args, **kwargs):
        if not self._is_global():
            self.permission_denied(request, message="Solo DATAIA Oil Lab puede desactivar roles.")
        role = self.get_object()
        if not role.editable:
            return Response({"detail": "Este rol no es editable."}, status=status.HTTP_400_BAD_REQUEST)
        role.active = False
        role.save(update_fields=["active", "updated_at"])
        audit_user_action(request, "roles.disable", detail=f"Rol desactivado: {role.code}", metadata={"role_id": role.id})
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"], url_path="reactivate")
    def reactivate(self, request, pk=None):
        if not self._is_global():
            self.permission_denied(request, message="Solo DATAIA Oil Lab puede reactivar roles.")
        role = self.get_object()
        role.active = True
        role.save(update_fields=["active", "updated_at"])
        audit_user_action(request, "roles.reactivate", detail=f"Rol reactivado: {role.code}", metadata={"role_id": role.id})
        return Response(self.get_serializer(role).data)

    @action(detail=False, methods=["get"], url_path="assignable")
    def assignable(self, request):
        roles = self.get_queryset().filter(active=True)
        roles = [role for role in roles if is_role_assignable_by(request.user, role)]
        return Response(SecurityRoleSerializer(roles, many=True).data)

    @action(detail=False, methods=["get"], url_path="matrix")
    def matrix(self, request):
        if not self._is_global():
            self.permission_denied(request, message="Solo DATAIA Oil Lab puede ver la matriz global de permisos.")
        roles = SecurityRole.objects.prefetch_related("role_permissions__permission").filter(active=True)
        permissions = SecurityPermission.objects.filter(active=True).order_by("module", "action")
        return Response({
            "roles": SecurityRoleSerializer(roles, many=True).data,
            "permissions": SecurityPermissionSerializer(permissions, many=True).data,
        })

    def role_matrix(self, request, pk=None):
        """Read the effective matrix for one role without relying on a list fallback."""
        if not self._is_global():
            self.permission_denied(request, message="Solo DATAIA Oil Lab puede ver la matriz de permisos.")
        role = self.get_object()
        payload = self.get_serializer(role).data
        payload["permission_codes"] = [item["code"] for item in payload.get("permissions", [])]
        return Response(payload)

    @action(detail=True, methods=["put", "patch"], url_path="matrix")
    def update_matrix(self, request, pk=None):
        if not self._is_global():
            self.permission_denied(request, message="Solo DATAIA Oil Lab puede editar la matriz de permisos.")
        role = self.get_object()
        serializer = self.get_serializer(role, data={"permission_codes": request.data.get("permission_codes", [])}, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        audit_user_action(request, "roles.update_matrix", detail=f"Matriz actualizada: {role.code}", metadata={"role_id": role.id})
        return Response(self.get_serializer(role).data)


class UserCompanyProfileViewSet(GlobalOrPermissionMixin, viewsets.ModelViewSet):
    serializer_class = UserCompanyProfileSerializer
    permission_classes = [IsAuthenticated]
    filterset_fields = ["empresa", "status", "is_company_admin", "role"]
    search_fields = ["user__email", "user__first_name", "user__last_name", "empresa__nombre"]

    def get_queryset(self):
        queryset = UserCompanyProfile.objects.select_related("user", "empresa", "role").all()
        user = self.request.user
        if user.is_superuser or user.role == User.Role.GLOBAL:
            return queryset
        return queryset.filter(empresa=user.empresa)

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        permission = "empresas.ver_usuarios" if self.action in ["list", "retrieve"] else "usuarios.asignar_roles"
        self.check_security_permission(permission)

    def _validate_assignable_role(self, role):
        if role and not is_role_assignable_by(self.request.user, role):
            self.permission_denied(self.request, message="No puede asignar roles DATAIA Oil Lab o internos.")

    def perform_create(self, serializer):
        role = serializer.validated_data.get("role")
        empresa = serializer.validated_data.get("empresa")
        if not self._is_global() and empresa_id_mismatch(self.request.user, empresa):
            self.permission_denied(self.request, message="No puede crear perfiles en otra empresa.")
        self._validate_assignable_role(role)
        profile = serializer.save()
        audit_user_action(self.request, "users.profile_create", target_user=profile.user, empresa=profile.empresa, metadata={"profile_id": profile.id})

    def perform_update(self, serializer):
        role = serializer.validated_data.get("role", getattr(serializer.instance, "role", None))
        empresa = serializer.validated_data.get("empresa", getattr(serializer.instance, "empresa", None))
        if not self._is_global() and empresa_id_mismatch(self.request.user, empresa):
            self.permission_denied(self.request, message="No puede editar perfiles de otra empresa.")
        self._validate_assignable_role(role)
        profile = serializer.save()
        audit_user_action(self.request, "users.profile_update", target_user=profile.user, empresa=profile.empresa, metadata={"profile_id": profile.id})

    def destroy(self, request, *args, **kwargs):
        profile = self.get_object()
        if profile.user_id == request.user.id:
            return Response({"detail": "No puede retirarse a sí mismo de la empresa."}, status=status.HTTP_400_BAD_REQUEST)
        profile.status = UserCompanyProfile.Status.REMOVED
        profile.is_company_admin = False
        profile.blocked_at = None
        profile.block_reason = str(request.data.get("reason") or "Retirado de la empresa.")
        profile.save(update_fields=["status", "is_company_admin", "blocked_at", "block_reason", "updated_at"])
        if profile.user.empresa_id == profile.empresa_id:
            profile.user.is_active = False
            profile.user.is_read_only = True
            profile.user.access_status = User.AccessStatus.DISABLED
            profile.user.save(update_fields=["is_active", "is_read_only", "access_status"])
        audit_user_action(request, "users.profile_remove", target_user=profile.user, empresa=profile.empresa, detail=profile.block_reason, metadata={"profile_id": profile.id})
        return Response(status=status.HTTP_204_NO_CONTENT)


class UserDataScopeCompanyViewSet(GlobalOrPermissionMixin, viewsets.ModelViewSet):
    """Global Oil assigns the explicit company set for restricted internals."""
    queryset = UserDataScopeCompany.objects.select_related("user", "empresa", "assigned_by")
    serializer_class = UserDataScopeCompanySerializer
    permission_classes = [IsAuthenticated]
    filterset_fields = ["user", "empresa"]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not self._is_global():
            self.permission_denied(request, message="Solo DATAIA Oil Lab puede gestionar alcances entre empresas.")

    def perform_create(self, serializer):
        assignment = serializer.save(assigned_by=self.request.user)
        audit_user_action(
            self.request,
            "users.data_scope_company_assigned",
            target_user=assignment.user,
            empresa=assignment.empresa,
            metadata={"assignment_id": assignment.id},
        )

    def perform_destroy(self, instance):
        audit_user_action(
            self.request,
            "users.data_scope_company_removed",
            target_user=instance.user,
            empresa=instance.empresa,
            metadata={"assignment_id": instance.id},
        )
        instance.delete()


class UserInvitationViewSet(GlobalOrPermissionMixin, viewsets.ModelViewSet):
    serializer_class = UserInvitationSerializer
    permission_classes = [IsAuthenticated]
    filterset_fields = ["empresa", "status", "is_company_admin", "role"]
    search_fields = ["email", "empresa__nombre"]

    def get_permissions(self):
        if self.action in ["accept", "validate_invitation"]:
            return [AllowAny()]
        return [IsAuthenticated()]

    def get_queryset(self):
        queryset = UserInvitation.objects.select_related("empresa", "role", "user", "invited_by").all()
        user = self.request.user
        if user.is_superuser or user.role == User.Role.GLOBAL:
            return queryset
        return queryset.filter(empresa=user.empresa)

    def create(self, request, *args, **kwargs):
        self.check_security_permission("usuarios.invitar")
        serializer = UserInviteCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        empresa = serializer.validated_data.get("empresa")
        if self._is_global() and empresa is None:
            return Response({"empresa": ["Este campo es requerido."]}, status=status.HTTP_400_BAD_REQUEST)
        if not self._is_global():
            empresa = request.user.empresa
            if empresa is None:
                return Response({"detail": "Su usuario no tiene empresa asociada."}, status=status.HTTP_400_BAD_REQUEST)
        if not self._is_global() and empresa_id_mismatch(request.user, empresa):
            return Response({"detail": "No puede invitar usuarios a otra empresa."}, status=status.HTTP_403_FORBIDDEN)
        role = serializer.validated_data.get("role")
        transfer_existing = serializer.validated_data.get("transfer_existing", False)
        if transfer_existing and not self._is_global():
            return Response({"detail": "Solo DATAIA Oil Lab puede transferir usuarios entre empresas."}, status=status.HTTP_403_FORBIDDEN)
        if not is_role_assignable_by(request.user, role):
            return Response({"detail": "No puede asignar roles DATAIA Oil Lab o internos."}, status=status.HTTP_403_FORBIDDEN)
        try:
            invitation = create_invitation(
                email=serializer.validated_data["email"],
                empresa=empresa,
                role=role,
                is_company_admin=serializer.validated_data.get("is_company_admin", False),
                invited_by=request.user,
                metadata={
                    "first_name": serializer.validated_data.get("first_name", ""),
                    "last_name": serializer.validated_data.get("last_name", ""),
                },
                allow_company_transfer=transfer_existing,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        delivery_status = (invitation.metadata or {}).get("email_delivery", {}).get("status")
        audit_user_action(request, "users.invite", empresa=empresa, detail=f"Invitacion creada para {invitation.email}; correo: {delivery_status or 'desconocido'}", metadata={"invitation_id": invitation.id, "email_delivery": delivery_status})
        return Response(UserInvitationSerializer(invitation).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], url_path="resend")
    def resend(self, request, pk=None):
        self.check_security_permission("usuarios.reenviar_invitacion")
        old_invitation = self.get_object()
        if not is_role_assignable_by(request.user, old_invitation.role):
            return Response({"detail": "No puede reenviar invitaciones con roles DATAIA Oil Lab o internos."}, status=status.HTTP_403_FORBIDDEN)
        old_invitation.status = UserInvitation.Status.REVOKED
        old_invitation.revoked_at = timezone.now()
        old_invitation.save(update_fields=["status", "revoked_at", "updated_at"])
        invitation = create_invitation(
            email=old_invitation.email,
            empresa=old_invitation.empresa,
            role=old_invitation.role,
            is_company_admin=old_invitation.is_company_admin,
            invited_by=request.user,
            metadata=old_invitation.metadata,
            allow_company_transfer=bool((old_invitation.metadata or {}).get("company_transfer")) and self._is_global(),
        )
        audit_user_action(request, "users.invitation_resend", empresa=invitation.empresa, detail=f"Invitacion reenviada a {invitation.email}", metadata={"old_id": old_invitation.id, "new_id": invitation.id})
        return Response(UserInvitationSerializer(invitation).data)

    @action(detail=True, methods=["post"], url_path="revoke")
    def revoke(self, request, pk=None):
        self.check_security_permission("usuarios.reenviar_invitacion")
        invitation = self.get_object()
        invitation.status = UserInvitation.Status.REVOKED
        invitation.revoked_at = timezone.now()
        invitation.save(update_fields=["status", "revoked_at", "updated_at"])
        audit_user_action(request, "users.invitation_revoke", empresa=invitation.empresa, detail=f"Invitacion revocada: {invitation.email}", metadata={"invitation_id": invitation.id})
        return Response(UserInvitationSerializer(invitation).data)

    def destroy(self, request, *args, **kwargs):
        # Las invitaciones son auditoría: DELETE significa revocar, nunca borrar.
        return self.revoke(request, pk=kwargs.get("pk"))

    @action(detail=False, methods=["post"], url_path="accept", permission_classes=[AllowAny])
    def accept(self, request):
        serializer = UserInvitationAcceptSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            user = accept_invitation(
                token=serializer.validated_data["token"],
                first_name=serializer.validated_data["first_name"],
                last_name=serializer.validated_data["last_name"],
                phone=serializer.validated_data.get("phone", ""),
                avatar=serializer.validated_data.get("avatar"),
                password=serializer.validated_data.get("password", ""),
            )
        except (UserInvitation.DoesNotExist, ValueError) as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        audit_user_action(request, "users.invitation_accept", target_user=user, empresa=user.empresa, detail="Invitacion aceptada")
        return Response(UserSerializer(user).data)

    @action(detail=False, methods=["get"], url_path="validate", permission_classes=[AllowAny])
    def validate_invitation(self, request):
        token = request.query_params.get("token")
        if not token:
            return Response({"detail": "Token requerido."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            invitation = UserInvitation.objects.select_related("empresa", "role").get(token=token)
        except (UserInvitation.DoesNotExist, ValueError):
            return Response({"detail": "La invitacion no existe."}, status=status.HTTP_404_NOT_FOUND)

        if not invitation.is_valid():
            return Response({"detail": "La invitacion no es valida o ya expiro."}, status=status.HTTP_400_BAD_REQUEST)

        return Response({
            "email": invitation.email,
            "empresa": invitation.empresa_id,
            "empresa_nombre": getattr(invitation.empresa, "nombre", ""),
            "role": invitation.role_id,
            "role_name": getattr(invitation.role, "name", ""),
            "is_company_admin": invitation.is_company_admin,
            "expires_at": invitation.expires_at,
            "status": invitation.status,
            "metadata": invitation.metadata or {},
            "requires_password": (invitation.metadata or {}).get(
                "requires_password",
                not (invitation.user and invitation.user.has_usable_password() and invitation.user.password),
            ),
        })


class UserSecurityViewSet(GlobalOrPermissionMixin, viewsets.GenericViewSet):
    queryset = User.objects.select_related("empresa").all()
    serializer_class = UserSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        queryset = super().get_queryset()
        user = self.request.user
        if user.is_superuser or user.role == User.Role.GLOBAL:
            return queryset
        return queryset.filter(empresa=user.empresa)

    @staticmethod
    def _is_historical_traceability_account(target):
        return str(target.block_reason or "").startswith("Cuenta histórica de trazabilidad")

    @action(detail=True, methods=["post"], url_path="block")
    def block(self, request, pk=None):
        self.check_security_permission("usuarios.bloquear")
        target = self.get_object()
        serializer = UserBlockSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if target == request.user:
            return Response({"detail": "No puede bloquear su propia cuenta."}, status=status.HTTP_400_BAD_REQUEST)
        reason = serializer.validated_data.get("reason", "")
        scope = User.BlockScope.GLOBAL if self._is_global() else User.BlockScope.COMPANY
        target.is_active = False
        target.access_status = User.AccessStatus.BLOCKED
        target.blocked_at = timezone.now()
        target.blocked_by = request.user
        target.block_reason = reason
        target.block_scope = scope
        target.save(update_fields=["is_active", "access_status", "blocked_at", "blocked_by", "block_reason", "block_scope"])
        revoke_user_sessions(target)
        profiles = UserCompanyProfile.objects.filter(user=target)
        if not self._is_global():
            profiles = profiles.filter(empresa=request.user.empresa)
        profiles.update(status=UserCompanyProfile.Status.BLOCKED, blocked_at=timezone.now(), block_reason=reason)
        audit_user_action(request, "users.block", target_user=target, detail=reason, metadata={"scope": scope})
        return Response(UserSerializer(target).data)

    @action(detail=True, methods=["post"], url_path="unblock")
    def unblock(self, request, pk=None):
        self.check_security_permission("usuarios.desbloquear")
        target = self.get_object()
        if self._is_historical_traceability_account(target):
            return Response({"detail": "Las cuentas históricas son solo trazabilidad y no se pueden habilitar desde Seguridad."}, status=status.HTTP_400_BAD_REQUEST)
        if target.block_scope == User.BlockScope.GLOBAL and not self._is_global():
            return Response({"detail": "Solo DATAIA Oil Lab puede desbloquear un bloqueo global."}, status=status.HTTP_403_FORBIDDEN)
        target.is_active = True
        target.access_status = User.AccessStatus.ACTIVE
        target.blocked_at = None
        target.blocked_by = None
        target.block_reason = ""
        target.block_scope = User.BlockScope.NONE
        target.save(update_fields=["is_active", "access_status", "blocked_at", "blocked_by", "block_reason", "block_scope"])
        profiles = UserCompanyProfile.objects.filter(user=target)
        if not self._is_global():
            profiles = profiles.filter(empresa=request.user.empresa)
        profiles.update(status=UserCompanyProfile.Status.ACTIVE, blocked_at=None, block_reason="")
        audit_user_action(request, "users.unblock", target_user=target)
        return Response(UserSerializer(target).data)

    @action(detail=True, methods=["post"], url_path="read-only")
    def read_only(self, request, pk=None):
        self.check_security_permission("usuarios.bloquear")
        target = self.get_object()
        target.is_active = True
        target.is_read_only = True
        target.access_status = User.AccessStatus.READ_ONLY
        target.block_scope = User.BlockScope.GLOBAL if self._is_global() else User.BlockScope.COMPANY
        target.save(update_fields=["is_active", "is_read_only", "access_status", "block_scope"])
        profiles = UserCompanyProfile.objects.filter(user=target)
        if not self._is_global():
            profiles = profiles.filter(empresa=request.user.empresa)
        profiles.update(status=UserCompanyProfile.Status.READ_ONLY)
        audit_user_action(request, "users.read_only", target_user=target, metadata={"scope": target.block_scope})
        return Response(UserSerializer(target).data)

    @action(detail=True, methods=["post"], url_path="restore-write")
    def restore_write(self, request, pk=None):
        self.check_security_permission("usuarios.desbloquear")
        target = self.get_object()
        if target.block_scope == User.BlockScope.GLOBAL and not self._is_global():
            return Response({"detail": "Solo DATAIA Oil Lab puede restaurar escritura de un bloqueo global."}, status=status.HTTP_403_FORBIDDEN)
        target.is_read_only = False
        target.access_status = User.AccessStatus.ACTIVE
        target.block_scope = User.BlockScope.NONE
        target.save(update_fields=["is_read_only", "access_status", "block_scope"])
        profiles = UserCompanyProfile.objects.filter(user=target)
        if not self._is_global():
            profiles = profiles.filter(empresa=request.user.empresa)
        profiles.update(status=UserCompanyProfile.Status.ACTIVE)
        audit_user_action(request, "users.restore_write", target_user=target)
        return Response(UserSerializer(target).data)

    @action(detail=True, methods=["post"], url_path="deactivate")
    def deactivate(self, request, pk=None):
        self.check_security_permission("usuarios.eliminar")
        target = self.get_object()
        if target == request.user:
            return Response({"detail": "No puede desactivar su propia cuenta."}, status=status.HTTP_400_BAD_REQUEST)
        reason = str(request.data.get("reason") or "Cuenta desactivada.")
        target.is_active = False
        target.is_read_only = True
        target.access_status = User.AccessStatus.DISABLED
        target.block_reason = reason
        target.blocked_by = request.user
        target.blocked_at = timezone.now()
        target.save(update_fields=["is_active", "is_read_only", "access_status", "block_reason", "blocked_by", "blocked_at"])
        revoke_user_sessions(target)
        profiles = UserCompanyProfile.objects.filter(user=target)
        if not self._is_global():
            profiles = profiles.filter(empresa=request.user.empresa)
        profiles.update(status=UserCompanyProfile.Status.REMOVED, is_company_admin=False, block_reason=reason)
        audit_user_action(request, "users.deactivate", target_user=target, detail=reason)
        return Response(UserSerializer(target).data)

    @action(detail=True, methods=["post"], url_path="reactivate")
    def reactivate(self, request, pk=None):
        self.check_security_permission("usuarios.desbloquear")
        target = self.get_object()
        if self._is_historical_traceability_account(target):
            return Response({"detail": "Las cuentas históricas son solo trazabilidad y no se pueden habilitar desde Seguridad."}, status=status.HTTP_400_BAD_REQUEST)
        if target.empresa_id is None:
            return Response({"detail": "Asigne una empresa antes de reactivar este usuario."}, status=status.HTTP_400_BAD_REQUEST)
        target.is_active = True
        target.is_read_only = False
        target.access_status = User.AccessStatus.ACTIVE
        target.block_reason = ""
        target.blocked_by = None
        target.blocked_at = None
        target.block_scope = User.BlockScope.NONE
        target.save(update_fields=["is_active", "is_read_only", "access_status", "block_reason", "blocked_by", "blocked_at", "block_scope"])
        UserCompanyProfile.objects.filter(user=target, empresa_id=target.empresa_id).update(
            status=UserCompanyProfile.Status.ACTIVE,
            activated_at=timezone.now(),
            blocked_at=None,
            block_reason="",
        )
        audit_user_action(request, "users.reactivate", target_user=target, empresa=target.empresa)
        return Response(UserSerializer(target).data)

    @action(detail=True, methods=["post"], url_path="reinvite")
    def reinvite(self, request, pk=None):
        self.check_security_permission("usuarios.reenviar_invitacion")
        target = self.get_object()
        empresa = target.empresa
        requested_company_id = request.data.get("empresa")
        if requested_company_id and str(requested_company_id) != str(target.empresa_id):
            if not self._is_global():
                return Response({"detail": "Solo DATAIA Oil Lab puede cambiar la empresa."}, status=status.HTTP_403_FORBIDDEN)
            from apps.misc.api.models.companies.index import Empresa
            try:
                empresa = Empresa.objects.get(pk=requested_company_id)
            except Empresa.DoesNotExist:
                return Response({"empresa": ["La empresa no existe."]}, status=status.HTTP_400_BAD_REQUEST)
        if empresa is None:
            return Response(
                {"empresa": ["El usuario no tiene una empresa asignada para reenviar la invitación."]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Reinviting must preserve the existing assignment when the browser
        # does not explicitly send a role.  Previously that omission made an
        # internal Global Oil account fall back to the default COMPANY role,
        # which is invalid for the internal company.
        profile = (
            UserCompanyProfile.objects
            .select_related("role")
            .filter(user=target, empresa=empresa)
            .order_by("-updated_at", "-id")
            .first()
        )
        is_same_company = empresa.id == target.empresa_id
        role_id = request.data.get("role")
        # A reinvitation renews an existing membership. Its role must be the
        # role already assigned to that membership, not an arbitrary/stale
        # value posted by the browser. A requested role is only meaningful
        # when Global Oil is moving the user to another company.
        role = profile.role if is_same_company and profile and profile.role and profile.role.active else None
        if role is None and not is_same_company and role_id:
            role = SecurityRole.objects.filter(pk=role_id, active=True).first()
        if role is None:
            role = SecurityRole.objects.filter(
                legacy_role=target.role,
                active=True,
            ).order_by("id").first()
        if role and not is_role_assignable_by(request.user, role):
            return Response({"detail": "No puede asignar ese rol."}, status=status.HTTP_403_FORBIDDEN)
        try:
            invitation = create_invitation(
                email=target.email,
                empresa=empresa,
                role=role,
                is_company_admin=bool(request.data.get("is_company_admin", getattr(profile, "is_company_admin", False))),
                invited_by=request.user,
                metadata={"first_name": target.first_name, "last_name": target.last_name},
                allow_company_transfer=self._is_global(),
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        audit_user_action(request, "users.reinvite", target_user=target, empresa=empresa, metadata={"invitation_id": invitation.id})
        return Response(UserInvitationSerializer(invitation).data, status=status.HTTP_201_CREATED)


class UserAuditLogViewSet(GlobalOrPermissionMixin, viewsets.ReadOnlyModelViewSet):
    serializer_class = UserAuditLogSerializer
    permission_classes = [IsAuthenticated]
    filterset_fields = ["empresa", "actor", "target_user", "module", "action"]
    search_fields = ["action", "detail", "actor__email", "target_user__email", "empresa__nombre"]

    def get_queryset(self):
        queryset = UserAuditLog.objects.select_related("actor", "target_user", "empresa").all()
        user = self.request.user
        if user.is_superuser or user.role == User.Role.GLOBAL:
            return queryset
        return queryset.filter(Q(empresa=user.empresa) | Q(actor=user) | Q(target_user=user))

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self.check_security_permission("usuarios.ver_auditoria")


def empresa_id_mismatch(user, empresa):
    return getattr(user, "empresa_id", None) != getattr(empresa, "id", None)
