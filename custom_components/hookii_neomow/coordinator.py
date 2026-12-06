"""Per-mower geometry state for Hookii Neomow, fed directly from Hookii cloud.

The integration owns the whole data plane now (solution B, 2026-06-16): instead
of subscribing to a local MQTT broker that a separate Hookii Bridge add-on
republished to, it connects to the Hookii cloud itself via
``api.HookiiCloudClient`` and applies the same telemetry messages. This removes
the add-on + the HA ``mqtt`` dependency, so the integration works on every HA
install type (HAOS, Supervised, Container, Core).

The message handling (STATUS / DEVICE_MAP_V2 / ALL_PATH_LIST_V2 /
ALL_PATH_INDEX_V2 / REGION_TASK) and the geometry parsing are unchanged - the
payloads are the same cloud messages the bridge used to pass through. Only the
transport changed: paho's network thread calls ``_on_cloud_message`` off the HA
event loop, so we marshal each message back onto the loop before touching state
or firing the dispatcher.
"""
from __future__ import annotations

import json
import logging
import os
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.translation import async_get_translations

from . import geometry
from .api import HookiiAccount, HookiiCloudClient, HookiiConfig
from .const import (
    DOMAIN,
    SIGNAL_MOWER_UPDATED,
    TRAIL_MAX,
    TRAIL_MIN_MOVE_CM,
)
from .error_codes import ERROR_CODES, NON_FAULT_KINDS

_LOGGER = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# errCode -> concise English label, for every code Hookii publishes a notice
# text for (see error_codes.py for the source). The MQTT NOTICE_ALARM carries
# only the numeric errCode + i18n keys; the app renders the text from Hookii's
# language service, which is where the official texts in error_codes.py come
# from. The labels are deliberately shorter than Hookii's own sentences; the
# full official sentence is exposed separately as `alarm_description`.
_ERRCODE_TEXT = {code: short for code, (_kind, short, _text) in ERROR_CODES.items()}
# errCode -> Hookii's official English notice text ("" when Hookii has none).
_ERRCODE_DESCRIPTION = {code: text for code, (_kind, _short, text) in ERROR_CODES.items()}
# Codes whose cloud notice is a status/account message, not a fault.
_NON_FAULT_CODES = {
    code for code, (kind, _short, _text) in ERROR_CODES.items() if kind in NON_FAULT_KINDS
}
# Translation key prefix for the per-code labels (error binary sensor,
# `alarm_code` attribute states) - used to localise `alarm_label` to the
# language Home Assistant is configured with.
_LABEL_TRANSLATION_PREFIX = (
    f"component.{DOMAIN}.entity.binary_sensor.error.state_attributes.alarm_code.state."
)
# errCodes whose alarm should persist until the mower is *actually* OK again
# (charging/mowing), not merely until the motion-halt clears. Docking/charging
# faults leave the mower docked-but-idle, so a halt-cleared check would drop them
# too early; motion-halt faults (stop/tilt/slip) clear with the halt.
# 513/528 are the other "docking failed" variants (LiDAR/reflector dirty,
# generic) - same docked-but-idle situation as 514/515/516.
_DOCKING_CODES = {"513", "514", "515", "516", "528"}
# runStatusList values seen in normal operation (mowing/docked/charging).
_NORMAL_RUNSTATUS = {0, 5, 7}

# Minimum seconds between disk writes of the last-known robot fix. STATUS
# arrives ~1.5s; persisting every packet would hammer the disk. 30s keeps the
# stored position within a mower-length of reality (it moves ~0.5 m/s) while a
# graceful shutdown always flushes the very latest fix (see async_stop).
_FIX_PERSIST_THROTTLE_S = 30.0


def _resolve_alarm(
    status: dict[str, Any], labels: dict[str, str] | None = None
) -> tuple[Any, str]:
    """Return (code, label) for the current fault. `code` is the machine value
    (NOTICE errCode, or a derived marker for sensor-detected halts) kept for
    automations; `label` is a concise human text that always embeds the
    MQTT-reported code in parentheses, e.g. 'Lifted (822)' or 'Stopped (1)'.
    `labels` optionally overrides the English per-code label (localised
    labels loaded from the integration's translations)."""
    notice = status.get("ha_notice_errcode")
    nc = str(notice) if notice else None
    ss = status.get("sensorStatus")
    ss = ss if isinstance(ss, dict) else {}
    rsl = status.get("runStatusList")
    halt_codes = [x for x in rsl if x not in _NORMAL_RUNSTATUS] if isinstance(rsl, list) else []
    # Code shown in parens: prefer the precise NOTICE errCode (e.g. 801/823),
    # else fall back to the runStatusList halt marker that STATUS reported.
    disp = nc or (",".join(str(x) for x in halt_codes) or "stopped")
    # Known errCode -> our own concise text (localised when available).
    if nc and nc in _ERRCODE_TEXT:
        text = (labels or {}).get(nc) or _ERRCODE_TEXT[nc]
        return nc, f"{text} ({disp})"
    # Unknown/absent errCode: derive a meaningful description from the human
    # sensorStatus flags, still embedding the most precise code we have. The
    # alarm_code stays the numeric errCode when present (automations branch on
    # it); otherwise a stable string marker for the fault class.
    if ss.get("leftLiftHallSensor") or ss.get("rightLiftHallSensor"):
        return (nc or "lift"), f"Lifted ({disp})"
    if ss.get("leftLiftCollisionBarSensor") or ss.get("rightLiftCollisionBarSensor"):
        return (nc or "collision"), f"Bumper stuck ({disp})"
    if ss.get("leftDriveMotorStatus") or ss.get("rightDriveMotorStatus"):
        return (nc or "drive_motor"), f"Wheel fault - check for debris ({disp})"
    if ss.get("turnKnifeDiscMotorStatus") or ss.get("liftingKnifeDiscMotorStatus"):
        return (nc or "blade_motor"), f"Blade fault ({disp})"
    if nc:
        return nc, f"Error ({disp})"
    return "halt", f"Stopped - needs attention ({disp})"


class MowerState:
    """Latest captured state for a single mower."""

    def __init__(self, serial: str, label: str, color: str) -> None:
        self.serial = serial
        self.label = label
        self.color = color
        self.robot_x: int | None = None
        self.robot_y: int | None = None
        self.heading: float | None = None
        self.battery: Any = None
        self.work_status: Any = None
        self.online_status: Any = None
        self.last_update: str | None = None
        # Full last-known STATUS dict (entities read richer fields from here).
        self.status: dict[str, Any] = {}
        self.device_map: dict | None = None
        self.path_list: dict | None = None
        self.path_index: dict | None = None
        self.region_task: dict | None = None
        self.device_map_at: str | None = None
        self.path_list_at: str | None = None
        self.path_index_at: str | None = None
        # createTime of the most recent NOTICE we have acted on. Unread notices
        # persist server-side, so NOTICE_ALARM's latestNotice can be stale; we
        # only adopt a notice whose createTime is newer than this. None means
        # "not yet baselined" - the first NOTICE_ALARM after start records the
        # current latest WITHOUT raising, so a pre-existing unread notice can't
        # fire a phantom alarm on every reconnect.
        self.last_notice_at: str | None = None
        # Mowing zones fetched via REST map/data (small areaId + areaName), the
        # ids the start command's regionList expects. Reliable, unlike rare MQTT.
        self.areas: list[dict[str, Any]] = []
        self.trail: deque[list[int]] = deque(maxlen=TRAIL_MAX)
        # Last on-demand camera snapshot (set by the snapshot button/camera).
        self.snapshot: bytes | None = None
        self.snapshot_at: str | None = None

    def light_state(self) -> dict[str, Any]:
        """The small, fast-changing subset of geometry() (robot + status).

        Streamed to map-card subscribers on every STATUS instead of the full
        snapshot: the boundary + cut-path history are tens-to-hundreds of KB
        and pushing them ~1.5s per mowing mower flooded slow clients until HA
        killed the websocket ("Client unable to keep up with pending
        messages") - phones on the Neomow dashboard went deaf.
        """
        robot = None
        if self.robot_x is not None and self.robot_y is not None:
            robot = {"x": self.robot_x, "y": self.robot_y, "heading": self.heading}
        return {
            "robot": robot,
            "battery": self.battery,
            "work_status": self.work_status,
            "online_status": self.online_status,
            "last_update": self.last_update,
            "trail_last": list(self.trail[-1]) if self.trail else None,
        }

    def geometry(self) -> dict[str, Any]:
        """Assemble the raw-coordinate geometry snapshot for the card."""
        robot = None
        if self.robot_x is not None and self.robot_y is not None:
            robot = {"x": self.robot_x, "y": self.robot_y, "heading": self.heading}
        return {
            "serial": self.serial,
            "label": self.label,
            "color": self.color,
            "robot": robot,
            "battery": self.battery,
            "work_status": self.work_status,
            "online_status": self.online_status,
            "last_update": self.last_update,
            "boundary": geometry.extract_boundary(self.device_map),
            "path": geometry.extract_path_points(self.path_list, self.path_index),
            "trail": list(self.trail),
            "mowing_width_cm": geometry.extract_mowing_width_cm(self.region_task),
            "captures": {
                "device_map_at": self.device_map_at,
                "path_list_at": self.path_list_at,
                "path_index_at": self.path_index_at,
            },
        }

    def robot_fix(self) -> dict[str, Any]:
        """The last-known live position + trail, for persistence.

        The boundary/cut-path captures are already persisted, but the robot
        MARKER (where the mower actually is) and its trail live only in memory.
        Persisting them means an HA restart while a mower is OFFLINE still shows
        the last place it reported - the whole point of the map when a mower has
        gone quiet somewhere in a big garden and needs finding.
        """
        return {
            "robot_x": self.robot_x,
            "robot_y": self.robot_y,
            "heading": self.heading,
            "battery": self.battery,
            "work_status": self.work_status,
            "online_status": self.online_status,
            "last_update": self.last_update,
            "trail": list(self.trail),
        }

    def restore_fix(self, fix: dict[str, Any]) -> None:
        """Apply a persisted robot_fix() on startup (before any live STATUS)."""
        if not isinstance(fix, dict):
            return
        self.robot_x = fix.get("robot_x", self.robot_x)
        self.robot_y = fix.get("robot_y", self.robot_y)
        self.heading = fix.get("heading", self.heading)
        if self.battery is None:
            self.battery = fix.get("battery")
        if self.work_status is None:
            self.work_status = fix.get("work_status")
        if self.online_status is None:
            self.online_status = fix.get("online_status")
        if self.last_update is None:
            self.last_update = fix.get("last_update")
        for pt in fix.get("trail") or []:
            try:
                self.trail.append([int(pt[0]), int(pt[1])])
            except (TypeError, ValueError, IndexError):
                continue


class NeomowCoordinator:
    """Owns the cloud connection and per-mower state for one config entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        cfg: HookiiConfig,
        acct: HookiiAccount,
        mowers: list[dict[str, str]],
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.cfg = cfg
        self.acct = acct
        self.mowers: dict[str, MowerState] = {}
        self._serial_to_label: dict[str, str] = {}
        for m in mowers:
            label = m["label"]
            self.mowers[label] = MowerState(m["serial"], label, m["color"])
            self._serial_to_label[m["serial"]] = label
        self._client: HookiiCloudClient | None = None
        self._area_timer = None  # periodic zone-list retry (see async_start)
        # errCode -> localised short label (HA's configured language), loaded
        # from translations/<lang>.json in async_start; empty = English.
        self._alarm_labels: dict[str, str] = {}
        # label -> loop-time of the last robot-fix disk write (throttle).
        self._last_fix_persist: dict[str, float] = {}
        # Persist the big, slow-to-republish captures (boundary + cut paths) so
        # an HA restart does not blank the map for the minutes-to-hours until
        # the cloud next streams DEVICE_MAP_V2 / ALL_PATH_LIST_V2.
        self._store_dir = hass.config.path("hookii_neomow_data")

    _PERSIST_KEYS = {
        "DEVICE_MAP_V2": "device_map",
        "ALL_PATH_LIST_V2": "path_list",
        "ALL_PATH_INDEX_V2": "path_index",
        # Persist the mowing-zone list too, so it survives restarts even while a
        # mower is busy (calendar/param times out mid-mow) - otherwise every
        # restart blanks available_regions until the mower next docks.
        "AREAS": "areas",
    }

    async def async_start(self) -> None:
        """Load persisted captures, then connect to the Hookii cloud."""
        await self._async_load_alarm_labels()
        await self.hass.async_add_executor_job(self._load_persisted)
        self._client = HookiiCloudClient(self.cfg, self.acct, self._on_cloud_message)
        # paho's connect + loop_start are blocking-ish; run off the loop.
        await self.hass.async_add_executor_job(self._client.start)
        _LOGGER.info(
            "hookii cloud client started for %d mower(s)", len(self.mowers)
        )
        # Populate the mowing-zone list in the background (REST map/data; doesn't
        # block startup and survives the rare MQTT DEVICE_MAP_V2 never arriving).
        self.hass.async_create_task(self.async_refresh_areas())
        # The calendar/param zone fetch returns code=37 (timeout) while a mower is
        # actively mowing, so a mower BUSY at startup would keep only its last
        # region forever. Retry every 10 min for mowers with no zone list yet - it
        # succeeds the next time that mower is docked/idle, then stops retrying it.
        # Fixes "available_regions has only the last mowed zone" (Saku/johnniemalm).
        # Must be a coroutine function: HA awaits those in the event loop. The
        # previous plain sync lambda was dispatched to an executor THREAD, where
        # hass.async_create_task raises RuntimeError - a full traceback in the
        # log on every 10-min tick (~5k error lines/day).
        self._area_timer = async_track_time_interval(
            self.hass,
            self._async_retry_empty_areas,
            timedelta(minutes=10),
        )

    async def _async_load_alarm_labels(self) -> None:
        """Load the per-code alarm labels in HA's configured language, so
        `alarm_label` reads e.g. 'Løftet (822)' on a Danish installation.
        Falls back to the built-in English labels on any problem."""
        language = self.hass.config.language or "en"
        if language == "en":
            return
        try:
            strings = await async_get_translations(
                self.hass, language, "entity", {DOMAIN}
            )
        except Exception:  # noqa: BLE001 - labels are cosmetic, never fatal
            _LOGGER.debug("could not load %s alarm labels", language, exc_info=True)
            return
        # The translated attribute state reads "<label> (<code>)" so the UI keeps
        # showing the number; strip that suffix - _resolve_alarm adds the code.
        n = len(_LABEL_TRANSLATION_PREFIX)
        labels: dict[str, str] = {}
        for key, text in strings.items():
            if key.startswith(_LABEL_TRANSLATION_PREFIX) and text:
                code = key[n:]
                labels[code] = text.removesuffix(f" ({code})")
        self._alarm_labels = labels

    async def _async_retry_empty_areas(self, _now) -> None:
        """10-min timer callback: retry zone fetch for mowers still missing zones."""
        await self.async_refresh_areas(only_empty=True)

    async def async_stop(self) -> None:
        if self._area_timer is not None:
            self._area_timer()
            self._area_timer = None
        if self._client is not None:
            await self.hass.async_add_executor_job(self._client.stop)
            self._client = None
        # Flush the very latest robot fix for every mower so a planned restart
        # (HA update, host reboot) reopens on the exact last-known position.
        for label, state in self.mowers.items():
            if state.robot_x is not None and state.robot_y is not None:
                await self.hass.async_add_executor_job(
                    self._persist, label, "STATUS_FIX", state.robot_fix()
                )

    async def async_refresh_areas(
        self, label: str | None = None, only_empty: bool = False
    ) -> None:
        """Refresh the cached mowing-zone list (REST calendar/param) for one or all
        mowers. Best-effort: failures leave the previous cache intact.

        ``only_empty=True`` skips mowers that already have a zone list - used by the
        10-min retry timer so a mower that was busy at startup gets retried until it
        next docks (calendar/param succeeds when idle), without re-hitting the API
        for mowers already resolved.
        """
        if self._client is None:
            return
        items = (
            [(label, self.mowers[label])]
            if label is not None and label in self.mowers
            else list(self.mowers.items())
        )
        for lbl, state in items:
            if only_empty and state.areas:
                continue
            try:
                areas = await self.hass.async_add_executor_job(
                    self._client.get_areas, state.serial
                )
            except Exception:  # noqa: BLE001
                _LOGGER.exception("[%s] area refresh failed", lbl)
                continue
            if areas:
                state.areas = areas
                self._schedule_persist(lbl, "AREAS", areas)
                async_dispatcher_send(
                    self.hass, f"{SIGNAL_MOWER_UPDATED}_{self.entry_id}", lbl, "light"
                )

    @property
    def client(self) -> HookiiCloudClient | None:
        return self._client

    def set_snapshot(self, label: str, data: bytes) -> None:
        """Store a freshly captured camera image and notify the camera entity."""
        state = self.mowers.get(label)
        if state is None:
            return
        state.snapshot = data
        state.snapshot_at = _now_iso()
        # Mirror into status so the snapshot_fresh binary_sensor (which reads the
        # status dict) sees it. Set when the IMAGE arrives, so the dashboard card
        # appears exactly then and auto-hides 30s later (the ~1.5s STATUS stream
        # re-evaluates the sensor, flipping it off just after the 30s mark).
        state.status["ha_snapshot_at"] = state.snapshot_at
        async_dispatcher_send(
            self.hass, f"{SIGNAL_MOWER_UPDATED}_{self.entry_id}", label, "light"
        )

    def _load_persisted(self) -> None:
        for label, state in self.mowers.items():
            for msg_type, attr in self._PERSIST_KEYS.items():
                path = os.path.join(self._store_dir, f"{label}_{msg_type}.json")
                if not os.path.exists(path):
                    continue
                try:
                    with open(path, encoding="utf-8") as fh:
                        setattr(state, attr, json.load(fh))
                    setattr(state, f"{attr}_at", _now_iso())
                except (OSError, ValueError) as err:
                    _LOGGER.warning("load %s failed: %s", path, err)
            # Restore the last-known robot position + trail so the map opens on
            # the mower's last reported spot even if it is offline at startup.
            fix_path = os.path.join(self._store_dir, f"{label}_STATUS_FIX.json")
            if os.path.exists(fix_path):
                try:
                    with open(fix_path, encoding="utf-8") as fh:
                        state.restore_fix(json.load(fh))
                except (OSError, ValueError) as err:
                    _LOGGER.warning("load %s failed: %s", fix_path, err)

    def _maybe_persist_fix(self, state: MowerState) -> None:
        """Throttled disk write of the last-known robot fix (see async_stop for
        the flush-on-shutdown that always captures the final position)."""
        now = self.hass.loop.time()
        if now - self._last_fix_persist.get(state.label, 0.0) < _FIX_PERSIST_THROTTLE_S:
            return
        self._last_fix_persist[state.label] = now
        self._schedule_persist(state.label, "STATUS_FIX", state.robot_fix())

    def _persist(self, label: str, msg_type: str, payload: dict) -> None:
        try:
            os.makedirs(self._store_dir, exist_ok=True)
            final = os.path.join(self._store_dir, f"{label}_{msg_type}.json")
            # Unique tmp per write: bursts of the same (label, msg_type) land on
            # different SyncWorker threads and would otherwise race the same
            # .tmp -> os.replace then fails "No such file" for the loser.
            tmp = f"{final}.{os.getpid()}.{uuid4().hex}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            os.replace(tmp, final)
        except OSError as err:
            _LOGGER.warning("persist %s/%s failed: %s", label, msg_type, err)
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass

    def _schedule_persist(self, label: str, msg_type: str, payload: dict) -> None:
        self.hass.async_add_executor_job(self._persist, label, msg_type, payload)

    # ---- cloud message ingress ----------------------------------------

    def _on_cloud_message(self, serial: str, payload: dict) -> None:
        """Called from paho's network thread - marshal onto the HA loop."""
        self.hass.loop.call_soon_threadsafe(self._handle, serial, payload)

    # Message types that change the LARGE map geometry (boundary/paths) and
    # justify pushing a full snapshot to card subscribers. Everything else
    # (STATUS, NOTICE_ALARM) only moves the robot/status -> light delta.
    _FULL_GEOMETRY_TYPES = {
        "DEVICE_MAP_V2",
        "ALL_PATH_LIST_V2",
        "ALL_PATH_INDEX_V2",
        "REGION_TASK",
    }

    @callback
    def _handle(self, serial: str, payload: dict) -> None:
        label = self._serial_to_label.get(serial)
        if not label:
            return
        state = self.mowers[label]
        if self._apply(state, payload):
            kind = (
                "full"
                if payload.get("msgType") in self._FULL_GEOMETRY_TYPES
                else "light"
            )
            async_dispatcher_send(
                self.hass, f"{SIGNAL_MOWER_UPDATED}_{self.entry_id}", label, kind
            )

    def _raise_alarm(self, state: MowerState) -> None:
        """Mark the mower's alarm active with its code, label and description."""
        code, label = _resolve_alarm(state.status, self._alarm_labels)
        state.status["ha_alarm_active"] = True
        state.status["ha_alarm_code"] = code
        state.status["ha_alarm_label"] = label
        state.status["ha_alarm_description"] = _ERRCODE_DESCRIPTION.get(str(code)) or None

    def _apply(self, state: MowerState, payload: dict[str, Any]) -> bool:
        """Update one mower from a decoded payload. Returns True if changed."""
        msg_type = payload.get("msgType", "?")
        # Diagnostic: which cloud message types actually reach this account.
        # STATUS streams continuously; the map/path captures are rare + slow,
        # so "Waiting for map data" is ambiguous without this. Enable via
        #   logger: {logs: {custom_components.hookii_neomow: debug}}
        _LOGGER.debug("[%s] inbound cloud msg: %s", state.label, msg_type)

        if msg_type == "STATUS":
            # The cloud client already normalised this message's raw STATUS.
            # Accumulate it into the persistent per-mower status by merging
            # non-null fields, so a sparse packet can't blank a sensor and the
            # latest value of every field is always present. (Assignment-merge,
            # NOT setdefault - the values must track the newest message.)
            incoming = payload.get("data", {}).get("STATUS", {})
            if isinstance(incoming, dict):
                for k, v in incoming.items():
                    if v is not None:
                        state.status[k] = v
            parsed = geometry.parse_status(state.status)
            if not parsed:
                # Even without a position fix, a STATUS refresh can carry new
                # battery/work fields the entities want - signal a change.
                return bool(state.status)
            state.robot_x = parsed["x"]
            state.robot_y = parsed["y"]
            state.heading = parsed["heading"]
            state.battery = parsed["battery"]
            state.work_status = parsed["work_status"]
            state.online_status = parsed["online_status"]
            state.last_update = parsed["last_update"] or _now_iso()
            if not state.trail or (
                abs(state.trail[-1][0] - parsed["x"]) > TRAIL_MIN_MOVE_CM
                or abs(state.trail[-1][1] - parsed["y"]) > TRAIL_MIN_MOVE_CM
            ):
                state.trail.append([parsed["x"], parsed["y"]])
            # Persist the last-known position (throttled) so it survives an HA
            # restart while the mower is offline - the "find my mower" fix.
            self._maybe_persist_fix(state)
            # Live fault detection from STATUS (2026-06-20, validated by Tor
            # triggering stop/tilt/slip on a real mower). Faults set
            # robotStatus==4 and add "1" to runStatusList - and crucially do
            # NOT fire NOTICE_ALARM, so the integration was previously blind to
            # them (the reported "Problem: ok while the mower is stuck"). Note
            # workStatus keeps reporting "working" through a slip, which is why
            # the old "clear on mowing" heuristic was wrong. Drive the alarm
            # off the live STATUS so it persists until the mower itself reports
            # a normal state again - same semantics the Hookii app shows.
            rs = state.status.get("robotStatus")
            rsl = state.status.get("runStatusList")
            halted = rs == 4 or (isinstance(rsl, list) and 1 in rsl)
            notice = state.status.get("ha_notice_errcode")
            recovered = (
                state.status.get("ha_is_charging")
                or state.status.get("ha_state") == "mowing"
            )
            # Docking/charging NOTICE faults (_DOCKING_CODES) leave the mower
            # docked-but-idle, so they must persist until it is actually OK again
            # (charging/mowing) - a halt-cleared check would drop them too early.
            # Motion-halt faults (stop/tilt/slip) clear as soon as the halt
            # clears, so we don't keep a stale alarm after the user resets it.
            notice_persists = (
                notice is not None and str(notice) in _DOCKING_CODES and not recovered
            )
            if halted or notice_persists:
                self._raise_alarm(state)
            else:
                state.status["ha_alarm_active"] = False
                state.status["ha_alarm_code"] = None
                state.status["ha_alarm_label"] = None
                state.status["ha_alarm_description"] = None
                state.status["ha_notice_errcode"] = None
                state.status["ha_notice_at"] = None
            return True

        if msg_type == "NOTICE_ALARM":
            # NOTICE_ALARM is an unread-notice SUMMARY, NOT a flat alarm:
            #   {"total": N, "latestNotice": {...}, "noticeList": [{...}]}
            # Each notice carries the real errCode + i18n title/content keys +
            # serialNumber + createTime. When total==0 it is just {"total": 0}
            # (no unread) - which earlier looked like "just a count" and left the
            # integration blind to NOTICE-only faults (e.g. docking 516). The
            # code is in the MQTT data all along; it just lives one level down.
            na = payload.get("data", {}).get("NOTICE_ALARM", {})
            latest = None
            if isinstance(na, dict) and na.get("total"):
                latest = na.get("latestNotice")
                if not isinstance(latest, dict):
                    nl = na.get("noticeList")
                    latest = nl[0] if isinstance(nl, list) and nl else None
            err = ct = None
            if isinstance(latest, dict):
                # The summary is per-device, but guard on serial anyway so a
                # stray notice can't raise an alarm on the wrong mower.
                sn = latest.get("serialNumber")
                if not sn or sn == state.serial:
                    err = latest.get("errCode")
                    ct = latest.get("createTime")
            if not err or not ct:
                return True
            if state.last_notice_at is None:
                # First NOTICE_ALARM since start: baseline only, don't raise a
                # phantom alarm for a pre-existing unread notice.
                state.last_notice_at = ct
                return True
            if ct <= state.last_notice_at:
                # Stale/duplicate (createTime is China-time "Y-m-d H:M:S", so a
                # lexicographic compare is chronological) - ignore.
                return True
            state.last_notice_at = ct
            if str(err) in _NON_FAULT_CODES:
                # A status/account notice ("Charging", "Mowing resumed",
                # "Mower goes online", ...) - not a fault, so it must neither
                # raise the alarm nor relabel a later halt.
                return True
            # A genuinely new fault. Remember it (+ when); the STATUS handler
            # owns clearing it once the mower recovers (docking alarms persist).
            state.status["ha_notice_errcode"] = str(err)
            state.status["ha_notice_at"] = ct
            self._raise_alarm(state)
            return True

        # NOTE on duplicate suppression below: the cloud RE-BROADCASTS the
        # "capture" messages (ALL_PATH_INDEX_V2, REGION_TASK, sometimes
        # DEVICE_MAP_V2) continuously - roughly every 1.5s per docked mower -
        # NOT "rarely" as first assumed. Without content-equality guards every
        # dup dispatched a full-geometry websocket push to every map card
        # (50-150 KB x ~0.7/s x mowers x cards - the flood that got phone
        # clients disconnected) AND re-persisted identical JSON to disk.
        # Each re-broadcast carries a fresh top-level `ts` envelope stamp, so
        # equality must ignore it (verified live: consecutive payloads differ
        # ONLY in .ts).

        def _same(existing: dict | None, incoming: dict) -> bool:
            if not existing:
                return False
            volatile = ("ts", "msgId", "messageId")
            a = {k: v for k, v in existing.items() if k not in volatile}
            b = {k: v for k, v in incoming.items() if k not in volatile}
            return a == b

        if msg_type == "DEVICE_MAP_V2":
            if _same(state.device_map, payload):
                return False
            # Blank-republish guard (parity with ALL_PATH_LIST_V2 below): the
            # cloud occasionally re-broadcasts an empty/degenerate map. Don't let
            # it wipe a boundary we already captured - in memory AND on disk -
            # which used to blank the card until the next (rare) real map.
            new_b = geometry.extract_boundary(payload)
            if not (new_b["mowing"] or new_b["exclusion"]):
                existing_b = geometry.extract_boundary(state.device_map)
                if existing_b["mowing"] or existing_b["exclusion"]:
                    return False
            if state.device_map_at is None:
                # One-time, default-level: lets a user confirm the map boundary
                # actually arrived (vs the card's "Waiting for map data") without
                # turning on debug logging. The map is pushed rarely + slowly, so
                # this can lag the first telemetry by minutes-to-hours.
                _LOGGER.info(
                    "[%s] first DEVICE_MAP_V2 received - map boundary now available",
                    state.label,
                )
            state.device_map = payload
            state.device_map_at = _now_iso()
            self._schedule_persist(state.label, "DEVICE_MAP_V2", payload)
            return True

        if msg_type == "ALL_PATH_LIST_V2":
            if _same(state.path_list, payload):
                return False
            new_count = geometry.path_point_count(payload)
            existing = geometry.path_point_count(state.path_list)
            # The 10% guard only protects against a blank republish of the SAME
            # zone. The path is sent per zone (regionIndex), and a new zone
            # starts short - comparing it with the previous zone's full path
            # rejected every small zone, so the card kept showing the first
            # zone's path forever (issue #12).
            new_region = geometry.path_region_index(payload)
            old_region = geometry.path_region_index(state.path_list)
            new_zone = (
                new_count > 0
                and new_region is not None
                and old_region is not None
                and new_region != old_region
            )
            if not existing or new_zone or new_count >= existing * 0.10:
                state.path_list = payload
                state.path_list_at = _now_iso()
                self._schedule_persist(state.label, "ALL_PATH_LIST_V2", payload)
                return True
            return False

        if msg_type == "ALL_PATH_INDEX_V2":
            if _same(state.path_index, payload):
                return False
            state.path_index = payload
            state.path_index_at = _now_iso()
            self._schedule_persist(state.label, "ALL_PATH_INDEX_V2", payload)
            return True

        if msg_type == "REGION_TASK":
            if _same(state.region_task, payload):
                return False
            state.region_task = payload
            return True

        return False
