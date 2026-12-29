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
        low = text.lower()
        if any(w in low for w in ["正确", "对", "是", "true", "t", "yes", "√", "1"]):
            return "正确"
        if any(w in low for w in ["错误", "错", "否", "false", "f", "no", "×", "0", "不"]):
            return "错误"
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
    if not ans or qtype == "judgement" or not options:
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
