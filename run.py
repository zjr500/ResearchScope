import uvicorn

if __name__ == "__main__":
    print("=" * 62)
    print("  科研知识管理与智能研究平台 启动中...")
    print("  浏览器访问地址: http://127.0.0.1:8000")
    print("  API 接口文档:   http://127.0.0.1:8000/docs")
    print("=" * 62)
    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=True)
