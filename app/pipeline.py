"""核心编排：查题库 → (识图) → 大模型 → 解析 → 入库 → 两层记录 → 返回 OCS 契约结果。"""
from __future__ import annotations

import time
import uuid

from app.config import get_settings
from app.llm import answerer, vision
from app.logging_store import log_request, log_step
from app.store import repository as repo
from app.store.models import (
    AnswerSource,
    AnswerStatus,
    SearchResult,
    TrustMode,
)

VALID_TYPES = {"single", "multiple", "judgement", "completion", "unknown"}


def _norm_type(qtype: str | None) -> str:
    t = (qtype or "unknown").strip().lower()
    return t if t in VALID_TYPES else "unknown"


def _norm_options(options) -> list[str]:
    if options is None:
        return []
    if isinstance(options, str):
        return [o for o in options.split("\n") if o.strip()]
    if isinstance(options, (list, tuple)):
        return [str(o) for o in options if str(o).strip()]
    return []


def _resolve_trust_mode(req_trust: str | None) -> str:
    allowed = {m.value for m in TrustMode}
    if req_trust and req_trust in allowed:
        return req_trust
    # 全局 Web 设置优先于 config 默认
    from app.store.repository import get_setting

    stored = get_setting("default_answer_trust")
    if stored and stored in allowed:
        return stored
    return get_settings().default_answer_trust


class _Recorder:
    """按 seq 递增记录每一步。"""

    def __init__(self, request_id: str):
        self.request_id = request_id
        self._seq = 0

    def step(self, stage, input_data=None, output_data=None, latency_ms=0, ok=True, error=None):
        self._seq += 1
        log_step(self.request_id, self._seq, stage, input_data, output_data, latency_ms, ok, error)


def handle_search(
    *,
    title: str,
    qtype: str | None,
    options,
    images: list[str] | None = None,
    answer_trust: str | None = None,
) -> SearchResult:
    """对外入口：同题并发合并（single-flight）。同一道题同时多个请求只真正调用一次模型，其余复用结果。"""
    from app.llm import ratelimit

    t_norm = _norm_type(qtype)
    o_norm = _norm_options(options)
    key = f"{repo.compute_qkey(title or '', o_norm, t_norm)}|{_resolve_trust_mode(answer_trust)}"
    with ratelimit.single_flight(key):
        return _handle_search_inner(
            title=title, qtype=qtype, options=options, images=images, answer_trust=answer_trust
        )


def _handle_search_inner(
    *,
    title: str,
    qtype: str | None,
    options,
    images: list[str] | None = None,
    answer_trust: str | None = None,
) -> SearchResult:
    settings = get_settings()
    request_id = uuid.uuid4().hex
    t0 = time.perf_counter()
    rec = _Recorder(request_id)

    title = title or ""
    qtype = _norm_type(qtype)
    opts = _norm_options(options)
    trust_mode = _resolve_trust_mode(answer_trust)
    images = images or []

    rec.step(
        "receive",
        input_data={"title": title, "type": qtype, "options": opts, "images": images, "answer_trust": trust_mode},
        output_data={"request_id": request_id},
    )

    qkey = repo.compute_qkey(title, opts, qtype)
    rec.step("normalize", input_data={"title": title, "options": opts, "type": qtype}, output_data={"qkey": qkey})

    llm_provider = settings.llm_provider
    llm_model = settings.llm_model
    prompt_tokens = completion_tokens = 0
    final_answer = None
    answer_status = None
    store_hit = False
    store_answer_id = None
    error_msg = None

    try:
        # ---- 1. 题库查询（新/旧 qkey 兼容 + 相似检索）----
        st = time.perf_counter()
        hit_qkey, chosen, exists_in_store = repo.find_stored_answer(
            title, opts, qtype, trust_mode, settings.similarity_threshold
        )
        exact_question = exists_in_store
        sim = False
        if hit_qkey:
            qkey = hit_qkey
        rec.step(
            "store_lookup",
            input_data={"qkey": qkey, "trust_mode": trust_mode},
            output_data={
                "exact_question": exists_in_store,
                "similar": sim,
                "hit": chosen is not None,
                "answer_id": chosen.id if chosen else None,
                "status": chosen.status.value if chosen else None,
            },
            latency_ms=int((time.perf_counter() - st) * 1000),
        )

        if chosen is not None:
            store_hit = True
            store_answer_id = chosen.id
            # 防御：老库若存的是字母答案，必须用【该题库记录自己的选项顺序】翻译，不能用本次请求的乱序选项
            import json as _json

            from app.llm import answerer as _ans_mod

            ref_opts = opts
            qrow_for_ans = repo.get_question(chosen.qkey)
            if qrow_for_ans and qrow_for_ans.get("options_json"):
                try:
                    ref_opts = _json.loads(qrow_for_ans["options_json"]) or opts
                except Exception:
                    ref_opts = opts
            final_answer = _ans_mod.to_option_text_answer(chosen.answer, ref_opts, qtype)
            answer_status = chosen.status.value
            repo.increment_hit(chosen.id)
            # 仍确保题目存在（旧 qkey 命中或相似命中时记录/回填）
            if not repo.get_question(qkey):
                repo.upsert_question(qkey, title, repo.normalize(title), qtype, opts)
                rec.step("store_write", input_data={"qkey": qkey}, output_data={"backfilled_question": True})
        else:
            # ---- 2. 识图（仅含图时）----
            vision_text = ""
            if settings.enable_vision and (images or vision.extract_image_urls(title, opts)):
                vst = time.perf_counter()
                try:
                    from app.llm import ratelimit as _rl

                    with _rl.acquire_slot():
                        vision_text, vusage, urls = vision.recognize(title, opts, images)
                    prompt_tokens += vusage.get("prompt_tokens", 0)
                    completion_tokens += vusage.get("completion_tokens", 0)
                    rec.step(
                        "vision",
                        input_data={"title": title, "options": opts, "images": images or urls},
                        output_data={"text": vision_text, "urls": urls},
                        latency_ms=int((time.perf_counter() - vst) * 1000),
                        ok=True,
                    )
                except Exception as ve:
                    rec.step(
                        "vision",
                        input_data={"title": title},
                        output_data={},
                        latency_ms=int((time.perf_counter() - vst) * 1000),
                        ok=False,
                        error=str(ve),
                    )
            else:
                rec.step("vision", output_data={"skipped": "no images"})

            effective_title = title
            if vision_text:
                effective_title = f"{title}\n[图片识别内容]\n{vision_text}"

            # ---- 3. 大模型答题（可选：自动多模型核验开关）----
            from app.llm import verifier as _verifier

            if settings.enable_llm and _verifier.is_multi_verify_enabled():
                # 自动多模型核验：并行调用勾选档案，共识直接可信，分歧保留冲突候选
                mst = time.perf_counter()
                try:
                    mv = _verifier.verify_question(effective_title, qtype, opts)
                    prompt_tokens += 0
                    rec.step(
                        "multi_verify",
                        input_data={"profiles": mv.get("total_profiles")},
                        output_data={"consensus": mv.get("consensus"), "final_answer": mv.get("final_answer"),
                                     "votes": mv.get("votes")},
                        latency_ms=int((time.perf_counter() - mst) * 1000),
                        ok=mv.get("ok_count", 0) > 0,
                        error=None if mv.get("ok_count", 0) > 0 else "多模型均无有效返回",
                    )
                    if mv.get("ok_count", 0) > 0:
                        final_answer = mv.get("final_answer")
                        answer_status = "trusted" if mv.get("consensus") else "conflict"
                        store_answer_id = None
                        if final_answer:
                            # 记录 answer_submissions 中多模型结果已由 verify_question 写入
                            for a in repo.list_answers(qkey):
                                if a.answer == final_answer:
                                    store_answer_id = a.id
                                    break
                    else:
                        error_msg = "多模型核验无有效结果"
                except Exception as me:
                    error_msg = f"多模型核验失败: {me}"
                    rec.step("multi_verify", output_data={}, ok=False, error=str(me))

            elif settings.enable_llm:
                lst = time.perf_counter()
                prompt = answerer.build_prompt(effective_title, qtype, opts)
                rec.step(
                    "llm_request",
                    input_data={"provider": llm_provider, "model": llm_model, "prompt": prompt},
                    output_data={},
                )
                try:
                    from app.llm import ratelimit as _rl

                    with _rl.acquire_slot():
                        ans, usage = answerer.answer(effective_title, qtype, opts)
                    prompt_tokens += usage.get("prompt_tokens", 0)
                    completion_tokens += usage.get("completion_tokens", 0)
                    rec.step(
                        "llm_response",
                        output_data={"answer": ans, "raw": usage.get("_raw"), "usage": {
                            "prompt_tokens": usage.get("prompt_tokens", 0),
                            "completion_tokens": usage.get("completion_tokens", 0),
                        }},
                        latency_ms=int((time.perf_counter() - lst) * 1000),
                    )
                    # ---- 4. 解析校验 ----
                    valid = bool(ans) and ans.strip() != ""
                    rec.step(
                        "parse",
                        input_data={"raw_answer": usage.get("_raw")},
                        output_data={"answer": ans, "valid": valid},
                        ok=valid,
                        error=None if valid else "空答案",
                    )
                    if valid:
                        # 规范为选项文本答案（模型可能返回 "D" / "D. xxx"，转为选项原文抗乱序）
                        ans_norm = answerer.to_option_text_answer(ans, opts, qtype)
                        final_answer = ans_norm
                        answer_status = AnswerStatus.CANDIDATE.value
                        # ---- 5. 入库（每题都入库；LLM 答案作为候选）----
                        repo.upsert_question(qkey, title, repo.normalize(title), qtype, opts)
                        aid = repo.upsert_answer(
                            qkey, ans_norm, AnswerSource.LLM, AnswerStatus.CANDIDATE, confidence=0.5,
                            model=usage.get("model", llm_model), provider=llm_provider, request_id=request_id,
                        )
                        store_answer_id = aid
                        rec.step(
                            "store_write",
                            input_data={"qkey": qkey, "answer": ans},
                            output_data={"answer_id": aid, "status": "candidate"},
                        )
                    else:
                        error_msg = "大模型未给出有效答案"
                except Exception as le:
                    le_str = str(le)
                    if "401" in le_str or "authentication" in le_str.lower() or "unauthorized" in le_str.lower():
                        error_msg = "大模型鉴权失败(401)：请在设置页检查模型 API Key 或重新登录对应账户"
                    else:
                        # 截断过长错误，避免 OCS 提示框刷屏
                        error_msg = f"大模型调用失败: {le_str[:120]}"
                    rec.step("llm_response", output_data={}, ok=False, error=str(le),
                             latency_ms=int((time.perf_counter() - lst) * 1000))
            else:
                error_msg = "大模型已禁用且题库未命中"

    except Exception as e:  # 兜底：不向 OCS 抛 500
        error_msg = f"处理异常: {e}"
        rec.step("finalize", output_data={}, ok=False, error=str(e))

    latency_ms = int((time.perf_counter() - t0) * 1000)

    if final_answer is not None and str(final_answer).strip():
        final_answer = str(final_answer).strip()  # 保证一定是字符串，避免 OCS trim() TypeError
        if qtype == "judgement":
            from app.llm.answerer import normalize_judgement_answer

            nj = normalize_judgement_answer(final_answer, opts)
            if nj:
                final_answer = nj
            elif final_answer.upper() in ("A", "B"):
                # 极端兜底：判断题绝不返回 A/B 字母给 OCS
                final_answer = "对" if final_answer.upper() == "A" else "错"
        result = SearchResult(
            code=1, question=title, answer=final_answer, answer_status=answer_status,
            source=AnswerSource.STORE.value if store_hit else AnswerSource.LLM.value,
        )
    else:
        result = SearchResult(code=0, msg=error_msg or "未找到答案")

    rec.step(
        "finalize",
        output_data={"code": result.code, "answer": result.answer, "status": result.answer_status, "msg": result.msg},
        latency_ms=latency_ms,
    )

    log_request(
        request_id,
        title=title,
        type=qtype,
        options="\n".join(opts),
        images_count=len(images) or len(vision.extract_image_urls(title, opts)),
        store_hit=store_hit,
        store_answer_id=store_answer_id,
        trust_mode=trust_mode,
        llm_provider=llm_provider,
        llm_model=llm_model,
        final_answer=final_answer,
        answer_status=answer_status,
        latency_ms=latency_ms,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        error=error_msg,
    )
    # 把 request_id 附到结果上供调试
    result_req = result
    setattr(result_req, "request_id", request_id)
    return result_req
