"""模型 provider。

`app.provider.openai` 是真实实现（F-60），`app.provider.fake` 只用于测试与无模型验证。
不在这里预导入子模块，保持与 `app.context` / `app.store` 相同的约定。
"""
