"""事件与会话存储。

M0 为内存态实现（`app.store.memory`）；M1 的 F-35 起服务默认用 SQLite（`app.store.sqlite`），
两者实现同一接口（`app.store.base.EventStore`）。
不在这里预导入子模块，保持与 `app.context` 相同的约定。
"""
