from types import SimpleNamespace

import httpx
import pytest

from tradingagents.strategies.data_sources import http_client, request_policy as p
from tradingagents.strategies.data_sources.fetch_errors import SourceFetchError


class Clock:
    def __init__(self):
        self.now, self.waits = 0.0, []
    def __call__(self):
        return self.now
    def sleep(self, delay):
        self.waits.append(delay); self.now += delay


def response(status=200, headers=None):
    return SimpleNamespace(status_code=status, headers=headers or {})


def _maintenance_validator(reply):
    if getattr(reply, "maintenance", False):
        raise SourceFetchError("Provider maintenance response", reason_code="provider_maintenance", http_status=reply.status_code)


@pytest.mark.parametrize("aggregate,expected", [(300, 60), (20, 20)])
def test_sdk_operation_cap_preserves_parent_clock_and_retries(aggregate, expected):
    clock, seen, diags = Clock(), [], []
    with p.provider_budget("openbb", aggregate, clock=clock, sleep=clock.sleep, random_fn=lambda: 0, limits=(), max_attempts=1, diagnostics=diags):
        def sdk():
            seen.append(p.current_provider_deadline("openbb")); clock.now = expected
            raise httpx.ReadTimeout("PRIVATE")
        with pytest.raises(SourceFetchError):
            p.provider_call("openbb", "profile", sdk, maximum_seconds=60)
        assert p.current_provider_deadline("openbb") == aggregate
        if aggregate == expected:
            with pytest.raises(SourceFetchError):
                p.provider_call("openbb", "shorts", lambda: seen.append("late"), maximum_seconds=60)
    assert seen == [expected] and diags[0]["reason_code"] == "timeout" and diags[0]["attempts"] == 1 and "PRIVATE" not in str(diags)

    c2, seen2 = Clock(), []
    with p.provider_budget("openbb", 300, clock=c2, sleep=c2.sleep, random_fn=lambda: 0, limits=(), max_attempts=3):
        def sdk2():
            seen2.append(p.current_provider_deadline("openbb")); c2.now += 40
            raise httpx.ReadTimeout("timeout")
        with pytest.raises(SourceFetchError):
            p.provider_call("openbb", "profile", sdk2, maximum_seconds=60)
    assert seen2 == [60, 60] and c2.waits == [0.5]


def test_http_transient_retry_terminal_status_quota_and_exhausted_deadline(monkeypatch):
    # Transient 503 recovery & secret redaction.
    clock, seen, events = Clock(), [], []
    replies = iter([response(503), response()])
    monkeypatch.setattr(http_client, "httpx_request", lambda m, u, **kw: seen.append(kw) or next(replies))
    with p.provider_budget("edgar", 10, clock=clock, sleep=clock.sleep, random_fn=lambda: 0, limits=(), diagnostics=events):
        assert p.provider_request("edgar", "GET", "https://secret.test?key=private").status_code == 200
    assert len(seen) == 2 and all(0 < item["timeout"] <= 10 for item in seen)
    assert events == [dict(provider="edgar", operation="get", reason_code=None, http_status=200, attempts=2, recovered=True)] and "private" not in str(events)

    # Terminal 4xx attempted once without waits.
    for status in (400, 401, 403, 404):
        c2, calls = Clock(), []
        monkeypatch.setattr(http_client, "httpx_request", lambda m, u, _s=status, **kw: calls.append(kw) or response(_s))
        with p.provider_budget("usaspending", 10, clock=c2, sleep=c2.sleep, limits=()):
            with pytest.raises(SourceFetchError) as exc:
                p.provider_request("usaspending", "POST", "https://secret.test")
        assert exc.value.http_status == status and exc.value.attempts == 1 and len(calls) == 1 and c2.waits == []

    # Retry-After + quota share deadline.
    c3 = Clock()
    r3 = iter([response(429, {"Retry-After": "4"}), response()])
    monkeypatch.setattr(http_client, "httpx_request", lambda *a, **kw: next(r3))
    with p.provider_budget("fred", 10, clock=c3, sleep=c3.sleep, random_fn=lambda: 0, limits=((1, 5),)):
        p.provider_request("fred", "GET", "https://test")
    assert sum(c3.waits) == 5 and p.PROVIDER_LIMITS["fred"] == ((120, 60),)

    # Exhausted deadline never starts a late retry.
    c4, calls4 = Clock(), []
    def _to(*a, **kw):
        calls4.append(kw); c4.now += 2; raise httpx.ReadTimeout("https://private?token=secret")
    monkeypatch.setattr(http_client, "httpx_request", _to)
    with p.provider_budget("test", 2, clock=c4, sleep=c4.sleep, limits=()):
        with pytest.raises(SourceFetchError) as exc4:
            p.provider_request("test", "GET", "https://private?token=secret")
    assert len(calls4) == 1 and exc4.value.reason_code == "timeout" and "secret" not in str(exc4.value)


@pytest.mark.parametrize("elapsed", [1.0, 2.0])
@pytest.mark.parametrize("kind", ["http", "sdk"])
def test_expiry_after_rate_admission_prevents_dispatch(monkeypatch, elapsed, kind):
    clock, calls, events = Clock(), [], []
    orig_slot = p._slot
    monkeypatch.setattr(p, "_slot", lambda b: (orig_slot(b), setattr(clock, "now", elapsed)))
    monkeypatch.setattr(http_client, "httpx_request", lambda *a, **kw: calls.append(kw) or response())
    with p.provider_budget("test", 1.0, clock=clock, sleep=clock.sleep, limits=(), max_attempts=1, diagnostics=events):
        with pytest.raises(SourceFetchError) as caught:
            p.provider_request("test", "GET", "https://offline.test") if kind == "http" else p.provider_call("test", "op", lambda: calls.append(True))
        assert p.current_provider_deadline("test") == 1.0
    assert calls == [] and caught.value.reason_code == "timeout" and caught.value.attempts == 0
    assert events[-1]["reason_code"] == "timeout" and events[-1]["attempts"] == 0


def test_post_admission_timeout_sdk_retries_and_response_ownership(monkeypatch):
    # Positive budget after rate admission keeps remaining timeout.
    clock, calls = Clock(), []
    orig_slot = p._slot
    monkeypatch.setattr(p, "_slot", lambda b: (orig_slot(b), setattr(clock, "now", 0.25)))
    monkeypatch.setattr(http_client, "httpx_request", lambda *a, **kw: calls.append(kw) or response())
    with p.provider_budget("test", 1.0, clock=clock, sleep=clock.sleep, limits=(), max_attempts=1):
        assert p.provider_request("test", "GET", "https://offline.test").status_code == 200 and p.current_provider_deadline("test") == 1.0
    assert calls == [{"timeout": 0.75}]
    monkeypatch.setattr(p, "_slot", orig_slot)

    # SDK retries typed transient httpx errors and preserves partial_data.
    for err in (
        httpx.ConnectError("secret"),
        httpx.ReadTimeout("secret"),
        httpx.HTTPStatusError("secret", request=(req := httpx.Request("GET", "https://private?token=secret")), response=httpx.Response(503, request=req)),
        httpx.TransportError("secret"),
    ):
        c, cnt = Clock(), [0]
        def _call(_e=err, _cnt=cnt):
            _cnt[0] += 1
            if _cnt[0] == 1: raise _e
            return []
        with p.provider_budget("sdk", 10, clock=c, sleep=c.sleep, random_fn=lambda: 0, limits=()):
            assert p.provider_call("sdk", "op", _call) == []
        assert cnt == [2]
    partial = SourceFetchError("partial", reason_code="invalid_response", partial_data={"valid": [1]})
    with p.provider_budget("fred", 20, clock=Clock(), sleep=lambda _: None, limits=()):
        with pytest.raises(SourceFetchError) as exc:
            p.provider_call("fred", "series", lambda: (_ for _ in ()).throw(partial))
    assert exc.value.partial_data == {"valid": [1]}

    # Exhausted error responses closed; caller owns success response.
    closed = []
    errs = [SimpleNamespace(status_code=503, headers={}, close=lambda i=i: closed.append(i)) for i in range(3)]
    monkeypatch.setattr(http_client, "httpx_request", lambda *a, **kw: errs.pop(0))
    with p.provider_budget("alpaca", 10, clock=Clock(), sleep=lambda _: None, limits=()):
        with pytest.raises(SourceFetchError):
            p.provider_request("alpaca", "GET", "https://offline.test")
    assert closed == [0, 1, 2] and p.PROVIDER_LIMITS["alpaca"] == ((200, 60),)

    closed2 = []
    success = SimpleNamespace(status_code=200, headers={}, close=lambda: closed2.append("ok"))
    seq = iter([response(503), success])
    monkeypatch.setattr(http_client, "httpx_request", lambda *a, **kw: next(seq))
    with p.provider_budget("alpaca", 10, clock=Clock(), sleep=lambda _: None, limits=()):
        assert p.provider_request("alpaca", "GET", "https://offline.test") is success
    assert not closed2


def test_response_validators_maintenance_deadline_and_status_precedence(monkeypatch):
    # Semantic maintenance recovers within original budget.
    c1, calls1, closed1, ev1 = Clock(), [], [], []
    maint = SimpleNamespace(status_code=200, headers={"Retry-After": "2"}, maintenance=True, close=lambda: closed1.append("m"))
    ok = SimpleNamespace(status_code=200, headers={}, close=lambda: closed1.append("ok"))
    seq1 = iter([maint, ok])
    monkeypatch.setattr(http_client, "httpx_request", lambda *a, **kw: (calls1.append(kw), next(seq1))[1])
    with p.provider_budget("fred", 5, clock=c1, sleep=c1.sleep, random_fn=lambda: 0, limits=(), diagnostics=ev1):
        assert p.provider_request("fred", "GET", "https://private?key=SECRET", operation="UNRATE", response_validator=_maintenance_validator) is ok
    assert calls1 == [{"timeout": 5}, {"timeout": 3}] and c1.waits == [2] and closed1 == ["m"] and "SECRET" not in str(ev1)
    assert ev1 == [dict(provider="fred", operation="UNRATE", reason_code=None, http_status=200, attempts=2, recovered=True)]

    # Persistent maintenance exhausts attempts; exhausted deadline blocks later operation.
    c2, closed2, ev2 = Clock(), [], []
    reps2 = [SimpleNamespace(status_code=200, headers={}, maintenance=True, close=lambda i=i: closed2.append(i)) for i in range(3)]
    monkeypatch.setattr(http_client, "httpx_request", lambda *a, **kw: reps2.pop(0))
    with p.provider_budget("fred", 10, clock=c2, sleep=c2.sleep, random_fn=lambda: 0, limits=(), diagnostics=ev2):
        with pytest.raises(SourceFetchError) as e2:
            p.provider_request("fred", "GET", "https://offline", operation="UNRATE", response_validator=_maintenance_validator)
    assert (e2.value.reason_code, e2.value.http_status, e2.value.attempts) == ("provider_maintenance", 200, 3) and c2.waits == [0.5, 1] and closed2 == [0, 1, 2]

    c3, calls3, closed3, ev3 = Clock(), [], [], []
    def _m3(*a, **kw):
        calls3.append(kw); c3.now += 0.8
        return SimpleNamespace(status_code=200, headers={"Retry-After": "1"}, maintenance=True, close=lambda: closed3.append(True))
    monkeypatch.setattr(http_client, "httpx_request", _m3)
    with p.provider_budget("fred", 1, clock=c3, sleep=c3.sleep, random_fn=lambda: 0, limits=(), diagnostics=ev3):
        with pytest.raises(SourceFetchError) as first:
            p.provider_request("fred", "GET", "https://offline", operation="UNRATE", response_validator=_maintenance_validator)
        c3.now = 1
        with pytest.raises(SourceFetchError) as later:
            p.provider_request("fred", "GET", "https://offline", operation="PAYEMS", response_validator=_maintenance_validator)
    assert first.value.reason_code == "provider_maintenance" and later.value.reason_code == "timeout" and later.value.attempts == 0
    assert len(calls3) == 1 and closed3 == [True] and [e["reason_code"] for e in ev3] == ["provider_maintenance", "timeout"]

    # Post-deadline validator fails closed; invalid_response is not retried.
    c4, closed4, ev4 = Clock(), [], []
    monkeypatch.setattr(http_client, "httpx_request", lambda *a, **kw: SimpleNamespace(status_code=200, headers={}, close=lambda: closed4.append(True)))
    with p.provider_budget("fred", 1, clock=c4, sleep=c4.sleep, limits=(), diagnostics=ev4):
        with pytest.raises(SourceFetchError) as e4:
            p.provider_request("fred", "GET", "https://offline", response_validator=lambda r: setattr(c4, "now", 1))
    assert e4.value.reason_code == "timeout" and e4.value.attempts == 1 and closed4 == [True]

    c5, closed5, ev5 = Clock(), [], []
    monkeypatch.setattr(http_client, "httpx_request", lambda *a, **kw: SimpleNamespace(status_code=200, headers={}, close=lambda: closed5.append(True)))
    with p.provider_budget("fred", 10, clock=c5, sleep=c5.sleep, limits=(), diagnostics=ev5):
        with pytest.raises(SourceFetchError) as e5:
            p.provider_request("fred", "GET", "https://offline", response_validator=lambda r: (_ for _ in ()).throw(SourceFetchError("Invalid", reason_code="invalid_response")))
    assert e5.value.reason_code == "invalid_response" and e5.value.attempts == 1 and c5.waits == [] and closed5 == [True]

    # Validator never overrides HTTP status policy; non-callable rejected before dispatch.
    for status, returned in ((404, (404,)), (401, ())):
        validated, rep = [], response(status)
        monkeypatch.setattr(http_client, "httpx_request", lambda *a, _r=rep, **kw: _r)
        with p.provider_budget("fred", 10, clock=Clock(), sleep=lambda _: None, limits=()):
            if returned:
                assert p.provider_request("fred", "GET", "https://offline", return_statuses=returned, response_validator=validated.append) is rep
            else:
                with pytest.raises(SourceFetchError) as ce:
                    p.provider_request("fred", "GET", "https://offline", response_validator=validated.append)
                assert ce.value.reason_code == "http_error"
        assert validated == []

    dispatched = []
    monkeypatch.setattr(http_client, "httpx_request", lambda *a, **kw: dispatched.append(True))
    for bad in (False, "invalid", 1):
        with pytest.raises(ValueError, match="response validator"):
            p.provider_request("fred", "GET", "https://offline", response_validator=bad)
    assert dispatched == []
