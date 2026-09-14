---
name: 记忆检索
description: 从记忆库检索与某个话题相关的记忆
triggers:
  - 还记得吗
  - 你记得
  - 查一下记忆
tools:
  - name: memory_recall
    description: 从记忆库检索与某个话题相关的记忆，返回检索到的内容
    parameters:
      type: object
      properties:
        query:
          type: string
          description: 要检索的话题或关键词
      required: [query]
---
## 使用说明
- 需要记忆事实时，调用工具 memory_recall 查询
- 用检索到的内容回答；没搜到就如实说"没搜到"，不编造
