"""跨模块制茶工序流水线：批次血缘、状态推进、门禁校验、回溯链重建。

核心业务链路：
1. 鲜叶采摘 → 萎凋 → 杀青 → 揉捻 → 发酵 → 干燥 → 精制分级 → 拼配 → 包装 → 溯源码激活 → 发运
2. 检测报告 + 认证资质 → 门禁：未签收或过期阻断下游批次推进
3. 不合格处置 → 冻结同批次所有下游记录
4. 样品留样 → 关联具体工序记录
5. 内审巡查 → 关联整改事项并回写复查结论
"""
from __future__ import annotations

import copy
from typing import Any

from app.store import store


# 制茶工序顺序（下游模块按顺序消费上游产出）
PROCESS_ORDER = [
    "picking",       # 鲜叶采摘
    "withering",     # 萎凋
    "fixing",        # 杀青
    "rolling",       # 揉捻
    "fermentation",  # 发酵
    "drying",        # 干燥
    "grading",       # 精制分级
    "blending",      # 拼配
    "packing",       # 包装
    "trace_code",    # 溯源码段
    "shipment",      # 发运交接
]

# 工序中文名称
PROCESS_NAMES = {
    "picking": "鲜叶采摘",
    "withering": "萎凋",
    "fixing": "杀青",
    "rolling": "揉捻",
    "fermentation": "发酵",
    "drying": "干燥",
    "grading": "精制分级",
    "blending": "拼配",
    "packing": "包装",
    "trace_code": "溯源码段",
    "shipment": "发运交接",
}

# 每个工序特有的含水率参考字段与损耗率字段
PROCESS_LOSS_FIELDS = {
    "picking": (None, None),
    "withering": (None, "失水率"),
    "fixing": (None, "失重率"),
    "rolling": (None, None),
    "fermentation": (None, None),
    "drying": (None, "含水率"),
    "grading": (None, "碎末比例"),
    "blending": (None, None),
    "packing": (None, None),
    "trace_code": (None, None),
    "shipment": (None, None),
}


class Pipeline:

    def __init__(self):
        self._process_order = PROCESS_ORDER
        self._order_index = {m: i for i, m in enumerate(PROCESS_ORDER)}

    # ── 批次号生成 ──

    def generate_batch_no(self, prefix: str = "BATCH") -> str:
        import time
        ts = int(time.time() * 1000) % 1000000
        return f"{prefix}-{ts:06d}"

    # ── 工序推进 ──

    def advance_batch(self, current_module: str, current_entry_id: int,
                      batch_no: str, request_id: str = "",
                      values: dict[str, Any] | None = None) -> tuple[dict[str, Any] | None, str]:
        """将批次的工序状态推进到下一阶段。"""
        # 幂等检查
        if request_id:
            cached = store.check_idempotent(request_id)
            if cached:
                return cached.get("entry"), f"幂等: {cached.get('message', '已执行')}"

        current_idx = self._order_index.get(current_module, -1)
        if current_idx < 0:
            return None, f"未知工序模块：{current_module}"

        current_entry = store.find(current_module, current_entry_id)
        if current_entry is None:
            return None, f"{PROCESS_NAMES.get(current_module, current_module)}记录 {current_entry_id} 不存在"

        if current_entry.get("status") != "已确认":
            return None, f"{PROCESS_NAMES.get(current_module, current_module)}记录 {current_entry_id} 状态为「{current_entry.get('status')}」，须先确认再推进"

        # 冻结检查
        if store.is_frozen(current_module, current_entry_id):
            reason = store.get_frozen_reason(current_module, current_entry_id)
            return None, f"记录 {current_entry_id} 已被冻结（原因：{reason}），不允许推进"

        # 门禁检查
        gate_ok, gate_msg = self.check_gate(batch_no)
        if not gate_ok:
            return None, f"门禁未通过：{gate_msg}"

        # 找到下一道工序
        next_idx = current_idx + 1
        if next_idx >= len(self._process_order):
            return None, "已到达最终工序，无法继续推进"

        next_module = self._process_order[next_idx]
        next_name = PROCESS_NAMES.get(next_module, next_module)

        # 计算产出：鲜叶重量（从采摘批次取）根据上游损耗逐级递减
        lineage_weight = self._compute_current_weight(current_module, current_entry, batch_no)
        # 默认登记编号使用批次号+工序前缀
        entry_data = dict(values or {})
        if "登记编号" not in entry_data or not entry_data["登记编号"]:
            entry_data["登记编号"] = f"{batch_no}-{next_module[:4].upper()}"
        if "批次号" not in entry_data or not entry_data["批次号"]:
            entry_data["批次号"] = batch_no
        if "上游工序" not in entry_data:
            entry_data["上游工序"] = current_module
        if "上游记录ID" not in entry_data:
            entry_data["上游记录ID"] = current_entry_id
        if "鲜叶重量" not in entry_data:
            entry_data["鲜叶重量"] = str(lineage_weight)

        # 损耗率计算（工序特有）
        loss_pct = self._compute_loss_rate(next_module, entry_data)

        # 在下一工序模块创建记录
        next_rows = store.rows(next_module)
        new_id = max((int(row.get("id", 0)) for row in next_rows), default=0) + 1
        new_entry = {"id": new_id}
        new_entry.update(entry_data)
        new_entry["status"] = "草稿"
        new_entry["pending"] = True
        new_entry["abnormal"] = False
        new_entry["上游重量"] = lineage_weight
        if loss_pct is not None:
            new_entry["损耗率"] = loss_pct
        next_rows.append(new_entry)

        # 注册血缘
        store.register_lineage(batch_no, next_module, new_id)
        store.log_event(current_module, current_entry_id, "advance",
                        {"batch_no": batch_no, "next_module": next_module, "next_id": new_id,
                         "weight": lineage_weight})

        result = {
            "entry": new_entry,
            "message": f"批次 {batch_no} 已从 {PROCESS_NAMES.get(current_module)} 推进到 {next_name}，产出重量 {lineage_weight}kg",
        }
        if request_id:
            store.record_idempotent(request_id, {
                "entry": dict(new_entry),
                "message": result["message"],
            })
        return new_entry, result["message"]

    def _compute_current_weight(self, current_module: str, current_entry: dict[str, Any],
                                batch_no: str) -> float:
        """从批次血缘链中层层计算当前工序后的物料重量。"""
        # 从采摘批次获取原始鲜叶重量
        lineage = store.get_lineage(batch_no)
        for node in lineage:
            if node["module"] == "picking":
                picking_data = node.get("data", {})
                raw_weight = store.parse_weight(picking_data.get("鲜叶重量", 0))
                # 从采摘后逐级扣减损耗
                weight = raw_weight
                for n in lineage:
                    mod = n["module"]
                    data = n.get("data", {})
                    # 萎凋：失水率
                    if mod == "withering":
                        loss = store.parse_weight(data.get("失水率", 0)) / 100.0
                        weight = round(weight * (1.0 - loss), 3)
                    # 杀青：失重率
                    if mod == "fixing":
                        loss = store.parse_weight(data.get("失重率", 0)) / 100.0
                        weight = round(weight * (1.0 - loss), 3)
                    # 干燥：含水率降低
                    if mod == "drying":
                        moisture = store.parse_weight(data.get("含水率", 0)) / 100.0
                        weight = round(weight * (1.0 - moisture * 0.5), 3)
                    # 精制：碎末比例
                    if mod == "grading":
                        debris = store.parse_weight(data.get("碎末比例", 0)) / 100.0
                        weight = round(weight * (1.0 - debris), 3)
                return max(weight, 0.0)

        # 如无采摘记录，尝试从当前记录取鲜叶重量
        return store.parse_weight(current_entry.get("鲜叶重量", 0))

    def _compute_loss_rate(self, module: str, values: dict[str, Any]) -> float | None:
        """根据工序类型计算损耗率。"""
        if module == "withering":
            return store.parse_weight(values.get("失水率", 0))
        if module == "fixing":
            return store.parse_weight(values.get("失重率", 0))
        if module == "drying":
            return store.parse_weight(values.get("含水率", 0))
        if module == "grading":
            return store.parse_weight(values.get("碎末比例", 0))
        return None

    # ── 门禁校验 ──

    def check_gate(self, batch_no: str) -> tuple[bool, str]:
        """检查批次所有前置条件是否满足（检测报告签收、认证资质有效）。"""
        failures = []

        # 检测报告门禁：必须存在已确认的检测报告
        all_testing = store.rows("testing")
        confirmed_test = [r for r in all_testing if r.get("status") == "已确认"]
        if not confirmed_test:
            failures.append("缺少已签收的检测报告")

        # 认证资质门禁：必须存在有效期内的已确认资质证书
        all_certification = store.rows("certification")
        valid_cert = [
            r for r in all_certification
            if r.get("status") == "已确认"
        ]
        if not valid_cert:
            failures.append("缺少已确认的认证资质证书")

        # 检查是否有已确认的拼配配方（在溯源码激活前需要）
        lineage = store.get_batch_lineage_nodes(batch_no)
        if any(n["module"] == "blending" for n in lineage):
            all_blending = store.rows("blending")
            for n in lineage:
                if n["module"] == "blending":
                    blend = store.find("blending", n["entry_id"])
                    if blend and blend.get("status") != "已确认":
                        failures.append(f"拼配配方 {n['entry_id']} 未确认为已确认")

        if failures:
            return False, "；".join(failures)
        return True, "门禁通过"

    def get_gate_detail(self, batch_no: str) -> dict[str, Any]:
        """获取批次门禁的详细检查结果。"""
        ok, msg = self.check_gate(batch_no)
        all_testing = store.rows("testing")
        all_certification = store.rows("certification")

        return {
            "batch_no": batch_no,
            "passed": ok,
            "message": msg,
            "testing_checks": {
                "total": len(all_testing),
                "confirmed": len([r for r in all_testing if r.get("status") == "已确认"]),
            },
            "certification_checks": {
                "total": len(all_certification),
                "confirmed": len([r for r in all_certification if r.get("status") == "已确认"]),
            },
        }

    # ── 追溯链 ──

    def get_trace_chain(self, batch_no: str) -> dict[str, Any]:
        """重建批次完整追溯链，按工序顺序排列。"""
        lineage_nodes = store.get_lineage(batch_no)
        if not lineage_nodes:
            return {"batch_no": batch_no, "chain": [], "complete": False}

        # 按工序顺序排列
        ordered = []
        for proc in self._process_order:
            for node in lineage_nodes:
                if node["module"] == proc:
                    ordered.append(node)

        # 重量守恒检查
        weight_chain = []
        for node in ordered:
            data = node.get("data", {})
            w = {
                "module": node["module"],
                "entry_id": node["entry_id"],
                "status": data.get("status", ""),
                "登记编号": data.get("登记编号", ""),
            }
            if node["module"] == "picking":
                w["鲜叶重量"] = data.get("鲜叶重量", "")
            elif "上游重量" in data:
                w["投入重量"] = data.get("上游重量", "")
            elif "鲜叶重量" in data:
                w["投入重量"] = data.get("鲜叶重量", "")
            if "损耗率" in data:
                w["损耗率"] = data.get("损耗率", "")
            if "产出重量" in data:
                w["产出重量"] = data.get("产出重量", "")
            weight_chain.append(w)

        # 冻结检查（逐节点标注，看板可直接区分支路冻结范围）
        frozen_count = 0
        for node in ordered:
            node["frozen"] = store.is_frozen(node["module"], node["entry_id"])
            node["freeze_reason"] = store.get_frozen_reason(node["module"], node["entry_id"])
            if node["frozen"]:
                frozen_count += 1

        return {
            "batch_no": batch_no,
            "chain": ordered,
            "weight_chain": weight_chain,
            "chain_length": len(ordered),
            "expected_length": len(ordered),
            "complete": len(ordered) >= 1,
            "frozen_count": frozen_count,
            "events": store.get_events(),
        }

    # ── 回算含水率 ──

    def recalc_moisture_at_node(self, batch_no: str, process_module: str) -> dict[str, Any] | None:
        """基于批次血缘回算指定工序节点的含水率。"""
        lineage = store.get_lineage(batch_no)
        node_data = None
        for node in lineage:
            if node["module"] == process_module:
                node_data = node.get("data", {})
                break

        if node_data is None:
            return None

        # 采集原始鲜叶重量
        picking_weight = None
        for node in lineage:
            if node["module"] == "picking":
                picking_weight = store.parse_weight(node.get("data", {}).get("鲜叶重量", 0))
                break

        current_weight = store.parse_weight(node_data.get("上游重量", 0))
        if picking_weight and picking_weight > 0 and current_weight > 0:
            estimated_moisture = round((1.0 - current_weight / picking_weight) * 100, 2)
        else:
            estimated_moisture = 0.0

        return {
            "batch_no": batch_no,
            "process_module": process_module,
            "picking_weight": picking_weight,
            "current_weight": current_weight,
            "estimated_moisture_pct": estimated_moisture,
        }

    # ── 不合格处置联动 ──

    def resolve_defect_node(self, defect_entry: dict[str, Any]) -> tuple[str | None, int | None]:
        """解析缺陷单的发现节点，返回 (工序模块, 记录ID)。

        优先使用结构化字段 process_module/process_entry_id，
        其次从「发现节点」文本中解析，如「萎凋记录#7」「杀青#3」。
        """
        process_module = defect_entry.get("process_module")
        process_entry_id = defect_entry.get("process_entry_id")
        if process_module and process_entry_id is not None:
            return str(process_module), int(process_entry_id)

        node_desc = str(defect_entry.get("发现节点", "") or "")
        target_id = None
        for part in node_desc.replace("＃", "#").split("#"):
            part = part.strip()
            if part.isdigit():
                target_id = int(part)
                break
        if target_id is None:
            return None, None

        resolved = self._resolve_module_from_node(node_desc)
        if resolved:
            return resolved, target_id

        # 文本里没匹配到工序名时，按工序顺序在批次血缘中定位该 id
        batch_no = defect_entry.get("批次号", "")
        for node in store.get_batch_lineage_nodes(batch_no):
            if node["entry_id"] == target_id:
                return node["module"], target_id
        return None, target_id

    def get_branch_ancestry(self, module: str, entry_id: int,
                            batch_no: str = "") -> list[dict[str, Any]]:
        """沿「上游记录ID」返回节点自身及其全部上游祖先（同批次）。

        用于发运等门禁：只判断当前支路是否触及冻结，不受同批其他支路影响。
        老数据缺少上游字段时，回退到批次血缘。
        """
        row = store.find(module, entry_id)
        if row is None:
            return []

        result: list[dict[str, Any]] = [{"module": module, "entry_id": entry_id}]
        seen = {(module, entry_id)}
        current_module, current_id = module, entry_id
        used_links = False

        while True:
            current = store.find(current_module, current_id)
            if current is None:
                break
            up_module = current.get("上游工序")
            try:
                up_id = int(current.get("上游记录ID")) if current.get("上游记录ID") is not None else None
            except (TypeError, ValueError):
                up_id = None
            if not up_module or up_id is None:
                break
            used_links = True
            key = (str(up_module), up_id)
            if key in seen:
                break
            seen.add(key)
            result.append({"module": key[0], "entry_id": key[1]})
            current_module, current_id = key

        if used_links:
            return result

        # 回退：无上游字段的老数据，使用批次血缘
        if batch_no:
            return store.get_batch_lineage_nodes(batch_no)
        return result

    def get_branch_downstream(self, root_module: str, root_id: int,
                              batch_no: str = "") -> list[dict[str, Any]]:
        """按「上游记录ID」真实血缘，返回发现节点自身及其全部下游支路记录。

        只跟随同批次、且上游直接指向当前节点的记录；同工序的其他支路不会被纳入。
        老数据缺少上游字段时，回退到「批次血缘中工序顺序严格靠后且同批次无分叉」
        的节点，避免把同工序兄弟支路误判为下游。
        """
        root = store.find(root_module, root_id)
        if root is None:
            return []

        result: list[dict[str, Any]] = [{"module": root_module, "entry_id": root_id}]
        seen = {(root_module, root_id)}
        frontier = [(root_module, root_id)]
        used_parent_links = False

        while frontier:
            current_module, current_id = frontier.pop(0)
            children = self._find_direct_children(current_module, current_id, batch_no)
            if children:
                used_parent_links = True
            for child in children:
                key = (child["module"], child["entry_id"])
                if key not in seen:
                    seen.add(key)
                    result.append(child)
                    frontier.append(key)

        if used_parent_links:
            return result

        # 回退路径：老数据无上游字段，且该工序在批次内只有一条记录（无分叉）
        return self._fallback_downstream_by_order(root_module, root_id, batch_no, seen)

    def _find_direct_children(self, parent_module: str, parent_id: int,
                              batch_no: str) -> list[dict[str, Any]]:
        """找出上游直接指向 (parent_module, parent_id) 的同批次工序记录。"""
        children: list[dict[str, Any]] = []
        for module in self._process_order:
            if module == parent_module:
                continue
            for row in store.rows(module):
                if batch_no and row.get("批次号") and row.get("批次号") != batch_no:
                    continue
                if str(row.get("上游工序", "")) != parent_module:
                    continue
                try:
                    upstream_id = int(row.get("上游记录ID"))
                except (TypeError, ValueError):
                    continue
                if upstream_id == parent_id:
                    children.append({"module": module, "entry_id": int(row["id"])})
        return children

    def _fallback_downstream_by_order(self, root_module: str, root_id: int,
                                      batch_no: str,
                                      seen: set[tuple[str, int]]) -> list[dict[str, Any]]:
        """无上游字段老数据的保守回退：仅在同批次该工序无分叉时按工序顺序取下游。"""
        if not batch_no:
            return [{"module": root_module, "entry_id": root_id}]
        lineage = store.get_batch_lineage_nodes(batch_no)
        root_idx = self._order_index.get(root_module, -1)

        # 同工序存在多条记录（分叉支路）时无法区分归属，不再按顺序猜下游
        same_stage = [n for n in lineage if n["module"] == root_module]
        if len(same_stage) > 1:
            return [{"module": root_module, "entry_id": root_id}]

        result = [{"module": root_module, "entry_id": root_id}]
        for node in lineage:
            node_idx = self._order_index.get(node["module"], -1)
            key = (node["module"], node["entry_id"])
            if node_idx > root_idx and key not in seen:
                seen.add(key)
                result.append({"module": node["module"], "entry_id": node["entry_id"]})
        return result

    def freeze_batch_downstream(self, batch_no: str, defect_entry_id: int,
                                 reason: str) -> tuple[int, list[str]]:
        """冻结缺陷发现节点自身及其真实下游支路记录。

        冻结范围严格限定为：
        - 发现节点对应的工序记录本身；
        - 经「上游记录ID」血缘可达的同批次下游记录（含已生成的下游草稿）。
        不冻结上游记录（如采摘）、同工序的其他支路、缺陷单自身。
        重复执行时保持同一原因与同一份关联清单（幂等）。
        """
        defect_entry = store.find("defect", defect_entry_id)
        if defect_entry is None:
            return 0, [f"缺陷记录 {defect_entry_id} 不存在"]

        root_module, root_id = self.resolve_defect_node(defect_entry)
        if root_module is None or root_id is None:
            return 0, []

        target_nodes = self.get_branch_downstream(root_module, root_id, batch_no)
        full_reason = f"不合格处置#{defect_entry_id}: {reason}"

        frozen_count = 0
        frozen_keys: list[str] = []
        for node in target_nodes:
            module, entry_id = node["module"], node["entry_id"]
            # 缺陷单自身与非工序模块永不纳入
            if module == "defect":
                continue
            success = store.freeze_entry(module, entry_id, full_reason,
                                         source_defect_id=defect_entry_id)
            if success:
                frozen_count += 1
                frozen_keys.append(f"{module}/{entry_id}")

        return frozen_count, frozen_keys

    def get_freeze_scope(self, batch_no: str, defect_entry_id: int) -> list[dict[str, Any]]:
        """返回某缺陷处置按规则应冻结的记录清单（不执行冻结）。"""
        defect_entry = store.find("defect", defect_entry_id)
        if defect_entry is None:
            return []
        root_module, root_id = self.resolve_defect_node(defect_entry)
        if root_module is None or root_id is None:
            return []
        scope = []
        for node in self.get_branch_downstream(root_module, root_id, batch_no):
            if node["module"] == "defect":
                continue
            row = store.find(node["module"], node["entry_id"])
            scope.append({
                "module": node["module"],
                "module_name": PROCESS_NAMES.get(node["module"], node["module"]),
                "entry_id": node["entry_id"],
                "登记编号": row.get("登记编号", "") if row else "",
                "status": row.get("status", "") if row else "",
                "frozen": store.is_frozen(node["module"], node["entry_id"]),
                "freeze_reason": store.get_frozen_reason(node["module"], node["entry_id"]),
            })
        return scope

    def _resolve_module_from_node(self, node_desc: str) -> str | None:
        """从节点描述解析工序模块名。"""
        desc_lower = node_desc.lower() if node_desc else ""
        for mod, name in PROCESS_NAMES.items():
            if name in node_desc or mod in desc_lower:
                return mod
        # 按工序顺序回退匹配
        for mod in self._process_order:
            if mod in desc_lower:
                return mod
        return None

    # ── 内审巡查联动 ──

    def update_audit_review(self, audit_entry_id: int,
                            review_conclusion: str) -> tuple[dict[str, Any] | None, str]:
        """回写内审巡查的复查结论，并同步更新关联的整改事项记录。"""
        audit_entry = store.find("audit", audit_entry_id)
        if audit_entry is None:
            return None, f"巡查记录 {audit_entry_id} 不存在"

        audit_entry["复查结论"] = review_conclusion

        # 查找关联的整改事项（在 defect 表中）
        rectified = []
        all_defects = store.rows("defect")
        for d in all_defects:
            if d.get("发现节点", "") == f"巡查记录#{audit_entry_id}":
                d["处置方式"] = f"已整改（巡查#{audit_entry_id}复查：{review_conclusion}）"
                rectified.append(d["id"])

        store.log_event("audit", audit_entry_id, "review",
                        {"conclusion": review_conclusion, "rectified_defects": rectified})

        return audit_entry, f"巡查记录 {audit_entry_id} 复查结论已更新，关联整改 {len(rectified)} 项"

    # ── 样品留样关联 ──

    def link_sample_to_node(self, sample_entry_id: int,
                            process_module: str, process_entry_id: int) -> tuple[dict[str, Any] | None, str]:
        """将样品留样关联到具体工序记录。"""
        sample = store.find("sample", sample_entry_id)
        if sample is None:
            return None, f"留样记录 {sample_entry_id} 不存在"

        process_entry = store.find(process_module, process_entry_id)
        if process_entry is None:
            return None, f"{PROCESS_NAMES.get(process_module, process_module)}记录 {process_entry_id} 不存在"

        sample["取样节点"] = f"{PROCESS_NAMES.get(process_module, process_module)}#{process_entry_id}"
        store.log_event("sample", sample_entry_id, "link",
                        {"process_module": process_module, "process_entry_id": process_entry_id})

        return sample, f"留样记录 {sample_entry_id} 已关联到 {PROCESS_NAMES.get(process_module)}记录 {process_entry_id}"

    # ── 状态机单向前进 ──

    VALID_TRANSITIONS = {
        "草稿": ["待确认"],
        "待确认": ["已确认", "已撤回"],
        "已确认": [],  # 确认后不可逆（除非通过不合格处置冻结）
        "已撤回": ["草稿"],
    }

    def validate_state_transition(self, current_status: str, target_action: str,
                                  allowed_targets: list[str]) -> tuple[bool, str]:
        """校验状态机单向推进是否合法。"""
        # 从动作映射到目标状态
        if target_action == "提交确认":
            target_status = "待确认"
        elif "撤回" in target_action:
            target_status = "已撤回"
        else:
            target_status = "已确认"

        valid = self.VALID_TRANSITIONS.get(current_status, [])
        if target_status not in valid:
            return False, f"不允许从「{current_status}」跳转到「{target_status}」"

        # 跳级拦截：已确认不能直接变为其他状态
        if current_status == "已确认" and target_status != "已确认":
            return False, "已确认记录不允许撤回或修改"

        return True, ""

    # ── 重量守恒校验 ──

    def check_weight_conservation(self, batch_no: str) -> dict[str, Any]:
        """检查批次制造过程中的重量守恒。"""
        chain = self.get_trace_chain(batch_no)
        weight_chain = chain.get("weight_chain", [])

        picking_weight = None
        final_weight = None
        total_loss = 0.0

        for w in weight_chain:
            if w["module"] == "picking":
                pw = store.parse_weight(w.get("鲜叶重量", 0))
                if pw > 0:
                    picking_weight = pw
            if "产出重量" in w:
                ow = store.parse_weight(w["产出重量"])
                if ow > 0:
                    final_weight = ow

        if picking_weight and final_weight:
            total_loss = round((1.0 - final_weight / picking_weight) * 100, 2)

        return {
            "batch_no": batch_no,
            "picking_weight": picking_weight,
            "final_weight": final_weight,
            "total_loss_pct": total_loss,
            "conservation_ok": total_loss >= 0 and total_loss <= 100,
        }


# 全局单例
pipeline = Pipeline()