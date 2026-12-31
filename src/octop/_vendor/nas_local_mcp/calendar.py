"""Synology Calendar reads and event writes (create/get/set via SYNO.Cal.Event v5)."""

from __future__ import annotations

from typing import Any

from octop.i18n import tr

from . import notes

READS = frozenset(
    {
        "calendar.list",
        "calendar.todo_lists",
        "calendar.events",
        "calendar.get",
        "calendar.settings",
        "calendar.timezones",
    }
)
WRITES = frozenset({"calendar.create", "calendar.update"})
OPERATIONS = READS | WRITES

_UPDATABLE_FIELDS = (
    "cal_id",
    "summary",
    "description",
    "dtstart",
    "dtend",
    "is_all_day",
    "tz_id",
    "color",
    "location",
    "location_info",
    "notify_setting",
    "participant",
    "is_repeat_evt",
    "repeat_setting",
)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _event(data: Any, evt_id: int | None = None) -> dict[str, Any] | None:
    if isinstance(data, dict):
        raw_id = data.get("evt_id")
        if _is_int(raw_id) and raw_id > 0:
            return data if evt_id is None or raw_id == evt_id else None
        for key in ("event", "item", "data", "events"):
            found = _event(data.get(key), evt_id)
            if found is not None:
                return found
    elif isinstance(data, list):
        found = [evt for item in data if (evt := _event(item, evt_id)) is not None]
        if len(found) == 1:
            return found[0]
    return None


def _location_info(value: str) -> dict[str, Any]:
    return {
        "map_type": "",
        "name": value,
        "address": value,
        "place_id": "",
        "gps": {"lat": -1, "lng": -1},
    }


def _result(status: str, *, executed: bool = False, **fields: Any) -> dict[str, Any]:
    return {
        "success": status in {"preview", "verified"},
        "executed": executed,
        "verified": status == "verified",
        "status": status,
        "message": tr("synology.calendar." + status, notes.LOCALE.get()),
        **fields,
    }


def _valid_time_window(dtstart: Any, dtend: Any, is_all_day: bool, tz_id: str) -> bool:
    if not _is_int(dtstart) or not _is_int(dtend) or dtstart <= 0 or dtend <= 0:
        return False
    if is_all_day:
        return dtend >= dtstart
    return dtend > dtstart and bool(tz_id.strip())


def _valid(name: str, params: dict[str, Any]) -> bool:
    for key in ("cal_id", "original_cal_id", "dav_etag", "summary", "description", "tz_id", "color", "location"):
        if key in params and not isinstance(params[key], str):
            return False
    for key in ("is_all_day", "is_repeat_evt"):
        if key in params and not isinstance(params[key], bool):
            return False
    for key in ("dtstart", "dtend", "evt_id"):
        if key in params and (not _is_int(params[key]) or params[key] <= 0):
            return False
    for key in ("notify_setting", "participant"):
        if key in params and not isinstance(params[key], list):
            return False
    for key in ("location_info", "repeat_setting"):
        if key in params and not isinstance(params[key], dict):
            return False
    if "location" in params and "location_info" in params:
        return False
    if name == "calendar.create":
        if not params.get("cal_id", "").strip() or not params.get("summary", "").strip():
            return False
        if "dtstart" not in params or "dtend" not in params:
            return False
        is_all_day = params.get("is_all_day", False)
        tz_id = params.get("tz_id", "")
        if not _valid_time_window(params["dtstart"], params["dtend"], is_all_day, tz_id):
            return False
        if params.get("is_repeat_evt", False) and not params.get("repeat_setting"):
            return False
        return True
    if "evt_id" not in params or not params.get("dav_etag", "").strip():
        return False
    if "cal_id" in params and not params["cal_id"].strip():
        return False
    if "summary" in params and not params["summary"].strip():
        return False
    return any(key in params for key in _UPDATABLE_FIELDS)


def prepare_read(op: Any, params: dict[str, Any]) -> Any:
    """Build a JSON-encoded read ApiCall for Synology Calendar."""
    from .nas_mcp import ApiCall

    return ApiCall(
        api=op.api,
        method=op.method,
        version=op.version,
        params={**op.defaults, **params},
        encoding="json",
    )


def _normalized_location(params: dict[str, Any]) -> dict[str, Any] | None:
    if "location_info" in params:
        return dict(params["location_info"])
    if "location" in params:
        return _location_info(params["location"])
    return None


def _matches_expected(current: dict[str, Any], expected: dict[str, Any]) -> list[str]:
    mismatches: list[str] = []
    for key, value in expected.items():
        actual = current.get(key)
        if key == "location_info":
            if not isinstance(actual, dict) or actual.get("name") != value.get("name"):
                mismatches.append(key)
        elif actual != value:
            mismatches.append(key)
    return mismatches


async def operate(dsm: Any, name: str, params: dict[str, Any], execute: bool) -> dict[str, Any]:
    from .nas_mcp import ApiCall

    if not _valid(name, params):
        return _result("invalid")
    try:
        ApiCall.valid_params(params)
    except ValueError:
        return _result("invalid")
    if execute and not dsm.config.allow_writes:
        return _result("writes_disabled")

    def call(method: str, values: dict[str, Any]) -> ApiCall:
        return ApiCall(
            api="SYNO.Cal.Event",
            method=method,
            version=5,
            params=values,
            encoding="json",
        )

    async def read(evt_id: int) -> dict[str, Any] | None:
        response = await dsm.call(call("get", {"evt_id": evt_id}))
        return _event(response.get("data"), evt_id)

    evt_id: int | None = params.get("evt_id")
    created = False
    attempted = False
    accepted = False
    phase = "prepare"
    try:
        if name == "calendar.create":
            cal_id = params["cal_id"]
            is_all_day = params.get("is_all_day", False)
            tz_id = "" if is_all_day and "tz_id" not in params else params.get("tz_id", "")
            is_repeat = params.get("is_repeat_evt", False)
            values: dict[str, Any] = {
                "cal_id": cal_id,
                "original_cal_id": params.get("original_cal_id", cal_id),
                "summary": params["summary"],
                "description": params.get("description", ""),
                "color": params.get("color", ""),
                "is_all_day": is_all_day,
                "tz_id": tz_id,
                "dtstart": params["dtstart"],
                "dtend": params["dtend"],
                "is_repeat_evt": is_repeat,
                "participant": params.get("participant", []),
                "notify_setting": params.get("notify_setting", []),
            }
            loc = _normalized_location(params)
            if loc is not None:
                values["location_info"] = loc
            if is_repeat:
                values["repeat_setting"] = params["repeat_setting"]
            request = call("create", values)
            await dsm.prepare(request)
            expected: dict[str, Any] = {
                "cal_id": cal_id,
                "summary": params["summary"],
                "is_all_day": is_all_day,
                "dtstart": params["dtstart"],
                "dtend": params["dtend"],
            }
            if "description" in params:
                expected["description"] = params["description"]
            if loc is not None:
                expected["location_info"] = loc
            if not execute:
                return _result(
                    "preview",
                    name=name,
                    request=request.model_dump(),
                    changes=expected,
                    writes_enabled=dsm.config.allow_writes,
                )
            phase, attempted = "create", True
            response = await dsm.call(request)
            accepted = True
            identity = _event(response.get("data"))
            if identity is None:
                return _result(
                    "write_unconfirmed",
                    executed=True,
                    phase=phase,
                    cal_id=cal_id,
                    summary=params["summary"],
                )
            evt_id, created = identity["evt_id"], True
            phase = "verify"
            current = await read(evt_id)
            if current is None:
                return _result(
                    "unreadable",
                    executed=True,
                    evt_id=evt_id,
                    created=True,
                    write_accepted=True,
                )
            mismatches = _matches_expected(current, expected)
            return _result(
                "mismatch" if mismatches else "verified",
                executed=True,
                evt_id=evt_id,
                created=True,
                write_accepted=True,
                event=current,
                mismatched_fields=mismatches,
                untrusted_content=True,
            )

        # calendar.update: read current event, verify dav_etag, preserve untouched fields, save and verify.
        assert evt_id is not None
        phase = "read"
        current = await read(evt_id)
        if (
            current is None
            or not isinstance(current.get("dav_etag"), str)
            or not current["dav_etag"]
            or not isinstance(current.get("cal_id"), str)
            or not current["cal_id"]
            or "summary" not in current
            or "dtstart" not in current
            or "dtend" not in current
        ):
            return _result("unreadable", executed=False, evt_id=evt_id)
        if current["dav_etag"] != params["dav_etag"]:
            return _result(
                "conflict",
                evt_id=evt_id,
                current_dav_etag=current["dav_etag"],
            )

        merged_is_all_day = params.get("is_all_day", bool(current.get("is_all_day", False)))
        merged_dtstart = params.get("dtstart", current["dtstart"])
        merged_dtend = params.get("dtend", current["dtend"])
        merged_tz_id = params.get("tz_id", str(current.get("tz_id") or ""))
        if not _valid_time_window(merged_dtstart, merged_dtend, merged_is_all_day, merged_tz_id):
            return _result("invalid", evt_id=evt_id)

        merged_is_repeat = params.get("is_repeat_evt", bool(current.get("is_repeat_evt", False)))
        merged_repeat_setting = params.get("repeat_setting", current.get("repeat_setting"))
        if merged_is_repeat and not isinstance(merged_repeat_setting, dict):
            return _result("invalid", evt_id=evt_id)

        merged_cal_id = params.get("cal_id", current["cal_id"])
        values = {
            "evt_id": evt_id,
            "dav_etag": current["dav_etag"],
            "cal_id": merged_cal_id,
            "original_cal_id": current.get("original_cal_id", current["cal_id"]),
            "summary": params.get("summary", current["summary"]),
            "description": params.get("description", current.get("description", "")),
            "color": params.get("color", current.get("color", "")),
            "is_all_day": merged_is_all_day,
            "tz_id": "" if merged_is_all_day and "tz_id" not in params else merged_tz_id,
            "dtstart": merged_dtstart,
            "dtend": merged_dtend,
            "is_repeat_evt": merged_is_repeat,
            "participant": params.get("participant", current.get("participant", [])),
            "notify_setting": params.get("notify_setting", current.get("notify_setting", [])),
        }
        loc = _normalized_location(params)
        if loc is not None:
            values["location_info"] = loc
        elif isinstance(current.get("location_info"), dict):
            values["location_info"] = current["location_info"]
        if merged_is_repeat and isinstance(merged_repeat_setting, dict):
            values["repeat_setting"] = merged_repeat_setting

        request = call("set", values)
        await dsm.prepare(request)

        changes: dict[str, Any] = {}
        for key in (
            "cal_id",
            "summary",
            "description",
            "color",
            "is_all_day",
            "tz_id",
            "dtstart",
            "dtend",
            "is_repeat_evt",
            "participant",
            "notify_setting",
            "repeat_setting",
        ):
            if key in params:
                changes[key] = values[key]
        if loc is not None:
            changes["location_info"] = loc

        if not execute:
            return _result(
                "preview",
                name=name,
                evt_id=evt_id,
                dav_etag=current["dav_etag"],
                request=request.model_dump(),
                changes=changes,
                writes_enabled=dsm.config.allow_writes,
            )

        phase, attempted = "save", True
        await dsm.call(request)
        accepted = True
        phase = "verify"
        updated = await read(evt_id)
        if updated is None:
            return _result(
                "unreadable",
                executed=True,
                evt_id=evt_id,
                write_accepted=True,
            )
        expected_after: dict[str, Any] = {
            "cal_id": values["cal_id"],
            "summary": values["summary"],
            "is_all_day": values["is_all_day"],
            "dtstart": values["dtstart"],
            "dtend": values["dtend"],
        }
        if "description" in params:
            expected_after["description"] = values["description"]
        if loc is not None:
            expected_after["location_info"] = loc
        mismatches = _matches_expected(updated, expected_after)
        return _result(
            "mismatch" if mismatches else "verified",
            executed=True,
            evt_id=evt_id,
            write_accepted=True,
            event=updated,
            mismatched_fields=mismatches,
            untrusted_content=True,
        )
    except ValueError:
        return _result(
            "write_unconfirmed" if attempted else "request_failed",
            executed=attempted,
            evt_id=evt_id,
            created=created,
            write_accepted=accepted,
            phase=phase,
        )
