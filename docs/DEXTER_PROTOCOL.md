# Optional 30 Hz Pointer-Grounding WebSocket Protocol

`FlyMouse` supports an optional low-latency visual pointer-grounding lane (configured via `pointer = "dexter"` and `dexter_url = "ws://127.0.0.1:17862/ws"` in `titan/freefall_titan.toml`).

If you do not run a separate pointer server, simply set `pointer = "off"` — the main VLM + Windows UIA (`#N`) handles all desktop interactions independently.

To plug in your own open-source grounding backend (e.g., UI-TARS, OS-Atlas, ShowUI, or a custom 30 Hz servo model), implement the following MessagePack-over-WebSocket protocol consumed by `PersistentDexterPointer` (`titan/titan_freefall_frontend.py`) and `freefall.point.dexter`:

## Handshake & Warmup (Once per Connection)

1. **Client → Server (`config`)**:
   ```json
   {"type": "config", "protocol_version": 106, "platform": "windows", "package_version": "...", "features": []}
   ```
2. **Server → Client (`server_config`)**:
   ```json
   {"type": "server_config", "model": "your-pointer-model", "hz": 30, "image_on_every_capture": true, "combine": "play_steps"}
   ```
3. **Client → Server (`view`)**:
   ```json
   {"type": "view", "display": {"x": 0, "y": 0, "w": 1280, "h": 800}, "wanted": {"x": 0, "y": 0, "w": 1280, "h": 800}}
   ```
4. **Server → Client (`view_set` or `view_refused`)**:
   ```json
   {"type": "view_set", "capture": {"x": 0, "y": 0, "w": 1280, "h": 800}}
   ```
5. **Client → Server (`warmup`)** / **Server → Client (`warmup_done`)**:
   Primes CUDA graphs / encoder caches on the first JPEG frame.

## Per-Click Servo Session

1. `session_begin` (`sid`) → `session_ready`
2. Iterative frames (`frame` JPEG + cursor position + natural-language `instruction`) → step deltas / click actions until `done` or press limit reached
3. `session_end` (`sid`) → `session_ended` (WebSocket stays warm and reused across tasks in `HotBrainWorker`)
