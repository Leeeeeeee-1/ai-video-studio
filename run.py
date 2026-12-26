#!/usr/bin/env python3
"""启动视频制作工作台。"""
import argparse
import sys
import uvicorn

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="视频制作工作台")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--reload", action="store_true")
    a = ap.parse_args()
    print(f"\n  视频制作工作台 → http://{a.host}:{a.port}\n")
    uvicorn.run("app.main:app", host=a.host, port=a.port, reload=a.reload, log_level="info")
