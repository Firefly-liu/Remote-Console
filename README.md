# Remote-Console

**给 ROS 机器人用的轻量远程监控台 + 本地 VLM 服务。**

不用在车上开 RViz，也不用一直挂着远程桌面：车端把实时状态和三路相机画面通过 WebSocket 推到浏览器，
同时把本地视觉大模型（VLM）包装成 HTTP/WS 服务，供随时调用做视觉判断。

最初为塔克 TARKBOT R20 快递分拣机器人开发（Jetson Nano / Ubuntu 18.04 / ROS Melodic / Python 2.7）。

---

## 架构

```
┌─────────────────────┐        WebSocket         ┌──────────────────────┐
│   车端（ROS 节点）   │  ──────────────────────▶ │  PC 中继（FastAPI）   │
│  robot/agent_bridge │ ◀──────────────────────  │  server/main.py      │
│                     │   状态 / 视频 / VLM 请求   │                      │
│  - /odom /scan      │                          │  ┌────────────────┐  │
│  - /joint_states    │                          │  │ 浏览器看板      │  │
│  - /usb_cam         │                          │  │ static/index   │  │
│  - /camera/*        │                          │  └────────────────┘  │
└─────────────────────┘                          │  ┌────────────────┐  │
                                                 │  │ VLM（Ollama）  │  │
                                                 │  │ server/vlm.py  │  │
                                                 │  └────────────────┘  │
                                                 └──────────────────────┘
                                                          │
                                                          ▼
                                                    ws://…/ws/dashboard
                                                       （浏览器）
```

## 设计要点

- **丢帧而不是排队。** 中继对每路相机只保留"最新一帧 JPEG"，看板再慢也不会把发送端拖死。
  这是解决"一开视频就断线"那个 bug 的关键——当时 PC 端接收循环被慢看板卡住，车端发送缓冲撑爆。
- **默认失效安全。** 车端 5 秒收不到 PC 任何消息就自动停车。
- **JPEG 压缩传视频。** 320×240 @ 10~20 fps、质量约 50，三路合计约 160 KB/s。
  换成原始帧 640×480 是每帧约 5 MB，WiFi 根本扛不住。
- **车端单线程处理 socket**（recv 轮询 + 发送队列），避免多线程同时读写同一个 WebSocket。
- **只用本地 VLM。** 视觉模型跑在操作者自己的机器上（Ollama），不把图像发往任何第三方 API。

## 目录结构

```
server/                  PC 端（Python 3）
  main.py                FastAPI 应用：/ws/agent、/ws/dashboard、/api/health、/api/vlm
  vlm.py                 VLM 客户端（Ollama HTTP），提示词预设，材质→夹爪开度映射
  start.bat              Windows 一键启动
  static/index.html      单页看板（Canvas + WebSocket）

robot/                   车端（Python 2.7 + ROS）
  agent_bridge.py        ROS 节点：采集话题、推流、转发 VLM 请求
```

## 环境要求

**车端**

- ROS Melodic（Python 2.7）
- `websocket-client`、`rospy`、`cv_bridge`、`opencv`、`numpy`
- 用到的话题：`/odom`、`/scan`、`/joint_states`、`/bat_vol`、`/usb_cam/image_raw`、
  `/camera/rgb/image_raw`、`/camera/depth/image_raw`

**PC 端**

- Python 3.8+
- `pip install fastapi uvicorn websockets httpx`
- [Ollama](https://ollama.com/) 并拉取一个支持视觉的模型，例如 `qwen3.5:4b`
  （任何支持 `/api/chat` 且带 `images` 字段的模型都能用）

## 运行

### 1. 启动 PC 中继

```bat
cd server
start.bat
```

或者手动：

```bash
python -m uvicorn main:app --host 0.0.0.0 --port 8000
```

浏览器打开 `http://127.0.0.1:8000/` 就是看板。
健康检查：`GET /api/health` 返回 `{"ok": true, "agent_online": …, "dashboards": …}`。

### 2. 启动车端节点

```bash
export PC_HOST=192.168.1.100     # 跑中继那台机器的 IP
export PC_PORT=8000
python -u agent_bridge.py
```

`PC_HOST` / `PC_PORT` 从环境变量读，换网络环境不用改代码。节点断线会自动重连。

### 3. 准备 VLM

确保 Ollama 在跑、模型已拉取：

```bash
ollama serve
ollama pull qwen3.5:4b
```

然后在看板上点按钮，或者往车端 `/vlm_ask` 话题发一条请求，节点会把当前相机画面转发过去，
中继调用模型，结果从 `/vlm_result` 回来。

`vlm.py` 里内置四种预设：

| kind | 用途 |
|---|---|
| `material` | 判断包裹外包装类型 → JSON `{package_type, confidence, note}` + 建议夹爪开度 |
| `scene` | 一句话描述画面 |
| `nl2cmd` | 自然语言转机器人指令 |
| `custom` | 任意自由提问 |

> 注意：Ollama 必须关掉思考（`think: false`），否则小模型上会慢好几倍。

## 配置说明

- `server/vlm.py` 里的 `GRIPPER_MAP` 负责把包裹类型换算成夹爪闭合角度。仓库里的数值是按
  本项目那台 5 轴机械臂实测标定的，**换硬件请重新测**。它只是"建议值"，最终用不用由机器人逻辑决定。
- 端口、视频分辨率、帧率分别在 `robot/agent_bridge.py` 的 `CAM_CFG` 和 `server/main.py` 里改。
- 看板设计成"只看不发"：可以请求 VLM 判断、可以按急停，但**不发导航目标**。

## 协议

文件里的通信就是 JSON over WebSocket，话题名、字段名都在代码里写得很直白，
换个机器人平台（比如换成 Python 3 的 ROS2 节点）时只需重写 `agent_bridge.py` 那一半。

## 许可证

MIT
