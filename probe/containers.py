"""Docker container management for probe scenarios."""

import json
import os
import re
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

# Takeoff position written into sim.properties before every dronehunter start.
_TAKEOFF_LAT = 40.347174
_TAKEOFF_LON = -111.758197
_TAKEOFF_ALT = 1350.0

# Container path that the vehicle config dir is mounted at.
_CONFIG_MOUNT_DEST = "/root/dronehunter-sim/config/loaded"


def _set_takeoff_position(container) -> None:
    """Write the hardcoded takeoff coords into the container's sim.properties before it starts.

    Finds the host-side config dir from the container's bind mounts and rewrites
    origin.latitude / origin.longitude / origin.altitude_hae in sim.properties.
    """
    binds = container.attrs.get("HostConfig", {}).get("Binds") or []
    config_dir = None
    for bind in binds:
        parts = bind.split(":")
        if len(parts) >= 2 and parts[1] == _CONFIG_MOUNT_DEST:
            config_dir = parts[0]
            break

    if not config_dir:
        print(f"  Warning: no config mount found for {container.name}, cannot set takeoff position")
        return

    props_path = os.path.join(config_dir, "sim.properties")
    if not os.path.exists(props_path):
        print(f"  Warning: {props_path} not found, cannot set takeoff position")
        return

    with open(props_path) as f:
        content = f.read()

    content = re.sub(r"^origin\.latitude=.*$", f"origin.latitude={_TAKEOFF_LAT}", content, flags=re.MULTILINE)
    content = re.sub(r"^origin\.longitude=.*$", f"origin.longitude={_TAKEOFF_LON}", content, flags=re.MULTILINE)
    content = re.sub(r"^origin\.altitude_hae=.*$", f"origin.altitude_hae={_TAKEOFF_ALT}", content, flags=re.MULTILINE)

    with open(props_path, "w") as f:
        f.write(content)

    print(f"  Takeoff position set in {props_path}")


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
                    if name in DRONEHUNTER_NAMES:
                        _set_takeoff_position(c)
                    print(f"  Starting {name}")
                    c.start()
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
        existing container.  The new container is left stopped so apply_scenario can call
        _set_takeoff_position before starting it.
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
        print(f"  Created {name} with image {self._target_image} (will start after takeoff position is set)")

    def wait_for_settle(
        self,
        expected_hangar: int,
        expected_hunters: int,
        api_client,
        base_url: str,
        settle_wait: int = 20,
    ) -> None:
        """Poll the API until it reflects the expected container counts.

        When dronehunters are expected but absent after settle_wait, sends a SkyDome
        restart command and waits 2 minutes before re-checking. Raises ProbeAbortError
        if hunters are still absent after the restart.
        """
        deadline = time.time() + settle_wait
        while time.time() < deadline:
            hangar_ok = _check_count(api_client, base_url, "/api/v2/dronehunters/hangars", expected_hangar)
            hunter_ok = _check_count(api_client, base_url, "/api/v2/dronehunters", expected_hunters)
            if hangar_ok and hunter_ok:
                print("  Service settled. Waiting 30s for background services to finish populating...")
                time.sleep(30)
                print("  Ready.")
                return
            time.sleep(2)

        if expected_hunters > 0 and not _check_count(api_client, base_url, "/api/v2/dronehunters", expected_hunters):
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
            print("  Dronehunter appeared after restart. Continuing...")
            print("  Waiting 30s for background services to finish populating...")
            time.sleep(30)
            print("  Ready.")
            return

        print(f"  Warning: service did not fully settle within {settle_wait}s, continuing anyway.")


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
