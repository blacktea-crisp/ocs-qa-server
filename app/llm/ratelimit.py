"""大模型请求并发控制（0.3.4）：
1. 全局并发上限（动态信号量）：限制同时在执行的 LLM / 视觉模型请求数（读 settings_kv llm_max_concurrency）。
2. 同题并发合并（single-flight）：同一题（按 qkey）同时到达多个请求时，只发起一次大模型调用，
   其余请求等待首个完成并复用其结果（若首请求成功且已入库则直接读题库可信/候选答案返回）。
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager

from app.store import repository as repo

_cond = threading.Condition()
_active = 0  # 当前正在执行的模型请求数


def get_max_concurrency() -> int:
    """读取并发上限：settings_kv(llm_max_concurrency) 优先，回退 .env，默认 2。<=0 表示不限。"""
    raw = repo.get_setting("llm_max_concurrency")
    if raw is None:
        from app.config import get_settings

        val = getattr(get_settings(), "llm_max_concurrency", 2)
        return int(val)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 2


@contextmanager
def acquire_slot(timeout: float = 60.0):
    """获取一个模型并发槽位（动态读取上限）。若超时未拿到仍放行（不阻塞死），防止极端堆积。"""
    global _active
    limit = get_max_concurrency()
    if limit <= 0:
        yield 1
        return
    deadline = time.time() + timeout
    with _cond:
        while _active >= limit:
            remaining = deadline - time.time()
            if remaining <= 0:
                break  # 超时放行兜底，避免完全卡死
            _cond.wait(min(remaining, 1.0))
        _active += 1
    try:
        yield 1
    finally:
        with _cond:
            _active -= 1
            _cond.notify_all()


def active_count() -> int:
    with _cond:
        return _active


# ---------- 同题并发合并（single-flight）----------

_flight_lock = threading.Lock()
_key_locks: dict[str, threading.Lock] = {}


class single_flight:
    """同 key 并发互斥：首请求持锁执行，其它同 key 请求在 with 处等待锁；轮到它们时主答案多半已入库命中。"""

    def __init__(self, key: str):
        self.key = key
        self.lock = None

    def __enter__(self):
        with _flight_lock:
            lk = _key_locks.get(self.key)
            if lk is None:
                lk = threading.Lock()
                _key_locks[self.key] = lk
        self.lock = lk
        lk.acquire()
        return True

    def __exit__(self, exc_type, exc, tb):
        if self.lock is not None:
            self.lock.release()
        return False
