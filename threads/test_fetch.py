"""Threads transport egress (2026-11-11): calls leave from the server's own
IP; a refused thread steps to the gateway exit (config.THREADS_FALLBACK_EXIT),
and only when that is refused too to the residential exit
(config.THREADS_FALLBACK_PROXY_COUNTRY). Offline, no network.

    python -m pytest threads/test_fetch.py -q
"""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402
from threads import fetch as F  # noqa: E402
from scraper_utils.testing import hosted_only

RESI = "http://resi-us:1"
QUERY = "BarcelonaUsernameHovercardImplDirectQuery"
PAGE = "<html><body>post</body></html>"


class Resp:
    def __init__(self, status, text, url=None):
        self.status_code, self.text, self.url, self.headers = status, text, url, {}


class Jar(dict):
    def set(self, name, value, domain=None):
        self[name] = (value, domain)


class Session:
    """What egress.new_session() hands out, answering per exit from `plan`
    (exit -> a status, or an exception to raise)."""

    def __init__(self, exit, plan, seen):
        self.exit, self.plan, self.seen, self.cookies = exit, plan, seen, Jar()

    def _answer(self, url, ok):
        self.seen.append(self.exit)
        answer = self.plan[self.exit]
        answer = answer.pop(0) if isinstance(answer, list) else answer
        if isinstance(answer, Exception):
            raise answer
        return Resp(answer, ok if answer == 200 else "<html>refused</html>", url)

    def post(self, url, data=None, headers=None, **kwargs):
        assert headers["x-csrftoken"] == self._th_csrf == self.cookies["csrftoken"][0]
        assert self.cookies["csrftoken"][1] == ".threads.com" and data["lsd"] == self._th_lsd
        return self._answer(url, '{"data": {"user": {"username": "zuck"}}}')

    def get(self, url, **kwargs):
        return self._answer(url, PAGE)

    def close(self):
        pass


@pytest.fixture
def ladder(monkeypatch):
    """(plan, seen): the exits' answers and the exit of every request sent."""
    plan, seen = {}, []
    for name, value in (("proxy_until", 0), ("step", 0), ("past_gateway", False), ("session", None)):
        monkeypatch.setattr(F._local, name, value, raising=False)
    monkeypatch.setattr(F.egress, "new_session", lambda exit=None, impersonate=None: Session(exit, plan, seen))
    monkeypatch.setattr(F.time, "sleep", lambda s: None)
    monkeypatch.setattr(config, "residential_proxy", lambda c, states=None: f"http://resi-{c}:1")
    monkeypatch.setattr(config, "MAX_RETRIES", 3)
    monkeypatch.setattr(config, "THREADS_PROXY_COUNTRY", None)
    monkeypatch.setattr(config, "THREADS_FALLBACK_EXIT", "gateway")
    monkeypatch.setattr(config, "THREADS_FALLBACK_PROXY_COUNTRY", "us")
    return plan, seen


def user():
    return F.graphql(QUERY, username="zuck")["user"]["username"]


@hosted_only
def test_default_is_own_ip_then_the_gateway_then_residential():
    assert config.THREADS_PROXY_COUNTRY is None
    assert config.THREADS_FALLBACK_EXIT == "gateway"
    assert config.THREADS_FALLBACK_PROXY_COUNTRY == "us"


@hosted_only
def test_fallback_steps(ladder, monkeypatch):
    assert config.threads_proxy() is None
    assert [config.threads_fallback_proxy(step) for step in (1, 2, 3)] == ["gateway", RESI, None]
    monkeypatch.setattr(config, "THREADS_FALLBACK_EXIT", None)         # the ladder before the gateway
    assert [config.threads_fallback_proxy(step) for step in (1, 2)] == [RESI, None]
    assert config.threads_fallback_proxy() == RESI
    monkeypatch.setattr(config, "THREADS_FALLBACK_PROXY_COUNTRY", None)
    assert config.threads_fallback_proxy() is None
    monkeypatch.setattr(config, "THREADS_FALLBACK_EXIT", "gateway")
    assert [config.threads_fallback_proxy(step) for step in (1, 2)] == ["gateway", None]


@hosted_only
def test_a_refused_own_ip_costs_gateway_requests_not_residential(ladder):
    plan, seen = ladder
    plan.update({None: 403, "gateway": 200})
    assert user() == "zuck"
    assert seen == [None, "gateway"]
    assert user() == "zuck"                                 # the thread stays on the gateway for the cooldown
    assert F.get_page("/@zuck/post/abc", label="post")[0] == PAGE
    assert seen == [None, "gateway", "gateway", "gateway"]
    F._local.proxy_until = time.time() - 1                  # cooldown over: the own IP again
    plan[None] = 200
    user()
    assert seen[-1] is None


@hosted_only
def test_a_refused_gateway_steps_on_to_residential_and_stays(ladder):
    plan, seen = ladder
    plan.update({None: 429, "gateway": 403, RESI: 200})
    assert user() == "zuck"
    assert seen == [None, "gateway", RESI]
    user()
    assert seen == [None, "gateway", RESI, RESI]
    plan[RESI] = [403, 200]                                 # refused on the last step: a fresh exit of that step
    user()
    assert seen[-2:] == [RESI, RESI] and F._step() == 2


@hosted_only
def test_last_retry_of_a_call_the_gateway_keeps_failing_rides_residential(ladder):
    plan, seen = ladder
    plan.update({None: 403, "gateway": 200, RESI: 200})
    user()                                                  # the thread is on the gateway step now
    del seen[:]
    plan["gateway"] = [RuntimeError("GatewayError: gateway 504"), 502, 200]
    assert user() == "zuck"
    assert seen == ["gateway", "gateway", RESI]
    assert user() == "zuck"                                 # for that call only: no cooldown on the paid exit
    assert seen == ["gateway", "gateway", RESI, "gateway"]
    assert F._step() == 1
    # a refusal of that borrowed residential exit is no verdict on the gateway: the thread stays on it
    del seen[:]
    plan.update({"gateway": [RuntimeError("GatewayError: gateway 504"), 502, 200], RESI: 403})
    with pytest.raises(F.ThreadsBlocked):
        user()
    assert seen == ["gateway", "gateway", RESI] and F._step() == 1
    assert user() == "zuck" and seen[-1] == "gateway"


@hosted_only
def test_without_the_gateway_step_a_refusal_goes_straight_to_residential(ladder, monkeypatch):
    plan, seen = ladder
    monkeypatch.setattr(config, "THREADS_FALLBACK_EXIT", None)
    plan.update({None: 403, RESI: [RuntimeError("reset"), 200]})
    assert user() == "zuck"
    assert seen == [None, RESI, RESI]                       # the ladder it always had
    monkeypatch.setattr(config, "THREADS_FALLBACK_PROXY_COUNTRY", None)
    for name in ("proxy_until", "step"):
        setattr(F._local, name, 0)
    F._drop_session()
    del seen[:]
    plan[None] = [403, 200]
    assert user() == "zuck"                                 # no fallback at all: just a rebuilt session
    assert seen == [None, None] and F._step() == 0


@hosted_only
def test_a_pinned_proxy_country_still_carries_every_call(ladder, monkeypatch):
    plan, seen = ladder
    monkeypatch.setattr(config, "THREADS_PROXY_COUNTRY", "gb")
    plan.update({"http://resi-gb:1": [403, 200]})
    assert user() == "zuck"
    assert seen == ["http://resi-gb:1", "http://resi-gb:1"]
