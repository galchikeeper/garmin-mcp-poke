"""Offline tests for the official Personal API backend, using real FIT bytes."""
import asyncio
import base64
import copy
import importlib
import io
import json
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from garmin_fit_sdk import Encoder, Profile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import personal_api
from garmin_client import GarminUnavailable
from personal_api import PersonalApiProxy, parse_fit
from token_store import TokenStoreError

NOW = 1_800_000_000
KEY = "test-key-never-printed"
START = datetime(2026, 12, 22, 20, 0, 0, tzinfo=timezone.utc)
# warm-up, 400, stop, 400: (metres, timer s, elapsed s, average heart rate, intensity)
LAPS = [(3000.0, 900.0, 900.0, 140, "warmup"), (400.0, 80.0, 80.0, 175, "active"),
        (0.0, 0.0, 90.0, 150, "rest"), (400.0, 78.5, 78.5, 178, "active")]


def token(expires):
    body = base64.urlsafe_b64encode(json.dumps({"exp": expires}).encode()).decode().rstrip("=")
    return f"h.{body}.s"


def recording(laps=LAPS):
    encoder, number = Encoder(), Profile["mesg_num"]
    encoder.write_mesg({"mesg_num": number["FILE_ID"], "type": "activity",
                        "manufacturer": "garmin", "time_created": START})
    moment, covered = START, 0.0
    for distance, timer, elapsed, heart, intensity in laps:
        for second in range(0, int(elapsed), 10):
            encoder.write_mesg({"mesg_num": number["RECORD"],
                                "timestamp": moment + timedelta(seconds=second),
                                "distance": covered + distance * second / elapsed,
                                "heart_rate": heart})
        encoder.write_mesg({"mesg_num": number["LAP"], "timestamp": moment + timedelta(seconds=elapsed),
                            "start_time": moment, "total_distance": distance,
                            "total_timer_time": timer, "total_elapsed_time": elapsed,
                            "avg_heart_rate": heart, "max_heart_rate": heart + 5,
                            "avg_cadence": 90, "intensity": intensity})
        moment += timedelta(seconds=elapsed)
        covered += distance
    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, "w") as archive:
        archive.writestr("1_ACTIVITY.fit", bytes(encoder.close()))
    return bundle.getvalue()


def reply(status=200, body=None, headers=None):
    content = body if isinstance(body, bytes) else b"" if body is None else (
        body if isinstance(body, str) else json.dumps(body)).encode()
    return SimpleNamespace(status_code=status, headers=headers or {}, content=content,
                           text=content.decode("latin-1"), json=lambda: json.loads(content))


class Garmin:
    """Scripted stand-in for the official host."""

    def __init__(self, clock):
        self.clock, self.calls, self.override = clock, [], []

    def request(self, method, url, headers, params, timeout, allow_redirects):
        path = url.removeprefix(personal_api.BASE_URL)
        assert path != url, "only the official host may be contacted"
        self.calls.append((method, path, headers["Authorization"], params))
        if self.override and (self.override[0][0] is None or self.override[0][0] in path):
            return self.override.pop(0)[1]
        if path == personal_api.TOKEN_PATH:
            assert method == "POST" and headers["Authorization"] == f"ApiKey {KEY}"
            return reply(body=token(self.clock() + 86400))
        assert method == "GET" and headers["Authorization"].startswith("Bearer ")
        if "/download-service/" in path:
            if "application/x-zip-compressed" not in headers["Accept"]:
                return reply(406)
            return reply(body=recording())
        if "/search/activities" in path:
            rows = [{"activityId": n, "distance": 3800.0} for n in range(1, 121)]
            return reply(body=rows[params["start"]:params["start"] + params["limit"]])
        return reply(body={"activityId": 1, "summaryDTO": {"distance": 3800.0, "duration": 1058.5}})

    def exchanges(self):
        return sum(path == personal_api.TOKEN_PATH for _, path, _, _ in self.calls)


class Store:
    def __init__(self, broken=False):
        self.state, self.broken = {"version": 1, "tokens": None, "failure_count": 21}, broken

    def load(self):
        if self.broken:
            raise TokenStoreError("github_read_failed")
        return copy.deepcopy(self.state)

    def save(self, state):
        if self.broken:
            raise TokenStoreError("github_write_failed")
        self.state = copy.deepcopy(state)


class World:
    def __init__(self, store=None):
        self.now, self.store = NOW, store or Store()
        self.garmin = Garmin(self.clock)
        self.proxy = self.restart()

    def clock(self):
        return self.now

    def restart(self):
        self.proxy = PersonalApiProxy(KEY, self.store, self.garmin, self.clock)
        return self.proxy


@pytest.fixture
def world():
    return World()


def test_startup_and_health_never_contact_garmin(world):
    world.proxy.warmup()
    assert world.proxy.status()["authenticated"] is False
    assert world.garmin.calls == []


def test_one_exchange_serves_a_day_of_calls_across_free_plan_restarts(world):
    for _ in range(25):  # 25 cold starts were logged on 2026-12-22
        world.restart().get_activity(1)
        world.now += 50 * 60
    assert world.garmin.exchanges() == 1
    world.now += 3 * 3600
    world.restart().get_activity(1)
    assert world.garmin.exchanges() == 2


def test_legacy_state_is_preserved_when_saving(world):
    world.proxy.get_activity(1)
    assert world.store.state["failure_count"] == 21


def test_store_outage_does_not_block_reading():
    world = World(Store(broken=True))
    assert world.proxy.get_activity(1)["activityId"] == 1
    assert world.proxy.status()["persistence_error"]


def test_another_key_never_reuses_saved_token(world):
    world.proxy.get_activity(1)
    other = PersonalApiProxy("different", world.store, world.garmin, world.clock)
    other.warmup()
    assert other.status()["tokens_loaded"] is False


@pytest.mark.parametrize("header,wait", [(None, 900), ("60", 900), ("3600", 3600),
                                         ("nan", 900), ("9999999", 86400)])
def test_rate_limit_is_respected_across_restart_then_recovers(world, header, wait):
    world.garmin.override.append((None, reply(429, headers={"Retry-After": header} if header else {})))
    with pytest.raises(GarminUnavailable, match="GARMIN_COOLDOWN_UNTIL"):
        world.proxy.get_activity(1)
    calls = len(world.garmin.calls)
    world.now += wait - 1
    with pytest.raises(GarminUnavailable, match="GARMIN_COOLDOWN_UNTIL"):
        world.restart().get_activity(1)
    assert len(world.garmin.calls) == calls
    world.now += 2
    assert world.proxy.get_activity(1)


def test_rejected_key_is_tried_once_only(world):
    world.garmin.override.append((None, reply(401)))
    for _ in range(3):
        with pytest.raises(GarminUnavailable, match="CREATE_NEW_KEY"):
            world.proxy.get_activity(1)
    assert len(world.garmin.calls) == 1


def test_revoked_token_gets_one_replacement_and_no_loop(world):
    world.proxy.get_activity(1)
    world.garmin.override.append(("/activity/", reply(401)))
    assert world.proxy.get_activity(1)
    assert world.garmin.exchanges() == 2
    world.garmin.override += [("/activity/", reply(401)), ("/activity/", reply(401))]
    with pytest.raises(GarminUnavailable, match="GARMIN_REQUEST_FAILED_401"):
        world.proxy.get_activity(1)
    assert world.garmin.exchanges() == 3


def test_errors_never_contain_secrets_or_bodies(world, capsys):
    world.garmin.override.append(("/activity/", reply(500, "SECRET-BODY " + KEY)))
    with pytest.raises(GarminUnavailable) as error:
        world.proxy.get_activity(1)
    output = str(error.value) + capsys.readouterr().err + json.dumps(world.proxy.status())
    assert "SECRET-BODY" not in output and KEY not in output and "Bearer" not in output


def test_laps_match_the_recording(world):
    laps = world.proxy.get_activity_splits(1)["lapDTOs"]
    assert [(lap["distance"], lap["duration"], lap["elapsedDuration"], lap["averageHR"],
             lap["intensityType"].lower()) for lap in laps] == LAPS
    assert laps[1]["startTimeGMT"] == "2026-12-22T20:15:00.0"
    assert laps[0]["averageRunCadence"] == 180
    assert [lap["lapIndex"] for lap in laps] == [1, 2, 3, 4]


def test_story_tool_works_unchanged_with_three_requests(world):
    module = importlib.import_module("modules.activity_management")
    from tool_runtime import GarminMCP
    module.configure(world.proxy)
    app = module.register_tools(GarminMCP("t"))
    tool = asyncio.run(app.get_tools())["get_activity_story_data"]
    story = json.loads(asyncio.run(tool.fn(1)))
    assert len(story["laps"]) == 4 and story["summary"]["distance_meters"] == 3800.0
    times, hearts = story["streams"]["time"], story["streams"]["heart_rate"]
    assert times[0] == 0 and times == sorted(times) and len(times) == len(hearts) and max(hearts) == 178
    assert len(world.garmin.calls) == 3  # token, summary, recording


@pytest.mark.parametrize("archive", [b"not a zip", recording()[:-40]])
def test_damaged_recording_is_an_error_not_wrong_laps(archive):
    with pytest.raises(GarminUnavailable, match="UNREADABLE"):
        parse_fit(archive)


def test_truncated_fit_inside_valid_zip_is_an_error():
    content = zipfile.ZipFile(io.BytesIO(recording())).read("1_ACTIVITY.fit")
    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, "w") as archive:
        archive.writestr("1.fit", content[:len(content) // 2])
    with pytest.raises(GarminUnavailable, match="UNREADABLE"):
        parse_fit(bundle.getvalue())


def test_paging_stays_within_garmins_page_limit(world):
    assert len(world.proxy.get_activities(0, 100)) == 100
    assert len(world.proxy.get_activities_by_date("2026-01-01", "2026-12-23")) == 120
    assert all(params["limit"] <= 50 for _, path, _, params in world.garmin.calls if "search" in path)


def test_unsupported_and_write_tools_fail_clearly_without_network(world):
    for name in ("add_weigh_in", "upload_workout", "get_activity_weather", "login"):
        with pytest.raises(GarminUnavailable, match="NOT_OFFERED"):
            getattr(world.proxy, name)
    assert world.garmin.calls == []


@pytest.mark.parametrize("key,expected", [("", "GarminProxy"), ("abc", "PersonalApiProxy")])
def test_backend_is_selected_by_key_only(monkeypatch, key, expected):
    import garmin_client
    monkeypatch.setattr(garmin_client, "GARMIN_PERSONAL_API_KEY", key)
    monkeypatch.setattr(garmin_client, "GIST_ID", "")
    assert type(garmin_client.init_garmin_client()).__name__ == expected


def test_startup_check_logs_laps_and_only_safe_errors(world, capsys):
    personal_api.startup_check(world.proxy, "2026-12-23")
    shown = capsys.readouterr().err
    assert "[400.0, 80.0, 80.0, 175]" in shown and shown.rstrip().endswith("done")
    world.garmin.override.append((None, reply(500, KEY)))
    personal_api.startup_check(world.proxy, "2026-12-23")
    shown = capsys.readouterr().err
    assert "failed GARMIN_REQUEST_FAILED_500" in shown and KEY not in shown
