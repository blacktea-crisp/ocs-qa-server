"""清洗题库中历史遗留的「字母答案」为选项文本（抗选项乱序）。

说明：
- 老数据（0.3.2 以前由大模型写入）的答案可能是 'C' 或 'C. xxx'，当选项乱序时字母会指错选项。
- 本脚本按【该题库记录自身 options_json 的顺序】把字母翻译为选项文本并更新到 answers.answer。
- 默认 --dry-run（只打印将修改的内容），加 --apply 才写库。
用法：
  python -m scripts.migrate_text_answers            # 预览
  python -m scripts.migrate_text_answers --apply    # 执行
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.llm.answerer import to_option_text_answer
from app.store import repository as repo
from app.store.db import get_conn, init_db


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="实际写库（默认仅预览）")
    args = ap.parse_args()

    init_db()
    conn = get_conn()
    rows = conn.execute(
        "SELECT a.id, a.qkey, a.answer, a.status, q.type, q.options_json "
        "FROM answers a JOIN questions q ON q.qkey = a.qkey"
    ).fetchall()

    to_update = []
    for r in rows:
        d = dict(r)
        try:
            opts = json.loads(d.get("options_json") or "[]")
        except Exception:
            opts = []
        if d["type"] == "judgement":
            from app.llm.answerer import normalize_judgement_answer

            new_ans = normalize_judgement_answer(d["answer"], opts)
            # 若返回空（说明不是对错词，可能是误判题型），保留原文不强行改
            if new_ans and new_ans != d["answer"]:
                to_update.append((d["id"], d["answer"], new_ans))
        else:
            new_ans = to_option_text_answer(d["answer"], opts, d["type"])
            if new_ans and new_ans.strip() != (d["answer"] or "").strip():
                to_update.append((d["id"], d["answer"], new_ans))

    print(f"扫描 {len(rows)} 条答案，需将字母/带前缀答案转为文本的共 {len(to_update)} 条：")
    for _id, old, new in to_update[:40]:
        print(f"  id={_id}: {old!r}  ->  {new!r}")
    if len(to_update) > 40:
        print(f"  ……（其余 {len(to_update) - 40} 条省略）")

    if not args.apply:
        print("\n当前为预览模式（未修改数据）。确认无误后加 --apply 执行。")
        return

    for _id, _old, new in to_update:
        qrow = conn.execute(
            "SELECT q.type FROM answers a JOIN questions q ON q.qkey=a.qkey WHERE a.id=?", (_id,)
        ).fetchone()
        aj = json.dumps(repo.infer_answer_json(new, qrow["type"]), ensure_ascii=False)
        conn.execute("UPDATE answers SET answer=?, answer_json=? WHERE id=?", (new, aj, _id))
    conn.commit()
    print(f"已写库更新 {len(to_update)} 条。")


if __name__ == "__main__":
    main()
