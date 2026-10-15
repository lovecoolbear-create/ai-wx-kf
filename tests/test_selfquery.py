"""S14 对话式自查测试：意图解析、时间窗、统计渲染（全部纯代码确定性）"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from shared.utils.selfquery import parse_query, render_answer

UTC = timezone.utc


def rec(days_ago: float, metrics: list[dict]):
    return SimpleNamespace(
        created_at=datetime.now(UTC) - timedelta(days=days_ago),
        metrics=metrics)


# ---------- 意图解析 ----------

def test_parse_basic():
    spec = parse_query("我上周血糖怎么样")
    assert spec.metric == "blood_glucose" and spec.time_label == "上周"


def test_parse_default_7days():
    spec = parse_query("看看我的血压记录")
    assert spec.metric == "blood_pressure" and spec.time_label == "近7天"


def test_parse_n_days():
    spec = parse_query("近30天体重变化情况")
    assert spec.metric == "weight" and spec.time_label == "近30天"


def test_not_query_checkin():
    """打卡消息（无查询提示词）不能被劫持"""
    assert parse_query("今天血糖7.8") is None
    assert parse_query("血糖 6.5") is None
    assert parse_query("血压有点高怎么办") is None  # 无指标+查询组合…「怎么办」不在提示词
    assert parse_query("睡眠不好怎么办") is None
    assert parse_query("记一下血压") is None


def test_recorded_hint_is_still_a_metric_query():
    """「记了没 / 记录了吗」问的是指标在不在，仍走原来的查数。"""
    bp = parse_query("血压记了没")
    assert bp is not None and bp.metric == "blood_pressure"
    glucose = parse_query("昨天血糖记录了吗")
    assert glucose is not None and glucose.metric == "blood_glucose"
    assert glucose.time_label == "昨天"


# ---------- 统计渲染 ----------

def test_render_glucose():
    spec = parse_query("近7天血糖怎么样")
    records = [
        rec(5, [{"type": "blood_glucose", "value": 6.0}]),
        rec(3, [{"type": "blood_glucose", "value": 7.0}]),
        rec(1, [{"type": "blood_glucose", "value": 8.0}]),
    ]
    ans = render_answer(spec, records)
    assert "3 次" in ans and "平均 7.0 mmol/L" in ans
    assert "最高 8" in ans and "最低 6" in ans
    assert "最近一次 8" in ans


def test_render_blood_pressure_pairs():
    spec = parse_query("本周血压情况")
    records = [
        rec(2, [{"type": "blood_pressure_sys", "value": 130},
                {"type": "blood_pressure_dia", "value": 80}]),
        rec(1, [{"type": "blood_pressure_sys", "value": 150},
                {"type": "blood_pressure_dia", "value": 90}]),
    ]
    ans = render_answer(spec, records)
    assert "2 次" in ans and "平均 140/85 mmHg" in ans
    assert "最高 150" in ans and "最近一次 150/90" in ans


def test_render_no_data():
    spec = parse_query("今天血糖怎么样")
    ans = render_answer(spec, [])
    assert "还没有" in ans and "血糖" in ans


def test_no_data_example_per_metric():
    """无数据话术的示例值必须按指标给（防「体重 6.5」荒谬文案）"""
    cases = {
        "今天体重怎么样": "体重 70公斤",
        "今天血糖怎么样": "血糖 6.5",
        "今天血压怎么样": "血压 130/85",
        "今天体温怎么样": "体温 36.5",
    }
    for q, example in cases.items():
        ans = render_answer(parse_query(q), [])
        assert example in ans, f"{q} 应引导示例 {example}，实际：{ans}"


def test_render_filters_other_metrics():
    spec = parse_query("近7天血糖记录")
    records = [rec(1, [{"type": "weight", "value": 70}])]
    ans = render_answer(spec, records)
    assert "还没有" in ans  # 只有体重记录，查血糖应为无数据


def test_trend_shown_with_enough_points():
    spec = parse_query("近7天血糖怎么样")
    records = [rec(6 - i, [{"type": "blood_glucose", "value": v}])
               for i, v in enumerate([5.0, 5.2, 5.1, 8.0, 8.2, 8.1])]
    ans = render_answer(spec, records)
    assert "后半段略高于前半段" in ans
