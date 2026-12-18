"""
Checkpoint 租约与并发控制测试 ────────────────────────────────────

覆盖设计文档 §20.2（并发控制）和 §20.3（幂等）：
- acquire：无租约/过期可获取，活跃租约拒绝
- renew：只有持有者可续租
- release：只有持有者可释放
- recover：过期后可接管
- 乐观锁冲突处理
- 幂等键格式
"""

from __future__ import annotations

from typing import Any

from repoforge_core.runs.lease import (
    Lease,
    RunLeaseManager,
    idempotency_key,
)


class _FakeStore:
    """
    内存版租约存储，模拟数据库 + 乐观锁。

    save(version, data) 只有在 version == 当前 version 时才成功，
    成功后 version += 1。这复现了 §20.2 的乐观锁语义。
    """

    def __init__(self, owner: str | None = None, expires_at: float = 0.0) -> None:
        self.owner = owner
        self.expires_at = expires_at
        self.version = 1

    def load(self) -> dict[str, Any] | None:
        if self.owner is None:
            return {"owner": None, "expires_at": 0.0, "version": self.version}
        return {"owner": self.owner, "expires_at": self.expires_at, "version": self.version}

    def save(self, expected_version: int, data: dict[str, Any]) -> bool:
        if expected_version != self.version:
            return False  # 乐观锁冲突
        self.owner = data.get("owner")
        self.expires_at = data.get("expires_at", 0.0)
        self.version += 1
        return True


def _manager(store: _FakeStore, ttl: float = 60.0, now: float = 1000.0) -> RunLeaseManager:
    return RunLeaseManager(
        load=store.load,
        save=store.save,
        lease_ttl_seconds=ttl,
        now=lambda: now,
    )


# ═════════════════════════════════════════════════════════════════
# acquire（获取租约）
# ═════════════════════════════════════════════════════════════════


def test_acquire_when_free() -> None:
    store = _FakeStore(owner=None)
    mgr = _manager(store)
    result = mgr.acquire("worker-1")
    assert result.ok is True
    assert result.lease.owner == "worker-1"
    assert result.lease.expires_at == 1060.0  # 1000 + 60


def test_acquire_rejected_when_active_lease() -> None:
    store = _FakeStore(owner="worker-1", expires_at=2000.0)
    mgr = _manager(store, now=1000.0)
    result = mgr.acquire("worker-2")
    assert result.ok is False
    assert "worker-1" in (result.reason or "")


def test_acquire_succeeds_when_lease_expired() -> None:
    store = _FakeStore(owner="worker-1", expires_at=900.0)  # 已过期
    mgr = _manager(store, now=1000.0)
    result = mgr.acquire("worker-2")
    assert result.ok is True
    assert result.lease.owner == "worker-2"


# ═════════════════════════════════════════════════════════════════
# renew（续租）
# ═════════════════════════════════════════════════════════════════


def test_renew_by_owner() -> None:
    store = _FakeStore(owner="worker-1", expires_at=2000.0)
    mgr = _manager(store, now=1000.0)
    result = mgr.renew("worker-1")
    assert result.ok is True
    assert result.lease.expires_at == 1060.0


def test_renew_rejected_by_other() -> None:
    store = _FakeStore(owner="worker-1", expires_at=2000.0)
    mgr = _manager(store, now=1000.0)
    result = mgr.renew("worker-2")
    assert result.ok is False


# ═════════════════════════════════════════════════════════════════
# release（释放）
# ═════════════════════════════════════════════════════════════════


def test_release_by_owner() -> None:
    store = _FakeStore(owner="worker-1", expires_at=2000.0)
    mgr = _manager(store)
    result = mgr.release("worker-1")
    assert result.ok is True


def test_release_rejected_by_other() -> None:
    store = _FakeStore(owner="worker-1", expires_at=2000.0)
    mgr = _manager(store)
    result = mgr.release("worker-2")
    assert result.ok is False


def test_release_idempotent_when_free() -> None:
    store = _FakeStore(owner=None)
    mgr = _manager(store)
    result = mgr.release("worker-1")
    assert result.ok is True


# ═════════════════════════════════════════════════════════════════
# recover（接管过期租约）
# ═════════════════════════════════════════════════════════════════


def test_recover_when_expired() -> None:
    store = _FakeStore(owner="worker-1", expires_at=900.0)
    mgr = _manager(store, now=1000.0)
    result = mgr.recover("worker-2")
    assert result.ok is True
    assert result.lease.owner == "worker-2"


def test_recover_rejected_when_active() -> None:
    store = _FakeStore(owner="worker-1", expires_at=2000.0)
    mgr = _manager(store, now=1000.0)
    result = mgr.recover("worker-2")
    assert result.ok is False


# ═════════════════════════════════════════════════════════════════
# 乐观锁冲突
# ═════════════════════════════════════════════════════════════════


def test_optimistic_lock_conflict_on_acquire() -> None:
    """save 返回 False（version 已变）→ acquire 失败。"""
    store = _FakeStore(owner=None)
    store.version = 5  # 外部已更新

    # load 拿到 version=5，save(5, ...) 成功；这里模拟冲突：
    # 构造一个 save 永远失败的 manager
    def save_fail(v: int, data: dict[str, Any]) -> bool:
        return False

    mgr2 = RunLeaseManager(
        load=store.load, save=save_fail, lease_ttl_seconds=60, now=lambda: 1000.0
    )
    result = mgr2.acquire("worker-1")
    assert result.ok is False
    assert "乐观锁" in (result.reason or "")


# ═════════════════════════════════════════════════════════════════
# Lease 数据类 + 幂等键
# ═════════════════════════════════════════════════════════════════


def test_lease_is_expired() -> None:
    lease = Lease(owner="w", expires_at=1000.0, version=1)
    assert lease.is_expired(now=1000.0) is True
    assert lease.is_expired(now=999.0) is False


def test_idempotency_key_format() -> None:
    assert idempotency_key("run_1", "step_4", "call_1") == "run_1:step_4:call_1"
