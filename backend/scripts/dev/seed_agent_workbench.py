#!/usr/bin/env python
"""Agent Workbench 真实运行态验收种子数据（P0-3）。

为前端 Playwright 验收（frontend/scripts/verify-agent-workbench.mjs）准备一个固定、
可复现的运行态：一个带 project_id 的会话 + 一个 active Goal + 多 Step 计划，
覆盖 succeeded / running(waiting job) / failed / waiting_approval 四种步骤态，
外加一条 running Job 与一条 pending 审批，确保 GoalCard、PlanSteps、等待入口、
ProjectGoalBanner 都有真实数据可渲染（而非以前的 0 goal / cards=0）。

只写 SQLite 库（默认 backend/data/director_lab.db），不改任何业务表结构。
可重复执行：同一 seed id 前缀的旧记录会先清掉再重建。

用法（cwd=backend）：
  .venv/bin/python scripts/dev/seed_agent_workbench.py [--db PATH] [--project-id prj_xxx]
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta
from pathlib import Path


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/director_lab.db")
    ap.add_argument("--project-id", default="prj_314309aadb55")
    args = ap.parse_args()

    db_path = Path(args.db)
    if not db_path.exists():
        raise SystemExit(f"db not found: {db_path}")

    import sqlite3

    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA foreign_keys=OFF")
    cur = conn.cursor()

    now = datetime.utcnow()
    pid = args.project_id

    # ── 固定 id（seed 前缀，便于重复执行时清理）─────────────────────────
    sid = "ags_seedworkbench0001"
    gid = "gol_seedworkbench0001"
    planid = "pln_seedworkbench0001"
    taskid = "tsk_seedworkbench0001"

    def wipe() -> None:
        for stmt, p in (
            ("DELETE FROM agent_plan_step WHERE plan_id=?", planid),
            ("DELETE FROM agent_plan WHERE goal_id=?", gid),
            ("DELETE FROM agent_confirmation WHERE id=?", "acf_seedworkbench0001"),
            ("DELETE FROM agent_task WHERE id=?", taskid),
            ("DELETE FROM agent_goal WHERE id=?", gid),
            ("DELETE FROM agent_execution_log WHERE goal_id=?", gid),
            ("DELETE FROM agent_session WHERE id=?", sid),
            ("DELETE FROM agent_message WHERE id=?", "msg_seedworkbench0001"),
            ("DELETE FROM job WHERE id=?", "job_seedworkbench0001"),
        ):
            try:
                cur.execute(stmt, (p,))
            except sqlite3.OperationalError:
                pass

    wipe()

    # ── 会话 ───────────────────────────────────────────────────────────
    # updated_at 取 now+1min，保证排到会话列表最前 → 前端 onMounted 自动选中本会话，
    # /director 的 GoalProgressCard（依赖 payload.goal_id）才能渲染出来。
    latest = now + timedelta(minutes=1)
    cur.execute(
        "INSERT INTO agent_session (id, title, project_id, status, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?)",
        (sid, "工作台验收会话", pid, "active", now, latest),
    )

    # 一条 assistant 消息承载 goal_id → 前端 MessageStream 渲染 GoalProgressCard(.gpc)
    cur.execute(
        "INSERT INTO agent_message (id, session_id, role, content, payload, seq, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (
            "msg_seedworkbench0001", sid, "assistant",
            "已为目标「生成《工作台验收》短剧前三镜分镜图并合成」规划了执行计划，"
            "当前等待资产人工审核与分镜图 Job 完成。",
            json.dumps({"goal_id": gid}), 1, now, now,
        ),
    )

    # ── 目标（active、非终态 lifecycle）────────────────────────────────
    cur.execute(
        "INSERT INTO agent_goal "
        "(id, session_id, project_id, description, goal_type, constraints, success_criteria, "
        " status, fingerprint, lifecycle_state, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            gid, sid, pid, "生成《工作台验收》短剧前三镜分镜图并合成", "user_request",
            json.dumps({"scope": "storyboard"}), json.dumps({"target_stage": "storyboard"}),
            "active", "seedworkbench", "running", now, now,
        ),
    )

    # ── 计划 ───────────────────────────────────────────────────────────
    plan_json = {"description": "工作台验收计划", "project_id": pid,
                 "steps": [{"step_key": f"s{i}", "tool_name": t, "description": d}
                           for i, (t, d) in enumerate([
                               ("parse_script", "解析剧本"),
                               ("generate_assets", "生成角色/场景资产"),
                               ("review_gate", "资产人工审核"),
                               ("generate_keyframe", "生成分镜图"),
                               ("compose_video", "合成成片"),
                           ])]}
    cur.execute(
        "INSERT INTO agent_plan (id, goal_id, revision, plan_json, status, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (planid, gid, 1, json.dumps(plan_json), "active", now, now),
    )

    # ── 步骤（覆盖 4 种态）─────────────────────────────────────────────
    steps = [
        ("stp_seedwb_s0", 0, "tool_call", "parse_script", "解析剧本", "succeeded", None, None),
        ("stp_seedwb_s1", 1, "tool_call", "generate_assets", "生成角色/场景资产", "succeeded", None, None),
        ("stp_seedwb_s2", 2, "review_gate", "review_gate", "资产人工审核", "waiting_approval",
         "approval_required", "等待人工审核资产"),
        ("stp_seedwb_s3", 3, "tool_call", "generate_keyframe", "生成分镜图", "waiting_job",
         None, "等待分镜图 Job 终态"),
        ("stp_seedwb_s4", 4, "tool_call", "compose_video", "合成成片", "failed",
         "job_in_flight", "上一次合成任务失败（示例终态）"),
    ]
    for sid_i, idx, stype, tool, desc, status, ecode, emsg in steps:
        cur.execute(
            "INSERT INTO agent_plan_step "
            "(id, task_id, step_index, step_type, tool_name, args, status, result, created_at, "
            " plan_id, description, depends_on, preconditions, requires_approval, retry_count, "
            " error_code, error_message) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                sid_i, taskid, idx, stype, tool, json.dumps({"project_id": pid}), status,
                None, now, planid, desc,
                json.dumps([f"s{idx-1}"] if idx else []), json.dumps([]),
                1 if stype == "review_gate" else 0, 0, ecode, emsg,
            ),
        )

    # ── 承载审批的 AgentTask + pending AgentConfirmation ───────────────
    cur.execute(
        "INSERT INTO agent_task (id, session_id, intent, intent_goal, risk_level, confidence, "
        " success_criteria, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (taskid, sid, "generate_request", "资产人工审核", "high", 1.0,
         json.dumps({"tool": "review_gate"}), "pending", now),
    )
    cur.execute(
        "INSERT INTO agent_confirmation (id, task_id, tool_name, args, status, created_at) "
        "VALUES (?,?,?,?,?,?)",
        ("acf_seedworkbench0001", taskid, "review_gate",
         json.dumps({"project_id": pid}), "pending", now),
    )
    # 把 review_gate 步骤绑定到这条审批
    cur.execute(
        "UPDATE agent_plan_step SET confirmation_id=? WHERE id=?",
        ("acf_seedworkbench0001", "stp_seedwb_s2"),
    )

    # ── 一条 running Job（供分镜图等待态与横幅感受到“在跑”）─────────────
    try:
        cols = [r[1] for r in cur.execute("PRAGMA table_info(job)")]
        job_vals = {
            "id": "job_seedworkbench0001", "project_id": pid, "job_type": "generate_keyframe",
            "status": "running", "params": json.dumps({"seed": 1}), "created_at": now,
        }
        use = {k: v for k, v in job_vals.items() if k in cols}
        cur.execute(
            f"INSERT INTO job ({','.join(use)}) VALUES ({','.join('?' * len(use))})",
            tuple(use.values()),
        )
    except sqlite3.OperationalError as exc:
        print(f"[warn] job 插入跳过：{exc}")

    conn.commit()

    # ── 自检 ───────────────────────────────────────────────────────────
    def count(sql, *a):
        return cur.execute(sql, a).fetchone()[0]

    print("seed 完成：")
    print("  session :", sid, "project:", pid)
    print("  goal    :", gid, "status=active lifecycle=running")
    print("  plan    :", planid, "steps=", count(
        "SELECT COUNT(*) FROM agent_plan_step WHERE plan_id=?", planid))
    print("  states  :", dict(cur.execute(
        "SELECT status, COUNT(*) FROM agent_plan_step WHERE plan_id=? GROUP BY status",
        (planid,)).fetchall()))
    print("  pending confirmation:", count(
        "SELECT COUNT(*) FROM agent_confirmation WHERE id=?", "acf_seedworkbench0001"))
    conn.close()


if __name__ == "__main__":
    main()
