"""报告身份不符闸门 + 亲属档容量 + 选择解析（无 DashScope）"""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace

from ai_platform.understand.report_ocr import ReportExtraction, ReportMetric
from shared.utils.report_identity import (
    MAX_RELATIVES,
    can_accept_relative,
    identity_mismatch,
    report_identity_choice,
    resolve_report_subject,
)


class _P:
    def __init__(self, age=None, gender=None):
        self.age = age
        self.gender = gender


class _QaFirst:
    """整体分析先经过理解层，指标仍由代码从草稿里读。"""

    def understand(self, *args, **kwargs):
        from ai_platform.understand.understander import UnderstandResult
        from shared.schemas.understanding import ExtractedData, UnderstandingOutput
        return UnderstandResult(
            output=UnderstandingOutput(
                intent="qa", qa_subtype="lifestyle",
                extracted_data=ExtractedData(),
                draft_reply="理解层先看过。",
                risk_flags=["NONE"],
            ),
            parse_error=False, model="stub", raw="")


def test_mismatch_gender():
    m = identity_mismatch(_P(66, "女"), SimpleNamespace(age=70, gender="男", patient_name="张三"))
    assert m is not None
    assert "性别" in (m.reasons[0] if m.reasons else "")
    assert "70" in m.report_who()


def test_mismatch_age_delta():
    m = identity_mismatch(_P(36, "男"), {"age": 70, "gender": "男"})
    assert m is not None
    assert any("年龄" in r for r in (m.reasons or []))


def test_no_mismatch_close_age():
    assert identity_mismatch(_P(66, "女"), {"age": 68, "gender": "女"}) is None


def test_no_mismatch_incomplete_profile():
    assert identity_mismatch(_P(None, None), {"age": 70, "gender": "男"}) is None


def test_no_mismatch_report_without_identity():
    assert identity_mismatch(_P(66, "女"), {"age": None, "gender": None}) is None


def test_choice_parsing():
    assert report_identity_choice("记到亲属档") == "relative"
    assert report_identity_choice("朋友") == "relative"
    assert report_identity_choice("朋友。") == "relative"
    assert report_identity_choice("记到朋友档") == "relative"
    assert report_identity_choice("是我朋友") == "relative"
    assert report_identity_choice("朋友推荐我补铬，要不要买？") is None
    assert report_identity_choice("这是我一个朋友两份体检报告") is None
    assert report_identity_choice("只解读，不建档") == "analyze_only"
    assert report_identity_choice("新建客户") == "new_client"
    assert report_identity_choice("2") == "analyze_only"
    assert report_identity_choice("随便聊聊") is None


def test_relative_capacity():
    assert can_accept_relative([], age=70, gender="男") is True
    one = [{"slot": 1, "age": 70, "gender": "男", "name": "父"}]
    assert can_accept_relative(one, age=65, gender="女") is True
    two = one + [{"slot": 2, "age": 65, "gender": "女", "name": "母"}]
    assert len(two) == MAX_RELATIVES
    assert can_accept_relative(two, age=40, gender="男") is False
    # 对齐已有槽可更新
    assert can_accept_relative(two, age=70, gender="男", name="父") is True


def test_merge_keeps_findings_and_exam_date():
    from ai_platform.understand.report_ocr import merge_report_payload
    old = {
        "metrics": [{"name": "空腹血糖", "type": "blood_glucose", "value": 9.0, "unit": "mmol/L"}],
        "findings": ["肝囊肿"],
        "exam_date": "2025-01-10",
        "patient_name": "张三",
        "summary": "生化",
    }
    new = {
        "metrics": [{"name": "肝内囊性低密度灶长径", "type": "other", "value": 20.0, "unit": "mm"}],
        "findings": ["双肾囊性灶"],
        "summary": "CT",
    }
    merged = merge_report_payload(old, new)
    assert merged["exam_date"] == "2025-01-10"
    assert merged["patient_name"] == "张三"
    assert "肝囊肿" in merged["findings"] and "双肾囊性灶" in merged["findings"]
    names = {m["name"] for m in merged["metrics"]}
    assert "空腹血糖" in names and "肝内囊性低密度灶长径" in names


def test_full_relative_keeps_pending_then_analyze_only(monkeypatch):
    """亲属档已满时不丢掉挂起包，随后「只解读」无需重发图片。"""
    from ai_platform.understand.understander import Understander
    from gateway.pipeline import CursorStore, KfPipeline
    from persistence import db
    from persistence.repositories import ClientRepository, DraftRepository
    from shared.constants import service_messages as sm

    workdir = tempfile.mkdtemp(prefix="t_ri_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    db.reset_for_tests()
    db.init_db()

    class _Kf:
        def __init__(self):
            self.sent = []

        def send_text(self, u, k, c):
            self.sent.append(c)

    understander = Understander(api_key="")
    pipe = KfPipeline(
        kf=_Kf(), understander=understander,
        cursor_store=CursorStore(Path(workdir) / "c.json"))

    def _no_llm(self, ext):
        raise AssertionError("只解读不得调用 DashScope")

    monkeypatch.setattr(
        "ai_platform.understand.health_comments.HealthCommenter.generate",
        _no_llm,
    )

    user, kf = "u_rel_full", "kf1"
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(user, kf, sm.CONSENT_VERSION)
        repo = ClientRepository(s)
        repo.upsert_relative_archive(user, age=40, gender="男", name="父")
        repo.upsert_relative_archive(user, age=38, gender="女", name="母")
        assert len(repo.list_relatives(user)) == MAX_RELATIVES
    finally:
        s.close()

    payload = {
        "doc_kind": "lab_report",
        "patient_name": "张三",
        "age": 70,
        "gender": "男",
        "exam_date": "2025-01-10",
        "metrics": [{
            "type": "blood_glucose", "name": "空腹血糖", "value": 9.0,
            "unit": "mmol/L", "category": "biochem", "ref_range": "", "flag": "H",
        }],
        "findings": ["肝囊肿"],
        "summary": "生化检验：空腹血糖偏高",
        "comments": "【初步评估】空腹血糖偏高，建议咨询医生复查。",
    }
    key = (kf, user)
    pipe._pending_report_identity[key] = {
        "payload": payload,
        "mismatch": {
            "profile_age": 66,
            "profile_gender": "女",
            "report_age": 70,
            "report_gender": "男",
            "report_name": "张三",
            "reasons": ["性别 女≠男"],
        },
        "open_kfid": kf,
    }

    full = pipe._reply(["记到亲属档"], kf, user, "rel-full")
    assert full == sm.REPORT_RELATIVE_FULL
    assert key in pipe._pending_report_identity
    kept = pipe._pending_report_identity[key]["payload"]
    assert kept["patient_name"] == "张三"
    assert kept["exam_date"] == "2025-01-10"
    assert kept["findings"] == ["肝囊肿"]

    s = db.get_session()
    try:
        assert DraftRepository(s).get_draft(user) is None
        assert len(ClientRepository(s).list_relatives(user)) == MAX_RELATIVES
    finally:
        s.close()

    analyzed = pipe._reply(["只解读"], kf, user, "analyze-only")
    assert analyzed.startswith(sm.REPORT_ANALYZE_ONLY_PREFIX)
    assert "空腹血糖偏高" in analyzed
    assert key not in pipe._pending_report_identity

    s = db.get_session()
    try:
        assert DraftRepository(s).get_draft(user) is None
    finally:
        s.close()



class _FakeKf:
    def __init__(self):
        self.sent = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, u, k, c):
        self.sent.append(c)

    def get_media(self, media_id):
        return f"fake-image-{media_id}".encode()


class _SeqExtractor:
    def __init__(self, items):
        self._items = list(items)

    def extract(self, image_bytes):
        return self._items.pop(0)


def _ext(summary, *, age=70, gender="男", name="张华斌", metrics=None, findings=None,
        exam_date=None):
    return ReportExtraction(
        doc_kind="lab_report",
        patient_name=name,
        age=age,
        gender=gender,
        exam_date=exam_date,
        metrics=metrics or [
            ReportMetric(
                type="blood_glucose", name="空腹血糖", value=9.0,
                unit="mmol/L", category="biochem", flag="H",
            ),
        ],
        findings=findings or [],
        summary=summary,
    )


def test_three_mismatch_images_ask_once(monkeypatch):
    """连发三张身份不符体检图：只问一次，指标合并进同一挂起包。"""
    from ai_platform.understand.understander import Understander
    from gateway.pipeline import CursorStore, KfPipeline
    from persistence import db
    from persistence.repositories import ClientRepository, DraftRepository
    from shared.constants import service_messages as sm

    workdir = tempfile.mkdtemp(prefix="t_ri_dedupe_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    db.reset_for_tests()
    db.init_db()

    page1 = _ext("生化检验：空腹血糖偏高", metrics=[
        ReportMetric(type="blood_glucose", name="空腹血糖", value=9.09,
                     unit="mmol/L", category="biochem", flag="H"),
    ])
    page2 = _ext("上腹部CT", age=70, gender="男", name="张华斌", metrics=[
        ReportMetric(type="other", name="肝内囊性低密度灶长径", value=20.0,
                     unit="mm", category="other"),
    ], findings=["肝囊肿"])
    page3 = ReportExtraction(
        doc_kind="lab_report", patient_name=None, age=None, gender=None,
        metrics=[
            ReportMetric(type="other", name="双肾囊性低密度灶较大者长径",
                         value=40.0, unit="mm", category="other"),
        ],
        findings=["双肾囊性灶"],
        summary="CT续页",
    )

    kf = _FakeKf()
    understander = Understander(api_key="")
    pipe = KfPipeline(
        kf=kf, understander=understander,
        report_extractor=_SeqExtractor([page1, page2, page3]),
        cursor_store=CursorStore(Path(workdir) / "c.json"))

    async def _noop(*a, **k):
        return None
    monkeypatch.setattr(pipe, "_fill_report_comments", _noop)

    user, open_kf = "u_zhb", "kf1"
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(user, open_kf, sm.CONSENT_VERSION)
        # 档案 45 男，报告 70 男 → 年龄差触发身份不符
        ClientRepository(s).update_profile(user, open_kf, age=45, gender="男")
    finally:
        s.close()

    for i in range(3):
        msg = {
            "msgtype": "image", "origin": 3, "external_userid": user,
            "msgid": f"img{i}", "image": {"media_id": f"m{i}"},
        }
        asyncio.run(pipe._process_msg(open_kf, msg))

    asks = [c for c in kf.sent if c.startswith("这份报告上的信息")]
    assert len(asks) == 1, kf.sent
    assert "张华斌" in asks[0] and "70" in asks[0] and "45" in asks[0]

    key = (open_kf, user)
    assert key in pipe._pending_report_identity
    pending = pipe._pending_report_identity[key]["payload"]
    names = {m["name"] for m in pending.get("metrics") or []}
    assert "空腹血糖" in names
    assert "肝内囊性低密度灶长径" in names
    assert "双肾囊性低密度灶较大者长径" in names
    findings = pending.get("findings") or []
    assert "肝囊肿" in findings and "双肾囊性灶" in findings

    s = db.get_session()
    try:
        # 绝不落本人草稿
        assert DraftRepository(s).get_draft(user) is None
        p = ClientRepository(s).get_or_create(user, open_kf)
        assert p.age == 45 and p.gender == "男"
    finally:
        s.close()


def test_matching_lab_reports_one_prefill(monkeypatch):
    """本人匹配时连发两张：一次稍等 + 一次链接，草稿合并。"""
    from ai_platform.understand.understander import Understander
    import gateway.pipeline as gp
    from gateway.pipeline import CursorStore, KfPipeline, LAB_REPORT_COALESCE_SEC
    from persistence import db
    from persistence.repositories import ClientRepository, DraftRepository
    from shared.constants import service_messages as sm

    workdir = tempfile.mkdtemp(prefix="t_ri_prefill_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.setattr(gp, "LAB_REPORT_COALESCE_SEC", 0.3)
    db.reset_for_tests()
    db.init_db()

    a = _ext("生化", age=45, gender="男", name="本人", metrics=[
        ReportMetric(type="blood_glucose", name="空腹血糖", value=5.2,
                     unit="mmol/L", category="biochem", flag="N"),
    ])
    b = _ext("血脂", age=45, gender="男", name="本人", metrics=[
        ReportMetric(type="blood_lipid_tc", name="总胆固醇", value=4.8,
                     unit="mmol/L", category="biochem", flag="N"),
    ])

    kf = _FakeKf()
    pipe = KfPipeline(
        kf=kf, understander=Understander(api_key=""),
        report_extractor=_SeqExtractor([a, b]),
        cursor_store=CursorStore(Path(workdir) / "c.json"))

    async def _noop(*a, **k):
        return None
    monkeypatch.setattr(pipe, "_fill_report_comments", _noop)

    user, open_kf = "u_self", "kf1"
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(user, open_kf, sm.CONSENT_VERSION)
        ClientRepository(s).update_profile(user, open_kf, age=45, gender="男")
    finally:
        s.close()

    async def _drain():
        for _ in range(40):
            pending = [t for t in asyncio.all_tasks()
                       if t is not asyncio.current_task() and not t.done()]
            if not pending:
                break
            await asyncio.wait(pending, timeout=0.2)

    async def _run_all():
        for i in range(2):
            msg = {
                "msgtype": "image", "origin": 3, "external_userid": user,
                "msgid": f"p{i}", "image": {"media_id": f"m{i}"},
            }
            await pipe._process_msg(open_kf, msg)
        await asyncio.sleep(0.35)
        await _drain()

    asyncio.run(_run_all())

    waits = [c for c in kf.sent if "稍等" in c or "识别整理" in c]
    prefills = [c for c in kf.sent if "/h5/profile" in c]
    assert len(waits) == 1, kf.sent
    assert len(prefills) == 1, kf.sent
    assert LAB_REPORT_COALESCE_SEC >= 60  # 生产默认仍 ≥60；本测已 monkeypatch=0

    s = db.get_session()
    try:
        draft = DraftRepository(s).get_draft(user)
        assert draft is not None
        names = {m["name"] for m in (draft.payload or {}).get("metrics") or []}
        assert "空腹血糖" in names and "总胆固醇" in names
    finally:
        s.close()



def test_relative_h5_shows_report_identity_hides_owner(monkeypatch):
    """亲属档 H5：表单身份是报告就诊人，不展示本人年龄/慢病/用药。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from h5.routes import router as h5_router
    from h5.sign import sign_uid
    from persistence import db
    from persistence.repositories import ClientRepository, DraftRepository
    from shared.constants import service_messages as sm

    workdir = tempfile.mkdtemp(prefix="t_ri_h5_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.setenv("PROFILE_LINK_SECRET", "test-only-secret")
    db.reset_for_tests()
    db.init_db()

    user = "u_rel_h5"
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(user, "kf1", sm.CONSENT_VERSION)
        ClientRepository(s).update_profile(user, "kf1", age=45, gender="男",
                                           tags=["高血压"], tags_confirmed=True,
                                           meds=["缬沙坦"], meds_confirmed=True)
        DraftRepository(s).save_draft(user, "kf1", {
            "doc_kind": "lab_report",
            "archive_target": "relative",
            "patient_name": "张华斌",
            "age": 70,
            "gender": "男",
            "exam_date": "2025-01-10",
            "summary": "生化检验：空腹血糖偏高",
            "metrics": [{
                "type": "blood_glucose", "name": "空腹血糖", "value": 9.09,
                "unit": "mmol/L", "category": "biochem", "ref_range": "3.9-6.1",
                "flag": "H",
            }],
            "findings": [],
            "comments": "",
        })
    finally:
        s.close()

    app = FastAPI()
    app.include_router(h5_router)
    client = TestClient(app)
    sig = sign_uid(user)
    r = client.get(f"/h5/profile?u={user}&sig={sig}")
    assert r.status_code == 200
    assert "完善亲属健康档案" in r.text
    assert "亲属身份（可改）" in r.text
    assert 'name="rel_name"' in r.text and "张华斌" in r.text
    assert 'value="70"' in r.text
    assert "不会改动" in r.text and ("本人" in r.text or "我的" in r.text)
    # Tab：我的 / 亲属
    assert ">我的<" in r.text and ">亲属<" in r.text
    assert "tab=relative" in r.text and "tab=self" in r.text
    assert 'class="tab on"' in r.text  # 默认落在亲属
    # 本人画像不得出现在亲属可编辑区
    assert "缬沙坦" not in r.text
    assert 'name="tags"' not in r.text
    assert 'name="meds"' not in r.text
    assert "保存到亲属档" in r.text
    # 本人 45 不应作为年龄输入值（亲属页）
    assert 'value="45"' not in r.text

    # 切到「我的」：只读本人，年龄 45，不出现亲属年龄输入 70 作为可编辑本人框
    r_self = client.get(f"/h5/profile?u={user}&sig={sig}&tab=self")
    assert r_self.status_code == 200
    assert "只读" in r_self.text or "我的身份" in r_self.text
    assert "45" in r_self.text
    assert 'name="rel_name"' not in r_self.text
    assert 'name="tags"' not in r_self.text  # 亲属写档中本人页不开放改档

    # POST：改亲属年龄，本人画像不变
    r = client.post(
        f"/h5/profile?u={user}&sig={sig}",
        data={
            "rel_name": "张华斌",
            "age": "71",
            "gender": "男",
            "m0_on": "1", "m0_value": "9.09", "m0_type": "blood_glucose",
            "m0_unit": "mmol/L", "m0_name": "空腹血糖",
        },
    )
    assert r.status_code == 200
    assert "亲属档" in r.text
    s = db.get_session()
    try:
        p = ClientRepository(s).get_or_create(user, "kf1")
        assert p.age == 45 and p.gender == "男"
        assert p.tags == ["高血压"] and p.meds == ["缬沙坦"]
        rels = ClientRepository(s).list_relatives(user)
        assert len(rels) == 1
        assert rels[0]["name"] == "张华斌"
        assert rels[0]["age"] == 71
        assert rels[0]["gender"] == "男"
        assert DraftRepository(s).get_draft(user) is None
    finally:
        s.close()


def test_overall_analysis_uses_draft_not_bmi(monkeypatch):
    """「整体分析体检报告」走草稿指标，不回体成分空 BMI。"""
    from ai_platform.understand.understander import Understander
    from gateway.pipeline import CursorStore, KfPipeline
    from persistence import db
    from persistence.repositories import ClientRepository, DraftRepository
    from shared.constants import service_messages as sm
    from shared.utils.report_text import (
        is_lab_report_overall_ask, looks_like_body_comp_compare,
    )

    ask = "我想让你整体分析下这份体检报告"
    assert is_lab_report_overall_ask(ask)
    assert not looks_like_body_comp_compare(ask)

    workdir = tempfile.mkdtemp(prefix="t_ri_overall_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    db.reset_for_tests()
    db.init_db()

    user, open_kf = "u_overall", "kf1"
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(user, open_kf, sm.CONSENT_VERSION)
        ClientRepository(s).update_profile(user, open_kf, age=45, gender="男")
        DraftRepository(s).save_draft(user, open_kf, {
            "doc_kind": "lab_report",
            "patient_name": "张华斌",
            "age": 70,
            "gender": "男",
            "summary": "生化检验：空腹血糖偏高",
            "metrics": [{
                "type": "blood_glucose", "name": "空腹血糖", "value": 9.09,
                "unit": "mmol/L", "category": "biochem", "ref_range": "3.9-6.1",
                "flag": "H",
            }],
            "findings": ["肝内囊性低密度灶"],
            "comments": "【初步评估】空腹血糖偏高，建议复查明日饮食。",
        })
    finally:
        s.close()

    kf = _FakeKf()
    pipe = KfPipeline(
        kf=kf, understander=_QaFirst(),
        cursor_store=CursorStore(Path(workdir) / "c.json"))
    reply = pipe._reply([ask], open_kf, user, "ov1")
    assert "BMI" not in reply and "体脂" not in reply
    assert "图里没有对上体重" not in reply
    assert "9.09" in reply or "空腹血糖" in reply
    assert "肝内囊性" in reply or "初步评估" in reply


def test_overall_ask_while_pending_is_analyze_only(monkeypatch):
    """身份挂起时说整体分析 → 只解读，不落本人草稿。"""
    from ai_platform.understand.understander import Understander
    from gateway.pipeline import CursorStore, KfPipeline
    from persistence import db
    from persistence.repositories import ClientRepository, DraftRepository
    from shared.constants import service_messages as sm

    workdir = tempfile.mkdtemp(prefix="t_ri_ov_pending_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    db.reset_for_tests()
    db.init_db()

    user, open_kf = "u_ov_p", "kf1"
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(user, open_kf, sm.CONSENT_VERSION)
        ClientRepository(s).update_profile(user, open_kf, age=45, gender="男")
    finally:
        s.close()

    kf = _FakeKf()
    pipe = KfPipeline(
        kf=kf, understander=_QaFirst(),
        cursor_store=CursorStore(Path(workdir) / "c.json"))
    pipe._pending_report_identity[(open_kf, user)] = {
        "payload": {
            "doc_kind": "lab_report",
            "patient_name": "张华斌",
            "age": 70,
            "gender": "男",
            "summary": "空腹血糖偏高",
            "metrics": [{
                "type": "blood_glucose", "name": "空腹血糖", "value": 9.09,
                "unit": "mmol/L", "flag": "H",
            }],
            "findings": ["双肾囊性灶"],
            "comments": "【初步评估】血糖偏高需关注。",
        },
        "mismatch": {
            "profile_age": 45, "profile_gender": "男",
            "report_age": 70, "report_gender": "男",
            "report_name": "张华斌", "reasons": ["年龄 45 vs 70"],
        },
        "open_kfid": open_kf,
        "asked_at": 0,
    }
    reply = pipe._reply(["我想让你整体分析下这份体检报告"], open_kf, user, "ov2")
    assert sm.REPORT_ANALYZE_ONLY_PREFIX in reply or "不写入" in reply
    assert "BMI" not in reply and "图里没有对上体重" not in reply
    assert "9.09" in reply or "血糖" in reply or "初步评估" in reply
    assert (open_kf, user) not in pipe._pending_report_identity
    s = db.get_session()
    try:
        assert DraftRepository(s).get_draft(user) is None
        p = ClientRepository(s).get_or_create(user, open_kf)
        assert p.age == 45
    finally:
        s.close()


def _upload(monkeypatch, user, profile_kw, pages):
    """离线上传若干张已提取的体检图。不调用真模型。"""
    from ai_platform.understand.understander import Understander
    from gateway.pipeline import CursorStore, KfPipeline
    from persistence import db
    from persistence.repositories import ClientRepository
    from shared.constants import service_messages as sm

    workdir = tempfile.mkdtemp(prefix="t_ri_subj_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    db.reset_for_tests()
    db.init_db()
    kf = _FakeKf()
    import gateway.pipeline as gp
    monkeypatch.setattr(gp, "LAB_REPORT_COALESCE_SEC", 0)
    pipe = KfPipeline(
        kf=kf, understander=Understander(api_key=""),
        report_extractor=_SeqExtractor(pages),
        cursor_store=CursorStore(Path(workdir) / "c.json"))

    async def _noop(*a, **k):
        return None
    monkeypatch.setattr(pipe, "_fill_report_comments", _noop)
    # settle 仍会发链接；一并 noop，避免测归人时断言被链接干扰
    monkeypatch.setattr(pipe, "_assess_and_settle_report_link", _noop)

    open_kf = "kf1"
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(user, open_kf, sm.CONSENT_VERSION)
        nick = profile_kw.pop("nickname", None)
        ClientRepository(s).update_profile(user, open_kf, **profile_kw)
        if nick:
            ClientRepository(s).set_nickname(user, nick)
    finally:
        s.close()
    for i, _page in enumerate(pages):
        msg = {
            "msgtype": "image", "origin": 3, "external_userid": user,
            "msgid": f"img{i}", "image": {"media_id": f"m{i}"},
        }
        asyncio.run(pipe._process_msg(open_kf, msg))
    return kf


def test_resolve_ambiguous_or_incomplete_does_not_guess():
    profile = SimpleNamespace(nickname="李四", age=45, gender="男")
    rel = SimpleNamespace(id=1, slot=1, name=None, age=44, gender="男")
    ambiguous = resolve_report_subject(
        profile, [rel], {"age": 45, "gender": "男", "patient_name": None})
    assert ambiguous.action == "ask" and ambiguous.ask_kind == "ambiguous"
    no_signal = resolve_report_subject(
        profile, [], {"age": None, "gender": None, "patient_name": None})
    assert no_signal.action == "ask" and no_signal.ask_kind == "empty_identity"
    full = [
        SimpleNamespace(id=1, slot=1, name="父", age=70, gender="男"),
        SimpleNamespace(id=2, slot=2, name="母", age=66, gender="女"),
    ]
    slots = resolve_report_subject(
        profile, full, {"patient_name": "赵六", "age": 30, "gender": "女"})
    assert slots.action == "ask" and slots.ask_kind == "slots_full"


def test_same_person_twice_appends_reports_sorted_by_date(monkeypatch):
    """同一人两份不同日期的报告：追加两行，按体检日期排序，不覆盖。"""
    from persistence import db
    from persistence.models import HealthReport
    from persistence.report_repository import ReportRepository
    from persistence.repositories import ClientRepository
    from sqlalchemy import select

    user = "u_same"
    kf = _upload(monkeypatch, user, {"nickname": "李四", "age": 45, "gender": "男"}, [
        _ext("生化", age=45, gender="男", name="李四", exam_date="2024-01-01"),
        _ext("复查", age=46, gender="男", name="李四", exam_date="2026-06-01"),
    ])
    assert not any(c.startswith("这份报告上的信息") for c in kf.sent)
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(user, "kf1")
        reps = ReportRepository(s).list_reports(profile.id, subject_type="self")
        assert [r.exam_date for r in reps] == ["2026-06-01", "2024-01-01"]
        assert all(r.subject_type == "self" and r.relative_id is None for r in reps)
        assert len(list(s.scalars(select(HealthReport)))) == 2
    finally:
        s.close()


def test_new_person_creates_relative_archive(monkeypatch):
    """对不上本人、亲属档还有空位：新建亲属档并把报告挂在这个人下面。"""
    from persistence import db
    from persistence.models import HealthReport, RelativeProfile
    from persistence.report_repository import ReportRepository
    from persistence.repositories import ClientRepository
    from sqlalchemy import select

    user = "u_newrel"
    kf = _upload(monkeypatch, user, {"nickname": "李四", "age": 40, "gender": "男"}, [
        _ext("生化", age=68, gender="女", name="王五", exam_date="2024-03-01"),
        _ext("复查", age=69, gender="女", name="王五", exam_date="2026-03-01"),
    ])
    assert not any(c.startswith("这份报告上的信息") for c in kf.sent)
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(user, "kf1")
        assert profile.age == 40 and profile.gender == "男" and profile.nickname == "李四"
        rels = list(s.scalars(select(RelativeProfile)))
        assert len(rels) == 1
        assert rels[0].name == "王五" and rels[0].gender == "女" and rels[0].age == 68
        reps = ReportRepository(s).list_reports(profile.id, subject_type="relative")
        assert [r.exam_date for r in reps] == ["2026-03-01", "2024-03-01"]
        assert all(
            r.relative_id == rels[0].id and r.subject_type == "relative" for r in reps)
        assert len(list(s.scalars(select(HealthReport)))) == 2
    finally:
        s.close()


def test_mismatch_name_asks_and_does_not_file(monkeypatch):
    """姓名对不上、年龄性别又像本人：询问，不猜是本人也不新建亲属。"""
    from persistence import db
    from persistence.models import HealthReport, RelativeProfile
    from persistence.repositories import ClientRepository, DraftRepository
    from sqlalchemy import select

    user = "u_name"
    kf = _upload(monkeypatch, user, {"nickname": "李四", "age": 45, "gender": "男"}, [
        _ext("生化", age=45, gender="男", name="张三", exam_date="2026-01-01"),
    ])
    asks = [c for c in kf.sent if c.startswith("这份报告上的信息")]
    assert len(asks) == 1
    assert "张三" in asks[0] and "李四" in asks[0]
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(user, "kf1")
        assert profile.nickname == "李四" and profile.age == 45 and profile.gender == "男"
        assert list(s.scalars(select(HealthReport))) == []
        assert list(s.scalars(select(RelativeProfile))) == []
        assert DraftRepository(s).get_draft(user) is None
    finally:
        s.close()


def test_body_comp_compare_still_works():
    from shared.utils.report_text import (
        compare_report_numbers, looks_like_body_comp_compare,
        looks_like_health_report,
    )
    batch = "\n".join([
        "[图片] 2026-10-08 体重 70.2 BMI 24.1 体脂率 28.5 内脏脂肪 10",
        "[图片] 2026-10-09 体重 69.8 BMI 23.9 体脂率 28.1 内脏脂肪 9",
        "[图片] 今天 体重 69.4 BMI 23.8 体脂率 27.6 内脏脂肪 9",
        "这个从上到下是三天前，10/08、10/09和今天的，帮我梳理一下对比",
    ])
    assert looks_like_health_report(batch)
    assert looks_like_body_comp_compare(batch)
    compared = compare_report_numbers(batch)
    assert "70.2" in compared and "69.4" in compared
