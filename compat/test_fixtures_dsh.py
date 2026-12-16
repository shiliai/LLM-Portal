"""dsh pruner 一致性测试的确定性夹具（issue #220）。金标准由真实 dsh pruner 生成，见 test_dsh_prune.py。"""
from __future__ import annotations


def _text(n: int, seed: int, alphabet: str) -> str:
    # 线性同余，跨语言可复现；不依赖 random 模块版本
    out, x = [], seed
    for _ in range(n):
        x = (x * 1103515245 + 12345) % 2 ** 31
        out.append(alphabet[x % len(alphabet)])
    return "".join(out)


ASCII = "abcdefghijklmnopqrstuvwxyz0123456789 \n{}[]\":,"
CJK = "工具结果中间裁剪缓存前缀会话模型日志错误"
EMOJI = "😀🧪🚀𝔘𝔫𝔦a"  # 含代理对（BMP 外码点）

FIXTURES = [
    {"name": "under_threshold", "blocks": [{"type": "text", "text": _text(8192, 1, ASCII)}]},
    {"name": "just_over", "blocks": [{"type": "text", "text": _text(8193, 2, ASCII)}]},
    {"name": "large_ascii", "blocks": [{"type": "text", "text": _text(50000, 3, ASCII)}]},
    {"name": "large_cjk", "blocks": [{"type": "text", "text": _text(20000, 4, CJK)}]},
    {"name": "surrogates", "blocks": [{"type": "text", "text": _text(12000, 5, EMOJI)}]},
    {"name": "multi_block", "blocks": [
        {"type": "text", "text": _text(3000, 6, ASCII)},
        {"type": "text", "text": _text(6000, 7, CJK)},
        {"type": "text", "text": _text(500, 8, ASCII)},
        {"type": "text", "text": _text(2000, 9, ASCII)}]},
    {"name": "boundary_at_head", "blocks": [
        {"type": "text", "text": _text(4096, 10, ASCII)},
        {"type": "text", "text": _text(9000, 11, ASCII)}]},
    {"name": "rich_block", "blocks": [
        {"type": "text", "text": _text(7000, 12, ASCII)},
        {"type": "image", "mimeType": "image/png", "data": "AAAA"},
        {"type": "text", "text": _text(7000, 13, ASCII)}]},
]
