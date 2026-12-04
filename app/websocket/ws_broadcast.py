"""
WebSocket fan-out for the live log stream (M10, I5, S14).

Each connection remembers which junctions its user may see (None = all, for
admins); `broadcast(..., junction_id=...)` only reaches clients allowed to see
that junction.
"""

import asyncio
import json
import logging
from typing import Any, Dict, List, Optional

from fastapi import WebSocket

logger = logging.getLogger(__name__)

MAX_CONNECTIONS = 200


class WSManager:
    def __init__(self) -> None:
        self.active: Dict[WebSocket, Optional[List[int]]] = {}

    async def connect(self, ws: WebSocket, allowed_junctions: Optional[List[int]]) -> bool:
        if len(self.active) >= MAX_CONNECTIONS:
            await ws.close(code=1013)  # try again later
            return False
        await ws.accept()
        self.active[ws] = allowed_junctions
        return True

    def disconnect(self, ws: WebSocket) -> None:
        self.active.pop(ws, None)

    async def broadcast(self, message: Any, junction_id: Optional[int] = None) -> None:
        if not self.active:
            return
        payload = json.dumps(message, default=str) if isinstance(message, (dict, list)) else str(message)
        targets = [
            ws for ws, allowed in list(self.active.items())
            if allowed is None or junction_id is None or junction_id in allowed
        ]
        results = await asyncio.gather(
            *(asyncio.wait_for(ws.send_text(payload), timeout=5) for ws in targets), return_exceptions=True
        )
        for ws, result in zip(targets, results, strict=False):
            if isinstance(result, Exception):
                self.disconnect(ws)


manager = WSManager()
