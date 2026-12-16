"""与 deepseek-harness（dsh）tool-result pruner 逐字一致的工具结果预裁剪（issue #220）。

为什么要做：dsh 长会话接近上下文阈值时，会把**整段历史**里所有超长工具结果改写成
「头 + 固定标记 + 尾」。后端会话缓存只能在之前保存过的位置恢复前缀，而第一个被改写的
大工具结果通常就在会话最前面几轮，于是每次改写都几乎整段重算（30 万 token 约 2–2.5 分钟）。

做法：对开启的 key，portal 在**第一次**见到超长工具结果时就按 dsh pruner 完全相同的规则
裁好。之后 dsh 自己再裁，得到的正是同一段文本（且已低于阈值，本模块不会再动它），送到
后端的前缀不变，缓存不断。

一致性要点（对照 dsh `packages/compaction/compaction-tool-result-pruner`）：
- 计数单位是 Unicode 码点（JS `Array.from`），Python `str` 按码点索引，天然一致；
- 多个文本块按全局码点位置裁剪，标记只插在第一个与删除区间相交的块里；非文本块原样保留；
- 只裁 `总码点 > threshold` 的结果，输出为 `head + 标记 + tail`。dsh 的 DeepSeek 适配器上线时
  把文本块 `join('')` 成字符串，因此字符串与文本块数组两种线上形态都按同一算法处理。

取舍：JSON/代码类大工具结果原本 portal 不裁，开启后从一开始就会被裁中间部分，所以只对
`COMPAT_DSH_PRUNE_KEYS` 里的 key、且 User-Agent 为 deepseek-harness 的请求生效。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any

# dsh config.ts 的 PRUNE_MARKER，必须逐字一致
PRUNE_MARKER = "\n\n[... tool result middle pruned ...]\n\n"
UA_PATTERN = re.compile(r"deepseek-harness", re.IGNORECASE)


@dataclass(frozen=True)
class DshPruneConfig:
    keys: frozenset[str] = frozenset()   # sha256(credential) 小写十六进制，或 "*"
    threshold: int = 8192
    head: int = 4096
    tail: int = 1024

    @classmethod
    def from_env(cls, keys_raw: str, params_raw: str = "") -> "DshPruneConfig":
        keys = frozenset(
            k.strip().lower() for k in keys_raw.split(",")
            if k.strip() == "*" or re.fullmatch(r"[0-9a-fA-F]{64}", k.strip())
        )
        threshold, head, tail = cls.threshold, cls.head, cls.tail
        if params_raw.strip():
            try:
                threshold, head, tail = (int(x) for x in params_raw.split("/"))
            except ValueError:
                threshold, head, tail = cls.threshold, cls.head, cls.tail
        # 与 dsh resolveConfig 相同的约束：输出必须落在阈值内，否则无法幂等
        if threshold < 1 or head < 0 or tail < 0 or head + len(PRUNE_MARKER) + tail > threshold:
            threshold, head, tail = cls.threshold, cls.head, cls.tail
        return cls(keys=keys, threshold=threshold, head=head, tail=tail)

    def enabled_for(self, credential: str, user_agent: str | None) -> bool:
        if not self.keys or not user_agent or not UA_PATTERN.search(user_agent):
            return False
        return "*" in self.keys or hashlib.sha256(credential.encode()).hexdigest() in self.keys


def _is_text_block(block: Any) -> bool:
    return isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)


def prune_blocks(blocks: list[Any], cfg: DshPruneConfig) -> list[Any] | None:
    """dsh `pruneContent` 的逐行移植；未超阈值返回 None。"""
    total = sum(len(b["text"]) for b in blocks if _is_text_block(b))
    if total <= cfg.threshold:
        return None
    removed_start, removed_end = cfg.head, total - cfg.tail
    out: list[Any] = []
    consumed = 0
    marker_inserted = False
    for block in blocks:
        if not _is_text_block(block):
            out.append(block)
            continue
        text = block["text"]
        start, end = consumed, consumed + len(text)
        head_end = min(len(text), max(0, removed_start - start))
        tail_start = min(len(text), max(0, removed_end - start))
        intersects = start < removed_end and end > removed_start
        marker = PRUNE_MARKER if intersects and not marker_inserted else ""
        if marker:
            marker_inserted = True
        new_text = text[:head_end] + marker + text[tail_start:]
        if new_text:
            out.append({**block, "text": new_text})
        consumed = end
    if not marker_inserted:
        return None  # 防御：合法配置下不可达
    return out


def prune_text(text: str, cfg: DshPruneConfig) -> str | None:
    pruned = prune_blocks([{"type": "text", "text": text}], cfg)
    if pruned is None:
        return None
    return "".join(b["text"] for b in pruned)


def _prune_content(content: Any, cfg: DshPruneConfig) -> tuple[Any, int] | None:
    """返回 (新 content, 减少的码点数)；不需要裁时返回 None。"""
    if isinstance(content, str):
        new = prune_text(content, cfg)
        return None if new is None else (new, len(content) - len(new))
    if isinstance(content, list) and any(_is_text_block(b) for b in content):
        new_blocks = prune_blocks(content, cfg)
        if new_blocks is None:
            return None
        before = sum(len(b["text"]) for b in content if _is_text_block(b))
        after = sum(len(b["text"]) for b in new_blocks if _is_text_block(b))
        return new_blocks, before - after
    return None


def apply_dsh_prune(body: dict[str, Any], proto: str, cfg: DshPruneConfig) -> dict[str, int] | None:
    """原地裁剪 body 中的工具结果；有改动时返回统计，否则返回 None。

    OpenAI 协议：`role == "tool"` 消息的 content；Anthropic 协议：user 消息里
    `type == "tool_result"` 块的 content。其余消息（含 system、assistant、tool_calls 参数）不动。
    """
    messages = body.get("messages")
    if not isinstance(messages, list):
        return None
    pruned = chars_removed = 0
    for message in messages:
        if not isinstance(message, dict):
            continue
        if proto == "openai" and message.get("role") == "tool":
            result = _prune_content(message.get("content"), cfg)
            if result is not None:
                message["content"], removed = result
                pruned += 1
                chars_removed += removed
        elif proto == "anthropic" and isinstance(message.get("content"), list):
            for block in message["content"]:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    result = _prune_content(block.get("content"), cfg)
                    if result is not None:
                        block["content"], removed = result
                        pruned += 1
                        chars_removed += removed
    if not pruned:
        return None
    return {"pruned": pruned, "chars_removed": chars_removed,
            "threshold": cfg.threshold, "head": cfg.head, "tail": cfg.tail}
