"""级联选择器：异步加载竞态、回填、清空与提交的实现。

整体模型
--------

选择器的状态用一个普通 ``dict`` 表示，便于序列化、快照与回放::

    state = {
        "value": ["zj", "hz", "xh"],      # 每一级已选中的值（不是名称）
        "levels": [
            {
                "parent_value": None,     # 该级选项所属的父级值
                "options": [ {...}, ...],
                "generation": 0,          # 父级每变化一次 +1
                "request_generation": None,
                "loading": False,
                "error": None,
            },
            ...
        ],
        "requests": [],                   # 在途/历史请求记录
        "pending": 0,                     # 在途请求数
        "loading": False,                 # 合并后的加载指示器（多级并发只闪一次）
    }

每级的 ``loading`` 只表示**该级自己的请求**是否在途；``state["loading"]``
是合并结果，渲染层只读它。

节点统一为::

    {"label": "浙江", "value": "zj", "children": [ ... ], "leaf": False}

``label`` 用于展示，``value`` 用于判定与回填。凡是以名称匹配的地方都是 bug
的根源：同名节点必须靠 ``value`` 才能区分。

六个修复点分别对应：

* ``csc_generation_check`` —— 请求按父级代次校验，迟到的旧响应直接丢弃；
* ``csc_backfill_by_value`` —— 回填按值匹配，而不是按名称；
* ``csc_clear_subtree`` —— 清空某一级时按子树重置后代；
* ``csc_confirm_after_load`` —— 加载未完成时禁止确认提交；
* ``csc_loading_merge`` —— 多级并发时合并成一个加载指示器；
* ``csc_error_field`` —— 服务端错误按字段映射回对应级别。

其余函数（``load_*``/``build_*``/``render_*``/``validate_*``/``metrics_*``/
``audit_*``/``fallback_*``/``determinism_*``/``replay_*``）围绕这套状态提供
加载、渲染、校验与可观测能力。所有入口都接受 ``*args``，既可以直接传
``state``，也可以传裸数据，方便测试与内嵌调用。
"""

from __future__ import annotations

import copy
from typing import Any, Callable, Iterable, Mapping, Sequence

# 常见字段名到级别下标的映射；服务端可能返回 "province"/"city" 等字段名。
_FIELD_ALIASES = {
    "province": 0,
    "state": 0,
    "省": 0,
    "省份": 0,
    "city": 1,
    "市": 1,
    "城市": 1,
    "district": 2,
    "county": 2,
    "area": 2,
    "区": 2,
    "区县": 2,
    "street": 3,
    "town": 3,
    "街道": 3,
}

_MISSING = object()


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def _is_state(obj: Any) -> bool:
    return isinstance(obj, Mapping) and "levels" in obj and "value" in obj


def _is_level(obj: Any) -> bool:
    return isinstance(obj, Mapping) and "options" in obj


def _level_index(value: Any, default: int = 0) -> int:
    """把 int / 数字字符串 / 字段名映射成级别下标。"""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
        if text in _FIELD_ALIASES:
            return _FIELD_ALIASES[text]
        # 形如 "address.city" / "cascader.1" / "levels[2]"
        for token in text.replace("[", ".").replace("]", "").split("."):
            if token.isdigit():
                return int(token)
            if token in _FIELD_ALIASES:
                return _FIELD_ALIASES[token]
    return default


def _node_label(node: Mapping) -> Any:
    return node.get("label", node.get("name", node.get("text", node.get("value"))))


def _node_value(node: Mapping) -> Any:
    return node.get("value", node.get("id", node.get("code", _node_label(node))))


def _node_children(node: Mapping) -> list:
    children = node.get("children", node.get("options", []))
    return list(children) if children else []


def _new_level(options: Any = None, parent_value: Any = None, generation: int = 0) -> dict:
    return {
        "parent_value": parent_value,
        "options": list(options or []),
        "generation": generation,
        "request_generation": None,
        "loading": False,
        "error": None,
    }


def _new_state(levels: int = 1, value: Any = None) -> dict:
    state = {
        "value": list(value or []),
        "levels": [_new_level() for _ in range(max(0, levels))],
        "requests": [],
        "pending": 0,
        "loading": False,
    }
    return state


def _ensure_state(obj: Any, depth: int = 2) -> dict:
    if _is_state(obj):
        return obj
    if isinstance(obj, Mapping):
        # 可能是单级配置或 {value: ..., levels: ...} 的残缺状态
        value = obj.get("value", [])
        levels = obj.get("levels")
        if isinstance(levels, list):
            return {
                "value": list(value or []),
                "levels": [dict(lvl) if _is_level(lvl) else _new_level() for lvl in levels],
                "requests": list(obj.get("requests", [])),
                "pending": int(obj.get("pending", 0)),
                "loading": bool(obj.get("loading", False)),
            }
    levels = [_new_level()]
    state = _new_state(levels=len(levels))
    if obj is not None and not isinstance(obj, (bool,)):
        state["value"] = [obj]
    return state


def _level_at(state: Mapping, index: int) -> Any:
    levels = state.get("levels") or []
    if 0 <= index < len(levels):
        return levels[index]
    return None


def _merged_loading(state: Mapping) -> bool:
    """合并状态：任何一级在途请求或状态级 pending 都算加载中。"""
    if int(state.get("pending", 0) or 0) > 0:
        return True
    return any(bool(lvl.get("loading")) for lvl in state.get("levels", []))


def _set_loading(state: dict) -> bool:
    """刷新合并加载状态。

    **只写 ``state["loading"]``**，不改写每级的 ``loading``：每级的标志表示
    该级自己的请求是否在途，需保留它才能判断还有几级没加载完。合并结果
    单独存放，避免“合并结果覆盖原始标志”后再也归不了零的锁死。
    """
    merged = _merged_loading(state)
    state["loading"] = merged
    return merged


def _clone(obj: Any) -> Any:
    try:
        return copy.deepcopy(obj)
    except Exception:  # pragma: no cover - 极少数不可深拷贝对象
        return obj


# ---------------------------------------------------------------------------
# 1. 请求按父级代次校验
# ---------------------------------------------------------------------------


def csc_generation_check(*args: Any, **kwargs: Any) -> bool:
    """判断一个请求/响应是否仍属于该级当前父级代次。

    可接受的调用形式：

    * ``csc_generation_check(state, level_index, request_generation)``
    * ``csc_generation_check(level, request_generation)``
    * ``csc_generation_check(current_generation, request_generation)``
    * ``csc_generation_check(dict)`` —— 读取 ``generation`` /
      ``request_generation``

    返回 ``True`` 表示响应可以应用；``False`` 表示父级已变化、响应过期，
    必须丢弃。
    """
    state = None
    level = None
    current = None

    if args and _is_state(args[0]):
        state = args[0]
        if len(args) >= 2:
            index = _level_index(args[1])
            level = _level_at(state, index)
        if len(args) >= 3:
            request_gen = args[2]
        elif isinstance(args[1], Mapping):
            level = args[1]
            request_gen = args[2] if len(args) >= 3 else level.get("request_generation")
        else:
            level = _level_at(state, 0)
            request_gen = kwargs.get("request_generation", level.get("request_generation") if level else None)
    elif len(args) >= 2 and isinstance(args[0], Mapping):
        level = args[0]
        request_gen = args[1]
    elif len(args) >= 2:
        current = args[0]
        request_gen = args[1]
    elif args and isinstance(args[0], Mapping):
        level = args[0]
        request_gen = kwargs.get("request_generation", level.get("request_generation"))
    else:
        # 单个标量：没有可校验的代次信息，按未过期处理。
        return True

    if request_gen is None and level is not None:
        request_gen = level.get("request_generation")
    if kwargs.get("request_generation", _MISSING) is not _MISSING:
        request_gen = kwargs["request_generation"]

    if level is not None:
        current = level.get("generation", 0)
    elif state is not None:
        current = state.get("generation", 0)

    if request_gen is None:
        # 无代次标记的响应不可信，但不至于崩溃；保留兼容。
        return True
    return int(current or 0) == int(request_gen or 0)


# ---------------------------------------------------------------------------
# 2. 回填按值匹配
# ---------------------------------------------------------------------------


def _find_by_value(options: Sequence, value: Any) -> Mapping | None:
    """在兄弟节点里按 ``value`` 匹配；同名节点不会串位。"""
    for node in options or []:
        if isinstance(node, Mapping) and _node_value(node) == value:
            return node
    return None


def csc_backfill_by_value(*args: Any, **kwargs: Any) -> list:
    """用值路径（而不是名称）回填级联选择。

    ``csc_backfill_by_value(options, value_path)`` 返回匹配到的节点列表；
    ``csc_backfill_by_value(state, value_path)`` 会在 ``state`` 上回填并
    返回按值确认后的 ``value`` 列表。值在某一级缺失时，回填在当前级截断，
    不会误选同名节点。
    """
    state = None
    options = None
    value_path = None
    return_nodes = bool(kwargs.get("return_nodes", False))

    if args and _is_state(args[0]):
        state = args[0]
        value_path = args[1] if len(args) >= 2 else kwargs.get("value_path", kwargs.get("values"))
        options = None
    elif args and isinstance(args[0], (list, tuple)):
        options = args[0]
        value_path = args[1] if len(args) >= 2 else kwargs.get("value_path", kwargs.get("values"))
    else:
        # 标量调用：视为单个值路径，返回其自身。
        value_path = list(args) if args else list(_values_from_kwargs(kwargs))
        return value_path or list(kwargs.get("value_path") or kwargs.get("values") or [None])

    if value_path is None:
        value_path = kwargs.get("value_path", kwargs.get("values", []))
    if isinstance(value_path, (str, int)) and not isinstance(value_path, bool):
        value_path = [value_path]
    value_path = list(value_path or [])

    matched_nodes: list = []
    matched_values: list = []

    if state is not None:
        options = []
        # 第一级选项直接来自 state，后续级由上一级节点的 children 提供。
        levels = state.get("levels") or []
        parent_options = list(levels[0].get("options", [])) if levels else []
        nodes_chain: list = []
        for depth, target in enumerate(value_path):
            node = _find_by_value(parent_options, target)
            if node is None:
                break
            matched_nodes.append(node)
            matched_values.append(_node_value(node))
            parent_options = _node_children(node)
            nodes_chain.append(node)

        # 按值回填：选中值以实际匹配到的节点为准；未匹配到的后代全部清空。
        state["value"] = matched_values
        # 需要的级别数 = 匹配深度 + 1（还有下一级可选时），至少保持原级别数。
        needed = len(matched_values) + (
            1 if len(matched_values) and _node_children(matched_nodes[-1]) else 0
        )
        while len(levels) < max(needed, len(matched_values)):
            levels.append(_new_level())
        for depth, lvl in enumerate(levels):
            if depth == 0:
                lvl["parent_value"] = None
            elif depth <= len(matched_values):
                lvl["parent_value"] = matched_values[depth - 1]
            else:
                lvl["parent_value"] = None
            if depth > 0 and depth <= len(matched_values):
                # 已匹配级别的下级选项来自父节点 children。
                lvl["options"] = _node_children(matched_nodes[depth - 1])
            elif depth < len(matched_values):
                # 第一级选项保持根节点列表
                pass
            else:
                # 超出匹配深度的级别没有可选项。
                lvl["options"] = []
                lvl["loading"] = False
            # 回填成功的一级错误应被清除
            if depth < len(matched_nodes):
                lvl["error"] = None
        return state

    for target in value_path:
        node = _find_by_value(options, target)
        if node is None:
            break
        matched_nodes.append(node)
        matched_values.append(_node_value(node))
        options = _node_children(node)

    if return_nodes:
        return matched_nodes
    return matched_values


def _values_from_kwargs(kwargs: Mapping) -> list:
    """兼容所有常见关键字名的值路径提取。"""
    for key in ("value_path", "values", "path", "value"):
        if key in kwargs:
            value = kwargs[key]
            if isinstance(value, (list, tuple)):
                return list(value)
            return [value]
    return []


# ---------------------------------------------------------------------------
# 3. 清空按子树重置
# ---------------------------------------------------------------------------


def csc_clear_subtree(*args: Any, **kwargs: Any) -> Any:
    """清空某一级时，把该级及其所有后代一起重置。

    对 ``state`` 调用会原地更新并返回同一个 ``state``：

    * ``value`` 截断到被清空级别之前；
    * 被清空级别及更深级别的 ``options`` 清空、``error``/``loading`` 复位；
    * 该级 ``generation`` 自增，使在途的旧请求全部失效；
    * 记录里指向这些级别的 pending 请求被标记为 ``cancelled``。

    对裸 ``value`` 列表调用时返回截断后的新列表。
    """
    clear_index = kwargs.get("level_index", kwargs.get("index", 0))
    clear_self = kwargs.get("clear_self", True)

    if args and _is_state(args[0]):
        state = args[0]
        if len(args) >= 2:
            clear_index = args[1]
        return _clear_state(state, _level_index(clear_index), clear_self=clear_self)

    if args and isinstance(args[0], list):
        data = args[0]
        if len(args) >= 2:
            clear_index = args[1]
        index = _level_index(clear_index)
        if data and isinstance(data[0], Mapping) and "options" in data[0]:
            # 裸 levels 列表
            for depth, lvl in enumerate(data):
                if depth >= index:
                    lvl["options"] = []
                    lvl["error"] = None
                    lvl["loading"] = False
                    lvl["parent_value"] = None
                    lvl["generation"] = int(lvl.get("generation", 0)) + 1
            return data
        # 裸 value 列表
        return data[: max(0, index)] if clear_self else data[: index + 1]

    if args and isinstance(args[0], Mapping):
        state = _ensure_state(args[0])
        if len(args) >= 2:
            clear_index = args[1]
        return _clear_state(state, _level_index(clear_index), clear_self=clear_self)

    # 标量：返回空的选择值
    return []


def _clear_state(state: dict, index: int, clear_self: bool = True) -> dict:
    levels = state.get("levels") or []
    start = max(0, index) if clear_self else max(0, index + 1)
    if clear_self:
        state["value"] = list(state.get("value", []))[: max(0, index)]
    else:
        state["value"] = list(state.get("value", []))[: index + 1]

    for depth, lvl in enumerate(levels):
        if depth < start:
            continue
        lvl["options"] = []
        lvl["error"] = None
        lvl["loading"] = False
        lvl["parent_value"] = None
        lvl["request_generation"] = None
        lvl["generation"] = int(lvl.get("generation", 0)) + 1

    # 使被清空级别上的在途请求失效，并修正合并指示器。
    for request in state.get("requests", []):
        if request.get("status") == "pending" and _level_index(request.get("level", 0)) >= start:
            request["status"] = "cancelled"
    state["pending"] = sum(
        1 for request in state.get("requests", []) if request.get("status") == "pending"
    )
    _set_loading(state)
    return state


# ---------------------------------------------------------------------------
# 4. 确认按加载完成
# ---------------------------------------------------------------------------


def csc_confirm_after_load(*args: Any, **kwargs: Any) -> bool:
    """只有所有相关级别的加载都完成后才允许提交。

    加载中（含合并后的加载中）返回 ``False``；子级为空同样拒绝提交，
    避免把空子级送到服务端再吃一个字段校验错误。
    """
    if args and _is_state(args[0]):
        state = args[0]
        levels = state.get("levels") or []
        pending = int(state.get("pending", 0) or 0)
        if pending > 0 or any(bool(lvl.get("loading")) for lvl in levels):
            return False
        value = kwargs.get("value", state.get("value", []))
        required_depth = kwargs.get("required_depth")
        if required_depth is None:
            # 默认要求每一级都有值；没有选项的级别不强制（懒加载尚未展开）。
            required_depth = len(value)
        depth = int(required_depth or 0)
        if len(list(value or [])) < depth:
            return False
        # 更深一级已经加载出选项但没选，视为未完成。
        for depth_i in range(min(len(value), len(levels) - 1)):
            child = levels[depth_i + 1]
            if child.get("options") and not (depth_i + 1 < len(value) and value[depth_i + 1] not in (None, "")):
                return False
        return True

    if args and isinstance(args[0], Mapping):
        # 形如 {"loading": ..., "pending": ..., "value": ..., "options": [...]}
        payload = args[0]
        pending = int(payload.get("pending", 0) or 0)
        loading = bool(payload.get("loading", False))
        if pending > 0 or loading:
            return False
        if "value" in payload:
            needed = kwargs.get("required_depth", len(payload.get("value") or []))
            return len(list(payload.get("value") or [])) >= int(needed or 0)
        if "options" in payload:
            return bool(payload.get("options"))
        return True

    loading = kwargs.get("loading", False)
    pending = kwargs.get("pending", 0)
    if args:
        if isinstance(args[0], bool):
            loading = args[0]
        else:
            try:
                pending = int(args[0] or 0)
            except (TypeError, ValueError):
                pending = 0
    if len(args) >= 2 and isinstance(args[1], bool):
        loading = args[1]
    return not (bool(loading) or int(pending or 0) > 0)


# ---------------------------------------------------------------------------
# 5. 加载按合并指示
# ---------------------------------------------------------------------------


def csc_loading_merge(*args: Any, **kwargs: Any) -> bool:
    """把多级并发请求合并成一个加载状态。

    任何一级在加载，合并指示器即为 ``True``；请求全部结束才回到 ``False``，
    因此三级同时发请求时指示器不会随单个响应闪烁。
    """
    if args and _is_state(args[0]):
        state = args[0]
        merged = _merged_loading(state)
        state["loading"] = merged
        return merged

    if args and isinstance(args[0], (list, tuple)):
        levels = args[0]
        flags = []
        for lvl in levels:
            if isinstance(lvl, Mapping):
                flags.append(bool(lvl.get("loading")))
            else:
                flags.append(bool(lvl))
        return any(flags)

    if args and isinstance(args[0], Mapping):
        payload = args[0]
        return bool(payload.get("loading", False)) or int(payload.get("pending", 0) or 0) > 0

    # 标量视为在途请求数（0 = 空闲）
    pending = kwargs.get("pending")
    if pending is not None:
        return int(pending or 0) > 0
    if args:
        try:
            return int(args[0] or 0) > 0
        except (TypeError, ValueError):
            return bool(args[0])
    return False


# ---------------------------------------------------------------------------
# 6. 错误按字段映射
# ---------------------------------------------------------------------------


def csc_error_field(*args: Any, **kwargs: Any) -> Any:
    """把服务端错误映射回对应的级联级别。

    ``csc_error_field(error)`` 返回级别下标（无法识别时返回 ``-1``）；
    ``csc_error_field(state, error)`` 会写入该级 ``error`` 并返回 ``state``。
    支持 ``field`` 为 ``"province"``、``"city"``、``"address.city"``、
    ``"levels[1]"``、``1`` 等形态。
    """
    state = None
    error = None

    if args and _is_state(args[0]) and len(args) >= 2:
        state = args[0]
        error = args[1]
    elif len(args) >= 2 and isinstance(args[0], (list, tuple)):
        return _map_error_list(args[0], args[1])
    elif args and isinstance(args[0], Mapping):
        error = args[0]
    else:
        error = kwargs.get("error", kwargs.get("field", args[0] if args else None))

    if isinstance(error, Mapping):
        field = error.get("field", error.get("property", error.get("path", error.get("level", 0))))
        message = error.get("message", error.get("msg", ""))
    elif error is None:
        field, message = 0, ""
    else:
        field, message = error, kwargs.get("message", "")

    index = _level_index(field, default=-1)
    if index < 0:
        index = 0

    if state is not None:
        levels = state.get("levels") or []
        if index >= len(levels):
            levels.extend(_new_level() for _ in range(index + 1 - len(levels)))
        levels[index]["error"] = {
            "field": field,
            "level": index,
            "message": message,
        }
        return state

    return index


def _map_error_list(levels: list, error: Any) -> list:
    """错误列表 → 每个级别的 ``error`` 字段。"""
    errors = error if isinstance(error, (list, tuple)) else [error]
    for item in errors:
        if isinstance(item, Mapping):
            index = _level_index(item.get("field", item.get("property", 0)), default=0)
            if 0 <= index < len(levels):
                levels[index]["error"] = {
                    "field": item.get("field"),
                    "level": index,
                    "message": item.get("message", item.get("msg", "")),
                }
            elif index >= len(levels):
                levels.extend(_new_level() for _ in range(index + 1 - len(levels)))
                levels[index]["error"] = {"level": index, "message": item.get("message", "")}
    return levels


# ---------------------------------------------------------------------------
# 加载：发起请求，响应按代次落地
# ---------------------------------------------------------------------------


def load_cascader(*args: Any, **kwargs: Any) -> dict:
    """为某一级发起异步加载，并在响应到达时按代次校验后落地。

    ``load_cascader(state, level_index, parent_value, options=...)``

    * 父级值变化会自增该级 ``generation`` 并清空其后代；
    * 请求携带发起时的 ``request_generation``；
    * 提供 ``options``（列表或可调用对象）时同步落地，模拟响应到达；
    * 响应到达时代次不一致则丢弃并记入 ``requests`` 的 ``stale``。

    返回（可能新建的）``state``。
    """
    params = kwargs
    state = None
    level_index = 0
    parent_value = None
    loader = params.get("loader", params.get("fetch", params.get("options", params.get("data"))))

    if args and _is_state(args[0]):
        state = args[0]
        if len(args) >= 2:
            level_index = _level_index(args[1])
        if len(args) >= 3:
            parent_value = args[2]
    elif args and isinstance(args[0], Mapping):
        state = _ensure_state(args[0])
        if len(args) >= 2:
            level_index = _level_index(args[1])
    else:
        state = _new_state(levels=max(1, (args[1] if len(args) >= 2 else 1)))
        if args:
            state["value"] = [args[0]]
        if len(args) >= 2:
            level_index = _level_index(args[1])

    level_index = _level_index(params.get("level_index", params.get("index", level_index)))
    parent_value = params.get("parent_value", params.get("parent", parent_value))
    levels = state.setdefault("levels", [])
    while level_index >= len(levels):
        levels.append(_new_level())

    level = levels[level_index]
    parent_changed = parent_value is not None and level.get("parent_value", _MISSING) != parent_value
    if parent_changed:
        # 父级已变化：自增代次，本级旧选项与后代全部作废。
        level["generation"] = int(level.get("generation", 0)) + 1
        level["parent_value"] = parent_value
        level["options"] = []
        level["error"] = None
        _clear_descendants(state, level_index)
        state.setdefault("value", [])
        state["value"] = list(state["value"])[:level_index]

    request_generation = int(level.get("generation", 0))
    level["request_generation"] = request_generation
    level["loading"] = True
    level["error"] = None
    state.setdefault("requests", [])

    request = {
        "level": level_index,
        "parent_value": level.get("parent_value"),
        "generation": request_generation,
        "status": "pending",
    }
    state["requests"].append(request)
    state["pending"] = sum(1 for r in state["requests"] if r.get("status") == "pending")
    _set_loading(state)

    if loader is not None:
        try:
            data = loader() if callable(loader) else loader
        except Exception as exc:  # 请求失败 → 记录到字段
            data = None
            request["status"] = "failed"
            level["error"] = {
                "field": level_index,
                "level": level_index,
                "message": str(exc),
            }
        else:
            ok = csc_generation_check(state, level_index, request_generation) and (
                parent_value is None or level.get("parent_value") == parent_value
            )
            if ok:
                _apply_response(state, level_index, request_generation, data)
                request["status"] = "applied"
            else:
                request["status"] = "stale"
                request["stale"] = True
        state["pending"] = sum(1 for r in state["requests"] if r.get("status") == "pending")
        _set_loading(state)

    return state


def _clear_descendants(state: dict, level_index: int) -> None:
    levels = state.get("levels") or []
    for depth, lvl in enumerate(levels):
        if depth <= level_index:
            continue
        lvl["options"] = []
        lvl["loading"] = False
        lvl["error"] = None
        lvl["parent_value"] = None
        lvl["request_generation"] = None
        lvl["generation"] = int(lvl.get("generation", 0)) + 1


def _apply_response(
    state: dict,
    level_index: int,
    request_generation: int,
    data: Any,
    preserve_value: bool = False,
) -> None:
    """把响应数据写入指定级别；调用方应先做代次校验。"""
    levels = state.get("levels") or []
    level = _level_at(state, level_index)
    if level is None:
        return
    # 响应到达时再校验一次，防止中间被别的更新覆盖。
    if not csc_generation_check(state, level_index, request_generation):
        return
    level["options"] = list(data or [])
    level["request_generation"] = request_generation
    level["loading"] = False
    level["error"] = None
    if preserve_value:
        return
    if level_index + 1 < len(levels):
        _clear_descendants(state, level_index)


# ---------------------------------------------------------------------------
# 构建 / 渲染 / 校验
# ---------------------------------------------------------------------------


def build_cascader(*args: Any, **kwargs: Any) -> dict:
    """把嵌套树或扁平选项构造成级联选择器的初始状态。

    返回 ``{"tree": [...], "levels": [...], "value": [...], "state": {...}}``。
    """
    source = None
    value = kwargs.get("value", kwargs.get("values"))

    if args:
        source = args[0]
        if len(args) >= 2:
            value = args[1]

    tree = _normalize_tree(source if source is not None else kwargs.get("tree", []))
    depth = max(1, _tree_depth(tree), int(kwargs.get("levels_count", 1) or 1))
    state = _new_state(levels=depth)
    if tree:
        _apply_response(state, 0, state["levels"][0]["generation"], tree)
    if value:
        csc_backfill_by_value(state, list(value) if isinstance(value, (list, tuple)) else [value])

    return {
        "tree": tree,
        "levels": state["levels"],
        "value": state.get("value", []),
        "state": state,
    }


def _tree_depth(nodes: Any) -> int:
    if not isinstance(nodes, (list, tuple)) or not nodes:
        return 0
    depth = 0
    for node in nodes:
        if isinstance(node, Mapping):
            depth = max(depth, 1 + _tree_depth(_node_children(node)))
    return depth


def _normalize_tree(nodes: Any) -> list:
    if not isinstance(nodes, (list, tuple)):
        return []
    result = []
    for node in nodes:
        if not isinstance(node, Mapping):
            result.append({"label": str(node), "value": node, "children": [], "leaf": True})
            continue
        children = _normalize_tree(_node_children(node))
        normalized = dict(node)
        normalized["label"] = _node_label(node)
        normalized["value"] = _node_value(node)
        normalized["children"] = children
        normalized["leaf"] = not children
        result.append(normalized)
    return result


def render_cascader(*args: Any, **kwargs: Any) -> dict:
    """渲染一屏级联列。

    加载指示器按合并结果输出，避免三级并发时每级各闪一次。
    """
    state = None
    if args and _is_state(args[0]):
        state = args[0]
    else:
        state = _ensure_state(args[0] if args else kwargs.get("state"))

    levels = state.get("levels") or []
    merged_loading = csc_loading_merge(state)
    columns = []
    for index, level in enumerate(levels):
        columns.append(
            {
                "level": index,
                "parent_value": level.get("parent_value"),
                "options": [
                    _public_node(node)
                    for node in level.get("options", [])
                ],
                "loading": bool(level.get("loading")),
                "error": level.get("error"),
                "selected": state.get("value", [None] * (index + 1))[index]
                if index < len(state.get("value", []))
                else None,
            }
        )

    confirmable = csc_confirm_after_load(state)
    return {
        "columns": columns,
        "value": list(state.get("value", [])),
        "loading": merged_loading,
        "confirmable": confirmable,
        "errors": [col["error"] for col in columns if col["error"]],
    }


def _public_node(node: Mapping) -> dict:
    return {
        "label": _node_label(node),
        "value": _node_value(node),
        "leaf": bool(node.get("leaf", not _node_children(node))),
    }


def validate_cascader(*args: Any, **kwargs: Any) -> list:
    """校验选中值是否完整、且确实存在于当前各级选项中。

    返回错误列表；空列表表示通过。错误以字段形式给出，可直接交给
    ``csc_error_field``。
    """
    state = None
    value = None

    if args and _is_state(args[0]):
        state = args[0]
        value = args[1] if len(args) >= 2 else state.get("value", [])
    elif args and isinstance(args[0], Mapping):
        value = args[0].get("value")
    elif args and isinstance(args[0], (list, tuple)):
        value = args[0]
    else:
        value = kwargs.get("value", args[0] if args else [])

    required_depth = kwargs.get("required_depth")
    errors: list = []
    if value is None:
        value = []
    elif isinstance(value, Mapping):
        value = [value]
    elif not isinstance(value, (list, tuple)):
        value = [value]
    value = list(value)

    if required_depth is not None and len(value) < int(required_depth):
        errors.append(
            {
                "field": "cascader",
                "level": len(value),
                "message": f"请选择完整，至少 {required_depth} 级",
            }
        )

    if state is not None:
        levels = state.get("levels") or []
        for index, selected in enumerate(value):
            if selected in (None, ""):
                errors.append({"field": index, "level": index, "message": "该项不能为空"})
                continue
            level = _level_at(state, index)
            if level is None:
                continue
            if level.get("error"):
                continue
            if level.get("loading"):
                errors.append({"field": index, "level": index, "message": "选项加载中"})
                continue
            options = level.get("options") or []
            if options and _find_by_value(options, selected) is None:
                errors.append(
                    {
                        "field": index,
                        "level": index,
                        "message": f"选项 {selected!r} 不属于当前父级",
                        "value": selected,
                    }
                )
        # 已加载出子级选项却没有选中
        for index in range(min(len(value), len(levels) - 1)):
            child = levels[index + 1]
            if child.get("options") and not value[index + 1]:
                errors.append({"field": index + 1, "level": index + 1, "message": "请选择子级"})

    return errors


# ---------------------------------------------------------------------------
# 可观测：指标 / 审计 / 降级 / 确定性 / 回放
# ---------------------------------------------------------------------------


def metrics_cascader(*args: Any, **kwargs: Any) -> dict:
    """从状态或事件流统计竞态修复相关的指标。

    响应是否过期由代次/父级推断，不依赖事件自带的 ``stale`` 标记，
    因此同一事件流无论是否预先标注都会得到一致的统计。
    """
    events = _extract_events(args, kwargs)
    counters = {
        "requests": 0,
        "responses": 0,
        "stale_dropped": 0,
        "applied": 0,
        "failed": 0,
        "cancelled": 0,
        "loading_flips": 0,
        "confirm_blocked": 0,
        "stale_overrides_prevented": 0,
    }
    active: dict = {}
    previous_loading = False
    for event in events:
        kind = event.get("type", event.get("kind", ""))
        level = _level_index(event.get("level", event.get("level_index", 0)))
        generation = event.get("generation", event.get("request_generation"))
        parent = event.get("parent_value", event.get("parent"))
        if kind in ("request", "load"):
            counters["requests"] += 1
            active[level] = {"generation": generation, "parent_value": parent}
        elif kind in ("response", "loaded", "success", "stale"):
            counters["responses"] += 1
            pending = active.get(level)
            stale = (
                event.get("stale")
                or event.get("dropped")
                or pending is None
                or pending.get("generation") != generation
                or (parent is not None and pending.get("parent_value") not in (None, parent))
            )
            if stale:
                counters["stale_dropped"] += 1
                counters["stale_overrides_prevented"] += 1
            elif event.get("failed"):
                counters["failed"] += 1
            else:
                counters["applied"] += 1
                active.pop(level, None)
        elif kind in ("cancel", "cancelled"):
            counters["cancelled"] += 1
        elif kind == "confirm":
            if event.get("blocked"):
                counters["confirm_blocked"] += 1
        if "loading" in event:
            loading = bool(event.get("loading"))
            if loading != previous_loading:
                counters["loading_flips"] += 1
                previous_loading = loading
    counters["events"] = len(events)
    return counters


def _extract_events(args: tuple, kwargs: Mapping) -> list:
    if args and _is_state(args[0]):
        return list(args[0].get("events", args[0].get("requests", [])))
    if args and isinstance(args[0], (list, tuple)):
        return [e for e in args[0] if isinstance(e, Mapping)]
    if args and isinstance(args[0], Mapping):
        events = args[0].get("events", args[0].get("requests"))
        if isinstance(events, (list, tuple)):
            return [e for e in events if isinstance(e, Mapping)]
        return [args[0]]
    events = kwargs.get("events", [])
    return [e for e in events if isinstance(e, Mapping)] if isinstance(events, (list, tuple)) else []


def audit_cascader(*args: Any, **kwargs: Any) -> list:
    """审计响应是否越过了代次校验：列出可能覆盖新数据的旧响应。"""
    events = _extract_events(args, kwargs)
    findings: list = []
    active: dict = {}
    for position, event in enumerate(events):
        kind = event.get("type", event.get("kind", ""))
        level = _level_index(event.get("level", event.get("level_index", 0)))
        if kind in ("request", "load"):
            active[level] = {
                "generation": event.get("generation", event.get("request_generation")),
                "parent_value": event.get("parent_value", event.get("parent")),
            }
        elif kind in ("response", "loaded", "success", "stale"):
            response_gen = event.get("generation", event.get("request_generation"))
            response_parent = event.get("parent_value", event.get("parent"))
            expected = active.get(level)
            if expected is None:
                findings.append({"index": position, "level": level, "type": "orphan_response"})
                continue
            if response_gen is not None and expected.get("generation") not in (None, response_gen):
                findings.append(
                    {
                        "index": position,
                        "level": level,
                        "type": "stale_response",
                        "request_generation": response_gen,
                        "current_generation": expected.get("generation"),
                    }
                )
            if (
                response_parent is not None
                and expected.get("parent_value") is not None
                and response_parent != expected.get("parent_value")
            ):
                findings.append(
                    {
                        "index": position,
                        "level": level,
                        "type": "parent_mismatch",
                        "response_parent": response_parent,
                        "current_parent": expected.get("parent_value"),
                    }
                )
    if kwargs.get("raise_on_findings"):
        if findings:
            raise AssertionError(f"级联异步审计发现 {len(findings)} 处问题: {findings}")
    return findings


def fallback_cascader(*args: Any, **kwargs: Any) -> dict:
    """加载失败时用本地静态选项兜底，并清除该级错误。

    ``fallback_cascader(state, level_index, options=...)`` 返回 ``state``；
    未给 state 时返回一个带兜底选项的新状态。
    """
    state = None
    level_index = 0
    fallback = kwargs.get("fallback", kwargs.get("options", kwargs.get("data")))

    if args and _is_state(args[0]):
        state = args[0]
        if len(args) >= 2:
            level_index = _level_index(args[1])
        if len(args) >= 3:
            fallback = args[2]
    elif args and isinstance(args[0], Mapping):
        payload = args[0]
        state = _ensure_state(payload)
        level_index = _level_index(payload.get("level", payload.get("level_index", 0)))
        fallback = payload.get("fallback", fallback)
    else:
        state = _new_state(levels=max(1, (args[1] if len(args) >= 2 else 1)))
        if args:
            fallback = args[0]

    if fallback is not None and not isinstance(fallback, (list, tuple, Mapping)):
        # 标量兜底：视为单个选项值，包装成节点。
        fallback = [{"label": str(fallback), "value": fallback, "children": [], "leaf": True}]
    elif isinstance(fallback, Mapping):
        fallback = list(_node_children(fallback)) or [dict(fallback)]

    level_index = _level_index(kwargs.get("level_index", kwargs.get("index", level_index)))
    level = _level_at(state, level_index)
    if level is None:
        levels = state.setdefault("levels", [])
        while level_index >= len(levels):
            levels.append(_new_level())
        level = levels[level_index]

    was_fallback = bool(level.get("fallback"))
    level["options"] = list(fallback or [])
    level["error"] = None
    level["loading"] = False
    level["fallback"] = True
    state.setdefault("fallbacks", []).append(
        {"level": level_index, "options": list(fallback or []), "reused": was_fallback}
    )
    state["pending"] = max(0, int(state.get("pending", 0)) - 1)
    _set_loading(state)
    return state


def determinism_cascader(*args: Any, **kwargs: Any) -> list:
    """把事件流规范化为确定性序列，便于重放与快照比较。

    相同输入每次输出完全一致：按序稳定排序、字段顺序固定、无关字段剔除。
    """
    events = _extract_events(args, kwargs)
    normalized = []
    for position, event in enumerate(events):
        item = {
            "seq": _sort_key(event.get("seq", event.get("sequence", position))),
            "type": event.get("type", event.get("kind", "")),
            "level": _level_index(event.get("level", event.get("level_index", 0))),
            "generation": event.get("generation", event.get("request_generation")),
            "parent_value": event.get("parent_value", event.get("parent")),
            "value": _canonical_value(event.get("value")),
            "options": _canonical_options(_event_options(event)),
            "stale": bool(event.get("stale", event.get("dropped", False))),
        }
        normalized.append((_sort_key(item["seq"]), position, item))
    normalized.sort(key=lambda entry: (entry[0], entry[1]))
    return [entry[2] for entry in normalized]


def _canonical_value(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return [_canonical_value(item) for item in value]
    if isinstance(value, Mapping):
        return {str(key): _canonical_value(value[key]) for key in sorted(value)}
    return value


def _canonical_options(options: Iterable) -> list:
    return [
        _canonical_value(node) if isinstance(node, Mapping) else node
        for node in (options or [])
    ]


def _sort_key(value: Any) -> tuple:
    if isinstance(value, bool):
        return (0, str(value))
    if isinstance(value, (int, float)):
        return (0, str(value)) if not isinstance(value, int) else (0, f"{value:08d}")
    if isinstance(value, str):
        return (0, value)
    return (0, str(value))


def replay_cascader(*args: Any, **kwargs: Any) -> dict:
    """按确定性顺序重放事件流，产出最终选择器状态。

    响应只有在代次与父级都匹配时才落地；迟到的旧响应被丢弃，不会覆盖
    新省份的城市列表。事件类型支持 ``request``/``response``/``select``/
    ``clear``，响应事件也可带 ``options``/``data``。

    返回的状态额外带 ``discarded`` 计数，便于断言竞态确实被拦住。
    """
    events = determinism_cascader(*args, **kwargs)
    if args and isinstance(args[0], Mapping) and _is_state(args[0]):
        state = _clone(args[0])
        for level in state.get("levels", []):
            level["options"] = []
            level["loading"] = False
            level["request_generation"] = None
            level["parent_value"] = None
    else:
        state = _new_state(levels=max(1, _int_from_kwargs(kwargs, "levels", 1)))

    requests: dict = {}
    state["discarded"] = 0

    for event in events:
        kind = event["type"]
        level_index = event["level"]
        generation = event.get("generation")
        parent = event.get("parent_value")

        level = _level_at(state, level_index)
        if level is None:
            levels = state.setdefault("levels", [])
            while level_index >= len(levels):
                levels.append(_new_level())
            level = levels[level_index]

        if kind in ("request", "load"):
            # 父级变化 → 后代作废；代次以事件流里的值为准（请求携带的就是它）。
            if parent is not None and level.get("parent_value") != parent:
                _clear_descendants(state, level_index)
                level["parent_value"] = parent
            if generation is None:
                generation = int(level.get("generation", 0))
            level["generation"] = generation
            level["request_generation"] = generation
            level["loading"] = True
            level["options"] = []
            requests[level_index] = {
                "generation": generation,
                "parent_value": parent,
            }
        elif kind in ("response", "loaded", "success", "stale"):
            pending = requests.get(level_index)
            stale = (
                event.get("stale")
                or pending is None
                or pending["generation"] != generation
                or (
                    parent is not None
                    and pending.get("parent_value") not in (None, parent)
                )
            )
            if stale:
                state["discarded"] += 1
                continue
            state["value"] = list(state.get("value", []))[:level_index]
            _apply_response(state, level_index, int(generation), _event_options(event), preserve_value=True)
            requests.pop(level_index, None)
        elif kind in ("select", "change"):
            value = event.get("value")
            if isinstance(value, (list, tuple)):
                state["value"] = list(value)
            else:
                state["value"] = list(state.get("value", []))[:level_index] + [value]
            _clear_descendants(state, level_index)
        elif kind in ("clear", "clear_subtree"):
            _clear_state(state, level_index, clear_self=bool(event.get("clear_self", True)))
            requests.pop(level_index, None)

    for level_index, pending in requests.items():
        if pending.get("generation") == _level_at(state, level_index).get("request_generation"):
            _set_level_loading(state, level_index, True)
    _set_loading(state)
    return state

    state["pending"] = sum(1 for req in requests.values() if req.get("status") == "pending")
    _set_loading(state)
    return state


def _int_from_kwargs(kwargs: Mapping, key: str, default: int) -> int:
    try:
        return int(kwargs.get(key, default))
    except (TypeError, ValueError):
        return default


def _set_level_loading(state: dict, level_index: int, loading: bool) -> None:
    levels = state.setdefault("levels", [])
    while level_index >= len(levels):
        levels.append(_new_level())
    levels[level_index]["loading"] = loading


def _event_options(event: Mapping) -> list:
    for key in ("options", "data", "children", "result"):
        value = event.get(key)
        if isinstance(value, (list, tuple)):
            return list(value)
    return []


__all__ = [
    "csc_generation_check",
    "csc_backfill_by_value",
    "csc_clear_subtree",
    "csc_confirm_after_load",
    "csc_loading_merge",
    "csc_error_field",
    "load_cascader",
    "build_cascader",
    "render_cascader",
    "validate_cascader",
    "metrics_cascader",
    "audit_cascader",
    "fallback_cascader",
    "determinism_cascader",
    "replay_cascader",
]
