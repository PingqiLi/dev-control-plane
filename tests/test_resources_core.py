"""Registered resource authority, physical contention and durable fences."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import shlex

import pytest

from dcp.core import (
    CapacityError, ConflictError, NotFoundError, ProjectRegistry, ProjectSpec, ResourceConflictError,
    ResourceCoordinator, StaleClaimError, StateDB, TaskBoard, TaskSpec, ValidationError,
    validate_resources_config,
)
from dcp.core import resources


def declaration(physical="device", guarantee="fenced"):
    return dict(physical_id=physical, guarantee=guarantee, default_mode="exclusive",
                default_ttl_seconds=120, description="Shared device", verify_hint="Inspect the active lease")


@pytest.fixture
def coordinator(tmp_path):
    db = StateDB(tmp_path / "state.db")
    board = TaskBoard(db)
    specs = []
    for pid, key in (("one", "first"), ("two", "second")):
        config = {"resources": {key: declaration(), "other": declaration("isolated", "advisory")}}
        spec = ProjectSpec(pid, "local", "localhost", pid, f"org/{pid}", "main", "generic.v1", config)
        ProjectRegistry(db).register(spec)
        specs.append(spec)
        for task in ("a", "b", "c"):
            board.add_task(pid, TaskSpec(task_id=task, title=task), now=90)
            if task != "c":
                board.claim_task(pid, task, owner_thread=f"worker-{task}", harness="local", lease_seconds=500, now=95)
    return ResourceCoordinator(db), board, *specs


@pytest.mark.parametrize("config", [
    [], None, {"a": {}}, {"a": declaration("")}, {"a": declaration(guarantee="invalid")},
    {"a": dict(declaration(), default_mode="invalid")}, {"a": dict(declaration(), default_ttl_seconds=59)},
    {"a": dict(declaration(), default_ttl_seconds=86401)}, {"a": dict(declaration(), description=True)},
    {"a": dict(declaration(), verify_hint=["cmd"])}, {"a": dict(declaration(), extra="field")},
    {str(i): declaration() for i in range(65)},
])
def test_invalid_resource_declaration(config):
    with pytest.raises(ValidationError):
        validate_resources_config(config)


def test_authority_and_claim_boundary(coordinator):
    service, _, one, _ = coordinator
    fake = replace(one, config={"resources": {"invented": declaration()}})
    with pytest.raises(NotFoundError):
        service.acquire(fake, "invented", task_id="a", now=100)
    with pytest.raises(NotFoundError):
        service.acquire(one, "first", task_id="missing", now=100)
    with pytest.raises(ConflictError):
        service.acquire(one, "first", task_id="c", now=100)
    with pytest.raises(ConflictError):
        service.acquire(one, "first", task_id="a", now=595)
    for args in (dict(ttl_seconds=-5), dict(mode="invalid"), dict(ttl_seconds=True)):
        with pytest.raises(ValidationError):
            service.acquire(one, "first", task_id="a", now=100, **args)
    assert validate_resources_config(one.config["resources"]) == one.config["resources"]


def test_cross_project_shared_holders_and_exclusive_upgrade(coordinator):
    service, _, one, two = coordinator
    first = service.acquire(one, "first", task_id="a", mode="shared", now=100, reason="testing")
    second = service.acquire(two, "second", task_id="a", mode="shared", now=101, reason="in use")
    assert first["grant_token"] != second["grant_token"]
    with pytest.raises(ResourceConflictError) as ex:
        service.acquire(one, "first", task_id="b", now=102)
    conflicts = ex.value.details["conflicts"]
    assert [(c["project_id"], c["task_id"]) for c in conflicts] == [("one", "a"), ("two", "a")]
    assert all({"project_id", "task_id", "harness", "owner_thread", "owner_gen", "mode", "reason", "expires_at"}
               <= c.keys() for c in conflicts)
    assert conflicts[1]["reason"] == "in use"
    assert all("grant_token" not in holder for holder in conflicts)
    cmd = shlex.split(ex.value.details["suggested_msg_cmd"])
    assert cmd[:3] == ["dcp", "msg", "send"] and cmd[cmd.index("--project") + 1] == "one"
    listed = service.list_resources(two, now=104)
    device = next(r for r in listed if r["physical_id"] == "device")
    assert device["holders"] == conflicts and device["fence_epoch"] == max(c["fence_epoch"] for c in conflicts)
    with pytest.raises(ResourceConflictError) as ex:
        service.acquire(one, "first", task_id="a", mode="exclusive", now=105)
    assert [c["project_id"] for c in ex.value.details["conflicts"]] == ["two"]
    assert service.release(two, "second", task_id="a", grant_token=second["grant_token"], now=106)["released"]
    assert not service.release(two, "second", task_id="a", grant_token=second["grant_token"], now=106)["released"]
    upgraded = service.acquire(one, "first", task_id="a", mode="exclusive", now=107)
    assert upgraded["fence_epoch"] > device["fence_epoch"]
    assert upgraded["grant_token"] != first["grant_token"]
    assert "fence_epoch" in upgraded["caveat"]
    with pytest.raises(ResourceConflictError):
        service.acquire(two, "second", task_id="a", mode="shared", now=108)


def test_expiry_renewal_and_owner_fencing(coordinator):
    service, board, one, _ = coordinator
    lease = service.acquire(one, "first", task_id="a", now=520)
    epoch = lease["fence_epoch"]
    def verify(e, now, task="a"):
        return service.verify_fence(one, "first", epoch=e, task_id=task, now=now)["valid"]
    assert verify(epoch, 520) and verify(epoch, 520, None) and not verify(epoch, 520, "b")
    reentry = service.acquire(one, "first", task_id="a", now=525)
    assert reentry["fence_epoch"] == epoch
    assert reentry["grant_token"] == lease["grant_token"]
    renewed = service.renew(one, "first", task_id="a", grant_token=lease["grant_token"], ttl_seconds=200, now=530)
    assert renewed["expires_at"] == 730 and renewed["fence_epoch"] == epoch
    assert not verify(epoch, 595)
    board.expire_task_leases(now=595)
    board.claim_task("one", "a", owner_thread="worker-a", harness="local", now=596)
    assert not verify(epoch, 596)
    with pytest.raises(StaleClaimError):
        service.renew(one, "first", task_id="a", grant_token=lease["grant_token"], now=597)
    fresh = service.acquire(one, "first", task_id="a", now=598, ttl_seconds=60)
    current = fresh["fence_epoch"]
    assert current > epoch and verify(current, 598) and not verify(epoch, 598)
    assert not verify(current, 658)
    with pytest.raises(NotFoundError):
        service.renew(one, "first", task_id="a", grant_token=fresh["grant_token"], now=659)
    assert all(not resource["holders"] for resource in service.list_resources(one, now=660))


def test_capacity_and_advisory_caveat(coordinator, monkeypatch):
    service, _, one, two = coordinator
    monkeypatch.setattr(resources, "MAX_ACTIVE_LEASES_PER_PROJECT", 1)
    advisory = service.acquire(one, "other", task_id="a", now=100, ttl_seconds=60)
    assert "on site" in advisory["caveat"]
    assert not service.verify_fence(one, "other", epoch=advisory["fence_epoch"], now=100)["valid"]
    service.acquire(one, "other", task_id="a", now=100, ttl_seconds=60)
    with pytest.raises(CapacityError):
        service.acquire(one, "first", task_id="a", now=101)
    with pytest.raises(ResourceConflictError):
        service.acquire(two, "other", task_id="b", now=102)
    service.acquire(two, "second", task_id="a", now=102, ttl_seconds=60)
    service.acquire(one, "first", task_id="a", now=162)
    assert service.list_resources(two, now=162)[1]["holders"][0]["project_id"] == "one"


def test_prune_epoch_and_lease_without_recycling_tokens(coordinator, monkeypatch):
    service, _, one, _ = coordinator
    monkeypatch.setattr(resources, "MAX_RESOURCE_EPOCHS", 1)
    first = service.acquire(one, "first", task_id="a", now=100, ttl_seconds=60)
    with pytest.raises(CapacityError):
        service.acquire(one, "other", task_id="a", now=101)
    result = service.db.prune_terminal(now=150, failed_older_than_seconds=10)
    assert result["pruned_resource_leases"] == 0
    assert service.verify_fence(one, "first", epoch=first["fence_epoch"], now=150)["valid"]
    result = service.db.prune_terminal(now=170, failed_older_than_seconds=10)
    assert result["pruned_resource_leases"] == 1
    with service.db.read() as conn:
        assert conn.execute("SELECT count(*) FROM resource_epochs").fetchone()[0] == 0
    service = ResourceCoordinator(StateDB(service.db.path))
    second = service.acquire(one, "first", task_id="a", now=171)
    assert second["fence_epoch"] > first["fence_epoch"]
    assert not service.verify_fence(one, "first", epoch=first["fence_epoch"], now=172)["valid"]


def test_concurrent_cross_project_acquire(coordinator):
    service, _, one, two = coordinator
    other = ResourceCoordinator(StateDB(service.db.path))
    def acquire(args):
        store, spec, key = args
        try:
            return store.acquire(spec, key, task_id="a", now=100)
        except ResourceConflictError:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(acquire, ((service, one, "first"), (other, two, "second"))))
    assert sum(result is not None for result in results) == 1
    assert len(service.list_resources(one, now=101)[0]["holders"]) == 1


def test_shared_fence_can_renew_after_a_compatible_grant(coordinator):
    service, _, one, two = coordinator
    lease = service.acquire(one, "first", task_id="a", mode="shared", now=100)
    first = lease["fence_epoch"]
    second = service.acquire(two, "second", task_id="b", mode="shared", now=101)["fence_epoch"]
    assert second > first
    assert not service.verify_fence(one, "first", task_id="a", epoch=first, now=102)["valid"]
    assert service.renew(one, "first", task_id="a", grant_token=lease["grant_token"], now=102)["fence_epoch"] == second
    for spec, key, task in ((one, "first", "a"), (two, "second", "b")):
        assert service.verify_fence(spec, key, task_id=task, epoch=second, now=103)["valid"]


def test_resource_write_reaps_inactive_epochs(coordinator, monkeypatch):
    service, _, one, _ = coordinator
    monkeypatch.setattr(resources, "EPOCH_RETENTION_SECONDS", 30)
    monkeypatch.setattr(resources, "MAX_RESOURCE_EPOCHS", 1)
    service.acquire(one, "first", task_id="a", ttl_seconds=60, now=100)
    service.acquire(one, "other", task_id="b", now=160)
    with service.db.read() as conn:
        assert [r["physical_resource_id"] for r in conn.execute("SELECT * FROM resource_epochs")] == ["isolated"]


@pytest.mark.parametrize("mode", ["exclusive", "shared"])
@pytest.mark.parametrize("key", ["first", "other"])
def test_grant_lifetime(coordinator, key, mode):
    service, board, one, _ = coordinator

    def acquire(now):
        return service.acquire(one, key, task_id="a", mode=mode, ttl_seconds=60, now=now)["grant_token"]

    original = acquire(100)
    assert acquire(101) == original
    after_expiry = acquire(161)
    assert service.release(one, key, task_id="a", grant_token=after_expiry, now=162)["released"]
    after_release = acquire(163)
    with service.db.write() as conn:
        assert conn.execute("SELECT grant_token FROM resource_leases").fetchone()[0] == after_release
        conn.execute("UPDATE resource_leases SET grant_token = ''")
    after_empty = acquire(164)
    tokens = {original, after_expiry, after_release, after_empty}
    assert len(tokens) == 4 and all(isinstance(token, str) and token for token in tokens)
    board.requeue_task("one", "a", now=165)
    with pytest.raises(StaleClaimError):
        service.renew(one, key, task_id="a", grant_token=after_empty, now=166)
    assert service.release(one, key, task_id="a", grant_token=after_empty, now=166)["released"]


def test_guarantee_change_requires_new_grant(coordinator):
    service, _, one, _ = coordinator
    token = service.acquire(one, "first", task_id="a", now=100)["grant_token"]
    changed = replace(one, config={"resources": {"first": declaration(guarantee="advisory")}})
    ProjectRegistry(service.db).update_config(changed)
    with pytest.raises(ConflictError, match="guarantee changed"):
        service.renew(changed, "first", task_id="a", grant_token=token, now=101)
    assert service.acquire(changed, "first", task_id="a", now=102)["grant_token"] != token


def test_legacy_resource_grant_upgrade(coordinator):
    service, _, one, _ = coordinator
    with service.db.write() as conn:
        conn.execute("ALTER TABLE resource_leases DROP COLUMN grant_token")
        conn.executemany(
            "INSERT INTO resource_leases(physical_resource_id, project_id, resource_key, holder_task_id, "
            "mode, guarantee, owner_gen, expires_at, created_at, updated_at) "
            "VALUES ('device', 'one', 'first', ?, 'shared', 'fenced', 1, 4102444800, 100, 100)",
            [("a",), ("b",)],
        )

    def reopen():
        db = StateDB(service.db.path)
        with db.read() as conn:
            rows = conn.execute("SELECT holder_task_id, grant_token FROM resource_leases")
            return ResourceCoordinator(db), dict(rows)

    _, migrated = reopen()
    upgraded, reopened = reopen()
    assert reopened == migrated and reopened["a"] != reopened["b"] and all(reopened.values())
    for action in (upgraded.renew, upgraded.release):
        with pytest.raises(ValidationError):
            action(one, "first", task_id="a", grant_token="", now=101)
    with pytest.raises(ValidationError):
        upgraded.release(one, "first", task_id="a", force=1, now=102)
    assert upgraded.release(one, "first", task_id="a", force=True, now=102)["released"]
    fresh = upgraded.acquire(one, "first", task_id="a", mode="shared", now=103)["grant_token"]
    assert fresh and fresh not in migrated.values()
