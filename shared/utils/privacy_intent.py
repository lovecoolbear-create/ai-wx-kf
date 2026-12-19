"""客户侧合规意图：撤回、删除、导出。纯代码判定，不经过模型。"""
from __future__ import annotations

import re

_WITHDRAW = re.compile(
    r"^\s*(请)?(停止服务|撤回授权|撤回同意|不要再收集|停用服务)[。!！]?\s*$"
)
_DELETE = re.compile(
    r"^\s*(请)?(删除我的数据|删除个人数据|删除我的档案|注销账号|注销我的账号)[。!！]?\s*$"
)
_DELETE_CONFIRM = re.compile(
    r"^\s*(确认删除我的数据|确认注销)[。!！]?\s*$"
)
_EXPORT = re.compile(
    r"^\s*(请)?(导出我的数据|导出个人数据|导出档案|导出我的档案)[。!！]?\s*$"
)


def is_withdraw_request(text: str) -> bool:
    return bool(_WITHDRAW.fullmatch(text or ""))


def is_delete_request(text: str) -> bool:
    return bool(_DELETE.fullmatch(text or ""))


def is_delete_confirm(text: str) -> bool:
    return bool(_DELETE_CONFIRM.fullmatch(text or ""))


def is_export_request(text: str) -> bool:
    return bool(_EXPORT.fullmatch(text or ""))
