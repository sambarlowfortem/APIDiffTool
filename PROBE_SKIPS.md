# What the Probe Skips and Why

A complete reference for every mechanism by which the prober omits, limits, or adjusts its coverage of the SkyDome API. Grouped by layer: endpoint-level skips, method-level skips, field-level gaps, schema adjustments, and scenario routing.

---

## 1. Entire HTTP methods skipped (`skip_methods`)

These endpoints have one or more HTTP methods blocked entirely. The prober sends zero requests for the skipped combination — no baseline, no ablation, no schema recorded.

| Endpoint | Methods skipped | Why |
|---|---|---|
| `POST /api/v2/service/restart` | POST, PUT, DELETE | Executes a real system restart. Discovered the hard way after three crashes. GET/HEAD/OPTIONS are still sent (return 405). |
| `POST /api/v2/service/shutdown` | POST, PUT, DELETE | Shuts down the SkyDome Manager. Same history as restart. |
| `POST /api/v2/app/reset-system-setup` | POST | Resets admin credentials using a license key. A deliberately invalid probe key gets a 403, but a valid key would wipe admin access. Server rate-limits to 1 attempt/minute regardless. |
| `POST /api/v2/sensors/rfsensors/jam` | POST | Triggers real RF jamming hardware attached to the test instance. Infrastructure and body are defined in the registry for future manual testing. |
| `PUT /api/v2/sensors/radars/{id}` | PUT | The radar config update requires the live Fortem R40 hardware at `172.16.0.47` to accept the write. The hardware rejects the update when the prober sends it. GET and DELETE for this path still run. |
| `POST /api/v2/dronehunters/groundcontrol/radio` | POST | Firmware rejects frequency changes because the Microhard pDDL1800-AES256 reports `can_set_frequency=false`. The Angular UI guards against ever calling this; there is no server-side guard. |
| `POST /api/v2/dronehunters/groundcontrol/radio-frequency-settings` | POST | Same firmware constraint as above. The API spec incorrectly documents the required shape; the actual route requires five individual fields (`radio_id`, `frequency`, `is_frequency_hop_enabled`, `frequency_hop_threshold_db`, `hop_frequencies`). |
| `/datastream/config` in the `with_tracks` pass | POST, PUT, DELETE | The `with_tracks` pass adds extra `skip_methods` at runtime so the seeder's known-good datastream config is not disturbed during the GET probe. The base registry may list POST for this path; the skip is injected dynamically in `_filter_track_endpoints`. |

**Consequence:** For all of the above, the snapshot contains no `response_schema`, no `request_fields`, and no `outcomes` entry for the skipped method. The diff viewer therefore cannot flag changes to these endpoints' request or response shapes.

---

## 2. Endpoints excluded by scenario routing

### 2a. `containers_present` scenario only probes DroneHunter endpoints

`_filter_containers_endpoints` (probe.py:408) filters the registry to paths that start with `/api/v2/dronehunters` before running the `containers_present` matrix. Every other endpoint is only probed in `no_containers`.

**What this means:** Response schema variations for non-DroneHunter endpoints that depend on container state are never recorded. If, for example, a hangar being connected changes a radar or notification response field, that won't appear in the snapshot.

The rationale is practicality: running all ~200 endpoints twice per container scenario doubles probe time and produces noise. DroneHunter endpoints are the only ones empirically observed to change based on container state.

### 2b. `with_tracks_only` endpoints never run in `no_containers` or `containers_present`

`_exclude_with_tracks_only` (probe.py:447) removes any endpoint with `with_tracks_only: true` from normal scenario passes. These endpoints only run in the dedicated `with_tracks` pass.

The following endpoint groups are marked `with_tracks_only`:

- All of `/api/v2/sensors/cameras` and every sub-path (follow, go-to-lla, stop-follow, pixel-move, move-camera, nudge-ptz, go-to-home, go-to-preset, set-preset, zoom, set-autofocus, toggle-record, stop-record, get-thermal-settings, set-thermal-settings) — 25+ entries
- `/api/v2/tracks` family
- `/api/v2/reports/tracks` family
- `/datastream/config`

**Why:** Camera endpoints return an incomplete or schema-free response unless a live track is present and the camera is tracking it. Running them without tracks would record empty `fov` fields and trigger `get_retry_while` loops that never resolve. The `with_tracks` pass injects synthetic UDP track data via `TrackSeeder` before probing these endpoints.

**Consequence:** If `with_tracks` is explicitly excluded from `--scenarios` or the track seeder fails, none of these endpoints are recorded at all.

### 2c. `no_containers` assumes containers are already down

The prober skips the stop-and-settle-wait step for the `no_containers` scenario (probe.py:215–216). It assumes the test instance started with no containers running. If containers were running at probe startup and the prober is given `no_containers` as a scenario, the first pass runs against a state that doesn't match the scenario label. There is no check to confirm the assumption.

---

## 3. Ablation: what gets skipped or limited

Ablation (`ablation.py`) empirically determines which request fields are required by removing one field at a time and checking whether the server rejects the reduced body. Several classes of endpoint and field escape this test.

### 3a. Non-POST/PUT methods

Ablation only runs for `POST` and `PUT` (`WRITABLE_METHODS`). `GET`, `DELETE`, `PATCH`, and `HEAD` are never ablated. For `DELETE` endpoints that accept a request body (rare but possible), no field-level required/optional data is recorded.

### 3b. Array request bodies

Any endpoint whose registry body for a given method is a JSON array (not an object) is skipped with the flag `body_not_object_skipped_ablation`. You cannot remove named fields from an array. The current example:

- `PUT /api/v2/sensors/radars/relocate` — body is an array of Radar objects (also `removed_from_docs: "5.1.0"`)

### 3c. Failed baselines

If the registry example body returns a non-2xx response from the server, ablation is skipped for that endpoint+method and the flag `example_body_rejected` is set. The prober has no way to learn required fields if it can't establish a working baseline. The most common cause is a stale or incorrect example body in `endpoints.yaml`.

### 3d. Only top-level fields are ablated

The ablation loop removes one field at a time from the **top level** of the request body (ablation.py:90–106). Nested fields are never individually ablated. For example, given a body:

```json
{
  "config": { "centerFreqMhz": null, "cpi": 0.128 },
  "name": "probe-radar"
}
```

The prober tests "what if `config` is missing?" and "what if `name` is missing?", but never tests "what if `config.centerFreqMhz` is missing?". Nested required fields will only surface as required if their entire parent object is required.

### 3e. Ambiguous server responses treated as optional

In ablation, a 4xx response classifies a field as required; a 2xx classifies it as optional. Any other status (5xx, network error, etc.) is also classified as optional (ablation.py:99–100). A server that returns 500 when a required field is omitted will have that field recorded as optional.

### 3f. Param resolution failure

If the prober cannot resolve the path parameters for a parameterised endpoint (e.g. `GET /api/v2/zones/{id}` can't find an ID to use), the endpoint gets the flag `param_resolution_failed` and is skipped entirely — no matrix probe, no ablation. The snapshot entry has `exists: false` and `status: 0`.

---

## 4. Request body fields with no or limited validation

### 4a. Endpoint bodies that contain unlisted fields

The prober only sends the body defined in `endpoints.yaml`. If the actual API accepts additional optional fields not in the registry body, they are never probed. The ablation can only test fields the registry example knows about.

For example, `POST /api/v2/rules` has a registry body covering the main fields. Any undocumented optional fields accepted by that endpoint are invisible to both the ablation pass and the diff viewer.

### 4b. `set-registered-radio` requires exact hardware values

`POST /api/v2/dronehunters/groundcontrol/set-registered-radio` must be sent with `{"model": "microhard", "address": "172.16.0.47"}` — exactly these values. Using probe-placeholder values (e.g. `"model": "probe-model"`) triggers a server bug that permanently corrupts the registered-radio state, requiring a full system reset. The endpoint is not skipped — the body values are simply hardcoded to the real hardware values. This means:

- Only the Microhard model is ever tested.
- Fields like `model` and `address` are always present, so ablation will determine their required/optional status.
- The field values themselves are not varied; no other hardware model path is tested.

### 4c. Unlisted methods receive no body

When the prober sends a method that is not listed in `methods:` for an endpoint (e.g. a DELETE to a collection endpoint not listed as supporting DELETE), it sends the request with no body. If that unlisted method actually requires a body, the server's 4xx response is recorded as `listed: false, exists: false` and no body structure is ever tested.

### 4d. `hud` field in notification body is always an empty array

`POST /api/v2/system/notifications` sends `"hud": []` in the body. Since ablation removes `hud` as a top-level field (not probes its array contents), the shape and required fields of individual HUD notification entries are never tested.

---

## 5. Response schema adjustments

These are not skips — the data is recorded — but the recorded schema differs from the raw server response in ways that affect what the diff viewer sees.

### 5a. `response_field_overrides` — forced type, format stripped

Some response fields have their inferred type and/or format overridden before the schema is written to the snapshot. The override forces a specific type and strips the format (unless the override explicitly provides one). This is used where the server returns values that span multiple types in practice:

| Endpoint(s) | Fields overridden | Effect |
|---|---|---|
| `GET /api/v2/system/notifications` | `data[].title`, `data[].user` | Type forced to `string`; format stripped |
| `GET /api/v2/system/notifications/latest` | `data.title`, `data.user` | Type forced to `string`; format stripped |
| `GET /api/v2/system/notifications/audit` | `data[].title`, `data[].user` | Type forced to `string`; format stripped |
| `GET /api/v2/system/notifications/{id}` | `data.title`, `data.user` | Type forced to `string`; format stripped |

`user` holds a MongoDB user ID, an email address, or the literal `"0"` depending on which notification is the most recent. Without the override, the inferred type and format would flip between runs, generating false positives in the diff viewer.

### 5b. `post_schema_excludes` — fields stripped from POST response schema

`fov` is excluded from the POST response schema for `POST /api/v2/sensors/cameras`. When the camera is created, the server returns a partially-computed `fov` FeatureCollection that is still being populated. If this schema were recorded and compared, the diff viewer would see it change on subsequent probes as the server finishes the computation. `get_retry_while` handles the same problem on the GET side.

**What this means:** The `fov` field's presence, type, and format are not recorded in the POST response schema entry for cameras. The GET response schema (which waits for a fully-populated `fov`) is the authoritative source.

### 5c. `_sanitize_track_newpoints` — live position data replaced with `[]`

For `GET /api/v2/tracks` in the `with_tracks` scenario, any non-empty `newPoints` arrays inside track entries are replaced with `[]` before schema inference (matrix.py:230–247). `newPoints` contains live position updates that change on every probe and would generate false schema diffs between runs. The field's existence and type (`array`) are still recorded; the array's item schema is not.

### 5d. `_sanitize_dronehunter_health` — health dict contents replaced with `{}`

For `GET /api/v2/dronehunters`, the `health` dict inside each DroneHunter entry is replaced with `{}` before schema inference (matrix.py:250–267). `health` contains per-probe operational state (assignment, condition, etc.) that would cause false schema diffs. The field exists and is of type `object`, but none of its child fields are recorded in the snapshot.

### 5e. `no_auto_cleanup: true` — created notifications are not deleted

`POST /api/v2/system/notifications` has `no_auto_cleanup: true`. The probe-created notification is left in the system after the probe run (no cleanup DELETE is attempted). This slightly increases the notification list over repeated runs, which can affect schema inference for notification list endpoints if the growing list introduces new field combinations.

---

## 6. Conditions that abort the entire probe

### 6a. Dashboard data check

The probe checks `GET /api/v2/reports/dashboard` before running any scenarios. If the response has no data records, the probe aborts (probe.py:166–177). Dashboard data is populated on a 15-minute schedule by the SkyDome Manager and cannot be created manually. An empty dashboard means the recorded schema for that endpoint would be empty and useless, so the probe refuses to run at all.

### 6b. Track seeder setup failure

If the `with_tracks` pass is enabled and `TrackSeeder.setup()` fails, the entire probe exits (probe.py:271–282). The partial snapshots from already-completed scenarios are not written.

### 6c. No live tracks within timeout

If live tracks don't appear within `--track-wait-timeout` (default 60s) after the UDP sender starts, the probe exits rather than recording empty track schemas (probe.py:286–297). Same behaviour: partial snapshots are discarded.

---

## 7. Methods probed with no body for unlisted endpoints

All four methods (GET, POST, PUT, DELETE) are sent to every endpoint unless blocked by `skip_methods`. For methods not in `methods:`, the request is sent without a body regardless of whether that method would normally require one. The result is recorded as `listed: false`. This is intentional (to detect undocumented endpoints that return data), but it means:

- Undocumented POST/PUT endpoints that require a body will always return 4xx when probed this way.
- Their response schema (which would only appear on a successful 2xx) is never recorded.
- They appear in the snapshot as `exists: false` even if they are real endpoints that work with the right body.

---

## 8. Endpoints retained but not fully exercised

### 8a. `removed_from_docs` endpoints

`PUT /api/v2/sensors/radars/relocate` has `removed_from_docs: "5.1.0"`. It remains in the registry (per the rule that entries are never deleted) and is still probed. The result appears in the snapshot. The diff viewer does not specially filter these endpoints, so a removal-from-docs endpoint that stops returning 2xx will appear as a normal endpoint disappearance in the diff.

### 8b. Placeholder values in engagement endpoints

Several DroneHunter engagement endpoints use placeholder values that the server will reject:

- `POST /api/v2/dronehunters/autonomous-deploy` — `{"trackId": "probe-track-id"}`
- `POST /api/v2/dronehunters/autonomous-engage-target` — `{"trackId": "probe-track-id"}`
- `POST /api/v2/dronehunters/{id}/capture` — `{"trackId": "probe-track-id"}`
- `POST /api/v2/dronehunters/{id}/flight-command` — `{"command": "probe-command"}`
- `POST /api/v2/dronehunters/{id}/one-time-command` — `{"command": "probe-command"}`

A fake `trackId` or command value returns a 4xx from the server. These endpoints will have `example_body_rejected` set and ablation will be skipped for them. The schema on a successful engagement (2xx) is never recorded. They are included to verify the endpoint exists and to detect its removal — not to record the success response shape.
