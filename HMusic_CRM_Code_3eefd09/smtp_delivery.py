"""SMTP outcome tracking: never retry a potentially accepted DATA transaction."""
import json
import smtplib


class DeliveryError(Exception):
    def __init__(self, state, detail):
        self.state, self.detail = state, detail
        super().__init__(detail)


def error_detail(exc, stage, secrets=()):
    def clean(value):
        value = value.decode('utf-8', 'replace') if isinstance(value, bytes) else str(value)
        for secret in secrets:
            if secret:
                value = value.replace(secret, '[redacted]')
        return value[:2000]
    data = {'stage': stage, 'exception': type(exc).__name__, 'error': clean(exc)}
    if hasattr(exc, 'smtp_code'):
        data.update(smtp_code=exc.smtp_code, smtp_error=clean(exc.smtp_error))
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        data['recipients'] = {clean(k): {'code': v[0], 'response': clean(v[1])}
                              for k, v in exc.recipients.items()}
    return json.dumps(data, ensure_ascii=False)


def send_smtp_message(message, host, port, user, password, security, smtp_module=smtplib):
    server = None
    stage = 'connect'
    try:
        cls = smtp_module.SMTP_SSL if security == 'ssl' else smtp_module.SMTP
        server = cls(host, port, timeout=30)
        if security == 'starttls':
            stage = 'starttls'
            server.ehlo(); server.starttls(); server.ehlo()
        stage = 'login'
        server.login(user, password)
        stage = 'send_message'
        refused = server.send_message(message)
        if refused:
            raise smtplib.SMTPRecipientsRefused(refused)
    except Exception as exc:
        definite = stage != 'send_message' or isinstance(exc, (smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused))
        raise DeliveryError('failed' if definite else 'unconfirmed', error_detail(exc, stage, (password,))) from exc
    finally:
        if server is not None:
            # QUIT failure after accepted DATA cannot undo acceptance.
            try:
                server.quit()
            except Exception:
                try:
                    server.close()
                except Exception:
                    pass
    return True, 'Email accepted by SMTP (' + security + '); inbox delivery unverified.'
