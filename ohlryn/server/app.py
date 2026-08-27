"""FastAPI transport over the application-owned live observation reader."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Mapping
from pathlib import Path

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect

from ohlryn.server.dto import SnapshotDTO, SnapshotMessageDTO, delta_between
from ohlryn.server.registry import RuntimeRegistry


def create_app(
    runtimes: Mapping[str, Path],
    *,
    poll_interval_seconds: float = 1.0,
) -> FastAPI:
    """Create a read-only API over runtime paths fixed at assembly time."""

    if not math.isfinite(poll_interval_seconds) or poll_interval_seconds <= 0:
        raise ValueError("poll interval must be positive")
    registry = RuntimeRegistry(runtimes)
    app = FastAPI(title="Ohlryn observation API", version="1")
    app.state.runtime_registry = registry
    app.state.poll_interval_seconds = poll_interval_seconds

    @app.get("/api/v1/runtimes/{runtime_id}/snapshot", response_model=SnapshotDTO)
    async def get_snapshot(runtime_id: str) -> SnapshotDTO:
        reader = registry.get(runtime_id)
        if reader is None:
            raise HTTPException(status_code=404, detail="runtime is not registered")
        return SnapshotDTO.from_observation(runtime_id, await reader.snapshot())

    @app.websocket("/api/v1/runtimes/{runtime_id}/ws")
    async def observe_runtime(websocket: WebSocket, runtime_id: str) -> None:
        reader = registry.get(runtime_id)
        if reader is None:
            await websocket.close(code=4404, reason="runtime is not registered")
            return
        await websocket.accept()
        try:
            previous = SnapshotDTO.from_observation(runtime_id, await reader.snapshot())
            await websocket.send_json(SnapshotMessageDTO(snapshot=previous).model_dump(mode="json"))
            while True:
                try:
                    message = await asyncio.wait_for(
                        websocket.receive(), timeout=poll_interval_seconds
                    )
                except TimeoutError:
                    message = None
                if message is not None:
                    if message["type"] == "websocket.disconnect":
                        return
                    continue
                current = SnapshotDTO.from_observation(runtime_id, await reader.snapshot())
                if current.revision == previous.revision:
                    continue
                delta = delta_between(previous, current)
                await websocket.send_json(delta.model_dump(mode="json", exclude_none=True))
                previous = current
        except WebSocketDisconnect:
            return

    return app


__all__ = ["create_app"]
