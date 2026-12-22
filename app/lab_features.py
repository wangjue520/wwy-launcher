# -*- coding: utf-8 -*-
"""
实验室：还在试验的新功能的清单和开关（界面在「启动器设置 → 实验室」）。

加一个新的实验功能：
  1. 在下面的 FEATURES 里加一条（key 定了就别改，用户的开关按它存在 config 的 "labs" 里）
  2. 代码里用 lab_features.is_on(cfg, "key") 判断开没开
  3. 开关切换时要马上做点什么 / 有附带的按钮：在 launcher_api/labs.py 的 ON_CHANGE / ACTIONS 里登记
功能稳定后想转正：把 default 改成 True，或者从这里拿掉、去掉代码里的判断。

每条的字段：
  key      存配置用的名字
  title    界面上的名字
  since    哪个版本加的
  summary  一句话：打开后会怎样
  details  几行补充说明（适用场景、代价、限制）
  default  默认开不开（实验功能一般 False）
  actions  附带的按钮 [{"id", "label"}]，点了调 launcher_api/labs.py 的 ACTIONS[key][id]
"""

FEATURES = [
    {
        "key": "vram_yield",
        "title": "显存自动让路",
        "since": "3.2.014",
        "summary": "同时开着图片反推和 WebUI / ComfyUI，或者同时开着好几个实例时：谁要干活，闲着的就先把显存让出来",
        "details": [
            "实例开始出图 → 启动器的反推模型马上释放，其它闲着的实例把模型从显卡挪回内存",
            "启动器要反推 → 闲着的 WebUI / ComfyUI 把模型挪回内存；正在出图的不动",
            "被让出显存的实例下次出图会自动把模型搬回显卡，比重新从硬盘读快，但比一直占着要多等几秒",
            "只管启动器自己启动的本机实例；打开开关前就在运行的实例要重启一次才生效",
        ],
        "default": False,
        "actions": [{"id": "free_all", "label": "现在就释放全部显存"}],
    },
    {
        "key": "xgc_cloud",
        "title": "仙宫云",
        "since": "4.0.000",
        "summary": "没有好显卡也能用：在启动器里租仙宫云的显卡，ComfyUI、Forge Neo 和 LoRA 训练器都能在云端跑，用法跟本机一样",
        "details": [
            "打开后侧栏出现「本地 / 仙宫云」切换，粘贴仙宫云的访问令牌就能登录；第一次打开会自动装几十 MB 的组件",
            "云端实例由仙宫云按时间收费。关掉启动器、切回本地、关掉这个开关都不会关机，用完要点「停止」",
            "能管实例开关机、模型和插件上传下载、输出自动同步到本机；可以同时连好几台实例",
            "上传模型会同时开很多条连接直传，不需要别的账号；云端已有的同一文件直接跳过",
            "还在试验：同时部署多台、没有库存时排队换卡、X/Y/Z 图表还没有充分测过",
        ],
        "default": False,
        "actions": [],
    },
]

_BY_KEY = {f["key"]: f for f in FEATURES}


def known(key):
    return key in _BY_KEY


def is_on(cfg, key):
    f = _BY_KEY.get(key)
    if f is None:
        return False
    v = ((cfg or {}).get("labs") or {}).get(key)
    return bool(f.get("default")) if v is None else bool(v)


def set_on(cfg, key, on):
    """改开关（只改内存里的 cfg，存盘由调用方做）。不认识的功能返回 False"""
    if key not in _BY_KEY:
        return False
    labs = dict(cfg.get("labs") or {})
    labs[key] = bool(on)
    cfg["labs"] = labs
    return True


def listing(cfg):
    """给界面的清单：每条带上现在开没开"""
    return [{"key": f["key"], "title": f["title"], "since": f.get("since") or "", "summary": f.get("summary") or "",
             "details": list(f.get("details") or []), "actions": list(f.get("actions") or []),
             "on": is_on(cfg, f["key"])} for f in FEATURES]
