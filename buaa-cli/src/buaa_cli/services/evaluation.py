"""Teaching evaluation (`spoc.buaa.edu.cn/pjxt`) read & guarded submission.

Live-verified 2026-12 protocol on `spoc.buaa.edu.cn/pjxt`:
- CAS login: `https://spoc.buaa.edu.cn/pjxt/cas`
- Task list: `/pjxt/personnelEvaluation/listObtainPersonnelEvaluationTasks`
- Questionnaire list: `/pjxt/evaluationMethodSix/getQuestionnaireListToTask`
- Required reviews: `/pjxt/evaluationMethodSix/getRequiredReviewsData`
  - Real teacher fields: `bpdm` (teacher ID), `bpmc` (teacher name)
  - Real completion fields: `ypjcs` (evaluated count) >= `xypjcs` (required count)
- Topic form: `/pjxt/evaluationMethodSix/getQuestionnaireTopic`
- Submit: `/pjxt/evaluationMethodSix/submitSaveEvaluation` (strictly guarded by --dry-run / --yes)
  - Followed by `/pjxt/personnelEvaluation/checkWhetherTheTaskIsEvaluable` & `/pjxt/system/property`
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
PJXT_CHECK_EVALUABLE_URL = f"{PJXT_BASE}/personnelEvaluation/checkWhetherTheTaskIsEvaluable"
PJXT_SYS_PROPERTY_URL = f"{PJXT_BASE}/system/property"

_SCORE_LEVEL_LABEL = {
    "perfect": "优秀",
    "good": "良好",
    "average": "中等",
    "unqualified": "不合格",
}


def _activate_pjxt(transport: BuaaTransport) -> None:
    transport.cas_activate(PJXT_CAS)


def _is_review_completed(row: dict[str, Any]) -> bool:
    """Determine whether a `getRequiredReviewsData` row has been evaluated."""
    ypjcs = row.get("ypjcs")
    xypjcs = row.get("xypjcs")
    if ypjcs is not None and xypjcs is not None:
        try:
            req = int(xypjcs)
            done = int(ypjcs)
            if req > 0:
                return done >= req
        except (TypeError, ValueError):
            pass
    ypzt = str(row.get("ypzt") or row.get("sfyp") or "0")
    return ypzt in ("1", "已评", "true", "True")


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
            "verification": "live-verified",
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
            is_done = _is_review_completed(row)
            teacher_id = str(
                row.get("bpdm")
                or row.get("bpjrid")
                or row.get("bprdm")
                or row.get("jsdm")
                or ""
            )
            teacher_name = str(
                row.get("bpmc")
                or row.get("bpjrxm")
                or row.get("bprmc")
                or row.get("jsxm")
                or ""
            )
            items.append(
                {
                    "task_id": task_id,
                    "questionnaire_id": wjid,
                    "term_code": term_code,
                    "course_code": str(row.get("kcdm") or ""),
                    "course_name": str(row.get("kcmc") or ""),
                    "teacher_id": teacher_id,
                    "teacher_name": teacher_name,
                    "department": str(row.get("kkyxmc") or ""),
                    "category": str(row.get("kcdlmc") or ""),
                    "rwh": str(row.get("rwh") or ""),
                    "sxz": str(row.get("sxz") or ""),
                    "zdmc": str(row.get("zdmc") or "STID"),
                    "pjrdm": str(row.get("pjrdm") or ""),
                    "completed": is_done,
                    "raw_key": str(row.get("pjid") or row.get("id") or row.get("sxz") or ""),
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
        "verification": "live-verified",
    }


def _should_fill_subjective(question_title: str, score_level: str, *, seen_subjective_idx: int) -> bool:
    """Route positive comments to '优秀之处' and critical comments to '不足之处'."""
    if any(kw in question_title for kw in ("不足", "建议", "缺点", "改进")):
        return score_level in ("average", "unqualified")
    if any(kw in question_title for kw in ("优秀", "优点", "亮点")):
        return score_level in ("perfect", "good")
    return seen_subjective_idx == 0


def _build_pjxt_submit_body(
    topic_entry: dict[str, Any],
    *,
    score_level: str,
    comment: str,
    teacher_name_fallback: str = "",
) -> dict[str, Any]:
    """Assemble real `submitSaveEvaluation` payload from `getQuestionnaireTopic` response.

    Aligned with `pjxt` 2026 schema:
    - Top-level: `{"pjidlist": [], "pjjglist": [single_record], "pjzt": "1"}`
    - `pjjglist[0]` embeds `pjmap`, `zsxz` (`pjrjsdm`), `pjdf`, `wtjjy`, required
      literal fields (`pjsx`, `pjfs`, `pjlx`, `stzjid`, `sfxxpj`, `sfnm`, nulls),
      and `pjxxlist` (choice items + `<p>`-wrapped subjective answers).
    """
    target_label = _SCORE_LEVEL_LABEL[score_level]
    wj = topic_entry.get("pjxtWjWjbReturnEntity") or {}
    pjjg_raw = topic_entry.get("pjxtPjjgPjjgckb") or []
    pjmap = topic_entry.get("pjmap") or {}
    clean_comment = comment.strip()

    base_rec = next((x for x in pjjg_raw if isinstance(x, dict)), None)
    if base_rec is None:
        return {"pjidlist": [], "pjjglist": [], "pjzt": "1"}

    wjid = str(base_rec.get("wjid") or wj.get("wjid") or "")
    wjssrwid = str(base_rec.get("wjssrwid") or wj.get("rwid") or "")

    pjxx_items: list[dict[str, Any]] = []
    total_score = 0.0
    subjective_idx = 0
    for zb in wj.get("wjzblist") or []:
        if not isinstance(zb, dict):
            continue
        for tm in zb.get("tklist") or []:
            if not isinstance(tm, dict):
                continue
            tmid = str(tm.get("tmid") or "")
            tmlx = str(tm.get("tmlx") or "")
            tgmc = str(tm.get("tgmc") or "")
            opts = [o for o in (tm.get("tmxxlist") or []) if isinstance(o, dict)]
            if tmlx == "1" and opts:
                chosen = next((o for o in opts if str(o.get("xxmc") or "") == target_label), opts[0])
                xxfz = float(chosen.get("xxfz") or 0)
                total_score += xxfz
                pjxx_items.append(
                    {
                        "sjly": "1",
                        "stlx": "1",
                        "wjid": str(tm.get("wjid") or wjid),
                        "wjssrwid": wjssrwid,
                        "wjstctid": "",
                        "wjstid": tmid,
                        "xxdalist": [str(chosen.get("tmxxid") or "")],
                        "wtjjy": "",
                    }
                )
            elif tmlx == "6":
                ct_id = str(opts[0].get("tmxxid") or "") if opts else ""
                ans_list = (
                    [f"<p>{clean_comment}</p>"]
                    if clean_comment and _should_fill_subjective(tgmc, score_level, seen_subjective_idx=subjective_idx)
                    else []
                )
                subjective_idx += 1
                pjxx_items.append(
                    {
                        "sjly": "1",
                        "stlx": "6",
                        "wjid": str(tm.get("wjid") or wjid),
                        "wjssrwid": wjssrwid,
                        "wjstctid": ct_id,
                        "wjstid": tmid,
                        "xxdalist": ans_list,
                    }
                )

    rec: dict[str, Any] = {
        "pjid": base_rec.get("pjid") or "",
        "pjrjsdm": base_rec.get("pjrjsdm") or "",
        "zsxz": base_rec.get("pjrjsdm") or "",
        "rwh": base_rec.get("rwh") or "",
        "wjssrwid": wjssrwid,
        "wjid": wjid,
        "xnxq": base_rec.get("xnxq") or "",
        "kcdm": base_rec.get("kcdm") or "",
        "kcmc": base_rec.get("kcmc") or "",
        "bprdm": base_rec.get("bprdm") or "",
        "bprmc": base_rec.get("bprmc") or teacher_name_fallback or "",
        "pjrdm": base_rec.get("pjrdm") or "",
        "pjrxm": base_rec.get("pjrxm") or "",
        "pjdf": round(total_score, 2),
        "wtjjy": clean_comment,
        "pjmap": pjmap,
        "pjxxlist": pjxx_items,
        "pjsx": 1,
        "pjfs": "1",
        "pjlx": "2",
        "stzjid": "xx",
        "sfxxpj": "1",
        "sfnm": "1",
        "xhgs": None,
        "sqzt": None,
        "yxfz": None,
        "sdrs": None,
    }

    return {
        "pjidlist": [],
        "pjjglist": [rec],
        "pjzt": "1",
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

    fallback_payload = {
        "rwid": task_id,
        "wjid": questionnaire_id,
        "bpdm": teacher_id,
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
        payload=fallback_payload,
        irreversible=True,
    )
    preview = guard_write(plan, dry_run=dry_run, yes=yes)
    if preview is not None:
        return preview

    _activate_pjxt(transport)

    # Resolve full questionnaire topic schema for real pjxt submission
    submit_body: dict[str, Any] = fallback_payload
    used_full_schema = False
    try:
        task_info = fetch_evaluation_tasks(transport, include_completed=False)
        term_code = str(task_info.get("term_code") or "")
        matched = next(
            (
                it
                for it in task_info.get("items") or []
                if it.get("course_code") == course_code
                and it.get("teacher_id") == teacher_id
                and it.get("questionnaire_id") == questionnaire_id
            ),
            None,
        )
        if matched and matched.get("sxz"):
            topic_resp = transport.request(
                "GET",
                PJXT_TOPIC_URL,
                params={
                    "rwid": task_id,
                    "wjid": questionnaire_id,
                    "xnxq": term_code,
                    "kcdm": course_code,
                    "zdmc": str(matched.get("zdmc") or "STID"),
                    "ypjcs": "0",
                    "xypjcs": "1",
                    "sxz": str(matched.get("sxz") or ""),
                    "pjrdm": str(matched.get("pjrdm") or ""),
                    "bpdm": teacher_id,
                    "rwh": str(matched.get("rwh") or ""),
                },
            )
            topic_json = topic_resp.json()
            t_res = topic_json.get("result") if isinstance(topic_json, dict) else None
            if isinstance(t_res, list) and t_res and isinstance(t_res[0], dict):
                built = _build_pjxt_submit_body(
                    t_res[0],
                    score_level=score_level,
                    comment=comment,
                    teacher_name_fallback=str(matched.get("teacher_name") or ""),
                )
                if built.get("pjjglist"):
                    submit_body = built
                    used_full_schema = True
    except Exception:
        submit_body = fallback_payload

    resp = transport.request("POST", PJXT_SUBMIT_URL, json_body=submit_body)
    body = resp.json()
    code = str(body.get("code") or "") if isinstance(body, dict) else ""
    if code != "200":
        raise ApiError(f"评教提交失败：{body}")

    # Post-submit state sync expected by pjxt backend
    if used_full_schema:
        try:
            transport.request(
                "POST",
                PJXT_CHECK_EVALUABLE_URL,
                params={"rwid": task_id, "wjid": questionnaire_id, "sfyp": "0"},
                data=b"",
            )
            transport.request("POST", PJXT_SYS_PROPERTY_URL, data=b"")
        except Exception:
            pass

    return {
        "dry_run": False,
        "executed": True,
        "course_code": course_code,
        "teacher_id": teacher_id,
        "score_level": score_level,
        "response": body,
    }
