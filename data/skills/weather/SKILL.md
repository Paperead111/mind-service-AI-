---
name: 天气查询
description: 查询某城市当前天气（真实 API，Open-Meteo，无需密钥）
triggers:
  - 天气
  - 几度
  - 下雨吗
tools:
  - name: get_weather
    description: 查询一个城市的当前天气（温度、风速、天气状况）
    parameters:
      type: object
      properties:
        city:
          type: string
          description: 城市名，如 北京、上海
      required: [city]
---
## 使用说明
- 对方问天气时，调用工具 get_weather 获取真实数据
- 用自己的话转述结果，不要照念数字
