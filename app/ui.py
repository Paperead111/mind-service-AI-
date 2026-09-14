"""浏览器界面：/ 根路径提供聊天面板（单页 HTML，无构建步骤）。"""
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse

STATIC_DIR = Path(__file__).resolve().parent / "static"

ui_router = APIRouter()


@ui_router.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC_DIR / "index.html")
