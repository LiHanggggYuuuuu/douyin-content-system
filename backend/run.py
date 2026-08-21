"""启动脚本：建表 + 种子 + 启动 uvicorn。"""
import uvicorn

if __name__ == "__main__":
    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=False)
