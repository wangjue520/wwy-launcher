# -*- coding: utf-8 -*-
"""
pywebview 版启动器的 JS 桥接层（原来的 webview_api.py，按业务拆成了这个包）。

前端（web/index.html）通过 window.pywebview.api.* 调用这里的方法；
长时间任务（部署/下载/反推/批量查询）都在后台线程里跑，进度和日志通过
_emit() -> window.App.onEvent({scope, type, ...}) 推送给前端。

线程模型：
  - pywebview 会在自己的线程里执行 js_api 方法，短操作（读写配置、扫目录）
    直接同步返回；
  - 长操作一律 spawn 一个 daemon 线程并立即返回 {"ok": True}，后续状态全部
    走事件推送，前端不会卡住；
  - 部署中途需要用户决策（venv 版本不一致）时，用 _ask() 发事件给前端并
    阻塞等待，前端弹窗后调用 answer(ask_id, value) 解除阻塞。

进程管理不再用 QProcess，改用 subprocess.Popen + 读取线程；
杀进程树沿用 taskkill /F /T（QProcess.kill 杀不到孙进程的老坑不变）。

怎么分的：
  common        公共常量和小工具（路径、分支 / 仓库常量、扩展目录、预览图文件）
  core          LauncherApi 本体：事件推送、配置、系统对话框、拖放、一键启动
  deploy        环境部署（Forge 系）      deploy_comfy  共享缓存 / 实例登记 / ComfyUI 部署
  amd           A 卡 ROCm                 instances     实例管理
  outputs       输出管理器                civitai       Civitai / LiblibAI 下载
  browser       内置浏览器逛 C 站         pagebrowser   打开网页用哪个浏览器
  h3            H3 视频模型下载           catalog       常用模型一键下载
  models        模型管理                  library       共享模型库 / LoRA 自动整理
  plugins       插件管理                  versions      本体版本管理
  trainer       LoRA 训练器               wd14 / vlm    图片反推
  imageinfo     图片信息                  send          发送到 WebUI / ComfyUI
  selfupdate    启动器自更新              perf          性能监控
  diag          报错诊断                  link          局域网 / 广域网联动
  pack          整合包                    labs          实验室（实验功能的开关）
  torchup       ComfyUI 的 torch 换成 CUDA 13 版 / 换回旧版

约定（加新功能照这个来）：
  - 接口函数写成模块顶层的 def _api_xxx(self, ...)，在该模块末尾的 API 表里登记
    {"前端调用的名字": 函数}；本文件统一把它们挂到 LauncherApi 上。两个模块登记同一个名字会直接报错。
  - 用本模块里的名字直接写；用 common 里的名字 from launcher_api.common import；
    用别的模块里的名字写成 api_<模块>.<名字>（from launcher_api import plugins as api_plugins）。
    后一种是调用时才取属性，所以模块之间互相引用不怕循环导入，测试打桩也只要换定义的那一处。
  - 模块顶层（导入时就执行的代码）别引用 common 以外的模块，否则导入顺序会出问题。
  - 单个模块别再长成几千行：一块业务大了就再拆一个模块，加进下面的 MODULES。
"""
from launcher_api import common
from launcher_api import core
from launcher_api import deploy
from launcher_api import deploy_comfy
from launcher_api import amd
from launcher_api import instances
from launcher_api import outputs
from launcher_api import civitai
from launcher_api import browser
from launcher_api import pagebrowser
from launcher_api import h3
from launcher_api import catalog
from launcher_api import models
from launcher_api import library
from launcher_api import plugins
from launcher_api import versions
from launcher_api import trainer
from launcher_api import wd14
from launcher_api import vlm
from launcher_api import imageinfo
from launcher_api import send
from launcher_api import selfupdate
from launcher_api import perf
from launcher_api import diag
from launcher_api import link
from launcher_api import cloud
from launcher_api import pack
from launcher_api import labs
from launcher_api import torchup
from launcher_api.core import LauncherApi

MODULES = (
    common, core, deploy, deploy_comfy, amd, instances, outputs, civitai, browser, pagebrowser, h3, catalog, models, library,
    plugins, versions, trainer, wd14, vlm, imageinfo, send, selfupdate, perf, diag, link, cloud, pack, labs,
    torchup,
)


def _attach():
    """把各模块 API 表里的函数挂成 LauncherApi 的方法"""
    seen = {}
    for mod in MODULES:
        for name, fn in getattr(mod, "API", {}).items():
            if name in seen or LauncherApi.__dict__.get(name, fn) is not fn:
                raise RuntimeError(
                    f"接口名 {name} 重复：{mod.__name__} 和 {seen.get(name, core.__name__)} 都有")
            seen[name] = mod.__name__
            setattr(LauncherApi, name, fn)


_attach()

__all__ = ["LauncherApi", "MODULES"]
