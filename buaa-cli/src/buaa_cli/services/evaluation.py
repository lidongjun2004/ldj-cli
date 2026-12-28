"""Teaching evaluation (`spoc.buaa.edu.cn/pjxt`) read & guarded submission.

Protocol aligned with `fontlos/buaa-api/src/api/tes` and `BUAASubnet/UBAA` 2026:
- CAS login: `https://spoc.buaa.edu.cn/pjxt/cas`
- Task list: `/pjxt/personnelEvaluation/listObtainPersonnelEvaluationTasks`
- Questionnaire list: `/pjxt/evaluationMethodSix/getQuestionnaireListToTask`
- Required reviews: `/pjxt/evaluationMethodSix/getRequiredReviewsData`
- Topic form: `/pjxt/evaluationMethodSix/getQuestionnaireTopic`
- Submit: `/pjxt/evaluationMethodSix/submitSaveEvaluation` (strictly guarded by --dry-run / --yes)
"""

from __future__ import annotations

from typing import Any

from buaa_cli.errors import ApiError, InvalidArgumentError
from buaa_cli.guard import WritePlan, guard_write
from buaa_cli.transport import BuaaTransport

PJXT_BASE = "https://spoc.buaa.edu.cn/pjxt"
PJXT_CAS = f"{PJXT_BASE}/cas"
PJXT_TASKS_URL = f"{PJXT_BASE}/personnelEvaluation/listObtainPersonnelEvaluationTasks"
PJXT_Q_LIST_URL = f"{PJXT_BASE}/evaluationMethodSix/getQuestionnaireListToTask"
PJXT_REVIEWS_URL = f"{PJXT_BASE}/evaluationMethodSix/getRequiredReviewsData"
PJXT_TOPIC_URL = f"{PJXT_BASE}/evaluationMethodSix/getQuestionnaireTopic"
PJXT_SUBMIT_URL = f"{PJXT_BASE}/evaluationMethodSix/submitSaveEvaluation"


def _activate_pjxt(transport: BuaaTransport) -> None:
    transport.cas_activate(PJXT_CAS)


def fetch_evaluation_tasks(
    transport: BuaaTransport,
    *,
    username: str | None = None,
    include_completed: bool = False,
) -> dict[str, Any]:
    """Query current term evaluation tasks and per-course pending items."""
    _activate_pjxt(transport)
    yhdm = username or transport.session.username or ""
    params: dict[str, str] = {"yhdm": yhdm, "pageNum": "1", "pageSize": "10"}
    if include_completed:
        params["sfyp"] = "1"

    resp = transport.request("GET", PJXT_TASKS_URL, params=params)
    payload = resp.json()
    rows = []
    if isinstance(payload, dict):
        result = payload.get("result") or payload.get("data") or payload
        if isinstance(result, dict):
            rows = result.get("list") or result.get("rows") or []
        elif isinstance(result, list):
            rows = result

    if not rows:
        return {
            "task_id": None,
            "term_code": None,
            "total": 0,
            "pending_count": 0,
            "completed_count": 0,
            "items": [],
            "verification": "protocol-aligned-pending-auth-test",
        }

    first = rows[0] if isinstance(rows[0], dict) else {}
    task_id = str(first.get("rwid") or "")
    term_code = str(first.get("rwxnxq") or "")

    q_resp = transport.request("GET", PJXT_Q_LIST_URL, params={"rwid": task_id})
    q_json = q_resp.json()
    q_list = []
    if isinstance(q_json, dict):
        q_res = q_json.get("result") or q_json.get("data") or []
        q_list = q_res if isinstance(q_res, list) else (q_res.get("list") or [] if isinstance(q_res, dict) else [])

    items: list[dict[str, Any]] = []
    for q in q_list:
        if not isinstance(q, dict) or not q.get("wjid"):
            continue
        wjid = str(q["wjid"])
        r_resp = transport.request("GET", PJXT_REVIEWS_URL, params={"wjid": wjid, "xnxq": term_code})
        r_json = r_resp.json()
        r_rows = []
        if isinstance(r_json, dict):
            r_res = r_json.get("result") or r_json.get("data") or []
            r_rows = r_res if isinstance(r_res, list) else []
        for row in r_rows:
            if not isinstance(row, dict):
                continue
            ypzt = str(row.get("ypzt") or row.get("sfyp") or "0")
            is_done = ypzt in ("1", "已评", "true", "True")
            items.append(
                {
                    "task_id": task_id,
                    "questionnaire_id": wjid,
                    "term_code": term_code,
                    "course_code": str(row.get("kcdm") or ""),
                    "course_name": str(row.get("kcmc") or ""),
                    "teacher_id": str(row.get("bpjrid") or row.get("jsdm") or ""),
                    "teacher_name": str(row.get("bpjrxm") or row.get("jsxm") or ""),
                    "completed": is_done,
                    "raw_key": str(row.get("pjid") or row.get("id") or ""),
                }
            )

    pending = [x for x in items if not x["completed"]]
    return {
        "task_id": task_id,
        "term_code": term_code,
        "total": len(items),
        "pending_count": len(pending),
        "completed_count": len(items) - len(pending),
        "items": items if include_completed else pending,
        "verification": "protocol-aligned-pending-auth-test",
    }


def submit_evaluation(
    transport: BuaaTransport,
    *,
    task_id: str,
    questionnaire_id: str,
    teacher_id: str,
    course_code: str,
    score_level: str = "good",
    comment: str = "",
    dry_run: bool = False,
    yes: bool = False,
) -> dict[str, Any]:
    """Submit one teaching evaluation with mandatory --dry-run / --yes safety guard.

    Per BUAA 2026 rules, `perfect` or `unqualified` evaluations require a reason
    between 10 and 200 characters.
    """
    if score_level not in ("perfect", "good", "average", "unqualified"):
        raise InvalidArgumentError(
            f"无效评教档位：{score_level}（可选 perfect/good/average/unqualified）"
        )
    if score_level in ("perfect", "unqualified") and not (10 <= len(comment.strip()) <= 200):
        raise InvalidArgumentError(
            f"评教档位 {score_level} 按北航系统规则必须提供 10–200 字评语（--comment）。"
        )

    payload = {
        "rwid": task_id,
        "wjid": questionnaire_id,
        "bpjrid": teacher_id,
        "kcdm": course_code,
        "scoreLevel": score_level,
        "py": comment.strip(),
    }
    plan = WritePlan(
        action="eval.submit",
        target=f"course={course_code} teacher={teacher_id} (rwid={task_id}, wjid={questionnaire_id})",
        method="POST",
        url=PJXT_SUBMIT_URL,
        summary=f"提交教学评教（课程 {course_code}，教师 {teacher_id}，档位 {score_level}）",
        payload=payload,
        irreversible=True,
    )
    preview = guard_write(plan, dry_run=dry_run, yes=yes)
    if preview is not None:
        return preview

    _activate_pjxt(transport)
    resp = transport.request("POST", PJXT_SUBMIT_URL, json_body=payload)
    body = resp.json()
    code = str(body.get("code") or "") if isinstance(body, dict) else ""
    if code != "200":
        raise ApiError(f"评教提交失败：{body}")
    return {
        "dry_run": False,
        "executed": True,
        "course_code": course_code,
        "teacher_id": teacher_id,
        "score_level": score_level,
        "response": body,
    }
