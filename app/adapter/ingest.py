"""采题入库接口（供配套油猴脚本调用）：把网页正确答案采入题库，直接设为可信。"""
from __future__ import annotations

from fastapi import APIRouter, Body, Header, HTTPException

from app.config import get_settings
from app.llm import answerer
from app.llm.client import chat_with_cfg
from app.store import repository as repo
from app.store.models import AnswerSource, AnswerStatus

router = APIRouter(prefix="/api")


def _check_token(x_admin_token: str | None) -> None:
    tok = get_settings().admin_token
    if tok and x_admin_token != tok:
        raise HTTPException(status_code=401, detail="X-Admin-Token 无效")


def _strip_opt_prefix(opt: str) -> str:
    import re

    s = str(opt or "").strip()
    s = re.sub(r"^[（(]?\s*[A-H]\s*[)）.、:：]\s*", "", s)
    return s.strip()


def map_letter_answer(answer: str, options: list[str], qtype: str) -> str:
    """把字母答案（B / BD / B#D）按当前 options 顺序映射为选项文本，抗选项乱序。判断题统一输出 对/错。"""
    import re

    if qtype == "judgement":
        from app.llm.answerer import normalize_judgement_answer

        return normalize_judgement_answer(answer, options)
    opts = [_strip_opt_prefix(o) for o in (options or []) if _strip_opt_prefix(o)]
    if len(opts) < 2:
        return answer
    s = (answer or "").strip()
    letters = []
    if re.fullmatch(r"[A-H](\s*#\s*[A-H])+", s):
        letters = [x.strip() for x in s.split("#")]
    elif qtype == "multiple" and re.fullmatch(r"[A-H]{2,8}", s):
        letters = list(s)
    elif re.fullmatch(r"[A-H]", s):
        letters = [s]
    else:
        return answer  # 已是文本或格式非标准，保持原样

    mapped = []
    for l in letters:
        idx = ord(l) - 65
        if idx < 0 or idx >= len(opts):
            return answer
        if opts[idx] not in mapped:
            mapped.append(opts[idx])
    return "#".join(mapped)


def ingest_one(item: dict) -> dict:
    """单条采题入库（采入即为 trusted 可信，并记录原始提交；字母答案转选项文本）。"""
    title = (item.get("title") or "").strip()
    qtype = (item.get("type") or "single").strip().lower()
    options = item.get("options")
    if isinstance(options, str):
        options = [o for o in options.split("\n") if o.strip()]
    options = [_strip_opt_prefix(o) for o in (options or []) if _strip_opt_prefix(o)]
    answer = str(item.get("answer") or "").strip()
    # 多选分隔符先规范成 # 再映射
    if qtype == "multiple":
        import re as _re

        answer = _re.sub(r"\s*[，,、；;|]\s*", "#", answer)
        answer = "#".join(x.strip() for x in answer.split("#") if x.strip())

    # 题型自纠：标成 judgement 但选项不是对错性质（>=3 个非对错选项）时自动修正为 single
    if qtype == "judgement" and len(options) >= 3:
        qtype = "multiple" if "多选" in title else "single"

    if answer:
        if qtype == "judgement":
            from app.llm.answerer import normalize_judgement_answer

            answer = normalize_judgement_answer(answer, options)
        else:
            answer = map_letter_answer(answer, options, qtype)
    if not title or not answer:
        return {"ok": False, "error": "题目与答案不能为空"}

    qkey = repo.compute_qkey(title, options, qtype)
    repo.upsert_question(qkey, title, repo.normalize(title), qtype, options)
    # 先写入（trusted）但把冲突标为 conflict，随后用 set_trusted_exclusive 使其成为唯一可信
    aid = repo.upsert_answer(
        qkey, answer, AnswerSource.SCRAPE, AnswerStatus.TRUSTED, confidence=1.0,
        provider="web-scrape", model=item.get("source_page") or "",
        note="网页采题（交卷后正确答案）",
    )
    repo.set_trusted_exclusive(qkey, aid)
    return {"ok": True, "qkey": qkey, "answer_id": aid}


@router.post("/ingest")
def ingest(items: list[dict] | dict = Body(...), x_admin_token: str | None = Header(default=None)):
    """采题入库（单条或数组批量）。采入即 trusted 可信。"""
    _check_token(x_admin_token)
    batch = items if isinstance(items, list) else [items]
    results = [ingest_one(i) for i in batch]
    return {"ok": True, "count": sum(1 for r in results if r.get("ok")), "results": results}


@router.post("/ingest/extract")
def ingest_extract(
    payload: dict = Body(...),
    x_admin_token: str | None = Header(default=None),
):
    """用当前激活的大模型从网页文本中提取题目与正确答案（辅助预览，不直接入库）。"""
    _check_token(x_admin_token)
    page_text = (payload.get("page_text") or "")[:24000]
    if not page_text.strip():
        raise HTTPException(status_code=400, detail="page_text 为空")

    from app.config import effective_llm

    cfg = effective_llm()
    sys_prompt = (
        "你是一个从作业/考试答案页提取题目的助手。请从用户提供的网页文本中提取其中出现的题目和正确答案。"
        "只返回 JSON 数组，每项形如："
        '{"title":"题干","type":"single|multiple|judgement|completion","options":["选项A","选项B"],"answer":"正确答案"}。'
        "规则：type 只能是 single/multiple/judgement/completion；多选答案用 # 连接（如 '选项A#选项C'）；"
        "判断题答案用 '正确' 或 '错误'；填空题多空用 # 连接；没有选项时 options 为 []。不要输出任何解释，只返回 JSON。"
    )
    try:
        raw, _ = chat_with_cfg(
            [{"role": "system", "content": sys_prompt}, {"role": "user", "content": page_text}],
            {"base_url": cfg["base_url"], "api_key": cfg["api_key"], "model": cfg["model"]},
            timeout=60,
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"大模型提取失败: {e}")

    import json
    import re

    m = re.search(r"\[.*\]", raw, re.S)
    items = []
    if m:
        try:
            parsed = json.loads(m.group(0))
            if isinstance(parsed, list):
                items = parsed
        except Exception:
            pass
    return {"ok": True, "items": items}
