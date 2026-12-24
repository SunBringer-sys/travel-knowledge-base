# -*- coding: utf-8 -*-
"""对话 history 规范化工具（用户端自然多轮闲聊扩展）。

职责：
  - 统一 history 的结构与上限：每项 {"role": "user"|"assistant", "content": "..."}；
  - 只保留合法 role 字符串、content 非空；单条超长截断、条数超限取最近若干条；
  - 非法输入（非列表、非字典等）静默忽略，不抛异常，避免因 history 报错。

约束：history 只在当前页面内存中传递，不落库；QaRecord 不保存完整多轮 history。
"""

# history 最多保留的消息条数（6 轮 = 12 条 user/assistant 消息）
HISTORY_MAX_ITEMS = 12
# 单条 history 消息的最大长度（字符）
HISTORY_MAX_CONTENT_LENGTH = 2000
# 允许的消息角色
HISTORY_ROLES = ("user", "assistant")


def normalize_history(history, max_items: int = HISTORY_MAX_ITEMS,
                      max_content: int = HISTORY_MAX_CONTENT_LENGTH) -> list:
    """规范化 history → 新的 [{"role": "user"|"assistant", "content": str}, ...]。

    规则：
      - 非 list/tuple 返回空列表；
      - 跳过非 dict 项、role 不在 user/assistant 的项、content 非字符串或去空白后为空的项；
      - content 去首尾空白并截断到 max_content 字符；
      - 超过 max_items 时只取最近的 max_items 条（保留末尾）。
    """
    if not isinstance(history, (list, tuple)):
        return []
    max_items = max(0, int(max_items or 0))
    max_content = max(1, int(max_content or HISTORY_MAX_CONTENT_LENGTH))
    cleaned: list = []
    for item in history:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").strip().lower()
        if role not in HISTORY_ROLES:
            continue
        content = item.get("content")
        if not isinstance(content, str):
            continue
        text = content.strip()
        if not text:
            continue
        if len(text) > max_content:
            # 超长单条截断（不报错）
            text = text[:max_content]
        cleaned.append({"role": role, "content": text})
    if max_items and len(cleaned) > max_items:
        # 只保留最近 max_items 条
        cleaned = cleaned[-max_items:]
    return cleaned


__all__ = [
    "HISTORY_MAX_ITEMS",
    "HISTORY_MAX_CONTENT_LENGTH",
    "HISTORY_ROLES",
    "normalize_history",
]
