#!/usr/bin/env python3
"""Private HA ingress Gate Vision capture and owner-reviewed labelling.

On-demand snapshots use one fixed HA camera and local cropped storage only.
No public host port, GPS, switch, cover or motor calls.
Supervisor ingress authenticates; CSRF protects state-changing POSTs.
"""
import asyncio
import hmac
import json
import os
from pathlib import Path
import secrets
import time

from aiohttp import ClientSession, ClientTimeout, web
from ha_gate_dataset import CAMERA
from ha_porch_dataset import PorchDataset

PORT = 9132
HTML = Path("/usr/share/nginx/html/porch-review.html")
API = "http://supervisor/core/api"
CAPTURE_COOLDOWN_SECONDS = 3


async def capture_from_ha():
    """Get a fresh frame only from the configured local HA camera."""
    token = os.environ.get("SUPERVISOR_TOKEN", "")
    if not token:
        raise RuntimeError("supervisor_token_unavailable")
    auth = {"Authorization": "Bearer " + token}
    frame_headers = {**auth, "Cache-Control": "no-cache", "Pragma": "no-cache"}
    async with ClientSession(timeout=ClientTimeout(total=26)) as session:
        async with session.get(
            API + "/camera_proxy/" + CAMERA, headers=frame_headers,
            params={"_": str(time.time_ns())},
        ) as response:
            if response.status != 200:
                raise RuntimeError("camera_capture_failed")
            if response.content_length is not None and response.content_length > 6_000_000:
                raise ValueError("camera_image_too_large")
            jpeg = await response.read()
        # Optional metadata, never a prerequisite for a short-lived OPEN event.
        sun = "unknown"
        try:
            async with session.get(API + "/states/sun.sun", headers=auth, timeout=3) as response:
                if response.status == 200:
                    state = await response.json()
                    sun = str(state.get("state", "unknown"))[:24]
        except Exception:
            pass
    return jpeg, sun


def create_app(dataset=None, capture_frame=None):
    dataset = dataset if dataset is not None else PorchDataset()
    csrf = secrets.token_urlsafe(32)
    app = web.Application(client_max_size=2048)
    app["dataset"] = dataset
    app["capture_frame"] = capture_frame if capture_frame is not None else capture_from_ha
    app["last_manual_capture"] = None
    app["capture_lock"] = asyncio.Lock()

    async def page(request):
        nonce = secrets.token_urlsafe(20)
        source = HTML.read_text(encoding="utf-8")
        body = source.replace("__CSP_NONCE__", nonce)
        response = web.Response(text=body, content_type="text/html", charset="utf-8")
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; "
            "script-src 'nonce-" + nonce + "'; connect-src 'self'; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
        )
        return response

    async def listing(request):
        stats = dataset.stats()
        mode = request.query.get("mode", "pending")
        if mode not in ("pending", "all", "OCCUPIED", "EMPTY"):
            raise web.HTTPBadRequest()
        try:
            offset = max(0, int(request.query.get("offset", "0")))
        except ValueError:
            raise web.HTTPBadRequest() from None
        samples, total = (dataset.review_queue(120), stats["unverified"]) if mode == "pending" else dataset.labelled_queue(None if mode == "all" else mode, offset)
        return web.json_response(
            {
                "enabled": dataset.enabled,
                "counts": {
                    "pending": stats["unverified"],
                    "open": stats["occupied"],
                    "closed": stats["empty"],
                    "legacy": stats.get("legacy_samples", 0),
                },
                "samples": samples,
                "day": dataset.model("above_horizon")[0],
                "night": dataset.model("below_horizon")[0],
                "day_policy": dataset.policy("above_horizon"),
                "night_policy": dataset.policy("below_horizon"),
                "total": total,
                "csrf": csrf,
                "scope": "manual_labels_only",
            },
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    async def photo(request):
        sid = request.match_info["sample_id"]
        try:
            jpeg = dataset.review_photo(sid, reviewed=request.query.get("reviewed") == "1")
        except (ValueError, OSError):
            raise web.HTTPNotFound(text="Gambar tiada atau sudah disahkan") from None
        return web.Response(body=jpeg, content_type="image/jpeg", headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        })

    async def label(request):
        provided = request.headers.get("X-Porch-Review-CSRF", "")
        if not hmac.compare_digest(provided, csrf):
            raise web.HTTPForbidden(text="Sesi tidak sah")
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            payload = await request.json()
        except (ValueError, json.JSONDecodeError):
            raise web.HTTPBadRequest(text="JSON tidak sah") from None
        if not isinstance(payload, dict) or set(payload) not in ({"id", "label"}, {"id", "label", "expected"}):
            raise web.HTTPBadRequest(text="Permintaan tidak sah")
        sid, value = payload["id"], payload["label"]
        expected = payload.get("expected")
        if (not isinstance(sid, str) or value not in ("OCCUPIED", "EMPTY", "UNKNOWN")
                or ("expected" in payload and expected not in ("OCCUPIED", "EMPTY"))
                or (expected is None and value == "UNKNOWN")):
            raise web.HTTPBadRequest(text="Label mesti OCCUPIED atau EMPTY")
        async with app["label_lock"]:
            try:
                dataset.confirm_existing(sid, value, expected=expected)
            except ValueError:
                raise web.HTTPConflict(text="Sampel sudah disahkan, luput, atau crop lama") from None
        return web.json_response({"ok": True, "label": value},
                                 headers={"Cache-Control": "no-store"})

    async def capture(request):
        if not hmac.compare_digest(request.headers.get("X-Porch-Review-CSRF", ""), csrf):
            raise web.HTTPForbidden(text="Sesi tidak sah")
        if not dataset.enabled:
            return web.json_response({"error": "Porch learning belum diaktifkan."}, status=503)
        if request.content_length not in (None, 0):
            raise web.HTTPBadRequest(text="Snapshot tidak memerlukan input")
        async with app["capture_lock"]:
            last = app["last_manual_capture"]
            if last is not None and time.monotonic() - last < CAPTURE_COOLDOWN_SECONDS:
                return web.json_response(
                    {"error": "Terlalu cepat. Cuba semula beberapa saat lagi."},
                    status=429, headers={"Cache-Control": "no-store"})
            try:
                jpeg, sun = await app["capture_frame"]()
                sample_id = dataset.save(
                    jpeg, source="manual_request", sun=sun, return_id=True)
                if not isinstance(sample_id, str):
                    raise RuntimeError("dataset_disabled")
            except Exception:
                dataset.errors += 1
                return web.json_response(
                    {"error": "Snapshot CCTV gagal. Tiada sampel disimpan."},
                    status=503, headers={"Cache-Control": "no-store"})
            app["last_manual_capture"] = time.monotonic()
        return web.json_response(
            {"ok": True, "id": sample_id, "verified": False},
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    app["label_lock"] = asyncio.Lock()
    app.router.add_get("/", page)
    app.router.add_get("/api/list", listing)
    app.router.add_get("/api/photo/{sample_id}", photo)
    app.router.add_post("/api/label", label)
    app.router.add_post("/api/capture", capture)
    return app


if __name__ == "__main__":
    if os.environ.get("HA_PORCH_VISION", "false").lower() != "true":
        raise SystemExit("Porch dataset option disabled: no review server started")
    web.run_app(create_app(), host="127.0.0.1", port=PORT,
                access_log=None, print=None)
