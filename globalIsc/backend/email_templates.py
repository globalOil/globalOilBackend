"""Accessible HTML presentation for transactional mail, with a plain-text counterpart."""
from django.conf import settings
from django.template.defaultfilters import linebreaksbr
from django.utils.html import format_html


def brand_name():
    return "DATAIA Oil Lab" if settings.REPORT_BRAND == "dataia" else "Global Oil"


def transactional_email_html(title, message, action_url=None, action_label="Abrir plataforma"):
    # The plain-text email retains its URL; the HTML version presents the same
    # destination through the action button instead of repeating a long link.
    display_message = message.replace(action_url, "el botón de abajo") if action_url else message
    button = format_html(
        '<p style="margin:24px 0"><a href="{}" style="background:#c91e28;color:#fff;'
        'padding:12px 20px;border-radius:6px;text-decoration:none;font-weight:700">{}</a></p>',
        action_url, action_label,
    ) if action_url else ""
    return format_html(
        '<!doctype html><html lang="es"><body style="margin:0;background:#f2f3f5;'
        'font-family:Arial,sans-serif;color:#20242a"><div style="max-width:620px;margin:24px auto;'
        'background:#fff;border-radius:8px;overflow:hidden"><div style="background:#15191e;'
        'color:#fff;padding:20px 28px;border-bottom:4px solid #c91e28;font-weight:700">{}</div>'
        '<div style="padding:28px;line-height:1.6"><h1 style="font-size:22px;margin:0 0 18px">{}</h1>'
        '<p>{}</p>{}</div></div></body></html>',
        brand_name(), title, linebreaksbr(display_message), button,
    )
