"""FastAPI 应用入口。启动: python run.py（自动建表 + 种子 + uvicorn）。"""
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from . import config
from .logging_config import setup_logging
from .api import (assets as assets_api, attribution as attribution_api,
                  editing as editing_api, publish as publish_api,
                  tags as tags_api, tasks as tasks_api, viral as viral_api)
from .database import Base, SessionLocal, engine

setup_logging()  # 日志系统（P3-3）：控制台 + backend/logs/app.log


@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        from .seed import seed_tags
        seed_tags(db)
    yield


app = FastAPI(title="抖音内容自动化生产系统", version="0.1.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=config.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(assets_api.router)
app.include_router(tags_api.router)
app.include_router(viral_api.router)
app.include_router(editing_api.router)
app.include_router(publish_api.router)
app.include_router(attribution_api.router)
app.include_router(tasks_api.router)

# 媒体文件静态访问（仅本机）
config.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
config.THUMB_DIR.mkdir(parents=True, exist_ok=True)
(config.DATA_DIR / "outs").mkdir(parents=True, exist_ok=True)
app.mount("/media", StaticFiles(directory=config.MEDIA_DIR), name="media")
app.mount("/thumbs", StaticFiles(directory=config.THUMB_DIR), name="thumbs")
app.mount("/outs", StaticFiles(directory=config.DATA_DIR / "outs"), name="outs")


@app.get("/api/health")
def health():
    return {"ok": True, "service": "dcc-backend", "status": "up"}
