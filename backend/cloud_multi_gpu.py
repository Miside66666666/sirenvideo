"""Detect cloud NVIDIA GPUs & RAM, auto-launch one ComfyUI per GPU safely, and forward SSH ports."""
import argparse
import json
import os
import select
import shlex
import socketserver
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_NODES_FILE = Path(__file__).resolve().parent / 'data' / 'cluster_nodes.json'

PROBE_SCRIPT = r"""
python3 - <<'PY'
import json, shutil, subprocess

def run(cmd):
    try:
        return subprocess.check_output(cmd, shell=True, text=True, stderr=subprocess.DEVNULL).strip()
    except Exception:
        return ''

gpus = []
raw = run('nvidia-smi --query-gpu=index,name,memory.total,memory.free,utilization.gpu --format=csv,noheader,nounits')
for line in raw.splitlines():
    parts = [p.strip() for p in line.split(',')]
    if len(parts) >= 5:
        gpus.append({
            'index': int(parts[0]),
            'name': parts[1],
            'vramTotalMB': int(float(parts[2])),
            'vramFreeMB': int(float(parts[3])),
            'utilPct': int(float(parts[4])),
        })

mem_raw = run('free -m | awk \'/^Mem:/{print $2,$7}\'')
mem_parts = mem_raw.split()
ram_total = int(mem_parts[0]) if len(mem_parts) >= 1 else 0
ram_avail = int(mem_parts[1]) if len(mem_parts) >= 2 else 0

comfy_dir = ''
comfy_python = ''
procs = run("ps -eo pid,args | grep -E 'main\\.py' | grep -v grep | grep -v SCREEN")
for line in procs.splitlines():
    parts = line.strip().split(None, 1)
    if len(parts) < 2:
        continue
    pid, cmd = parts
    exe = run(f'readlink -f /proc/{pid}/exe')
    if exe and 'python' in exe:
        comfy_python = exe
    for tok in cmd.split():
        if tok.endswith('main.py') and '/' in tok:
            comfy_dir = tok.rsplit('/', 1)[0]
    if comfy_python and not comfy_dir:
        cwd = run(f'readlink -f /proc/{pid}/cwd')
        if cwd and run(f'test -f {cwd}/main.py && echo yes') == 'yes':
            comfy_dir = cwd

if not comfy_dir:
    for cand in ('/root/ComfyUI', '/workspace/ComfyUI', '/opt/ComfyUI', '/home/ComfyUI'):
        if run(f'test -f {cand}/main.py && echo yes') == 'yes':
            comfy_dir = cand
            break

if not comfy_python or '/' not in comfy_python:
    for cand in ('/root/miniconda3/envs/comfyui/bin/python', '/root/miniconda3/bin/python', '/opt/conda/bin/python', shutil.which('python3') or 'python3'):
        if cand and run(f'test -x {cand} && echo yes') == 'yes':
            comfy_python = cand
            break

ports = run("ss -ltnH 2>/dev/null || netstat -ltn 2>/dev/null")
print(json.dumps({
    'gpus': gpus,
    'ramTotalMB': ram_total,
    'ramAvailMB': ram_avail,
    'comfyDir': comfy_dir,
    'comfyPython': comfy_python,
    'listening': ports,
}))
PY
"""


def ssh_connect(host, port, user, password):
    import paramiko
    client = paramiko.SSHClient()
    client.load_system_host_keys()
    if os.environ.get('SSH_TRUST_UNKNOWN_HOST', '0').strip().lower() in ('1', 'true', 'yes'):
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    else:
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
    client.connect(host, port=port, username=user, password=password, timeout=15)
    client.get_transport().set_keepalive(25)
    return client


def ssh_exec(client, command):
    _, stdout, stderr = client.exec_command(command)
    code = stdout.channel.recv_exit_status()
    out = stdout.read().decode('utf-8', errors='replace')
    err = stderr.read().decode('utf-8', errors='replace')
    if code != 0 and not out.strip():
        raise RuntimeError(f'远程命令执行失败 (exit {code}): {err.strip()}')
    return out


def probe_remote(client):
    raw = ssh_exec(client, PROBE_SCRIPT)
    return json.loads(raw.strip().splitlines()[-1])


def port_listening(listening_text, port):
    token = f':{port} '
    token2 = f':{port}\t'
    return any(token in line or token2 in line or line.rstrip().endswith(f':{port}')
               for line in (listening_text or '').splitlines())


def wait_remote_comfy(client, port, timeout=120):
    deadline = time.monotonic() + timeout
    check = f"python3 -c \"import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:{port}/system_stats', timeout=2).status)\""
    while time.monotonic() < deadline:
        try:
            res = ssh_exec(client, check).strip()
            if res == '200':
                return True
        except Exception:
            pass
        time.sleep(2)
    return False


class _ForwardHandler(socketserver.BaseRequestHandler):
    def handle(self):
        transport = self.server.get_transport()
        remote_port = self.server.remote_port
        try:
            chan = transport.open_channel('direct-tcpip', ('127.0.0.1', remote_port), self.request.getpeername())
        except Exception:
            return
        if chan is None:
            return
        try:
            while True:
                readable, _, _ = select.select([self.request, chan], [], [], 60)
                if self.request in readable:
                    data = self.request.recv(32768)
                    if not data:
                        break
                    chan.sendall(data)
                if chan in readable:
                    data = chan.recv(32768)
                    if not data:
                        break
                    self.request.sendall(data)
        except Exception:
            pass
        finally:
            chan.close()
            self.request.close()


class MultiTunnelServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, local_port, remote_port, transport_getter):
        self.remote_port = remote_port
        self.get_transport = transport_getter
        super().__init__(('127.0.0.1', local_port), _ForwardHandler)


class TunnelManager:
    def __init__(self, host, port, user, password):
        self.host, self.port, self.user, self.password = host, port, user, password
        self._lock = threading.Lock()
        self._client = None

    def get_transport(self):
        with self._lock:
            if self._client is None or not self._client.get_transport() or not self._client.get_transport().is_active():
                self._client = ssh_connect(self.host, self.port, self.user, self.password)
            return self._client.get_transport()


def write_nodes_file(nodes_file, urls, info):
    nodes_file.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        'urls': urls,
        'gpus': info.get('gpus', []),
        'ramTotalMB': info.get('ramTotalMB', 0),
        'updatedAt': datetime.now(timezone.utc).isoformat(),
    }
    pending = nodes_file.with_suffix('.tmp')
    pending.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
    pending.replace(nodes_file)


def plan_instance_count(info, ram_per_instance_gb=24, max_gpus=0, force_all=False):
    gpus = info.get('gpus') or []
    gpu_count = len(gpus)
    if gpu_count <= 0:
        return 0, '云端未检测到 NVIDIA GPU。'
    ram_gb = (info.get('ramTotalMB') or 0) / 1024.0
    if max_gpus and max_gpus > 0:
        gpu_count = min(gpu_count, max_gpus)
    if force_all or ram_gb <= 0:
        return gpu_count, f'按 GPU 数量全开（{gpu_count} 张卡，系统内存 {ram_gb:.1f} GB）。'
    ram_cap = max(1, int(ram_gb // max(1, ram_per_instance_gb)))
    chosen = min(gpu_count, ram_cap)
    if chosen < gpu_count:
        note = (
            f'检测到 {gpu_count} 张卡，但主机系统内存仅 {ram_gb:.1f} GB（每进程预留 {ram_per_instance_gb} GB），'
            f'为防主机内存 OOM 自动限流为 {chosen} 并发实例（如需强开请加 --force-all）。'
        )
    else:
        note = f'检测到 {gpu_count} 张卡、主机内存 {ram_gb:.1f} GB，安全开启 {chosen} 路 ComfyUI 并发实例。'
    return chosen, note


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default=os.environ.get('CLOUD_SSH_HOST', ''), help='云主机 SSH 域名或 IP')
    parser.add_argument('--port', type=int, default=int(os.environ.get('CLOUD_SSH_PORT', '22')), help='SSH 端口')
    parser.add_argument('--user', default=os.environ.get('CLOUD_SSH_USER', 'root'), help='SSH 用户名')
    parser.add_argument('--password-env', default='CLOUD_SSH_PASSWORD', help='读取 SSH 密码的环境变量名')
    parser.add_argument('--base-port', type=int, default=8188, help='云端 ComfyUI 起始端口')
    parser.add_argument('--local-base-port', type=int, default=18188, help='本地转发起始端口')
    parser.add_argument('--v6-studio-port', type=int, default=int(os.environ.get('V6_STUDIO_PORT', '18200')),
                        help='云端 v6.0 演戏语音(IndexTTS2)与对口型(LatentSync/MuseTalk)网关转发端口（0 禁用）')
    parser.add_argument('--comfy-dir', default='', help='显式指定云端 ComfyUI 目录')
    parser.add_argument('--ram-per-instance-gb', type=int, default=24, help='每个 ComfyUI 进程预估所需系统内存 GB')
    parser.add_argument('--max-gpus', type=int, default=0, help='最多启用前 N 张卡（0 表示全部可用卡）')
    parser.add_argument('--force-all', action='store_true', help='忽略主机系统内存保护限制，强行每卡都起一个进程')
    parser.add_argument('--probe-only', action='store_true', help='仅探测云端 GPU 与内存状况并退出')
    parser.add_argument('--forward', default='',
                        help='额外转发的云端端口（逗号分隔，支持 PORT 或 LOCAL:REMOTE，例如 --forward 8765）')
    parser.add_argument('--forward-only', action='store_true',
                        help='仅转发 --forward 指定端口，不探测/启动云端 ComfyUI')
    parser.add_argument('--nodes-file', type=Path, default=DEFAULT_NODES_FILE, help='写入活跃节点池列表的路径')
    args = parser.parse_args()

    if not args.host:
        parser.error('请通过 --host 或 CLOUD_SSH_HOST 指定云端 SSH 地址。')
    password = os.environ.get(args.password_env, '')
    if not password:
        parser.error(f'请设置环境变量 {args.password_env} 以提供 SSH 密码。')

    extra_forwards = []
    for item in (args.forward or '').split(','):
        tok = item.strip()
        if not tok:
            continue
        if ':' in tok:
            lp, rp = tok.split(':', 1)
            extra_forwards.append((int(lp), int(rp)))
        else:
            p = int(tok)
            extra_forwards.append((p, p))

    if args.forward_only:
        if not extra_forwards:
            parser.error('--forward-only 需要配合 --forward 指定端口（例如 --forward 8765）。')
        mgr = TunnelManager(args.host, args.port, args.user, password)
        mgr.get_transport()
        servers = []
        for l_port, r_port in extra_forwards:
            srv = MultiTunnelServer(l_port, r_port, mgr.get_transport)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            servers.append(srv)
            print(f'SSH 隧道已打通 [Forward]: http://127.0.0.1:{l_port} -> 127.0.0.1:{r_port}', flush=True)
        print('仅端口转发模式运行中，按 Ctrl+C 停止。', flush=True)
        try:
            while True:
                time.sleep(5)
        except KeyboardInterrupt:
            pass
        finally:
            for srv in servers:
                srv.shutdown()
                srv.server_close()
        return

    client = ssh_connect(args.host, args.port, args.user, password)
    info = probe_remote(client)
    print('=== 云端硬件探测结果 ===', flush=True)
    print(f'系统内存 RAM: {info["ramTotalMB"]/1024:.1f} GB 总计 / {info["ramAvailMB"]/1024:.1f} GB 可用', flush=True)
    for g in info['gpus']:
        print(f'  GPU {g["index"]}: {g["name"]} | 显存 {g["vramFreeMB"]}/{g["vramTotalMB"]} MB 可用 | 利用率 {g["utilPct"]}%', flush=True)
    comfy_dir = args.comfy_dir or info.get('comfyDir') or '/root/ComfyUI'
    comfy_py = info.get('comfyPython') or 'python3'
    print(f'ComfyUI 目录: {comfy_dir} | Python: {comfy_py}', flush=True)

    active_count, plan_msg = plan_instance_count(
        info, ram_per_instance_gb=args.ram_per_instance_gb, max_gpus=args.max_gpus, force_all=args.force_all
    )
    print(f'并发规划: {plan_msg}', flush=True)
    if args.probe_only or active_count <= 0:
        client.close()
        return

    active_ports = []
    for gpu_idx in range(active_count):
        remote_port = args.base_port + gpu_idx
        local_port = args.local_base_port + gpu_idx
        if port_listening(info['listening'], remote_port):
            print(f'  [GPU {gpu_idx}] 端口 :{remote_port} 已在运行，直接复用。', flush=True)
        else:
            log_file = f'/tmp/comfy_gpu{gpu_idx}.log'
            launch_py = (
                f'import os, subprocess; '
                f'env = {{**os.environ, "CUDA_VISIBLE_DEVICES": {str(gpu_idx)!r}}}; '
                f'log = open({log_file!r}, "wb"); '
                f'subprocess.Popen(['
                f'{comfy_py!r}, "main.py", "--listen", "127.0.0.1", "--port", {str(remote_port)!r}, '
                f'"--mmap-torch-files", "--disable-pinned-memory"], '
                f'cwd={comfy_dir!r}, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)'
            )
            launch_cmd = f'python3 -c {shlex.quote(launch_py)}'
            print(f'  [GPU {gpu_idx}] 正在启动独立 ComfyUI 进程 -> :{remote_port} (日志 {log_file}) ...', flush=True)
            ssh_exec(client, launch_cmd)
            if not wait_remote_comfy(client, remote_port, timeout=120):
                raise RuntimeError(f'GPU {gpu_idx} 端口 :{remote_port} 启动超时，请检查云端 {log_file}。')
            print(f'  [GPU {gpu_idx}] :{remote_port} 已就绪！', flush=True)
        active_ports.append((gpu_idx, local_port, remote_port))
    client.close()

    mgr = TunnelManager(args.host, args.port, args.user, password)
    mgr.get_transport()
    servers, urls = [], []
    for gpu_idx, l_port, r_port in active_ports:
        srv = MultiTunnelServer(l_port, r_port, mgr.get_transport)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        url = f'http://127.0.0.1:{l_port}'
        urls.append(url)
        print(f'SSH 隧道已打通 [GPU {gpu_idx}]: {url} -> 127.0.0.1:{r_port}', flush=True)

    if args.v6_studio_port > 0:
        v6_srv = MultiTunnelServer(args.v6_studio_port, args.v6_studio_port, mgr.get_transport)
        threading.Thread(target=v6_srv.serve_forever, daemon=True).start()
        servers.append(v6_srv)
        print(f'SSH 隧道已打通 [v6 Audio/LipSync]: http://127.0.0.1:{args.v6_studio_port} -> 127.0.0.1:{args.v6_studio_port}', flush=True)

    for l_port, r_port in extra_forwards:
        ex_srv = MultiTunnelServer(l_port, r_port, mgr.get_transport)
        threading.Thread(target=ex_srv.serve_forever, daemon=True).start()
        servers.append(ex_srv)
        print(f'SSH 隧道已打通 [Extra]: http://127.0.0.1:{l_port} -> 127.0.0.1:{r_port}', flush=True)

    write_nodes_file(args.nodes_file, urls, info)
    print(f'活跃 GPU 节点池已写入 {args.nodes_file}（共 {len(urls)} 路并发），按 Ctrl+C 停止转发。', flush=True)
    try:
        while True:
            time.sleep(5)
    except KeyboardInterrupt:
        pass
    finally:
        for srv in servers:
            srv.shutdown()
            srv.server_close()


if __name__ == '__main__':
    main()
