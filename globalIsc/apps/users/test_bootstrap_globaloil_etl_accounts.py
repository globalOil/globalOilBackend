import os
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from apps.misc.api.models.companies.index import Empresa
from apps.users.api.models.index import SecurityRole, SecurityRolePermission, User, UserCompanyProfile


class BootstrapGlobalOilEtlAccountsTests(TestCase):
    @patch.dict(os.environ, {"ETL_BOOTSTRAP_PASSWORD": "Bootstrap-password-123!", "ETL_ACCOUNT_PASSWORD": "Bootstrap-password-123!"})
    def test_global_staff_roles_passwords_and_custom_grants_survive_rerun(self):
        call_command("bootstrap_globaloil_etl_accounts", "--reset-passwords", stdout=StringIO())
        owner = User.objects.get(email="hpayan@globallubricantes.com")
        self.assertTrue(owner.is_superuser)
        self.assertEqual(UserCompanyProfile.objects.get(user=owner).role.code, "admin_global")
        for email, role_code in (("ventas1@globallubricantes.com", "ventas_global"), ("cconformidad@globallubricantes.com", "conformidad_global")):
            user = User.objects.get(email=email)
            self.assertTrue(user.check_password("Bootstrap-password-123!"))
            self.assertFalse(user.is_superuser)
            profile = UserCompanyProfile.objects.get(user=user)
            self.assertTrue(profile.empresa.is_internal)
            self.assertEqual(profile.role.code, role_code)
            self.assertEqual(set(SecurityRolePermission.objects.filter(role=profile.role, allowed=True).values_list('permission__code', flat=True)), {'reportes.ver', 'reportes.ver_dashboard'})
        role = SecurityRole.objects.get(code="ventas_global")
        SecurityRolePermission.objects.filter(role=role, permission__code="reportes.ver").update(allowed=False)
        call_command("bootstrap_globaloil_etl_accounts", stdout=StringIO())
        call_command("synchronize_import_accounts", stdout=StringIO())
        self.assertFalse(SecurityRolePermission.objects.get(role=role, permission__code="reportes.ver").allowed)
        self.assertEqual(UserCompanyProfile.objects.get(user__email="ventas1@globallubricantes.com").role.code, "ventas_global")

    @patch.dict(os.environ, {"ETL_BOOTSTRAP_PASSWORD": "Bootstrap-password-123!"})
    def test_creates_idempotent_access_baseline(self):
        call_command("bootstrap_globaloil_etl_accounts", "--reset-passwords", stdout=StringIO())
        call_command("bootstrap_globaloil_etl_accounts", stdout=StringIO())

        self.assertEqual(Empresa.objects.filter(nombre="Global Oil").count(), 1)
        self.assertEqual(Empresa.objects.filter(nombre="MINEROS ALUVIAL S.A.S.").count(), 1)
        self.assertEqual(User.objects.filter(email__in=[
            "admin@globaloil.local",
            "laboratorista@globaloil.local",
            "admin@minerosaluvial.local",
            "muestras@minerosaluvial.local",
        ]).count(), 4)
        global_admin = User.objects.get(email="admin@globaloil.local")
        self.assertTrue(global_admin.is_superuser)
        self.assertTrue(global_admin.check_password("Bootstrap-password-123!"))
        self.assertTrue(global_admin.empresa.is_internal)
        self.assertEqual(
            UserCompanyProfile.objects.get(user=global_admin).role.code,
            "admin_global",
        )
        mineros = Empresa.objects.get(nombre="MINEROS ALUVIAL S.A.S.")
        self.assertFalse(mineros.is_internal)
        self.assertEqual(
            set(UserCompanyProfile.objects.filter(empresa=mineros).values_list("role__code", flat=True)),
            {"admin_empresa", "empresa_carga_muestras"},
        )
        self.assertEqual(
            UserCompanyProfile.objects.filter(empresa=mineros, is_company_admin=True).count(),
            1,
        )

    @patch.dict(os.environ, {"ETL_BOOTSTRAP_PASSWORD": "Bootstrap-password-123!", "ETL_ACCOUNT_PASSWORD": "Bootstrap-password-123!"})
    def test_restores_orphaned_internal_user_without_replacing_their_role(self):
        internal = User.objects.create_user(email="interno@example.com", password="password", role=User.Role.LABORATORISTA, is_active=True)
        call_command("bootstrap_globaloil_etl_accounts", stdout=StringIO())
        internal.refresh_from_db()
        self.assertEqual(internal.empresa.nombre, "Global Oil")
        profile = UserCompanyProfile.objects.get(user=internal, empresa=internal.empresa)
        self.assertEqual(profile.role.code, "laboratorista")
        call_command("synchronize_import_accounts", stdout=StringIO())
        profile.refresh_from_db()
        self.assertEqual(profile.role.code, "laboratorista")
