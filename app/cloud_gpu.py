"""开机 / 部署时选显卡和排队等库存。会产生计费，所以只有平台明确说没库存才重试。"""
import time

from cloud_transport import CloudError


class NotStarted(CloudError):
    """确定没有开机、也没有创建实例，不需要提醒核对计费。"""


def pick_gpus(req):
    """用户选的显卡，按顺序优先。空列表 = 沿用实例原来的显卡。"""
    picked = req.get("gpus") or ([req["gpu"]] if req.get("gpu") else [])
    if not isinstance(picked, (list, tuple)):
        raise CloudError("请选择显卡")
    return list(dict.fromkeys(str(g) for g in picked))


def wait_minutes(req):
    """排队等卡最多等几分钟，0 = 一直等。"""
    try:
        return min(1440, max(0, int(req.get("wait_minutes", 5))))
    except (TypeError, ValueError):
        raise CloudError("排队时长无效") from None


def gpu_names(gpus):
    return "、".join(str(g).replace("NVIDIA GeForce ", "") for g in gpus)


def no_stock(exc):
    return "可用GPU不足" in str(exc).replace(" ", "")


def unclear(exc):
    """请求可能到了平台，也可能没到。"""
    return any(x in str(exc) for x in ("连接或响应异常", "仙宫云 HTTP 5"))


GPUS = ("NVIDIA GeForce RTX 4090", "NVIDIA GeForce RTX 4090 D", "NVIDIA GeForce RTX 4090 D 48G")


def wait_stock(session, gpus, wait, minutes, submit, ready, idle):
    """按顺序问每种显卡，哪种先有就用哪种。只有平台明确说没库存才会继续等。
    minutes=0 一直等；ready() 返回 False 表示这一轮没法核对状态，先不提交。"""
    names = gpu_names(gpus) or "所选显卡"
    rounds = None if wait and not minutes else 1 + (minutes * 2 if wait else 0)
    count = 0
    # 查询本身也花时间，电脑还可能睡过去：到点以后绝不能再提交，那是要计费的
    until = time.monotonic() + minutes*60 + 5 if wait and minutes else None

    def late():
        return count and until is not None and time.monotonic() > until

    while True:
        if not count or not late() and ready():
            for gpu in gpus:
                session.check()
                if late():
                    break
                try:
                    return submit(gpu)
                except CloudError as exc:
                    if not no_stock(exc):
                        raise
        count += 1
        if rounds is not None and count >= rounds or late():
            if wait:
                raise NotStarted(f"排队 {minutes} 分钟，{names} 暂无库存，{idle}")
            raise NotStarted(f"{names} 暂无库存，{idle}。可以勾选「自动排队等卡」，或多选几种显卡")
        waited = count // 2
        session.report(f"排队等卡 · {names} · 第 {count} 次没有库存"
                    + (f" · 已等约 {waited} 分钟" if waited else "")
                    + (f"，最多 {minutes} 分钟" if minutes else ""))
        try:
            session.wait(30)
        except CloudError:
            if session.cancel.is_set():
                raise NotStarted("已取消排队，" + idle) from None
            raise


def boot_existing(session, info, wait_gpu, gpus=(), minutes=5):
    """开机；可以换显卡，也可以排队等库存。"""
    iid, own = info["id"], info.get("gpu_model")
    gpus = list(gpus) or [own]
    if any(g != own and g not in GPUS for g in gpus):
        raise CloudError("请选择显卡")
    if not info.get("retain") and gpus != [own]:
        raise CloudError("只有关机时保留了磁盘的实例才能换显卡")
    fixed = ("image_id", "gpu_model", "gpu_used", "price_per_hour")
    signature = tuple(info.get(k) for k in fixed)

    def ready():
        try:
            now = session.api.instance(iid)
        except CloudError as exc:
            if unclear(exc):
                return False
            raise
        if now.get("status") not in ("shutdown", "stopped") or not now.get("retain"):
            raise CloudError("实例状态已变，已停止等待，请刷新")
        if signature != tuple(now.get(k) for k in fixed):
            raise CloudError("镜像、显卡或报价已变化，已停止等待，请重新核对")
        return True

    def submit(gpu):
        # 不换卡就不传型号，平台按关机时的型号和数量开机
        body = {"id": iid} if gpu == own else {"id": iid, "gpu_model": gpu}
        if gpu != own:
            session.report("开机并换成 " + gpu_names([gpu]))
        session.api.call("instance/boot", body)

    wait_stock(session, gpus, wait_gpu, minutes, submit, ready, "尚未开机")


def reserve(session, spec, request_id, profile):
    # Called under the admission lock. Legacy callers don't send an intent ID.
    task = session._context.get()
    fingerprint = request_id or (spec, profile)
    if any(t.deployment == fingerprint for t in session._tasks.values() if t is not task):
        return False
    task.deployment = fingerprint
    return True


def submit_deploy(session, spec, wait_gpu, gpus=(), minutes=5):
    def existing():
        rows = session.api.call("instances").get("list")
        if not isinstance(rows, list):
            raise CloudError("未取得实例列表，已停止部署")
        return {row["id"] for row in rows}
    before = existing() if wait_gpu else None

    def ready():
        try:
            now = existing()
        except CloudError as exc:
            if unclear(exc):
                return False
            raise
        if now - before:
            raise CloudError("等待期间实例列表已变化，多出了新实例，已停止排队，请刷新确认")
        return True

    def submit(gpu):
        session.report("正在提交部署请求，请勿重复提交")
        return session.api.call("instance/deploy", dict(spec, gpu_model=gpu)).get("id")

    return wait_stock(session, list(gpus) or [spec["gpu_model"]], wait_gpu, minutes, submit, ready, "没有创建实例")
