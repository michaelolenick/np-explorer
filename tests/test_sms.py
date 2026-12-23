import httpx

from app import sms


def test_normalize():
    assert sms.normalize("(555) 234-5678") == "+15552345678"
    assert sms.normalize("1-555-234-5678") == "+15552345678"
    assert sms.normalize("+44 20 7946 0958") == "+442079460958"
    for bad in ("", "12345", "call me", "055-234-5678"):
        assert sms.normalize(bad) is None


def test_send(monkeypatch):
    calls = []

    def post(url, **kw):
        calls.append((url, kw))
        return httpx.Response(201, json={"sid": "SM1"})

    monkeypatch.setattr(httpx, "post", post)
    for k, v in (("TWILIO_ACCOUNT_SID", "AC1"), ("TWILIO_AUTH_TOKEN", "t"), ("TWILIO_PHONE_NUMBER", "+18005550100")):
        monkeypatch.setenv(k, v)
    assert sms.send("555-234-5678", "hi") == "SM1"
    assert calls[0][1]["data"] == {"To": "+15552345678", "From": "+18005550100", "Body": "hi"}
    monkeypatch.setattr(httpx, "post", lambda url, **kw: httpx.Response(400, json={"code": 21211}))
    assert sms.send("555-234-5678", "hi") is None
    monkeypatch.delenv("TWILIO_AUTH_TOKEN")
    assert sms.send("555-234-5678", "hi") is None and len(calls) == 1
