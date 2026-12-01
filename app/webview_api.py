# -*- coding: utf-8 -*-
"""
兼容入口：实现已经按业务拆进 launcher_api/ 包（原来这里是一个一万多行的文件）。

留着这个名字是因为老代码和测试都写 `import webview_api as wa`，再用 wa.xxx 取函数、
用 mock.patch.object(wa, "xxx", ...) 打桩。这里把它们原样接到真正定义的模块上：
  - 读 wa.xxx：到定义它的模块里现取（所以看到的永远是当前值）；
  - 写 wa.xxx = v（patch 进场）：写到所有持有这个名字的模块里，并记下原值；
  - 删 wa.xxx（patch 退场）：把记下的原值放回去。

新代码不要再往这里加东西，也不用经过这里：直接 `from launcher_api import plugins`，
打桩也直接打在定义的模块上。
"""
import sys
import types

import launcher_api

_OWNERS = {}        # 名字 → 持有它的模块（定义的那个，以及 from-import 了它的那些）
for _m in launcher_api.MODULES:
    for _k in vars(_m):
        if not (_k.startswith("__") and _k.endswith("__")):
            _OWNERS.setdefault(_k, []).append(_m)
_SAVED = {}         # 名字 → 每次写入前的快照（栈）：[[(模块, 原值), ...], ...]
_MISSING = object()


class _Compat(types.ModuleType):
    def __getattr__(self, name):            # 只有自己没有这个属性时才会走到这里
        for m in _OWNERS.get(name, ()):
            try:
                return getattr(m, name)
            except AttributeError:
                continue
        raise AttributeError(f"module 'webview_api' has no attribute {name!r}")

    def __setattr__(self, name, value):
        owners = _OWNERS.get(name)
        if not owners:
            return super().__setattr__(name, value)
        _SAVED.setdefault(name, []).append([(m, vars(m).get(name, _MISSING)) for m in owners])
        for m in owners:
            setattr(m, name, value)

    def __delattr__(self, name):
        owners = _OWNERS.get(name)
        if not owners:
            return super().__delattr__(name)
        stack = _SAVED.get(name)
        if not stack:
            for m in owners:
                vars(m).pop(name, None)
            return
        for m, old in stack.pop():
            if old is _MISSING:
                vars(m).pop(name, None)
            else:
                setattr(m, name, old)

    def __dir__(self):
        return sorted(set(super().__dir__()) | set(_OWNERS))


sys.modules[__name__].__class__ = _Compat
