#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
agent_bridge.py — R20 车端与 PC 监控中继的桥接节点

设计要点：
  * **单线程处理 WebSocket**（recv 轮询 + 发送队列），避免多线程同时操作 socket
  * 其他线程只往 send_q 放消息，不直接 send
  * 5 秒收不到 PC 任何消息 / 连接断开 → 自动停车（失联保护）
  * 三路视频：usb（夹爪相机）/ astra_rgb / astra_depth（转伪彩色）

启动:
  export PC_HOST=192.168.1.100
  python -u agent_bridge.py
"""

import json
import math
import os
import struct
import threading
import time
import base64

try:
    from Queue import Queue, Empty
except ImportError:
    from queue import Queue, Empty

import rospy
import websocket
from geometry_msgs.msg import PoseWithCovarianceStamped, Twist
from sensor_msgs.msg import Image, JointState
from std_msgs.msg import Float32, String

try:
    import numpy as np
    from cv_bridge import CvBridge
    import cv2
    HAS_CV = True
except Exception:
    HAS_CV = False

# ---------------------------------------------------------------- 配置
PC_HOST = os.environ.get('PC_HOST', '192.168.1.100')
PC_PORT = int(os.environ.get('PC_PORT', '8000'))
WS_URL = 'ws://%s:%d/ws/agent' % (PC_HOST, PC_PORT)

LOST_TIMEOUT = 5.0
PING_INTERVAL = 30.0
STATE_RATE = 10.0

# 每路相机的输出参数
CAM_CFG = {
    'usb':        {'w': 320, 'h': 240, 'fps': 20.0, 'quality': 50},
    'astra_rgb':  {'w': 320, 'h': 240, 'fps': 10.0, 'quality': 50},
    'astra_depth': {'w': 320, 'h': 240, 'fps': 10.0, 'quality': 55},
}
DEPTH_MAX_MM = 4000.0

ARM_JOINTS = ['arm_joint_1', 'arm_joint_2', 'arm_joint_3',
              'arm_joint_4', 'arm_joint_5']
GRIPPER_JOINT = 'gripper_right_knuckle_joint'

# ---------------------------------------------------------------- 全局
g = {
    'connected': False,
    'last_rx': 0.0,
    'stop_latched': False,
    'stream_cams': set(),      # 当前要推的相机名集合
    'frames': {},              # cam -> ndarray
    'frames_lock': threading.Lock(),
    'pose': None,
    'battery': None,
    'joints': {},
    'vlm_request': None,       # 待处理的 VLM 请求类型（material/scene）
    'vlm_seq': 0,
}

send_q = Queue()

pub_cmdvel = None
pub_arm = None
pub_task = None
pub_cancel = None
pub_vlm = None
cv_bridge = None

_pending_snapshot = False


# ---------------------------------------------------------------- 发送队列
def enqueue_json(obj):
    # ensure_ascii=True 必须：py2 下 ensure_ascii=False 遇到中文会
    # 抛 UnicodeDecodeError（ascii codec），直接断线
    send_q.put(('text', json.dumps(obj, ensure_ascii=True)))


def enqueue_frame(head, jpeg_bytes):
    head_bytes = json.dumps(head, ensure_ascii=False).encode('utf-8')
    payload = struct.pack('<I', len(head_bytes)) + head_bytes + jpeg_bytes
    send_q.put(('bin', payload))


# ---------------------------------------------------------------- ROS 回调
def pose_cb(msg):
    p = msg.pose.pose.position
    q = msg.pose.pose.orientation
    yaw = math.atan2(2.0 * (q.w * q.z), 1.0 - 2.0 * (q.z * q.z))
    g['pose'] = {'x': p.x, 'y': p.y, 'yaw': yaw}


def battery_cb(msg):
    g['battery'] = msg.data


def joint_cb(msg):
    d = {}
    for name, pos in zip(msg.name, msg.position):
        d[name] = pos
    out = {}
    for j in ARM_JOINTS:
        if j in d:
            out[j] = d[j]
    if GRIPPER_JOINT in d:
        out['gripper'] = d[GRIPPER_JOINT]
    g['joints'] = out


def _store_frame(cam, msg, encoding):
    if not HAS_CV:
        return
    if cam not in g['stream_cams'] and not _pending_snapshot:
        return
    try:
        frame = cv_bridge.imgmsg_to_cv2(msg, desired_encoding=encoding)
    except Exception as e:
        print('[cam] %s convert fail (enc=%s): %s' % (cam, msg.encoding, e))
        return
    with g['frames_lock']:
        g['frames'][cam] = frame


def usb_cb(msg):
    _store_frame('usb', msg, 'bgr8')
    _try_vlm_request(msg)

def vlm_ask_cb(msg):
    """ROS 话题 /vlm_ask 触发：发 'material' 或 'scene'"""
    kind = (msg.data or '').strip() or 'material'
    g['vlm_request'] = kind
    print('[vlm] ROS request kind=%s' % kind)


def _try_vlm_request(msg):
    """有 VLM 请求时，用这一帧立即发出去（不占用流）"""
    kind = g['vlm_request']
    if not kind or not HAS_CV:
        return
    g['vlm_request'] = None

    try:
        frame = cv_bridge.imgmsg_to_cv2(msg, desired_encoding='bgr8')
        # 缩到 640 宽以内，JPEG q70，控制 base64 体积
        h, w = frame.shape[:2]
        if w > 640:
            frame = cv2.resize(frame, (640, int(h * 640.0 / w)),
                               interpolation=cv2.INTER_AREA)
        ok, jpeg = cv2.imencode('.jpg', frame,
                                [int(cv2.IMWRITE_JPEG_QUALITY), 70])
        if not ok:
            print('[vlm] encode fail')
            return
        b64 = base64.b64encode(jpeg.tobytes()).decode('ascii')
    except Exception as e:
        print('[vlm] frame fail: %s' % e)
        return

    g['vlm_seq'] += 1
    rid = 'vlm%d' % g['vlm_seq']
    # kind 是预设名就走预设 prompt，否则当自然语言提示词发给模型
    if kind in ('material', 'scene', 'nl2cmd'):
        req = {'type': 'vlm_req', 'id': rid, 'kind': kind, 'image': b64}
    else:
        req = {'type': 'vlm_req', 'id': rid, 'kind': 'custom',
               'text': kind, 'image': b64}
    enqueue_json(req)
    print('[vlm] sent %s %.0fKB prompt_bytes=%d' % (rid, len(b64) / 1024.0, len(kind)))


def astra_rgb_cb(msg):
    _store_frame('astra_rgb', msg, 'bgr8')


def astra_depth_cb(msg):
    _store_frame('astra_depth', msg, 'passthrough')


# ---------------------------------------------------------------- 深度转伪彩色
def depth_to_color(img):
    """16UC1(mm) 或 32FC1(m) → JET 伪彩色 BGR（近处红、远处蓝）"""
    if img is None:
        return None
    try:
        if img.dtype == np.uint16:
            d = np.clip(img.astype(np.float32), 0.0, DEPTH_MAX_MM)
            d = d / DEPTH_MAX_MM * 255.0
        elif img.dtype == np.float32:
            d = np.clip(img, 0.0, DEPTH_MAX_MM / 1000.0)
            d = d / (DEPTH_MAX_MM / 1000.0) * 255.0
        else:
            d = img.astype(np.float32)
        d8 = d.astype(np.uint8)
        # 反相：JET 默认 0=蓝、255=红；反相后近处(0)→红、远处(大值)→蓝
        valid = img > 0
        d8 = 255 - d8
        color = cv2.applyColorMap(d8, cv2.COLORMAP_JET)
        color[~valid] = 0          # 无效深度涂黑，避免和最红(最近)混淆
        return color
    except Exception as e:
        print('[depth] convert fail: %s' % e)
        return None


# ---------------------------------------------------------------- 停车
def do_stop(reason):
    print('[STOP] %s' % reason)
    try:
        pub_cmdvel.publish(Twist())
    except Exception as e:
        print('  cmdvel fail: %s' % e)
    try:
        if pub_cancel is not None:
            from actionlib_msgs.msg import GoalID
            pub_cancel.publish(GoalID())
    except Exception as e:
        print('  cancel fail: %s' % e)
    try:
        pub_arm.publish(String('stop'))
    except Exception as e:
        print('  arm fail: %s' % e)
    g['stop_latched'] = True


# ---------------------------------------------------------------- 收消息
def handle_incoming(msg):
    g['last_rx'] = time.time()

    try:
        obj = json.loads(msg)
    except Exception:
        return

    mtype = obj.get('type')

    if mtype in ('welcome', 'pong'):
        return

    if mtype == 'stop':
        do_stop('PC stop %s' % obj.get('id', ''))
        enqueue_json({'type': 'ack', 'ref': obj.get('id', ''), 'ok': True})

    elif mtype == 'resume':
        print('[RESUME]')
        g['stop_latched'] = False

    elif mtype == 'target':
        print('[TARGET] %s' % obj)
        action = obj.get('action')
        if action in ('start', 'stop', 'status'):
            pub_task.publish(String(action))

    elif mtype == 'stream_on':
        cam = obj.get('cam') or 'usb'
        g['stream_cams'].add(cam)
        print('[STREAM] on %s -> %s' % (cam, sorted(g['stream_cams'])))

    elif mtype == 'stream_off':
        cam = obj.get('cam')
        if cam:
            g['stream_cams'].discard(cam)
        else:
            g['stream_cams'] = set()
        print('[STREAM] off %s -> %s' % (cam, sorted(g['stream_cams'])))

    elif mtype == 'snapshot_req':
        global _pending_snapshot
        _pending_snapshot = True
        t = threading.Timer(1.0, _clear_pending)
        t.daemon = True
        t.start()
        print('[SNAP] req %s' % obj.get('cam'))

    elif mtype == 'ping':
        enqueue_json({'type': 'pong'})

    elif mtype == 'vlm_res':
        data = obj.get('data') or {}
        # 注意：不要直接 print data（含中文会在 ASCII stdout 上抛 UnicodeEncodeError）
        print('[VLM] id=%s ok=%s type=%s conf=%s' % (
            obj.get('id'), data.get('ok'),
            data.get('package_type'), data.get('confidence')))
        try:
            pub_vlm.publish(String(json.dumps(data, ensure_ascii=True)))
        except Exception as e:
            print('[VLM] publish fail: %s' % e)

    elif mtype == 'vlm_ask':
        kind = obj.get('kind') or 'material'
        g['vlm_request'] = kind
        print('[vlm] request kind=%s' % kind)
        # 抓不到帧时的兜底：3 秒没等到 /usb_cam 的帧就回错误，
        # 否则请求会静默挂住（2026-11-08 踩过：usb_cam 挂了完全没反馈）
        t = threading.Timer(3.0, _vlm_frame_timeout)
        t.daemon = True
        t.start()


def _clear_pending():
    global _pending_snapshot
    _pending_snapshot = False


def _vlm_frame_timeout():
    """3 秒内没等到相机帧 → 回错误，别让请求静默挂住"""
    kind = g['vlm_request']
    if kind is None:
        return          # 已经被 _try_vlm_request 拿走了
    g['vlm_request'] = None
    print('[vlm] TIMEOUT: no frame from usb_cam (kind=%s)' % kind)
    enqueue_json({
        'type': 'vlm_res',
        'id': 'vlm_timeout',
        'ok': False,
        'data': {
            'ok': False,
            'error': 'camera not ready: no /usb_cam/image_raw frame',
        },
    })


# ---------------------------------------------------------------- WS 主循环
def ws_loop():
    delay = 1.0
    while not rospy.is_shutdown():
        had_conn = False
        try:
            ws = websocket.create_connection(WS_URL, timeout=5)
            ws.settimeout(0.05)
            g['connected'] = True
            g['last_rx'] = time.time()
            had_conn = True
            print('[ws] connected, stop_latched=%s' % g['stop_latched'])
            enqueue_json({'type': 'hello', 'name': 'r20', 'ts': time.time()})

            while not rospy.is_shutdown():
                sent = 0
                dropped = 0
                while sent < 40:
                    try:
                        kind, payload = send_q.get_nowait()
                    except Empty:
                        break
                    try:
                        if kind == 'text':
                            ws.send(payload)
                        else:
                            ws.send_binary(payload)
                        sent += 1
                    except Exception as e:
                        if getattr(e, 'errno', None) == 4:
                            continue
                        # 发送缓冲满（PC 读得慢）→ 丢掉这帧继续，别当断线
                        # 否则会误触发自停，还会被外层 except 打成 "connect fail"
                        dropped += 1
                        if dropped <= 3:
                            print('[ws] send drop: %s' % e)
                        if dropped >= 10:
                            raise       # 连续丢太多，说明真断线了

                try:
                    msg = ws.recv()
                    if msg:
                        handle_incoming(msg)
                except websocket.WebSocketTimeoutException:
                    pass
                except Exception as e:
                    if getattr(e, 'errno', None) == 4:
                        continue
                    print('[ws] recv end: %s' % e)
                    break

                if not sent:
                    time.sleep(0.005)

        except Exception as e:
            print('[ws] connect fail: %s' % e)

        g['connected'] = False

        if had_conn and not g['stop_latched']:
            do_stop('connection lost')

        print('[ws] reconnect in %.0fs' % delay)
        time.sleep(delay)
        delay = min(delay * 2, 30.0)
        while True:
            try:
                send_q.get_nowait()
            except Empty:
                break


# ---------------------------------------------------------------- 后台线程
def start_thread(target):
    t = threading.Thread(target=target)
    t.daemon = True
    t.start()
    return t


def state_reporter():
    interval = 1.0 / STATE_RATE
    while not rospy.is_shutdown():
        if g['connected']:
            enqueue_json({
                'type': 'state',
                'ts': time.time(),
                'pose': g['pose'] or {},
                'battery': g['battery'],
                'nav': {'state': 'unknown'},
                'arm': {'state': 'idle', 'joints': g['joints']},
                'task': {'state': 'IDLE', 'code': ''},
                'stopped': g['stop_latched'],
            })
        time.sleep(interval)


def camera_streamer():
    if not HAS_CV:
        print('[cam] cv2/cv_bridge unavailable')
        return

    last_sent = {}
    seq = {}
    while not rospy.is_shutdown():
        now = time.time()
        cams = list(g['stream_cams'])
        if _pending_snapshot and not cams:
            cams = ['usb']

        any_sent = False
        for cam in cams:
            cfg = CAM_CFG.get(cam)
            if not cfg:
                continue
            interval = 1.0 / cfg['fps']
            if now - last_sent.get(cam, 0) < interval:
                continue

            with g['frames_lock']:
                frame = g['frames'].get(cam)
                g['frames'][cam] = None

            if frame is None:
                continue

            try:
                if cam == 'astra_depth':
                    img = depth_to_color(frame)
                    if img is None:
                        continue
                else:
                    img = frame

                small = cv2.resize(img, (cfg['w'], cfg['h']),
                                   interpolation=cv2.INTER_AREA)
                ok, jpeg = cv2.imencode(
                    '.jpg', small,
                    [int(cv2.IMWRITE_JPEG_QUALITY), cfg['quality']])
                if not ok:
                    continue
            except Exception as e:
                print('[cam] %s encode fail: %s' % (cam, e))
                continue

            is_snap = _pending_snapshot
            enqueue_frame({
                'type': 'snapshot' if is_snap else 'frame',
                'cam': cam,
                'w': cfg['w'],
                'h': cfg['h'],
                'fmt': 'jpeg',
                'seq': seq.get(cam, 0),
                'ts': now,
            }, jpeg.tobytes())
            seq[cam] = seq.get(cam, 0) + 1
            last_sent[cam] = now
            any_sent = True

        if _pending_snapshot and any_sent:
            _clear_pending()

        if not any_sent:
            time.sleep(0.005)
        else:
            time.sleep(0.002)


def watchdog():
    last_ping = time.time()
    while not rospy.is_shutdown():
        now = time.time()

        if g['connected'] and g['last_rx'] > 0:
            gap = now - g['last_rx']
            if gap > LOST_TIMEOUT and not g['stop_latched']:
                do_stop('lost contact %.1fs' % gap)
                enqueue_json({'type': 'state', 'ts': now, 'stopped': True})

        if g['connected'] and now - last_ping > PING_INTERVAL:
            enqueue_json({'type': 'ping', 'ts': now})
            last_ping = now

        time.sleep(0.5)


# ---------------------------------------------------------------- 入口
def setup_ros():
    global pub_cmdvel, pub_arm, pub_task, pub_cancel, pub_vlm, cv_bridge

    rospy.init_node('agent_bridge', anonymous=False)

    pub_cmdvel = rospy.Publisher('/cmd_vel', Twist, queue_size=5)
    pub_arm = rospy.Publisher('/arm_cmd', String, queue_size=5)
    pub_task = rospy.Publisher('/task_cmd', String, queue_size=5)
    pub_vlm = rospy.Publisher('/vlm_result', String, queue_size=5)

    try:
        from actionlib_msgs.msg import GoalID
        pub_cancel = rospy.Publisher('/move_base/cancel', GoalID, queue_size=5)
    except Exception:
        pub_cancel = None

    rospy.Subscriber('/amcl_pose', PoseWithCovarianceStamped, pose_cb, queue_size=5)
    rospy.Subscriber('/bat_vol', Float32, battery_cb, queue_size=5)
    rospy.Subscriber('/joint_states', JointState, joint_cb, queue_size=5)
    rospy.Subscriber('/vlm_ask', String, vlm_ask_cb, queue_size=1)

    if HAS_CV:
        cv_bridge = CvBridge()
        rospy.Subscriber('/usb_cam/image_raw', Image, usb_cb, queue_size=1)
        rospy.Subscriber('/camera/rgb/image_raw', Image, astra_rgb_cb, queue_size=1)
        rospy.Subscriber('/camera/depth/image_raw', Image, astra_depth_cb, queue_size=1)


def main():
    setup_ros()

    start_thread(state_reporter)
    start_thread(camera_streamer)
    start_thread(watchdog)

    print('[main] agent_bridge started, target %s' % WS_URL)
    ws_loop()


if __name__ == '__main__':
    try:
        main()
    except rospy.ROSInterruptException:
        pass
