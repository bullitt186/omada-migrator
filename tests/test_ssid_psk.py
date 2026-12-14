"""WPA-Personal SSIDs whose key could not be read are reported, never written (SCOPE: fail safe)."""

import json
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from omada_migrator.api_client import OmadaApiError
from omada_migrator.app import app
from omada_migrator.quirks import missing_psk
from omada_migrator.registry import ResourceEntry

SSIDS = "wireless-network/wlans/{wlanId}/ssids"
BASE = "/openapi/v1/{omadacId}/sites/{siteId}/wireless-network/wlans/{wlanId}/ssids"


class Registry:
    entry = ResourceEntry(
        SSIDS,
        list_path=BASE,
        create_path=BASE,
        update_path=BASE + "/{ssidId}",
        parent_params=["wlanId"],
    )

    def entries(self):
        return [self.entry]

    def get(self, key):
        return self.entry if key == SSIDS else None


def _controller(detail):
    """Fake controller with one WPA-Personal SSID; `detail` is the outcome of the key fetch."""
    c = AsyncMock()
    c._base_url, c._omadac_id = "https://ctl", "oid"
    c.get_paginated.return_value = [{"ssidId": "s1", "name": "Home", "security": 3, "band": 3}]
    c.get_singleton.side_effect = [detail]
    c.request.return_value = {"result": {"fileList": [{"fileName": "b"}]}}
    c.create.return_value = {}
    c.update.return_value = {}
    return c


def _events(resp):
    blocks = [b.split("\n") for b in resp.text.strip().split("\n\n")]
    return [(b[0].removeprefix("event: "), json.loads(b[1].removeprefix("data: "))) for b in blocks]


def _read_then_write(tmp_path, detail, op_type):
    ctl = _controller(detail)
    profile = {"name": "p", "type": "local", "url": "https://ctl"}
    with (
        patch("omada_migrator.app.get_connection", AsyncMock(return_value=ctl)),
        patch("omada_migrator.app.get_registry", return_value=Registry()),
        patch("omada_migrator.app.resolve_parent_values", AsyncMock(return_value=["w1"])),
        patch("omada_migrator.app.config_store.get_profile", return_value=profile),
        patch("omada_migrator.app.SNAPSHOT_DIR", tmp_path),
        patch("asyncio.sleep", AsyncMock()),
    ):
        http = TestClient(app)
        done = _events(http.get("/api/read?profile_name=p&site_id=a"))[-1][1]
        with open(done["snapshot_path"]) as f:
            ssid = json.load(f)["resources"][SSIDS]["objects"][0]
        body = {
            "target_profile": "p",
            "target_site_id": "b",
            "operations": [
                {
                    "resource_key": SSIDS,
                    "op_type": op_type,
                    "object_name": "Home",
                    "payload": ssid,
                    "target_id": "t1",
                }
            ],
        }
        plan = http.post("/api/plan", json=body).json()["plan"]
        result = _events(http.post("/api/execute", json=body))[-1][1]
    return ctl, plan, result


@pytest.mark.parametrize("op_type", ["create", "update"])
@pytest.mark.parametrize(
    "detail",
    [
        OmadaApiError("detail fetch failed"),
        {"name": "Home"},
        {"pskSetting": {"versionPsk": 2}},
        {"pskSetting": {"versionPsk": 2, "securityKey": ""}},
        {"pskSetting": None},
    ],
)
def test_unreadable_key_is_reported_and_nothing_is_written(tmp_path, detail, op_type):
    ctl, plan, result = _read_then_write(tmp_path, detail, op_type)

    ctl.create.assert_not_called()
    ctl.update.assert_not_called()
    ctl.patch.assert_not_called()
    assert result["succeeded"] == 0
    assert result["failed"] == 1
    assert result["failures"][0]["name"] == "Home"
    assert "key" in result["failures"][0]["reason"]
    assert plan[0]["blocked"] == result["failures"][0]["reason"]


@pytest.mark.parametrize("op_type", ["create", "update"])
def test_read_key_is_written_unchanged(tmp_path, op_type):
    psk = {"securityKey": "source-wlan-key", "versionPsk": 2}
    ctl, plan, result = _read_then_write(tmp_path, {"pskSetting": psk}, op_type)

    write = ctl.create if op_type == "create" else ctl.update
    assert write.call_args.args[1]["pskSetting"] == psk
    assert result == {"succeeded": 1, "failed": 0, "failures": []}
    assert "blocked" not in plan[0]


@pytest.mark.parametrize(
    "resource_key,payload",
    [
        (SSIDS, {"security": 0}),  # open network needs no key
        ("setting/lan/networks", {"security": 3}),  # not an SSID
    ],
)
def test_only_wpa_personal_ssids_need_a_key(resource_key, payload):
    assert not missing_psk(resource_key, payload)
