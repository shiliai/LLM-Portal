"""前缀分歧诊断（issue #220 C）：只读、只写日志，不改请求。

后端会话缓存只能从之前保存过的位置恢复前缀。客户端（如 deepseek-harness 的压缩/pruner）
一旦改写历史中间，后端就从改写点之前最近的保存点重算，改写点越靠前代价越大。线上只看到
`cached=0`，看不出是谁在哪里改了什么。本模块对同一 key 的连续请求找出「最相似的上一条」，
在发生**中途改写**（而不是单纯追加）时，记录第一个分歧点：

- 第几条消息、什么角色、哪些字段变了（content / reasoning_content / tool_calls …）；
- 分歧前后该消息的长度，是否像被裁剪过（出现 dsh 或 portal 的裁剪标记）；
- 分歧点之前的公共前缀大约多少字符（≈ 可复用前缀的位置）；
- system / tools 是否变化。

只记长度与哈希，不记原文。观察对象是**最终发往后端的请求体**（所有 portal 改写之后），
所以诊断的是后端实际看到的前缀。
"""
from __future__ import annotations

import hashlib
import json
from collections import OrderedDict
from typing import Any

TRIM_MARKERS = ("[... tool result middle pruned ...]", "[tool output truncated;", "[IMAGE_EVICTED")
MIN_COMMON = 2  # 公共前缀少于 2 条消息（通常只有 system）视为另一条对话，不报


def _digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def _chars(value: Any) -> int:
    if isinstance(value, str):
        return len(value)
    if isinstance(value, list):
        return sum(_chars(v) for v in value)
    if isinstance(value, dict):
        return sum(_chars(v) for k, v in value.items() if k in ("text", "content", "thinking"))
    return 0


def _trimmed(value: Any) -> bool:
    raw = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
    return any(m in raw for m in TRIM_MARKERS)


class _Snapshot:
    __slots__ = ("head", "msgs", "fields", "chars", "roles", "trimmed")

    def __init__(self, body: dict[str, Any], proto: str):
        system = body.get("system") if proto == "anthropic" else None
        self.head = _digest({"system": system, "tools": body.get("tools")})
        messages = body.get("messages") if isinstance(body.get("messages"), list) else []
        self.msgs = [_digest(m) for m in messages]
        self.fields = [
            {k: _digest(v) for k, v in m.items()} if isinstance(m, dict) else {}
            for m in messages
        ]
        self.chars = [_chars(m.get("content")) if isinstance(m, dict) else 0 for m in messages]
        self.roles = [str(m.get("role")) if isinstance(m, dict) else "?" for m in messages]
        self.trimmed = [_trimmed(m.get("content")) if isinstance(m, dict) else False for m in messages]

    def common(self, other: "_Snapshot") -> int:
        if self.head != other.head:
            return 0
        n = 0
        for a, b in zip(self.msgs, other.msgs):
            if a != b:
                break
            n += 1
        return n


class PrefixTracker:
    """按凭证、协议和模型别名隔离历史；所有分组共用 max_keys 个 LRU 槽位。"""

    def __init__(self, max_keys: int = 256, per_key: int = 8):
        self.max_keys = max_keys
        self.per_key = per_key
        self._by_key: OrderedDict[tuple[str, str, str], list[_Snapshot]] = OrderedDict()

    def observe(self, key_hash: str, body: dict[str, Any], proto: str) -> dict[str, Any] | None:
        """记录本次请求；若相对最相似的上一条发生中途改写，返回诊断字典。"""
        if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
            return None
        model = body.get("model", "")
        if not isinstance(model, str):
            return None
        scope = (key_hash, proto, model)
        snap = _Snapshot(body, proto)
        history = self._by_key.pop(scope, [])
        best, best_common = None, -1
        for prev in history:
            c = snap.common(prev)
            if c > best_common:
                best, best_common = prev, c
        report = None
        head_changed = best is not None and best.head != snap.head
        if best is not None and best_common < len(best.msgs) and (best_common >= MIN_COMMON or head_changed):
            i = best_common
            report = {
                "kind": "head_changed" if head_changed else "rewrite",
                "prev_messages": len(best.msgs), "new_messages": len(snap.msgs),
                "first_divergent": i,
                "common_chars": sum(snap.chars[:i]),
                "prev_total_chars": sum(best.chars), "new_total_chars": sum(snap.chars),
            }
            if not head_changed and i < len(snap.msgs):
                pf, nf = best.fields[i], snap.fields[i]
                report.update(
                    role_prev=best.roles[i], role_new=snap.roles[i],
                    fields_changed=sorted(k for k in set(pf) | set(nf) if pf.get(k) != nf.get(k)),
                    chars_prev=best.chars[i], chars_new=snap.chars[i],
                    trimmed_prev=best.trimmed[i], trimmed_new=snap.trimmed[i],
                    # 分歧点之后还有多少条消息被改（区分「只改一条」与「整段替换」）
                    later_changed=sum(1 for j in range(i + 1, min(len(best.msgs), len(snap.msgs)))
                                      if best.msgs[j] != snap.msgs[j]),
                )
            elif not head_changed:
                report.update(role_prev=best.roles[i], role_new=None, fields_changed=["<removed>"])
        history.insert(0, snap)
        del history[self.per_key:]
        self._by_key[scope] = history
        while len(self._by_key) > self.max_keys:
            self._by_key.popitem(last=False)
        return report
