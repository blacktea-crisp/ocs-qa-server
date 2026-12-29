"""零第三方依赖的测试运行器（标准库 unittest）。

本机网络受限无法 pip 安装 pytest，故提供本运行器作为实际验证手段；
tests/*.py 中的 pytest 版本作为标准参考保留。

运行：python tests/run_tests.py [-v]
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _fresh_db():
    """为每个测试重置到独立临时 DB（用全局 override，保证所有线程一致）。"""
    from app.store import db as dbmod

    dbfile = Path(tempfile.mkdtemp()) / "test.db"
    dbmod.set_db_override(str(dbfile))
    # 清掉当前线程可能缓存的旧连接
    if getattr(dbmod._local, "conn", None) is not None:
        try:
            dbmod._local.conn.close()
        except Exception:
            pass
    dbmod._local.conn = None
    dbmod.init_db()  # 通过 get_conn（走 override）建表
    return None


class BaseCase(unittest.TestCase):
    def setUp(self):
        _fresh_db()
        from app.config import get_settings

        self.s = get_settings()
        self._saved = {
            "admin_token": self.s.admin_token,
            "enable_llm": self.s.enable_llm,
            "enable_vision": self.s.enable_vision,
            "default_answer_trust": self.s.default_answer_trust,
            "similarity_threshold": self.s.similarity_threshold,
        }
        self.s.admin_token = ""
        self.s.enable_llm = True
        self.s.enable_vision = True
        self.s.default_answer_trust = "prefer_trusted"
        self.s.similarity_threshold = 0.75

        from fastapi.testclient import TestClient

        from app.main import app

        self.client = TestClient(app)

        # mock LLM
        self.llm_calls = []

        def fake_answer(title, qtype, options):
            self.llm_calls.append({"title": title, "type": qtype, "options": options})
            if "1+1" in title:
                ans = "2"
            elif qtype == "multiple":
                ans = "#".join(options[:2]) if options else ""
            elif qtype == "judgement":
                ans = "正确"
            elif qtype == "completion":
                ans = "H2O"
            else:
                ans = options[0] if options else "LLM答案"
            return ans, {"prompt_tokens": 10, "completion_tokens": 5, "model": "mock", "_prompt": title, "_raw": ans}

        self._p1 = mock.patch("app.llm.answerer.answer", fake_answer)
        self._p1.start()

        # mock vision
        self.vision_calls = []

        def fake_recognize(title, options, images=None):
            self.vision_calls.append({"title": title, "options": options, "images": images})
            return "图片识别内容", {"prompt_tokens": 20, "completion_tokens": 8, "model": "mock-vl"}, ["http://example.com/a.png"]

        self._p2 = mock.patch("app.llm.vision.recognize", fake_recognize)
        self._p2.start()

    def tearDown(self):
        self._p1.stop()
        self._p2.stop()
        for k, v in self._saved.items():
            setattr(self.s, k, v)
        from app.store import db as dbmod

        dbmod.set_db_override(None)
        if getattr(dbmod._local, "conn", None) is not None:
            try:
                dbmod._local.conn.close()
            except Exception:
                pass
        dbmod._local.conn = None


from app.store import repository as repo  # noqa: E402
from app.store.models import AnswerSource, AnswerStatus  # noqa: E402


class TestSearch(BaseCase):
    def _seed(self, title="1+1 等于多少？", qtype="single", opts=("1", "2", "3", "4"), ans="2"):
        o = list(opts)
        qk = repo.compute_qkey(title, o, qtype)
        repo.upsert_question(qk, title, repo.normalize(title), qtype, o)
        repo.upsert_answer(qk, ans, AnswerSource.STORE, AnswerStatus.TRUSTED, 1.0)
        return qk

    def test_health(self):
        self.assertEqual(self.client.get("/health").json()["status"], "ok")

    def test_get_hit(self):
        self._seed()
        r = self.client.get("/search", params={"title": "1+1 等于多少？", "type": "single", "options": "1\n2\n3\n4"})
        d = r.json()
        self.assertEqual(d["code"], 1)
        self.assertEqual(d["answer"], "2")
        self.assertEqual(d["source"], "store")
        self.assertEqual(self.llm_calls, [])

    def test_post_hit(self):
        self._seed()
        r = self.client.post("/search", json={"title": "1+1 等于多少？", "type": "single", "options": ["1", "2", "3", "4"]})
        self.assertEqual(r.json()["answer"], "2")

    def test_miss_uses_llm(self):
        r = self.client.get("/search", params={"title": "1+1 是多少", "type": "single", "options": "1\n2\n3\n4"})
        d = r.json()
        self.assertEqual(d["code"], 1)
        self.assertEqual(d["source"], "llm")
        self.assertEqual(d["answer_status"], "candidate")
        self.assertEqual(len(self.llm_calls), 1)

    def test_encoding(self):
        title = "下列关于 C++ 的#说法 正确的是？"
        r = self.client.get("/search", params={"title": title, "type": "single", "options": "A\nB"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.llm_calls[0]["title"], title)


class TestSameTitleDiffOptions(BaseCase):
    def test_independent(self):
        title = "以下哪个是正确的？"

        def fake1(t, qtype, options):
            return options[0], {"prompt_tokens": 1, "completion_tokens": 1, "model": "mock", "_raw": options[0]}

        with mock.patch("app.llm.answerer.answer", fake1):
            r1 = self.client.post("/search", json={"title": title, "type": "single", "options": ["选项甲", "选项乙"]})
        self.assertEqual(r1.json()["answer"], "选项甲")

        def fake2(t, qtype, options):
            return options[1], {"prompt_tokens": 1, "completion_tokens": 1, "model": "mock", "_raw": options[1]}

        with mock.patch("app.llm.answerer.answer", fake2):
            r2 = self.client.post("/search", json={"title": title, "type": "single", "options": ["苹果", "香蕉"]})
        self.assertEqual(r2.json()["answer"], "香蕉")

        k1 = repo.compute_qkey(title, ["选项甲", "选项乙"], "single")
        k2 = repo.compute_qkey(title, ["苹果", "香蕉"], "single")
        self.assertNotEqual(k1, k2)
        self.assertIsNotNone(repo.get_question(k1))
        self.assertIsNotNone(repo.get_question(k2))
        self.assertEqual(repo.resolve_for_trust(k1, "prefer_trusted").answer, "选项甲")
        self.assertEqual(repo.resolve_for_trust(k2, "prefer_trusted").answer, "香蕉")

    def test_option_order_insensitive(self):
        k1 = repo.compute_qkey("题目", ["A选项", "B选项"], "single")
        k2 = repo.compute_qkey("题目", ["B选项", "A选项"], "single")
        self.assertEqual(k1, k2)


class TestLLM(BaseCase):
    def test_multiple_hash(self):
        r = self.client.post("/search", json={"title": "以下哪些是编程语言？", "type": "multiple", "options": "Python\nJava\nHTML\nCSS"})
        self.assertIn("#", r.json()["answer"])
        qk = repo.compute_qkey("以下哪些是编程语言？", ["Python", "Java", "HTML", "CSS"], "multiple")
        self.assertEqual(repo.list_answers(qk)[0].status.value, "candidate")

    def test_judgement(self):
        r = self.client.post("/search", json={"title": "天是蓝的吗", "type": "judgement", "options": ["正确", "错误"]})
        self.assertIn(r.json()["answer"], ("对", "错"))

    def test_completion(self):
        r = self.client.post("/search", json={"title": "水的化学式", "type": "completion", "options": []})
        self.assertEqual(r.json()["code"], 1)

    def test_trusted_only_blocks(self):
        title = "只信可信题"
        self.client.post("/search", json={"title": title, "type": "single", "options": ["A", "B"], "answer_trust": "trusted_only"})
        qk = repo.compute_qkey(title, ["A", "B"], "single")
        self.assertIsNone(repo.resolve_for_trust(qk, "trusted_only"))

    def test_prefer_trusted_candidate(self):
        title = "优先可信题"
        self.client.post("/search", json={"title": title, "type": "single", "options": ["甲", "乙"], "answer_trust": "prefer_trusted"})
        qk = repo.compute_qkey(title, ["甲", "乙"], "single")
        self.assertEqual(repo.resolve_for_trust(qk, "prefer_trusted").status.value, "candidate")

    def test_allow_candidate(self):
        title = "允许候选题"
        self.client.post("/search", json={"title": title, "type": "single", "options": ["X", "Y"], "answer_trust": "allow_candidate"})
        qk = repo.compute_qkey(title, ["X", "Y"], "single")
        self.assertIsNotNone(repo.resolve_for_trust(qk, "allow_candidate"))


class TestVision(BaseCase):
    def test_triggered(self):
        r = self.client.post("/search", json={"title": "请看图片 http://example.com/q.png", "type": "single", "options": ["A", "B"]})
        self.assertEqual(r.json()["code"], 1)
        self.assertEqual(len(self.vision_calls), 1)

    def test_not_triggered(self):
        r = self.client.post("/search", json={"title": "纯文字题目", "type": "single", "options": ["A", "B"]})
        self.assertEqual(r.json()["code"], 1)
        self.assertEqual(len(self.vision_calls), 0)

    def test_failure_degrades(self):
        def boom(title, options, images=None):
            raise RuntimeError("识图服务不可用")

        with mock.patch("app.llm.vision.recognize", boom):
            r = self.client.post("/search", json={"title": "图片题 http://example.com/x.jpg", "type": "single", "options": ["A", "B"]})
        self.assertEqual(r.json()["code"], 1)


class TestLogging(BaseCase):
    def test_two_layers(self):
        r = self.client.post("/search", json={"title": "记录测试题", "type": "single", "options": ["A", "B"]})
        rid = r.json()["request_id"]
        self.assertTrue(rid)
        log = self.client.get(f"/api/admin/logs/{rid}").json()
        self.assertEqual(log["title"], "记录测试题")
        self.assertTrue(log["final_answer"])
        steps = log["steps"]
        self.assertGreaterEqual(len(steps), 5)
        stages = [s["stage"] for s in steps]
        for st in ["receive", "normalize", "store_lookup", "finalize"]:
            self.assertIn(st, stages)
        seqs = [s["seq"] for s in steps]
        self.assertEqual(seqs, sorted(seqs))

    def test_llm_steps(self):
        r = self.client.post("/search", json={"title": "LLM记录题", "type": "single", "options": ["A", "B"]})
        rid = r.json()["request_id"]
        stages = [s["stage"] for s in self.client.get(f"/api/admin/logs/{rid}").json()["steps"]]
        self.assertIn("llm_request", stages)
        self.assertIn("llm_response", stages)
        self.assertIn("store_write", stages)

    def test_store_hit_logged(self):
        title, opts = "命中日志题", ["1", "2"]
        qk = repo.compute_qkey(title, opts, "single")
        repo.upsert_question(qk, title, repo.normalize(title), "single", opts)
        repo.upsert_answer(qk, "1", AnswerSource.STORE, AnswerStatus.TRUSTED, 1.0)
        rid = self.client.post("/search", json={"title": title, "type": "single", "options": opts}).json()["request_id"]
        self.assertEqual(self.client.get(f"/api/admin/logs/{rid}").json()["store_hit"], 1)


class TestAnswerVerify(BaseCase):
    def test_promote(self):
        title = "转正题"
        self.client.post("/search", json={"title": title, "type": "single", "options": ["A", "B"]})
        qk = repo.compute_qkey(title, ["A", "B"], "single")
        aid = repo.list_answers(qk)[0].id
        r = self.client.post(f"/api/admin/answers/{aid}/promote")
        self.assertEqual(r.json()["status"], "trusted")
        self.assertEqual(repo.get_answer(aid).status.value, "trusted")

    def test_demote(self):
        title = "降级题"
        self.client.post("/search", json={"title": title, "type": "single", "options": ["A", "B"]})
        qk = repo.compute_qkey(title, ["A", "B"], "single")
        aid = repo.list_answers(qk)[0].id
        self.client.post(f"/api/admin/answers/{aid}/promote")
        self.client.post(f"/api/admin/answers/{aid}/demote")
        self.assertEqual(repo.get_answer(aid).status.value, "candidate")

    def test_conflict(self):
        qk = repo.compute_qkey("冲突题", ["A", "B"], "single")
        repo.upsert_question(qk, "冲突题", repo.normalize("冲突题"), "single", ["A", "B"])
        repo.upsert_answer(qk, "A", AnswerSource.STORE, AnswerStatus.TRUSTED, 1.0)
        repo.upsert_answer(qk, "B", AnswerSource.LLM, AnswerStatus.TRUSTED, 0.6)
        statuses = [a.status.value for a in repo.list_answers(qk)]
        self.assertIn("conflict", statuses)


class TestAdminAPI(BaseCase):
    def test_auth(self):
        self.s.admin_token = "secret123"
        self.assertEqual(self.client.get("/api/admin/dashboard").status_code, 401)
        self.assertEqual(self.client.get("/api/admin/dashboard", headers={"X-Admin-Token": "secret123"}).status_code, 200)

    def test_dashboard(self):
        self.client.post("/search", json={"title": "dashboard题", "type": "single", "options": ["A", "B"]})
        d = self.client.get("/api/admin/dashboard").json()
        self.assertGreaterEqual(d["total_requests"], 1)
        self.assertIn("hit_rate", d)
        self.assertIn("questions_total", d)

    def test_questions_crud(self):
        self.client.post("/search", json={"title": "CRUD题", "type": "single", "options": ["A", "B"]})
        items = self.client.get("/api/admin/questions").json()["items"]
        self.assertGreaterEqual(len(items), 1)
        qk = items[0]["qkey"]
        self.assertTrue(self.client.delete(f"/api/admin/questions/{qk}").json()["ok"])

    def test_settings(self):
        r = self.client.put("/api/admin/settings", json={"default_answer_trust": "allow_candidate"})
        self.assertTrue(r.json()["ok"])
        g = self.client.get("/api/admin/settings").json()
        self.assertEqual(g["effective"]["default_answer_trust"], "allow_candidate")


class TestProfiles(BaseCase):
    def test_crud_and_activate(self):
        r = self.client.post("/api/admin/llm/profiles", json={
            "name": "OpenAI", "provider": "openai", "base_url": "https://api.openai.com/v1",
            "api_key": "sk-test", "model": "gpt-4o", "vision_model": "gpt-4o", "activate": True})
        pid = r.json()["id"]
        items = self.client.get("/api/admin/llm/profiles").json()["items"]
        self.assertTrue(any(i["id"] == pid for i in items))
        self.assertNotIn("api_key", items[0])
        self.assertTrue(any(i["is_active"] == 1 for i in items))
        from app.config import effective_llm
        eff = effective_llm()
        self.assertEqual(eff["model"], "gpt-4o")
        self.assertEqual(eff["base_url"], "https://api.openai.com/v1")
        self.assertEqual(eff["profile"], "OpenAI")
        r2 = self.client.post("/api/admin/llm/profiles", json={
            "name": "Local", "provider": "ollama", "base_url": "http://127.0.0.1:11434/v1",
            "api_key": "ollama", "model": "qwen2.5:7b", "vision_model": "qwen2.5vl:7b"})
        pid2 = r2.json()["id"]
        self.client.post(f"/api/admin/llm/profiles/{pid2}/activate")
        self.assertEqual(effective_llm()["model"], "qwen2.5:7b")
        self.client.put(f"/api/admin/llm/profiles/{pid2}", json={"model": "llama3"})
        self.assertEqual(effective_llm()["model"], "llama3")
        self.assertTrue(self.client.delete(f"/api/admin/llm/profiles/{pid2}").json()["ok"])

    def test_empty_key_preserved(self):
        r = self.client.post("/api/admin/llm/profiles", json={"name": "P1", "base_url": "x", "api_key": "sk-abc", "model": "m"})
        pid = r.json()["id"]
        self.client.put(f"/api/admin/llm/profiles/{pid}", json={"api_key": "", "model": "m2"})
        from app.store import repository as repo
        self.assertEqual(repo.get_profile(pid)["api_key"], "sk-abc")


class TestLLMEndpoints(BaseCase):
    def test_test_connection_mock(self):
        with mock.patch("app.llm.client.test_connection", lambda cfg=None: {"ok": True, "model": "x", "latency_ms": 5, "reply": "OK"}):
            r = self.client.post("/api/admin/llm/test", json={})
            self.assertTrue(r.json()["ok"])

    def test_list_models_mock(self):
        with mock.patch("app.llm.client.list_models", lambda cfg=None: {"ok": True, "models": ["m1", "m2"]}):
            r = self.client.get("/api/admin/llm/models")
            self.assertEqual(r.json()["models"], ["m1", "m2"])


class TestExportAndDetail(BaseCase):
    def _seed_q(self):
        from app.store import repository as repo
        from app.store.models import AnswerSource, AnswerStatus
        qk = repo.compute_qkey("导出题", ["A", "B", "C"], "multiple")
        repo.upsert_question(qk, "导出题", repo.normalize("导出题"), "multiple", ["A", "B", "C"])
        repo.upsert_answer(qk, "A#C", AnswerSource.STORE, AnswerStatus.TRUSTED, 1.0)
        return qk

    def test_export_csv_json_xlsx(self):
        self._seed_q()
        for fmt in ("csv", "json", "xlsx"):
            r = self.client.get(f"/api/admin/export?format={fmt}&include_candidates=true")
            self.assertEqual(r.status_code, 200, fmt)
            self.assertGreater(len(r.content), 0)
        r = self.client.get("/api/admin/export?format=json")
        import json as _json
        data = _json.loads(r.content)
        self.assertTrue(any(d["question"] == "导出题" for d in data))

    def test_question_detail(self):
        qk = self._seed_q()
        r = self.client.get(f"/api/admin/questions/{qk}/detail")
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertEqual(d["question_raw"], "导出题")
        self.assertEqual(len(d["options"]), 3)
        self.assertGreaterEqual(len(d["answers"]), 1)
        self.assertEqual(len(d["options_structured"]), 3)

    def test_answer_json_structured(self):
        qk = self._seed_q()
        from app.store import repository as repo
        a = repo.list_answers(qk)[0]
        self.assertEqual(a.answer_json.get("option_ids"), ["A", "C"])


class TestLogsFilter(BaseCase):
    def test_filter_and_export(self):
        self.client.post("/search", json={"title": "日志题A", "type": "single", "options": ["A", "B"]})
        r = self.client.get("/api/admin/logs?only_errors=true")
        self.assertEqual(r.status_code, 200)
        r2 = self.client.get("/api/admin/logs?q=日志题")
        self.assertGreaterEqual(len(r2.json()["items"]), 1)
        r3 = self.client.get("/api/admin/logs/export?format=csv")
        self.assertEqual(r3.status_code, 200)
        self.assertGreater(len(r3.content), 0)


class Test021Features(BaseCase):
    def test_ocs_config_v1_v2(self):
        for v in ("v1", "v2"):
            r = self.client.get(f"/api/admin/ocs-config?version={v}&host=1.2.3.4&port=9000")
            self.assertEqual(r.status_code, 200)
            d = r.json()
            self.assertTrue(d["ok"])
            self.assertEqual(d["version"], v)
            self.assertIn("text", d)
        # v2 含 images 字段
        d = self.client.get("/api/admin/ocs-config?version=v2").json()
        self.assertIn("${images}", str(d["config"]))

    def test_log_hit_answer_info(self):
        # seed 一条题，请求命中，检查日志 hit_answer
        from app.store import repository as repo
        from app.store.models import AnswerSource, AnswerStatus
        title, opts = "命中信息题", ["A", "B"]
        qk = repo.compute_qkey(title, opts, "single")
        repo.upsert_question(qk, title, repo.normalize(title), "single", opts)
        repo.upsert_answer(qk, "A", AnswerSource.STORE, AnswerStatus.TRUSTED, 1.0)
        rid = self.client.post("/search", json={"title": title, "type": "single", "options": opts}).json()["request_id"]
        log = self.client.get(f"/api/admin/logs/{rid}").json()
        self.assertIsNotNone(log.get("hit_answer"))
        self.assertEqual(log["hit_answer"]["answer"], "A")

    def test_vision_model_filter(self):
        from app.llm.client import is_vision_model
        self.assertTrue(is_vision_model("qwen2.5vl:7b"))
        self.assertTrue(is_vision_model("gpt-4o"))
        self.assertFalse(is_vision_model("qwen2.5:7b"))
        self.assertFalse(is_vision_model("llama3"))

    def test_db_user_version(self):
        import sqlite3
        # tmp_env 设置的库已迁移
        from app.store import db as dbmod
        conn = dbmod.get_conn()
        ver = conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertGreaterEqual(ver, 1)


class Test030Features(BaseCase):
    def test_submission_history_preserved(self):
        from app.store import repository as repo
        from app.store.models import AnswerSource, AnswerStatus
        title, opts = "保留原始提交题", ["A", "B"]
        qk = repo.compute_qkey(title, opts, "single")
        repo.upsert_question(qk, title, repo.normalize(title), "single", opts)
        # 同一答案提交两次 -> 主答案表仍只有一行，但提交历史有 2 条
        repo.upsert_answer(qk, "A", AnswerSource.LLM, AnswerStatus.CANDIDATE, model="m1", provider="p1")
        repo.upsert_answer(qk, "A", AnswerSource.LLM, AnswerStatus.CANDIDATE, model="m2", provider="p2")
        self.assertEqual(len(repo.list_answers(qk)), 1)
        subs = repo.list_submissions(qk)
        self.assertEqual(len(subs), 2)
        self.assertEqual(subs[0]["model"], "m2")  # 最新在前

    def test_multi_verify_consensus_and_split(self):
        from app.llm import verifier as vmod
        # 建 3 个档案
        ids = []
        for i in range(3):
            r = self.client.post("/api/admin/llm/profiles", json={
                "name": f"M{i}", "base_url": f"http://m{i}.test/v1", "api_key": "k",
                "model": f"model-{i}", "vision_model": f"model-{i}"})
            ids.append(r.json()["id"])

        # 场景1：两个模型答 A，一个答 B -> 共识 A（trusted）
        def fake_chat_a(msgs, cfg, timeout=40):
            ans = "B" if cfg["model"] == "model-2" else "A"
            return ans, {"model": cfg["model"]}

        with mock.patch.object(vmod, "chat_with_cfg", fake_chat_a):
            r = self.client.post("/api/admin/verify", json={"title": "核验题", "type": "single", "options": ["A", "B"], "profile_ids": ids}).json()
        self.assertTrue(r["consensus"])
        self.assertEqual(r["final_answer"], "A")

        # 场景2：A / B / C 各一票 -> 分歧，不转 trusted，全部 conflict
        def fake_chat_split(msgs, cfg, timeout=40):
            mapping = {"model-0": "甲", "model-1": "乙", "model-2": "丙"}
            return mapping[cfg["model"]], {"model": cfg["model"]}

        with mock.patch.object(vmod, "chat_with_cfg", fake_chat_split):
            r2 = self.client.post("/api/admin/verify", json={"title": "分歧题", "type": "single", "options": ["甲", "乙", "丙"], "profile_ids": ids}).json()
        self.assertFalse(r2["consensus"])
        from app.store import repository as repo
        qk = repo.compute_qkey("分歧题", ["甲", "乙", "丙"], "single")
        statuses = [a.status.value for a in repo.list_answers(qk)]
        self.assertTrue(all(s == "conflict" for s in statuses))

    def test_ingest_web_scrape_trusted(self):
        title = "网页采题测试题"
        opts = ["苹果", "香蕉"]
        # 先用大模型写一条候选错误答案（或直接调接口）
        self.client.post("/search", json={"title": title, "type": "single", "options": opts})
        # 采题入库：香蕉是正确答案 -> 采入即 trusted，并覆盖之前的 trusted（若有）
        r = self.client.post("/api/ingest", json={"title": title, "type": "single", "options": opts, "answer": "香蕉"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["results"][0]["ok"])
        # 再搜该题应命中采题可信答案（不走 LLM）
        r2 = self.client.post("/search", json={"title": title, "type": "single", "options": opts}).json()
        self.assertEqual(r2["answer"], "香蕉")
        self.assertEqual(r2["source"], "store")
        # 详情页有 submissions
        qk = r2 and r.json()["results"][0]["qkey"]
        d = self.client.get(f"/api/admin/questions/{qk}/detail").json()
        self.assertGreaterEqual(len(d["submissions"]), 1)

    def test_verify_settings_api(self):
        r = self.client.put("/api/admin/verify/settings", json={"enable_multi_verify": True, "verify_profile_ids": [1, 2]})
        self.assertTrue(r.json()["ok"])
        g = self.client.get("/api/admin/verify/settings").json()
        self.assertTrue(g["enable_multi_verify"])
        self.assertEqual(g["verify_profile_ids"], [1, 2])


class Test032Shuffle(BaseCase):
    def test_letter_to_text_and_shuffled_hit(self):
        # 采题：选项 苹果/香蕉/土豆/橙子，正确答案 BD
        r = self.client.post("/api/ingest", json={
            "title": "哪些是水果？", "type": "multiple",
            "options": ["A. 苹果", "B. 香蕉", "C. 土豆", "D. 橙子"],
            "answer": "B、D",
        })
        self.assertEqual(r.status_code, 200)
        # 库中存的答案应是 选项文本（香蕉#橙子），选项已去前缀
        d = self.client.get("/api/admin/answers?qkey=" + r.json()["results"][0]["qkey"]).json()
        ans = [a["answer"] for a in d["items"] if a["status"] == "trusted"][0]
        self.assertEqual(ans, "香蕉#橙子")

        # 乱序请求：选项顺序打乱，仍精确命中并返回文本
        shuffled = ["土豆", "橙子", "苹果", "香蕉"]
        r2 = self.client.post("/search", json={"title": "哪些是水果？", "type": "multiple", "options": shuffled}).json()
        self.assertEqual(r2["code"], 1)
        self.assertEqual(r2["answer"], "香蕉#橙子")
        self.assertEqual(r2["source"], "store")

    def test_letter_single_shuffle(self):
        r = self.client.post("/api/ingest", json={
            "title": "哪个是水果？", "type": "single",
            "options": ["苹果", "土豆"], "answer": "A",
        })
        self.assertEqual(r.status_code, 200)
        # 乱序后 ["土豆","苹果"] 仍返回 "苹果"
        r2 = self.client.post("/search", json={"title": "哪个是水果？", "type": "single", "options": ["土豆", "苹果"]}).json()
        self.assertEqual(r2["answer"], "苹果")

    def test_text_answer_not_touched(self):
        # 已是文本答案不应被改写
        r = self.client.post("/api/ingest", json={
            "title": "特殊题", "type": "single",
            "options": ["A", "B", "C"], "answer": "AB",  # 选项里本身叫 A/B，这里文本 "AB" 非单个字母；单选只匹配单字母
        })
        self.assertTrue(r.json()["results"][0]["ok"])


class Test033CacheFix(BaseCase):
    def test_qkey_ignores_option_label_prefix(self):
        from app.store import repository as repo
        k1 = repo.compute_qkey("哪些是水果？", ["A. 苹果", "B. 香蕉"], "multiple")
        k2 = repo.compute_qkey("哪些是水果？", ["香蕉", "苹果"], "multiple")  # 无前缀 + 乱序
        k3 = repo.compute_qkey("哪些是水果？", ["（B）香蕉", "A、苹果"], "multiple")
        self.assertEqual(k1, k2)
        self.assertEqual(k1, k3)

    def test_llm_letter_or_prefixed_answer_stored_as_text_and_cached(self):
        from unittest import mock as _m
        # 模拟模型返回带前缀文本 "D. 表现更加优异"
        def fake_ans(title, qtype, options):
            return "D. 表现更加优异", {"prompt_tokens": 1, "completion_tokens": 1, "model": "m", "_raw": "D. 表现更加优异"}

        opts = ["一样出色", "不如人意", "无法比较", "表现更加优异"]
        with _m.patch("app.llm.answerer.answer", fake_ans):
            r = self.client.post("/search", json={"title": "处理大量数据表现如何", "type": "single", "options": opts}).json()
        self.assertEqual(r["answer"], "表现更加优异")

        # 第二次请求：选项带 A. 前缀且乱序 -> 应直接命中题库（store_hit）
        r2 = self.client.post("/search", json={
            "title": "处理大量数据表现如何", "type": "single",
            "options": ["C. 无法比较", "A. 一样出色", "D. 表现更加优异", "B. 不如人意"],
        }).json()
        self.assertEqual(r2["source"], "store")
        self.assertEqual(r2["answer"], "表现更加优异")

    def test_legacy_qkey_letter_answer_migrated_on_lookup(self):
        # 手工构造 0.3.2 之前的旧 qkey（选项带前缀），且答案存的是字母 "C"
        from app.store import repository as repo
        from app.store.models import AnswerSource, AnswerStatus
        opts = ["A. 批归一化层", "B. 循环层", "C. 卷积层", "D. 最大池化层"]
        title = "FCN网络全连接层改成了什么"
        old_qk = repo.compute_legacy_qkey(title, opts, "single")
        repo.upsert_question(old_qk, title, repo.normalize(title), "single", opts)
        repo.upsert_answer(old_qk, "C", AnswerSource.LLM, AnswerStatus.CANDIDATE, 0.5, record_submission=False)

        # 这次选项不带 A. 前缀（与题库写入时不同） -> 仍应命中，并把字母 C 翻译为文本返回
        clean_opts = ["卷积层", "循环层", "最大池化层", "批归一化层"]  # 乱序：文本答案 C 原指 "卷积层"
        r = self.client.post("/search", json={"title": title, "type": "single", "options": clean_opts}).json()
        self.assertEqual(r["source"], "store")
        self.assertEqual(r["answer"], "卷积层")


class Test035Judgement(BaseCase):
    def test_judgement_letter_never_stored(self):
        from app.llm.answerer import normalize_judgement_answer
        self.assertEqual(normalize_judgement_answer("B", ["正确", "错误"]), "错")
        self.assertEqual(normalize_judgement_answer("A", ["正确", "错误"]), "对")
        self.assertEqual(normalize_judgement_answer("A", ["错误", "正确"]), "错")  # 选项乱序时按位置映射
        self.assertEqual(normalize_judgement_answer(True), "对")
        self.assertEqual(normalize_judgement_answer(False), "错")
        self.assertEqual(normalize_judgement_answer("不正确"), "错")
        self.assertEqual(normalize_judgement_answer("√"), "对")
        self.assertEqual(normalize_judgement_answer("×"), "错")

    def test_ingest_judgement_stores_dui_cuo(self):
        r = self.client.post("/api/ingest", json={
            "title": "梯度下降每次只用一个样本。( )", "type": "judgement",
            "options": ["正确", "错误"], "answer": "B",
        })
        self.assertTrue(r.json()["results"][0]["ok"])
        qk = r.json()["results"][0]["qkey"]
        d = self.client.get(f"/api/admin/answers?qkey={qk}").json()
        self.assertEqual(d["items"][0]["answer"], "错")
        # 搜索返回 "错"（字符串，在 OCS 否定词库中）
        r2 = self.client.post("/search", json={
            "title": "梯度下降每次只用一个样本。( )", "type": "judgement", "options": ["正确", "错误"],
        }).json()
        self.assertEqual(r2["answer"], "错")
        self.assertIsInstance(r2["answer"], str)

    def test_target_qkey_in_real_db(self):
        # 若当前默认库含用户上报的 qkey 则验证（单元测试使用临时库，这里直接测归一映射对应关系）
        from app.llm.answerer import normalize_judgement_answer
        self.assertEqual(normalize_judgement_answer("B", ["正确", "错误"]), "错")

    def test_llm_judgement_b_returns_cuo(self):
        from unittest import mock as _m
        with _m.patch("app.llm.answerer.answer", lambda t, q, o: ("B", {"prompt_tokens": 1, "completion_tokens": 1, "_raw": "B"})):
            r = self.client.post("/search", json={"title": "判断题测试B", "type": "judgement", "options": ["正确", "错误"]}).json()
        self.assertEqual(r["answer"], "错")


if __name__ == "__main__":
    verbosity = 2 if "-v" in sys.argv else 1
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=verbosity).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
