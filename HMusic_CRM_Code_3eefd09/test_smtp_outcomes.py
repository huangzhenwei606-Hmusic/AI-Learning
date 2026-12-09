import smtplib
import unittest
from email.message import EmailMessage
from types import SimpleNamespace
from smtp_delivery import send_smtp_message, DeliveryError, error_detail

class OutcomesTest(unittest.TestCase):
    def send(self, failure=None, stage='send', quit_failure=False):
        class Server:
            def __init__(self,*a,**k):
                if stage=='connect' and failure: raise failure
            def login(self,*a):
                if stage=='login' and failure: raise failure
            def send_message(self,*a):
                if stage=='send' and failure: raise failure
                return {}
            def quit(self):
                if quit_failure: raise smtplib.SMTPServerDisconnected('QUIT failed')
            def close(self): pass
        return send_smtp_message(EmailMessage(),'host',465,'user','secret','ssl',SimpleNamespace(SMTP_SSL=Server))
    def test_accepted_data_survives_quit_disconnect(self):
        self.assertTrue(self.send(quit_failure=True)[0])
    def test_recipient_rejection_is_definite_and_preserves_real_error(self):
        with self.assertRaises(DeliveryError) as caught:
            self.send(smtplib.SMTPRecipientsRefused({'a@test.com':(452,b'4.2.2 limit exceeded')}))
        self.assertEqual(caught.exception.state,'failed')
        self.assertIn('452',caught.exception.detail)
        self.assertIn('limit exceeded',caught.exception.detail)
    def test_data_timeout_is_unknown(self):
        with self.assertRaises(DeliveryError) as caught: self.send(TimeoutError('DATA timed out'))
        self.assertEqual(caught.exception.state,'unconfirmed')
    def test_connect_failure_is_definite(self):
        with self.assertRaises(DeliveryError) as caught: self.send(TimeoutError('connect timed out'),stage='connect')
        self.assertEqual(caught.exception.state,'failed')
    def test_data_rejection_is_definite(self):
        with self.assertRaises(DeliveryError) as caught: self.send(smtplib.SMTPDataError(550,b'5.7.1 rejected'))
        self.assertEqual(caught.exception.state,'failed')
    def test_password_is_never_recorded(self):
        self.assertNotIn('password',error_detail(RuntimeError('password'), 'login',('password',)))
