import base64
from unittest.mock import Mock, patch

from django.core.mail import EmailMessage
from django.test import SimpleTestCase, override_settings

from backend.graph_email import EmailBackend


@override_settings(MICROSOFT_MAIL_TENANT_ID="tenant", MICROSOFT_MAIL_CLIENT_ID="client",
                   MICROSOFT_MAIL_CLIENT_SECRET="secret", MICROSOFT_MAIL_MAILBOX="muestras@example.com",
                   EMAIL_TIMEOUT=10)
class GraphEmailTests(SimpleTestCase):
    @patch("backend.graph_email.requests.post")
    def test_sends_mime_and_bcc_using_access_token(self, post):
        token_response = Mock()
        token_response.json.return_value = {"access_token": "access-token"}
        post.side_effect = [token_response, Mock()]
        message = EmailMessage("Asunto", "Contenido", "muestras@example.com", ["to@example.com"], bcc=["hidden@example.com"])
        message.attach("informe.txt", "resultado", "text/plain")
        self.assertEqual(EmailBackend().send_messages([message]), 1)
        sent = post.call_args_list[1]
        self.assertIn("/users/muestras%40example.com/sendMail", sent.args[0])
        self.assertEqual(sent.kwargs["headers"]["Authorization"], "Bearer access-token")
        mime = base64.b64decode(sent.kwargs["data"])
        self.assertIn(b"hidden@example.com", mime)
        self.assertIn(b"informe.txt", mime)
