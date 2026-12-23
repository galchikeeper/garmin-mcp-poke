"""Garmin's official Personal API backend (read-only, opt-in).

Garmin opened this API to individuals in October 2026. The owner creates a key in
Garmin Connect; the server exchanges it for a 24-hour access token. No password,
no OAuth1, no refresh chain. Setting GARMIN_PERSONAL_API_KEY selects this backend
instead of the legacy garth client.

It implements the garminconnect method names the tool modules already call, so
tool names and output shapes stay the same. Garmin has no lap or stream endpoint
here: those are decoded from the original FIT recording. Anything Garmin does not
offer officially fails with a fixed code; it never falls back to the old login.

Paths and token exchange follow Garmin's own client:
https://github.com/garmin/connect-personal-api-python
"""
import base64
import hashlib
import io
import json
import math
import sys
import threading
import time
import zipfile
from collections import OrderedDict
from datetime import timezone
from email.utils import parsedate_to_datetime

import requests
from garmin_fit_sdk import Decoder, Stream

from garmin_client import GarminUnavailable, iso
from token_store import TokenStoreError

BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
TIMEOUT = (10, 30)
TOKEN_MARGIN = 60 * 60
MIN_COOLDOWN = 15 * 60
MAX_COOLDOWN = 24 * 60 * 60
PAGE = 50            # Garmin rejects larger activity pages
MAX_PAGES = 20
MAX_FIT_BYTES = 50 * 1024 * 1024
FIT_CACHE = 4
# Garmin answers 406 unless x-zip-compressed is listed (seen live 2026-12-23)
ZIP_TYPES = "application/zip, application/x-zip-compressed, application/octet-stream"
STATE_KEY = "personal_api"


def _expiry(token):
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        expires = float(claims["exp"])
    except (IndexError, KeyError, TypeError, ValueError, AttributeError):
        raise GarminUnavailable("GARMIN_TOKEN_RESPONSE_INVALID") from None
    if not math.isfinite(expires):
        raise GarminUnavailable("GARMIN_TOKEN_RESPONSE_INVALID")
    return expires


def _retry_after(response, now):
    value = response.headers.get("Retry-After")
    if not value:
        return 0
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = parsedate_to_datetime(value).timestamp() - now
        except (TypeError, ValueError, OverflowError):
            return 0
    return seconds if math.isfinite(seconds) else 0


def _utc(moment):
    return moment.astimezone(timezone.utc)


def _first(message, *names):
    return next((message[name] for name in names if message.get(name) is not None), None)


def _lap(message, index):
    """One FIT lap in the field names Garmin Connect uses for lapDTOs."""
    cadence = _first(message, "avg_running_cadence", "avg_cadence")
    if cadence is not None:  # FIT stores one leg; Connect reports both
        cadence = (cadence + (message.get("avg_fractional_cadence") or 0)) * 2
    intensity = message.get("intensity")
    start = message.get("start_time")
    lap = {
        "lapIndex": index,
        "startTimeGMT": _utc(start).strftime("%Y-%m-%dT%H:%M:%S.0") if start else None,
        "distance": message.get("total_distance"),
        "duration": message.get("total_timer_time"),
        "movingDuration": message.get("total_moving_time"),
        "elapsedDuration": message.get("total_elapsed_time"),
        "averageSpeed": _first(message, "enhanced_avg_speed", "avg_speed"),
        "maxSpeed": _first(message, "enhanced_max_speed", "max_speed"),
        "averageHR": message.get("avg_heart_rate"),
        "maxHR": message.get("max_heart_rate"),
        "calories": message.get("total_calories"),
        "averageRunCadence": cadence,
        "averagePower": message.get("avg_power"),
        "intensityType": intensity.upper() if isinstance(intensity, str) else None,
    }
    return {key: value for key, value in lap.items() if value is not None}


def parse_fit(archive):
    """Return {"laps": [...], "rows": [[elapsed, distance, heart_rate], ...]}."""
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            member = next(item for item in bundle.infolist()
                          if item.filename.lower().endswith(".fit"))
            if member.file_size > MAX_FIT_BYTES:
                raise GarminUnavailable("GARMIN_RECORDING_TOO_LARGE")
            content = bundle.read(member)
        messages, errors = Decoder(Stream.from_byte_array(bytearray(content))).read()
    except (zipfile.BadZipFile, StopIteration):
        raise GarminUnavailable("GARMIN_RECORDING_UNREADABLE") from None
    laps = messages.get("lap_mesgs") or []
    records = [r for r in messages.get("record_mesgs") or [] if r.get("timestamp")]
    if errors or not (laps or records):
        # A half-decoded recording would yield plausible but wrong laps.
        raise GarminUnavailable("GARMIN_RECORDING_UNREADABLE")
    start = laps[0].get("start_time") if laps else None
    start = start or (records[0]["timestamp"] if records else None)
    rows = [[(record["timestamp"] - start).total_seconds(), record.get("distance"),
             record.get("heart_rate")] for record in records]
    return {"laps": [_lap(lap, i) for i, lap in enumerate(laps, 1)], "rows": rows}


class PersonalApiProxy:
    """Drop-in for GarminProxy. Never contacts Garmin outside a tool call."""

    def __init__(self, api_key, store=None, session=None, clock=time.time):
        self._key = api_key.strip()
        self._store = store
        self._session = session or requests.Session()
        self._clock = clock
        self._started = clock()
        self._lock = threading.RLock()
        self._fingerprint = hashlib.sha256(f"{BASE_URL}\0{self._key}".encode()).hexdigest()
        self._token = None
        self._expires = 0
        self._cooldown = 0
        self._restored = False
        self._key_rejected = False
        self._source = None
        self._persistence_error = None
        self._fits = OrderedDict()
        self._last_success = None
        self._last_refresh = None
        self._last_429 = None
        self._last_error = None
        self._last_status = None
        self._failures = 0

    # -- state -----------------------------------------------------------
    def _restore(self):
        """Reuse the last access token after a free-plan restart. Best effort."""
        if self._restored:
            return
        self._restored = True
        if self._store is None:
            return
        try:
            saved = self._store.load().get(STATE_KEY)
        except TokenStoreError as exc:
            self._persistence_error = exc.code
            return
        if not isinstance(saved, dict) or saved.get("fingerprint") != self._fingerprint:
            return
        token, cooldown = saved.get("token"), saved.get("cooldown_until")
        if isinstance(token, str) and token:
            try:
                self._expires = _expiry(token)
                self._token, self._source = token, "gist"
            except GarminUnavailable:
                pass
        if type(cooldown) in (int, float) and math.isfinite(cooldown):
            self._cooldown = min(cooldown, self._clock() + MAX_COOLDOWN)

    def _save(self):
        """Losing this only costs one extra token exchange, so never block on it."""
        if self._store is None:
            return
        try:
            state = self._store.load()
            state[STATE_KEY] = {"fingerprint": self._fingerprint, "token": self._token,
                                "cooldown_until": self._cooldown}
            self._store.save(state)
            self._persistence_error = None
        except TokenStoreError as exc:
            self._persistence_error = exc.code

    def warmup(self):
        with self._lock:
            self._restore()

    def status(self):
        return {
            "backend": "garmin_personal_api",
            "authenticated": self._last_success is not None,
            "tokens_loaded": self._token is not None,
            "token_source": self._source,
            "oauth1_expires_at": None,
            "oauth2_expires_at": iso(self._expires),
            "last_login_at": None,
            "last_success_at": iso(self._last_success),
            "last_refresh_at": iso(self._last_refresh),
            "last_rate_limit_at": iso(self._last_429),
            "login_cooldown_until": iso(self._cooldown),
            "failure_count": self._failures,
            "uptime_seconds": max(0, int(self._clock() - self._started)),
            "persistence_error": self._persistence_error,
            "last_error": self._last_error,
            "last_error_phase": None,
            "last_error_status": self._last_status,
            "profile_cached": False,
            "server_password_login_enabled": False,
        }

    # -- HTTP ------------------------------------------------------------
    def _fail(self, code, status=None):
        self._failures += 1
        self._last_error, self._last_status = code, status
        print(f"[garmin] official api failure status={status} code={code}",
              file=sys.stderr, flush=True)
        return GarminUnavailable(code)

    def _send(self, method, path, headers, params=None):
        try:
            return self._session.request(method, BASE_URL + path, headers=headers, params=params,
                                         timeout=TIMEOUT, allow_redirects=method == "GET")
        except requests.RequestException:
            raise self._fail("GARMIN_UNREACHABLE") from None  # text can hold headers/URLs

    def _limited(self, response):
        now = self._clock()
        wait = min(max(MIN_COOLDOWN, _retry_after(response, now)), MAX_COOLDOWN)
        self._cooldown, self._last_429 = now + wait, now
        self._save()
        return self._fail("GARMIN_COOLDOWN_UNTIL " + iso(self._cooldown), 429)

    def _exchange(self):
        response = self._send("POST", TOKEN_PATH,
                              {"Accept": "*/*", "Authorization": f"ApiKey {self._key}"})
        if response.status_code == 429:
            raise self._limited(response)
        if response.status_code in (401, 403):
            # Only a new key (new deploy) can fix this, so don't keep knocking.
            self._key_rejected = True
            raise self._fail("GARMIN_KEY_REJECTED_CREATE_NEW_KEY", response.status_code)
        if response.status_code != 200:
            raise self._fail("GARMIN_TOKEN_EXCHANGE_FAILED", response.status_code)
        token = response.text.strip()
        self._expires = _expiry(token)
        self._token, self._source, self._last_refresh = token, "exchange", self._clock()
        self._save()

    def _get(self, path, params=None, accept="application/json"):
        with self._lock:
            self._restore()
            if self._key_rejected:
                raise GarminUnavailable("GARMIN_KEY_REJECTED_CREATE_NEW_KEY")
            if self._clock() < self._cooldown:
                raise GarminUnavailable("GARMIN_COOLDOWN_UNTIL " + iso(self._cooldown))
            fresh = self._token is None or self._expires - self._clock() <= TOKEN_MARGIN
            if fresh:
                self._exchange()
            while True:
                response = self._send("GET", path, {"Accept": accept,
                                                    "Authorization": f"Bearer {self._token}"}, params)
                if response.status_code == 401 and not fresh:
                    # The reused token was revoked early: one new token, one replay.
                    fresh = True
                    self._exchange()
                    continue
                break
            if response.status_code == 429:
                raise self._limited(response)
            if response.status_code == 401:
                self._token = None
            if response.status_code == 204:
                return None
            if response.status_code != 200:
                raise self._fail(f"GARMIN_REQUEST_FAILED_{response.status_code}", response.status_code)
            self._last_success, self._last_error, self._last_status = self._clock(), None, None
            self._failures = 0
            if accept != "application/json":
                return response.content
            if not response.content:
                return None
            try:
                return response.json()
            except ValueError:
                raise self._fail("GARMIN_RESPONSE_INVALID", 200) from None

    # -- activities ------------------------------------------------------
    def _search(self, start, limit, **filters):
        params = {"start": start, "limit": limit}
        params.update({key: value for key, value in filters.items() if value})
        return self._get("/activitylist-service/activities/search/activities", params) or []

    def _collect(self, start, wanted, **filters):
        found = []
        while len(found) < wanted:
            size = min(PAGE, wanted - len(found))
            page = self._search(start + len(found), size, **filters)
            found.extend(page)
            if len(page) < size:
                break
        return found

    def get_activities(self, start=0, limit=20, activitytype=None):
        return self._collect(start, limit, activityType=activitytype)

    def get_activities_by_date(self, startdate, enddate=None, activitytype=None):
        return self._collect(0, PAGE * MAX_PAGES, startDate=startdate, endDate=enddate,
                             activityType=activitytype)

    def get_activities_fordate(self, fordate):
        return {"ActivitiesForDay": {"payload": self.get_activities_by_date(fordate, fordate)}}

    def get_activity(self, activity_id):
        return self._get(f"/activity-service/activity/{int(activity_id)}")

    def get_activity_types(self):
        return self._get("/activity-service/activity/activityTypes/simple")

    def _recording(self, activity_id):
        activity_id = int(activity_id)
        with self._lock:
            if activity_id not in self._fits:
                archive = self._get(f"/download-service/files/activity/{activity_id}",
                                    accept=ZIP_TYPES)
                if not archive:
                    raise GarminUnavailable("GARMIN_RECORDING_UNREADABLE")
                self._fits[activity_id] = parse_fit(archive)
                while len(self._fits) > FIT_CACHE:
                    self._fits.popitem(last=False)
            return self._fits[activity_id]

    def get_activity_splits(self, activity_id):
        return {"activityId": int(activity_id), "lapDTOs": self._recording(activity_id)["laps"]}

    def get_activity_details(self, activity_id, maxchart=2000, maxpoly=4000):
        names = ("sumElapsedDuration", "sumDistance", "directHeartRate")
        return {"activityId": int(activity_id),
                "metricDescriptors": [{"metricsIndex": i, "key": name} for i, name in enumerate(names)],
                "activityDetailMetrics": [{"metrics": row}
                                          for row in self._recording(activity_id)["rows"]]}

    # -- daily data whose official path returns the same resource ---------
    def get_heart_rates(self, cdate):
        return self._get("/wellness-service/wellness/dailyHeartRate", {"date": cdate})

    def get_sleep_data(self, cdate):
        return self._get("/sleep-service/sleep/dailySleep", {"date": cdate})

    def get_hrv_data(self, cdate):
        return self._get(f"/hrv-service/hrv/{cdate}")

    def get_body_battery(self, startdate, enddate=None):
        return self._get("/wellness-service/wellness/bodyBattery/reports/daily",
                         {"startDate": startdate, "endDate": enddate or startdate})

    def get_daily_steps(self, start, end):
        return self._get(f"/usersummary-service/stats/steps/daily/{start}/{end}")

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        raise GarminUnavailable("NOT_OFFERED_BY_OFFICIAL_GARMIN_API")


def startup_check(proxy, date):
    """Log one day's activities and laps, to verify a new key from the private Render log.

    Runs only while GARMIN_STARTUP_CHECK_DATE is set; clear it afterwards.
    """
    def show(text):
        print("[garmin-check] " + text, file=sys.stderr, flush=True)

    try:
        for item in proxy.get_activities_by_date(date, date):
            show(f"activity {item.get('activityId')} start={item.get('startTimeLocal')} "
                 f"m={item.get('distance')} s={item.get('duration')} hr={item.get('averageHR')}")
            recording = proxy._recording(item["activityId"])
            show("laps [m,s,elapsed,hr] " + json.dumps(
                [[round(lap.get(key) or 0, 1) for key in
                  ("distance", "duration", "elapsedDuration", "averageHR")]
                 for lap in recording["laps"]]) + f" points={len(recording['rows'])}")
        show("done")
    except Exception as exc:
        show(f"failed {exc if isinstance(exc, GarminUnavailable) else type(exc).__name__}")
