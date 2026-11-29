# -*- coding: utf-8 -*-
"""
R20 监控中继服务（FastAPI + WebSocket）

两个 WS 端点:
    /ws/agent      车端连接（唯一）：上报状态/图像、接收目标与停止指令
    /ws/dashboard  浏览器看板（多个）：接收状态/图像、发送停止请求

启动:
    python -m uvicorn main:app --host 0.0.0.0 --port 8000
"""

import asyncio
import json
import os
import struct
import time

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, FileResponse
from fastapi.staticfiles import StaticFiles

import vlm

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
DATA_DIR = os.path.join(BASE_DIR, "data")

# 车端失联阈值（秒）—— 超过就认为车掉线，看板标红
AGENT_TIMEOUT = 5.0

app = FastAPI(title="R20 Monitor Relay")


class Hub(object):
    """连接与状态中心"""

    def __init__(self):
        self.agent = None            # 车端 WebSocket（只允许一个）
        self.dashboards = set()      # 浏览器 WebSocket 集合
        self.state = {}              # 最新一帧状态
        self.last_seen = 0.0         # 最后一次收到车端消息的时间
        self.map_info = None         # 地图元数据
        self.stop_flag = False       # 当前是否处于"已请求停止"状态
        self.stream_on = False       # 是否有看板在看实时流
        # 丢帧槽：{cam: (header_bytes, jpeg_bytes)}
        # 接收循环只覆盖这里，由 _frame_pump 独立发 —— 看板慢也不会卡住收车数据
        self.pending_frames = {}
        self.dropped = 0             # 被覆盖掉的帧数（诊断用）

    # ---------- 广播 ----------
    async def broadcast_text(self, text):
        # 文本也加超时：慢看板不能拖住接收循环
        dead = []
        for ws in list(self.dashboards):
            try:
                await asyncio.wait_for(ws.send_text(text), timeout=0.5)
            except asyncio.TimeoutError:
                pass                     # 这帧跳过，不当它死了
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.dashboards.discard(ws)

    def queue_frame(self, cam, header, jpeg):
        """把最新帧放进槽里；同 cam 的旧帧直接被覆盖（这就是丢帧）"""
        if cam in self.pending_frames:
            self.dropped += 1
        self.pending_frames[cam] = (header, jpeg)

    async def _frame_pump(self):
        """独立任务：从丢帧槽取最新帧发给看板，慢就跳帧，绝不排队"""
        while True:
            try:
                if not self.pending_frames or not self.dashboards:
                    await asyncio.sleep(0.01)
                    continue

                for cam, item in list(self.pending_frames.items()):
                    self.pending_frames.pop(cam, None)
                    header, jpeg = item

                    dead = []
                    for ws in list(self.dashboards):
                        try:
                            # 单帧最多等 0.3s，超时就丢掉这帧
                            await asyncio.wait_for(
                                ws.send_bytes(header + jpeg), timeout=0.3)
                        except asyncio.TimeoutError:
                            pass
                        except Exception:
                            dead.append(ws)
                    for ws in dead:
                        self.dashboards.discard(ws)

                await asyncio.sleep(0)
            except asyncio.CancelledError:
                break
            except Exception as e:
                print("[frame_pump] %r" % (e,))
                await asyncio.sleep(0.05)

    async def broadcast_bytes(self, data):
        dead = []
        for ws in self.dashboards:
            try:
                await ws.send_bytes(data)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.dashboards.discard(ws)

    # ---------- 发给车 ----------
    async def send_agent(self, obj):
        if self.agent is None:
            return False
        try:
            await self.agent.send_text(json.dumps(obj, ensure_ascii=True))
            return True
        except Exception as e:
            print("[agent] send fail: %r" % (e,))
            self.agent = None
            return False

    # ---------- 快照 ----------
    def snapshot(self):
        return {
            "type": "snapshot",
            "map": self.map_info,
            "state": self.state,
            "agent_online": (time.time() - self.last_seen) < AGENT_TIMEOUT,
            "stop_flag": self.stop_flag,
        }


hub = Hub()


# ================================================================ VLM
async def handle_vlm(ws, obj):
    """车端请求视觉判断：调本地 Ollama，回结构化结果"""
    rid = obj.get("id", "")
    kind = obj.get("kind", "material")
    image = obj.get("image")
    text = obj.get("text")
    print("[vlm] req id=%s kind=%s img=%s" % (
        rid, kind, ('%dKB' % (len(image) * 3 / 4 / 1024)) if image else 'none'))

    t0 = time.time()
    result = await vlm.client.ask(kind, image, text)
    dt = time.time() - t0

    print("[vlm] res id=%s ok=%s in %.1fs" % (rid, result.get("ok"), dt))
    try:
        await ws.send_text(json.dumps({
            "type": "vlm_res",
            "id": rid,
            "ok": result.get("ok", False),
            "data": result,
            "elapsed": round(dt, 2),
        }, ensure_ascii=True))
    except Exception as e:
        print("[vlm] send fail: %r" % (e,))

    # 同步推给所有看板
    await hub.broadcast_text(json.dumps({
        "type": "vlm_ui",
        "id": rid,
        "data": result,
        "elapsed": round(dt, 2),
    }, ensure_ascii=True))


# ================================================================ 车端
@app.websocket("/ws/agent")
async def ws_agent(ws: WebSocket):
    await ws.accept()

    # 同一时间只保留一个车端连接
    if hub.agent is not None:
        try:
            await hub.agent.close()
        except Exception:
            pass
    hub.agent = ws
    hub.last_seen = time.time()

    print("[agent] connected from %s" % (ws.client,))
    await hub.broadcast_text(json.dumps(
        {"type": "agent_online", "online": True}))

    try:
        while True:
            msg = await ws.receive()

            if msg.get("type") == "websocket.disconnect":
                break

            hub.last_seen = time.time()

            # ---- 文本：JSON 消息 ----
            text = msg.get("text")
            if text is not None:
                try:
                    obj = json.loads(text)
                except ValueError:
                    print("[agent] bad json: %s" % text[:80])
                    continue

                mtype = obj.get("type")

                if mtype == "state":
                    hub.state = obj
                    await hub.broadcast_text(text)

                elif mtype == "ping":
                    await hub.send_agent({"type": "pong", "ts": time.time()})

                elif mtype == "ack":
                    print("[agent] ack %s ok=%s" % (obj.get("ref"), obj.get("ok")))
                    await hub.broadcast_text(text)

                elif mtype == "map":
                    hub.map_info = obj
                    await hub.broadcast_text(text)

                elif mtype == "hello":
                    print("[agent] hello: %s" % (obj,))
                    # 直接用当前 handler 的 ws 回，避免 hub.agent 指向别处
                    try:
                        await ws.send_text(json.dumps(
                            {"type": "welcome", "ts": time.time()}))
                        print("[agent] welcome sent")
                    except Exception as e:
                        print("[agent] welcome fail: %r" % (e,))

                elif mtype == "vlm_req":
                    # 异步处理，不阻塞接收循环
                    asyncio.create_task(handle_vlm(ws, obj))

                continue

            # ---- 二进制：图像帧，丢进槽里（由 _frame_pump 异步发，不阻塞这里）----
            data = msg.get("bytes")
            if data is not None:
                try:
                    hlen = struct.unpack("<I", data[:4])[0]
                    header = data[:4 + hlen]
                    jpeg = data[4 + hlen:]
                    cam = json.loads(header[4:].decode("utf-8")).get("cam", "?")
                    hub.queue_frame(cam, header, jpeg)
                except Exception:
                    pass          # 解析不了就丢掉这一帧，绝不影响接收

    except WebSocketDisconnect:
        pass
    except Exception as e:
        print("[agent] error: %s" % e)
    finally:
        if hub.agent is ws:
            hub.agent = None
        print("[agent] disconnected")
        await hub.broadcast_text(json.dumps(
            {"type": "agent_online", "online": False}))


# ================================================================ 浏览器看板
@app.websocket("/ws/dashboard")
async def ws_dashboard(ws: WebSocket):
    await ws.accept()
    hub.dashboards.add(ws)
    print("[dash] connected, total=%d" % len(hub.dashboards))

    # 连上先给一份全量快照
    try:
        await ws.send_text(json.dumps(hub.snapshot(), ensure_ascii=True))
    except Exception:
        pass

    try:
        while True:
            text = await ws.receive_text()
            try:
                obj = json.loads(text)
            except ValueError:
                continue
            mtype = obj.get("type")

            if mtype == "stop":
                hub.stop_flag = True
                ok = await hub.send_agent({"type": "stop", "id": "s%d" % int(time.time() * 1000)})
                print("[dash] stop requested, forwarded=%s" % ok)
                await hub.broadcast_text(json.dumps(
                    {"type": "stop_flag", "value": True}))

            elif mtype == "resume":
                hub.stop_flag = False
                await hub.send_agent({"type": "resume"})
                await hub.broadcast_text(json.dumps(
                    {"type": "stop_flag", "value": False}))

            elif mtype == "snapshot_req":
                await hub.send_agent({"type": "snapshot_req",
                                      "cam": obj.get("cam", "usb"),
                                      "id": obj.get("id", "")})

            elif mtype == "stream_on":
                cam = obj.get("cam", "usb")
                hub.stream_on = True
                await hub.send_agent({"type": "stream_on", "cam": cam})

            elif mtype == "stream_off":
                cam = obj.get("cam")
                hub.stream_on = False
                await hub.send_agent({"type": "stream_off", "cam": cam})

            elif mtype == "vlm_ask":
                # 看板点"判断材质" → 让车端抓一帧发回来
                await hub.broadcast_text(json.dumps({
                    "type": "vlm_ui", "data": {"ok": True, "pending": True},
                }))
                await hub.send_agent({"type": "vlm_ask",
                                      "kind": obj.get("kind", "material")})

            elif mtype == "ping":
                await ws.send_text(json.dumps({"type": "pong"}))

    except WebSocketDisconnect:
        pass
    except Exception as e:
        print("[dash] error: %s" % e)
    finally:
        hub.dashboards.discard(ws)
        print("[dash] disconnected, total=%d" % len(hub.dashboards))
        # 没有看板在线了，自动关掉实时流
        if not hub.dashboards and hub.stream_on:
            hub.stream_on = False
            await hub.send_agent({"type": "stream_off"})


# ================================================================ 静态资源
@app.get("/")
async def index():
    path = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(path):
        return FileResponse(path)
    return HTMLResponse("<h1>R20 Monitor</h1><p>static/index.html 不存在</p>")


@app.get("/api/status")
async def status():
    return hub.snapshot()


@app.get("/api/health")
async def health():
    return {
        "ok": True,
        "agent_online": (time.time() - hub.last_seen) < AGENT_TIMEOUT,
        "dashboards": len(hub.dashboards),
    }


@app.post("/api/vlm")
async def api_vlm(req: dict):
    """HTTP 版 VLM 入口（调试/备用）"""
    kind = req.get("kind", "material")
    image = req.get("image", "")
    text = req.get("text", "")
    t0 = time.time()
    result = await vlm.client.ask(kind, image, text)
    return {
        "ok": result.get("ok", False),
        "data": result,
        "elapsed": round(time.time() - t0, 2),
    }


# ================================================================ 离线检测
@app.on_event("startup")
async def on_startup():
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(STATIC_DIR, exist_ok=True)

    # 图像转发任务：从丢帧槽取最新帧发给看板（慢看板自动跳帧）
    asyncio.create_task(hub._frame_pump())
    print("[startup] frame pump started")

    # 加载地图元数据（tools/make_map.py 生成）
    map_json = os.path.join(DATA_DIR, "map.json")
    if os.path.exists(map_json):
        try:
            with open(map_json, "r", encoding="utf-8") as f:
                hub.map_info = json.load(f)
            print("[map] loaded %dx%d res=%.3f origin=%s" % (
                hub.map_info.get("w"), hub.map_info.get("h"),
                hub.map_info.get("res"), hub.map_info.get("origin")))
        except Exception as e:
            print("[map] load fail: %s" % e)
    else:
        print("[map] data/map.json 不存在，先跑 tools/make_map.py")

    async def watchdog():
        while True:
            await asyncio.sleep(1.0)
            online = (time.time() - hub.last_seen) < AGENT_TIMEOUT
            if hub.agent is not None and not online:
                # 超时没消息，但连接还挂着：通知看板异常
                await hub.broadcast_text(json.dumps({
                    "type": "agent_online", "online": False,
                    "reason": "timeout",
                }))
                hub.last_seen = time.time()  # 避免刷屏

    async def heartbeat():
        """主动给车发心跳：车端 5 秒收不到任何消息就会自停"""
        while True:
            await asyncio.sleep(2.0)
            if hub.agent is not None:
                try:
                    await hub.agent.send_text(json.dumps(
                        {"type": "pong", "ts": time.time()}))
                except Exception:
                    pass

    asyncio.create_task(watchdog())
    asyncio.create_task(heartbeat())


if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

if os.path.isdir(DATA_DIR):
    app.mount("/data", StaticFiles(directory=DATA_DIR), name="data")
