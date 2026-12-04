"""python -m server 入口：启动爱莉希雅 HTTP 服务（默认 127.0.0.1:8765，
可用 DH_HTTP_HOST / DH_HTTP_PORT 调整监听地址与端口）。"""
from server.http_api import main

main()
