"""Tests for the owner-payout path: CDR + tariff fetch and the sensor.

Covers:
  * API client: /charger-cdrs params and /tariffs?tariffId= shapes.
  * compute_payout: tariff-based, never the CDR's driver price.
  * Coordinator: fetch once per ended session, retry while the CDR is
    missing (capped), never fail the tick, cache tariffs.
  * LastSessionPayoutSensor + TariffSensor reading the CDR's tariff.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import aiohttp
from aioresponses import aioresponses

from _helpers import make_entry

from tapelectric.api import TapElectricClient, TapElectricError
from tapelectric.coordinator import TapData, compute_payout
from tapelectric.sensor import LastSessionPayoutSensor, TariffSensor

from test_coordinator import _FakeClient, _StubCoord

BASE = "https://api.tapelectric.app"
CID = "EVB-1"

TARIFF = {
    "id": "tar_1", "costPerKwh": 0.32, "costPerStart": 0, "costPerHour": 0,
    "costPerIdleHour": 0, "currency": "EUR", "type": "Adhoc",
}


def _cdr(end="2026-12-13T05:37:35Z", energy=10.0, cid=CID, tariff_ids=("tar_1",), conn=1):
    return {
        "id": f"cdr_{end}", "chargerId": cid, "connectorId": conn,
        "startDateTime": "2026-12-13T01:45:00Z", "endDateTime": end,
        "totalEnergy": energy, "totalTimeHours": 3.9,
        "totalParkingTimeHours": 0, "tariffIds": list(tariff_ids),
        "currency": "EUR", "totalCostExVat": round(energy * 0.352, 2),
    }


def _charger():
    return [{
        "id": CID,
        "connectors": [{"id": "1", "status": "AVAILABLE"}],
        "updatedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }]


def _ended(sid="cs_1", started="2026-12-13T01:45:00Z", ended="2026-12-13T05:37:35Z", conn="1"):
    return {
        "id": sid, "charger": {"id": CID, "connectorId": conn},
        "location": {"id": "loc_x"}, "wh": 10000,
        "startedAt": started, "endedAt": ended,
    }


def _coord(**client_kw):
    client = _FakeClient(chargers=_charger(), **client_kw)
    return _StubCoord(client=client, entry=make_entry()), client


def _tick(coord):
    return asyncio.run(coord._async_update_data())


# ── API client ────────────────────────────────────────────────────────────

def test_list_charger_cdrs_sends_take_and_created_after():
    with aioresponses() as m:
        m.get(
            f"{BASE}/api/v1/charger-cdrs?createdAfter=2026-12-01T00%3A00%3A00Z&offset=0&take=50",
            payload=[_cdr()],
        )

        async def _run():
            async with aiohttp.ClientSession() as s:
                c = TapElectricClient("sk_test", s, base_url=BASE)
                return await c.list_charger_cdrs(created_after="2026-12-01T00:00:00Z")

        assert asyncio.run(_run())[0]["chargerId"] == CID


def test_get_tariff_by_id_returns_dict():
    with aioresponses() as m:
        m.get(f"{BASE}/api/v1/tariffs?tariffId=tar_1", payload=TARIFF)

        async def _run():
            async with aiohttp.ClientSession() as s:
                c = TapElectricClient("sk_test", s, base_url=BASE)
                return await c.get_tariff("tar_1")

        assert asyncio.run(_run())["costPerKwh"] == 0.32


def test_get_tariff_unwraps_list():
    with aioresponses() as m:
        m.get(f"{BASE}/api/v1/tariffs?tariffId=tar_1", payload=[TARIFF])

        async def _run():
            async with aiohttp.ClientSession() as s:
                c = TapElectricClient("sk_test", s, base_url=BASE)
                return await c.get_tariff("tar_1")

        assert asyncio.run(_run())["id"] == "tar_1"


# ── compute_payout ────────────────────────────────────────────────────────

def test_payout_is_energy_times_tariff_not_driver_price():
    # 10 kWh at 0.32 = 3.20, while the CDR says 3.52 (Tap's 10% on top).
    assert compute_payout(_cdr(energy=10.0), TARIFF) == 3.20


def test_payout_adds_start_time_and_idle_components():
    # OCPI: totalTimeHours includes parking, so 2 h total with 0.5 h
    # parking is 1.5 h charging time and 0.5 h idle time.
    tariff = {**TARIFF, "costPerStart": 0.5, "costPerHour": 0.1, "costPerIdleHour": 1.0}
    cdr = {**_cdr(energy=10.0), "totalTimeHours": 2, "totalParkingTimeHours": 0.5}
    assert compute_payout(cdr, tariff) == round(3.2 + 0.5 + 0.15 + 0.5, 2)


def test_payout_none_without_tariff_or_cdr():
    assert compute_payout(_cdr(), None) is None
    assert compute_payout(None, TARIFF) is None


# ── coordinator ───────────────────────────────────────────────────────────

def test_fetches_cdr_and_tariff_once_per_ended_session():
    coord, client = _coord(
        sessions=[_ended()], cdrs=[_cdr()], tariffs={"tar_1": TARIFF},
    )
    data = _tick(coord)
    assert data.last_session_payout(CID) == 3.20
    assert data.tariff_for(CID)["costPerKwh"] == 0.32
    assert data.tariffs == [TARIFF]
    assert client.cdr_calls == ["2026-12-13T01:45:00Z"]

    # Same last ended session: no further calls, data kept.
    data = _tick(coord)
    assert len(client.cdr_calls) == 1
    assert len(client.tariff_calls) == 1
    assert data.last_session_payout(CID) == 3.20


def test_new_ended_session_triggers_new_fetch_and_tariff_refresh():
    coord, client = _coord(
        sessions=[_ended()], cdrs=[_cdr()], tariffs={"tar_1": TARIFF},
    )
    _tick(coord)
    client._sessions = [_ended(sid="cs_2", started="2026-12-14T01:00:00Z",
                               ended="2026-12-14T03:00:00Z")]
    client._cdrs = [_cdr(end="2026-12-14T03:00:00Z", energy=20.0), _cdr()]
    data = _tick(coord)
    assert data.last_session_payout(CID) == 6.40
    assert len(client.cdr_calls) == 2
    # Tariff refetched per session, so a price change is picked up.
    assert client.tariff_calls == ["tar_1", "tar_1"]


def test_tariff_price_change_under_same_id_is_used():
    coord, client = _coord(
        sessions=[_ended()], cdrs=[_cdr()], tariffs={"tar_1": TARIFF},
    )
    _tick(coord)
    client._tariffs = {"tar_1": {**TARIFF, "costPerKwh": 0.40}}
    client._sessions = [_ended(sid="cs_2", started="2026-12-14T01:00:00Z",
                               ended="2026-12-14T03:00:00Z")]
    client._cdrs = [_cdr(end="2026-12-14T03:00:00Z", energy=10.0)]
    assert _tick(coord).last_session_payout(CID) == 4.00


def test_failed_tariff_refresh_falls_back_to_cached_tariff():
    coord, client = _coord(
        sessions=[_ended()], cdrs=[_cdr()], tariffs={"tar_1": TARIFF},
    )
    _tick(coord)
    client._tariffs = {}
    client._sessions = [_ended(sid="cs_2", started="2026-12-14T01:00:00Z",
                               ended="2026-12-14T03:00:00Z")]
    client._cdrs = [_cdr(end="2026-12-14T03:00:00Z", energy=10.0)]
    assert _tick(coord).last_session_payout(CID) == 3.20


def test_overlapping_sessions_on_two_connectors_get_their_own_cdr():
    # Connector 2 ended at 04:00 while connector 1 was still charging;
    # connector 1 ends at 05:37 but its CDR isn't there yet. The
    # connector-2 CDR must not be taken as connector 1's.
    coord, _ = _coord(
        sessions=[_ended(sid="cs_c1", ended="2026-12-13T05:37:35Z", conn="1")],
        cdrs=[_cdr(end="2026-12-13T04:00:00Z", conn=2)],
        tariffs={"tar_1": TARIFF},
    )
    assert _tick(coord).last_cdr(CID) is None


def test_cdr_closest_in_end_time_wins_on_same_connector():
    coord, _ = _coord(
        sessions=[_ended(ended="2026-12-13T05:37:35Z")],
        cdrs=[_cdr(end="2026-12-13T05:40:00Z", energy=1.0),
              _cdr(end="2026-12-13T05:37:35Z", energy=10.0)],
        tariffs={"tar_1": TARIFF},
    )
    assert _tick(coord).last_cdr(CID)["totalEnergy"] == 10.0


def test_timestamps_in_different_formats_still_match():
    cdr = {**_cdr(), "endDateTime": "2026-12-13T06:37:35.1234567+01:00"}
    coord, _ = _coord(
        sessions=[_ended(ended="2026-12-13T05:37:35Z")], cdrs=[cdr],
        tariffs={"tar_1": TARIFF},
    )
    assert _tick(coord).last_session_payout(CID) == 3.20


def test_giving_up_clears_the_previous_sessions_payout():
    coord, client = _coord(
        sessions=[_ended()], cdrs=[_cdr()], tariffs={"tar_1": TARIFF},
    )
    assert _tick(coord).last_session_payout(CID) == 3.20
    client._sessions = [_ended(sid="cs_2", started="2026-12-14T01:00:00Z",
                               ended="2026-12-14T03:00:00Z")]
    client._cdrs = []
    for _ in range(coord._CDR_MAX_ATTEMPTS):
        data = _tick(coord)
    # Not the old session's 3.20 under the new session's name.
    assert data.last_session_payout(CID) is None
    # Attempt counter is dropped once the session is no longer last.
    client._sessions = [_ended(sid="cs_3", started="2026-12-15T01:00:00Z",
                               ended="2026-12-15T03:00:00Z")]
    _tick(coord)
    assert "cs_2" not in coord._cdr_attempts


def test_missing_tariff_does_not_mark_session_done():
    coord, client = _coord(sessions=[_ended()], cdrs=[_cdr()], tariffs={})
    _tick(coord)
    client._tariffs = {"tar_1": TARIFF}
    assert _tick(coord).last_session_payout(CID) == 3.20


def test_non_list_cdr_response_does_not_fail_the_tick():
    coord, client = _coord(sessions=[_ended()])

    async def _weird(**kw):
        return {"unexpected": True}

    client.list_charger_cdrs = _weird
    data = _tick(coord)
    assert data.chargers[0]["id"] == CID
    assert data.last_cdr(CID) is None


def test_cdr_not_there_yet_is_retried_then_given_up():
    coord, client = _coord(sessions=[_ended()], cdrs=[], tariffs={"tar_1": TARIFF})
    for _ in range(coord._CDR_MAX_ATTEMPTS + 3):
        data = _tick(coord)
    assert data.last_session_payout(CID) is None
    assert len(client.cdr_calls) == coord._CDR_MAX_ATTEMPTS


def test_older_cdr_is_not_matched_to_a_newer_session():
    # The only CDR ended before this session started: not its CDR.
    coord, _ = _coord(
        sessions=[_ended(started="2026-12-14T01:00:00Z", ended="2026-12-14T03:00:00Z")],
        cdrs=[_cdr(end="2026-12-13T05:37:35Z")], tariffs={"tar_1": TARIFF},
    )
    assert _tick(coord).last_cdr(CID) is None


def test_cdr_of_other_charger_is_ignored():
    coord, _ = _coord(
        sessions=[_ended()], cdrs=[_cdr(cid="OTHER")], tariffs={"tar_1": TARIFF},
    )
    assert _tick(coord).last_cdr(CID) is None


def test_cdr_fetch_error_does_not_fail_the_tick():
    coord, client = _coord(
        sessions=[_ended()], raise_cdrs=TapElectricError("boom"),
    )
    data = _tick(coord)
    assert data.chargers[0]["id"] == CID
    assert data.last_session_payout(CID) is None
    # Retried on the next tick.
    client._rcdr = None
    client._cdrs = [_cdr()]
    client._tariffs = {"tar_1": TARIFF}
    assert _tick(coord).last_session_payout(CID) == 3.20


def test_no_ended_session_means_no_cdr_call():
    coord, client = _coord(sessions=[])
    _tick(coord)
    assert client.cdr_calls == []


# ── sensors ───────────────────────────────────────────────────────────────

class _FakeCoord:
    def __init__(self, data):
        self.data = data
        self.entry = make_entry()


def _data(cdr=None, tariff=TARIFF):
    return TapData(
        chargers=[{"id": CID, "connectors": []}],
        last_cdr_by_charger={CID: cdr} if cdr else {},
        tariff_by_id={"tar_1": tariff} if tariff else {},
        tariffs=[tariff] if tariff else [],
    )


def test_payout_sensor_value_unit_and_attributes():
    s = LastSessionPayoutSensor(_FakeCoord(_data(_cdr(energy=10.0))), CID)
    assert s.unique_id == f"{CID}_last_session_payout"
    assert s.native_value == 3.20
    assert s.native_unit_of_measurement == "EUR"
    attrs = s.extra_state_attributes
    assert attrs["driver_price_ex_vat"] == 3.52
    assert attrs["cost_per_kwh"] == 0.32
    assert attrs["energy_kwh"] == 10.0
    # No driver, token or address fields leak into attributes.
    assert set(attrs) == {
        "energy_kwh", "started_at", "ended_at", "cost_per_kwh", "driver_price_ex_vat",
    }


def test_payout_sensor_empty_without_cdr():
    s = LastSessionPayoutSensor(_FakeCoord(_data(None)), CID)
    assert s.native_value is None
    assert s.extra_state_attributes == {}


def test_tariff_sensor_uses_tariff_of_last_cdr():
    s = TariffSensor(_FakeCoord(_data(_cdr())), CID)
    assert s.extra_state_attributes["costPerKwh"] == 0.32


def test_tariff_sensor_does_not_borrow_another_chargers_tariff():
    # A tariff is known (from another charger's CDR) but this charger
    # has no CDR yet: show nothing rather than someone else's tariff.
    s = TariffSensor(_FakeCoord(_data(None)), CID)
    assert s.native_value is None
