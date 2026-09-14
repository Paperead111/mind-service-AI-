"""天气查询技能：真实 API 工具（Open-Meteo，无需密钥）。"""

import httpx

WEATHER_CODES = {
    0: "晴", 1: "基本晴朗", 2: "多云", 3: "阴",
    45: "雾", 48: "雾凇",
    51: "毛毛雨", 53: "毛毛雨", 55: "毛毛雨", 61: "小雨", 63: "中雨", 65: "大雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒",
    80: "阵雨", 81: "阵雨", 82: "强阵雨",
    95: "雷暴", 96: "雷暴伴冰雹", 99: "强雷暴伴冰雹",
}


def get_weather(args):
    city = str((args or {}).get("city", "")).strip()
    if not city:
        return "（没有提供城市名）"
    try:
        geo = httpx.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": city, "count": 1, "language": "zh"},
            timeout=10)
        geo.raise_for_status()
        results = (geo.json() or {}).get("results") or []
        if not results:
            return f"（没查到「{city}」这个地方）"
        loc = results[0]
        name = loc.get("name") or city
        w = httpx.get(
            "https://api.open-meteo.com/v1/forecast",
            params={"latitude": loc["latitude"], "longitude": loc["longitude"],
                    "current_weather": True},
            timeout=10)
        w.raise_for_status()
        cur = (w.json() or {}).get("current_weather") or {}
        code = int(cur.get("weathercode", -1))
        desc = WEATHER_CODES.get(code, f"代码{code}")
        return (f"{name} 当前：{desc}，{cur.get('temperature', '?')}°C，"
                f"风速 {cur.get('windspeed', '?')}km/h")
    except Exception as exc:
        return f"（天气查询失败：{exc}）"
