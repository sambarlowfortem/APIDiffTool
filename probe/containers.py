"""Docker container management for probe scenarios."""

import json
import os
import time

import docker
import docker.errors
import httpx


class ProbeAbortError(Exception):
    """Raised when a scenario failure makes the entire run useless."""


CONTAINER_NAMES = ["dronehangar", "dronehunter-1", "dronehunter-2", "dronehunter-3"]
DRONEHUNTER_NAMES = ["dronehunter-1", "dronehunter-2", "dronehunter-3"]

SCENARIOS = {
    "no_containers": {
        "dronehangar": False,
        "dronehunter-1": False,
        "dronehunter-2": False,
        "dronehunter-3": False,
    },
    "containers_present": {
        "dronehangar": True,
        "dronehunter-1": True,
        "dronehunter-2": False,
        "dronehunter-3": False,
    },
}

DEFAULT_IMAGES_CONFIG = "container_images.json"

_TAKEOFF_LAT = 40.347174
_TAKEOFF_LON = -111.758197
_TAKEOFF_ALT = 1350.0


class ContainerManager:
    def __init__(
        self,
        api_version: str = None,
        images_config_path: str = DEFAULT_IMAGES_CONFIG,
    ):
        try:
            self.client = docker.from_env()
        except Exception as e:
            print(f"Warning: Docker not available ({e}). Container scenarios will be skipped.")
            self.client = None
        self._initial_states: dict[str, bool] = {}
        self._target_image: str | None = self._load_target_image(api_version, images_config_path)

    def _load_target_image(self, api_version: str | None, config_path: str) -> str | None:
        if not api_version:
            return None
        if not os.path.exists(config_path):
            print(f"Note: {config_path} not found — no version-specific container image will be applied")
            return None
        try:
            with open(config_path) as f:
                mapping = json.load(f)
        except Exception as e:
            print(f"Warning: could not read {config_path}: {e}")
            return None

        image = mapping.get(api_version)
        if image:
            print(f"Container image for v{api_version}: {image}")
        else:
            print(f"Note: no container image entry for v{api_version} in {config_path} — existing containers used as-is")
        return image

    def save_initial_state(self):
        """Record which containers are currently running."""
        if not self.client:
            return
        for name in CONTAINER_NAMES:
            try:
                c = self.client.containers.get(name)
                self._initial_states[name] = c.status == "running"
            except docker.errors.NotFound:
                self._initial_states[name] = False
            except Exception as e:
                print(f"Warning: could not check container {name}: {e}")
                self._initial_states[name] = False

    def restore_initial_state(self):
        """Restore containers to their running/stopped state at save_initial_state() time."""
        if not self.client:
            return
        for name, was_running in self._initial_states.items():
            try:
                c = self.client.containers.get(name)
                currently_running = c.status == "running"
                if was_running and not currently_running:
                    print(f"  Restoring: starting {name}")
                    c.start()
                elif not was_running and currently_running:
                    print(f"  Restoring: stopping {name}")
                    c.stop()
            except docker.errors.NotFound:
                pass
            except Exception as e:
                print(f"Warning: could not restore {name}: {e}")

    def apply_scenario(self, scenario_name: str, settle_wait: int = 20):
        """Start/stop containers to match the given scenario."""
        if not self.client:
            print(f"  [containers] Docker unavailable, skipping scenario setup")
            return

        desired = SCENARIOS.get(scenario_name)
        if desired is None:
            raise ValueError(f"Unknown scenario: {scenario_name}")

        print(f"\n--- Container scenario: {scenario_name} ---")
        for name, should_run in desired.items():
            try:
                if should_run and name in DRONEHUNTER_NAMES and self._target_image:
                    self._ensure_dronehunter_image(name)

                c = self.client.containers.get(name)
                is_running = c.status == "running"
                if should_run and not is_running:
                    print(f"  Starting {name}")
                    c.start()
                    if name in DRONEHUNTER_NAMES:
                        self._send_dronehunter_settings(c)
                elif not should_run and is_running:
                    print(f"  Stopping {name}")
                    c.stop()
                else:
                    state = "running" if is_running else "stopped"
                    print(f"  {name}: already {state}")
            except docker.errors.NotFound:
                if should_run:
                    print(f"  Warning: container {name} not found, cannot start")
            except Exception as e:
                print(f"  Warning: error managing {name}: {e}")

    def _ensure_dronehunter_image(self, name: str):
        """Recreate the named container with the target image if its current image doesn't match.

        Infrastructure config (volumes, ports, network, entrypoint) is copied from the
        existing container.  The new container is left stopped so apply_scenario can start
        it and send the settings API call.
        """
        try:
            c = self.client.containers.get(name)
        except docker.errors.NotFound:
            return

        current_image = c.attrs.get("Config", {}).get("Image", "")
        if current_image == self._target_image:
            return

        print(f"  {name}: image mismatch")
        print(f"    current : {current_image}")
        print(f"    required: {self._target_image}")
        print(f"  Recreating {name} with required image...")

        host_cfg = c.attrs.get("HostConfig", {})
        cfg = c.attrs.get("Config", {})

        if c.status == "running":
            c.stop()
        c.remove()

        hunter_id = name.rsplit("-", 1)[-1]
        original_env = {k: v for k, _, v in (e.partition("=") for e in (cfg.get("Env") or []))}

        environment = [
            f"DH_SIM_API_PORT={original_env.get('DH_SIM_API_PORT', '8090')}",
            f"DH_SIM_WS_PORT={original_env.get('DH_SIM_WS_PORT', '8091')}",
            f"ENABLE_DH_SIM_CAMERA={original_env.get('ENABLE_DH_SIM_CAMERA', 'true')}",
            f"DRONEHUNTER_ID={hunter_id}",
            f"SKYDOME_ADDRESS={original_env.get('SKYDOME_ADDRESS', '')}",
            "MODE=",
            "TARGET_SIM_ADDRESS=",
            "TARGET_SIM_API_PORT=",
            "TARGET_SIM_WS_PORT=",
        ]

        self.client.containers.create(
            image=self._target_image,
            name=name,
            detach=True,
            entrypoint=cfg.get("Entrypoint"),
            environment=environment,
            network=host_cfg.get("NetworkMode"),
            privileged=host_cfg.get("Privileged", False),
            security_opt=host_cfg.get("SecurityOpt") or [],
            restart_policy=host_cfg.get("RestartPolicy") or {},
            ports=host_cfg.get("PortBindings") or {},
            volumes=host_cfg.get("Binds") or [],
            shm_size=host_cfg.get("ShmSize", 67108864),
        )
        print(f"  Created {name} with image {self._target_image}")

    def _send_dronehunter_settings(self, container) -> None:
        """POST settings then reboot to the dronehunter sim API on every start.

        Retries the settings call until 200 / success:true, then fires the reboot.
        The settle wait happens in wait_for_settle as normal.
        """
        name = container.name
        env = {k: v for k, _, v in (e.partition("=") for e in (container.attrs.get("Config", {}).get("Env") or []))}
        api_port = int(env.get("DH_SIM_API_PORT", "8090"))
        settings_url = f"http://localhost:{api_port}/api/v1/sim/settings"
        reboot_url = f"http://localhost:{api_port}/api/v1/sim/reboot"

        payload = {
            "airframe": "F700",
            "lock_onto_ground_track": True,
            "simulate_explosion": True,
            "skydome_address": "172.16.0.250",
            "start_position": {"lat": _TAKEOFF_LAT, "lon": _TAKEOFF_LON, "alt": _TAKEOFF_ALT},
            "target_sim_address": "0.0.0.0",
            "target_sim_api_port": 8084,
            "target_sim_ws_port": 8085,
        }

        print(f"  Sending settings to {name} sim:")
        print(f"    URL:  POST {settings_url}")
        print(f"    Body: {json.dumps(payload, indent=6)}")
        attempt = 0
        while True:
            attempt += 1
            try:
                r = httpx.post(settings_url, json=payload, timeout=10)
                print(f"  Settings attempt {attempt}: HTTP {r.status_code}  body={r.text!r}")
                if r.status_code == 200:
                    data = r.json()
                    if data.get("success"):
                        print(f"  Settings accepted by {name} sim.")
                        break
                    print(f"  success!=true, retrying...")
            except Exception as e:
                print(f"  Settings attempt {attempt}: {e}, retrying...")
            time.sleep(2)

        print(f"  Sending reboot to {name} sim:")
        print(f"    URL:  POST {reboot_url}")
        try:
            r = httpx.post(reboot_url, timeout=10)
            print(f"  Reboot response: HTTP {r.status_code}  body={r.text!r}")
        except Exception as e:
            print(f"  Warning: reboot request to {name} failed: {e}")

    def wait_for_settle(
        self,
        expected_hangar: int,
        expected_hunters: int,
        api_client,
        base_url: str,
        settle_wait: int = 20,
    ) -> None:
        """Wait settle_wait seconds, then check the API once.

        If dronehunters are visible, wait 30s for background services and return.
        If expected but missing, send a SkyDome restart and wait 2 full minutes before
        re-checking. Raises ProbeAbortError if hunters are still absent after the restart.
        """
        print(f"  Waiting {settle_wait}s for containers to settle...")
        time.sleep(settle_wait)

        hunter_ok = _check_count(api_client, base_url, "/api/v2/dronehunters", expected_hunters)

        if hunter_ok:
            print("  Dronehunter visible. Waiting 30s for background services to finish populating...")
            time.sleep(30)
            print("  Ready.")
            return

        if expected_hunters > 0:
            print(f"  Dronehunter not visible after {settle_wait}s. Sending restart command to SkyDome...")
            _restart_skydome(api_client, base_url)
            print("  Waiting 2 minutes for SkyDome to restart...")
            time.sleep(120)
            try:
                api_client._auth.login()
            except Exception as e:
                print(f"  Warning: re-login after restart failed: {e}")
            if not _check_count(api_client, base_url, "/api/v2/dronehunters", expected_hunters):
                raise ProbeAbortError(
                    "Dronehunter still not visible after SkyDome restart. "
                    "Results without a dronehunter are not useful — aborting run."
                )
            print("  Dronehunter appeared after restart. Waiting 30s for background services...")
            time.sleep(30)
            print("  Ready.")
            return

        print("  Ready.")


def _restart_skydome(api_client, base_url: str) -> None:
    """POST the restart endpoint. Uses a raw httpx call so it never enters the probe trace."""
    url = base_url.rstrip("/") + "/api/v2/service/restart"
    try:
        token = api_client._auth.get_token()
        r = httpx.post(url, headers={"Authorization": f"Bearer {token}"}, verify=False, timeout=30)
        if r.status_code == 200:
            print("  Restart command accepted.")
        else:
            print(f"  Warning: restart returned HTTP {r.status_code}")
    except Exception as e:
        print(f"  Warning: restart request failed: {e}")


def _check_count(client, base_url: str, path: str, expected: int) -> bool:
    url = base_url.rstrip("/") + path
    try:
        r = client.request("GET", url)
        if r.status_code == 200:
            data = r.json()
            items = data.get("data", data) if isinstance(data, dict) else data
            if isinstance(items, list):
                return len(items) == expected
            return expected == 0
    except Exception:
        pass
    return expected == 0
