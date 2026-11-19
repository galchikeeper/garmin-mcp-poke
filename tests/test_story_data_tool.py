"""get_activity_story_data: curated laps + downsampled streams, offline with a fake client."""
import asyncio
import json
import sys
from pathlib import Path

from fastmcp import FastMCP

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from modules import activity_management  # noqa: E402


class FakeGarmin:
    def get_activity(self, aid):
        return {"activityId": aid, "activityName": "Run", "locationName": "Yangcheon-gu",
                "activityTypeDTO": {"typeKey": "running"},
                "summaryDTO": {"startTimeLocal": "2026-11-17T19:00:00.0", "distance": 2000.0,
                               "duration": 600.0, "movingDuration": 590.0, "elapsedDuration": 610.0,
                               "averageHR": 150}}

    def get_activity_splits(self, aid):
        return {"lapDTOs": [{"lapIndex": 1, "distance": 1000.0, "duration": 300.0, "movingDuration": 295.0,
                             "elapsedDuration": 305.0, "averageHR": 148},
                            {"lapIndex": 2, "distance": 1000.0, "duration": 300.0, "movingDuration": 295.0,
                             "elapsedDuration": 305.0, "averageHR": 152}]}

    def get_activity_details(self, aid, maxchart=2000, maxpoly=0):
        rows = [{"metrics": [float(t), t * 3.3, 140 + t % 10, float(t)]} for t in range(5000)]
        return {"metricDescriptors": [{"key": "sumElapsedDuration", "metricsIndex": 0},
                                      {"key": "sumDistance", "metricsIndex": 1},
                                      {"key": "directHeartRate", "metricsIndex": 2},
                                      {"key": "sumMovingDuration", "metricsIndex": 3}],
                "activityDetailMetrics": rows}


def test_story_data_downsamples_and_keeps_lap_moving_time(monkeypatch):
    monkeypatch.setattr(activity_management, "garmin_client", FakeGarmin())
    app = activity_management.register_tools(FastMCP("t"))
    tool = asyncio.run(app.get_tools())["get_activity_story_data"]
    out = json.loads(asyncio.run(tool.fn(activity_id=1, max_points=1000)))
    assert out["summary"]["location_name"] == "Yangcheon-gu"
    assert [lap["moving_duration_seconds"] for lap in out["laps"]] == [295.0, 295.0]
    assert out["stream_points"] == 1000 and out["stream_source_points"] == 5000
    assert out["streams"]["time"][0] == 0.0 and out["streams"]["time"][-1] == 4999.0
    assert set(out["streams"]) == {"time", "distance", "heart_rate", "moving_time"}
