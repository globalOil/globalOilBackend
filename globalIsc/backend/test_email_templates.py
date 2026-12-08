from django.test import SimpleTestCase, override_settings

from backend.email_templates import transactional_email_html


class TransactionalEmailTests(SimpleTestCase):
    @override_settings(REPORT_BRAND="globaloil")
    def test_html_escapes_message_and_contains_action(self):
        html = transactional_email_html("Invitación", "Hola <cliente>", "https://example.com/activate?a=1&b=2", "Activar")
        self.assertIn("Global Oil", html)
        self.assertIn("&lt;cliente&gt;", html)
        self.assertIn("https://example.com/activate?a=1&amp;b=2", html)
        self.assertNotIn("Hola <cliente>", html)

    @override_settings(REPORT_BRAND="dataia")
    def test_dataia_brand_is_preserved(self):
        self.assertIn("DATAIA Oil Lab", transactional_email_html("Cuenta", "Activa"))

    def test_action_url_only_appears_in_button_destination(self):
        url = "https://example.com/confirm?token=secret"
        html = transactional_email_html("Confirmar", f"Confirme en el enlace:\n{url}", url, "Confirmar")
        self.assertEqual(html.count(url), 1)
        self.assertIn(f'href="{url}"', html)
        self.assertIn("el botón de abajo", html)
