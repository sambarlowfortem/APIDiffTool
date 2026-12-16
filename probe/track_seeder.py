"""Set up datastream config and zone, then wait for the camera-sim track A90 to appear."""

import json
import time

import requests as _requests
import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


_DATASTREAM_PATH = "/datastream/config"
_TRACKS_PATH = "/api/v2/tracks"
_ZONES_PATH = "/api/v2/zones"

_REQUIRED_INPUT_CONFIG = {
    "enabled": True,
    "type": "inputStreamConfig",
    "method": "udp",
    "trackFormat": "json",
}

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
    "featureId": "xyRC99GswGU0v4v1RgVQkPQKGjUEpv86",
    "name": "probe-zone",
    "active": True,
    "shape": "Polygon",
    "floor": 10,
    "ceiling": 200,
    "path": [
        [40.344861892026245, -111.76318446476151],
        [40.34357945910341, -111.76641684685059],
        [40.33976576452039, -111.76619545081712],
        [40.33706567340934, -111.76185608856065],
        [40.33760570027653, -111.75857942726522],
        [40.340710770881316, -111.75609979169015],
        [40.34405193722699, -111.75738388868425],
        [40.34516562256883, -111.75959784901906],
        [40.344861892026245, -111.76318446476151],
    ],
    "notes": "",
    "kind": "regular",
    "polygon": {
        "type": "Feature",
        "geometry": {
            "type": "Polygon",
            "coordinates": [[
                [-111.76318446476151, 40.344861892026245],
                [-111.76641684685059, 40.34357945910341],
                [-111.76619545081712, 40.33976576452039],
                [-111.76185608856065, 40.33706567340934],
                [-111.75857942726522, 40.33760570027653],
                [-111.75609979169015, 40.340710770881316],
                [-111.75738388868425, 40.34405193722699],
                [-111.75959784901906, 40.34516562256883],
                [-111.76318446476151, 40.344861892026245],
            ]],
        },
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

        print("  [track-seeder] GET /datastream/config — checking for inputStreamConfig")
        resp = _requests.get(url, headers=headers, verify=False)
        if resp.status_code != 200:
            raise TrackSeederError(
                f"GET /datastream/config returned HTTP {resp.status_code}"
            )

        try:
            body = resp.json()
        except Exception:
            raise TrackSeederError("GET /datastream/config returned non-JSON response")

        data = body.get("data") if isinstance(body, dict) else body
        if isinstance(data, list):
            configs = data
        elif isinstance(data, dict):
            configs = [data]
        else:
            configs = []

        # Check for a correctly-configured inputStreamConfig entry
        good_config = next(
            (c for c in configs
             if isinstance(c, dict)
             and c.get("type") == "inputStreamConfig"
             and c.get("enabled") is True
             and c.get("method") == "udp"
             and c.get("trackFormat") == "json"),
            None,
        )

        if good_config is not None:
            print("  [track-seeder] inputStreamConfig already configured correctly")
            return

        any_input_config = any(
            isinstance(c, dict) and c.get("type") == "inputStreamConfig"
            for c in configs
        )
        if any_input_config:
            print("  [track-seeder] inputStreamConfig exists but settings are wrong — posting correct config")
        else:
            print("  [track-seeder] No inputStreamConfig found — posting UDP input config")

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

    def stop(self):
        """No-op — no background threads to clean up."""
        pass


def _has_a90_track(body) -> bool:
    """Return True if the tracks response contains a track with key A90."""
    if not isinstance(body, dict):
        return False
    data = body.get("data")
    return isinstance(data, dict) and "A90" in data
