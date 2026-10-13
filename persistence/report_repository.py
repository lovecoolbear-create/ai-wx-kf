"""历次体检报告存取（health_report / report_indicator / relative_profile）。

原则：每次确认保存都追加一份，绝不覆盖旧报告；只整理不判断。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from shared.constants.lab_report_template_v1 import (
    OTHER_CODE, TEMPLATE_VERSION, get_indicator, match_indicator, normalize_flag, section_of)

from .models import HealthReport, RelativeProfile, ReportIndicator


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class ReportRepository:
    def __init__(self, session: Session):
        self.s = session

    # ---- 亲属 ----
    def sync_relative(self, client_id: int, entry: dict) -> RelativeProfile:
        """按 slot 对齐 shadow_data.relatives 的条目，建或更新 relative_profile。"""
        slot = int(entry.get("slot") or 1)
        rel = self.s.scalar(select(RelativeProfile).where(
            RelativeProfile.client_id == client_id, RelativeProfile.slot == slot))
        if rel is None:
            rel = RelativeProfile(client_id=client_id, slot=slot)
            self.s.add(rel)
        for k in ("relation", "name", "age", "gender"):
            v = entry.get(k)
            if v not in (None, ""):
                setattr(rel, k, v)
        self.s.flush()
        return rel

    def list_relatives(self, client_id: int) -> list[RelativeProfile]:
        return list(self.s.scalars(select(RelativeProfile).where(
            RelativeProfile.client_id == client_id).order_by(RelativeProfile.slot)))

    # ---- 报告 ----
    def add_report(
        self, client_id: int, *, subject_type: str = "self",
        relative_id: Optional[int] = None, doc_kind: str = "lab_report",
        exam_date: Optional[str] = None, summary: str = "",
        conclusions: Optional[list] = None, metrics: Optional[list] = None,
        source_record_id: Optional[int] = None, source_draft_id: Optional[int] = None,
        ai_comment: Optional[str] = None,
    ) -> HealthReport:
        """追加一份报告。metrics: [{name,type,value,unit,ref_range,flag}]。"""
        rep = HealthReport(
            client_id=client_id, subject_type=subject_type, relative_id=relative_id,
            doc_kind=doc_kind or "lab_report", template_version=TEMPLATE_VERSION,
            exam_date=(exam_date or None), uploaded_at=_now(),
            summary=(summary or "")[:2000],
            conclusions=[str(c)[:500] for c in (conclusions or [])][:60],
            source_record_id=source_record_id, source_draft_id=source_draft_id,
            ai_comment=ai_comment or None,
            ai_comment_status="pending" if ai_comment else None,
            advisor_status="pending",
        )
        self._fill_indicators(rep, metrics)
        self.s.add(rep)
        self.s.commit()
        return rep

    def _fill_indicators(self, rep: HealthReport, metrics: Optional[list]) -> None:
        """指标照抄报告。flag 只经 normalize_flag，不对照参考区间推断。"""
        for i, m in enumerate(metrics or []):
            if not isinstance(m, dict):
                m = m.model_dump() if hasattr(m, "model_dump") else dict(m)
            raw_name = str(m.get("name") or "").strip()
            code = match_indicator(raw_name, str(m.get("type") or ""))
            ind = get_indicator(code)
            try:
                val = float(m.get("value")) if m.get("value") is not None else None
            except (TypeError, ValueError):
                val = None
            rep.indicators.append(ReportIndicator(
                seq=i, code=code,
                name=(ind.name if ind else raw_name)[:64],
                raw_name=raw_name[:64],
                section=section_of(code) if code != OTHER_CODE else OTHER_CODE,
                value=val, unit=str(m.get("unit") or "")[:24],
                ref_range=str(m.get("ref_range") or "")[:48],
                abnormal_flag=normalize_flag(str(m.get("flag") or "")),
            ))

    def rewrite_report(
        self, report_id: int, *, metrics: Optional[list] = None,
        summary: str = "", conclusions: Optional[list] = None,
        exam_date: Optional[str] = None, ai_comment: Optional[str] = None,
        subject_type: Optional[str] = None, relative_id: Optional[int] = None,
        source_record_id: Optional[int] = None,
    ) -> Optional[HealthReport]:
        """同一份检查的续页/H5 确认：更新这一行，不另插一条，也不改其他日期的报告。"""
        rep = self.s.get(HealthReport, report_id)
        if rep is None:
            return None
        if subject_type:
            rep.subject_type = subject_type
        if relative_id is not None:
            rep.relative_id = relative_id
        if exam_date:
            rep.exam_date = exam_date
        if summary:
            rep.summary = summary[:2000]
        if conclusions is not None:
            rep.conclusions = [str(c)[:500] for c in conclusions][:60]
        if ai_comment:
            rep.ai_comment = ai_comment
            if not rep.ai_comment_status:
                rep.ai_comment_status = "pending"
        if source_record_id and not rep.source_record_id:
            rep.source_record_id = source_record_id
        rep.indicators.clear()
        self.s.flush()
        self._fill_indicators(rep, metrics)
        self.s.commit()
        return rep

    def append_for_subject(
        self, client_id: int, *, subject_type: str = "self",
        relative_id: Optional[int] = None, doc_kind: str = "lab_report",
        exam_date: Optional[str] = None, summary: str = "",
        conclusions: Optional[list] = None, metrics: Optional[list] = None,
        source_record_id: Optional[int] = None, source_draft_id: Optional[int] = None,
        ai_comment: Optional[str] = None, history_report_id: Optional[int] = None,
        same_exam: bool = False,
    ) -> HealthReport:
        """同一体检日期的续页改原行；另一天的报告新开一行（不覆盖旧日期）。"""
        if same_exam and history_report_id:
            updated = self.rewrite_report(
                int(history_report_id), metrics=metrics, summary=summary,
                conclusions=conclusions, exam_date=exam_date, ai_comment=ai_comment,
                subject_type=subject_type, relative_id=relative_id,
                source_record_id=source_record_id,
            )
            if updated is not None:
                return updated
        return self.add_report(
            client_id, subject_type=subject_type, relative_id=relative_id,
            doc_kind=doc_kind, exam_date=exam_date, summary=summary,
            conclusions=conclusions, metrics=metrics,
            source_record_id=source_record_id, source_draft_id=source_draft_id,
            ai_comment=ai_comment,
        )

    def list_reports(self, client_id: int, *, subject_type: Optional[str] = None,
                     relative_id: Optional[int] = None) -> list[HealthReport]:
        """按体检日期倒序（无日期按上传时间），本人/亲属可分开取。"""
        q = select(HealthReport).where(HealthReport.client_id == client_id)
        if subject_type:
            q = q.where(HealthReport.subject_type == subject_type)
        if relative_id is not None:
            q = q.where(HealthReport.relative_id == relative_id)
        reps = list(self.s.scalars(q))
        reps.sort(key=lambda r: ((r.exam_date or ""), r.uploaded_at or _now(), r.id), reverse=True)
        return reps

    def confirm_by_advisor(self, report_id: int) -> Optional[HealthReport]:
        rep = self.s.get(HealthReport, report_id)
        if rep is None:
            return None
        rep.advisor_status = "confirmed"
        rep.advisor_confirmed_at = _now()
        self.s.commit()
        return rep
