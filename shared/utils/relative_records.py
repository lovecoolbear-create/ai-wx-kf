"""亲属的餐食/打卡事实：模型认过主语之后，只用亲属档里真实有的内容回答。

亲属档收的是体检报告，不是三餐。对得上唯一一位就说明没有饮食记录；
没有或对上好几位就问是谁。不读当前客户自己的健康本，也不编一餐。
"""
from __future__ import annotations


def _label(person: dict, spoken: str) -> str:
    name = (person.get("name") or "").strip()
    relation = (person.get("relation") or "").strip()
    if name and relation:
        return f"{relation}{name}"
    return name or relation or spoken or "这位亲属"


def _matches(spoken: str, person: dict) -> bool:
    from shared.utils.utterance_safety import same_relation
    name = (person.get("name") or "").strip()
    relation = (person.get("relation") or "").strip()
    if same_relation(spoken, relation) or same_relation(spoken, name):
        return True
    return bool(name and spoken == name)


def _people(session, profile) -> list[dict]:
    from persistence.report_repository import ReportRepository
    from persistence.repositories import ClientRepository
    from shared.utils.report_identity import merge_relative_people

    external = getattr(profile, "external_userid", "") or ""
    shadow = ClientRepository(session).list_relatives(external)
    table = ReportRepository(session).list_relatives(profile.id)
    merged = merge_relative_people(table, shadow)
    people = []
    for row in merged:
        if isinstance(row, dict):
            people.append({
                "name": row.get("name") or "",
                "relation": row.get("relation") or "",
                "slot": row.get("slot"),
                "relative_id": row.get("id") or row.get("relative_id"),
            })
            continue
        people.append({
            "name": getattr(row, "name", None) or "",
            "relation": getattr(row, "relation", None) or "",
            "slot": getattr(row, "slot", None),
            "relative_id": getattr(row, "id", None),
        })
    return people


def _report_count(session, profile, person: dict) -> int:
    relative_id = person.get("relative_id")
    if not relative_id:
        return 0
    from persistence.report_repository import ReportRepository
    rows = ReportRepository(session).list_reports(
        profile.id, subject_type="relative", relative_id=relative_id)
    return len(rows)


def relative_record_reply(session, profile, text: str) -> str | None:
    """不是本人的记录事实问。返回 None 表示这句不该由亲属档接手。"""
    from shared.utils.record_lookup import is_record_fact_question
    from shared.utils.utterance_safety import other_person_term, subject_is_self

    if profile is None or subject_is_self(text or ""):
        return None
    if not is_record_fact_question(text or ""):
        return None
    spoken = other_person_term(text or "") or "这位亲属"
    matches = [person for person in _people(session, profile) if _matches(spoken, person)]
    if len(matches) > 1:
        return (
            "有不止一位亲属档案对得上这个称呼。请说是哪一位。"
            "我不会用您自己的饮食记录来回答。"
        )
    if not matches:
        return (
            f"这边还没有「{spoken}」的档案。请告诉我是哪一位，"
            "我不会用您自己的饮食记录来回答。"
        )
    person = matches[0]
    who = _label(person, spoken)
    reports = _report_count(session, profile, person)
    if reports:
        archive = f"档案里有 {reports} 份体检报告，没有饮食记录。"
    else:
        archive = "档案里没有饮食记录，也没有体检报告。"
    return (
        f"{who}的档案对得上。{archive}"
        "亲属档不记三餐，我也不能用您自己的记录来回答。"
    )
