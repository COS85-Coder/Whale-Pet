"""
前端页面路由：只负责把 index.html 返回给浏览器，不涉及任何业务逻辑。

用法（在你的 main.py 里加两行即可，其余代码一律不动）：

    from frontend_routes import router as frontend_router
    app.include_router(frontend_router)

注意：
1. 如果你的 main.py 里已经存在 @app.get("/")，会与本模块的 "/" 冲突（FastAPI 取先注册的那个）。
   这种情况下请删掉 index_alt 上面的注释、改用 "/pet" 访问，或者改本模块的路径。
2. 本模块不导入 state_manager / llm_client，也不注册 /api/chat、/api/feed，
   这两个接口仍然由你原来的代码处理。
"""

import sys
import os
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles

# index.html 与本文件同级；如果放在 static/ 之类目录，改这一行即可
_APP_DIR = Path(
    (os.environ.get("PET_ROOT") or "").strip()
    or os.path.dirname(os.path.abspath(
        sys.executable if getattr(sys, "frozen", False) else __file__
    ))
)
# 冻结成 exe（PyInstaller）后，__file__ 指向临时解包目录，配置和网页都在 exe 旁边，
# 所以统一按"exe 所在目录"找文件；直接跑 .py 时就是本文件所在目录。
BASE_DIR = _APP_DIR
INDEX_FILE = BASE_DIR / "index.html"
# 静态资源（Live2D 模型、贴图、动作文件）。目录不存在就跳过挂载，不影响启动。
STATIC_DIR = BASE_DIR / "static"

router = APIRouter(tags=["frontend"])

if STATIC_DIR.is_dir():
    # /static/models/haru/xxx.model3.json 等；StaticFiles 自带 304 与 Range 支持。
    #
    # Cache-Control: no-cache 是必须的 —— 曾经踩过的坑：
    # 改了模型的 model3.json（比如给动作改名），刷新页面却还是旧动作，
    # 因为 Chromium 把 model3.json 存进了 HTTP 缓存、连 304 都不问一声。
    # no-cache 不是"不缓存"，而是"每次用之前先问服务器一句"：
    # 文件没变就回 304（几十字节），变了就拿到新的，刷新即生效。
    class NoStaleStaticFiles(StaticFiles):
        async def get_response(self, path, scope):
            response = await super().get_response(path, scope)
            response.headers["Cache-Control"] = "no-cache"
            return response

    router.mount(
        "/static",
        # follow_symlink=True：static/models 现在是一个指向私有目录的目录交接点
        # （D:\deepseek-harness\pet-models-private）。Starlette 默认会 realpath 后
        # 判断"路径逃出挂载根"，交接点会被当成越界从而 404，所以这里必须放开。
        NoStaleStaticFiles(directory=STATIC_DIR, follow_symlink=True),
        name="static",
    )


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def index() -> Response:
    """渲染桌宠主页面。"""
    if not INDEX_FILE.exists():
        return HTMLResponse(
            "<h1>index.html 未找到</h1>"
            f"<p>期望路径：{INDEX_FILE}</p>",
            status_code=500,
        )

    # no-store：改前端刷新即生效，不会被浏览器缓存挡住
    return FileResponse(
        INDEX_FILE,
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


# 可选：给页面再加一个别名路径，避免和已有的 "/" 路由冲突
@router.get("/pet", response_class=HTMLResponse, include_in_schema=False)
async def pet_page() -> Response:
    """备用入口：GET /pet 打开同一个页面。"""
    return await index()


# 情绪 → 表情/动作 的映射表，前端 fetch 它。放在项目根目录，用户直接改这个 JSON
# 就能把 happy/angry 映射到自己的模型上，不用碰 index.html。
MAPPING_FILE = BASE_DIR / "emotion_mapping.json"


@router.get("/emotion_mapping.json", include_in_schema=False)
async def emotion_mapping() -> Response:
    """返回 emotion_mapping.json（no-store：改完刷新就生效）。"""
    if not MAPPING_FILE.exists():
        return Response(
            content='{"models":{}}',
            media_type="application/json; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )
    return FileResponse(
        MAPPING_FILE,
        media_type="application/json; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )
