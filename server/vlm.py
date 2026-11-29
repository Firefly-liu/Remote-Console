# -*- coding: utf-8 -*-
"""
本地 VLM 客户端（Ollama）

用途：车端抓一帧通过 WebSocket 发过来 → PC 调本地 qwen 判断 → 回结构化 JSON
"""
import base64
import json

import httpx

OLLAMA_URL = 'http://127.0.0.1:11434/api/chat'
MODEL = 'qwen3.5:4b'
TIMEOUT = 60.0

# 包裹材质 → 抓取参数（**2026-11-29 按 R20 实测定案，覆盖早期 -0.35~-0.50 的老值**）
# 实测：夹爪范围 [-1.57, 0]，-1.0/-1.1 张开、**-0.1 夹紧**、-0.38 夹不牢会掉、
#       0.0 完全闭合顶死且会抖。所以「更紧」= 更靠近 0，「更松」= 更远离 0，
#       安全区间约 [-0.3, -0.08]。材质之间只做小幅微调，差异不宜过大。
GRIPPER_MAP = {
    'plastic_bag': {'open': -1.0, 'close': -0.08, 'reason': '塑料袋软易滑，夹更紧'},
    'carton':      {'open': -1.0, 'close': -0.12, 'reason': '纸箱硬有棱角，留一点余量'},
    'envelope':    {'open': -1.0, 'close': -0.16, 'reason': '信封薄扁，轻夹'},
    'unknown':     {'open': -1.0, 'close': -0.10, 'reason': '不确定，用标准档'},
}

PROMPTS = {
    'material': (
        '你是快递分拣机器人的视觉助手。看这张图，判断画面中央快递包裹的外包装类型。\n'
        '类别只能是以下之一：\n'
        '- plastic_bag：塑料快递袋（软、有褶皱、常见银灰或彩色）\n'
        '- carton：纸箱（硬、有棱角、棕色）\n'
        '- envelope：文件信封（薄、扁平）\n'
        '- unknown：看不清或没有包裹\n'
        '只输出 JSON，不要任何解释：\n'
        '{"package_type":"类别","confidence":0.0到1.0的小数,"note":"一句中文理由"}'
    ),
    'scene': (
        '用一句中文描述这张图里的主要物体和它们的相对位置。不要解释，直接说。'
    ),
}


class VlmClient(object):
    def __init__(self):
        self.client = httpx.AsyncClient(timeout=TIMEOUT)

    async def close(self):
        await self.client.aclose()

    async def ask(self, kind, image_b64, text=None):
        """返回 dict。失败时返回 {'ok': False, 'error': ...}"""
        if kind == 'custom':
            # 任意自然语言提示词，原样作为 prompt
            prompt = text or '用一句中文描述这张图里的主要物体。'
        elif kind == 'nl2cmd':
            prompt = _nl2cmd_prompt(text or '')
        else:
            prompt = PROMPTS.get(kind, PROMPTS['material'])

        user = {'role': 'user', 'content': prompt}
        if image_b64:
            user['images'] = [image_b64]

        payload = {
            'model': MODEL,
            'messages': [user],
            'stream': False,
            'think': False,          # 关掉思考，否则慢好几倍
            'options': {'temperature': 0.1},
        }
        if kind == 'material':
            payload['format'] = 'json'

        try:
            r = await self.client.post(OLLAMA_URL, json=payload)
            r.raise_for_status()
            data = r.json()
            content = data.get('message', {}).get('content', '')
        except Exception as e:
            return {'ok': False, 'error': 'vlm call fail: %r' % (e,)}

        if kind == 'material':
            return _parse_material(content)
        if kind == 'custom':
            return {'ok': True, 'text': content.strip(), 'raw': content.strip()}
        return {'ok': True, 'text': content.strip()}


def _parse_material(content):
    """解析并校验材质判断结果"""
    raw = content.strip()
    # 容错：剥掉可能的 ```json 包裹
    if raw.startswith('```'):
        raw = raw.strip('`')
        if raw.lower().startswith('json'):
            raw = raw[4:]
    try:
        obj = json.loads(raw)
    except Exception:
        return {'ok': False, 'error': 'bad json: %s' % content[:120]}

    ptype = str(obj.get('package_type', 'unknown')).strip().lower()
    if ptype not in GRIPPER_MAP:
        ptype = 'unknown'

    try:
        conf = float(obj.get('confidence', 0))
    except Exception:
        conf = 0.0
    conf = max(0.0, min(1.0, conf))

    g = GRIPPER_MAP[ptype]

    return {
        'ok': True,
        'package_type': ptype,
        'confidence': round(conf, 2),
        'gripper': {'open': g['open'], 'close': g['close']},
        'note': obj.get('note', ''),
        'raw': content.strip(),
        'trusted': conf >= 0.6,     # 置信度不足时不采用，退回默认
    }


def _nl2cmd_prompt(text):
    return (
        '你是机器人指令解析器。把用户的话转成结构化指令。\n'
        '可用动作：pick（抓取）、place（放置）、stop（停止）、home（回原点）\n'
        '库位名格式：slot_1 到 slot_8\n'
        '只输出 JSON：\n'
        '{"action":"动作","object":"物体描述","destination":"slot_N或空","ok":true或false}\n'
        '用户说：%s' % text
    )


client = VlmClient()
