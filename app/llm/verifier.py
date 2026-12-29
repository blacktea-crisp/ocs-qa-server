"""多模型核验：并行调用勾选提供商档案的模型作答，投票比对。

规则：
- 多模型答案一致 / 严格多数（同一答案票数 >= 2 且超过其它任意项）→ 共识答案直接设为 trusted 可信。
- 分歧（无多数共识）→ 所有模型答案以 conflict（待复核冲突）状态保留多候选，不自动设为可信，由人工在详情页/网页选择。
- 每个模型的每次作答都会写入 answer_submissions 提交历史（保留原始提交）。
"""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import time

from app.llm import answerer
from app.llm.client import chat_with_cfg
from app.store import repository as repo
from app.store.models import AnswerSource, AnswerStatus, Answer as AnswerModel
from app.store.db import get_conn


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def _norm_answer(a: str) -> str:
    return repo.normalize(a)


def get_verify_profile_ids() -> list[int]:
    raw = repo.get_setting("verify_profile_ids", "[]")
    try:
        import json as _json

        ids = _json.loads(raw)
        return [int(x) for x in ids] if isinstance(ids, list) else []
    except Exception:
        return []


def is_multi_verify_enabled() -> bool:
    return (repo.get_setting("enable_multi_verify", "false") or "false").lower() == "true"


def get_verify_profiles(override_ids: list[int] | None = None) -> list[dict]:
    """取参与核验的完整档案（含 api_key）。"""
    ids = override_ids if override_ids is not None else get_verify_profile_ids()
    profiles = []
    if ids:
        for pid in ids:
            p = repo.get_profile(int(pid), with_key=True)
            if p:
                profiles.append(p)
    if not profiles and override_ids is None:
        # 未配置勾选时，回退取全部档案（若有）
        for p in repo.list_profiles():
            full = repo.get_profile(int(p["id"]), with_key=True)
            if full:
                profiles.append(full)
    return profiles


def _ask_one(profile: dict, title: str, qtype: str, options: list[str]) -> dict:
    t0 = time.perf_counter()
    name = profile.get("name", "")
    model = profile.get("model", "")
    try:
        prompt = answerer.build_prompt(title, qtype, options)
        msgs = [{"role": "system", "content": answerer.SYSTEM_PROMPT}, {"role": "user", "content": prompt}]
        from app.llm import ratelimit as _rl

        with _rl.acquire_slot():
            raw, usage = chat_with_cfg(msgs, {"base_url": profile["base_url"], "api_key": profile["api_key"], "model": model})
        ans = answerer.parse_answer(raw, qtype)
        lat = int((time.perf_counter() - t0) * 1000)
        ok = bool(ans)
        return {"profile_id": profile["id"], "name": name, "model": usage.get("model", model),
                "answer": ans, "ok": ok, "latency_ms": lat, "error": None if ok else "空答案"}
    except Exception as e:
        return {"profile_id": profile.get("id"), "name": name, "model": model,
                "answer": "", "ok": False, "latency_ms": int((time.perf_counter() - t0) * 1000), "error": str(e)[:200]}


def verify_question(title: str, qtype: str, options: list[str], profile_ids: list[int] | None = None) -> dict:
    """执行多模型核验并写入题库与提交历史。

    返回 {qkey, total_profiles, ok_count, consensus(bool), final_answer, consensus_source, votes[], tally{}}。
    """
    profiles = get_verify_profiles(profile_ids)
    qkey = repo.compute_qkey(title, options, qtype)
    repo.upsert_question(qkey, title, repo.normalize(title), qtype, options)

    votes: list[dict] = []
    if profiles:
        with ThreadPoolExecutor(max_workers=min(8, len(profiles))) as ex:
            futs = [ex.submit(_ask_one, p, title, qtype, options) for p in profiles]
            for f in as_completed(futs):
                try:
                    votes.append(f.result())
                except Exception as e:
                    votes.append({"ok": False, "error": str(e)[:200], "name": "", "model": "", "answer": ""})

    # 记录所有成功原始提交到提交历史（upsert_answer 的 candidate/conflict 会自动记）
    tally: dict[str, int] = Counter()
    groups: dict[str, list[dict]] = {}
    for v in votes:
        if v.get("ok") and v.get("answer"):
            key = _norm_answer(v["answer"])
            groups.setdefault(key, []).append(v)
            tally[key] += 1

    ok_votes = [v for v in votes if v.get("ok")]
    consensus = False
    final_answer = None
    consensus_source = "none"

    if tally:
        # 排序找最高票
        ranked = sorted(tally.items(), key=lambda kv: (-kv[1], kv[0]))
        top_key, top_n = ranked[0]
        runner_n = ranked[1][1] if len(ranked) > 1 else 0
        # 共识条件：全部一致（且参与>=1）或 严格多数（>=2 且多于次高）
        if (len(ranked) == 1) or (top_n >= 2 and top_n > runner_n):
            consensus = True
            # 取该组内首个答案文本（代表）
            final_answer = groups[top_key][0]["answer"]
            consensus_source = f"{top_n}/{len(ok_votes)}票一致"

    # 写入答案与提交历史
    for v in votes:
        if not (v.get("ok") and v.get("answer")):
            continue
        if consensus and _norm_answer(v["answer"]) == _norm_answer(final_answer):
            st = AnswerStatus.TRUSTED
            conf = min(1.0, 0.6 + 0.1 * tally[_norm_answer(final_answer)])
        elif consensus:
            # 共识之外的少数派答案：存候选，供查看
            st = AnswerStatus.CANDIDATE
            conf = 0.3
        else:
            # 分歧：标 conflict 待人工复核，不自动被返回
            st = AnswerStatus.CONFLICT
            conf = 0.4
        repo.upsert_answer(
            qkey, v["answer"], AnswerSource.LLM, st, conf,
            model=v.get("model", ""), provider=v.get("name", ""),
            note="多模型核验" + (f"（{consensus_source}）" if consensus else "（分歧待复核）"),
        )

    if consensus and final_answer:
        # 确保该答案 verified_at 置位（promote）
        for a in repo.list_answers(qkey):
            if a.status == AnswerStatus.TRUSTED and _norm_answer(a.answer) == _norm_answer(final_answer):
                repo.promote_answer(a.id)
                break

    # 失败投票也写入提交历史（answer 记为 "" 会导致非空约束冲突，故仅记成功的即可；失败已在 votes 返回）

    return {
        "qkey": qkey,
        "total_profiles": len(profiles),
        "ok_count": len(ok_votes),
        "consensus": consensus,
        "final_answer": final_answer,
        "consensus_source": consensus_source,
        "votes": votes,
        "tally": {final_answer_group(groups, k): n for k, n in tally.items()},
    }


def final_answer_group(groups: dict, key: str) -> str:
    return groups[key][0]["answer"] if groups.get(key) else key
