# pairwise-cascader-async-race

## 领域

应用开发

## 主题

级联选择异步竞态

## 说明

请求按父级代次校验、回填按值匹配、清空按子树重置。

## 目录

- `fullstack/__init__.py`
- `fullstack/cascader.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_cascader.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
