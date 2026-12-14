# -*- coding: utf-8 -*-
"""
自然语言反推（「图片反推」页；本地模型 / 云端 API，和 LoRA 训练器同一套）。
"""
import vlm_caption_core as vc
import vlm_caption_service as vcs

from launcher_api import trainer as api_trainer
from launcher_api import labs as api_labs


def _caption_svc(self):
    if self._caption is None:
        def torch_tag():
            try:
                return api_trainer._trainer_gpu_torch(self)
            except Exception:
                return "cu128"
        self._caption = vcs.CaptionService(
            self._emit, lambda: self.cfg, lambda: api_trainer._trainer_root(self), torch_tag=torch_tag,
            spawn=lambda fn, name: self._spawn(fn, name=name),
            claim_vram=lambda log: api_labs._vram(self).claim_for_caption(log))
        api_labs._vram_autostart(self)
    return self._caption


def _api_caption_info(self):
    try:
        return {"ok": True, **_caption_svc(self).info()}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def _api_caption_prepare(self, model_key, quant="auto"):
    return _caption_svc(self).prepare(model_key, quant or "auto")


def _api_caption_run(self, images, opts):
    return _caption_svc(self).run(images, opts or {})


def _api_caption_release(self):
    return _caption_svc(self).release("已释放显存")


def _api_caption_cancel(self):
    return _caption_svc(self).cancel_all()


def _api_caption_test_api(self, api):
    return vc.test_api(dict(api or {}))


# 挂到 LauncherApi 上的方法：前端的 window.pywebview.api.<名字> → 这里的函数（launcher_api/__init__.py 统一挂）
API = {
    "caption_info": _api_caption_info,
    "caption_prepare": _api_caption_prepare,
    "caption_run": _api_caption_run,
    "caption_release": _api_caption_release,
    "caption_cancel": _api_caption_cancel,
    "caption_test_api": _api_caption_test_api,
}
