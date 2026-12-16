---
id: dcp-god-file-ratchet-and-hot-cold-store
status: active
title: "避免核心模块突破行数上限并防止写锁内执行大对象存储"
plain_summary: "给已有大文件新增功能前应先拆分出职责清晰的同级模块并检查行数上限，避免单个文件继续膨胀。写入较大文本内容时，需先完成外部冷存储落盘，再在数据库写事务内提交摘要与引用，以免阻塞其他并发写入。"
mechanism: Adding audit reads to a grandfathered module can exceed its line ceiling. Writing large payloads while holding the SQLite write lock also blocks unrelated writers during ContentStore I/O.
check: Extract cohesive logic into a sibling module and run the line-count ratchet. Stage large payloads in ContentStore before opening db.write(), then commit the digest, summary and any pins with the owning row.
applies_to_paths:
  - src/dcp/core/db.py
  - src/dcp/server/routers/tasks.py
  - src/dcp/cli/main.py
  - src/dcp/server/ui/board.py
verified_at: "2026-12-09"
evidence_tasks: ["CORE-165", "CORE-170"]
owner: "dcp-core"
guard_test: tests/test_god_file_ratchet.py
code_anchors:
  - src/dcp/core/db.py:StateDB.list_audit
  - src/dcp/core/tasks/board.py:TaskBoard.add_task
  - src/dcp/core/tasks/cas_body.py:TaskCasBodyMixin._stage_task_text
---
CORE-165 added an audit cursor. CORE-170 brought the database module back within its line ceiling. Keep new behavior behind the existing entry point when extracting it. For task text, follow the ordering in `TaskBoard.add_task` and verify the row and pin reference the staged payload after the transaction commits.

`pytest -q tests/test_god_file_ratchet.py`
