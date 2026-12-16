"""Mailversand über SMTP (STARTTLS oder SSL). Zugangsdaten nur aus Umgebungsvariablen."""

from __future__ import annotations

import logging
import smtplib
import ssl
from email.message import EmailMessage

from rmv_monitor.config import MailConfig

log = logging.getLogger(__name__)


def send_mail(cfg: MailConfig, subject: str, body: str) -> None:
    if not cfg.configured:
        raise RuntimeError("Mailversand nicht eingerichtet (SMTP_HOST, MAIL_FROM, MAIL_TO fehlen)")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg.sender
    msg["To"] = ", ".join(cfg.recipients)
    msg.set_content(body)
    context = ssl.create_default_context()
    smtp: smtplib.SMTP
    if cfg.port == 465:
        smtp = smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=30, context=context)
    else:
        smtp = smtplib.SMTP(cfg.host, cfg.port, timeout=30)
    with smtp:
        if cfg.port != 465 and cfg.starttls:
            smtp.starttls(context=context)
        if cfg.user:
            smtp.login(cfg.user, cfg.password)
        smtp.send_message(msg)
    log.info("Mail gesendet an %d Empfänger: %s", len(cfg.recipients), subject)
