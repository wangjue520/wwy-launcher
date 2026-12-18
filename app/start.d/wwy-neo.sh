#!/bin/bash
set -eu
cd /root/wwy-forge
export HOME=/root PYTHONUNBUFFERED=1 GRADIO_ANALYTICS_ENABLED=False
unset COMMANDLINE_ARGS GRADIO_SERVER_NAME GRADIO_SERVER_PORT GRADIO_SHARE
exec 9>/tmp/wwy-neo.lock
flock -n 9 || exit 0
exec >/root/wwy-launch.log 2>&1
args=(--api --port 7860 --skip-python-version-check --skip-prepare-environment)
if test -f extensions/ADetailer-Neo/preload.py; then args+=(--ad-no-huggingface); fi
# Keep this image independent of the launcher's SSH worker.
while IFS= read -r setting; do
    export "$setting"
done < <(/root/wwy-forge/venv-wwy/bin/python -I -S - <<'WWY_LIMITS'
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
exec /root/wwy-forge/venv-wwy/bin/python launch.py "${args[@]}"

