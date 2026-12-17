#!/usr/bin/env python3
"""probe.py — API Diff Tool prober CLI.

Usage:
  python3 probe/probe.py --version 5.2.3 [--build rc1] [--base-url https://skydome.fortem] [--out results/]
"""

import argparse
import copy
import hashlib
import json
import os
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

# Allow running as `python3 probe/probe.py` from the project root
sys.path.insert(0, str(Path(__file__).parent.parent))

from probe.auth import AuthManager, AuthError
from probe.baseline import record_not_found_baseline, matches_not_found
from probe.containers import ContainerManager, SCENARIOS, ProbeAbortError
from probe.http_client import HttpClient
from probe.matrix import run_probe_matrix, A90ZoneRetryExhausted
from probe.ablation import run_ablation
from probe.registry import load_registry, RegistryError, ParamResolver
from probe.report import generate_report
from probe.formats import FORMAT_DETECTORS_VERSION
from probe.track_seeder import TrackSeeder, TrackSeederError


def load_config(config_path: str = "config.json") -> dict:
    if os.path.exists(config_path):
        with open(config_path) as f:
            return json.load(f)
    return {}


def parse_args():
    p = argparse.ArgumentParser(description="API Diff Tool — probe a running API instance")
    p.add_argument("--version", required=True, help="API version string (e.g. 5.2.3)")
    p.add_argument("--build", default=None, help="Build label (e.g. rc1, final). Prompted if not given.")
    p.add_argument("--base-url", default=None, help="Base URL of the API (e.g. https://skydome.fortem)")
    p.add_argument("--out", default="results", help="Output directory (default: results/)")
    p.add_argument("--registry", default="endpoints.yaml", help="Path to endpoints.yaml")
    p.add_argument("--schema", default="endpoints_schema.json", help="Path to registry JSON Schema")
    p.add_argument("--email", default=None, help="Login email")
    p.add_argument("--password", default=None, help="Login password")
    p.add_argument("--settle-wait", type=int, default=20, help="Seconds to wait after container state change (default: 20)")
    p.add_argument("--redact", default="", help="Comma-separated field names to mask in reports")
    p.add_argument("--scenarios", default="no_containers,containers_present",
                   help="Comma-separated scenarios to run. Container scenarios: "
                        "no_containers, containers_present, multiple_hunters. "
                        "Use 'with_tracks' to run (or exclusively run) the track-seeded pass. "
                        "Example: --scenarios with_tracks  (default: no_containers,containers_present)")
    p.add_argument("--container-images", default="container_images.json",
                   help="Path to version→image registry JSON (default: container_images.json)")
    p.add_argument("--skip-containers", action="store_true",
                   help="Skip container management (run a single probe in current state)")
    p.add_argument("--delay", type=float, default=0.0,
                   help="Seconds to sleep between requests (default: 0). Use 0.1-0.5 to reduce server load.")
    p.add_argument("--verbose", action="store_true", default=True)
    p.add_argument("--trace", action="store_true", default=False,
                   help="Include a full request-by-request trace in the HTML report (dev/debug mode)")
    p.add_argument("--skip-track-seeding", action="store_true",
                   help="Skip the track-seeded re-probe of reports/tracks endpoints")
    p.add_argument("--track-wait-timeout", type=int, default=60,
                   help="Seconds to wait for track A90 to appear before aborting (default: 60)")
    p.add_argument("--camera", choices=["simulated", "real"], default="simulated",
                   help="Camera type to add during the probe. 'simulated' uses the visionflex sim "
                        "(default); 'real' uses the infiniti_sentry at 172.16.16.9.")
    return p.parse_args()


def main():
    args = parse_args()

    # Load config.json for defaults
    cfg = load_config()

    base_url = args.base_url or cfg.get("sd_url", "").rstrip("/")
    if not base_url:
        base_url = input("Base URL [https://skydome.fortem]: ").strip() or "https://skydome.fortem"

    email = args.email or cfg.get("email", "")
    if not email:
        email = input("Email: ").strip()

    password = args.password or cfg.get("password", "")
    if not password:
        import getpass
        password = getpass.getpass("Password: ")

    build = args.build
    if not build:
        build = input("Build label (e.g. rc1, final): ").strip() or "run"

    redact_fields = set(f.strip() for f in args.redact.split(",") if f.strip())
    scenarios_to_run = [s.strip() for s in args.scenarios.split(",") if s.strip()]

    # Validate scenario names
    valid_scenarios = set(SCENARIOS) | {"with_tracks"}
    for s in scenarios_to_run:
        if s not in valid_scenarios:
            print(f"ERROR: Unknown scenario '{s}'. Valid: {', '.join(sorted(valid_scenarios))}")
            sys.exit(1)

    container_scenarios = [s for s in scenarios_to_run if s != "with_tracks"]
    run_track_pass = "with_tracks" in scenarios_to_run or not args.skip_track_seeding

    # Build run_id and output paths
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    run_id = f"{args.version}__{build}__{timestamp}"
    out_dir = os.path.join(args.out, args.version)
    os.makedirs(out_dir, exist_ok=True)
    snapshot_path = os.path.join(out_dir, f"{run_id}.json")
    report_path = os.path.join(out_dir, f"{run_id}.report.html")

    print(f"\n=== API Diff Tool Prober ===")
    print(f"Version : {args.version}")
    print(f"Build   : {build}")
    print(f"Run ID  : {run_id}")
    print(f"Base URL: {base_url}")
    print(f"Output  : {snapshot_path}")
    print()

    # Load and validate registry
    print("Loading registry...")
    try:
        registry = load_registry(args.registry, args.schema)
    except RegistryError as e:
        print(f"ERROR: {e}")
        sys.exit(1)
    print(f"Registry v{registry['registry_version']} loaded ({len(registry.get('endpoints', []))} endpoints)")

    if args.camera == "real":
        _override_camera_body(registry, {
            "name": 1,
            "controllerHostname": "172.16.16.9",
            "hardwareModel": "infiniti_sentry",
            "latitude": 40.3478,
            "longitude": -111.754519,
            "altitude": 1360.0,
            "roll": 0.0,
            "pitch": 0.0,
            "yaw": 0.0,
        })
        print("Camera  : real (infiniti_sentry @ 172.16.16.9)")
    else:
        print("Camera  : simulated (visionflex)")

    # Auth
    print("Authenticating...")
    auth = AuthManager(base_url, email, password)
    try:
        auth.login()
    except AuthError as e:
        print(f"ERROR: {e}")
        sys.exit(1)
    auth.start_auto_refresh()
    print("Authentication OK")

    captured_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    client = HttpClient(auth, delay=args.delay, trace=args.trace)

    # Reset user settings to a known baseline before any probing begins
    print("\nResetting user settings to baseline...")
    _reset_user_settings(client, base_url)

    # Not-found baseline
    print("\nRecording not-found baseline...")
    not_found_sig = record_not_found_baseline(client, base_url)
    print(f"Not-found signature: status={_sig_status(not_found_sig)}")

    # Dashboard pre-flight: data is schedule-populated and cannot be created manually.
    # Abort early rather than recording an incomplete snapshot with empty dashboard schemas.
    print("\nChecking dashboard data availability...")
    if not _check_dashboard_has_data(client, base_url):
        auth.stop_auto_refresh()
        client.close()
        print(f"\n{'='*80}")
        print("ABORT: /api/v2/reports/dashboard returned no data.")
        print()
        print("Dashboard reports are populated on a schedule and cannot be created")
        print("manually. Wait until the dashboard has at least one data set, then")
        print("re-run the probe.")
        print(f"{'='*80}")
        sys.exit(1)
    print("Dashboard data OK")

    # Container management
    containers = ContainerManager(api_version=args.version, images_config_path=args.container_images)
    if not args.skip_containers and containers.client:
        containers.save_initial_state()

    # Param resolver (shared, caches across scenarios)
    def http_fn(method, url, **kwargs):
        return client.request(method, url, **kwargs)

    param_resolver = ParamResolver(registry, http_fn)

    all_endpoint_results = []

    try:
        if not container_scenarios:
            print("\n--- No container scenarios requested (skipping to track-seeded pass) ---")
        elif args.skip_containers:
            # Run once with whatever state we're in (assumes no containers)
            print("\n--- Single probe run (no container management) ---")
            scenario = "no_containers"
            # Exclude with_tracks_only endpoints from this pass
            single_registry = _exclude_with_tracks_only(registry)
            param_resolver = ParamResolver(single_registry, http_fn)
            results = run_probe_matrix(
                client, base_url, single_registry, param_resolver, not_found_sig, scenario, args.verbose,
                retry_empty_get_max=3, retry_empty_get_delay=2,
            )
            results = run_ablation(
                client, base_url, single_registry, results, not_found_sig, scenario, args.verbose
            )
            all_endpoint_results.extend(results)
            param_resolver.cleanup_created_resources()
        else:
            for scenario in container_scenarios:
                if containers.client:
                    if scenario == "no_containers":
                        # Assume no containers are connected at probe start — skip stop/settle wait.
                        print(f"\n--- Container scenario: {scenario} (assuming already down, skipping stop/settle) ---")
                    else:
                        containers.apply_scenario(scenario, args.settle_wait)
                        expected_hangar = 1 if scenario == "containers_present" else 0
                        expected_hunters = 1 if scenario == "containers_present" else 0
                        containers.wait_for_settle(expected_hangar, expected_hunters, client, base_url, args.settle_wait)
                        if scenario == "containers_present":
                            print("  Sending rules-of-engagement preset to ensure roe object is populated...")
                            _send_roe_preset(client, base_url)
                else:
                    print(f"\n--- Scenario: {scenario} (Docker unavailable, skipping container changes) ---")

                # Reset param resolver cache between scenarios (state may differ)
                scenario_registry = _filter_containers_endpoints(registry) if scenario == "containers_present" else registry
                # Exclude with_tracks_only endpoints from all non-track scenario passes
                scenario_registry = _exclude_with_tracks_only(scenario_registry)

                if scenario != "no_containers":
                    # With-containers scenarios: probe land/drop zone endpoints first, then
                    # establish baseline zones so the dronehunter can fly, then probe the rest.
                    zone_registry = _filter_zone_endpoints(scenario_registry)
                    remaining_registry = _filter_nonzone_endpoints(scenario_registry)

                    print(f"\nProbing land/drop zone endpoints for scenario: {scenario}")
                    zone_param_resolver = ParamResolver(zone_registry, http_fn)
                    zone_results = run_probe_matrix(
                        client, base_url, zone_registry, zone_param_resolver, not_found_sig, scenario, args.verbose,
                        retry_empty_get_max=3, retry_empty_get_delay=2,
                    )
                    print(f"\nRunning ablation for land/drop zone endpoints: {scenario}")
                    zone_results = run_ablation(
                        client, base_url, zone_registry, zone_results, not_found_sig, scenario, args.verbose
                    )
                    all_endpoint_results.extend(zone_results)
                    zone_param_resolver.cleanup_created_resources()

                    print(f"\nSetting up baseline zones for scenario: {scenario}...")
                    _setup_baseline_zones(client, base_url)

                    print(f"\nProbing matrix for scenario: {scenario}")
                    param_resolver = ParamResolver(remaining_registry, http_fn)
                    results = run_probe_matrix(
                        client, base_url, remaining_registry, param_resolver, not_found_sig, scenario, args.verbose,
                        retry_empty_get_max=3, retry_empty_get_delay=2,
                    )
                    print(f"\nRunning ablation for scenario: {scenario}")
                    results = run_ablation(
                        client, base_url, remaining_registry, results, not_found_sig, scenario, args.verbose
                    )
                    all_endpoint_results.extend(results)
                    param_resolver.cleanup_created_resources()
                else:
                    param_resolver = ParamResolver(scenario_registry, http_fn)

                    print(f"\nProbing matrix for scenario: {scenario}")
                    results = run_probe_matrix(
                        client, base_url, scenario_registry, param_resolver, not_found_sig, scenario, args.verbose,
                        retry_empty_get_max=3, retry_empty_get_delay=2,
                    )
                    print(f"\nRunning ablation for scenario: {scenario}")
                    results = run_ablation(
                        client, base_url, scenario_registry, results, not_found_sig, scenario, args.verbose
                    )
                    all_endpoint_results.extend(results)
                    param_resolver.cleanup_created_resources()

    except ProbeAbortError as e:
        print(f"\nABORTED: {e}")
        sys.exit(1)
    finally:
        if not args.skip_containers and containers.client and container_scenarios:
            print("\nRestoring container state...")
            containers.restore_initial_state()

    wt_client = None  # may be created in track-seeded pass; initialised here for trace collection

    # Track-seeded pass: inject live tracks so track endpoints return real schemas
    if run_track_pass:
        print("\n--- Track-seeded probe pass (tracks + reports/tracks endpoints) ---")
        track_registry = _filter_track_endpoints(registry)
        if track_registry["endpoints"]:
            # Fresh client — avoids httpx cookie accumulation from the preceding probe run
            # causing 401s on track and datastream endpoints.
            wt_client = HttpClient(auth, delay=args.delay, trace=args.trace)
            def wt_http_fn(method, url, **kwargs):
                return wt_client.request(method, url, **kwargs)

            seeder = TrackSeeder(wt_client, base_url)
            try:
                try:
                    seeder.setup()
                except TrackSeederError as e:
                    auth.stop_auto_refresh()
                    client.close()
                    wt_client.close()
                    print(f"\n{'='*60}")
                    print(f"FATAL: Track seeder setup failed: {e}")
                    print("The with_tracks probe pass cannot run.")
                    print("Fix the datastream config issue and re-run the probe.")
                    print(f"{'='*60}")
                    sys.exit(1)

                print(f"  Waiting up to {args.track_wait_timeout}s for track A90 to appear...")
                if not seeder.wait_for_tracks(max_wait=args.track_wait_timeout):
                    auth.stop_auto_refresh()
                    client.close()
                    wt_client.close()
                    print(f"\n{'='*60}")
                    print("FATAL: Track A90 not found in GET /api/v2/tracks")
                    print(f"       within {args.track_wait_timeout}s.")
                    print("This run is not useable — track endpoints would record empty schemas.")
                    print("Check the camera sim is running and sending track A90, then re-run.")
                    print(f"{'='*60}")
                    sys.exit(1)

                print("  Waiting for A90 currentZones[0] to populate (up to 10 attempts)...")
                if not seeder.wait_for_a90_zone(max_attempts=10):
                    auth.stop_auto_refresh()
                    client.close()
                    wt_client.close()
                    print(f"\n{'='*60}")
                    print("FATAL: A90 currentZones[0] never contained a valid zone string")
                    print("       after 10 attempts.")
                    print("Ensure the probe zone overlaps the camera sim track path and re-run.")
                    print(f"{'='*60}")
                    sys.exit(1)

                track_param_resolver = ParamResolver(track_registry, wt_http_fn)
                print("\nProbing track endpoints (with live tracks)")
                try:
                    track_results = run_probe_matrix(
                        wt_client, base_url, track_registry, track_param_resolver,
                        not_found_sig, "with_tracks", args.verbose,
                        retry_empty_get_max=20, retry_empty_get_delay=0,
                    )
                except A90ZoneRetryExhausted as e:
                    auth.stop_auto_refresh()
                    client.close()
                    wt_client.close()
                    print(f"\n{'='*60}")
                    print(f"FATAL: {e}")
                    print("Ensure the probe zone overlaps the camera sim track path and re-run.")
                    print(f"{'='*60}")
                    sys.exit(1)
                print("\nRunning ablation for track endpoints")
                track_results = run_ablation(
                    wt_client, base_url, track_registry, track_results,
                    not_found_sig, "with_tracks", args.verbose,
                )
                all_endpoint_results.extend(track_results)
                track_param_resolver.cleanup_created_resources()
            finally:
                seeder.stop()
                wt_client.close()

    trace_log = client.get_trace() if args.trace else []
    auth.stop_auto_refresh()
    client.close()
    if args.trace and wt_client is not None:
        trace_log = trace_log + wt_client.get_trace()

    # Build snapshot
    snapshot = _build_snapshot(
        version=args.version,
        build=build,
        run_id=run_id,
        captured_at=captured_at,
        base_url=base_url,
        registry=registry,
        not_found_sig=not_found_sig,
        endpoint_results=all_endpoint_results,
    )

    # Write snapshot JSON (strip internal _raw_resp before writing)
    clean_snapshot = _strip_internal_fields(snapshot)
    with open(snapshot_path, "w", encoding="utf-8") as f:
        json.dump(clean_snapshot, f, indent=2, sort_keys=True)
    print(f"\nSnapshot written: {snapshot_path}")

    # Write HTML report
    generate_report(snapshot, registry, redact_fields=redact_fields, output_path=report_path,
                    trace_log=trace_log if args.trace else None)
    print(f"Report written  : {report_path}")

    print("\nDone.")


def _override_camera_body(registry: dict, body: dict):
    """Replace the POST body for /api/v2/sensors/cameras in-place."""
    for ep in registry.get("endpoints", []):
        if ep.get("path") == "/api/v2/sensors/cameras":
            ep.setdefault("body", {})["POST"] = body
            return


def _sig_status(sig: dict) -> str:
    if "status" in sig:
        return str(sig["status"])
    return str({k: v.get("status") for k, v in sig.items()})


def _build_snapshot(
    version, build, run_id, captured_at, base_url,
    registry, not_found_sig, endpoint_results
) -> dict:
    reg_sha = registry.get("_sha256", "")
    reg_path = registry.get("_yaml_path", "endpoints.yaml")

    # Copy deprecation from registry onto endpoint results
    dep_map = {}
    for ep in registry.get("endpoints", []):
        from probe.registry import resolve_deprecated
        for method in ["GET", "POST", "PUT", "DELETE"]:
            dep = resolve_deprecated(ep, method)
            if dep:
                dep_map[(ep["path"], method)] = dep

    endpoints_out = []
    for entry in endpoint_results:
        e = copy.deepcopy(entry)
        # Remove internal fields
        e.pop("_raw_resp", None)
        # Apply deprecation from registry
        key = (e.get("path"), e.get("method"))
        if key in dep_map and "deprecated" not in e:
            e["deprecated"] = dep_map[key]
        # Sort registry_flags
        e["registry_flags"] = sorted(set(e.get("registry_flags", [])))
        endpoints_out.append(e)

    return {
        "schema_version": "1.0",
        "version": version,
        "build": build,
        "run_id": run_id,
        "captured_at": captured_at,
        "base_url": base_url,
        "registry": {
            "file": os.path.basename(reg_path),
            "registry_version": registry["registry_version"],
            "sha256": reg_sha,
        },
        "format_detectors_version": FORMAT_DETECTORS_VERSION,
        "not_found_signature": not_found_sig,
        "endpoints": endpoints_out,
        # Keep _raw_resp in memory for report generation, stripped before JSON write
        "_endpoint_results_with_raw": endpoint_results,
    }


def _strip_internal_fields(snapshot: dict) -> dict:
    clean = {k: v for k, v in snapshot.items() if not k.startswith("_")}
    return clean


def _filter_containers_endpoints(registry: dict) -> dict:
    """Return a registry copy containing only endpoints that vary by container state."""
    filtered = {k: v for k, v in registry.items() if k != "endpoints"}
    filtered["endpoints"] = [
        ep for ep in registry.get("endpoints", [])
        if ep["path"].startswith("/api/v2/dronehunters")
    ]
    return filtered


def _filter_zone_endpoints(registry: dict) -> dict:
    """Return only drop-zone and land-zone endpoints."""
    filtered = {k: v for k, v in registry.items() if k != "endpoints"}
    filtered["endpoints"] = [
        ep for ep in registry.get("endpoints", [])
        if "/drop-zones" in ep["path"] or "/land-zones" in ep["path"]
    ]
    return filtered


def _filter_nonzone_endpoints(registry: dict) -> dict:
    """Return all endpoints except drop-zone and land-zone paths."""
    filtered = {k: v for k, v in registry.items() if k != "endpoints"}
    filtered["endpoints"] = [
        ep for ep in registry.get("endpoints", [])
        if "/drop-zones" not in ep["path"] and "/land-zones" not in ep["path"]
    ]
    return filtered


def _setup_baseline_zones(client, base_url: str):
    """Create a baseline drop zone and land zone, then assign both to the first dronehunter.

    This ensures the dronehunter has valid zones assigned before the main probe matrix
    runs, so endpoints that behave differently when the hunter can fly return consistent
    responses.
    """
    # Create baseline drop zone
    drop_url = base_url.rstrip("/") + "/api/v2/dronehunters/drop-zones"
    drop_body = {
        "name": "baseline-drop-zone",
        "lat": 40.347418427774244,
        "lon": -111.75820384788443,
        "alt": 1350.0,
    }
    try:
        resp = client.request("POST", drop_url, json=drop_body)
        if resp.status_code < 300:
            print("  Baseline drop zone created OK")
        else:
            print(f"  Warning: baseline drop zone creation returned {resp.status_code}")
    except Exception as e:
        print(f"  Warning: POST {drop_url} failed ({e})")

    # Create baseline land zone
    land_url = base_url.rstrip("/") + "/api/v2/dronehunters/land-zones"
    land_body = {
        "name": "baseline-land-zone",
        "lat": 40.34704842666895,
        "lon": -111.75838355589136,
        "alt": 1350.0897,
    }
    try:
        resp = client.request("POST", land_url, json=land_body)
        if resp.status_code < 300:
            print("  Baseline land zone created OK")
        else:
            print(f"  Warning: baseline land zone creation returned {resp.status_code}")
    except Exception as e:
        print(f"  Warning: POST {land_url} failed ({e})")

    # Fetch the first dronehunter ID for assignment
    hunter_id = None
    try:
        resp = client.request("GET", base_url.rstrip("/") + "/api/v2/dronehunters")
        body = resp.json()
        if isinstance(body, dict):
            data = body.get("data", [])
            if isinstance(data, list) and data:
                hunter_id = data[0].get("hunter_id")
    except Exception as e:
        print(f"  Warning: GET /api/v2/dronehunters failed ({e}) — skipping zone assignment")
        return

    if not hunter_id:
        print("  Warning: could not find hunter_id — skipping zone assignment")
        return

    # Assign drop zone
    assign_drop_url = base_url.rstrip("/") + f"/api/v2/dronehunters/{hunter_id}/drop-zones/assign"
    try:
        resp = client.request("POST", assign_drop_url, json={"name": "baseline-drop-zone"})
        if resp.status_code < 300:
            print(f"  Baseline drop zone assigned OK (hunter_id={hunter_id})")
        else:
            print(f"  Warning: drop zone assignment returned {resp.status_code}")
    except Exception as e:
        print(f"  Warning: POST {assign_drop_url} failed ({e})")

    # Assign land zone
    assign_land_url = base_url.rstrip("/") + f"/api/v2/dronehunters/{hunter_id}/land-zones/assign"
    try:
        resp = client.request("POST", assign_land_url, json={"name": "baseline-land-zone"})
        if resp.status_code < 300:
            print(f"  Baseline land zone assigned OK (hunter_id={hunter_id})")
        else:
            print(f"  Warning: land zone assignment returned {resp.status_code}")
    except Exception as e:
        print(f"  Warning: POST {assign_land_url} failed ({e})")


def _filter_track_endpoints(registry: dict) -> dict:
    """Return a registry copy for the with_tracks pass.

    Includes:
      /datastream/config                — read-only; seeder has set up exactly one config
      /api/v2/tracks                    — live track list and sub-paths
      /api/v2/reports/tracks            — historical track reports and sub-paths
      with_tracks_only: true endpoints  — sensor endpoints that need live tracks (cameras, etc.)
    """
    filtered = {k: v for k, v in registry.items() if k != "endpoints"}

    endpoints = []
    for ep in registry.get("endpoints", []):
        if ep["path"] == "/datastream/config":
            # Read-only probe: skip all write methods so the seeder's single known
            # config is not disturbed before or during the GET probe.
            ep_copy = dict(ep)
            existing_skip = set(ep_copy.get("skip_methods") or [])
            ep_copy["skip_methods"] = sorted(existing_skip | {"POST", "PUT", "DELETE"})
            endpoints.append(ep_copy)
        elif (ep["path"].startswith("/api/v2/tracks")
              or ep["path"].startswith("/api/v2/reports/tracks")
              or ep.get("with_tracks_only")):
            endpoints.append(ep)

    filtered["endpoints"] = endpoints
    return filtered


def _exclude_with_tracks_only(registry: dict) -> dict:
    """Return a registry copy with with_tracks_only endpoints removed.

    These endpoints are probed exclusively in the with_tracks pass where live
    tracks are injected, so they must not run in normal no_containers /
    containers_present scenarios.
    """
    filtered = {k: v for k, v in registry.items() if k != "endpoints"}
    filtered["endpoints"] = [
        ep for ep in registry.get("endpoints", [])
        if not ep.get("with_tracks_only")
    ]
    return filtered


def _check_dashboard_has_data(client, base_url: str) -> bool:
    """Return True if /api/v2/reports/dashboard has at least one data record."""
    url = base_url.rstrip("/") + "/api/v2/reports/dashboard"
    try:
        resp = client.request("GET", url)
        if resp.status_code >= 300:
            return False
        body = resp.json()
        if not isinstance(body, dict):
            return False
        data = body.get("data")
        if isinstance(data, list):
            return len(data) > 0
        if isinstance(data, dict):
            return len(data) > 0
        return False
    except Exception:
        return False


def _reset_user_settings(client, base_url: str):
    """GET all users, extract data[0]._id, then PUT the full known-good user settings body."""
    url_list = base_url.rstrip("/") + "/api/v2/system/users"
    try:
        resp = client.request("GET", url_list)
        body = resp.json()
        user_id = None
        if isinstance(body, dict):
            data = body.get("data", [])
            if isinstance(data, list) and data:
                user_id = data[0].get("_id")
            elif isinstance(data, dict):
                user_id = data.get("_id")
        if not user_id:
            print("  Warning: could not find user ID from GET /api/v2/system/users — skipping reset")
            return
    except Exception as e:
        print(f"  Warning: GET /api/v2/system/users failed ({e}) — skipping reset")
        return

    url_update = base_url.rstrip("/") + f"/api/v2/system/users/{user_id}"
    user_body = {
        "_id": user_id,
        "pwdReset": False, "emailReset": False, "active": True,
        "roles": [1], "smsNumber": None, "smsVerified": False,
        "eula": True, "eulaVersion": "9.15.22", "permanent": True,
        "initialized": True, "updateCenter": True,
        "fname": "tech", "lname": "user", "email": "tech@fortemtech.com",
        "prefs": {
            "maps": {
                "defaultMap": {"lat": 40.35062, "lng": -111.760567, "zoom": 14, "pitch": 1, "bearing": 0},
                "sensorMap": {"lat": None, "lng": None, "zoom": None, "pitch": None, "bearing": None},
                "zoneMap": {"lat": None, "lng": None, "zoom": None, "pitch": None, "bearing": None},
                "groundControlMap": {"lat": 40.34701864328039, "lng": -111.75802552443838, "zoom": 16.97912929340766, "pitch": None, "bearing": 0},
                "easeToCenter": True,
            },
            "waypointMissionDefaults": {
                "azm": {"enabled": False, "value": None},
                "height": {"enabled": False, "value": None},
            },
            "commandMap": {
                "center": {"lat": 40.347880687252, "lng": -111.75912355528482, "zoom": 16.768192276697437, "pitch": 0, "bearing": 0},
                "grid": {"color": "#000", "labels": "mgrs_short", "labelsVisible": True, "opacity": 0.5, "size": 500},
                "rangeRings": {"center": {"lat": None, "lng": None}, "color": "#fff", "count": 5, "opacity": 0.5, "size": 500},
                "layerVisibility": {
                    "adsb": True, "all": False, "cameras": True, "buildings": True,
                    "defensePoints": True, "distanceMarker": True, "droneHunters": True,
                    "droneHangars": True, "dropZones": True, "geoCageLabels": True,
                    "geoCages": True, "landingZones": True, "locationDroppers": True,
                    "mapGrid": True, "radarLabels": True, "radars": True, "radarTracks": True,
                    "rangeRings": False, "rfSensors": True, "rfTracks": True,
                    "trackAglPath": True, "trackData": True, "trackFocus": True,
                    "trackLabelId": True, "trackLabelSpeed": True, "trackLabelAgl": True,
                    "trackLabelDistance": True, "trackLabelRcs": True, "trackPaths": False,
                    "tracks": True, "zoneLabels": True, "zones": True,
                },
                "mapStyle": "satellite", "keepMapMoving": True, "useMapSatellite": True,
                "useMapContourLines": False, "useMapTerrain3D": False, "setupComplete": False,
            },
            "commandHud": {
                "adsb": {"position": {"x": 72, "y": 56, "corner": "bottom-right"}, "enabled": True, "visible": False},
                "camera1optical": {"position": {"x": 16, "y": 16, "corner": "top-right"}, "enabled": True, "visible": False, "size": 1},
                "camera1thermal": {"position": {"x": 32, "y": 32, "corner": "top-right"}, "enabled": True, "visible": False, "size": 1},
                "camera2optical": {"position": {"x": 16, "y": 312, "corner": "top-right"}, "enabled": True, "visible": False, "size": 1},
                "camera2thermal": {"position": {"x": None, "y": None, "corner": None}, "enabled": True, "visible": False, "size": 1},
                "demo": {"position": {"x": None, "y": None, "corner": None}, "enabled": True, "visible": False},
                "filters": {"position": {"x": 322, "y": 274, "corner": "top-left"}, "enabled": True, "visible": False},
                "hunterCamera": {"position": {"x": 88, "y": 72, "corner": "bottom-right"}, "enabled": True, "visible": False, "size": 1},
                "liveTracks": {"position": {"x": 282, "y": 16, "corner": "top-left"}, "enabled": True, "visible": True, "size": 1},
                "map": {"position": {"x": 618, "y": 16, "corner": "top-left"}, "enabled": True, "visible": True},
                "mitigation": {"position": {"x": 16, "y": 56, "corner": "bottom-left"}, "enabled": True, "visible": True, "showDrawer": True},
                "mitigationQueue": {"position": {"x": None, "y": None, "corner": None}, "enabled": True, "visible": False},
                "notifications": {"position": {"x": None, "y": None, "corner": None}, "enabled": True, "visible": True},
                "rf": {"position": {"x": 16, "y": 274, "corner": "top-left"}, "enabled": True, "visible": False, "showDrawer": False},
                "telemetry": {"position": {"x": 16, "y": 16, "corner": "top-left"}, "enabled": True, "visible": True},
            },
            "language": "en", "timeZone": "UTC", "units": "metric",
            "unitsDistance": "small", "unitsSpeed": "small",
            "mapStyle": "street", "mapLegend": True, "useMapSync": False,
            "useOnlineMaps": False, "useTooltips": True, "audioAlerts": False,
            "theme": "dark", "size": 4, "showDemoVideo": False,
        },
        "units": "metric", "unitsDistance": "small", "unitsSpeed": "small",
        "mapStyle": "street", "mapLegend": True, "useMapSync": False,
        "useOnlineMaps": False, "useTooltips": True, "audioAlerts": False,
        "theme": "dark", "size": 4, "showDemoVideo": False,
        "waypointMissionDefaults": {
            "azm": {"enabled": False, "value": None},
            "height": {"enabled": False, "value": None},
        },
        "commandMap": {
            "center": {"lat": 40.347880687252, "lng": -111.75912355528482, "zoom": 16.768192276697437, "pitch": 0, "bearing": 0},
            "grid": {"color": "#000", "labels": "mgrs_short", "labelsVisible": True, "opacity": 0.5, "size": 500},
            "rangeRings": {
                "color": "#fff", "count": 5,
                "center": {"lat": None, "lng": None},
                "opacity": 0.5, "size": 500,
            },
            "layerVisibility": {
                "adsb": True, "all": False, "cameras": True, "buildings": True,
                "defensePoints": True, "distanceMarker": True, "droneHunters": True,
                "droneHangars": True, "dropZones": True, "geoCageLabels": True,
                "geoCages": True, "landingZones": True, "locationDroppers": True,
                "mapGrid": True, "radarLabels": True, "radars": True, "radarTracks": True,
                "rangeRings": False, "rfSensors": True, "rfTracks": True,
                "trackAglPath": True, "trackData": True, "trackFocus": True,
                "trackLabelId": True, "trackLabelSpeed": True, "trackLabelAgl": True,
                "trackLabelDistance": True, "trackLabelRcs": True, "trackPaths": False,
                "tracks": True, "zoneLabels": True, "zones": True,
            },
            "mapStyle": "satellite", "keepMapMoving": True, "useMapSatellite": True,
            "useMapContourLines": False, "useMapTerrain3D": False, "setupComplete": False,
        },
        "commandHud": {
            "adsb": {"enabled": True, "position": {"x": 72, "y": 56, "corner": "bottom-right"}, "visible": False},
            "camera1optical": {"enabled": True, "position": {"x": 16, "y": 16, "corner": "top-right"}, "visible": False, "size": 1},
            "camera1thermal": {"enabled": True, "position": {"x": 32, "y": 32, "corner": "top-right"}, "visible": False, "size": 1},
            "camera2optical": {"enabled": True, "position": {"x": 16, "y": 312, "corner": "top-right"}, "visible": False, "size": 1},
            "camera2thermal": {"enabled": True, "position": {"x": None, "y": None, "corner": None}, "visible": False, "size": 1},
            "demo": {"enabled": True, "position": {"x": None, "y": None, "corner": None}, "visible": False},
            "filters": {"enabled": True, "position": {"x": 322, "y": 274, "corner": "top-left"}, "visible": False},
            "hunterCamera": {"enabled": True, "position": {"x": 88, "y": 72, "corner": "bottom-right"}, "visible": False, "size": 1},
            "liveTracks": {"enabled": True, "position": {"x": 282, "y": 16, "corner": "top-left"}, "visible": True, "size": 1},
            "map": {"enabled": True, "position": {"x": 618, "y": 16, "corner": "top-left"}, "visible": True},
            "mitigation": {"enabled": True, "position": {"x": 16, "y": 56, "corner": "bottom-left"}, "visible": True, "showDrawer": True},
            "mitigationQueue": {"enabled": True, "position": {"x": None, "y": None, "corner": None}, "visible": False},
            "notifications": {"enabled": True, "position": {"x": None, "y": None, "corner": None}, "visible": True},
            "rf": {"enabled": True, "position": {"x": 16, "y": 274, "corner": "top-left"}, "visible": False, "showDrawer": False},
            "telemetry": {"enabled": True, "position": {"x": 16, "y": 16, "corner": "top-left"}, "visible": True},
        },
    }
    try:
        resp = client.request("PUT", url_update, json=user_body)
        if resp.status_code < 300:
            print(f"  User settings reset OK (id={user_id})")
        else:
            print(f"  Warning: user settings reset returned {resp.status_code}")
    except Exception as e:
        print(f"  Warning: PUT {url_update} failed ({e})")

    # Also POST preferences to ensure groundControlMap and other prefs are fully populated
    url_prefs = base_url.rstrip("/") + "/api/v2/system/users/preferences"
    prefs_body = {
        "language": "en",
        "timeZone": "UTC",
        "maps": {
            "defaultMap": {"lat": 40.35062, "lng": -111.760567, "zoom": 14, "pitch": 1, "bearing": 0},
            "sensorMap": {"lat": None, "lng": None, "zoom": None, "pitch": None, "bearing": None},
            "zoneMap": {"lat": None, "lng": None, "zoom": None, "pitch": None, "bearing": None},
            "groundControlMap": {"lat": 40.34701864328039, "lng": -111.75802552443838, "zoom": 16.97912929340766, "pitch": None, "bearing": 0},
            "easeToCenter": True,
        },
        "units": "metric",
        "unitsDistance": "small",
        "unitsSpeed": "small",
        "mapStyle": "street",
        "mapLegend": True,
        "useMapSync": False,
        "useOnlineMaps": False,
        "useTooltips": True,
        "audioAlerts": False,
        "theme": "dark",
        "size": 4,
        "showDemoVideo": False,
        "waypointMissionDefaults": {
            "azm": {"enabled": False, "value": None},
            "height": {"enabled": False, "value": None},
        },
        "commandMap": {
            "center": {"lat": 40.347880687252, "lng": -111.75912355528482, "zoom": 16.768192276697437, "pitch": 0, "bearing": 0},
            "grid": {"color": "#000", "labels": "mgrs_short", "labelsVisible": True, "opacity": 0.5, "size": 500},
            "rangeRings": {"color": "#fff", "count": 5, "center": {"lat": None, "lng": None}, "opacity": 0.5, "size": 500},
            "layerVisibility": {
                "adsb": True, "all": False, "cameras": True, "buildings": True,
                "defensePoints": True, "distanceMarker": True, "droneHunters": True,
                "droneHangars": True, "dropZones": True, "geoCageLabels": True,
                "geoCages": True, "landingZones": True, "locationDroppers": True,
                "mapGrid": True, "radarLabels": True, "radars": True, "radarTracks": True,
                "rangeRings": False, "rfSensors": True, "rfTracks": True,
                "trackAglPath": True, "trackData": True, "trackFocus": True,
                "trackLabelId": True, "trackLabelSpeed": True, "trackLabelAgl": True,
                "trackLabelDistance": True, "trackLabelRcs": True, "trackPaths": False,
                "tracks": True, "zoneLabels": True, "zones": True,
            },
            "mapStyle": "satellite", "keepMapMoving": True, "useMapSatellite": True,
            "useMapContourLines": False, "useMapTerrain3D": False, "setupComplete": False,
        },
        "commandHud": {
            "adsb": {"enabled": True, "position": {"x": 72, "y": 56, "corner": "bottom-right"}, "visible": False},
            "camera1optical": {"enabled": True, "position": {"x": 16, "y": 16, "corner": "top-right"}, "visible": False, "size": 1},
            "camera1thermal": {"enabled": True, "position": {"x": 32, "y": 32, "corner": "top-right"}, "visible": False, "size": 1},
            "camera2optical": {"enabled": True, "position": {"x": 16, "y": 312, "corner": "top-right"}, "visible": False, "size": 1},
            "camera2thermal": {"enabled": True, "position": {"x": None, "y": None, "corner": None}, "visible": False, "size": 1},
            "demo": {"enabled": True, "position": {"x": None, "y": None, "corner": None}, "visible": False},
            "filters": {"enabled": True, "position": {"x": 322, "y": 274, "corner": "top-left"}, "visible": False},
            "hunterCamera": {"enabled": True, "position": {"x": 88, "y": 72, "corner": "bottom-right"}, "visible": False, "size": 1},
            "liveTracks": {"enabled": True, "position": {"x": 282, "y": 16, "corner": "top-left"}, "visible": True, "size": 1},
            "map": {"enabled": True, "position": {"x": 618, "y": 16, "corner": "top-left"}, "visible": True},
            "mitigation": {"enabled": True, "position": {"x": 16, "y": 56, "corner": "bottom-left"}, "visible": True, "showDrawer": True},
            "mitigationQueue": {"enabled": True, "position": {"x": None, "y": None, "corner": None}, "visible": False},
            "notifications": {"enabled": True, "position": {"x": None, "y": None, "corner": None}, "visible": True},
            "rf": {"enabled": True, "position": {"x": 16, "y": 274, "corner": "top-left"}, "visible": False, "showDrawer": False},
            "telemetry": {"enabled": True, "position": {"x": 16, "y": 16, "corner": "top-left"}, "visible": True},
        },
    }
    try:
        resp = client.request("POST", url_prefs, json=prefs_body)
        if resp.status_code < 300:
            print(f"  User preferences POST OK")
        else:
            print(f"  Warning: user preferences POST returned {resp.status_code}")
    except Exception as e:
        print(f"  Warning: POST {url_prefs} failed ({e})")


def _send_roe_preset(client, base_url: str):
    """GET dronehunters, find first hunter_id, POST rules-of-engagement to ensure roe is populated."""
    url_list = base_url.rstrip("/") + "/api/v2/dronehunters"
    try:
        resp = client.request("GET", url_list)
        body = resp.json()
        hunter_id = None
        if isinstance(body, dict):
            data = body.get("data", [])
            if isinstance(data, list) and data:
                hunter_id = data[0].get("hunter_id")
        if not hunter_id:
            print("  Warning: could not find hunter_id from GET /api/v2/dronehunters — skipping RoE preset")
            return
    except Exception as e:
        print(f"  Warning: GET /api/v2/dronehunters failed ({e}) — skipping RoE preset")
        return

    url_roe = base_url.rstrip("/") + f"/api/v2/dronehunters/{hunter_id}/set-rules-of-engagement"
    roe_body = {
        "acquire_targets": False,
        "default_mission": "DEFEND",
        "weapons_enabled": False,
        "override_global": False,
    }
    try:
        resp = client.request("POST", url_roe, json=roe_body)
        if resp.status_code < 300:
            print(f"  Rules-of-engagement preset sent OK (hunter_id={hunter_id})")
        else:
            print(f"  Warning: RoE preset returned {resp.status_code} (hunter_id={hunter_id})")
    except Exception as e:
        print(f"  Warning: POST {url_roe} failed ({e})")


if __name__ == "__main__":
    main()
