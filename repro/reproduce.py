"""复现故事场景：同一批鲜叶分出甲乙两条萎凋支路，甲的含水率不合格。

步骤：
1. 已确认采摘记录 P，批次 BATCH-SPLIT。
2. 从 P 推进两次，得到萎凋记录甲 W_A、乙 W_B（同工序两条支路，共享上游 P）。
3. 甲的推进请求（-> 杀青）已提交但未响应：先生成杀青草稿 F_A（甲支路）。
   同时乙也生成杀青草稿 F_B（正常支路，不能被冻结）。
4. 登记缺陷单（发现节点=萎凋记录甲），关闭缺陷。
5. 打印冻结范围、各记录状态，以及尝试确认草稿的结果。
"""
from __future__ import annotations

import sys

sys.path.insert(0, "/workspace/backend")

from app.store import store
from app.services import service_for
from app.services.pipeline import pipeline

BATCH = "BATCH-SPLIT-001"

# 门禁就绪
for r in store.rows("testing"):
    r["status"] = "已确认"
for r in store.rows("certification"):
    r["status"] = "已确认"
    r["有效期至"] = "2027-12-31"

# 1. 采摘记录
picking = next(r for r in store.rows("picking") if r.get("status") == "已确认")
picking["批次号"] = BATCH
picking["鲜叶重量"] = "500"
store.register_lineage(BATCH, "picking", int(picking["id"]))

# 2. 两条萎凋支路
w_a, msg_a = pipeline.advance_batch("picking", int(picking["id"]), BATCH, request_id="split-a-wither")
w_b, msg_b = pipeline.advance_batch("picking", int(picking["id"]), BATCH, request_id="split-b-wither")
assert w_a and w_b, (msg_a, msg_b)
w_a_id, w_b_id = int(w_a["id"]), int(w_b["id"])
w_a["status"] = "已确认"
w_b["status"] = "已确认"
print(f"萎凋甲 id={w_a_id} 上游={w_a['上游工序']}/{w_a['上游记录ID']}")
print(f"萎凋乙 id={w_b_id} 上游={w_b['上游工序']}/{w_b['上游记录ID']}")

# 3. 甲的推进请求已提交（杀青草稿 F_A），乙同时也建了杀青草稿 F_B
f_a, m1 = pipeline.advance_batch("withering", w_a_id, BATCH, request_id="split-a-fixing")
f_b, m2 = pipeline.advance_batch("withering", w_b_id, BATCH, request_id="split-b-fixing")
assert f_a and f_b, (m1, m2)
f_a_id, f_b_id = int(f_a["id"]), int(f_b["id"])
print(f"杀青草稿(甲支路) id={f_a_id} 上游=withering/{f_a['上游记录ID']}")
print(f"杀青草稿(乙支路) id={f_b_id} 上游=withering/{f_b['上游记录ID']}")

# 4. 登记缺陷：发现节点为萎凋甲
defect_svc = service_for("defect")
defect, errs = defect_svc.create_entry({
    "缺陷类型": "含水率不合格",
    "发现节点": f"萎凋记录#{w_a_id}",
    "处置方式": "隔离返工",
    "责任人": "品控员",
    "批次号": BATCH,
    "process_module": "withering",
    "process_entry_id": w_a_id,
})
assert defect, errs
defect["status"] = "待确认"
entry, msg = defect_svc.run_action(int(defect["id"]), "关闭缺陷")
print(f"\n关闭缺陷: {msg}")
print(f"缺陷单冻结记录数={entry.get('冻结记录数')} 清单={entry.get('冻结记录清单')}")

# 5. 核对冻结范围
print("\n=== 冻结状态 ===")
for mod, rid, label in [
    ("picking", int(picking["id"]), "采摘(上游,不应冻结)"),
    ("withering", w_a_id, "萎凋甲(发现节点,应冻结)"),
    ("withering", w_b_id, "萎凋乙(同工序其他支路,不应冻结)"),
    ("fixing", f_a_id, "杀青草稿甲(下游,应冻结)"),
    ("fixing", f_b_id, "杀青草稿乙(正常支路,不应冻结)"),
    ("defect", int(defect["id"]), "缺陷单自身(不应冻结)"),
]:
    print(f"{label:35s} {mod}/{rid} frozen={store.is_frozen(mod, rid)} "
          f"reason={store.get_frozen_reason(mod, rid)}")

# 6. 工作台尝试确认两条杀青草稿
fixing_svc = service_for("fixing")
print("\n=== 工作台确认杀青草稿 ===")
r1, m1 = fixing_svc.run_action(f_a_id, "记录杀青")
print(f"确认甲支路杀青草稿: entry={r1 is not None} msg={m1}")
r2, m2 = fixing_svc.run_action(f_b_id, "记录杀青")
print(f"确认乙支路杀青草稿: entry={r2 is not None} msg={m2} status={r2.get('status') if r2 else None}")

# 7. 重复点击关闭缺陷
print("\n=== 重复关闭缺陷 ===")
r3, m3 = defect_svc.run_action(int(defect["id"]), "关闭缺陷")
print(f"重复关闭: entry={r3 is not None} msg={m3}")
print(f"原冻结原因可查: {store.get_frozen_reason('withering', w_a_id)}")
print(f"关联清单可查: {r3.get('冻结记录清单') if r3 else None}")
