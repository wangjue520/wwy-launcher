#!/bin/bash
set -euo pipefail
cd /root/ComfyUI
exec 9>/tmp/wwy-comfy.lock
flock -n 9 || exit 0
exec >/root/wwy-launch.log 2>&1
export HOME=/root PATH=/root/wwy-env/bin:/root/miniconda3/bin:/usr/local/cuda/bin:$PATH
export PYTHONUNBUFFERED=1 HF_HUB_DISABLE_TELEMETRY=1
timing(){ printf 'WWY_TIME %s %s\n' "$1" "$(date +%s.%N)"; }
timing launch
if [ ! -d /root/wwy-env ]; then
  timing unpack_begin
  echo "WWY ComfyUI · 正在离线解压运行环境"
  tmp=$(mktemp -d /root/.wwy-restore.XXXXXXXX)
  trap 'rm -rf -- "$tmp"' EXIT
  /root/miniconda3/bin/xz -dc -T10 --memlimit-decompress=4GiB /root/wwy-env.tar.xz | tar xf - -C "$tmp"
  test -x "$tmp/wwy-env/bin/python"
  mv -T "$tmp/wwy-env" /root/wwy-env
  rmdir "$tmp"
  trap - EXIT
  timing unpack_end
fi
timing static_begin
/root/miniconda3/bin/python -I /root/.wwy-offline/restore.py
timing static_end
timing main
# Keep this image independent of the launcher's SSH worker.
while IFS= read -r setting; do
    export "$setting"
done < <(/root/wwy-env/bin/python -I -S - <<'WWY_LIMITS'
import os
from pathlib import Path

def thread_limits(quota=Path("/sys/fs/cgroup/cpu.max"), cores=None):
    """Cap native pools only when the container has less CPU time than visible cores."""
    if cores is None:
        try:
            cores = len(os.sched_getaffinity(0))
        except (AttributeError, OSError):
            cores = os.cpu_count() or 1
    quota = Path(quota)
    base = quota.parent
    try:
        used, period = quota.read_text().split()
    except (OSError, ValueError):
        # v1 can mount cpu alone or together with cpuacct.
        for folder in (base, base/"cpu", base/"cpu,cpuacct", base/"cpuacct,cpu"):
            try:
                used = (folder/"cpu.cfs_quota_us").read_text()
                period = (folder/"cpu.cfs_period_us").read_text()
                break
            except OSError:
                continue
        else:
            return {}
    try:
        used, period = int(used), int(period)
    except ValueError:  # includes v2 "max"
        return {}
    if used <= 0 or period <= 0 or used >= cores*period:
        return {}
    count = str(max(1, min(8, used//period)))
    return dict(OMP_NUM_THREADS=count, MKL_NUM_THREADS=count, OPENBLAS_NUM_THREADS=count, OMP_WAIT_POLICY="PASSIVE")

for key, value in thread_limits().items():
    if key not in os.environ:
        print(key + "=" + value)
WWY_LIMITS
)
exec /root/wwy-env/bin/python main.py --listen 127.0.0.1 --port 8188 --disable-auto-launch
