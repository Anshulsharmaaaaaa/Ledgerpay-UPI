from datetime import timedelta

from tests.helpers import SMS, client, login, make_user
from upi import core

PHONE = "9000000001"


def request_code(phone):
    return client.post("/auth/otp/request", json={"phone": phone})


def verify(phone, code):
    return client.post("/auth/otp/verify", json={"phone": phone, "code": code})


def test_code_is_sent_to_a_registered_number():
    make_user("alice", "demobank", PHONE)
    assert request_code(PHONE).status_code == 202
    assert len(SMS.sent) == 1 and len(SMS.last_code()) == 6


def test_unknown_number_gets_the_same_answer_and_no_sms():
    make_user("alice", "demobank", PHONE)
    known = request_code(PHONE).json()
    unknown = request_code("9555555555").json()
    assert known == unknown
    assert len(SMS.sent) == 1


def test_wrong_code_then_right_code_still_works():
    make_user("alice", "demobank", PHONE)
    request_code(PHONE)
    right = SMS.last_code()
    wrong = "000000" if right != "000000" else "111111"
    assert verify(PHONE, wrong).status_code == 400
    assert verify(PHONE, right).status_code == 200


def test_five_wrong_tries_lock_the_code():
    make_user("alice", "demobank", PHONE)
    request_code(PHONE)
    right = SMS.last_code()
    wrong = "000000" if right != "000000" else "111111"
    for _ in range(5):
        assert verify(PHONE, wrong).status_code == 400
    assert verify(PHONE, right).status_code == 400


def test_code_works_only_once():
    make_user("alice", "demobank", PHONE)
    request_code(PHONE)
    right = SMS.last_code()
    assert verify(PHONE, right).status_code == 200
    assert verify(PHONE, right).status_code == 400


def test_code_expires(monkeypatch):
    make_user("alice", "demobank", PHONE)
    request_code(PHONE)
    right = SMS.last_code()
    later = core.now() + timedelta(minutes=6)
    monkeypatch.setattr(core, "now", lambda: later)
    assert verify(PHONE, right).status_code == 400


def test_code_requests_are_capped_per_hour():
    make_user("alice", "demobank", PHONE)
    for _ in range(5):
        assert request_code(PHONE).status_code == 202
    assert len(SMS.sent) == 3


def test_money_endpoints_need_a_session():
    assert client.get("/me").status_code == 401
    assert client.get("/me", headers={"Authorization": "Bearer not-a-real-token"}).status_code == 401
    assert client.get("/history").status_code == 401
    body = {"pin": "1234", "payee_vpa": "bob@alphabank", "amount_paise": 100}
    assert client.post("/pay", json=body).status_code == 401


def test_logout_ends_the_session():
    vpa = make_user("alice", "demobank", PHONE)
    headers = login(vpa)
    assert client.get("/me", headers=headers).status_code == 200
    client.post("/auth/logout", headers=headers)
    assert client.get("/me", headers=headers).status_code == 401
