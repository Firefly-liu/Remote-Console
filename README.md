# Remote-Console

**A lightweight remote monitoring and local-VLM service for a ROS robot.**

Instead of running RViz on the robot or keeping a remote desktop session open, this project relays
the robot's live state and camera streams to a browser dashboard over WebSocket, and exposes a local
vision-language model (VLM) as an HTTP/WS service for on-demand visual judgement.

Originally built for a TARKBOT R20 parcel-sorting robot (Jetson Nano, Ubuntu 18.04, ROS Melodic, Python 2.7).

---

## Architecture

```
┌─────────────────────┐        WebSocket         ┌──────────────────────┐
│  Robot (ROS node)   │  ──────────────────────▶ │  PC relay (FastAPI)  │
│  robot/agent_bridge │ ◀──────────────────────  │  server/main.py      │
│                     │   state / video / VLM    │                      │
│  - /odom /scan      │                          │  ┌────────────────┐  │
│  - /joint_states    │                          │  │ browser board  │  │
│  - /usb_cam         │                          │  │ static/index   │  │
│  - /camera/*        │                          │  └────────────────┘  │
└─────────────────────┘                          │  ┌────────────────┐  │
                                                 │  │ VLM (Ollama)   │  │
                                                 │  │ server/vlm.py  │  │
                                                 │  └────────────────┘  │
                                                 └──────────────────────┘
                                                          │
                                                          ▼
                                                    ws://…/ws/dashboard
                                                     (browser clients)
```

Key design points:

- **Frame dropping, not queueing.** The relay keeps only the newest JPEG frame per camera; a slow
  dashboard never stalls the sender. This was the fix for a bug where enabling video killed the
  whole link.
- **Fail-safe by default.** The robot node stops the base if it receives nothing from the PC for 5 s.
- **JPEG-compressed video.** 320×240 @ 10–20 fps, quality ~50 — ~160 KB/s total for three streams.
  Raw frames at 640×480 would be ~5 MB/frame, far beyond what WiFi can carry.
- **Single-threaded socket handling** in the robot node (recv poll + send queue) to avoid concurrent
  reads/writes on one WebSocket.
- **Local VLM only.** The vision model runs on the operator's own machine through Ollama; nothing is
  sent to a third-party API.

## Repository layout

```
server/                 PC side (Python 3)
  main.py               FastAPI app: /ws/agent, /ws/dashboard, /api/health, /api/vlm
  vlm.py                VLM client (Ollama HTTP), prompt presets, package→gripper mapping
  start.bat             one-click launcher for Windows
  static/index.html     single-page dashboard (Canvas + WebSocket)

robot/                  robot side (Python 2.7 + ROS)
  agent_bridge.py       ROS node: collects topics, streams state/video, forwards VLM requests
```

## Requirements

**Robot side**

- ROS Melodic (Python 2.7)
- `websocket-client`, `rospy`, `cv_bridge`, `opencv`, `numpy`
- Topics used: `/odom`, `/scan`, `/joint_states`, `/bat_vol`, `/usb_cam/image_raw`,
  `/camera/rgb/image_raw`, `/camera/depth/image_raw`

**PC side**

- Python 3.8+
- `pip install fastapi uvicorn websockets httpx`
- [Ollama](https://ollama.com/) with a vision-capable model pulled, e.g. `qwen3.5:4b`
  (any model exposing `/api/chat` with `images` support works)

## Running

### 1. PC relay

```bat
cd server
start.bat
```

Or manually:

```bash
python -m uvicorn main:app --host 0.0.0.0 --port 8000
```

Open `http://127.0.0.1:8000/` for the dashboard.
Health check: `GET /api/health` returns `{"ok": true, "agent_online": …, "dashboards": …}`.

### 2. Robot node

```bash
export PC_HOST=192.168.1.100     # IP of the machine running the relay
export PC_PORT=8000
python -u agent_bridge.py
```

`PC_HOST` / `PC_PORT` are read from the environment, so no code edit is needed when the network
changes. The node reconnects automatically.

### 3. VLM

Make sure Ollama is running and the model is pulled:

```bash
ollama serve
ollama pull qwen3.5:4b
```

Then from the dashboard, or programmatically, publish a request to the robot's `/vlm_ask` topic.
The node forwards the current camera frame; the relay asks the model and returns the answer on
`/vlm_result`.

Prompt presets (`vlm.py`):

| kind | purpose |
|---|---|
| `material` | classify package type → JSON `{package_type, confidence, note}` + suggested gripper angle |
| `scene` | one-sentence scene description |
| `nl2cmd` | natural language → robot command |
| `custom` | any free-form question |

> Note: `think` must be disabled (`think: false`) for Ollama; otherwise inference is several times
> slower on small models.

## Configuration notes

- `server/vlm.py` keeps a `GRIPPER_MAP` that converts a package type into a gripper closing angle.
  The values in this repo are tuned for the 5-axis arm this was built on; **re-measure them for your
  own hardware.** They are only suggestions — the robot logic decides whether to use them.
- Port, stream resolutions and frame rates live in `robot/agent_bridge.py` (`CAM_CFG`) and
  `server/main.py`.
- The dashboard is intentionally read-mostly: it can request a VLM judgement and press **Stop**, but
  it does not send navigation goals.

## License

MIT
