"""仙宫云实例的 SSH 入口不通（平台没分配、或者一阵一阵地断）时，让 WWY 启动器改从 ComfyUI 的网页地址连进来。

只做一件事：把一条 WebSocket 原样接到这台机器自己的 SSH 服务（127.0.0.1:22）。登录照旧要实例的 SSH 密码，
这里不验证也看不到内容。只在仙宫云的容器里启用；自己的电脑和别的服务器上什么都不开。
"""
import asyncio
import os
import sys

SSH = ("127.0.0.1", 22)
BLOCK = 64 << 10


def on_cloud():
    return sys.platform.startswith("linux") and bool(os.environ.get("XGC_INSTANCE_ID") or os.path.isdir("/.xgcos"))


async def handle(request, address=SSH):
    from aiohttp import WSMsgType, web
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(*address), 5)
    except (OSError, asyncio.TimeoutError):
        return web.Response(status=503, text="ssh is not running")
    ws = web.WebSocketResponse(max_msg_size=4 << 20, compress=False)
    jobs = []
    try:
        await ws.prepare(request)

        async def down():
            while True:
                data = await reader.read(BLOCK)
                if not data:
                    return
                await ws.send_bytes(data)

        async def up():
            async for msg in ws:
                if msg.type != WSMsgType.BINARY:
                    return
                writer.write(msg.data)
                await writer.drain()

        jobs = [asyncio.ensure_future(down()), asyncio.ensure_future(up())]
        await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        writer.close()
        try:
            await ws.close()
        except Exception:
            pass
    return ws


def start(version):
    if not on_cloud():
        return
    from aiohttp import web
    from server import PromptServer
    routes = PromptServer.instance.routes

    @routes.get("/wwy_bridge/hello")
    async def hello(request):
        return web.json_response({"wwy_bridge": version, "relay": 1})

    @routes.get("/wwy_bridge/ssh")
    async def ssh(request):
        return await handle(request)
