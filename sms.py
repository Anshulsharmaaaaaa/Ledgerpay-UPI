"""SMS for login codes.

Console mode (the default) only logs the code. That is fine on a laptop and wrong
in production. Set TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN and TWILIO_FROM to send
real texts. Numbers are treated as Indian mobile numbers (+91).
"""
import logging
import os

import httpx

log = logging.getLogger("moneyledger.sms")


class ConsoleSms:
    def send(self, phone: str, text: str) -> None:
        log.warning("console SMS to %s: %s", phone, text)


class TwilioSms:
    def __init__(self, account_sid: str, auth_token: str, sender: str):
        self.account_sid, self.auth_token, self.sender = account_sid, auth_token, sender

    def send(self, phone: str, text: str) -> None:
        url = f"https://api.twilio.com/2010-04-01/Accounts/{self.account_sid}/Messages.json"
        r = httpx.post(url, auth=(self.account_sid, self.auth_token),
                       data={"To": f"+91{phone}", "From": self.sender, "Body": text}, timeout=10)
        r.raise_for_status()


def default_sender():
    sid = os.environ.get("TWILIO_ACCOUNT_SID")
    if sid:
        return TwilioSms(sid, os.environ["TWILIO_AUTH_TOKEN"], os.environ["TWILIO_FROM"])
    return ConsoleSms()
