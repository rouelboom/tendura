"""Клиент внутреннего GraphQL API Training Endurance."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

import httpx

from tendura.core.models import CalendarActivity, CalendarEntry, Workout


GRAPHQL_URL = "https://app.trainingendurance.com/graphql"

GET_ME_QUERY = "query getMe { userInfo { id } }"

CALENDAR_ITEMS_QUERY = """
query TenduraCalendarItems($request: CalendarItemsRequest!) {
  calendarItems(p: $request) {
    records {
      id
      date
      sort
      type
      userID
      data {
        __typename
        ... on Workout {
          name
          workoutType
          calculationMethod
          displayedZones
          preActivityComment
          postActivityComment
          feelingScore
          exertionScore
          workoutDetails {
            durationInSeconds
            distanceInMeters
          }
        }
        ... on Rest {
          name
          description
        }
        ... on Event {
          name
          description
          comment
        }
      }
    }
  }
}
"""

UPDATE_WORKOUT_MUTATION = """
mutation TenduraUpdateWorkout($id: UUID!, $activity: CalendarItemUpdateRequest!, $data: UpdateWorkoutRequest!) {
  calendarItemUpdateWorkout(id: $id, calendarItem: $activity, activity: $data)
}
"""


class TrainingEnduranceError(RuntimeError):
    """Training Endurance вернул ошибку или неожиданную структуру данных."""


class TrainingEnduranceClient:
    def __init__(
        self,
        session_token: str | None = None,
        *,
        cookie: str | None = None,
        bearer_token: str | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if bearer_token is not None and (
            not bearer_token or session_token or cookie
        ):
            raise ValueError("Bearer-режим несовместим с сессией или cookie")
        self._session_token = session_token
        self._cookie = cookie
        self._bearer_token = bearer_token
        self._client = client

    async def current_user_id(self) -> str:
        response = await self._request({"query": GET_ME_QUERY})
        try:
            user_id = response["data"]["userInfo"]["id"]
        except (KeyError, TypeError) as error:
            raise TrainingEnduranceError(
                "В ответе getMe нет идентификатора пользователя"
            ) from error
        if not isinstance(user_id, str) or not user_id:
            raise TrainingEnduranceError(
                "В ответе getMe нет идентификатора пользователя"
            )
        return user_id

    async def workouts(self, *, user_id: str, dates: Sequence[date]) -> list[Workout]:
        entries = await self.calendar_entries(user_id=user_id, dates=dates)
        return [entry for entry in entries if isinstance(entry, Workout)]

    async def calendar_entries(
        self, *, user_id: str, dates: Sequence[date]
    ) -> list[CalendarEntry]:
        payload = {
            "query": CALENDAR_ITEMS_QUERY,
            "variables": {
                "request": {"userID": user_id, "dates": [item.isoformat() for item in dates]}
            },
        }
        if self._client is not None:
            response = await self._post(self._client, payload)
        else:
            async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
                response = await self._post(client, payload)
        return calendar_entries_from_response(
            response,
            user_id=user_id,
            strict_user_id=self._bearer_token is not None,
        )

    async def update_comment(self, workout: Workout, comment: str) -> None:
        response = await self._update_workout(
            workout, {"postActivityComment": comment}
        )
        if not response.get("data", {}).get("calendarItemUpdateWorkout"):
            raise TrainingEnduranceError("Training Endurance не подтвердил сохранение отчёта")
        saved = await self.workouts(user_id=workout.user_id, dates=[workout.date])
        if not any(item.id == workout.id and item.post_activity_comment == comment for item in saved):
            raise TrainingEnduranceError("Не удалось подтвердить сохранение отчёта")

    async def update_feedback(
        self, workout: Workout, *, feeling_score: int, exertion_score: int
    ) -> None:
        if feeling_score not in range(5, 96, 10):
            raise ValueError("Некорректное значение самочувствия")
        if exertion_score not in range(1, 11):
            raise ValueError("Некорректное значение нагрузки")
        response = await self._update_workout(
            workout,
            {
                "feelingScore": feeling_score,
                "exertionScore": exertion_score,
            },
        )
        if not response.get("data", {}).get("calendarItemUpdateWorkout"):
            raise TrainingEnduranceError(
                "Training Endurance не подтвердил сохранение оценки"
            )
        saved = await self.workouts(user_id=workout.user_id, dates=[workout.date])
        if not any(
            item.id == workout.id
            and item.feeling_score == feeling_score
            and item.exertion_score == exertion_score
            for item in saved
        ):
            raise TrainingEnduranceError("Не удалось подтвердить сохранение оценки")

    async def _update_workout(
        self, workout: Workout, data: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        return await self._request(
            {
                "query": UPDATE_WORKOUT_MUTATION,
                "variables": {
                    "id": workout.id,
                    "activity": {
                        "date": workout.date.isoformat(),
                        "userID": workout.user_id,
                    },
                    "data": dict(data),
                },
            }
        )

    async def _request(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        if self._client is not None:
            return await self._post(self._client, payload)
        async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
            return await self._post(client, payload)

    async def _post(self, client: httpx.AsyncClient, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        headers = {}
        if self._bearer_token is not None:
            headers["Authorization"] = "Bearer " + self._bearer_token
        else:
            if self._session_token:
                headers["x-session-token"] = self._session_token
            if self._cookie:
                headers["Cookie"] = self._cookie
        try:
            response = await client.post(
                GRAPHQL_URL,
                json=payload,
                headers=headers,
            )
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise TrainingEnduranceError(
                "Не удалось выполнить запрос Training Endurance"
            ) from error
        if not isinstance(body, Mapping):
            raise TrainingEnduranceError("GraphQL вернул некорректный ответ")
        errors = body.get("errors")
        if errors:
            raise TrainingEnduranceError("GraphQL вернул ошибку")
        return body


def workouts_from_response(
    response: Mapping[str, Any],
    *,
    user_id: str,
    strict_user_id: bool = False,
) -> list[Workout]:
    entries = calendar_entries_from_response(
        response, user_id=user_id, strict_user_id=strict_user_id
    )
    return [entry for entry in entries if isinstance(entry, Workout)]


def calendar_entries_from_response(
    response: Mapping[str, Any],
    *,
    user_id: str,
    strict_user_id: bool = False,
) -> list[CalendarEntry]:
    try:
        records = response["data"]["calendarItems"]["records"]
    except (KeyError, TypeError) as error:
        raise TrainingEnduranceError("В ответе нет calendarItems.records") from error
    if not isinstance(records, list):
        raise TrainingEnduranceError("calendarItems.records должен быть списком")

    entries = []
    for record in records:
        if strict_user_id and (
            not isinstance(record, Mapping) or record.get("userID") != user_id
        ):
            continue
        if isinstance(record, Mapping) and record.get("type") in ("EVENT", "REST"):
            entry = _activity_from_record(record, user_id=user_id)
        else:
            entry = _workout_from_record(record, user_id=user_id)
        if entry is not None:
            entries.append(entry)
    return sorted(entries, key=lambda item: (item.date, item.sort or 0))


def _activity_from_record(
    record: Mapping[str, Any], *, user_id: str
) -> CalendarActivity | None:
    kind = record["type"]
    data = record.get("data")
    typename = "Rest" if kind == "REST" else "Event"
    if not isinstance(data, Mapping) or data.get("__typename") != typename:
        return None
    record_id, raw_date = record.get("id"), record.get("date")
    if not isinstance(record_id, str) or not isinstance(raw_date, str):
        raise TrainingEnduranceError("Запись календаря не содержит id или дату")
    return CalendarActivity(
        id=record_id,
        date=date.fromisoformat(raw_date[:10]),
        user_id=_text(record, "userID") or user_id,
        title=_text(data, "name") or ("День отдыха" if kind == "REST" else "Активность"),
        kind=kind,
        description=_text(data, "description"),
        comment=_text(data, "comment") if kind == "EVENT" else None,
        sort=_integer(record, "sort"),
    )


def _workout_from_record(record: Any, *, user_id: str) -> Workout | None:
    if not isinstance(record, Mapping) or record.get("type") != "WORKOUT":
        return None
    data = record.get("data")
    if not isinstance(data, Mapping) or data.get("__typename") != "Workout":
        return None
    record_id = record.get("id")
    raw_date = record.get("date")
    if not isinstance(record_id, str) or not isinstance(raw_date, str):
        raise TrainingEnduranceError("Тренировка не содержит id или дату")
    details = data.get("workoutDetails")
    details = details if isinstance(details, Mapping) else {}
    title = _text(data, "name", "workoutName", "title") or "Тренировка"
    return Workout(
        id=record_id,
        date=date.fromisoformat(raw_date[:10]),
        user_id=_text(record, "userID") or user_id,
        title=title,
        workout_type=_text(data, "workoutType"),
        calculation_method=_text(data, "calculationMethod"),
        displayed_zones=_text(data, "displayedZones"),
        description=_text(data, "description"),
        pre_activity_comment=_text(data, "preActivityComment"),
        duration_seconds=_integer(details, "durationInSeconds"),
        distance_meters=_integer(details, "distanceInMeters"),
        post_activity_comment=_text(data, "postActivityComment"),
        sort=_integer(record, "sort"),
        feeling_score=_integer(data, "feelingScore"),
        exertion_score=_integer(data, "exertionScore"),
    )


def _text(source: Mapping[str, Any], *names: str) -> str | None:
    for name in names:
        value = source.get(name)
        if isinstance(value, str) and value:
            return value
    return None


def _integer(source: Mapping[str, Any], name: str) -> int | None:
    value = source.get(name)
    return value if isinstance(value, int) else None
