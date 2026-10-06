"""客户文本的默认路径：组上下文 → 模型决定回复和动作 → 代码校验后执行。"""

from ai_platform.converse.turn import Conversationalist, TurnResult, guard_reply

__all__ = ["Conversationalist", "TurnResult", "guard_reply"]
