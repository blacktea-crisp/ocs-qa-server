"""题库仓储：qkey 计算、归一化、题目/答案 CRUD、检索、答案候选管理。"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone

from app.store.db import get_conn, infer_answer_json
from app.store.models import Answer, AnswerSource, AnswerStatus

# ---------- 归一化 ----------

_PUNCT = re.compile(r"[\s\u3000,，.。．、;；:：!！?？\"'“”‘’()（）\[\]【】<>《》#\-—_/\\|]+")


def normalize(text: str) -> str:
    """去标点/空格/全半角差异（简化版，与 ocsjs removeRedundant 思路一致）。"""
    if text is None:
        return ""
    # 全角转半角
    chars = []
    for ch in text:
        code = ord(ch)
        if code == 0x3000:
            code = 32
        elif 0xFF01 <= code <= 0xFF5E:
            code -= 0xFEE0
        chars.append(chr(code))
    s = "".join(chars).lower()
    s = _PUNCT.sub("", s)
    return s


# 只剥「明确的选项标号」：后跟标点分隔符（. 、 ) : ，）或括号包裹。
# 绝不剥字母后直接跟汉字/连字符的情况（保护 "A股"、"B超"、"C语言"、"K-均值"、"U-Net" 等正常术语）。
_OPT_LABEL_BRACKET = re.compile(r"^[（(【\[]\s*[A-Ha-h]\s*[)）】\]]\s*[.、:：]?\s*")
_OPT_LABEL_PUNCT = re.compile(r"^[A-Ha-h]\s*(?:[.、:：）)]|．)\s*")


def strip_option_label(text: str) -> str:
    s = str(text or "").strip()
    s = _OPT_LABEL_BRACKET.sub("", s)
    s = _OPT_LABEL_PUNCT.sub("", s)
    return s.strip()


def normalize_option(text: str) -> str:
    """选项归一化：先剥掉选项字母标号（A. / A、 / （A）），再 normalize。"""
    return normalize(strip_option_label(text))


def compute_qkey(question: str, options: list[str], qtype: str) -> str:
    """qkey = hash(归一化题干 + 归一化(去字母标号)选项排序 + 题型)。乱序/带不带 A. 前缀均得到同一 qkey。"""
    norm_q = normalize(question)
    norm_opts = sorted(normalize_option(o or "") for o in (options or []))
    payload = "\n".join([norm_q, "|".join(norm_opts), (qtype or "").strip().lower()])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_legacy_qkey(question: str, options: list[str], qtype: str) -> str:
    """0.3.2 及以前的旧 qkey 算法（不剥选项前缀），仅用于兼容读取老题库数据。"""
    norm_q = normalize(question)
    norm_opts = sorted(normalize(o or "") for o in (options or []))
    payload = "\n".join([norm_q, "|".join(norm_opts), (qtype or "").strip().lower()])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------- 题目 ----------

def upsert_question(qkey: str, question_raw: str, question_norm: str, qtype: str, options: list[str]) -> None:
    conn = get_conn()
    conn.execute(
        """INSERT INTO questions(qkey, question_raw, question_norm, type, options_json, created_at)
           VALUES(?,?,?,?,?,?)
           ON CONFLICT(qkey) DO UPDATE SET
             question_raw=excluded.question_raw,
             question_norm=excluded.question_norm,
             type=excluded.type,
             options_json=excluded.options_json""",
        (qkey, question_raw, question_norm, qtype, json.dumps(options, ensure_ascii=False), _now()),
    )
    # 同步 options 独立表（先清后插，保持与 options_json 一致）
    conn.execute("DELETE FROM options WHERE qkey=?", (qkey,))
    for i, o in enumerate(options or []):
        text = str(o)
        is_img = 1 if ("http://" in text or "https://" in text) and any(
            text.lower().endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".svg")
        ) else 0
        conn.execute(
            "INSERT INTO options(qkey,idx,content,is_image) VALUES(?,?,?,?)",
            (qkey, i, text, is_img),
        )
    conn.commit()


def get_question(qkey: str) -> dict | None:
    row = get_conn().execute("SELECT * FROM questions WHERE qkey=?", (qkey,)).fetchone()
    return dict(row) if row else None


def list_questions(limit: int = 100, offset: int = 0, q: str | None = None) -> list[dict]:
    conn = get_conn()
    if q:
        rows = conn.execute(
            "SELECT * FROM questions WHERE question_raw LIKE ? ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (f"%{q}%", limit, offset),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM questions ORDER BY created_at DESC LIMIT ? OFFSET ?", (limit, offset)
        ).fetchall()
    return [dict(r) for r in rows]


def count_questions() -> int:
    return get_conn().execute("SELECT COUNT(*) c FROM questions").fetchone()["c"]


def delete_question(qkey: str) -> None:
    conn = get_conn()
    conn.execute("DELETE FROM options WHERE qkey=?", (qkey,))
    conn.execute("DELETE FROM answers WHERE qkey=?", (qkey,))
    conn.execute("DELETE FROM questions WHERE qkey=?", (qkey,))
    conn.commit()


# ---------- 答案 ----------

def _row_to_answer(row) -> Answer:
    d = dict(row)
    cands = json.loads(d.get("candidates_json") or "[]")
    try:
        aj = json.loads(d.get("answer_json") or "{}")
    except Exception:
        aj = {}
    return Answer(
        id=d["id"], qkey=d["qkey"], answer=d["answer"],
        source=AnswerSource(d["source"]), status=AnswerStatus(d["status"]),
        confidence=d["confidence"], hit_count=d["hit_count"],
        verified_at=d["verified_at"], created_at=d["created_at"], candidates=cands,
        answer_json=aj,
    )


def list_answers(qkey: str) -> list[Answer]:
    rows = get_conn().execute("SELECT * FROM answers WHERE qkey=? ORDER BY confidence DESC", (qkey,)).fetchall()
    return [_row_to_answer(r) for r in rows]


def upsert_answer(
    qkey: str,
    answer: str,
    source: AnswerSource,
    status: AnswerStatus,
    confidence: float = 0.0,
    *,
    model: str = "",
    provider: str = "",
    request_id: str = "",
    latency_ms: int = 0,
    note: str = "",
    record_submission: bool = True,
) -> int:
    """写入答案。同 qkey + 同 answer 文本则合并更新主表；
    若 record_submission=True，无论合并与否都会向 answer_submissions 记一条原始提交（保留全部原始提交）。
    与已有 trusted 冲突时把新答案标记为 conflict（并存不覆盖）。"""
    conn = get_conn()
    # 取题型以生成结构化答案
    qrow = conn.execute("SELECT type FROM questions WHERE qkey=?", (qkey,)).fetchone()
    qtype = qrow["type"] if qrow else "unknown"
    aj = infer_answer_json(answer, qtype)
    aj_json = json.dumps(aj, ensure_ascii=False)

    existing = list_answers(qkey)
    # 已有相同 answer 文本
    same = next((a for a in existing if a.answer.strip() == (answer or "").strip()), None)
    if same:
        conn.execute(
            "UPDATE answers SET confidence=?, source=?, status=?, answer_json=? WHERE id=?",
            (max(confidence, same.confidence), source.value, status.value, aj_json, same.id),
        )
        conn.commit()
        if record_submission:
            add_submission(qkey, answer, source.value, provider, model, request_id, latency_ms, note)
        return same.id

    # 冲突检测：已有 trusted 且文本不同
    trusted_diff = [a for a in existing if a.status == AnswerStatus.TRUSTED and a.answer.strip() != (answer or "").strip()]
    if trusted_diff and status == AnswerStatus.TRUSTED:
        status = AnswerStatus.CONFLICT

    cur = conn.execute(
        """INSERT INTO answers(qkey, answer, source, status, confidence, hit_count, verified_at, candidates_json, answer_json, created_at)
           VALUES(?,?,?,?,?,0,NULL,'[]',?,?)""",
        (qkey, answer, source.value, status.value, confidence, aj_json, _now()),
    )
    aid = cur.lastrowid
    conn.commit()
    if record_submission:
        add_submission(qkey, answer, source.value, provider, model, request_id, latency_ms, note)
    return aid


# ---------- 原始提交历史（answer_submissions）----------

def add_submission(qkey: str, answer: str, source: str, provider: str = "", model: str = "",
                   request_id: str = "", latency_ms: int = 0, note: str = "") -> int:
    conn = get_conn()
    cur = conn.execute(
        """INSERT INTO answer_submissions(qkey, answer, source, provider, model, request_id, latency_ms, note, created_at)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (qkey, answer, source, provider or "", model or "", request_id or "", int(latency_ms or 0), note or "", _now()),
    )
    conn.commit()
    return cur.lastrowid


def list_submissions(qkey: str, limit: int = 200) -> list[dict]:
    rows = get_conn().execute(
        "SELECT * FROM answer_submissions WHERE qkey=? ORDER BY id DESC LIMIT ?",
        (qkey, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def set_trusted_exclusive(qkey: str, answer_id: int) -> None:
    """把指定答案设为唯一可信（同题其它 trusted 降为 candidate，避免冲突串答案）。用于采题正确答案入库。"""
    conn = get_conn()
    conn.execute(
        "UPDATE answers SET status='candidate', verified_at=NULL WHERE qkey=? AND id<>? AND status='trusted'",
        (qkey, answer_id),
    )
    conn.execute(
        "UPDATE answers SET status='trusted', verified_at=? WHERE id=?",
        (_now(), answer_id),
    )
    conn.commit()


def add_candidate(qkey: str, answer: str, source: AnswerSource, confidence: float = 0.0) -> None:
    """把一条答案作为候选追加到已有 answers 行（或新建 candidate 行），用于审计多候选。"""
    existing = list_answers(qkey)
    cand = {"answer": answer, "source": source.value, "confidence": confidence, "ts": _now()}
    if existing:
        primary = existing[0]
        cands = primary.candidates
        if not any(c.get("answer", "").strip() == (answer or "").strip() for c in cands):
            cands.append(cand)
            conn = get_conn()
            conn.execute("UPDATE answers SET candidates_json=? WHERE id=?", (json.dumps(cands, ensure_ascii=False), primary.id))
            conn.commit()
    # 若没有主行，由 upsert_answer 负责建行；此处不重复。


def get_answer(answer_id: int) -> Answer | None:
    row = get_conn().execute("SELECT * FROM answers WHERE id=?", (answer_id,)).fetchone()
    return _row_to_answer(row) if row else None


def promote_answer(answer_id: int) -> None:
    conn = get_conn()
    conn.execute("UPDATE answers SET status='trusted', verified_at=? WHERE id=?", (_now(), answer_id))
    conn.commit()


def demote_answer(answer_id: int) -> None:
    conn = get_conn()
    conn.execute("UPDATE answers SET status='candidate', verified_at=NULL WHERE id=?", (answer_id,))
    conn.commit()


def increment_hit(answer_id: int) -> None:
    conn = get_conn()
    conn.execute("UPDATE answers SET hit_count=hit_count+1 WHERE id=?", (answer_id,))
    conn.commit()


def resolve_for_trust(qkey: str, trust_mode: str) -> Answer | None:
    """按信任策略从题库为 qkey 选答案。"""
    answers = list_answers(qkey)
    if not answers:
        return None
    trusted = [a for a in answers if a.status == AnswerStatus.TRUSTED]
    if trust_mode == "trusted_only":
        return _best(trusted)
    if trust_mode == "prefer_trusted":
        return _best(trusted) or _best([a for a in answers if a.status == AnswerStatus.CANDIDATE])
    if trust_mode == "allow_candidate":
        return _best(trusted) or _best([a for a in answers if a.status in (AnswerStatus.CANDIDATE, AnswerStatus.CONFLICT)])
    return _best(trusted)


def _best(items: list[Answer]) -> Answer | None:
    if not items:
        return None
    return sorted(items, key=lambda a: (a.confidence, a.hit_count), reverse=True)[0]


# ---------- 相似检索（防串答案：必须选项集合吻合）----------

def find_similar(question: str, options: list[str], qtype: str, threshold: float) -> dict | None:
    """返回匹配的 question 行（含其答案）。相似阶段强制校验选项集合吻合，否则不命中。"""
    from difflib import SequenceMatcher

    qn = normalize(question)
    opt_set = sorted(normalize_option(o or "") for o in (options or []))
    if not qn:
        return None
    conn = get_conn()
    rows = conn.execute("SELECT * FROM questions").fetchall()
    best = None
    best_score = 0.0
    for r in rows:
        r_opts = sorted(normalize_option(o or "") for o in json.loads(r["options_json"]))
        # 选项集合不吻合直接跳过（防同题干不同选项串答案）
        if r_opts != opt_set:
            continue
        if (r["type"] or "").strip().lower() != (qtype or "").strip().lower():
            continue
        score = SequenceMatcher(None, qn, r["question_norm"]).ratio()
        if score > best_score:
            best_score = score
            best = dict(r)
    if best and best_score >= threshold:
        best["_score"] = best_score
        return best
    return None


def find_stored_answer(question: str, options: list[str], qtype: str, trust_mode: str, threshold: float = 0.75) -> tuple[str | None, Answer | None, bool]:
    """统一题库检索（兼容新旧 qkey 与老库数据）：
    返回 (命中的 qkey 或 None, 选中的答案或 None, 题干是否已存在于题库)。
    """
    qkey_new = compute_qkey(question, options, qtype)
    qkey_old = compute_legacy_qkey(question, options, qtype)

    # 1) 新 qkey
    q = get_question(qkey_new)
    if q:
        a = resolve_for_trust(qkey_new, trust_mode)
        if a:
            return qkey_new, a, True

    # 2) 旧 qkey（库是 0.3.2 以前写入时 qkey 计算未剥选项前缀）
    if qkey_old != qkey_new:
        q_old = get_question(qkey_old)
        if q_old:
            a = resolve_for_trust(qkey_old, trust_mode)
            if a:
                return qkey_old, a, True

    # 3) 相似检索（选项集合去前缀比对，防止带/不带 A. 前缀导致不命中）
    exists = bool(q) or (qkey_old != qkey_new and bool(get_question(qkey_old)))
    sim = find_similar(question, options, qtype, threshold)
    if sim is not None:
        a = resolve_for_trust(sim["qkey"], trust_mode)
        if a:
            return sim["qkey"], a, exists
    return (qkey_new if q else None), None, exists


# ---------- settings_kv ----------

def get_setting(key: str, default: str | None = None) -> str | None:
    row = get_conn().execute("SELECT value FROM settings_kv WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    conn = get_conn()
    conn.execute(
        "INSERT INTO settings_kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    conn.commit()


def all_settings() -> dict:
    rows = get_conn().execute("SELECT key,value FROM settings_kv").fetchall()
    return {r["key"]: r["value"] for r in rows}


# ---------- question_types ----------

def list_question_types() -> list[dict]:
    rows = get_conn().execute("SELECT code,name,answer_schema,enabled FROM question_types").fetchall()
    return [dict(r) for r in rows]


# ---------- options ----------

def get_options(qkey: str) -> list[dict]:
    rows = get_conn().execute(
        "SELECT idx,content,is_image FROM options WHERE qkey=? ORDER BY idx", (qkey,)
    ).fetchall()
    return [dict(r) for r in rows]


# ---------- llm_profiles（提供商配置档案）----------

_PROFILE_FIELDS = ("name", "provider", "base_url", "api_key", "model", "vision_model")


def list_profiles() -> list[dict]:
    rows = get_conn().execute(
        "SELECT id,name,provider,base_url,api_key,model,vision_model,is_active,created_at FROM llm_profiles ORDER BY id"
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["api_key_set"] = bool(d.get("api_key"))
        d.pop("api_key", None)  # 列表不回显明文
        out.append(d)
    return out


def get_profile(pid: int, with_key: bool = True) -> dict | None:
    row = get_conn().execute("SELECT * FROM llm_profiles WHERE id=?", (pid,)).fetchone()
    if not row:
        return None
    d = dict(row)
    if not with_key:
        d.pop("api_key", None)
    return d


def get_active_profile() -> dict | None:
    row = get_conn().execute("SELECT * FROM llm_profiles WHERE is_active=1 LIMIT 1").fetchone()
    return dict(row) if row else None


def create_profile(name: str, provider: str, base_url: str, api_key: str, model: str, vision_model: str) -> int:
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO llm_profiles(name,provider,base_url,api_key,model,vision_model,is_active,created_at) "
        "VALUES(?,?,?,?,?,?,0,?)",
        (name, provider, base_url, api_key, model, vision_model, _now()),
    )
    conn.commit()
    return cur.lastrowid


def update_profile(pid: int, fields: dict) -> None:
    sets, vals = [], []
    for k in _PROFILE_FIELDS:
        if k in fields and fields[k] is not None:
            # api_key 传空字符串->不覆盖（与前端"留空不改"一致）；其它字段允许空
            if k == "api_key" and fields[k] == "":
                continue
            sets.append(f"{k}=?")
            vals.append(fields[k])
    if not sets:
        return
    vals.append(pid)
    conn = get_conn()
    conn.execute(f"UPDATE llm_profiles SET {','.join(sets)} WHERE id=?", vals)
    conn.commit()


def delete_profile(pid: int) -> None:
    conn = get_conn()
    conn.execute("DELETE FROM llm_profiles WHERE id=?", (pid,))
    conn.commit()


def activate_profile(pid: int) -> None:
    conn = get_conn()
    conn.execute("UPDATE llm_profiles SET is_active=0")
    conn.execute("UPDATE llm_profiles SET is_active=1 WHERE id=?", (pid,))
    conn.commit()


# ---------- 导出 ----------

def export_rows(qtype: str | None = None, date_from: str | None = None, date_to: str | None = None,
                include_candidates: bool = False) -> list[dict]:
    """导出题目+选项+答案的扁平行。"""
    conn = get_conn()
    sql = "SELECT qkey, question_raw, question_norm, type, options_json, created_at FROM questions WHERE 1=1"
    params: list = []
    if qtype:
        sql += " AND type=?"
        params.append(qtype)
    if date_from:
        sql += " AND created_at>=?"
        params.append(date_from)
    if date_to:
        sql += " AND created_at<=?"
        params.append(date_to)
    sql += " ORDER BY created_at DESC"
    qrows = conn.execute(sql, params).fetchall()
    rows = []
    for q in qrows:
        opts = json.loads(q["options_json"] or "[]")
        answers = list_answers(q["qkey"])
        for a in answers:
            if not include_candidates and a.status == AnswerStatus.CANDIDATE:
                continue
            rows.append({
                "qkey": q["qkey"],
                "question": q["question_raw"],
                "type": q["type"],
                "options": " | ".join(str(o) for o in opts),
                "answer": a.answer,
                "answer_status": a.status.value,
                "source": a.source.value,
                "confidence": a.confidence,
                "hit_count": a.hit_count,
                "answer_json": json.dumps(a.answer_json, ensure_ascii=False),
                "created_at": q["created_at"],
            })
        if not answers:
            rows.append({
                "qkey": q["qkey"], "question": q["question_raw"], "type": q["type"],
                "options": " | ".join(str(o) for o in opts), "answer": "",
                "answer_status": "", "source": "", "confidence": 0, "hit_count": 0,
                "answer_json": "", "created_at": q["created_at"],
            })
    return rows
