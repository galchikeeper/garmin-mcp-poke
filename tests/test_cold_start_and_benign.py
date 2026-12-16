"""Cold start without Garmin calls, failure-phase records, benign 4xx outside the cooldown ladder."""
import pytest

from test_garmin_client import Clock, Factory, FakeGarmin, MemoryStore, http_error
from garmin_client import RECOVERY_HOLD, GarminProxy, GarminUnavailable
from token_store import TokenCodec, TokenStoreError, _validate_state

PROFILE = {"display_name": "test-display", "full_name": "Test Person", "unit_system": "metric"}


def make(state):
    clock, store, factory = Clock(), MemoryStore(state), Factory()
    return GarminProxy(store=store, seed=None, factory=factory, clock=clock), store, factory, clock


def test_cold_start_with_saved_profile_makes_no_login_call():
    proxy, store, factory, _ = make({"version": 1, "tokens": "persisted-test-tokens", "profile": PROFILE})
    assert proxy.get_stats("2026-12-16")["steps"] == 123
    assert factory.client.login_calls == []
    assert factory.client.display_name == "test-display" and factory.client.unit_system == "metric"
    assert store.state["login_cooldown_until"] == 0 and proxy.status()["profile_cached"] is True


def test_first_login_saves_profile_for_next_restart():
    client = FakeGarmin()
    original_login = client.login

    def login(tokens):
        original_login(tokens)
        client.display_name, client.full_name, client.unit_system = "d", "F", "statute_us"
    client.login = login
    clock, store = Clock(), MemoryStore({"version": 1, "tokens": "persisted-test-tokens"})
    proxy = GarminProxy(store=store, seed=None, factory=Factory(client), clock=clock)
    proxy.get_stats("2026-12-16")
    assert store.state["profile"] == {"display_name": "d", "full_name": "F", "unit_system": "statute_us"}
    # restart: new process, same store → no login
    fresh = FakeGarmin()
    GarminProxy(store=store, seed=None, factory=Factory(fresh), clock=clock).get_stats("2026-12-17")
    assert fresh.login_calls == []


@pytest.mark.parametrize("error", [http_error(404), http_error(400), ValueError("bad json")])
def test_benign_errors_do_not_climb_cooldown(error):
    proxy, store, factory, _ = make({"version": 1, "tokens": "persisted-test-tokens", "profile": PROFILE})
    factory.client.api_error = error
    for _ in range(5):
        with pytest.raises(GarminUnavailable, match="^GARMIN_REQUEST_FAILED$"):
            proxy.get_stats("2026-12-16")
    assert store.state["failure_count"] == 0 and store.state["login_cooldown_until"] == 0
    assert store.state["last_error_phase"] == "get_stats"
    factory.client.api_error = None
    assert proxy.get_stats("2026-12-16")["steps"] == 123


def test_rate_limit_still_cools_down_and_records_phase(capsys):
    proxy, store, factory, clock = make({"version": 1, "tokens": "persisted-test-tokens", "profile": PROFILE})
    factory.client.api_error = http_error(429)
    with pytest.raises(GarminUnavailable, match="^GARMIN_RATE_LIMITED$"):
        proxy.get_stats("2026-12-16")
    assert store.state["failure_count"] == 1
    assert store.state["login_cooldown_until"] >= clock.now + RECOVERY_HOLD
    assert store.state["last_error_phase"] == "get_stats" and store.state["last_error_status"] == 429
    err = capsys.readouterr().err
    assert "phase=get_stats status=429 code=GARMIN_RATE_LIMITED" in err and "private upstream" not in err
    with pytest.raises(GarminUnavailable, match="GARMIN_COOLDOWN_UNTIL"):
        proxy.get_stats("2026-12-16")


def test_login_failure_records_profile_phase():
    proxy, store, factory, _ = make({"version": 1, "tokens": "persisted-test-tokens"})
    factory.client.login_errors = [http_error(429)]
    with pytest.raises(GarminUnavailable, match="^GARMIN_RATE_LIMITED$"):
        proxy.get_stats("2026-12-16")
    assert store.state["last_error_phase"] == "profile"


@pytest.mark.parametrize("bad", [{"last_error_phase": "Bad Phase!"}, {"last_error_status": 42},
                                 {"profile": {"display_name": 5}}, {"profile": {"token": "x"}}])
def test_store_rejects_malformed_new_fields(bad):
    with pytest.raises(TokenStoreError):
        _validate_state({"version": 1, **bad})


def test_store_roundtrips_new_fields():
    key = "A" * 43 + "="
    state = {"version": 1, "last_error_phase": "garth.post", "last_error_status": 404, "profile": PROFILE}
    codec = TokenCodec(key)
    assert codec.decode(codec.encode(state)) == state


def test_profile_phase_404_still_cools_down():
    proxy, store, factory, _ = make({"version": 1, "tokens": "persisted-test-tokens"})
    factory.client.login_errors = [http_error(404)]
    with pytest.raises(GarminUnavailable):
        proxy.get_stats("2026-12-16")
    assert store.state["failure_count"] == 1 and store.state["login_cooldown_until"] > 0


def test_cached_profile_attribute_does_not_reset_failure_streak():
    proxy, store, _, _ = make({"version": 1, "tokens": "persisted-test-tokens", "profile": PROFILE,
                               "failure_count": 2})
    assert proxy.display_name == "test-display"
    assert store.state["failure_count"] == 2
