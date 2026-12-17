"""Set up datastream config and zone, then wait for the camera-sim track A90 to appear."""

import json
import time

import requests as _requests
import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


_DATASTREAM_PATH = "/datastream/config"
_TRACKS_PATH = "/api/v2/tracks"
_ZONES_PATH = "/api/v2/zones"

_INPUT_STREAM_CONFIG_BODY = {
    "apiKey": "",
    "associateInput": False,
    "asterixSystemAreaCode": 0,
    "asterixSystemIdentificationCode": 0,
    "enabled": True,
    "fields": [],
    "host": "",
    "method": "udp",
    "password": "",
    "trackFormat": "json",
    "type": "inputStreamConfig",
    "username": "",
}

_PROBE_ZONE_BODY = {
    "featureId": "MkB8qAYzYM54ggrN6rEDB03hpNNsL1uW",
    "name": "probe-zone-for-tracks",
    "active": True,
    "shape": "Polygon",
    "floor": 10,
    "ceiling": 200,
    "path": [
        [40.34362979718179, -111.76457419231002],
        [40.34419430224989, -111.76303733789594],
        [40.34223262682315, -111.76238926675771],
        [40.34370036057365, -111.76109312448091],
        [40.34305117458396, -111.75990808011356],
        [40.34196447970703, -111.76164861402796],
        [40.34267012772392, -111.75948220479395],
        [40.34106123947441, -111.75911187842925],
        [40.34152697422934, -111.76175971193743],
        [40.339494653520205, -111.76075983075245],
        [40.339466426412486, -111.76362986007962],
        [40.341442295422354, -111.76246333203058],
        [40.34100478655816, -111.7655555571767],
        [40.34275480499019, -111.76553704085839],
        [40.341893914499366, -111.76287069103189],
        [40.34362979718179, -111.76457419231002],
    ],
    "notes": "",
    "kind": "regular",
    "polygon": {
        "type": "Feature",
        "properties": {},
        "geometry": {
            "type": "Polygon",
            "coordinates": [[
                [-111.76457419231002, 40.34362979718179],
                [-111.76303733789594, 40.34419430224989],
                [-111.76238926675771, 40.34223262682315],
                [-111.76109312448091, 40.34370036057365],
                [-111.75990808011356, 40.34305117458396],
                [-111.76164861402796, 40.34196447970703],
                [-111.75948220479395, 40.34267012772392],
                [-111.75911187842925, 40.34106123947441],
                [-111.76175971193743, 40.34152697422934],
                [-111.76075983075245, 40.339494653520205],
                [-111.76362986007962, 40.339466426412486],
                [-111.76246333203058, 40.341442295422354],
                [-111.7655555571767, 40.34100478655816],
                [-111.76553704085839, 40.34275480499019],
                [-111.76287069103189, 40.341893914499366],
                [-111.76457419231002, 40.34362979718179],
            ]],
        },
    },
    "centerOfMass": {
        "type": "Feature",
        "properties": {},
        "geometry": {
            "type": "Point",
            "coordinates": [40.34177314498333, -111.76238842144446],
        },
    },
    "styles": {
        "fillColor": "#3596F4",
        "fillOpacity": 0.1,
        "borderDash": "small",
        "borderWidth": 2,
        "labelFontSize": "small",
        "labelFontColor": "#FFFFFF",
        "labelBackgroundColor": "#000000",
        "labelBackgroundOpacity": 0.5,
    },
}


class TrackSeederError(Exception):
    """Raised when the datastream config setup or track validation fails."""


class TrackSeeder:
    """Ensures the datastream is configured for UDP input and a probe zone exists,
    then waits for the camera-sim to deliver track A90 before the probe pass runs."""

    def __init__(self, client, base_url: str, **kwargs):
        self._client = client
        self._base_url = base_url.rstrip("/")

    def setup(self):
        """Ensure a valid inputStreamConfig exists in /datastream/config, then create a probe zone."""
        self._ensure_datastream_config()
        self._create_probe_zone()

    def _ensure_datastream_config(self):
        url = self._base_url + _DATASTREAM_PATH
        token = self._client._auth.get_token()
        headers = {"Authorization": f"Bearer {token}"}

        # Clear all existing entries so we start from a known state, then POST the
        # correct inputStreamConfig. The GET response format is ambiguous (data can be
        # an empty string when no entries exist), so conditional detection is unreliable.
        print("  [track-seeder] DELETE /datastream/config — clearing all entries")
        resp = _requests.delete(url, headers=headers, verify=False)
        if resp.status_code not in (200, 204):
            raise TrackSeederError(
                f"DELETE /datastream/config returned HTTP {resp.status_code}"
            )

        print("  [track-seeder] POST /datastream/config — adding UDP inputStreamConfig")
        resp = _requests.post(url, json=_INPUT_STREAM_CONFIG_BODY, headers=headers, verify=False)
        if resp.status_code not in (200, 201):
            raise TrackSeederError(
                f"POST /datastream/config returned HTTP {resp.status_code}"
            )
        print("  [track-seeder] Datastream config posted OK")

    def _create_probe_zone(self):
        url = self._base_url + _ZONES_PATH
        token = self._client._auth.get_token()
        headers = {"Authorization": f"Bearer {token}"}

        print("  [track-seeder] POST /api/v2/zones — creating probe zone")
        resp = _requests.post(url, json=_PROBE_ZONE_BODY, headers=headers, verify=False)
        if resp.status_code not in (200, 201):
            print(f"  [track-seeder] Warning: zone creation returned HTTP {resp.status_code} (continuing)")
        else:
            print("  [track-seeder] Probe zone created OK")

    def wait_for_tracks(self, max_wait: int = 60) -> bool:
        """Poll GET /api/v2/tracks until track A90 appears or max_wait seconds elapse."""
        url = self._base_url + _TRACKS_PATH
        deadline = time.monotonic() + max_wait
        attempt = 0
        while time.monotonic() < deadline:
            attempt += 1
            try:
                token = self._client._auth.get_token()
                headers = {"Authorization": f"Bearer {token}"}
                resp = _requests.get(url, headers=headers, verify=False)
                try:
                    body = resp.json()
                except Exception:
                    body = None

                if resp.status_code == 200 and _has_a90_track(body):
                    print(f"  [track-seeder] Track A90 confirmed on attempt {attempt}")
                    return True

                print(f"  [track-seeder] attempt {attempt} — track A90 not yet present")
                print(f"    Status : {resp.status_code}")
                if isinstance(body, dict):
                    data = body.get("data")
                    if isinstance(data, dict):
                        keys = list(data.keys())
                        print(f"    Tracks : {len(keys)} present — {keys[:5]}")
                    else:
                        print(f"    Body   : {json.dumps(body)[:300]}")
                elif body is not None:
                    print(f"    Body   : {str(body)[:300]}")
                else:
                    print(f"    Body   : (non-JSON) {resp.text[:300]}")
            except Exception as e:
                print(f"  [track-seeder] attempt {attempt} — request error: {e}")

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sleep_time = min(2.0, remaining)
            print(f"  [track-seeder] retrying in {sleep_time:.1f}s… ({remaining:.0f}s remaining)")
            time.sleep(sleep_time)
        return False

    def wait_for_a90_zone(self, max_attempts: int = 10) -> bool:
        """Poll GET /api/v2/tracks until A90's currentZones[0] is a non-empty string.

        Returns True on success, False if max_attempts is exhausted.
        """
        url = self._base_url + _TRACKS_PATH
        for attempt in range(1, max_attempts + 1):
            try:
                token = self._client._auth.get_token()
                headers = {"Authorization": f"Bearer {token}"}
                resp = _requests.get(url, headers=headers, verify=False)
                body = resp.json() if resp.status_code == 200 else None
                zone = _get_a90_first_zone(body)
                if zone:
                    print(f"  [track-seeder] A90 currentZones[0] confirmed on attempt {attempt}: {zone!r}")
                    return True
                print(f"  [track-seeder] attempt {attempt}/{max_attempts} — A90 currentZones[0] not yet a valid string")
            except Exception as e:
                print(f"  [track-seeder] attempt {attempt}/{max_attempts} — request error: {e}")
            if attempt < max_attempts:
                time.sleep(2)
        return False

    def stop(self):
        """No-op — no background threads to clean up."""
        pass


def _has_a90_track(body) -> bool:
    """Return True if the tracks response contains a track with key A90."""
    if not isinstance(body, dict):
        return False
    data = body.get("data")
    return isinstance(data, dict) and "A90" in data


def _get_a90_first_zone(body) -> str:
    """Return currentZones[0] for track A90 if it is a non-empty string, else empty string."""
    if not isinstance(body, dict):
        return ""
    data = body.get("data")
    if not isinstance(data, dict):
        return ""
    a90 = data.get("A90")
    if not isinstance(a90, dict):
        return ""
    zones = a90.get("currentZones")
    if not isinstance(zones, list) or not zones:
        return ""
    first = zones[0]
    return first if isinstance(first, str) and first else ""
