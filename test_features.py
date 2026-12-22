from tests.helpers import ADMIN, client, fund, login, make_user, pair, pay
from upi import notify


class Push:
    def __init__(self):
        self.sent = []

    def send(self, token, title, body):
        self.sent.append((token, title))


class BrokenPush:
    def send(self, token, title, body):
        raise RuntimeError("push service unreachable")


def test_ledger_check_needs_the_admin_token():
    assert client.get("/ledger/check").status_code == 401
    assert client.get("/ledger/check", headers={"X-Admin-Token": "wrong"}).status_code == 401
    assert client.get("/ledger/check", headers=ADMIN).status_code == 200


def test_ledger_check_stays_closed_without_a_configured_admin_token(monkeypatch):
    monkeypatch.delenv("ADMIN_TOKEN")
    assert client.get("/ledger/check", headers=ADMIN).status_code == 401


def test_qr_carries_payee_and_amount():
    vpa = make_user("alice", "demobank", "9000000001")
    body = client.get("/qr", params={"amount_paise": 25000}, headers=login(vpa)).json()
    assert body["uri"].startswith("upi://pay?")
    assert "pa=alice%40demobank" in body["uri"] and "am=250.00" in body["uri"]
    assert body["svg"].lstrip().startswith("<svg")


def test_qr_without_amount_leaves_it_open():
    vpa = make_user("alice", "demobank", "9000000001")
    body = client.get("/qr", headers=login(vpa)).json()
    assert "am=" not in body["uri"]


def test_payment_pushes_to_both_sides(monkeypatch):
    push = Push()
    monkeypatch.setattr(notify, "notifier", push)
    a, b = pair()
    fund(a, 1000)
    assert client.post("/devices", json={"token": "token-alice-0001"}, headers=login(a)).status_code == 201
    assert client.post("/devices", json={"token": "token-bob-000002"}, headers=login(b)).status_code == 201
    assert pay(a, b, 100).status_code == 200
    assert set(push.sent) == {("token-alice-0001", "Payment sent"), ("token-bob-000002", "Payment received")}


def test_a_failed_push_does_not_fail_the_payment(monkeypatch):
    monkeypatch.setattr(notify, "notifier", BrokenPush())
    a, b = pair()
    fund(a, 1000)
    client.post("/devices", json={"token": "token-bob-000002"}, headers=login(b))
    r = pay(a, b, 100)
    assert r.status_code == 200 and r.json()["status"] == "SUCCESS"


def test_frontend_is_served_at_root():
    r = client.get("/")
    assert r.status_code == 200 and "moneyledger" in r.text
