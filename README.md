# pairwise-cascader-async-race

## 领域

应用开发

## 主题

级联选择异步竞态

## 说明

请求按父级代次校验、回填按值匹配、清空按子树重置。

## 目录

- `fullstack/__init__.py`
- `fullstack/cascader.py`：15 个函数，围绕同一份选择器状态提供加载、回填、
  清空、渲染、校验与可观测能力
- `tests/test_cascader.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 状态模型

选择器是一份可序列化的 `dict`，`value` 存每一级选中的**值**（不是名称），
`levels` 每项记录该级选项的父级值、代次、加载与错误。节点形如
`{"label": "浙江", "value": "zj", "children": [...]}`：`label` 只用于展示，
判定、回填、校验一律用 `value`。

## 六个修复点

| 函数 | 问题 | 做法 |
| --- | --- | --- |
| `csc_generation_check` | 旧省份响应晚到覆盖新列表 | 请求携带发起时的 `generation`，响应落地前比对当前代次与 `parent_value`，不匹配即丢弃 |
| `csc_backfill_by_value` | 重名城市按名称匹配到错误项 | 逐级在兄弟节点里按 `value` 查找，名字相同也能各归各位 |
| `csc_clear_subtree` | 清空父级后子级仍显示旧选项 | 清空该级及全部后代，自增代次使在途请求作废，截断 `value` |
| `csc_confirm_after_load` | 加载中点确认提交空子级 | 有任何在途/加载中请求即拒绝；要求的级数未选满同样拒绝 |
| `csc_loading_merge` | 三级并发时指示器闪烁 | 每级保留自己的加载标志，合并结果单独存 `state["loading"]`，全部结束才归零 |
| `csc_error_field` | 服务端校验失败界面无提示 | 把 `city` / `address.district` / `levels[1]` 等字段映射回级别，写入该级 `error`，渲染层据此提示 |

配合函数：`load_cascader` 发起请求并按代次落地；`build_cascader` 由树构造
初始状态；`render_cascader` 输出各列与合并加载状态；`validate_cascader`
校验值是否属于当前选项；`replay_cascader` / `determinism_cascader` 重放
事件流（返回 `discarded` 计数）；`metrics_cascader` / `audit_cascader`
统计与审计过期响应；`fallback_cascader` 加载失败时用本地选项兜底。

## 运行

```bash
python -m pytest -q
```

15 个用例全部通过。
