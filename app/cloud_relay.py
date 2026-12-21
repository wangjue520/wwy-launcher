"""ModelScope account and temporary private repositories. Runs on the PC only."""
from contextlib import contextmanager, suppress
import re
import time
from urllib.parse import unquote, urljoin, urlsplit
import uuid

import requests

from cloud_transport import CloudError, transfer_text

ENDPOINT = "https://modelscope.cn"
METHODS = ("auto", "modelscope", "direct", "oss", "hf")
LABELS = {"modelscope": "魔搭中转", "direct": "多连接直传", "oss": "OSS 中转", "hf": "HF 中转"}


class CleanupError(CloudError):
    """Never mask cleanup failures by falling back to direct upload or by cancellation."""


def safe_error(exc, token):
    return transfer_text(str(exc), token) if isinstance(exc, CloudError) else type(exc).__name__


def _contains_token(url, token):
    return not token or any(token in x for x in (url, unquote(url), unquote(unquote(url))))


def _client(token):
    try:
        from modelscope_hub import HubApi
    except ImportError:
        raise CloudError("缺少魔搭组件，请在「启动器设置 → 实验室」里把仙宫云关掉再打开，会自动补装") from None
    return HubApi(token=token, endpoint=ENDPOINT)


@contextmanager
def _account(token):
    api = _client(token)
    try:
        yield api
    finally:
        with suppress(Exception):
            api.openapi.close()
        with suppress(Exception):
            api.legacy._session.close()


def username(token):
    if not token:
        return ""
    try:
        with _account(token) as api:
            name = api.whoami().username
            if re.fullmatch(r"[\w.-]{1,128}", name) and name not in (".", "..") and token not in name:
                return name
    except CloudError as exc:
        message = safe_error(exc, token)
        if message != str(exc):
            raise CloudError(message) from None
        raise
    except Exception:
        pass
    raise CloudError("令牌无效或没有创建私有仓库权限")


def _ticket(repo, token, name="payload.bin"):
    # Resolve the authenticated request here. Only an HTTPS object URL ever
    # crosses SSH stdin. Do not forward cookies, the SDK token or local paths.
    url = f"{ENDPOINT}/api/v1/models/{repo}/repo?Revision=master&FilePath={name}"
    with requests.get(url, headers={"Authorization": "Bearer " + token},
                      stream=True, allow_redirects=False, timeout=(8, 30)) as r:
        target = urljoin(url, r.headers.get("Location", ""))
        parts = urlsplit(target)
        host = parts.hostname or ""
        if (not r.is_redirect or parts.scheme != "https" or parts.username is not None
                or not host.endswith((".modelscope.cn", ".aliyuncs.com", ".aliyuncs.com.cn"))
                or _contains_token(target, token)):
            raise CloudError("魔搭没有返回可安全使用的临时下载地址")
        return target


_usable = {}         # 用户 -> (时间, 能不能用)
USABLE_TTL = 6 * 3600


def usable(token, user):
    """
    魔搭还给不给「免令牌的临时下载地址」。2026-12 起带令牌请求私有仓库的文件会直接返回内容、不再跳转，
    云端拿不到能用的地址，中转必然失败（文件白传一遍再退回直传）。上传前拿中转仓库里现成的 README.md 探一下，
    结果记 6 小时；魔搭哪天恢复跳转，这里会自动重新用上。
    """
    if not token or not user:
        return False
    hit = _usable.get(user)
    if hit and time.monotonic() - hit[0] < USABLE_TTL:
        return hit[1]
    ok = False
    try:
        _ticket(user + "/" + REPO, token, "README.md")
        ok = True
    except CloudError:
        ok = False
    except Exception:
        return False          # 网络问题：不记结果，下次再探
    _usable[user] = (time.monotonic(), ok)
    return ok


NO_TICKET = "魔搭现在不给临时下载地址了（带令牌请求会直接返回文件内容），中转用不了，这次不经魔搭"


class _Meter:
    def __init__(self, stream, report, size):
        self.stream, self.report, self.size = stream, report, size
        self.start = time.monotonic()
        self.last = self.done = 0

    def __len__(self):
        return self.size

    def read(self, n=-1):
        data = self.stream.read(n)
        if not data:
            return data
        self.done += len(data)
        now = time.monotonic()
        if now - self.last > .3 or self.done == self.size:
            self.last = now
            rate = self.done / (1 << 20) / max(.001, now-self.start)
            self.report(f"魔搭中转 · 上传 {self.done/self.size:.0%} · {rate:.2f} MB/s")
        return data


def _upload(api, repo, path, report, name="payload.bin"):
    # SDK 0.7.3 otherwise attempts a *second* create with default visibility.
    # Scope both changes to this one per-transfer client, never a global patch.
    api.uploader._create_repo_fn = None
    put = api.legacy.upload_blob

    def measured(upload_url, data, size, **kwargs):
        return put(upload_url=upload_url, data=_Meter(data, report, size), size=size, **kwargs)

    api.legacy.upload_blob = measured
    api.upload_file(repo, "model", str(path), name, revision="master", disable_tqdm=True)


REPO = "wwy-transfer"   # 每个账号一个固定的私有中转仓库，只建一次


def _is_private(api, repo):
    info = api.get_repo(repo, "model")
    # OpenAPI can report visibility without the companion boolean.
    private = info.private is True or (info.private is None and
              getattr(info.visibility, "name", None) == "PRIVATE")
    return private and not info.gated


_verified = {}       # 仓库 -> 上次确认「存在且私有」的时间


def _ready_repo(api, repo, report):
    if time.monotonic()-_verified.get(repo, -1e9) < 1800:
        return
    if not api.repo_exists(repo, "model"):
        report("魔搭中转 · 创建私有中转仓库（只需一次）")
        api.create_repo(repo, "model", visibility="private")
    if not _is_private(api, repo):
        raise CloudError("魔搭中转仓库 " + repo + " 不是私有，已中止上传。请在魔搭网页改为私有")
    _verified[repo] = time.monotonic()


def _remove(api, repo, name):
    for wait in (0, 2, 5):
        time.sleep(wait)
        try:
            api.delete_files(repo, "model", [name], commit_message="wwy: cleanup")
            return True
        except Exception:
            continue
    return False


def modelscope(path, token, user, receive, report):
    """魔搭中转：文件放进固定私有仓库的 tmp/<随机名>，云端下载完只删这个文件。
    删整个仓库要「删除仓库」权限，普通 SDK 令牌没有；删文件只要写权限。"""
    repo = user + "/" + REPO
    name = "tmp/" + uuid.uuid4().hex + ".bin"
    if not usable(token, user):
        raise CloudError(NO_TICKET)
    try:
        with _account(token) as api:
            _ready_repo(api, repo, report)
            report("魔搭中转 · 上传 0% · 0 MB/s")
            uploaded = False
            try:
                _upload(api, repo, path, report, name)
                uploaded = True
                receive(_ticket(repo, token, name))
            except BaseException:
                if uploaded:
                    with suppress(Exception):
                        api.delete_files(repo, "model", [name], commit_message="wwy: cleanup")
                raise
            # 传到云端以后再删中转文件；删不掉不影响已经到云端的文件，只提示
            if not _remove(api, repo, name):
                raise CleanupError("已传到云端，但魔搭中转仓库 " + repo + " 里的临时文件没删掉，可在魔搭网页删除 " + name)
    except CloudError as exc:
        message = safe_error(exc, token)
        if message != str(exc):
            raise CloudError(message) from None
        raise
    except Exception:
        _verified.pop(repo, None)
        # SDK / HTTP exceptions can contain headers or a signed URL.
        raise CloudError("魔搭中转失败") from None
