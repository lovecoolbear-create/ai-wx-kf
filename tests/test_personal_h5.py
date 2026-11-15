"""个人健康本 + 挂顾问 H5（ADR-005）"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from h5.personal import _today_html
from h5.sign import bind_url, me_url, sign_uid
from persistence import db
from persistence.repositories import ClientRepository, PlanRepository, RecordRepository, ShadowRepository
from shared.constants.service_mode import MODE_ADVISOR_BOUND, MODE_SELF
from shared.schemas.understanding import AdherenceStatus, DietItem, ExtractedData

_CST = timezone(timedelta(hours=8))


@pytest.fixture()
def app_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/me.db")
    monkeypatch.setenv("WEWORK_CORPID", "ww_test")
    monkeypatch.setenv("WEWORK_SECRET", "secret")
    monkeypatch.setenv("WEWORK_AGENTID", "1000001")
    monkeypatch.setenv("WEWORK_TOKEN", "tokentoken")
    import base64
    monkeypatch.setenv(
        "WEWORK_ENCODING_AES_KEY",
        base64.b64encode(os.urandom(32)).decode()[:43])
    monkeypatch.setenv("WORKBENCH_TOKEN", "tok")
    monkeypatch.setenv("PROFILE_LINK_SECRET", "test-secret")
    db.reset_for_tests()
    from gateway.webhook.main import build_app
    yield TestClient(build_app())
    db.reset_for_tests()


def test_me_book_readonly_and_bind_flow(app_client):
    uid = f"u_{uuid.uuid4().hex[:8]}"
    # seed shadow
    s = db.get_session()
    try:
        ShadowRepository(s).ingest_message(
            "m1", uid, "血压 128/82，中午吃了清蒸鱼", "s1")
    finally:
        s.close()

    bad = app_client.get(f"/h5/me?u={uid}&sig=deadbeef")
    assert bad.status_code == 403

    page = app_client.get(f"/h5/me?u={uid}&sig={sign_uid(uid)}")
    assert page.status_code == 200
    assert "我的健康本" in page.text
    assert "自用模式" in page.text
    assert "清蒸鱼" in page.text or "128/82" in page.text
    assert "确认写入" not in page.text  # 无顾问待确认操作
    assert "待确认" not in page.text

    # bind via signed page（顾问写进签名；未配置白名单时仍允许）
    issued = parse_qs(urlparse(bind_url(uid, "zhang_san")).query)
    b = app_client.get(
        f"/h5/bind?u={issued['u'][0]}&sig={issued['sig'][0]}"
        f"&advisor={issued['advisor'][0]}")
    assert b.status_code == 200
    assert "确认挂顾问" in b.text

    r = app_client.post(
        "/h5/bind",
        data={"u": uid, "sig": issued["sig"][0], "advisor": "zhang_san"},
        follow_redirects=True,
    )
    assert r.status_code == 200
    assert "已挂顾问" in r.text or "已绑定" in r.text
    assert "zhang_san" in r.text

    s = db.get_session()
    try:
        c = ClientRepository(s).get_or_create(uid, "")
        assert c.service_mode == MODE_ADVISOR_BOUND
        assert c.bound_advisor_userid == "zhang_san"
    finally:
        s.close()

    # unbind
    u = app_client.post(
        "/h5/unbind",
        data={"u": uid, "sig": sign_uid(uid)},
        follow_redirects=True,
    )
    assert u.status_code == 200
    assert "自用模式" in u.text
    s = db.get_session()
    try:
        c = ClientRepository(s).get_or_create(uid, "")
        assert c.service_mode == MODE_SELF
    finally:
        s.close()


def test_sidebar_bind_and_me_link(app_client):
    uid = f"u_{uuid.uuid4().hex[:8]}"
    page = app_client.get(f"/sidebar?t=tok&u={uid}")
    assert page.status_code == 200
    assert "服务模式" in page.text
    assert "一键标记已挂" in page.text
    assert "复制健康本链接" in page.text
    assert me_url(uid) in page.text or "/h5/me?" in page.text

    r = app_client.post(
        "/sidebar/bind",
        data={"t": "tok", "u": uid, "advisor": "adv_li"},
        follow_redirects=True,
    )
    assert r.status_code == 200
    assert "已挂顾问" in r.text
    assert "adv_li" in r.text


def test_me_howami_personal_summary(app_client):
    uid = f"u_{uuid.uuid4().hex[:8]}"
    s = db.get_session()
    try:
        ShadowRepository(s).ingest_message(
            "m2", uid, "空腹血糖 6.2，饭后走了半小时", "s1")
    finally:
        s.close()
    page = app_client.get(f"/h5/me?u={uid}&sig={sign_uid(uid)}")
    assert page.status_code == 200
    assert "我最近怎么样" in page.text
    assert "生成摘要" in page.text

    r = app_client.post(
        "/h5/me/howami",
        data={"u": uid, "sig": sign_uid(uid)},
        follow_redirects=True,
    )
    assert r.status_code == 200
    assert "摘要已生成" in r.text
    assert "me-howami" in r.text or "血糖" in r.text or "运动" in r.text


def _bj_day(offset: int = 0):
    return (datetime.now(_CST) + timedelta(days=offset)).date()


def _utc_at(day, hour: int) -> datetime:
    local = datetime(day.year, day.month, day.day, hour, 0, tzinfo=_CST)
    return local.astimezone(timezone.utc).replace(tzinfo=None)


def _section(html: str, element_id: str) -> str:
    marker = f"id='{element_id}'"
    assert marker in html
    return html.split(marker, 1)[1].split("</section>", 1)[0]


def _seed_meals_plan_and_relative(uid: str):
    """本人两天饮食 + 当天方案；两位亲属各有自己的指标。"""
    s = db.get_session()
    try:
        repo = ClientRepository(s)
        client = repo.get_or_create(uid, "kf")
        today = _bj_day(0)
        PlanRepository(s).upsert_active(
            client.id, title="控糖营",
            items=[{"name": "鱼油", "dose": "1粒", "timing": "早餐后",
                    "note": "不要出现的条目备注XYZ"}],
            reminder_script="催办话术不要出现ABC",
            notes="顾问内部备注不要出现DEF",
            starts_on=today,
        )
        records = RecordRepository(s)
        records.save_input(
            client.id, "早饭燕麦独特",
            ExtractedData(diet=[DietItem(item="燕麦独特", meal="breakfast", foods=["燕麦独特"])]),
            [], 0.9, f"{uid}-bf")
        breakfast = records.latest_with_diet(client.id)
        breakfast.created_at = _utc_at(today, 8)
        records.save_input(
            client.id, "昨天沙拉独特",
            ExtractedData(diet=[DietItem(item="沙拉独特", meal="lunch", foods=["沙拉独特"])]),
            [], 0.9, f"{uid}-lu")
        lunch = records.latest_with_diet(client.id)
        lunch.created_at = _utc_at(_bj_day(-1), 12)
        s.commit()
        repo.upsert_relative_archive(
            uid, name="张华斌", age=70, gender="男", relation="父亲",
            metrics=[{"name": "亲属CA199", "value": 40, "unit": "U/mL", "flag": "H"}],
            findings=["亲属报告原文胆囊"], summary="亲属摘要原文", exam_date="2026-09-01")
        repo.upsert_relative_archive(
            uid, name="李梅", age=68, gender="女", relation="母亲",
            metrics=[{"name": "母亲甲胎蛋白", "value": 3, "unit": "ng/mL"}],
            exam_date="2026-08-02")
        from persistence.report_repository import ReportRepository
        ReportRepository(s).add_report(
            client.id, subject_type="self", exam_date="2026-08-01",
            summary="本人报告摘要",
            metrics=[{"name": "本人同型半胱氨酸", "value": 12, "unit": "umol/L"}],
        )
    finally:
        s.close()


def test_today_card_title_is_plan_name_not_adherence_placeholder():
    """大字是方案名。原始 title 若是「还没说」也不进今日卡。"""
    card = _today_html({
        "code": "not_yet",
        "label": "还没说",
        "title": "还没说",
        "display_name": "E2E补剂测试",
        "items": [{"name": "鱼油", "dose": "1粒", "timing": "早餐后"}],
        "show_items": True,
    })
    assert "<div class='state'>E2E补剂测试</div>" in card
    assert "还没说" not in card
    assert "未命名" not in card
    assert "鱼油" in card and "1粒" in card and "早餐后" in card

    banned = _today_html({
        "code": "not_yet",
        "label": "",
        "title": "未命名",
        "display_name": "今日补剂",
        "items": [],
        "show_items": True,
    })
    assert "<div class='state'>今日补剂</div>" in banned
    assert "未命名" not in banned
    assert "暂无" not in banned
    assert "待填写" not in banned


def test_me_groups_meals_by_day_and_shows_today_status(app_client):
    uid = f"u_{uuid.uuid4().hex[:8]}"
    _seed_meals_plan_and_relative(uid)
    page = app_client.get(f"/h5/me?u={uid}&sig={sign_uid(uid)}")
    assert page.status_code == 200
    assert "不是医疗诊断" in page.text
    assert "data-kind=\"self\"" in page.text
    assert "我吃了" not in page.text
    assert "/h5/me/checkin" not in page.text
    assert "催办话术不要出现ABC" not in page.text
    assert "顾问内部备注不要出现DEF" not in page.text
    assert "不要出现的条目备注XYZ" not in page.text

    today = _section(page.text, "me-today")
    assert "data-status='not_yet'" in page.text
    assert "还没说" not in today
    assert "<div class='state'>控糖营</div>" in today
    assert "鱼油" in today
    assert "1粒" in today

    meals = _section(page.text, "me-meals")
    assert "方案" not in meals
    today_key = _bj_day(0).isoformat()
    yday_key = _bj_day(-1).isoformat()
    assert f"data-day='{today_key}'" in meals
    assert f"data-day='{yday_key}'" in meals
    today_block, yday_block = meals.split(f"data-day='{yday_key}'", 1)
    assert "燕麦独特" in today_block
    assert "沙拉独特" not in today_block
    assert "沙拉独特" in yday_block
    assert meals.find(today_key) < meals.find(yday_key)

    # 本人页看得到自己的报告，看不到亲属指标
    assert "本人同型半胱氨酸" in _section(page.text, "me-reports")
    assert "亲属CA199" not in page.text
    assert "母亲甲胎蛋白" not in page.text
    assert "id='me-who'" in page.text
    assert "张华斌" in page.text  # 只出现在切换条

    missing = app_client.post(
        "/h5/me/checkin",
        data={"u": uid, "sig": sign_uid(uid), "adherence": "yes"},
    )
    assert missing.status_code in (404, 405)


def test_me_today_status_follows_existing_adherence(app_client):
    uid = f"u_{uuid.uuid4().hex[:8]}"
    _seed_meals_plan_and_relative(uid)
    s = db.get_session()
    try:
        client = ClientRepository(s).get_or_create(uid, "kf")
        RecordRepository(s).save_input(
            client.id, "吃了",
            ExtractedData(adherence=AdherenceStatus.YES),
            [], 0.9, f"{uid}-yes")
    finally:
        s.close()
    yes = app_client.get(f"/h5/me?u={uid}&sig={sign_uid(uid)}")
    assert "data-status='yes'" in yes.text
    yes_today = _section(yes.text, "me-today")
    assert "已吃" in yes_today
    assert "<div class='state'>控糖营</div>" in yes_today
    assert "还没说" not in yes_today

    s = db.get_session()
    try:
        client = ClientRepository(s).get_or_create(uid, "kf")
        RecordRepository(s).save_input(
            client.id, "没吃",
            ExtractedData(adherence=AdherenceStatus.NO),
            [], 0.9, f"{uid}-no")
    finally:
        s.close()
    no = app_client.get(f"/h5/me?u={uid}&sig={sign_uid(uid)}")
    assert "data-status='no'" in no.text
    no_today = _section(no.text, "me-today")
    assert "未吃" in no_today
    assert "<div class='state'>控糖营</div>" in no_today
    assert "还没说" not in no_today


def test_me_no_plan_says_nothing_due(app_client):
    uid = f"u_{uuid.uuid4().hex[:8]}"
    page = app_client.get(f"/h5/me?u={uid}&sig={sign_uid(uid)}")
    assert page.status_code == 200
    assert "data-status='no_plan'" in page.text
    assert "今天没有要跟的方案" in page.text
    assert "id='me-who'" not in page.text


def test_me_relative_switch_does_not_mix_archives(app_client):
    uid = f"u_{uuid.uuid4().hex[:8]}"
    _seed_meals_plan_and_relative(uid)
    sig = sign_uid(uid)

    father = app_client.get(f"/h5/me?u={uid}&sig={sig}&who=r1")
    assert father.status_code == 200
    assert "data-kind=\"relative\"" in father.text
    assert "亲属CA199" in father.text
    assert "亲属报告原文胆囊" in father.text
    assert "（报告↑）" in father.text
    assert "不是医疗诊断" in father.text
    assert "燕麦独特" not in father.text
    assert "沙拉独特" not in father.text
    assert "鱼油" not in father.text
    assert "本人同型半胱氨酸" not in father.text
    assert "母亲甲胎蛋白" not in father.text
    assert "id='me-today'" not in father.text
    assert "我吃了" not in father.text

    mother = app_client.get(f"/h5/me?u={uid}&sig={sig}&who=rel:2")
    assert "母亲甲胎蛋白" in mother.text
    assert "亲属CA199" not in mother.text
    assert "燕麦独特" not in mother.text

    for who in ("r9", "wmOTHER_USER", "dep:someone:1"):
        stayed = app_client.get(f"/h5/me?u={uid}&sig={sig}&who={who}")
        assert "data-kind=\"self\"" in stayed.text
        assert "燕麦独特" in stayed.text
        assert "亲属CA199" not in stayed.text


def test_workbench_copies_signed_me_link(app_client):
    uid = f"u_{uuid.uuid4().hex[:8]}"
    s = db.get_session()
    try:
        ClientRepository(s).get_or_create(uid, "kf")
    finally:
        s.close()
    page = app_client.get(f"/workbench/client?t=tok&u={uid}")
    assert page.status_code == 200
    assert "复制健康本链接" in page.text
    assert f"/h5/me?u={uid}" in page.text
    assert sign_uid(uid) in page.text
