"""文本答题：构造提示词、调用 LLM、解析与校验；多选答案用 # 连接。"""
from __future__ import annotations

import re

from app.llm.client import chat

TYPE_CN = {
    "single": "单选题",
    "multiple": "多选题",
    "judgement": "判断题",
    "completion": "填空题",
    "unknown": "题目",
}

SYSTEM_PROMPT = (
    "你是一个严谨的网课题库答题助手。根据用户提供的题目、题型与选项，给出正确答案。"
    "只输出答案本身，不要解释。规则："
    "单选题只输出一个选项内容（与原选项文字一致，或一个字母）；"
    "多选题输出所有正确选项内容，用 # 连接（例如 选项A#选项C）；"
    "判断题输出 正确 或 错误；"
    "填空题输出要填入的内容，多个空用 # 连接。"
)


def build_prompt(title: str, qtype: str, options: list[str]) -> str:
    type_cn = TYPE_CN.get((qtype or "").lower(), "题目")
    lines = [f"题型：{type_cn}", f"题目：{title}"]
    if options:
        lines.append("选项：")
        for i, o in enumerate(options):
            lines.append(f"  {chr(65 + i)}. {o}")
    return "\n".join(lines)


def parse_answer(raw: str, qtype: str) -> str:
    """把模型原始输出清洗成规范答案。"""
    text = (raw or "").strip()
    # 去掉常见前缀/引号
    text = re.sub(r"^(答案[:：]?\s*)", "", text)
    text = text.strip().strip('"\'“”‘’')
    if (qtype or "").lower() == "judgement":
        res = normalize_judgement_answer(text)
        if res:
            return res
    if (qtype or "").lower() == "multiple":
        # 若已是数组形式则重新用 # 连接
        if text.startswith("[") and text.endswith("]"):
            import json as _json

            try:
                arr = _json.loads(text)
                if isinstance(arr, list):
                    return "#".join(str(x).strip() for x in arr if str(x).strip())
            except Exception:
                pass
    return text


def answer(title: str, qtype: str, options: list[str]) -> tuple[str, dict]:
    """返回 (清洗后的答案, usage)。"""
    prompt = build_prompt(title, qtype, options)
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": prompt},
    ]
    raw, usage = chat(messages)
    return parse_answer(raw, qtype), {**usage, "_prompt": prompt, "_raw": raw}


def to_option_text_answer(answer: str, options: list[str], qtype: str) -> str:
    """把模型给出的字母答案（'D' / 'BD' / 'D. 文本'）规范为选项原文（多选用 # 连接）。

    目的：确保入库存储的是选项文本而非字母，抗选项乱序，也保证 OCS 缓存存文本。
    """
    from app.store.repository import strip_option_label, normalize_option

    ans = (answer or "").strip()
    if qtype == "judgement":
        return normalize_judgement_answer(ans, options) or ans
    if not ans or not options:
        return ans

    clean_opts = []
    for o in options:
        stripped = strip_option_label(o)
        if stripped and stripped not in clean_opts:
            clean_opts.append(stripped)
    if not clean_opts:
        return ans

    def find_opt_by_letter(token: str) -> str | None:
        t = token.strip().upper()
        if len(t) == 1 and "A" <= t <= "Z":
            idx = ord(t) - 65
            if 0 <= idx < len(options):
                return strip_option_label(options[idx])
        return None

    # 1) 字母 # 分隔
    if re.fullmatch(r"[A-Za-z](\s*#\s*[A-Za-z])+", ans):
        parts = [find_opt_by_letter(p) or p.strip() for p in ans.split("#")]
        return "#".join(parts)
    # 2) 多选连写字母（如 BD / AC，且不是完整选项原文）
    if qtype == "multiple" and re.fullmatch(r"[A-Za-z]{2,8}", ans):
        if normalize_option(ans) not in [normalize_option(o) for o in clean_opts]:
            parts = [find_opt_by_letter(ch) for ch in ans]
            if all(parts):
                return "#".join(parts)
    # 3) 单个字母
    single_map = find_opt_by_letter(ans)
    if single_map is not None:
        return single_map

    # 4) 多段答案（# 分隔），逐段把纯字母或 "C. xxx" 转成选项原文
    if "#" in ans:
        segs = [s.strip() for s in ans.split("#") if s.strip()]
        out = []
        for seg in segs:
            m = find_opt_by_letter(seg)
            if m:
                out.append(m)
                continue
            seg_clean = strip_option_label(seg)
            # 若 seg_clean 是某个选项的子集/近似，直接取选项原文
            matched = next((o for o in clean_opts if normalize_option(o) == normalize_option(seg_clean)), None)
            out.append(matched or seg_clean)
        return "#".join(out) if out else ans

    # 5) 单段文本带前缀（如 "C. DistBelied"）→ 匹配到对应选项原文
    seg_clean = strip_option_label(ans)
    if not seg_clean:
        return ans
    exact = next((o for o in clean_opts if normalize_option(o) == normalize_option(seg_clean)), None)
    return exact or seg_clean


# OCS 判断题词库完全匹配的词（只输出 "对"/"错" 两个词，绝对稳定）
_POS_WORDS = ["是", "对", "正确", "确定", "√", "对的", "是的", "正确的", "true", "t", "yes", "1"]
_NEG_WORDS = ["非", "否", "错", "错误", "×", "x", "错的", "不对", "不正确的", "不正确", "不是", "不是的", "false", "f", "no", "0"]


def normalize_judgement_answer(raw: str | bool | int, options: list[str] | None = None) -> str:
    """把任意形式的判断题答案规范为 "对" 或 "错"（OCS 判断题词库完全匹配）。

    - 布尔 True/False、1/0、√/×、true/false、是/否、正确/错误 → 对/错
    - 字母 A/B（或 A. xxx / B. xxx）：若给的是 options，则映射到该位置的选项文本再判对错；
      若未给 options，仅按 A->对 B->错 兜底；明确非对错选项文本（说明本不是判断题）原样返回 None。
    - 带解析的长句（如 "对，因为…"）：包含明确正/反关键词的提取核心词。
    """
    # 布尔与数字
    if raw is True:
        return "对"
    if raw is False:
        return "错"
    s = str(raw or "").strip()
    if not s:
        return "错"

    # 若给了选项，且 A/B 落在选项内 -> 用选项原文判定
    s_letter = s.upper()
    if re.fullmatch(r"[A-B]", s_letter) or re.match(r"^[A-B][.、:：]\s*", s, re.I):
        letter = s_letter[0]
        opts = options or []
        # 去掉选项前缀
        from app.store.repository import strip_option_label

        clean_opts = [strip_option_label(o) for o in opts]
        if len(clean_opts) >= 2 and (letter == "A" or len(clean_opts) >= 2):
            idx = 0 if letter == "A" else 1
            if idx < len(clean_opts):
                mapped = clean_opts[idx]
                res = _text_to_judgement(mapped)
                if res:
                    return res
                # 映射出的选项不是对错词 -> 说明根本不是判断题
                return ""

        # 未给 options 时 A/B 兜底（仅纯字母或带标点的字母）
        if re.fullmatch(r"[A-B](?:[.、:：].*)?", s_letter):
            return "对" if letter == "A" else "错"

    res = _text_to_judgement(s)
    if res:
        return res
    # 长句兜底：包含明确否定短语则判错，否则含肯定词判对（严格限制短句，防止解析长句误判）
    short = s[:12]
    if any(w in short for w in ["错误", "不对", "不正确", "否", "错", "×", "非"]):
        return "错"
    if any(w in short for w in ["正确", "对", "是", "√"]):
        return "对"
    return ""


def _text_to_judgement(text: str) -> str:
    from app.store.db import split_answer_text

    # 精确词匹配（去标点、小写，与 OCS clearString 一致）
    import re as _re

    cleaned = _re.sub(r"[\s\u3000,，.。．、;；:：!！?？\"'“”‘’()（）\[\]【】]+", "", str(text or "")).lower()
    if not cleaned:
        return ""
    for w in _NEG_WORDS:
        if cleaned == w:
            return "错"
    for w in _POS_WORDS:
        if cleaned == w:
            return "对"
    # 也支持形如 "对(正确)" 等常见简单变体
    if cleaned in ("正确选项", "选对", "选正确"):
        return "对"
    if cleaned in ("错误选项", "选错", "选错误"):
        return "错"
    return ""
