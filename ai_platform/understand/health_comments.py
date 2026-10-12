"""S17 体检报告 AI 初步健康评估（comments）：qwen-max 生成参考意见

职责边界：AI 只产出「参考性」文字建议——初步评估 + 饮食/运动/生活方式建议。
不做诊断、不下结论、不给用药意见；页面注明以医生诊断为准。
生成失败返回 None，调用方降级为不展示评估区（不影响草稿主流程）。
建议文字只留在草稿。顾问在工作台复核并确认后，才写入 health_record.ai_comment。
"""
from __future__ import annotations

import logging
import os
from typing import Optional

import httpx

logger = logging.getLogger("health_comments")

DASHSCOPE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
LLM_MODEL = "qwen-max"

_SYSTEM_PROMPT = """你是一名谨慎的营养师助理。根据客户体检报告的结构化指标，给出「仅供参考」的初步健康评估与改善建议。

硬性要求：
1. 只做一般性健康解读与生活方式建议，不做疾病诊断、不评估病情严重程度、不提及具体药物。
2. 遇到明显异常指标，提示「建议咨询医生复查确认」。
3. 语气友好、通俗，客户非医学专业人士。
4. **只能提及下方「体检指标」列表中实际出现的项目**；禁止编造或提及未列出的指标（例如列表没有血糖/血脂时，不得写空腹血糖、胆固醇、甘油三酯、低密度脂蛋白等）。
5. 严格按以下结构输出（纯文本，不要 markdown 符号，不要序号之外的格式）：

【初步评估】1-3 句话概括整体情况，点出需要关注的指标（必须来自列表）。
【饮食建议】2-3 条具体可执行的建议（须与列出的指标相关）。
【运动与生活方式】1-2 条建议。

总长度控制在 200 字以内。指标若全部正常，简短肯定并给 1-2 条保持性建议。"""

# 若评估文案点名这些指标，则 metrics brief 中必须能对上；否则视为幻觉，丢弃整段评估。
_CLAIM_TERMS = (
    "空腹血糖", "餐后血糖", "血糖", "糖化血红蛋白", "糖化",
    "总胆固醇", "甘油三酯", "低密度脂蛋白", "高密度脂蛋白",
    "尿酸", "收缩压", "舒张压", "血压",
    "白细胞", "红细胞", "血红蛋白", "血小板",
    "谷丙", "谷草", "ALT", "AST", "肌酐", "尿素氮",
    "CA19-9", "甲胎蛋白", "癌胚抗原",
)


def advice_state(payload: dict | None) -> str:
    """pending=待顾问复核；confirmed=已确认可落档；discarded=不采用；空=没有建议。"""
    payload = payload or {}
    status = payload.get("advice_status") or ""
    if status in ("pending", "confirmed", "discarded"):
        return status
    if str(payload.get("comments") or "").strip():
        return "pending"
    return ""


def advice_text_for_record(payload: dict | None) -> str | None:
    """只有顾问确认过的建议才能写入档案。"""
    payload = payload or {}
    if advice_state(payload) != "confirmed":
        return None
    text = str(payload.get("comments_confirmed") or payload.get("comments") or "").strip()
    return text or None


def _metrics_brief(extraction) -> str:
    """把结构化指标压缩成提示词输入（含参考范围与异常标记）"""
    lines = []
    for m in extraction.metrics:
        seg = f"{m.name or m.type} {m.value}{m.unit}"
        if m.ref_range:
            seg += f"（参考 {m.ref_range}）"
        if m.flag == "H":
            seg += " ↑偏高"
        elif m.flag == "L":
            seg += " ↓偏低"
        lines.append(seg)
    return "\n".join(lines)


def comments_grounded(text: str, brief: str) -> bool:
    """True if comments do not name high-risk lab terms absent from the metrics brief.

    Imaging-only drafts (cyst sizes etc.) must not get metabolic boilerplate.
    """
    if not (text or "").strip():
        return False
    corpus = f"{brief or ''}"
    # also allow matching against raw metric type tokens embedded in brief
    for term in _CLAIM_TERMS:
        if term in text and term not in corpus:
            # 「血糖」alone: allow if 空腹血糖/餐后血糖 present in corpus
            if term == "血糖" and ("空腹血糖" in corpus or "餐后血糖" in corpus):
                continue
            if term == "血压" and ("收缩压" in corpus or "舒张压" in corpus):
                continue
            if term == "糖化" and "糖化血红蛋白" in corpus:
                continue
            logger.info("健康评估未接地，丢弃：提及「%s」但指标列表无此项目", term)
            return False
    return True


class HealthCommenter:
    """体检报告结构化结果 → 参考性评估文字。LLM 不可用/失败返回 None。"""

    def __init__(self, api_key: Optional[str] = None, timeout: float = 30.0):
        self.api_key = api_key if api_key is not None else os.environ.get("DASHSCOPE_API_KEY", "")
        self.client = httpx.Client(timeout=timeout)

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def generate(self, extraction) -> Optional[str]:
        """返回评估文字；无指标或调用失败返回 None。"""
        if not self.available or not extraction.metrics:
            return None
        brief = _metrics_brief(extraction)
        user_msg = f"客户年龄：{extraction.age or '未知'}，性别：{extraction.gender or '未知'}\n"
        user_msg += f"报告摘要：{extraction.summary or '无'}\n体检指标：\n{brief}"
        try:
            resp = self.client.post(
                DASHSCOPE_URL,
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={
                    "model": LLM_MODEL,
                    "messages": [
                        {"role": "system", "content": _SYSTEM_PROMPT},
                        {"role": "user", "content": user_msg},
                    ],
                    "temperature": 0.3,
                },
            )
            resp.raise_for_status()
            text = resp.json()["choices"][0]["message"]["content"].strip()
        except Exception as e:
            logger.warning("健康评估生成失败: %s", e)
            return None
        if not text:
            return None
        text = text[:600]  # 硬上限防刷屏
        if not comments_grounded(text, brief):
            return None
        return text
