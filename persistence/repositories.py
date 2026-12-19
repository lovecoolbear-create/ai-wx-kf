"""仓储层：业务代码只经过这里访问数据库（禁止跨层直接写 SQL）"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from .models import (
    AdviceDraft, AdvisorTask, AlertLog, ArchiveEventLog, ArchiveMessage, ClientProfile,
    HealthRecord, KnowledgeItem, KnowledgePushLog, MessageLog, MsgEffect,
    MonthlyReportDraft, OfftopicTurn, PlanReminder, ProductCatalog, ProductDraft,
    ProfileDraft, ProfilePending, QualityReview, TreatmentPlan, WeeklyReportDraft)


class ClientRepository:
    def __init__(self, session: Session):
        self.s = session

    def get_or_create(self, external_userid: str, open_kfid: str) -> ClientProfile:
        client = self.s.scalar(
            select(ClientProfile).where(ClientProfile.external_userid == external_userid))
        if client is None:
            client = ClientProfile(external_userid=external_userid, open_kfid=open_kfid)
            client.recompute_completeness()
            self.s.add(client)
            self.s.commit()
        return client

    def get_by_external_userid(self, external_userid: str) -> Optional[ClientProfile]:
        """只读查询客户，不存在返回 None（不建档；供鉴权归属校验用）。"""
        return self.s.scalar(
            select(ClientProfile).where(ClientProfile.external_userid == external_userid))

    def set_nickname(self, external_userid: str, nickname: str) -> bool:
        """写入微信昵称（工作台展示用）；空串忽略。"""
        nick = (nickname or "").strip()
        if not nick:
            return False
        client = self.s.scalar(
            select(ClientProfile).where(
                ClientProfile.external_userid == external_userid))
        if client is None:
            return False
        if client.nickname == nick[:64]:
            return False
        client.nickname = nick[:64]
        self.s.commit()
        return True

    def apply_wecom_nicknames(self, customer_list: list[dict]) -> int:
        """把 batchget 返回的 customer_list 写入 nickname，返回更新条数。"""
        n = 0
        for info in customer_list or []:
            uid = (info.get("external_userid") or "").strip()
            nick = (info.get("nickname") or "").strip()
            if uid and nick and self.set_nickname(uid, nick):
                n += 1
        return n

    def set_consent(self, external_userid: str, open_kfid: str,
                    version: str, channel: str = "kf") -> ClientProfile:
        """记录客户授权（S8）：授权时间 + 文本版本 + 渠道，作为合规凭证"""
        from datetime import datetime, timezone
        from persistence.models import ConsentRecord
        client = self.get_or_create(external_userid, open_kfid)
        now = datetime.now(timezone.utc)
        client.consented_at = now
        client.consent_version = version
        client.consent_channel = (channel or "kf")[:32]
        client.consent_withdrawn_at = None
        client.service_disabled_at = None
        self.s.add(ConsentRecord(
            external_userid=external_userid,
            open_kfid=open_kfid or "",
            action="grant",
            version=version,
            channel=client.consent_channel,
        ))
        self.s.commit()
        return client

    def list_all(self, limit: int = 200) -> list[ClientProfile]:
        """N2 客户列表：全部在册客户（按 id 升序，脱敏在前端）"""
        return list(self.s.scalars(
            select(ClientProfile)
            .order_by(ClientProfile.id.asc())
            .limit(limit)))

    def update_profile(self, external_userid: str, open_kfid: str,
                       age: Optional[int] = None, gender: Optional[str] = None,
                       tags: Optional[list] = None, tags_confirmed: bool = False,
                       meds: Optional[list] = None,
                       meds_confirmed: bool = False) -> ClientProfile:
        """客户自填画像（S9 H5 提交）。已确认项不降级（确认后不再变回未确认）。"""
        client = self.get_or_create(external_userid, open_kfid)
        if age is not None:
            client.age = age
        if gender:
            client.gender = gender
        if tags is not None:
            client.tags = tags
        client.tags_confirmed = client.tags_confirmed or tags_confirmed
        if meds is not None:
            client.meds = meds
        client.meds_confirmed = client.meds_confirmed or meds_confirmed
        client.recompute_completeness()
        self.s.commit()
        return client

    # ---- 亲属档（MVP：挂在本人 shadow_data.relatives，最多 2 人）----

    def list_relatives(self, external_userid: str) -> list[dict]:
        client = self.get_by_external_userid(external_userid)
        if client is None:
            return []
        data = dict(client.shadow_data or {})
        rels = data.get("relatives") or []
        return list(rels) if isinstance(rels, list) else []

    def upsert_relative_archive(
        self, external_userid: str, *,
        age=None, gender=None, name=None, relation=None,
        metrics=None, findings=None, exam_date=None,
        summary=None, comments=None,
    ) -> dict | None:
        """写入/更新一位亲属档。已满 2 且无法按身份对齐到已有槽位时返回 None。"""
        from shared.utils.report_identity import MAX_RELATIVES
        from datetime import datetime, timezone
        client = self.get_by_external_userid(external_userid)
        if client is None:
            return None
        data = dict(client.shadow_data or {})
        rels = list(data.get("relatives") or [])
        g = (gender or "").strip() or None
        n = (name or "").strip() or None
        rel_term = (relation or "").strip() or None
        match_i = None
        # 带了称呼就只对齐同一称呼。年龄/性别对得上也不能占到另一位的槽。
        if rel_term:
            for i, r in enumerate(rels):
                if (isinstance(r, dict)
                        and (r.get("relation") or "").strip() == rel_term):
                    match_i = i
                    break
        if match_i is None and not rel_term:
            for i, r in enumerate(rels):
                if not isinstance(r, dict):
                    continue
                same_g = (not g or not r.get("gender") or r.get("gender") == g)
                same_a = (age is None or r.get("age") is None or r.get("age") == age)
                same_n = (not n or not r.get("name") or r.get("name") == n)
                if same_g and same_a and same_n and (g or age is not None or n):
                    match_i = i
                    break
        entry = {
            "slot": (match_i + 1) if match_i is not None else (len(rels) + 1),
            "relation": (relation or "").strip() or None,
            "name": n,
            "age": age,
            "gender": g,
            "exam_date": exam_date,
            "summary": (summary or "")[:200],
            "findings": list(findings or [])[:40],
            "metrics": list(metrics or [])[:40],
            "comments": (comments or "")[:2000],
            "updated_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds"),
        }
        if match_i is not None:
            # 保留原 relation/name 若新值为空
            old = rels[match_i]
            if not entry["relation"]:
                entry["relation"] = old.get("relation")
            if not entry["name"]:
                entry["name"] = old.get("name")
            entry["slot"] = old.get("slot") or (match_i + 1)
            rels[match_i] = entry
        else:
            if len(rels) >= MAX_RELATIVES:
                return None
            entry["slot"] = len(rels) + 1
            rels.append(entry)
        from sqlalchemy.orm.attributes import flag_modified
        data["relatives"] = rels
        client.shadow_data = data
        flag_modified(client, "shadow_data")
        self.s.commit()
        return entry

    def create_dependent_client(
        self, owner_external_userid: str, open_kfid: str, *,
        age=None, gender=None, nickname=None,
    ) -> "ClientProfile":
        """新建挂靠客户（无独立微信 userid）。external_userid=dep:{owner}:{n}。"""
        from datetime import datetime, timezone
        owner = self.get_or_create(owner_external_userid, open_kfid)
        data = dict(owner.shadow_data or {})
        owned = list(data.get("owned_clients") or [])
        n = len(owned) + 1
        dep_uid = f"dep:{owner_external_userid}:{n}"
        # 防撞
        while self.get_by_external_userid(dep_uid) is not None:
            n += 1
            dep_uid = f"dep:{owner_external_userid}:{n}"
        dep = ClientProfile(
            external_userid=dep_uid,
            open_kfid=open_kfid or owner.open_kfid,
            nickname=(nickname or "报告就诊人")[:64],
            age=age,
            gender=gender,
        )
        # 标记挂靠，便于工作台识别
        dep.shadow_data = {
            "owner_external_userid": owner_external_userid,
            "created_from": "report_identity_new_client",
            "created_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds"),
        }
        dep.recompute_completeness()
        self.s.add(dep)
        owned.append({"external_userid": dep_uid, "nickname": dep.nickname})
        from sqlalchemy.orm.attributes import flag_modified
        data["owned_clients"] = owned
        owner.shadow_data = data
        flag_modified(owner, "shadow_data")
        self.s.commit()
        return dep

    def ensure_walk_in(self, external_userid: str, open_kfid: str) -> ClientProfile:
        """散户直接进来：没有档案就建一份，不挂顾问。已有归属不改。"""
        return self.get_or_create(external_userid, open_kfid or "")

    def claim_walk_in(self, external_userid: str, open_kfid: str,
                      advisor_userid: str, *,
                      create: bool = True) -> tuple[ClientProfile | None, str]:
        """散户认领或扫码绑定。只在当前没有顾问时写入，先到先得。

        返回 (客户, 结果)。结果：
        bound 这次写入；already_mine 本来就是这位顾问；
        kept_other 已属于别人，不改绑；missing 不存在且 create 为假。
        条件更新在一条语句里完成，后到的并发认领对不上空归属。
        """
        from datetime import datetime, timezone
        from shared.constants.service_mode import MODE_ADVISOR_BOUND
        aid = (advisor_userid or "").strip()[:64]
        uid = (external_userid or "").strip()
        if not uid:
            raise ValueError("external_userid required")
        if not aid:
            raise ValueError("advisor_userid required")
        if create:
            self.get_or_create(uid, open_kfid or "")
        else:
            existing = self.get_by_external_userid(uid)
            if existing is None:
                return None, "missing"
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        blank = or_(
            ClientProfile.bound_advisor_userid.is_(None),
            func.trim(ClientProfile.bound_advisor_userid) == "",
        )
        result = self.s.execute(
            update(ClientProfile)
            .where(ClientProfile.external_userid == uid)
            .where(blank)
            .values(
                service_mode=MODE_ADVISOR_BOUND,
                bound_advisor_userid=aid,
                advisor_bound_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        self.s.commit()
        self.s.expire_all()
        client = self.get_by_external_userid(uid)
        if result.rowcount:
            return client, "bound"
        bound = (getattr(client, "bound_advisor_userid", None) or "").strip()
        if bound == aid:
            if (client.service_mode or "") != MODE_ADVISOR_BOUND:
                client.service_mode = MODE_ADVISOR_BOUND
                self.s.commit()
            return client, "already_mine"
        return client, "kept_other"

    def bind_advisor(self, external_userid: str, open_kfid: str,
                     advisor_userid: str) -> ClientProfile:
        """挂顾问。已属于其他顾问时不改绑，返回原客户。"""
        client, outcome = self.claim_walk_in(
            external_userid, open_kfid, advisor_userid, create=True)
        if client is None or outcome == "missing":
            raise ValueError("advisor bind failed")
        return client

    def unbind_advisor(self, external_userid: str, open_kfid: str = "") -> ClientProfile:
        """解绑顾问；档案留在个人侧，模式回到 self。数据不跟人走。"""
        from shared.constants.service_mode import MODE_SELF
        client = self.get_or_create(external_userid, open_kfid or "")
        client.service_mode = MODE_SELF
        client.bound_advisor_userid = None
        client.advisor_bound_at = None
        self.s.commit()
        return client

    def release_advisor_clients(self, advisor_userid: str) -> int:
        """顾问离职：其名下客户全部解绑，档案留在平台，不随顾问带走。"""
        from shared.constants.service_mode import MODE_SELF
        aid = (advisor_userid or "").strip()
        if not aid:
            return 0
        rows = list(self.s.scalars(
            select(ClientProfile).where(
                ClientProfile.bound_advisor_userid == aid)))
        for client in rows:
            client.service_mode = MODE_SELF
            client.bound_advisor_userid = None
            client.advisor_bound_at = None
        self.s.commit()
        return len(rows)

    def set_accept_outreach(self, client_id: int, accept: bool) -> bool:
        """360：小知识推送开关（不影响方案打卡催办）"""
        client = self.s.get(ClientProfile, client_id)
        if client is None:
            return False
        client.accept_outreach = bool(accept)
        self.s.commit()
        return True

    def set_is_advisor(self, client_id: int, is_advisor: bool) -> bool:
        """360：标记顾问账号（可走产品入库识图链路）"""
        client = self.s.get(ClientProfile, client_id)
        if client is None:
            return False
        client.is_advisor = bool(is_advisor)
        self.s.commit()
        return True

    def patch_shadow_prefs(self, client_id: int, **prefs) -> bool:
        """写入 shadow_data.prefs（如 diet_photo_auto）。"""
        from sqlalchemy.orm.attributes import flag_modified
        client = self.s.get(ClientProfile, client_id)
        if client is None or not prefs:
            return False
        data = dict(client.shadow_data or {})
        cur = dict(data.get("prefs") or {})
        cur.update(prefs)
        data["prefs"] = cur
        client.shadow_data = data
        flag_modified(client, "shadow_data")
        self.s.commit()
        return True

    @staticmethod
    def accepts_outreach(client: Optional[ClientProfile]) -> bool:
        """是否允许小知识推送；缺省 True（兼容旧行 / None）"""
        if client is None:
            return True
        v = getattr(client, "accept_outreach", True)
        return v is not False


class RecordRepository:
    def __init__(self, session: Session):
        self.s = session

    def find_by_msgid(self, msgid: str) -> Optional[HealthRecord]:
        if not msgid:
            return None
        return self.s.scalar(
            select(HealthRecord).where(HealthRecord.msgid == msgid))

    def set_ai_comment(self, record: HealthRecord, text: str) -> None:
        """顾问复核通过后，把体检建议写入已有打卡记录。"""
        record.ai_comment = text
        self.s.commit()

    def already_saved(self, msgid: str) -> bool:
        if not msgid:
            return False
        return self.s.scalar(
            select(HealthRecord.id).where(HealthRecord.msgid == msgid)) is not None

    def list_since(self, client_id: int, since) -> list[HealthRecord]:
        """S14 对话式自查：时间窗内打卡记录（升序）。
        SQLite 存的是 naive UTC，比较前剥掉时区避免字符串比较失真。"""
        if getattr(since, "tzinfo", None) is not None:
            since = since.replace(tzinfo=None)
        return list(self.s.scalars(
            select(HealthRecord)
            .where(HealthRecord.client_id == client_id,
                   HealthRecord.created_at >= since)
            .order_by(HealthRecord.created_at.asc())))

    def list_for_client(self, client_id: int, limit: int = 100) -> list[HealthRecord]:
        """N2 360 档案：某客户全部打卡记录（时间倒序，最新在前）"""
        return list(self.s.scalars(
            select(HealthRecord)
            .where(HealthRecord.client_id == client_id)
            .order_by(HealthRecord.created_at.desc())
            .limit(limit)))

    def count_for_client(self, client_id: int) -> int:
        """N2 客户列表：打卡总数"""
        return self.s.scalar(
            select(func.count()).select_from(HealthRecord)
            .where(HealthRecord.client_id == client_id)) or 0

    def checked_in_today(self, client_id: int) -> bool:
        """N7 断录检测：客户当日（北京时间）是否有打卡记录"""
        start = _beijing_today_start()
        n = self.s.scalar(
            select(func.count()).select_from(HealthRecord).where(
                HealthRecord.client_id == client_id,
                HealthRecord.created_at >= start))
        return bool(n)

    def today_count(self, client_id: int) -> int:
        """N7 断录：当日打卡次数"""
        start = _beijing_today_start()
        return self.s.scalar(
            select(func.count()).select_from(HealthRecord).where(
                HealthRecord.client_id == client_id,
                HealthRecord.created_at >= start)) or 0

    def latest(self, client_id: int, since_days: int = 1) -> Optional[HealthRecord]:
        """S15 纠错：客户最近一条未撤销的打卡（用于改/删最近一条）。"""
        from datetime import datetime, timedelta
        from shared.utils.health_context import is_revoked_record
        since = datetime.utcnow() - timedelta(days=since_days)
        rows = self.s.scalars(
            select(HealthRecord)
            .where(HealthRecord.client_id == client_id,
                   HealthRecord.created_at >= since)
            .order_by(HealthRecord.created_at.desc())
            .limit(8)).all()
        for rec in rows:
            if is_revoked_record(rec):
                continue
            return rec
        return None

    def latest_logged(self, client_id: int, hours: int = 4, kind: str | None = None,
                      *, minutes: int | None = None):
        """近几小时内最近一条未撤销打卡。kind=diet|exercise|metric 时按内容过滤。

        minutes 优先于 hours，给「这餐还开着」这种短窗口用。
        """
        from datetime import datetime, timedelta
        from shared.utils.health_context import is_revoked_record
        span = (timedelta(minutes=minutes) if minutes is not None
                else timedelta(hours=hours))
        since = datetime.utcnow() - span
        rows = self.s.scalars(
            select(HealthRecord)
            .where(HealthRecord.client_id == client_id,
                   HealthRecord.created_at >= since)
            .order_by(HealthRecord.created_at.desc())
            .limit(8)).all()
        for rec in rows:
            if is_revoked_record(rec):
                continue
            if kind == "diet" and rec.diet:
                return rec
            if kind == "exercise" and rec.exercise:
                return rec
            if kind == "metric" and rec.metrics:
                return rec
            if kind is None:
                return rec
        return None

    def latest_with_diet(self, client_id: int, hours: int = 4):
        return self.latest_logged(client_id, hours=hours, kind="diet")

    def append_record_correction(self, record: HealthRecord, user_text: str,
                                 kind: str | None = None) -> bool:
        """把客户原话写回刚才那条打卡，不另开一条。"""
        from datetime import datetime
        from sqlalchemy.orm.attributes import flag_modified
        note = (user_text or "").strip()
        if not note or record is None:
            return False
        piece = f"客户更正：{note}"
        kind = kind or ("diet" if record.diet else ("exercise" if record.exercise else "metric"))
        if kind == "diet" and record.diet:
            diet = [dict(d) for d in record.diet]
            first = diet[0]
            existing = (first.get("note") or "").strip()
            if note in existing:
                return False
            first["note"] = f"{existing}；{piece}" if existing else piece
            diet[0] = first
            record.diet = diet
            flag_modified(record, "diet")
        elif kind == "exercise" and record.exercise:
            ex = [dict(d) for d in record.exercise]
            first = ex[0]
            existing = (first.get("feeling") or "").strip()
            if note in existing:
                return False
            first["feeling"] = f"{existing}；{piece}" if existing else piece
            ex[0] = first
            record.exercise = ex
            flag_modified(record, "exercise")
        else:
            raw = (record.raw_text or "")
            if note in raw:
                return False
        raw = (record.raw_text or "").rstrip()
        if note not in raw:
            record.raw_text = f"{raw}\n{piece}" if raw else piece
        record.edited_at = datetime.utcnow()
        self.s.commit()
        return True

    def replace_diet_foods(self, record: HealthRecord, foods: list[str], *,
                           note: str | None = None) -> bool:
        """客户指认食材后按项替换这餐的菜名（不另开一条）。

        首次改动把原 item 存进 original_item 留痕；item 改写为菜名清单，
        健康本/近餐/周报都读到更正后的内容。返回是否已提交。
        """
        from datetime import datetime
        from sqlalchemy.orm.attributes import flag_modified
        from shared.utils.health_context import is_revoked_record
        if record is None or is_revoked_record(record) or not record.diet or not foods:
            return False
        diet = [dict(d) for d in record.diet]
        first = diet[0]
        # 同一条记录里的多行是同一餐：收成一行，避免只改 diet[0]、兄弟行还留着旧菜
        if not any(d.get("original_item") for d in diet):
            originals = []
            for d in diet:
                prev = str(d.get("item") or "").strip()
                if prev and prev not in originals:
                    originals.append(prev)
            if originals:
                first["original_item"] = originals[0] if len(originals) == 1 else "、".join(originals)
        else:
            first.setdefault("original_item", first.get("item"))
        first["foods"] = list(foods)
        first["item"] = "、".join(foods)
        if note:
            piece = note if note.startswith("客户更正：") else f"客户更正：{note}"
            existing = (first.get("note") or "").strip()
            if note not in existing:
                first["note"] = f"{existing}；{piece}" if existing else piece
        record.diet = [first]
        flag_modified(record, "diet")
        raw = (record.raw_text or "").rstrip()
        if note and note not in raw:
            record.raw_text = f"{raw}\n客户更正：{note}" if raw else f"客户更正：{note}"
        record.edited_at = datetime.utcnow()
        self.s.commit()
        return True

    def same_meal_records(self, anchor: HealthRecord, *, minutes: int = 20) -> list[HealthRecord]:
        """同一餐被拆成多条打卡时，把时间靠近、餐次相同的记录找齐。

        餐次不同（午餐 / 晚餐）的不算兄弟，避免把上一餐的菜并进来。
        """
        from datetime import timedelta
        from shared.utils.health_context import is_revoked_record

        def slot_of(rec: HealthRecord) -> str | None:
            for d in rec.diet or []:
                if isinstance(d, dict) and d.get("meal"):
                    return str(d.get("meal"))
            return None

        if anchor is None:
            return []
        if not anchor.diet or anchor.created_at is None:
            return [anchor]
        anchor_slot = slot_of(anchor)
        since = anchor.created_at - timedelta(minutes=minutes)
        out: list[HealthRecord] = []
        for rec in self.list_since(anchor.client_id, since):
            if is_revoked_record(rec) or not rec.diet or rec.created_at is None:
                continue
            if rec.created_at > anchor.created_at + timedelta(seconds=2):
                continue
            if rec.id == anchor.id:
                out.append(rec)
                continue
            gap = abs((anchor.created_at - rec.created_at).total_seconds())
            if gap > minutes * 60:
                continue
            other = slot_of(rec)
            if anchor_slot and other and anchor_slot == other:
                out.append(rec)
            elif anchor_slot is None and other is None and gap <= 180:
                out.append(rec)
        if not any(r.id == anchor.id for r in out):
            out.append(anchor)
        return out

    def detach_sibling_meals(self, anchor: HealthRecord, siblings: list[HealthRecord]) -> bool:
        """兄弟行的菜已经并进 anchor，清掉它们的饮食行，健康本才不会再显示旧菜。"""
        from datetime import datetime
        from sqlalchemy.orm.attributes import flag_modified
        if anchor is None:
            return False
        changed = False
        for other in siblings or []:
            if other is None or other.id == anchor.id or not other.diet:
                continue
            other.diet = []
            flag_modified(other, "diet")
            other.edited_at = datetime.utcnow()
            changed = True
        if changed:
            self.s.commit()
        return True

    def append_diet_foods(self, record: HealthRecord, names: list[str], *,
                          source_text: str = "") -> list[str] | None:
        """把新食物并进这一餐，不另开一条。返回合并后的菜名；没有新菜则 None。

        调用方须先确认这餐仍在窗口内。这里只改库，不决定是不是在加菜。
        """
        from datetime import datetime
        from sqlalchemy.orm.attributes import flag_modified
        from shared.utils.health_context import is_revoked_record
        from shared.utils.meal_correction import display_food_names

        if record is None or is_revoked_record(record) or not record.diet:
            return None
        rows = [d for d in record.diet if isinstance(d, dict)]
        if not rows:
            return None
        merged = display_food_names(rows)
        added = False
        for raw in names or []:
            name = str(raw or "").strip()
            if not name or name in merged:
                continue
            merged.append(name)
            added = True
        if not added:
            return None
        first = dict(rows[0])
        if not first.get("original_item"):
            originals = []
            for row in rows:
                prev = str(row.get("item") or "").strip()
                if prev and prev not in originals:
                    originals.append(prev)
            if originals:
                first["original_item"] = (
                    originals[0] if len(originals) == 1 else "、".join(originals))
        meal = first.get("meal")
        for row in rows:
            if row.get("meal"):
                meal = row.get("meal")
                break
        if meal:
            first["meal"] = meal
        first["foods"] = list(merged)
        first["item"] = "、".join(merged)
        source = (source_text or "").strip()
        if source:
            piece = f"客户补充：{source}"
            existing = (first.get("note") or "").strip()
            if source not in existing:
                first["note"] = f"{existing}；{piece}" if existing else piece
        record.diet = [first]
        flag_modified(record, "diet")
        raw_text = (record.raw_text or "").rstrip()
        if source and source not in raw_text:
            record.raw_text = (
                f"{raw_text}\n客户补充：{source}" if raw_text else f"客户补充：{source}")
        record.edited_at = datetime.utcnow()
        self.s.commit()
        return merged

    def append_diet_correction(self, record: HealthRecord, user_text: str) -> bool:
        return self.append_record_correction(record, user_text, kind="diet")

    def correct_metric(self, record: HealthRecord, metric: dict,
                       new_value: float) -> None:
        """S15 纠错（改）：首次编辑存原始快照，再替换目标指标数值，留痕可审计"""
        self.correct_metric_values(record, [(metric, new_value)])

    def correct_metric_values(self, record: HealthRecord,
                              updates: list[tuple[dict, float]]) -> None:
        """一次改一个或一对指标（血压收缩/舒张），只提交一次。"""
        import copy
        from sqlalchemy.orm.attributes import flag_modified
        from datetime import datetime
        if not updates or record is None:
            return
        if not (record.original_metrics or record.edited_at):
            record.original_metrics = copy.deepcopy(record.metrics or [])
        for metric, new_value in updates:
            hit = False
            for m in (record.metrics or []):
                if m is metric:
                    m["value"] = new_value
                    hit = True
                    break
            if hit:
                continue
            want = (metric or {}).get("type")
            for m in (record.metrics or []):
                if m.get("type") == want:
                    m["value"] = new_value
                    break
        record.edited_at = datetime.utcnow()
        flag_modified(record, "metrics")
        flag_modified(record, "original_metrics")
        self.s.commit()

    def attach_diet_annotation(self, record: HealthRecord, *,
                               amount_text: str | None = None,
                               meal: str | None = None,
                               note: str | None = None) -> bool:
        """把分量/餐次/备注写回已有饮食记录，不另开一条。"""
        from datetime import datetime
        from sqlalchemy.orm.attributes import flag_modified
        from shared.utils.health_context import is_revoked_record
        if record is None or is_revoked_record(record) or not record.diet:
            return False
        diet = [dict(d) for d in record.diet]
        first = diet[0]
        changed = False
        if amount_text:
            first["amount_text"] = amount_text.strip()
            changed = True
        if meal:
            first["meal"] = meal
            changed = True
        if note:
            piece = note if note.startswith("客户更正：") else f"客户更正：{note}"
            existing = (first.get("note") or "").strip()
            if note not in existing:
                first["note"] = f"{existing}；{piece}" if existing else piece
                changed = True
        if not changed:
            return False
        diet[0] = first
        record.diet = diet
        flag_modified(record, "diet")
        raw = (record.raw_text or "").rstrip()
        extra = amount_text or note or meal or ""
        if extra and extra not in raw:
            record.raw_text = f"{raw}\n{extra}" if raw else extra
        record.edited_at = datetime.utcnow()
        self.s.commit()
        return True

    def soft_delete_record(self, record: HealthRecord) -> None:
        """S15 纠错（删/撤销）：不清硬删。指标、饮食、运动都清掉，避免还出现在近餐里。"""
        import copy
        from sqlalchemy.orm.attributes import flag_modified
        from datetime import datetime
        record.original_metrics = copy.deepcopy(record.metrics or [])
        record.metrics = []
        record.diet = []
        record.exercise = []
        prefix = "[已撤销] "
        if not (record.raw_text or "").startswith(prefix):
            record.raw_text = prefix + (record.raw_text or "")
        record.edited_at = datetime.utcnow()
        flag_modified(record, "metrics")
        flag_modified(record, "original_metrics")
        flag_modified(record, "diet")
        flag_modified(record, "exercise")
        self.s.commit()

    def update_metric_value(self, record_id: int, metric_type: str,
                            new_value: float) -> None:
        """重复打卡「覆盖」：替换记录中指定指标的值（JSON 列需显式标脏）"""
        from sqlalchemy.orm.attributes import flag_modified
        rec = self.s.get(HealthRecord, record_id)
        if rec is None:
            return
        for m in (rec.metrics or []):
            if m.get("type") == metric_type:
                m["value"] = new_value
        flag_modified(rec, "metrics")
        self.s.commit()

    def adhered_today(self, client_id: int) -> bool:
        """当日是否有 adherence=yes 的记录（按方案「按时吃了」）"""
        start = _beijing_today_start()
        n = self.s.scalar(
            select(func.count()).select_from(HealthRecord).where(
                HealthRecord.client_id == client_id,
                HealthRecord.created_at >= start,
                HealthRecord.adherence == "yes"))
        return bool(n)

    def today_adherence(self, client_id: int) -> Optional[str]:
        """当日最新一条带依从标记的记录状态；无则 None"""
        return self.adherence_on_beijing_offset(client_id, 0)

    def adherence_on_beijing_offset(self, client_id: int, offset: int) -> Optional[str]:
        """北京日历日（今天 + offset）上最新一条依从；没有则 None。"""
        from datetime import timedelta
        start = _beijing_today_start() + timedelta(days=offset)
        end = start + timedelta(days=1)
        rec = self.s.scalar(
            select(HealthRecord)
            .where(HealthRecord.client_id == client_id,
                   HealthRecord.created_at >= start,
                   HealthRecord.created_at < end,
                   HealthRecord.adherence.isnot(None))
            .order_by(HealthRecord.created_at.desc())
            .limit(1))
        return rec.adherence if rec else None

    def recent_adherence_lines(self, client_id: int,
                               days: int = 7) -> list[str]:
        """近 N 天依从记录，供沟通策略事实包引用。"""
        from datetime import timedelta
        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)
        rows = list(self.s.scalars(
            select(HealthRecord)
            .where(HealthRecord.client_id == client_id,
                   HealthRecord.created_at >= cutoff,
                   HealthRecord.adherence.isnot(None))
            .order_by(HealthRecord.created_at.desc())
            .limit(20)))
        lines: list[str] = []
        for r in rows:
            day = ""
            if r.created_at is not None:
                day = r.created_at.strftime("%Y-%m-%d")
            label = {"yes": "已服", "no": "未服"}.get(
                str(r.adherence), str(r.adherence))
            snippet = (r.raw_text or "").strip().replace("\n", " ")[:40]
            if snippet:
                lines.append(f"{day}：{label}（「{snippet}」）")
            else:
                lines.append(f"{day}：{label}")
        return lines

    def save_input(self, client_id: int, raw_text: str, extracted,
                   normalized_metrics: Optional[list], confidence: float,
                   msgid: Optional[str] = None,
                   ai_comment: Optional[str] = None,
                   ai_comment_status: Optional[str] = None,
                   source: str = "auto",
                   created_at: Optional[datetime] = None) -> HealthRecord:
        """落库一条 input 打卡：结构化提取 + 代码侧归一化结果

        normalized_metrics 为 None 时（如 S17 体检报告确认落库，未经闸门归一化）
        回退用提取原值，保证记录可查询。
        source: auto=AI 自动提取 | manual=工作台手动补录（N4）。
        ai_comment 有内容时默认 status=pending（须顾问复核后才算正式落档）。
        """
        if normalized_metrics is not None:
            metrics = [vars(m) for m in normalized_metrics]
        else:
            metrics = [m.model_dump() for m in extracted.metrics]
        comment = (ai_comment or "").strip() or None
        status = ai_comment_status
        if comment and not status:
            status = "pending"
        if not comment:
            status = None
        adh = getattr(extracted, "adherence", None)
        if adh is not None and hasattr(adh, "value"):
            adh = adh.value
        stamp = created_at
        if stamp is not None and stamp.tzinfo is not None:
            stamp = stamp.astimezone(timezone.utc).replace(tzinfo=None)
        rec = HealthRecord(
            client_id=client_id,
            msgid=msgid or None,
            raw_text=raw_text,
            metrics=metrics,
            diet=[d.model_dump() for d in extracted.diet],
            exercise=[e.model_dump() for e in (getattr(extracted, "exercise", None) or [])],
            symptoms=list(extracted.symptoms),
            adherence=adh,
            confidence=confidence,
            ai_comment=comment,
            ai_comment_status=status,
            source=source,
        )
        if stamp is not None:
            rec.created_at = stamp
        self.s.add(rec)
        self.s.commit()
        return rec

    def list_pending_ai_comments(self, limit: int = 50) -> list[HealthRecord]:
        """待顾问复核的体检报告 AI 建议（有正文且未 confirmed/rejected）"""
        from sqlalchemy import or_
        rows = self.s.scalars(
            select(HealthRecord)
            .where(HealthRecord.ai_comment.isnot(None),
                   HealthRecord.ai_comment != "",
                   or_(HealthRecord.ai_comment_status.is_(None),
                       HealthRecord.ai_comment_status == "pending"))
            .order_by(HealthRecord.created_at.desc())
            .limit(limit)).all()
        return list(rows)

    def count_pending_ai_comments(self) -> int:
        return len(self.list_pending_ai_comments(limit=500))

    def confirm_ai_comment(self, record_id: int,
                           text: Optional[str] = None) -> Optional[HealthRecord]:
        """顾问确认：可改写正文后标 confirmed"""
        rec = self.s.get(HealthRecord, record_id)
        if rec is None:
            return None
        body = (text if text is not None else rec.ai_comment) or ""
        body = body.strip()
        if not body:
            return None
        rec.ai_comment = body
        rec.ai_comment_status = "confirmed"
        self.s.commit()
        return rec

    def reject_ai_comment(self, record_id: int) -> Optional[HealthRecord]:
        """顾问不采纳：保留原文痕迹，状态 rejected，不算正式解读"""
        rec = self.s.get(HealthRecord, record_id)
        if rec is None:
            return None
        rec.ai_comment_status = "rejected"
        self.s.commit()
        return rec

    def manual_record(self, client_id: int, raw_text: str, metrics: list,
                      confidence: float = 0.6,
                      msgid: Optional[str] = None) -> HealthRecord:
        """N4 手动补录：营养师在工作台选定一条客户消息后手工标提取结果

        等价落库一条打卡，但 source=manual 以区分 AI 自动提取，便于审计与追溯。
        metrics 为已构造好的归一化指标 dict 列表（结构同 NormalizedMetric.vars()）。
        """
        rec = HealthRecord(
            client_id=client_id,
            msgid=msgid or None,
            raw_text=raw_text,
            metrics=metrics,
            diet=[],
            exercise=[],
            symptoms=[],
            confidence=confidence,
            source="manual",
        )
        self.s.add(rec)
        self.s.commit()
        return rec


# 理解层 session_summary 的时间窗。节气桥的「同一会话」用同一个长度。
SESSION_SUMMARY_MINUTES = 240


class MessageLogRepository:
    def __init__(self, session: Session):
        self.s = session

    def log(self, open_kfid: str, external_userid: str, direction: str,
            content: str, msgtype: str = "text",
            gate_action: Optional[str] = None,
            confidence: Optional[float] = None,
            model: Optional[str] = None) -> None:
        self.s.add(MessageLog(
            open_kfid=open_kfid, external_userid=external_userid,
            direction=direction, msgtype=msgtype, content=content,
            gate_action=gate_action, confidence=confidence, model=model))
        self.s.commit()

    def recent_dialog(self, external_userid: str,
                      minutes: int = SESSION_SUMMARY_MINUTES,
                      limit: int = 16) -> list[MessageLog]:
        """近 4 小时、最多 16 条对话（升序），喂给理解层 session_summary。"""
        from datetime import datetime, timedelta
        since = datetime.utcnow() - timedelta(minutes=minutes)
        rows = self.s.scalars(
            select(MessageLog)
            .where(MessageLog.external_userid == external_userid,
                   MessageLog.created_at >= since)
            .order_by(MessageLog.created_at.desc())
            .limit(limit)).all()
        return list(reversed(rows))

    def recent_conversations(self, limit: int = 30) -> list[dict]:
        """N3 活跃会话列表：每个 external_userid 最近一条消息（按最后互动时间倒序）。

        返回 [{external_userid, open_kfid, last_at, last_in, last_preview}]
        last_in=最后一条是否客户来（用于判断等待客服/营养师回复）。
        """
        from sqlalchemy import func
        # 每个客户的最后消息时间
        sub = (
            select(MessageLog.external_userid,
                   func.max(MessageLog.created_at).label("last_at"))
            .group_by(MessageLog.external_userid)
            .subquery())
        rows = self.s.execute(
            select(MessageLog)
            .join(sub, (MessageLog.external_userid == sub.c.external_userid)
                  & (MessageLog.created_at == sub.c.last_at))
            .order_by(sub.c.last_at.desc())
            .limit(limit)).scalars().all()
        out = []
        for r in rows:
            preview = r.content
            if r.direction == "in":
                preview = "客户：" + preview
            else:
                preview = "助理：" + preview
            out.append({
                "external_userid": r.external_userid,
                "open_kfid": r.open_kfid,
                "last_at": r.created_at,
                "last_in": r.direction == "in",
                "last_preview": (preview[:60] + "…") if len(preview) > 60 else preview,
            })
        return out

    def list_for_client(self, external_userid: str, direction: Optional[str] = None,
                        limit: int = 50) -> list[MessageLog]:
        """N4 手动补录数据源：某客户的消息记录（倒序，最新在前）。
        direction='in' 仅取客户来消息（补录入口只针对客户侧原始消息）。"""
        q = (select(MessageLog)
             .where(MessageLog.external_userid == external_userid))
        if direction:
            q = q.where(MessageLog.direction == direction)
        q = q.order_by(MessageLog.created_at.desc()).limit(limit)
        return list(self.s.scalars(q))

    def last_inbound_at(self, external_userid: str) -> Optional[datetime]:
        """N8 主动随访：客户最后一条来消息时间（用于 48h 窗口判定）"""
        return self.s.scalar(
            select(func.max(MessageLog.created_at)).where(
                MessageLog.external_userid == external_userid,
                MessageLog.direction == "in"))

    def list_gate(self, external_userid: str, gate_action: str,
                  limit: int = 8) -> list[MessageLog]:
        """某客户指定 gate 的出站流水（催办菜单摘要等），新的在前。"""
        return list(self.s.scalars(
            select(MessageLog).where(
                MessageLog.external_userid == external_userid,
                MessageLog.gate_action == gate_action,
            ).order_by(MessageLog.created_at.desc(), MessageLog.id.desc())
            .limit(limit)))


class DraftRepository:
    """S17 体检报告预填草稿（每人至多一份；连发多张时由 pipeline 合并指标后写入）"""

    def __init__(self, session: Session):
        self.s = session

    def save_draft(self, external_userid: str, open_kfid: str,
                   payload: dict) -> ProfileDraft:
        draft = self.s.scalar(
            select(ProfileDraft).where(ProfileDraft.external_userid == external_userid))
        if draft is None:
            draft = ProfileDraft(external_userid=external_userid,
                                 open_kfid=open_kfid, payload=payload)
            self.s.add(draft)
        else:
            draft.open_kfid = open_kfid
            draft.payload = payload
            draft.created_at = datetime.now(timezone.utc).replace(tzinfo=None)
        self.s.commit()
        return draft

    def get_draft(self, external_userid: str) -> Optional[ProfileDraft]:
        return self.s.scalar(
            select(ProfileDraft).where(ProfileDraft.external_userid == external_userid))

    def clear_draft(self, external_userid: str) -> None:
        draft = self.get_draft(external_userid)
        if draft is not None:
            self.s.delete(draft)
            self.s.commit()


class MsgEffectRepository:
    """回复 / 告警是否已经对某个 msgid 做过。写入后立刻 commit，杀进程也还在。"""

    def __init__(self, session: Session):
        self.s = session

    @staticmethod
    def _field(kind: str) -> str:
        if kind == "reply":
            return "replied"
        if kind == "alert":
            return "alerted"
        raise ValueError(kind)

    def all_marked(self, msgids: list[str], kind: str) -> bool:
        ids = [m for m in msgids if m]
        if not ids:
            return False
        field = self._field(kind)
        rows = list(self.s.scalars(
            select(MsgEffect).where(MsgEffect.msgid.in_(ids))))
        found = {row.msgid: row for row in rows}
        return all(getattr(found.get(m), field, False) for m in ids)

    def mark(self, msgids: list[str], kind: str) -> None:
        field = self._field(kind)
        for msgid in msgids:
            if not msgid:
                continue
            row = self.s.get(MsgEffect, msgid)
            if row is None:
                row = MsgEffect(msgid=msgid, replied=False, alerted=False)
                self.s.add(row)
            setattr(row, field, True)
        self.s.commit()

    def release(self, msgids: list[str], kind: str) -> None:
        field = self._field(kind)
        for msgid in msgids:
            if not msgid:
                continue
            row = self.s.get(MsgEffect, msgid)
            if row is not None:
                setattr(row, field, False)
        self.s.commit()


class AlertRepository:
    def __init__(self, session: Session):
        self.s = session

    def raise_alerts(self, open_kfid: str, external_userid: str,
                     flags: list[str], reasons: list[str], raw_text: str,
                     reply_text: str | None = None) -> None:
        """同类 open 告警去重：刷新原条（次数+1、内容/时间更新），不刷屏工作台"""
        from datetime import datetime
        for flag in flags:
            existing = self.s.scalar(
                select(AlertLog).where(
                    AlertLog.external_userid == external_userid,
                    AlertLog.flag == flag,
                    AlertLog.status == "open"))
            if existing is not None:
                existing.times = (existing.times or 1) + 1
                existing.detail = "; ".join(reasons)
                existing.raw_text = raw_text[:500]
                existing.created_at = datetime.utcnow()  # 置顶提醒：最新触发
                if reply_text is not None:
                    existing.reply_text = reply_text
            else:
                self.s.add(AlertLog(
                    open_kfid=open_kfid, external_userid=external_userid,
                    flag=flag, detail="; ".join(reasons), raw_text=raw_text[:500],
                    reply_text=reply_text or ""))
        self.s.commit()

    def list_alerts(self, status: Optional[str] = None,
                    limit: Optional[int] = 100) -> list[AlertLog]:
        """告警队列（工作台数据源），按时间倒序。limit=None 表示不截断。"""
        q = select(AlertLog).order_by(AlertLog.id.desc())
        if limit is not None:
            q = q.limit(limit)
        if status:
            q = q.where(AlertLog.status == status)
        return list(self.s.scalars(q))

    def count_by_status(self) -> dict[str, int]:
        from sqlalchemy import func
        rows = self.s.execute(
            select(AlertLog.status, func.count()).group_by(AlertLog.status)).all()
        return {r[0]: r[1] for r in rows}

    def set_status(self, alert_id: int, status: str) -> bool:
        alert = self.s.get(AlertLog, alert_id)
        if alert is None:
            return False
        alert.status = status
        self.s.commit()
        return True

    def list_for_client(self, external_userid: str, limit: int = 50) -> list[AlertLog]:
        """N2 360 档案：某客户全部告警历史（时间倒序）"""
        return list(self.s.scalars(
            select(AlertLog)
            .where(AlertLog.external_userid == external_userid)
            .order_by(AlertLog.id.desc())
            .limit(limit)))

    def count_open_for_client(self, external_userid: str) -> int:
        """N2 客户列表：未处理告警数（红点提示）"""
        from sqlalchemy import func
        return self.s.scalar(
            select(func.count()).select_from(AlertLog).where(
                AlertLog.external_userid == external_userid,
                AlertLog.status == "open")) or 0


class HandoffRepository:
    """N3 会话接管态：本地标记某客户是否由营养师在工作台接管（AI 静默）"""

    def __init__(self, session: Session):
        self.s = session

    def get(self, external_userid: str) -> Optional["HandoffState"]:
        from .models import HandoffState
        return self.s.get(HandoffState, external_userid)

    def is_human(self, external_userid: str) -> bool:
        from .models import HandoffState
        row = self.s.get(HandoffState, external_userid)
        return row is not None and row.state == "human"

    def take(self, external_userid: str, open_kfid: str,
             by: str = "nutritionist") -> None:
        """接管：标记 human（不调企微 state=3，保持 state=1 以便 API 发消息）"""
        from datetime import datetime, timezone
        from .models import HandoffState
        row = self.s.get(HandoffState, external_userid)
        if row is None:
            row = HandoffState(external_userid=external_userid, open_kfid=open_kfid)
            self.s.add(row)
        row.open_kfid = open_kfid
        row.state = "human"
        row.taken_at = datetime.now(timezone.utc)
        row.released_at = None
        row.taken_by = by
        self.s.commit()

    def release(self, external_userid: str) -> None:
        """释放回 AI 接待"""
        from datetime import datetime, timezone
        from .models import HandoffState
        row = self.s.get(HandoffState, external_userid)
        if row is None:
            return
        row.state = "ai"
        row.released_at = datetime.now(timezone.utc)
        self.s.commit()

    def list_human(self) -> list["HandoffState"]:
        from .models import HandoffState
        return list(self.s.scalars(
            select(HandoffState).where(HandoffState.state == "human")
            .order_by(HandoffState.taken_at.desc())))


class MonthlyReportRepository:
    """N5 月报草稿（HITL 闸门）：生成 / 列表 / 确认 / 驳回"""

    def __init__(self, session: Session):
        self.s = session
        self.last_outcome = ""

    def generate(self, client_id: int, period: str,
                 reviewer: Optional[str] = None) -> MonthlyReportDraft:
        """聚合生成并落库一条月报草稿（status=draft）。

        同一客户同一周期已有有效待审时不新增，last_outcome=duplicate。
        """
        from .models import ClientProfile, MonthlyReportDraft
        from shared.utils.monthly_report import build_draft
        from shared.utils.workbench_foundation import find_active_report_draft
        client = self.s.get(ClientProfile, client_id)
        if client is None:
            raise ValueError("客户不存在")
        active = find_active_report_draft(
            self.s, MonthlyReportDraft, client_id, period)
        if active is not None:
            self.last_outcome = "duplicate"
            return active
        draft = build_draft(self.s, client, period, reviewer=reviewer)
        self.last_outcome = "created"
        return draft

    def list_all(self, status: Optional[str] = None) -> list[MonthlyReportDraft]:
        q = select(MonthlyReportDraft).order_by(
            MonthlyReportDraft.created_at.desc())
        if status:
            q = q.where(MonthlyReportDraft.status == status)
        return list(self.s.scalars(q))

    def get(self, draft_id: int) -> Optional[MonthlyReportDraft]:
        return self.s.get(MonthlyReportDraft, draft_id)

    def exists_for(self, client_id: int, period: str) -> bool:
        """S18 月报自动触发幂等判定：该客户该周期是否已有草稿"""
        from sqlalchemy import func
        return self.s.scalar(
            select(func.count()).select_from(MonthlyReportDraft).where(
                MonthlyReportDraft.client_id == client_id,
                MonthlyReportDraft.period == period)) > 0

    def count_pending(self) -> int:
        from sqlalchemy import func
        return self.s.scalar(
            select(func.count()).select_from(MonthlyReportDraft).where(
                MonthlyReportDraft.status == "draft")) or 0

    def approve(self, draft_id: int, reviewer: str,
                edited_content: Optional[dict] = None) -> bool:
        d = self.s.get(MonthlyReportDraft, draft_id)
        if d is None:
            return False
        d.status = "approved"
        d.reviewer = reviewer
        d.reviewed_at = _now()
        if edited_content is not None:
            d.content = edited_content
        self.s.commit()
        return True

    def reject(self, draft_id: int, reviewer: str, reason: str) -> bool:
        d = self.s.get(MonthlyReportDraft, draft_id)
        if d is None:
            return False
        d.status = "rejected"
        d.reviewer = reviewer
        d.reject_reason = reason
        d.reviewed_at = _now()
        self.s.commit()
        return True

    def mark_sent(self, draft_id: int) -> bool:
        d = self.s.get(MonthlyReportDraft, draft_id)
        if d is None or d.status != "approved":
            return False
        d.status = "sent"
        d.reviewed_at = d.reviewed_at or _now()
        self.s.commit()
        return True

    def list_approved(self) -> list[MonthlyReportDraft]:
        return list(self.s.scalars(
            select(MonthlyReportDraft).where(MonthlyReportDraft.status == "approved")
            .order_by(MonthlyReportDraft.id.desc())))


class WeeklyReportRepository:
    """周报短草稿：有打卡才生成；列表 / 确认 / 驳回"""

    def __init__(self, session: Session):
        self.s = session
        self.last_outcome = ""

    def generate(self, client_id: int, period: str,
                 reviewer: Optional[str] = None) -> Optional[WeeklyReportDraft]:
        from shared.utils.weekly_report import create_weekly_draft
        from shared.utils.workbench_foundation import find_active_report_draft
        client = self.s.get(ClientProfile, client_id)
        if client is None:
            raise ValueError("客户不存在")
        active = find_active_report_draft(
            self.s, WeeklyReportDraft, client_id, period)
        if active is not None:
            self.last_outcome = "duplicate"
            return active
        draft = create_weekly_draft(self.s, client, period, reviewer=reviewer)
        self.last_outcome = "no_checkin" if draft is None else "created"
        return draft

    def list_all(self, status: Optional[str] = None) -> list[WeeklyReportDraft]:
        q = select(WeeklyReportDraft).order_by(WeeklyReportDraft.created_at.desc())
        if status:
            q = q.where(WeeklyReportDraft.status == status)
        return list(self.s.scalars(q))

    def get(self, draft_id: int) -> Optional[WeeklyReportDraft]:
        return self.s.get(WeeklyReportDraft, draft_id)

    def exists_for(self, client_id: int, period: str) -> bool:
        return self.s.scalar(
            select(func.count()).select_from(WeeklyReportDraft).where(
                WeeklyReportDraft.client_id == client_id,
                WeeklyReportDraft.period == period)) > 0

    def count_pending(self) -> int:
        return self.s.scalar(
            select(func.count()).select_from(WeeklyReportDraft).where(
                WeeklyReportDraft.status == "draft")) or 0

    def approve(self, draft_id: int, reviewer: str,
                edited_summary: Optional[str] = None) -> bool:
        d = self.s.get(WeeklyReportDraft, draft_id)
        if d is None:
            return False
        d.status = "approved"
        d.reviewer = reviewer
        d.reviewed_at = _now()
        if edited_summary is not None:
            d.summary = edited_summary
        self.s.commit()
        return True

    def reject(self, draft_id: int, reviewer: str, reason: str) -> bool:
        d = self.s.get(WeeklyReportDraft, draft_id)
        if d is None:
            return False
        d.status = "rejected"
        d.reviewer = reviewer
        d.reject_reason = reason
        d.reviewed_at = _now()
        self.s.commit()
        return True

    def mark_sent(self, draft_id: int) -> bool:
        d = self.s.get(WeeklyReportDraft, draft_id)
        if d is None or d.status != "approved":
            return False
        d.status = "sent"
        d.reviewed_at = d.reviewed_at or _now()
        self.s.commit()
        return True

    def list_approved(self) -> list[WeeklyReportDraft]:
        return list(self.s.scalars(
            select(WeeklyReportDraft).where(WeeklyReportDraft.status == "approved")
            .order_by(WeeklyReportDraft.id.desc())))


class AdviceDraftRepository:
    """顾问话术草稿：健康问答 / 沟通策略备查，不进必须处理待办"""

    OPEN_STATUSES = ("pending", "later")

    def __init__(self, session: Session):
        self.s = session

    def save(self, *, client_id: int, external_userid: str, open_kfid: str,
             kind: str, user_text: str, draft_text: str,
             dedupe: bool = False) -> AdviceDraft:
        """dedupe=True：同一客户同一触发问题已有有效待审时，不新增，返回原行。

        默认 False。跟进备注、重新生成「我最近怎么样」仍走新增。
        """
        if dedupe:
            from shared.utils.workbench_foundation import (
                find_active_advice_duplicate,
            )
            existing = find_active_advice_duplicate(
                self.s, client_id, kind or "qa", user_text or "")
            if existing is not None:
                return existing
        row = AdviceDraft(
            client_id=client_id, external_userid=external_userid,
            open_kfid=open_kfid or "", kind=kind or "qa",
            user_text=user_text or "", draft_text=draft_text or "")
        self.s.add(row)
        self.s.commit()
        return row

    def list_pending(self, limit: Optional[int] = 100,
                     kind: Optional[str] = None,
                     include_later: bool = True) -> list[AdviceDraft]:
        statuses = list(self.OPEN_STATUSES) if include_later else ["pending"]
        q = (select(AdviceDraft)
             .where(AdviceDraft.status.in_(statuses))
             .order_by(AdviceDraft.id.desc()))
        if limit is not None:
            q = q.limit(limit)
        if kind:
            q = q.where(AdviceDraft.kind == kind)
        return list(self.s.scalars(q))

    def list_for_client(self, external_userid: str,
                        limit: int = 50) -> list[AdviceDraft]:
        return list(self.s.scalars(
            select(AdviceDraft).where(
                AdviceDraft.external_userid == external_userid)
            .order_by(AdviceDraft.id.desc()).limit(limit)))

    def latest_howami(self, external_userid: str) -> Optional[AdviceDraft]:
        return self.s.scalar(
            select(AdviceDraft)
            .where(AdviceDraft.external_userid == external_userid,
                   AdviceDraft.kind == "howami",
                   AdviceDraft.status == "pending")
            .order_by(AdviceDraft.id.desc())
            .limit(1))

    def latest_howami_self(self, external_userid: str) -> Optional[AdviceDraft]:
        """个人健康本「我最近怎么样」摘要（与顾问侧 howami 草稿隔离）。"""
        return self.s.scalar(
            select(AdviceDraft)
            .where(AdviceDraft.external_userid == external_userid,
                   AdviceDraft.kind == "howami_self")
            .order_by(AdviceDraft.id.desc())
            .limit(1))

    def latest_followup_open(self, external_userid: str) -> Optional[AdviceDraft]:
        """未处理完的沟通策略草稿（pending/later）。"""
        return self.s.scalar(
            select(AdviceDraft)
            .where(AdviceDraft.external_userid == external_userid,
                   AdviceDraft.kind == "followup",
                   AdviceDraft.status.in_(self.OPEN_STATUSES))
            .order_by(AdviceDraft.id.desc())
            .limit(1))

    def latest_followup_any(self, external_userid: str) -> Optional[AdviceDraft]:
        return self.s.scalar(
            select(AdviceDraft)
            .where(AdviceDraft.external_userid == external_userid,
                   AdviceDraft.kind == "followup")
            .order_by(AdviceDraft.id.desc())
            .limit(1))

    def days_since_last_followup(self, external_userid: str) -> Optional[int]:
        row = self.latest_followup_any(external_userid)
        if row is None or row.created_at is None:
            return None
        created = row.created_at
        if getattr(created, "tzinfo", None) is None:
            created = created.replace(tzinfo=timezone.utc)
        delta = datetime.now(timezone.utc) - created.astimezone(timezone.utc)
        return max(0, delta.days)

    def get(self, draft_id: int) -> Optional[AdviceDraft]:
        return self.s.get(AdviceDraft, draft_id)

    def mark_used(self, draft_id: int) -> bool:
        d = self.s.get(AdviceDraft, draft_id)
        if d is None:
            return False
        d.status = "used"
        d.used_at = _now()
        self.s.commit()
        return True

    def discard(self, draft_id: int) -> bool:
        d = self.s.get(AdviceDraft, draft_id)
        if d is None:
            return False
        d.status = "discarded"
        self.s.commit()
        return True

    def mark_later(self, draft_id: int) -> bool:
        """稍后处理：仍可见，定时任务不再重复生成。"""
        d = self.s.get(AdviceDraft, draft_id)
        if d is None:
            return False
        d.status = "later"
        self.s.commit()
        return True


class AdvisorTaskRepository:
    """营养师今日任务：pending/later 给人决定；done/skipped 结束。"""

    OPEN = ("pending", "later")

    def __init__(self, session: Session):
        self.s = session

    def list_open(self, task_date: str, limit: int = 200) -> list[AdvisorTask]:
        return list(self.s.scalars(
            select(AdvisorTask)
            .where(AdvisorTask.task_date == task_date,
                   AdvisorTask.status.in_(self.OPEN))
            .order_by(AdvisorTask.priority.asc(), AdvisorTask.id.asc())
            .limit(limit)))

    def get(self, task_id: int) -> Optional[AdvisorTask]:
        return self.s.get(AdvisorTask, task_id)

    def find_open(self, task_date: str, client_id: int,
                  kind: str) -> Optional[AdvisorTask]:
        return self.s.scalar(
            select(AdvisorTask)
            .where(AdvisorTask.task_date == task_date,
                   AdvisorTask.client_id == client_id,
                   AdvisorTask.kind == kind,
                   AdvisorTask.status.in_(self.OPEN))
            .order_by(AdvisorTask.id.desc())
            .limit(1))

    def was_resolved_today(self, task_date: str, client_id: int,
                           kind: str) -> bool:
        """今日已完成/略过的同类任务不再刷出来（避免点完又冒出来）。"""
        n = self.s.scalar(
            select(func.count()).select_from(AdvisorTask).where(
                AdvisorTask.task_date == task_date,
                AdvisorTask.client_id == client_id,
                AdvisorTask.kind == kind,
                AdvisorTask.status.in_(("done", "skipped")))) or 0
        return n > 0

    def upsert(self, *, task_date: str, client_id: int, external_userid: str,
               open_kfid: str, kind: str, priority: int, title: str,
               detail: str = "", draft_text: str = "", can_nudge: bool = False,
               ref_type: str = "", ref_id: int | None = None,
               recreate_if_resolved: bool = False) -> Optional[AdvisorTask]:
        existing = self.find_open(task_date, client_id, kind)
        if existing is not None:
            existing.priority = priority
            existing.title = title
            existing.detail = detail or ""
            existing.draft_text = draft_text or ""
            existing.can_nudge = bool(can_nudge)
            existing.ref_type = ref_type or ""
            existing.ref_id = ref_id
            existing.open_kfid = open_kfid or existing.open_kfid
            self.s.commit()
            return existing
        if not recreate_if_resolved and self.was_resolved_today(
                task_date, client_id, kind):
            return None
        row = AdvisorTask(
            task_date=task_date, client_id=client_id,
            external_userid=external_userid, open_kfid=open_kfid or "",
            kind=kind, priority=priority, title=title,
            detail=detail or "", draft_text=draft_text or "",
            can_nudge=bool(can_nudge), ref_type=ref_type or "",
            ref_id=ref_id, status="pending")
        self.s.add(row)
        self.s.commit()
        return row

    def set_status(self, task_id: int, status: str) -> bool:
        row = self.s.get(AdvisorTask, task_id)
        if row is None:
            return False
        row.status = status
        if status in ("done", "skipped"):
            row.resolved_at = _now()
        self.s.commit()
        return True

    def count_open(self, task_date: str) -> int:
        return self.s.scalar(
            select(func.count()).select_from(AdvisorTask).where(
                AdvisorTask.task_date == task_date,
                AdvisorTask.status.in_(self.OPEN))) or 0


def _now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


class KnowledgeRepository:
    """N6 知识库：条目 CRUD + 自动 embedding 入库 + 本地语义检索

    分类体系（受控内容优先）：brand_compliance / faq / high_risk_stance 为受控核心，
    general 仅兼容。embedding 用本地确定性向量（shared/utils/embed.py），入库即算，
    不依赖外部服务；语义检索（M1 RAG）复用 search()，受控类别自动加权优先。
    """

    def __init__(self, session: Session):
        self.s = session

    def add(self, title: str, content: str,
            category: str = "general", tags: str = "") -> KnowledgeItem:
        item = KnowledgeItem(
            title=title, content=content, category=category, tags=tags or "",
            embedding=self._embed(title, content))
        self.s.add(item)
        self.s.commit()
        return item

    def edit(self, item_id: int, title: str, content: str,
             category: str = "general", tags: str = "") -> bool:
        item = self.s.get(KnowledgeItem, item_id)
        if item is None:
            return False
        item.title = title
        item.content = content
        item.category = category
        item.tags = tags or ""
        item.embedding = self._embed(title, content)
        self.s.commit()
        return True

    def delete(self, item_id: int) -> bool:
        item = self.s.get(KnowledgeItem, item_id)
        if item is None:
            return False
        self.s.delete(item)
        self.s.commit()
        return True

    def get(self, item_id: int) -> Optional[KnowledgeItem]:
        return self.s.get(KnowledgeItem, item_id)

    def list_all(self) -> list[KnowledgeItem]:
        return list(self.s.scalars(
            select(KnowledgeItem).order_by(KnowledgeItem.created_at.desc())))

    def search(self, query: str, top_k: int = 5,
                boost_controlled: bool = True) -> list[tuple[KnowledgeItem, float]]:
        """本地余弦相似度检索（M1 RAG 复用口径）；库外无近邻由调用方判阈值。

        boost_controlled=True 时对受控类别（品牌合规/FAQ/高风险立场）做小幅加分，
        使受控内容优先于通识命中（受控内容优先设计）。
        """
        from shared.config.settings import KB_CONTROLLED_CATEGORIES
        from shared.utils.embed import cosine, embed
        qv = embed(query)
        scored = []
        for it in self.list_all():
            if not it.embedding:
                continue
            s = cosine(qv, it.embedding)
            if boost_controlled and getattr(it, "category", "general") in KB_CONTROLLED_CATEGORIES:
                s = min(1.0, s + 0.15)
            scored.append((it, s))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:top_k]

    @staticmethod
    def _embed(title: str, content: str):
        from shared.utils.embed import embed
        return embed(f"{title}\n{content}")

    def match_for_product(self, product_name: str,
                          exclude_ids: Optional[set] = None
                          ) -> Optional[KnowledgeItem]:
        """方案知识推送：优先 tags 含产品名，否则语义检索。"""
        name = (product_name or "").strip()
        if not name:
            return None
        exclude_ids = exclude_ids or set()
        name_l = name.lower()
        tag_hits = []
        for it in self.list_all():
            if it.id in exclude_ids:
                continue
            tags = (it.tags or "").lower()
            parts = [p.strip() for p in tags.replace("，", ",").split(",") if p.strip()]
            if name_l in parts or name_l in tags:
                tag_hits.append(it)
        if tag_hits:
            return tag_hits[0]
        for it, score in self.search(name, top_k=5, boost_controlled=True):
            if it.id in exclude_ids:
                continue
            if score < 0.15:
                continue
            return it
        return None


class KnowledgePushRepository:
    """方案知识推送去重日志"""

    def __init__(self, session: Session):
        self.s = session

    def already_sent(self, client_id: int, knowledge_id: int) -> bool:
        return self.s.scalar(
            select(KnowledgePushLog).where(
                KnowledgePushLog.client_id == client_id,
                KnowledgePushLog.knowledge_id == knowledge_id
            ).limit(1)) is not None

    def sent_knowledge_ids(self, client_id: int) -> set[int]:
        rows = self.s.scalars(
            select(KnowledgePushLog.knowledge_id).where(
                KnowledgePushLog.client_id == client_id))
        return set(rows)

    def log_sent(self, client_id: int, knowledge_id: int,
                 product_name: str = "") -> KnowledgePushLog:
        row = KnowledgePushLog(
            client_id=client_id, knowledge_id=knowledge_id,
            product_name=(product_name or "")[:64])
        self.s.add(row)
        self.s.commit()
        return row


class QualityReviewRepository:
    """N9 回复质量标记：标记 AI 回复 → 进人审队列 → 回流黄金集

    flag() 落 quality_review(status=draft) 并立即回流黄金集 JSONL；
    resolve() 标记已处理。
    """

    def __init__(self, session: Session):
        self.s = session

    def flag(self, message_log_id: int, reason: str,
             reviewer: str = "wb") -> Optional[QualityReview]:
        from .models import MessageLog
        msg = self.s.get(MessageLog, message_log_id)
        if msg is None or msg.direction != "out":
            return None
        # 同一条回复重复标记不重复回流
        existing = self.s.scalar(
            select(QualityReview).where(
                QualityReview.message_log_id == message_log_id))
        if existing is not None:
            return existing
        qr = QualityReview(
            message_log_id=message_log_id,
            external_userid=msg.external_userid,
            reason=reason, status="draft", reviewer=reviewer,
            golden_exported=False)
        self.s.add(qr)
        self.s.commit()
        self._export_golden(qr, msg)
        qr.golden_exported = True
        self.s.commit()
        return qr

    def list_all(self, status: Optional[str] = None) -> list[QualityReview]:
        q = select(QualityReview).order_by(QualityReview.created_at.desc())
        if status:
            q = q.where(QualityReview.status == status)
        return list(self.s.scalars(q))

    def get(self, review_id: int) -> Optional[QualityReview]:
        return self.s.get(QualityReview, review_id)

    def count_pending(self) -> int:
        from sqlalchemy import func
        return self.s.scalar(
            select(func.count()).select_from(QualityReview).where(
                QualityReview.status == "draft")) or 0

    def resolve(self, review_id: int, reviewer: str = "wb") -> bool:
        qr = self.s.get(QualityReview, review_id)
        if qr is None:
            return False
        qr.status = "resolved"
        qr.reviewer = reviewer
        qr.resolved_at = _now()
        self.s.commit()
        return True

    def _export_golden(self, qr: QualityReview, msg: MessageLog) -> None:
        """回流黄金集：写 harness/golden_set/quality_feedback.jsonl（学习闭环入口）"""
        import json
        import os
        # persistence/repositories.py → 仓库根。再往上一层会写到仓库外面。
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        out_dir = os.path.join(root, "harness", "golden_set")
        os.makedirs(out_dir, exist_ok=True)
        out_path = os.path.join(out_dir, "quality_feedback.jsonl")
        entry = {
            "type": "reply_quality",
            "external_userid": qr.external_userid,
            "ai_reply": msg.content,
            "reason": qr.reason,
            "flagged_at": qr.created_at.isoformat() if qr.created_at else None,
        }
        with open(out_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")


class PlanRepository:
    """营养素补充方案：顾问 CRUD，每人至多一份 active"""

    def __init__(self, session: Session):
        self.s = session

    def get_active(self, client_id: int) -> Optional[TreatmentPlan]:
        return self.s.scalar(
            select(TreatmentPlan)
            .where(TreatmentPlan.client_id == client_id,
                   TreatmentPlan.status == "active")
            .order_by(TreatmentPlan.updated_at.desc())
            .limit(1))

    def get_current(self, client_id: int) -> Optional[TreatmentPlan]:
        """展示用：优先 active，否则最近一份（含已暂停）。"""
        active = self.get_active(client_id)
        if active is not None:
            return active
        return self.s.scalar(
            select(TreatmentPlan)
            .where(TreatmentPlan.client_id == client_id)
            .order_by(TreatmentPlan.updated_at.desc())
            .limit(1))

    def list_active_clients(self) -> list[TreatmentPlan]:
        return list(self.s.scalars(
            select(TreatmentPlan).where(TreatmentPlan.status == "active")))

    _UNSET = object()

    def upsert_active(self, client_id: int, *, title: str, items: list,
                      reminder_script: str, notes: str = "",
                      starts_on=_UNSET, ends_on=_UNSET) -> TreatmentPlan:
        """保存/更新方案并置为 active。

        若仅有已暂停方案，在其上恢复并更新，避免「看不见又新建一份」。
        starts_on / ends_on：未传时新建默认次日开始；更新保留原值；显传 None=不限期。
        """
        from datetime import timedelta, timezone as tz
        plan = self.get_current(client_id)
        title = (title or "营养素补充方案").strip()[:64]
        script = (reminder_script or "").strip() or (
            "今天补充剂按时吃了吗？吃完回我一声就好～")
        bj_today = datetime.now(tz(timedelta(hours=8))).date()
        if plan is None:
            so = (bj_today + timedelta(days=1)
                  if starts_on is self._UNSET else starts_on)
            eo = None if ends_on is self._UNSET else ends_on
            plan = TreatmentPlan(
                client_id=client_id, title=title, items=items or [],
                reminder_script=script, notes=notes or "",
                starts_on=so, ends_on=eo, status="active")
            self.s.add(plan)
        else:
            plan.title = title
            plan.items = items or []
            plan.reminder_script = script
            plan.notes = notes or ""
            plan.status = "active"
            if starts_on is not self._UNSET:
                plan.starts_on = starts_on
            if ends_on is not self._UNSET:
                plan.ends_on = ends_on
            # 从暂停恢复且仍无开始日 → 默认次日
            if plan.starts_on is None and starts_on is self._UNSET:
                plan.starts_on = bj_today + timedelta(days=1)
            plan.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        self.s.commit()
        return plan

    @staticmethod
    def supervising_on(plan: TreatmentPlan, day=None) -> bool:
        """当日是否在方案监督窗口内（北京日历日）。starts/ends 空则不限制该侧。
        非 active 不算监督中。"""
        from datetime import timedelta, timezone as tz
        if getattr(plan, "status", "active") != "active":
            return False
        if day is None:
            day = datetime.now(tz(timedelta(hours=8))).date()
        if plan.starts_on is not None and day < plan.starts_on:
            return False
        if plan.ends_on is not None and day > plan.ends_on:
            return False
        return True

    def pause(self, client_id: int) -> bool:
        plan = self.get_active(client_id)
        if plan is None:
            return False
        plan.status = "paused"
        plan.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        self.s.commit()
        return True

    def resume(self, client_id: int) -> bool:
        plan = self.get_current(client_id)
        if plan is None or plan.status == "active":
            return False
        plan.status = "active"
        if plan.starts_on is None:
            from datetime import timedelta, timezone as tz
            bj = datetime.now(tz(timedelta(hours=8))).date()
            plan.starts_on = bj + timedelta(days=1)
        plan.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        self.s.commit()
        return True

    def delete(self, client_id: int) -> bool:
        """删除当前方案（active 或 paused），硬删除。"""
        plan = self.get_current(client_id)
        if plan is None:
            return False
        self.s.delete(plan)
        self.s.commit()
        return True


class PlanReminderRepository:
    """客户每日打卡提醒。active 每人一条，改时间就更新这一条。"""

    def __init__(self, session: Session):
        self.s = session

    def get_active(self, client_id: int) -> Optional[PlanReminder]:
        return self.s.scalar(
            select(PlanReminder)
            .where(PlanReminder.client_id == client_id,
                   PlanReminder.status == "active")
            .order_by(PlanReminder.id.desc())
            .limit(1))

    def list_active(self) -> list[PlanReminder]:
        return list(self.s.scalars(
            select(PlanReminder).where(PlanReminder.status == "active")))

    def upsert_active(self, *, client_id: int, external_userid: str,
                      open_kfid: str, hour: int, minute: int,
                      next_fire_at: datetime, plan_id: int | None = None,
                      ) -> tuple[PlanReminder, bool]:
        """返回 (行, 是否相对原钟点有改动)。"""
        row = self.get_active(client_id)
        changed = False
        if row is None:
            row = PlanReminder(
                client_id=client_id, external_userid=external_userid,
                open_kfid=open_kfid or "", plan_id=plan_id,
                hour=hour, minute=minute, status="active",
                next_fire_at=next_fire_at)
            self.s.add(row)
        else:
            changed = row.hour != hour or row.minute != minute
            row.external_userid = external_userid
            row.open_kfid = open_kfid or row.open_kfid
            row.plan_id = plan_id
            row.hour = hour
            row.minute = minute
            row.next_fire_at = next_fire_at
            row.last_skip_on = None
            row.last_skip_reason = ""
            row.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        self.s.commit()
        return row, changed

    def cancel(self, client_id: int) -> Optional[PlanReminder]:
        row = self.get_active(client_id)
        if row is None:
            return None
        row.status = "cancelled"
        row.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        self.s.commit()
        return row

    def mark_sent(self, row: PlanReminder, *, sent_on: str,
                  next_fire_at: datetime) -> None:
        row.last_sent_on = sent_on
        row.last_skip_on = None
        row.last_skip_reason = ""
        row.next_fire_at = next_fire_at
        row.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        self.s.commit()

    def mark_skipped(self, row: PlanReminder, *, skip_on: str, reason: str,
                     next_fire_at: datetime) -> None:
        row.last_skip_on = skip_on
        row.last_skip_reason = (reason or "")[:40]
        row.next_fire_at = next_fire_at
        row.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        self.s.commit()


class ProductRepository:
    """产品库：补充剂预设，配方案时勾选"""

    def __init__(self, session: Session):
        self.s = session

    def list_all(self, include_off: bool = False) -> list[ProductCatalog]:
        q = select(ProductCatalog).order_by(ProductCatalog.name.asc())
        if not include_off:
            q = q.where(ProductCatalog.status == "on")
        return list(self.s.scalars(q))

    def get(self, product_id: int) -> Optional[ProductCatalog]:
        return self.s.get(ProductCatalog, product_id)

    def add(self, name: str, default_dose: str = "",
            default_timing: str = "", note: str = "",
            brand: str = "", sku_code: str = "", spec: str = "",
            price: str = "", category: str = "",
            health_function: str = "") -> ProductCatalog:
        p = ProductCatalog(
            name=name.strip()[:128],
            brand=(brand or "").strip()[:64],
            sku_code=(sku_code or "").strip()[:32],
            spec=(spec or "").strip()[:64],
            price=(price or "").strip()[:24],
            category=(category or "").strip()[:32],
            health_function=(health_function or "").strip()[:120],
            default_dose=(default_dose or "").strip()[:40],
            default_timing=(default_timing or "").strip()[:40],
            note=(note or "").strip()[:200],
            status="on")
        self.s.add(p)
        self.s.commit()
        return p

    def update(self, product_id: int, *, name: str, default_dose: str = "",
               default_timing: str = "", note: str = "",
               brand: str = "", sku_code: str = "", spec: str = "",
               price: str = "", category: str = "",
               health_function: str = "") -> Optional[ProductCatalog]:
        p = self.s.get(ProductCatalog, product_id)
        if p is None:
            return None
        p.name = name.strip()[:128]
        p.brand = (brand or "").strip()[:64]
        p.sku_code = (sku_code or "").strip()[:32]
        p.spec = (spec or "").strip()[:64]
        p.price = (price or "").strip()[:24]
        p.category = (category or "").strip()[:32]
        p.health_function = (health_function or "").strip()[:120]
        p.default_dose = (default_dose or "").strip()[:40]
        p.default_timing = (default_timing or "").strip()[:40]
        p.note = (note or "").strip()[:200]
        p.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        self.s.commit()
        return p

    def set_status(self, product_id: int, status: str) -> bool:
        if status not in ("on", "off"):
            return False
        p = self.s.get(ProductCatalog, product_id)
        if p is None:
            return False
        p.status = status
        p.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        self.s.commit()
        return True

    def delete(self, product_id: int) -> bool:
        p = self.s.get(ProductCatalog, product_id)
        if p is None:
            return False
        self.s.delete(p)
        self.s.commit()
        return True


class ProductDraftRepository:
    """产品入库待确认草稿"""

    def __init__(self, session: Session):
        self.s = session

    def add(self, *, name: str, default_dose: str = "",
            default_timing: str = "", note: str = "", summary: str = "",
            source_text: str = "", external_userid: str = "",
            open_kfid: str = "", brand: str = "", sku_code: str = "",
            spec: str = "", price: str = "", category: str = "",
            health_function: str = "") -> ProductDraft:
        d = ProductDraft(
            name=(name or "").strip()[:128],
            brand=(brand or "").strip()[:64],
            sku_code=(sku_code or "").strip()[:32],
            spec=(spec or "").strip()[:64],
            price=(price or "").strip()[:24],
            category=(category or "").strip()[:32],
            health_function=(health_function or "").strip()[:120],
            default_dose=(default_dose or "").strip()[:40],
            default_timing=(default_timing or "").strip()[:40],
            note=(note or "").strip()[:200],
            summary=(summary or "").strip()[:200],
            source_text=(source_text or "")[:2000],
            external_userid=external_userid or "",
            open_kfid=open_kfid or "",
            status="pending")
        self.s.add(d)
        self.s.commit()
        return d

    def list_pending(self, limit: int = 50) -> list[ProductDraft]:
        return list(self.s.scalars(
            select(ProductDraft)
            .where(ProductDraft.status == "pending")
            .order_by(ProductDraft.created_at.desc())
            .limit(limit)))

    def get(self, draft_id: int) -> Optional[ProductDraft]:
        return self.s.get(ProductDraft, draft_id)

    def update_fields(self, draft_id: int, *, name: str, default_dose: str = "",
                      default_timing: str = "", note: str = "",
                      brand: str = "", sku_code: str = "", spec: str = "",
                      price: str = "", category: str = "",
                      health_function: str = "") -> Optional[ProductDraft]:
        d = self.s.get(ProductDraft, draft_id)
        if d is None or d.status != "pending":
            return None
        d.name = name.strip()[:128]
        d.brand = (brand or "").strip()[:64]
        d.sku_code = (sku_code or "").strip()[:32]
        d.spec = (spec or "").strip()[:64]
        d.price = (price or "").strip()[:24]
        d.category = (category or "").strip()[:32]
        d.health_function = (health_function or "").strip()[:120]
        d.default_dose = (default_dose or "").strip()[:40]
        d.default_timing = (default_timing or "").strip()[:40]
        d.note = (note or "").strip()[:200]
        d.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        self.s.commit()
        return d

    def confirm(self, draft_id: int) -> Optional[ProductCatalog]:
        """确认入库：写入 product_catalog，草稿标 confirmed。"""
        d = self.s.get(ProductDraft, draft_id)
        if d is None or d.status != "pending":
            return None
        if not (d.name or "").strip():
            return None
        p = ProductRepository(self.s).add(
            d.name, d.default_dose, d.default_timing, d.note,
            brand=d.brand, sku_code=d.sku_code, spec=d.spec,
            price=d.price, category=d.category,
            health_function=d.health_function)
        d.status = "confirmed"
        d.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        self.s.commit()
        return p

    def discard(self, draft_id: int) -> bool:
        d = self.s.get(ProductDraft, draft_id)
        if d is None or d.status != "pending":
            return False
        d.status = "discarded"
        d.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        self.s.commit()
        return True


class ShadowRepository:
    """主路径影子档案 + 待确认 + 存档消息"""

    def __init__(self, session: Session):
        self.s = session

    def get_or_create_client(self, external_userid: str) -> ClientProfile:
        return ClientRepository(self.s).get_or_create(external_userid, open_kfid="")

    def get_shadow(self, external_userid: str) -> dict:
        c = self.s.scalar(
            select(ClientProfile).where(ClientProfile.external_userid == external_userid))
        if c is None:
            return {"vitals": [], "meals": [], "exercise": [], "safety": []}
        data = dict(c.shadow_data or {})
        data.setdefault("vitals", [])
        data.setdefault("meals", [])
        data.setdefault("exercise", [])
        data.setdefault("safety", [])
        data.setdefault("emotion", [])
        data.setdefault("lifestyle", [])
        return data

    def list_pending(self, external_userid: str, status: str = "pending") -> list[ProfilePending]:
        return list(self.s.scalars(
            select(ProfilePending)
            .where(ProfilePending.external_userid == external_userid,
                   ProfilePending.status == status)
            .order_by(ProfilePending.id.desc())
            .limit(50)))

    def list_all_pending(self, limit: int = 200) -> list[ProfilePending]:
        return list(self.s.scalars(
            select(ProfilePending)
            .where(ProfilePending.status == "pending")
            .order_by(ProfilePending.id.desc())
            .limit(limit)))

    def apply_extraction(
        self,
        external_userid: str,
        staff_userid: str,
        source_msg_id: str,
        extraction: dict,
        *,
        auto_write_min: float = 0.75,
    ) -> dict:
        """写入可自动入档的 vitals/meals/exercise；safety_candidates → pending。"""
        from ai_platform.shadow.extractor import filter_for_auto_write, parse_shadow_json

        client = self.get_or_create_client(external_userid)
        ext = parse_shadow_json(extraction)
        auto = filter_for_auto_write(ext)
        data = dict(client.shadow_data or {})
        data.setdefault("vitals", [])
        data.setdefault("meals", [])
        data.setdefault("exercise", [])
        data.setdefault("safety", [])
        data.setdefault("emotion", [])
        data.setdefault("lifestyle", [])
        now_iso = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(
            timespec="seconds")
        for v in auto.vitals:
            row = v.model_dump()
            row.setdefault("recorded_at", now_iso)
            data["vitals"].append(row)
        for m in auto.meals:
            row = m.model_dump()
            row.setdefault("recorded_at", now_iso)
            data["meals"].append(row)
        for e in auto.exercise:
            row = e.model_dump()
            row.setdefault("recorded_at", now_iso)
            data["exercise"].append(row)

        def _append_tags(bucket: str, items: list) -> int:
            recent = {
                str(x.get("label") or "")
                for x in (data.get(bucket) or [])[-15:]
                if isinstance(x, dict)
            }
            added = 0
            for it in items:
                row = it.model_dump()
                label = str(row.get("label") or "").strip()
                if not label or label in recent:
                    continue
                row.setdefault("recorded_at", now_iso)
                data.setdefault(bucket, []).append(row)
                recent.add(label)
                added += 1
            return added

        emotion_added = _append_tags("emotion", list(auto.emotion or []))
        lifestyle_added = _append_tags("lifestyle", list(auto.lifestyle or []))

        # 保留最近 50 条
        data["vitals"] = data["vitals"][-50:]
        data["meals"] = data["meals"][-50:]
        data["exercise"] = data["exercise"][-50:]
        data["emotion"] = (data.get("emotion") or [])[-30:]
        data["lifestyle"] = (data.get("lifestyle") or [])[-30:]
        client.shadow_data = data
        from sqlalchemy.orm.attributes import flag_modified
        flag_modified(client, "shadow_data")
        try:
            from ai_platform.shadow.summary import build_profile_summary
            client.profile_summary = build_profile_summary(
                data, meds=list(client.meds or []))
            flag_modified(client, "profile_summary")
        except Exception:
            pass

        pending_ids = []
        open_rows = self.list_pending(external_userid)

        def _norm_key(kind: str, text: str) -> tuple[str, str]:
            cleaned = re.sub(r"\s+", "", (text or "").strip().lower())[:48]
            return ((kind or "").strip().lower(), cleaned)

        existing_keys = {
            _norm_key(
                str((p.extracted_data or {}).get("kind") or ""),
                str((p.extracted_data or {}).get("text") or ""),
            )
            for p in open_rows
        }
        existing_msg_kinds = {
            (p.source_msg_id or "", str((p.extracted_data or {}).get("kind") or ""))
            for p in open_rows
            if p.source_msg_id
        }
        # 已确认进档的同类安全项也去重，避免反复弹待确认
        shadow_safety = data.get("safety") or []
        approved_keys = {
            _norm_key(str(s.get("kind") or ""), str(s.get("text") or ""))
            for s in shadow_safety
            if isinstance(s, dict)
        }

        for s in ext.safety_candidates:
            if s.confidence < 0.4:
                continue
            key = _norm_key(s.kind, s.text)
            if key in existing_keys or key in approved_keys:
                continue
            if source_msg_id and (source_msg_id, s.kind) in existing_msg_kinds:
                continue
            row = ProfilePending(
                external_userid=external_userid,
                staff_userid=staff_userid or "",
                field_category="safety",
                extracted_data=s.model_dump(),
                source_msg_id=source_msg_id or "",
                confidence=s.confidence,
                status="pending",
            )
            self.s.add(row)
            self.s.flush()
            pending_ids.append(row.id)
            existing_keys.add(key)
            if source_msg_id:
                existing_msg_kinds.add((source_msg_id, s.kind))

        self.s.commit()
        return {
            "vitals_added": len(auto.vitals),
            "meals_added": len(auto.meals),
            "exercise_added": len(auto.exercise),
            "emotion_added": emotion_added,
            "lifestyle_added": lifestyle_added,
            "pending_ids": pending_ids,
            "shadow": data,
        }

    def append_vitals(
        self,
        external_userid: str,
        vitals: list,
        *,
        source: str = "lab_report",
    ) -> int:
        """追加已确认体征到 shadow_data（不进 pending）。返回写入条数。"""
        from sqlalchemy.orm.attributes import flag_modified

        if not vitals:
            return 0
        client = self.get_or_create_client(external_userid)
        data = dict(client.shadow_data or {})
        data.setdefault("vitals", [])
        data.setdefault("meals", [])
        data.setdefault("exercise", [])
        data.setdefault("safety", [])
        now_iso = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(
            timespec="seconds")
        n = 0
        for v in vitals:
            if hasattr(v, "model_dump"):
                row = v.model_dump()
            elif isinstance(v, dict):
                row = dict(v)
            else:
                continue
            row.setdefault("recorded_at", now_iso)
            row.setdefault("source", source)
            data["vitals"].append(row)
            n += 1
        data["vitals"] = data["vitals"][-50:]
        client.shadow_data = data
        flag_modified(client, "shadow_data")
        try:
            from ai_platform.shadow.summary import build_profile_summary
            client.profile_summary = build_profile_summary(
                data, meds=list(client.meds or []))
            flag_modified(client, "profile_summary")
        except Exception:
            pass
        self.s.commit()
        return n

    def resolve_pending(self, pending_id: int, action: str) -> bool:
        row = self.s.get(ProfilePending, pending_id)
        if row is None or row.status != "pending":
            return False
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        if action == "approve":
            client = self.get_or_create_client(row.external_userid)
            data = dict(client.shadow_data or {})
            data.setdefault("safety", [])
            item = dict(row.extracted_data or {})
            item.setdefault(
                "recorded_at",
                datetime.now(timezone.utc).replace(tzinfo=None).isoformat(
                    timespec="seconds"))
            data["safety"].append(item)
            data["safety"] = data["safety"][-50:]
            client.shadow_data = data
            from sqlalchemy.orm.attributes import flag_modified
            flag_modified(client, "shadow_data")
            try:
                from ai_platform.shadow.summary import build_profile_summary
                client.profile_summary = build_profile_summary(
                    data, meds=list(client.meds or []))
                flag_modified(client, "profile_summary")
            except Exception:
                pass
            row.status = "approved"
        elif action == "reject":
            row.status = "rejected"
        else:
            return False
        row.resolved_at = now
        self.s.commit()
        return True

    def log_archive_event(self, plain_xml: str, note: str = "") -> int:
        row = ArchiveEventLog(plain_xml=plain_xml[:8000], note=note[:120])
        self.s.add(row)
        self.s.commit()
        return row.id

    def ingest_message(
        self,
        msg_id: str,
        external_userid: str,
        content: str,
        staff_userid: str = "",
        msg_type: str = "text",
    ) -> dict:
        """演示/联调：写入消息并跑规则影子提取。msg_id 去重。"""
        from ai_platform.shadow.extractor import extract_shadow_rules

        existing = self.s.scalar(
            select(ArchiveMessage).where(ArchiveMessage.msg_id == msg_id))
        if existing is not None:
            return {"deduped": True, "msg_id": msg_id, "extracted": existing.extracted}

        ext = extract_shadow_rules(content)
        dumped = ext.model_dump()
        row = ArchiveMessage(
            msg_id=msg_id,
            external_userid=external_userid,
            staff_userid=staff_userid or "",
            msg_type=msg_type,
            content=content,
            extracted=dumped,
        )
        self.s.add(row)
        self.s.commit()
        applied = self.apply_extraction(
            external_userid, staff_userid, msg_id, dumped)
        return {"deduped": False, "msg_id": msg_id, "extracted": dumped, "applied": applied}

    def list_recent_contents(
        self, external_userid: str, *, limit: int = 20,
    ) -> list[str]:
        """近窗存档原文（顾问冲突扫描用）。"""
        rows = self.s.scalars(
            select(ArchiveMessage)
            .where(ArchiveMessage.external_userid == external_userid)
            .order_by(ArchiveMessage.id.desc())
            .limit(limit)
        ).all()
        return [r.content for r in rows if (r.content or "").strip()]


# ---------- 辅助查询（N7 断录 / N8 48h 窗口） ----------


class OfftopicTurnRepository:
    """无关问题按北京自然日留痕。同一天重复提问各记一条。"""

    def __init__(self, session: Session):
        self.s = session

    def record(self, *, client_id: int, external_userid: str, open_kfid: str,
               calendar_date: str, user_text: str) -> int:
        self.s.add(OfftopicTurn(
            client_id=client_id,
            external_userid=external_userid,
            open_kfid=open_kfid or "",
            calendar_date=calendar_date,
            user_text=(user_text or "")[:500],
        ))
        self.s.commit()
        return self.count(client_id=client_id, calendar_date=calendar_date)

    def count(self, *, client_id: int, calendar_date: str) -> int:
        return self.s.scalar(
            select(func.count()).select_from(OfftopicTurn).where(
                OfftopicTurn.client_id == client_id,
                OfftopicTurn.calendar_date == calendar_date,
            )) or 0

    def texts(self, *, client_id: int, calendar_date: str) -> list[str]:
        rows = self.s.scalars(
            select(OfftopicTurn).where(
                OfftopicTurn.client_id == client_id,
                OfftopicTurn.calendar_date == calendar_date,
            ).order_by(OfftopicTurn.id.asc()))
        return [row.user_text or "" for row in rows]


def _beijing_today_start(now=None) -> datetime:
    """北京时间当日 00:00 对应的 UTC 时刻（naive，便于与 SQLite naive UTC 时间比较）。

    P0 修复（2026-10-11）：此前直接返回 naive 北京时间，与 created_at（naive UTC）
    比较会导致每天 00:00–08:00（北京时间）的记录不计入"今日"。
    """
    from datetime import timedelta, timezone as tz
    if now is None:
        now = datetime.now(tz(timedelta(hours=8)))
    bj = now.astimezone(tz(timedelta(hours=8)))
    bj_midnight = bj.replace(hour=0, minute=0, second=0, microsecond=0)
    return bj_midnight.astimezone(tz.utc).replace(tzinfo=None)
