"""Optional Microsoft Graph mail backend for unattended OAuth 2 delivery."""
import base64
from urllib.parse import quote

import requests
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.mail.backends.base import BaseEmailBackend


class EmailBackend(BaseEmailBackend):
    def send_messages(self, email_messages):
        if not email_messages:
            return 0
        tenant = settings.MICROSOFT_MAIL_TENANT_ID
        client = settings.MICROSOFT_MAIL_CLIENT_ID
        secret = settings.MICROSOFT_MAIL_CLIENT_SECRET
        mailbox = settings.MICROSOFT_MAIL_MAILBOX
        if not all((tenant, client, secret, mailbox)):
            if self.fail_silently:
                return 0
            raise ImproperlyConfigured("Microsoft Graph mail credentials and mailbox must be configured.")
        try:
            token_response = requests.post(
                f"https://login.microsoftonline.com/{quote(tenant, safe='')}/oauth2/v2.0/token",
                data={"client_id": client, "client_secret": secret,
                      "scope": "https://graph.microsoft.com/.default", "grant_type": "client_credentials"},
                timeout=settings.EMAIL_TIMEOUT,
            )
            token_response.raise_for_status()
            token = token_response.json()["access_token"]
        except (requests.RequestException, ValueError, KeyError):
            if self.fail_silently:
                return 0
            raise

        sent = 0
        for email in email_messages:
            if not email.recipients():
                continue
            try:
                message = email.message()
                if email.bcc:
                    message["Bcc"] = ", ".join(email.bcc)
                response = requests.post(
                    f"https://graph.microsoft.com/v1.0/users/{quote(mailbox, safe='')}/sendMail",
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "text/plain"},
                    data=base64.b64encode(message.as_bytes()),
                    timeout=settings.EMAIL_TIMEOUT,
                )
                response.raise_for_status()
                sent += 1
            except (requests.RequestException, ValueError):
                if not self.fail_silently:
                    raise
        return sent
