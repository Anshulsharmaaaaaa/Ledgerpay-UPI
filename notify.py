"""Push notifications through Firebase Cloud Messaging (HTTP v1).

Set FCM_PROJECT_ID and GOOGLE_APPLICATION_CREDENTIALS (path to a service-account
JSON file) to send real pushes. Without them, pushes are only logged. A failed
push never fails the payment that triggered it.
"""
import logging
import os

import requests
from sqlalchemy import ForeignKey, String, select
from sqlalchemy.orm import Mapped, mapped_column

from .core import Base

log = logging.getLogger("moneyledger.push")
FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"


class DeviceToken(Base):
    __tablename__ = "device_tokens"
    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    token: Mapped[str] = mapped_column(String(300), unique=True)


class LogNotifier:
    def send(self, token: str, title: str, body: str) -> None:
        log.info("push not sent (FCM not configured) to %s...: %s: %s", token[:12], title, body)


class FcmNotifier:
    def __init__(self, project_id: str, credentials_path: str):
        from google.auth.transport.requests import Request
        from google.oauth2 import service_account
        self._creds = service_account.Credentials.from_service_account_file(
            credentials_path, scopes=[FCM_SCOPE])
        self._request = Request()
        self._url = f"https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"

    def send(self, token: str, title: str, body: str) -> None:
        if not self._creds.valid:
            self._creds.refresh(self._request)
        r = requests.post(self._url, headers={"Authorization": f"Bearer {self._creds.token}"},
                          json={"message": {"token": token, "notification": {"title": title, "body": body}}},
                          timeout=10)
        r.raise_for_status()


def _choose():
    project = os.environ.get("FCM_PROJECT_ID")
    creds = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    return FcmNotifier(project, creds) if project and creds else LogNotifier()


notifier = _choose()


def register_device(db, account_id: int, token: str) -> None:
    device = db.scalar(select(DeviceToken).where(DeviceToken.token == token))
    if device is None:
        db.add(DeviceToken(account_id=account_id, token=token))
    else:
        device.account_id = account_id
    db.commit()


def notify_account(db, account_id: int, title: str, body: str) -> None:
    for token in db.scalars(select(DeviceToken.token).where(DeviceToken.account_id == account_id)).all():
        try:
            notifier.send(token, title, body)
        except Exception:  # a failed push must never undo or fail the payment
            log.exception("push failed for account %s", account_id)
