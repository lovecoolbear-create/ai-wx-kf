"""2026-10-11 线上：「白的是铁棍山药」只追加备注却回「已更正」；健康本看不到饮食。

硬闸③：声称写入必须与库里一致；让客户去看的健康本也必须看得到。
全部离线：理解层/点评用桩，零 DashScope。
"""
from __future__ import annotations

import base64
import os
import tempfile
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from ai_platform.shadow.howami import generate_howami
from ai_platform.understand.understander import UnderstandResult
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.repositories import (
    AdviceDraftRepository, ClientRepository, MessageLogRepository, RecordRepository,
)
from shared.constants import service_messages as sm
from shared.schemas.understanding import (
    AdherenceStatus, DietItem, ExtractedData, Metric, UnderstandingOutput,
)
from shared.utils.health_book import (
    build_health_book, records_as_shadow, merge_shadow, summary_is_stale,
)
from shared.utils.meal_correction import (
    apply_item_correction, correction_verified, drop_old_dish_calorie_lines,
    foods_from_critique, foods_from_latest_meal_critique, is_eater_not_dish,
    parse_item_correction,
)

KF = "kf_book"
USER = "u_book_fix"

# 与线上 record 38 同形：长识图描述当 item，无 foods
VL = ("[图片] 上方浅绿色双耳碗中盛满焯水绿叶菜，叶片深绿、菜梗浅绿，表面湿润无明显汤汁。"
      "下方白色分隔盘里，一侧放着同样的焯水绿叶菜，另一侧是一卷乳白色半透明的圆柱状食物，"
      "像肠粉或米皮卷，表面光滑无馅料外露。盘边搁着一双金属筷子，底下垫着蓝色毛巾。")
CRITIQUE = ("已记下这餐。\n\n这顿我看清楚了：焯水绿叶菜、肠粉或米皮卷。\n\n"
            "整体评价：这顿饭看起来非常清淡。\n\n热量估算（按一个人吃完）：\n"
            "· 焯水绿叶菜 约 30-50 大卡\n· 肠粉或米皮卷 约 150-200 大卡")


class _FakeKf:
    def __init__(self):
        self.sent = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)


class _Stub:
    """理解层先看更正。模型认成问答后，代码再核验写入。点评返回 None 走规则兜底。"""

    def __init__(self):
        self.calls = 0
        self.critiques = []

    def understand(self, message_batch, client_context, session_summary=""):
        self.calls += 1
        return UnderstandResult(
            output=UnderstandingOutput(
                intent="qa", qa_subtype="lifestyle",
                extracted_data=ExtractedData(),
                draft_reply="理解层先看过。",
            ),
            parse_error=False, model="stub", raw="")

    def critique_photo(self, desc, **kwargs):
        self.critiques.append((desc, kwargs))
        return None


def _pipe(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="t_book_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.setenv("PROFILE_LINK_SECRET", "test-secret")
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()
    stub = _Stub()
    pipe = KfPipeline(kf=_FakeKf(), understander=stub,
                      cursor_store=CursorStore(Path(workdir) / "c.json"))
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
    finally:
        s.close()
    return pipe, stub


def _seed_meal(foods=None, critique=CRITIQUE):
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        item = DietItem(item=VL.replace("[图片] ", "")[:40] + "…", meal="dinner",
                        foods=foods)
        RecordRepository(s).save_input(
            client_id=profile.id, raw_text=VL + "\n我今天晚饭吃这个，帮我分析",
            extracted=ExtractedData(diet=[item]),
            normalized_metrics=[], confidence=0.9, msgid=f"meal-{uuid.uuid4().hex[:6]}")
        MessageLogRepository(s).log(KF, USER, "out", critique)
        return profile.id
    finally:
        s.close()


def _meal(pid):
    s = db.get_session()
    try:
        rec = RecordRepository(s).latest_with_diet(pid)
        return dict(rec.diet[0]), rec.raw_text
    finally:
        s.close()


# ---------- 纯函数 ----------

def test_parse_and_locate_white_item_from_vl_desc():
    foods = foods_from_critique(CRITIQUE)
    assert foods == ["焯水绿叶菜", "肠粉或米皮卷"]
    corr = parse_item_correction("白的是铁棍山药，已经去皮")
    assert corr and corr.color_hint == "白" and corr.new_item == "铁棍山药"
    new, old, shown = apply_item_correction(foods, corr, VL)
    # 「白色分隔盘」是餐具，不能把焯水绿叶菜换掉
    assert old == "肠粉或米皮卷"
    assert new == ["焯水绿叶菜", "铁棍山药（已经去皮）"]
    assert shown == "铁棍山药（已经去皮）"


def test_parse_variants_and_non_corrections():
    assert parse_item_correction("不是肠粉，是山药").old_hint == "肠粉"
    assert parse_item_correction("肠粉其实是山药").new_item == "山药"
    assert parse_item_correction("那盘其实是鸡胸").generic
    assert parse_item_correction("今天好累") is None
    assert parse_item_correction("营养粉不是奶粉") is None  # 只是备注
    two = ["焯水绿叶菜", "肠粉或米皮卷"]
    assert apply_item_correction(two, parse_item_correction("这个是山药"), VL) is None


def test_negation_tail_partial_replace_and_eater_are_not_new_dishes():
    yam = parse_item_correction("白的是山药不是土豆")
    assert yam and yam.new_item == "山药" and not yam.extra
    assert "不是" not in yam.new_item and "土豆" not in yam.new_item
    beef = parse_item_correction("红烧肉其实是卤牛肉")
    replaced, old, shown = apply_item_correction(["红烧肉米饭"], beef, "")
    assert old == "红烧肉米饭" and shown == "卤牛肉米饭"
    assert replaced == ["卤牛肉米饭"]
    # 两项都含红烧肉：问，不改掉其中一道
    assert apply_item_correction(["红烧肉米饭", "红烧肉粥"], beef, "") is None
    for sentence in (
        "红烧肉其实是我妈吃的",
        "红烧肉其实是我爸的",
        "米饭其实是给孩子的",
        "不是米饭，是我老公吃的",
    ):
        corr = parse_item_correction(sentence)
        assert corr and is_eater_not_dish(corr.new_item)
    # 糙米饭里的「米饭」不算旧菜还在
    assert correction_verified(
        [{"item": "糙米饭", "foods": ["糙米饭"]}], "米饭", "糙米饭", hint="米饭")
    # 兄弟行还留着红烧肉，不得判已改
    assert not correction_verified(
        [{"item": "米饭、卤牛肉", "foods": ["米饭", "卤牛肉"]},
         {"item": "红烧肉", "foods": ["红烧肉"]}],
        "红烧肉", "卤牛肉", hint="红烧肉")
    critique = "刚才那顿我记得：糙米饭。\n· 米饭一小碗：约 150–200 大卡\n· 整顿大约 400 大卡"
    cleaned = drop_old_dish_calorie_lines(critique, "米饭", "糙米饭", hint="米饭")
    assert "米饭一小碗" not in cleaned
    assert "400 大卡" in cleaned
    # 上一餐有清单、这一餐的点评没有：不往前借
    history = [
        SimpleNamespace(direction="out", content="已记下这餐。\n这顿我看清楚了：米饭、红烧肉。"),
        SimpleNamespace(direction="out", content="已记下这餐。这顿没有拆出菜名。"),
    ]
    assert foods_from_latest_meal_critique(history) == []


# ---------- 管线：写入 + 核验 + 回执一致 ----------

def test_white_is_yam_correction_updates_items_and_claim_matches(monkeypatch):
    pipe, stub = _pipe(monkeypatch)
    pid = _seed_meal()
    reply = pipe._reply(["白的是铁棍山药，已经去皮"], KF, USER, "m-yam")
    d, raw = _meal(pid)
    assert d["foods"] == ["焯水绿叶菜", "铁棍山药（已经去皮）"]
    assert "铁棍山药" in d["item"]
    assert "肠粉" not in d["item"] and "米皮卷" not in d["item"]
    assert "肠粉" in (d.get("original_item") or "") or d.get("original_item")
    assert "客户更正：白的是铁棍山药，已经去皮" in (d.get("note") or "")
    assert "客户更正：白的是铁棍山药" in raw
    # 回执与库一致，且不再是旧的含糊「更正记下」
    assert "已把这餐里的「肠粉或米皮卷」改成「铁棍山药（已经去皮）」" in reply
    assert "更正记下" not in reply
    # 重算点评：按更正后的菜名、追问口吻。理解层先看过，再由代码核验。
    assert stub.calls == 1
    assert stub.critiques and "铁棍山药" in stub.critiques[-1][0]
    assert stub.critiques[-1][1].get("followup") is True
    assert "肠粉" not in reply.split("改成", 1)[1]


def test_unlocatable_correction_does_not_claim(monkeypatch):
    pipe, stub = _pipe(monkeypatch)
    pid = _seed_meal()
    before, _ = _meal(pid)
    reply = pipe._reply(["那个其实是山药"], KF, USER, "m-amb")
    after, _ = _meal(pid)
    assert "没改到记录里" in reply
    assert "已把这餐里的" not in reply and "更正记下" not in reply
    assert after.get("item") == before.get("item")
    assert not after.get("foods")


def test_write_not_verified_does_not_claim(monkeypatch):
    pipe, stub = _pipe(monkeypatch)
    pid = _seed_meal()
    monkeypatch.setattr(RecordRepository, "replace_diet_foods",
                        lambda self, rec, foods, note=None: True)  # 假装成功但没写
    reply = pipe._reply(["白的是铁棍山药，已经去皮"], KF, USER, "m-fake")
    d, _ = _meal(pid)
    assert "没改到记录里" in reply
    assert "已把这餐里的" not in reply
    assert "铁棍山药" not in (d.get("item") or "")


def _all_diet(pid):
    s = db.get_session()
    try:
        rows = []
        for rec in RecordRepository(s).list_for_client(pid):
            for d in rec.diet or []:
                if isinstance(d, dict):
                    rows.append(d)
        return rows
    finally:
        s.close()


def _dish_blob(row: dict) -> str:
    foods = "、".join(str(f) for f in (row.get("foods") or []))
    return f"{row.get('item') or ''} {foods}"


def test_split_meal_records_update_together_and_book_shows_one_line(monkeypatch):
    """「米饭、红烧肉」拆成两条时，「红烧肉其实是卤牛肉」要整餐改完，健康本只剩一行。"""
    pipe, stub = _pipe(monkeypatch)
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        repo = RecordRepository(s)
        now = datetime.utcnow()
        rice = repo.save_input(
            client_id=profile.id, raw_text="米饭",
            extracted=ExtractedData(diet=[DietItem(item="米饭", meal="dinner")]),
            normalized_metrics=[], confidence=0.9, msgid="split-rice")
        pork = repo.save_input(
            client_id=profile.id, raw_text="红烧肉",
            extracted=ExtractedData(diet=[DietItem(item="红烧肉", meal="dinner")]),
            normalized_metrics=[], confidence=0.9, msgid="split-pork")
        rice.created_at = now - timedelta(minutes=3)
        pork.created_at = now
        s.commit()
        MessageLogRepository(s).log(
            KF, USER, "out",
            "已记下这餐。\n这顿我看清楚了：米饭、红烧肉。\n热量估算：约 600 大卡")
        pid = profile.id
    finally:
        s.close()
    reply = pipe._reply(["红烧肉其实是卤牛肉"], KF, USER, "m-beef")
    rows = _all_diet(pid)
    assert rows and all("红烧肉" not in _dish_blob(d) for d in rows)
    assert any("卤牛肉" in _dish_blob(d) and "米饭" in _dish_blob(d) for d in rows)
    s = db.get_session()
    try:
        book = build_health_book(RecordRepository(s).list_for_client(pid))
    finally:
        s.close()
    assert [m["text"] for m in book["meals"]] == ["米饭、卤牛肉"]
    assert "已把这餐里的「红烧肉」改成「卤牛肉」" in reply
    assert "没改到" not in reply
    assert stub.calls == 1


def test_do_not_borrow_previous_meal_dish_list(monkeypatch):
    """午餐有菜名、晚餐这条点评没有：两句更正都不得改晚餐，并说没改到。"""
    pipe, _stub = _pipe(monkeypatch)
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        repo = RecordRepository(s)
        now = datetime.utcnow()
        lunch = repo.save_input(
            client_id=profile.id, raw_text="午饭",
            extracted=ExtractedData(diet=[DietItem(
                item="米饭、红烧肉", meal="lunch", foods=["米饭", "红烧肉"])]),
            normalized_metrics=[], confidence=0.9, msgid="lunch-list")
        dinner_item = "晚饭这盘反光，看不清是糊糊的主食还是深色的肉，先按照片原样记下。"
        dinner = repo.save_input(
            client_id=profile.id, raw_text=dinner_item,
            extracted=ExtractedData(diet=[DietItem(item=dinner_item, meal="dinner")]),
            normalized_metrics=[], confidence=0.9, msgid="dinner-nolist")
        lunch.created_at = now - timedelta(minutes=30)
        dinner.created_at = now
        s.commit()
        logs = MessageLogRepository(s)
        logs.log(KF, USER, "out",
                 "已记下这餐。\n这顿我看清楚了：米饭、红烧肉。\n热量估算：约 600 大卡")
        logs.log(KF, USER, "out", "已记下这餐。这顿没有拆出菜名。整体评价：先按照片记着。")
        pid = profile.id
    finally:
        s.close()
    before = _all_diet(pid)
    dinner_before = [d for d in before if d.get("meal") == "dinner"]
    for sentence in ("红烧肉其实是卤牛肉", "不是米饭，是糙米饭"):
        reply = pipe._reply([sentence], KF, USER, f"m-noborrow-{sentence[:2]}")
        assert "没改到" in reply
        assert "已把这餐里的" not in reply
    after = _all_diet(pid)
    dinner_after = [d for d in after if d.get("meal") == "dinner"]
    assert dinner_after == dinner_before
    lunch_foods = [d.get("foods") for d in after if d.get("meal") == "lunch"]
    assert lunch_foods == [["米饭", "红烧肉"]]


def test_eater_is_not_a_dish_name(monkeypatch):
    pipe, _stub = _pipe(monkeypatch)
    pid = _seed_meal(
        foods=["米饭", "红烧肉"],
        critique="已记下这餐。\n这顿我看清楚了：米饭、红烧肉。\n热量估算：约 500 大卡")
    before = _all_diet(pid)
    for sentence in (
        "红烧肉其实是我妈吃的",
        "红烧肉其实是我爸的",
        "米饭其实是给孩子的",
        "不是米饭，是我老公吃的",
    ):
        reply = pipe._reply([sentence], KF, USER, f"m-who-{sentence[:4]}")
        assert "没改到" in reply
        assert "已把这餐里的" not in reply
        assert "已改" not in reply
    after = _all_diet(pid)
    assert [d.get("foods") for d in after] == [d.get("foods") for d in before]
    assert [d.get("item") for d in after] == [d.get("item") for d in before]


def test_do_not_write_more_or_less_than_the_customer_said(monkeypatch):
    pipe, _stub = _pipe(monkeypatch)
    pid = _seed_meal()
    reply = pipe._reply(["白的是山药不是土豆"], KF, USER, "m-yam-not-potato")
    rows = _all_diet(pid)
    foods = rows[0]["foods"]
    assert "山药" in foods
    assert "焯水绿叶菜" in foods
    assert all("不是" not in f and f != "山药不是土豆" and "土豆" not in f for f in foods)
    assert "已把这餐里的" in reply and "山药" in reply
    assert "没改到" not in reply

    pipe, _stub = _pipe(monkeypatch)
    pid = _seed_meal(
        foods=["红烧肉米饭"],
        critique="已记下这餐。\n这顿我看清楚了：红烧肉米饭。\n热量估算：约 500 大卡")
    reply = pipe._reply(["红烧肉其实是卤牛肉"], KF, USER, "m-partial")
    foods = _all_diet(pid)[0]["foods"]
    assert foods == ["卤牛肉米饭"]
    assert "卤牛肉米饭" in reply
    assert "没改到" not in reply

    pipe, _stub = _pipe(monkeypatch)
    pid = _seed_meal(
        foods=["红烧肉米饭", "红烧肉粥"],
        critique="已记下这餐。\n这顿我看清楚了：红烧肉米饭、红烧肉粥。\n热量估算：约 500 大卡")
    before = _all_diet(pid)
    reply = pipe._reply(["红烧肉其实是卤牛肉"], KF, USER, "m-ambiguous")
    after = _all_diet(pid)
    assert "没改到" in reply
    assert "已把这餐里的" not in reply
    assert after[0]["foods"] == before[0]["foods"] == ["红烧肉米饭", "红烧肉粥"]
    assert "红烧肉粥" in after[0]["foods"]


def test_brown_rice_substring_verifies_and_drops_old_calorie_line(monkeypatch):
    pipe, stub = _pipe(monkeypatch)
    pid = _seed_meal(
        foods=["米饭"],
        critique="已记下这餐。\n这顿我看清楚了：米饭。\n热量估算：\n· 米饭一小碗：约 150-200 大卡")
    reply = pipe._reply(["不是米饭是糙米饭"], KF, USER, "m-brown")
    foods = _all_diet(pid)[0]["foods"]
    assert foods == ["糙米饭"]
    assert "已把这餐里的「米饭」改成「糙米饭」" in reply
    assert "没改到" not in reply
    bad = [ln for ln in reply.splitlines()
           if "大卡" in ln and "米饭" in ln and "糙米饭" not in ln]
    assert bad == []
    assert stub.calls == 1


def test_note_only_correction_says_note_not_corrected(monkeypatch):
    pipe, stub = _pipe(monkeypatch)
    pid = _seed_meal(foods=["菠萝炒饭"],
                     critique="已记下这餐。\n这顿我看清楚了：菠萝炒饭。\n整体评价：蛋白少。\n热量估算：约 400")
    reply = pipe._reply(["表面橙色的是肉松"], KF, USER, "m-note")
    d, _ = _meal(pid)
    assert reply.startswith("已在这餐加上备注")
    assert d["foods"] == ["菠萝炒饭"]
    assert "肉松" in (d.get("note") or "")


# ---------- 健康本视图模型 ----------

def _rec(**kw):
    base = dict(id=1, created_at=datetime.utcnow() - timedelta(hours=2), edited_at=None,
                raw_text="", diet=[], metrics=[], exercise=[], adherence=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_health_book_shows_corrected_meal_and_skips_plan_and_revoked():
    recs = [
        _rec(id=1, diet=[{"item": "焯水绿叶菜、铁棍山药（已经去皮）", "meal": "dinner",
                          "foods": ["焯水绿叶菜", "铁棍山药（已经去皮）"],
                          "note": "客户更正：白的是铁棍山药，已经去皮"}],
             edited_at=datetime.utcnow() - timedelta(hours=1)),
        _rec(id=2, metrics=[{"type": "weight", "value": 90.0, "unit": "kg"}]),
        _rec(id=3, adherence="yes"),                       # 方案依从：不进健康本
        _rec(id=4, raw_text="[已撤销] 火锅", diet=[{"item": "火锅"}]),
        _rec(id=5, created_at=datetime.utcnow() - timedelta(days=30),
             diet=[{"item": "旧的一餐"}]),
    ]
    book = build_health_book(recs, {"emotion": [{"label": "睡眠差"}]})
    texts = [m["text"] for m in book["meals"]]
    assert texts == ["焯水绿叶菜、铁棍山药（已经去皮）"]
    assert book["meals"][0]["meal"] == "晚餐" and book["meals"][0]["edited"]
    assert book["metrics"][0]["label"] == "体重"
    assert book["emotion"][0]["label"] == "睡眠差"
    assert book["newest_record_at"] is not None


def test_stale_summary_detected_and_howami_regenerates():
    now = datetime.utcnow()
    old_summary = {"version": 1, "window_days": 14,
                   "updated_at": (now - timedelta(days=9)).isoformat(timespec="seconds"),
                   "text": "近 14 天档案摘要：\n· 情绪/状态：睡眠差。"}
    newest = now - timedelta(hours=1)
    assert summary_is_stale(old_summary, newest)
    assert not summary_is_stale(
        dict(old_summary, updated_at=now.isoformat(timespec="seconds")), newest)
    assert summary_is_stale(
        dict(old_summary, updated_at=(now - timedelta(days=20)).isoformat()), None)

    book = build_health_book([_rec(diet=[{"item": "x", "meal": "dinner",
                                          "foods": ["焯水绿叶菜", "铁棍山药（已经去皮）"]}])],
                             {})
    shadow = merge_shadow({"emotion": [{"label": "睡眠差"}]}, records_as_shadow(book))
    res = generate_howami(shadow, completeness=1.0, profile_summary=old_summary,
                          newest_record_at=book["newest_record_at"])
    assert res["summary_stale"] is True
    assert "铁棍山药" in res["draft"]
    assert "近窗暂无比摘要更新的明细" not in res["draft"]


# ---------- H5 页面端到端 ----------

@pytest.fixture()
def app_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/me.db")
    monkeypatch.setenv("WEWORK_CORPID", "ww_test")
    monkeypatch.setenv("WEWORK_SECRET", "secret")
    monkeypatch.setenv("WEWORK_AGENTID", "1000001")
    monkeypatch.setenv("WEWORK_TOKEN", "tokentoken")
    monkeypatch.setenv("WEWORK_ENCODING_AES_KEY",
                       base64.b64encode(os.urandom(32)).decode()[:43])
    monkeypatch.setenv("WORKBENCH_TOKEN", "tok")
    monkeypatch.setenv("PROFILE_LINK_SECRET", "test-secret")
    db.reset_for_tests()
    from gateway.webhook.main import build_app
    yield TestClient(build_app())
    db.reset_for_tests()


def test_h5_me_shows_corrected_meal_and_flags_stale_summary(app_client):
    from h5.sign import sign_uid
    uid = f"u_{uuid.uuid4().hex[:8]}"
    s = db.get_session()
    try:
        repo = ClientRepository(s)
        c = repo.get_or_create(uid, "kf")
        c.profile_summary = {
            "version": 1, "window_days": 14,
            "updated_at": (datetime.utcnow() - timedelta(days=9)).isoformat(timespec="seconds"),
            "text": "近 14 天档案摘要：\n· 情绪/状态：睡眠差。"}
        c.shadow_data = {"emotion": [{"label": "睡眠差"}], "meals": []}
        s.commit()
        AdviceDraftRepository(s).save(
            client_id=c.id, external_userid=uid, open_kfid="kf", kind="howami_self",
            user_text="我最近怎么样",
            draft_text="近 14 天档案摘要：\n· 情绪/状态：睡眠差。\n\n近窗补充：\n· 近窗暂无比摘要更新的明细。")
        records = RecordRepository(s)
        records.save_input(
            client_id=c.id, raw_text=VL,
            extracted=ExtractedData(diet=[DietItem(item=VL[:40], meal="dinner",
                                                   foods=["焯水绿叶菜", "肠粉或米皮卷"])]),
            normalized_metrics=[], confidence=0.9, msgid="h5-meal")
        rec = records.latest_with_diet(c.id)
        assert records.replace_diet_foods(
            rec, ["焯水绿叶菜", "铁棍山药（已经去皮）"], note="白的是铁棍山药，已经去皮")
        records.save_input(
            client_id=c.id, raw_text="今天吃了",
            extracted=ExtractedData(adherence=AdherenceStatus.YES),
            normalized_metrics=[], confidence=0.9, msgid="h5-adh")
    finally:
        s.close()

    page = app_client.get(f"/h5/me?u={uid}&sig={sign_uid(uid)}")
    assert page.status_code == 200
    assert "id='me-meals'" in page.text
    meals_html = page.text.split("id='me-meals'", 1)[1].split("</section>", 1)[0]
    assert "铁棍山药（已经去皮）" in meals_html
    assert "肠粉" not in meals_html
    assert "晚餐" in meals_html
    assert "客户更正" in meals_html
    assert "id='me-howami-stale'" in page.text
    assert "方案" not in meals_html

    r = app_client.post("/h5/me/howami", data={"u": uid, "sig": sign_uid(uid)},
                        follow_redirects=True)
    assert r.status_code == 200
    draft = r.text.split("id='me-howami'>", 1)[1].split("</div>", 1)[0]
    assert "铁棍山药" in draft
    assert "近窗暂无比摘要更新的明细" not in draft
    assert "id='me-howami-stale'" not in r.text
