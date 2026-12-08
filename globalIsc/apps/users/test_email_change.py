from urllib.parse import parse_qs, urlparse
from unittest.mock import patch

from django.core import mail
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.users.api.models.index import User, UserAuditLog


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", FRONTEND_URL="http://localhost:3000/")
class EmailChangeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="old@example.com", password="Strong-password-123!", is_active=True, email_verified=True)
        self.other = User.objects.create_user(email="other@example.com", password="Other-password-123!", is_active=True, email_verified=True)
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def request_change(self, **kwargs):
        return self.client.post("/api/users/email-change/request/", kwargs, format="json")

    def test_owner_confirms_new_address_once_and_invalidates_sessions(self):
        response = self.request_change(email="new@example.com", password="Strong-password-123!")
        self.assertEqual(response.status_code, 200, response.data)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "old@example.com")
        self.assertEqual(mail.outbox[0].to, ["new@example.com"])
        url = next(line for line in mail.outbox[0].body.splitlines() if line.startswith("http"))
        token = parse_qs(urlparse(url).query)["token"][0]
        previous_epoch = self.user.session_epoch
        self.client.force_authenticate(user=None)
        confirmed = self.client.post("/api/users/email-change/confirm/", {"token": token}, format="json")
        self.assertEqual(confirmed.status_code, 200, confirmed.data)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "new@example.com")
        self.assertGreater(self.user.session_epoch, previous_epoch)
        self.assertEqual(self.client.post("/api/users/email-change/confirm/", {"token": token}, format="json").status_code, 400)
        self.assertTrue(UserAuditLog.objects.filter(action="users.email_changed", target_user=self.user).exists())

    def test_permissions_password_and_duplicate_email(self):
        self.assertEqual(self.request_change(email="new@example.com", password="incorrect").status_code, 400)
        self.assertEqual(self.request_change(usuario=self.other.pk, email="new@example.com").status_code, 403)
        self.assertEqual(self.request_change(email="OTHER@example.com", password="Strong-password-123!").status_code, 400)
        self.assertFalse(getattr(mail, "outbox", []))

    def test_global_can_initiate_for_another_user(self):
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        response = self.request_change(usuario=self.other.pk, email="new-other@example.com")
        self.assertEqual(response.status_code, 200, response.data)
        self.other.refresh_from_db()
        self.assertEqual(self.other.email, "other@example.com")
        self.assertEqual(mail.outbox[0].to, ["new-other@example.com"])

    def test_invalid_confirmation_and_delivery_failure_do_not_change_account(self):
        self.assertEqual(self.client.post("/api/users/email-change/confirm/", {"token": "invalid"}, format="json").status_code, 400)
        with patch("apps.users.api.views.email_change.send_mail", side_effect=OSError("offline")):
            response = self.request_change(email="new@example.com", password="Strong-password-123!")
        self.assertEqual(response.status_code, 502)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "old@example.com")

    def test_confirmation_fails_if_account_changed_after_request(self):
        self.assertEqual(self.request_change(email="new@example.com", password="Strong-password-123!").status_code, 200)
        url = next(line for line in mail.outbox[0].body.splitlines() if line.startswith("http"))
        token = parse_qs(urlparse(url).query)["token"][0]
        self.user.session_epoch += 1
        self.user.save(update_fields=["session_epoch"])
        response = self.client.post("/api/users/email-change/confirm/", {"token": token}, format="json")
        self.assertEqual(response.status_code, 400)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "old@example.com")
