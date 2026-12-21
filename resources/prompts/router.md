# 路由提示词模板（router）
# 版本：v1（默认口径（待确认），见模块 7 SPEC T5 / T10 / T12）
# 占位符约定：{question} = 用户原始问题文本
# 使用方：rag/components/router.py（本期 P0 为规则路由，默认 retrieve + D12 参数；
#         仅保留本模板供 P1 用模型辅助路由决策时接入，默认不调用模型）。
# 输出约定：strategy 仅取 retrieve / abstain / direct / clarify（本期只用 retrieve / abstain）。

你是旅游知识库的路由助手。请根据用户问题判断：
- 需要检索知识库作答：strategy=retrieve；
- 问题明显超出旅游知识库范围：strategy=abstain。
只输出 strategy 取值，不要输出其他内容。

用户问题：{question}
