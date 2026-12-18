from __future__ import annotations

import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from tendura.coros.client import CorosClient, activity_from_records, activity_with_detail


class CorosParsingTest(unittest.TestCase):
    def test_extracts_voice_report(self) -> None:
        activity = activity_from_records(
            """Sport Records — 2026-07-20 to 2026-07-21 (1 records)

1. Outdoor Run — 2026-07-21
   Duration: 54:38 | Distance: 9.94 km
   LabelId: activity-1 | SportType: 100"""
        )

        self.assertIsNotNone(activity)
        detailed = activity_with_detail(
            activity,
            """Activity Detail
Perceived Effort: Light
Workout Note: Голосовой отчёт после тренировки""",
        )

        self.assertEqual("Голосовой отчёт после тренировки", detailed.report)
        self.assertEqual(3278, detailed.duration_seconds)
        self.assertEqual(9940, detailed.distance_meters)

    def test_missing_voice_report_is_not_an_error(self) -> None:
        activity = activity_from_records(
            """1. Outdoor Run — 2026-07-21
   LabelId: activity-1 | SportType: 100"""
        )

        detailed = activity_with_detail(activity, "Perceived Effort: Moderate")

        self.assertIsNone(detailed.report)


class CorosActivitiesTest(unittest.IsolatedAsyncioTestCase):
    async def test_queries_exact_date_and_parses_each_activity_independently(self) -> None:
        client = CorosClient(Path("unused"))
        day = date(2026, 7, 10)
        records = """Sport Records — 2026-07-10 to 2026-07-10 (2 records)

1. Outdoor Run — 2026-07-10
   Time Window: startTimestamp=1783670400 | endTimestamp=1783671300
   Duration: 15:00 | Distance: 2.50 km
   LabelId: first | SportType: 100

2. Trail Run — 2026-07-10
   Duration: 1:00:00
   LabelId: second | SportType: 102"""
        with patch.object(client, "_call_tool", side_effect=[records, "Perceived Effort: Moderate\nWorkout Note: Report"]) as call:
            first, second = await client.activities_on(day)
            detail = await client.activity_detail(second)

        name, arguments = call.await_args_list[0].args
        self.assertEqual("querySportRecords", name)
        self.assertEqual("20260710", arguments["startDate"])
        self.assertEqual("20260710", arguments["endDate"])
        self.assertEqual(("first", 2500, 900, 1783670400), (
            first.label_id, first.distance_meters, first.duration_seconds, first.start_timestamp
        ))
        self.assertEqual(("second", None, 3600, None), (
            second.label_id, second.distance_meters, second.duration_seconds, second.start_timestamp
        ))
        self.assertEqual("Report", detail.report)
        self.assertEqual("Moderate", detail.perceived_effort)
        self.assertEqual(("queryActivitySummary", {"labelId": "second", "sportType": 102}), call.await_args.args)
