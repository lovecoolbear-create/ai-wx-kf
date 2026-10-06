"""主线回复入口。LLM_FIRST_ENABLED=0，或 LLM-first 解析失败时走这里。

和 f5b38e2 一样：同步冲刷，没有 28 秒线程截断，待确认餐不预写「是牛奶」，
理解层不用 LLM-first 的新指标抽取（见 Understander._guard_metrics_against_utterance）。

两边都保留：收窄后的输出红线、药名白名单、话术、is_fact_correction 去掉「的是」、
_fmt_num 四舍五入、胸闷算危急症状。
"""
from __future__ import annotations

import logging

from shared.constants import service_messages as sm

logger = logging.getLogger("legacy_turn")


def flush_sync(pipeline, batch) -> None:
    """主线冲刷：在事件循环里直接回复，不包线程，也不做 28 秒截断。"""
    texts = [m.content for m in batch.messages]
    first_msgid = next((m.msg_id for m in batch.messages if m.msg_id), "")
    if len(texts) > 1:
        logger.info("防抖合批: %d 条 -> %s", len(texts), batch.external_userid[:8])
    try:
        reply = pipeline._reply(
            texts, batch.open_kfid, batch.external_userid, first_msgid)
    except Exception:
        logger.exception("合批处理失败 -> %s", batch.external_userid[:8])
        reply = sm.LLM_TEMP_UNAVAILABLE
    if reply:
        pipeline._send(batch.open_kfid, batch.external_userid, reply)
