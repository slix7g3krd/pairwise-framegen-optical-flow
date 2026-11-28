# pairwise-framegen-optical-flow

## 领域

游戏、图形与多媒体

## 主题

帧生成插帧的光流遮挡与 UI 分层

## 说明

UI 图层分离、双向一致性遮挡、时间戳重排。

初始状态下 `graphics/framegen.py` 中所有函数抛出 `NotImplementedError`，测试全部失败。
修复实现后运行：

```bash
python -m pytest -q
```

期望全部通过。
