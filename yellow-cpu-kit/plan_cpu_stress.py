#!/usr/bin/env python3
"""Read Linux host resources; write a conservative plan. Never starts workloads."""
import argparse
import datetime
import json
import math
import os
import pathlib
import shlex

GIB = 1024 ** 3
MIB = 1024 ** 2


def parse_cpus(value):
    result = set()
    for part in value.strip().split(','):
        if not part:
            continue
        bounds = part.split('-')
        if len(bounds) == 1:
            result.add(int(bounds[0]))
        elif len(bounds) == 2:
            start, end = map(int, bounds)
            if start < 0 or end < start or end > 1048576:
                raise ValueError('invalid CPU range')
            result.update(range(start, end + 1))
        else:
            raise ValueError('invalid CPU list')
    if not result or min(result) < 0:
        raise ValueError('empty/negative CPU list')
    return result


def calculate(total, available, cores, max_memory=None):
    if total <= 0 or available <= 0 or available > total or cores <= 0:
        raise ValueError('invalid resource inputs')
    reserve = max(4 * GIB, int(total * 0.20))
    budget = min(int(total * 0.60), int(available * 0.70), available - reserve)
    if max_memory is not None:
        if max_memory <= 0:
            raise ValueError('memory cap must be positive')
        budget = min(budget, max_memory)
    budget = budget // GIB * GIB
    if budget < 4 * GIB:
        raise ValueError('不足4GiB保守压测预算：等待空闲或重新规划，不启动压测')
    # Reduce rank duplication on high-core-count / low-memory systems.
    rank_cap = max(1, int(0.15 * budget) // (128 * MIB))
    ranks = max(n for n in range(1, cores + 1) if cores % n == 0 and n <= rank_cap)
    threads = cores // ranks
    p = max(n for n in range(1, math.isqrt(ranks) + 1) if ranks % n == 0)
    q = ranks // p
    # Explicit planning allowances, not measured peak-memory guarantees.
    overhead = ranks * 128 * MIB + cores * 8 * MIB + GIB
    hpl_room = int(budget * 0.65) - overhead
    hpcg_room = int(budget * 0.60) - overhead
    if min(hpl_room, hpcg_room) <= 0:
        raise ValueError('核数/进程开销超出保守预算，请用--cpu-list减少本次测试核数')
    n = math.isqrt(hpl_room // 10) // 256 * 256
    grid = 8
    while ranks * 1536 * (grid + 8) ** 3 <= hpcg_room:
        grid += 8
    if n < 4096 or grid < 16:
        raise ValueError('可用问题规模过小，请等待内存释放或减少测试核数')
    return dict(memory_limit_bytes=budget, host_reserve_bytes=reserve,
                cores=cores, mpi_ranks=ranks, threads_per_rank=threads,
                hpl_n=n, hpl_nb=256, hpl_p=p, hpl_q=q,
                hpcg_nx=grid, hpcg_ny=grid, hpcg_nz=grid,
                hpcg_runtime_seconds=3600, protection_timeout='2h',
                allowance_bytes=overhead,
                hpl_planned_bytes=10 * n * n + overhead,
                hpcg_planned_bytes=1536 * ranks * grid ** 3 + overhead)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--out', required=True, help='new output directory, must not exist')
    ap.add_argument('--cpu-list', help='optional allowed CPU subset, e.g. 0-47,64-111')
    ap.add_argument('--max-memory-gib', type=float, help='additional administrator/parent-cgroup cap')
    args = ap.parse_args()
    if not hasattr(os, 'sched_getaffinity'):
        raise SystemExit('请在最终Linux宿主机运行，不在Windows或下载存储机运行')
    online = parse_cpus(pathlib.Path('/sys/devices/system/cpu/online').read_text())
    allowed = online & set(os.sched_getaffinity(0))
    if args.cpu_list:
        requested = parse_cpus(args.cpu_list)
        if not requested.issubset(allowed):
            raise SystemExit('--cpu-list包含离线或当前会话不允许的CPU')
        allowed = requested
    selected = []
    seen = set()
    for cpu in sorted(allowed):
        top = pathlib.Path('/sys/devices/system/cpu') / ('cpu%d' % cpu) / 'topology'
        try:
            key = (int((top / 'physical_package_id').read_text()),
                   int((top / 'core_id').read_text()))
        except (OSError, ValueError):
            raise SystemExit('无法可靠读取物理核拓扑；先由Codex核对lscpu再规划')
        if min(key) < 0:
            raise SystemExit('物理核拓扑未知，不能自动按全核规划')
        if key not in seen:
            seen.add(key)
            selected.append(cpu)
    memory = {}
    for line in pathlib.Path('/proc/meminfo').read_text().splitlines():
        fields = line.split()
        if fields[0] in ('MemTotal:', 'MemAvailable:'):
            memory[fields[0][:-1]] = int(fields[1]) * 1024
    cap = None if args.max_memory_gib is None else int(args.max_memory_gib * GIB)
    plan = calculate(memory['MemTotal'], memory['MemAvailable'], len(selected), cap)
    plan.update(timestamp=datetime.datetime.now().astimezone().isoformat(),
                mem_total_bytes=memory['MemTotal'], mem_available_bytes=memory['MemAvailable'],
                cpu_list=','.join(map(str, selected)), cpu_selection='one hardware thread per physical core',
                status='PLAN_ONLY_NOT_RUN',
                note='启发式保守规划，非OOM保证；启动前核对Docker父cgroup/NUMA及其他作业')
    out = pathlib.Path(args.out)
    out.mkdir(parents=True, exist_ok=False)
    (out / 'plan.json').write_text(json.dumps(plan, ensure_ascii=False, indent=2) + '\n')
    env = dict(CM_CPUS=plan['cpu_list'], CM_CORES=plan['cores'],
               CM_MEM_BYTES=plan['memory_limit_bytes'], CM_RANKS=plan['mpi_ranks'],
               CM_THREADS=plan['threads_per_rank'], CM_HPL_N=plan['hpl_n'],
               CM_HPL_NB=256, CM_HPL_P=plan['hpl_p'],
               CM_HPL_Q=plan['hpl_q'], CM_GRID=plan['hpcg_nx'])
    (out / 'plan.env').write_text(''.join('export %s=%s\n' % (k, shlex.quote(str(v))) for k, v in env.items()))
    service = dict(cpuset=plan['cpu_list'], cpus=float(plan['cores']),
                   mem_limit=plan['memory_limit_bytes'], memswap_limit=plan['memory_limit_bytes'],
                   shm_size='2gb', restart='no',
                   environment={'OMP_DYNAMIC': 'FALSE'},
                   logging={'driver': 'json-file', 'options': {'max-size': '10m', 'max-file': '3'}})
    # JSON is valid YAML and accepted as a Compose override.
    (out / 'limits.yml').write_text(json.dumps({'services': {'catmonitor-stress-cpu': service}}, indent=2) + '\n')
    print(json.dumps(plan, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
