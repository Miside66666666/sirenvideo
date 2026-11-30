"""Push local Story-Rework code, sample workflow, and asset library to the cloud host via SFTP."""
import argparse
import os
import posixpath
import stat
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
PROJECT_DIR = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import cloud_multi_gpu
from scripts.cloud_probe import load_dotenv

SKIP_DIRS = {'__pycache__', '.git', 'node_modules', '.venv', 'logs'}


def ensure_remote_dir(sftp, remote_dir):
    parts = []
    cur = remote_dir
    while cur and cur != '/':
        parts.append(cur)
        cur = posixpath.dirname(cur)
    for d in reversed(parts):
        try:
            sftp.stat(d)
        except OSError:
            try:
                sftp.mkdir(d)
            except OSError:
                pass


def push_tree(sftp, local_root: Path, remote_root: str, include_exts=None):
    uploaded = 0
    skipped = 0
    if not local_root.exists():
        return uploaded, skipped
    for root, dirs, files in os.walk(local_root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        rel_dir = Path(root).relative_to(local_root).as_posix()
        r_dir = remote_root if rel_dir == '.' else posixpath.join(remote_root, rel_dir)
        ensure_remote_dir(sftp, r_dir)
        for fname in files:
            if fname.endswith(('.pyc', '.part', '.tmp', '-wal', '-shm')):
                continue
            if include_exts and Path(fname).suffix.lower() not in include_exts:
                continue
            l_path = Path(root) / fname
            r_path = posixpath.join(r_dir, fname)
            l_stat = l_path.stat()
            need = True
            try:
                r_stat = sftp.stat(r_path)
                if r_stat.st_size == l_stat.st_size and int(r_stat.st_mtime) >= int(l_stat.st_mtime) - 2:
                    need = False
            except OSError:
                pass
            if need:
                sftp.put(str(l_path), r_path)
                sftp.utime(r_path, (l_stat.st_atime, l_stat.st_mtime))
                uploaded += 1
            else:
                skipped += 1
    return uploaded, skipped


def main():
    load_dotenv(PROJECT_DIR / '.env')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default=os.environ.get('CLOUD_SSH_HOST', ''))
    parser.add_argument('--port', type=int, default=int(os.environ.get('CLOUD_SSH_PORT', '22')))
    parser.add_argument('--user', default=os.environ.get('CLOUD_SSH_USER', 'root'))
    parser.add_argument('--password-env', default='CLOUD_SSH_PASSWORD')
    parser.add_argument('--remote-root', default='/root/story-rework')
    parser.add_argument('--include-data', action='store_true', help='同时推送 backend/data 全部数据（含旧视频缓存）')
    parser.add_argument('--include-assets', action='store_true', help='仅推送可复用资产（立绘/声纹/场景/原著/SQLite快照，不含旧视频）')
    parser.add_argument('--code-only', action='store_true', help='仅推送代码、前端、deploy 和 sample')
    args = parser.parse_args()

    password = os.environ.get(args.password_env, '')
    if not args.host or not password:
        raise SystemExit('缺少 CLOUD_SSH_HOST 或 CLOUD_SSH_PASSWORD。')

    client = cloud_multi_gpu.ssh_connect(args.host, args.port, args.user, password)
    sftp = client.open_sftp()
    try:
        targets = [
            (PROJECT_DIR / 'backend' / 'sample', posixpath.join(args.remote_root, 'backend/sample')),
            (PROJECT_DIR / 'deploy', posixpath.join(args.remote_root, 'deploy')),
            (PROJECT_DIR / 'frontend' / 'dist', posixpath.join(args.remote_root, 'frontend/dist')),
        ]
        # Push backend python source & scripts
        ensure_remote_dir(sftp, posixpath.join(args.remote_root, 'backend'))
        up_total, sk_total = 0, 0
        for py_file in (PROJECT_DIR / 'backend').glob('*.py'):
            r_path = posixpath.join(args.remote_root, 'backend', py_file.name)
            st = py_file.stat()
            sftp.put(str(py_file), r_path)
            sftp.utime(r_path, (st.st_atime, st.st_mtime))
            up_total += 1
        for sub in ('scripts', 'tests'):
            u, s = push_tree(sftp, PROJECT_DIR / 'backend' / sub, posixpath.join(args.remote_root, 'backend', sub))
            up_total += u
            sk_total += s
        for l_dir, r_dir in targets:
            u, s = push_tree(sftp, l_dir, r_dir)
            up_total += u
            sk_total += s
        if args.include_assets and not args.code_only:
            import sqlite3, tempfile
            data_dir = PROJECT_DIR / 'backend' / 'data'
            # Push clean SQLite backup snapshot of catalog.sqlite3
            local_db = data_dir / 'catalog.sqlite3'
            if local_db.is_file():
                ensure_remote_dir(sftp, posixpath.join(args.remote_root, 'backend/data'))
                with tempfile.TemporaryDirectory() as tmpd:
                    snap = Path(tmpd) / 'catalog.sqlite3'
                    src = sqlite3.connect(local_db)
                    dst = sqlite3.connect(snap)
                    src.backup(dst)
                    dst.close()
                    src.close()
                    sftp.put(str(snap), posixpath.join(args.remote_root, 'backend/data/catalog.sqlite3'))
                    up_total += 1
            novels_dir = data_dir / 'novels'
            if novels_dir.is_dir():
                for novel_dir in novels_dir.iterdir():
                    if not novel_dir.is_dir():
                        continue
                    for sub in ('characters', 'scenes', 'source', 'clips'):
                        l_sub = novel_dir / sub
                        if l_sub.is_dir():
                            r_sub = posixpath.join(args.remote_root, 'backend/data/novels', novel_dir.name, sub)
                            u, s = push_tree(sftp, l_sub, r_sub)
                            up_total += u
                            sk_total += s
        elif args.include_data and not args.code_only:
            u, s = push_tree(sftp, PROJECT_DIR / 'backend' / 'data', posixpath.join(args.remote_root, 'backend/data'))
            up_total += u
            sk_total += s
        # Make shell scripts executable
        cloud_multi_gpu.ssh_exec(client, f'chmod +x {args.remote_root}/deploy/*.sh 2>/dev/null || true')
        print(f'Push complete -> {args.remote_root}: uploaded={up_total}, skipped={sk_total}')
    finally:
        sftp.close()
        client.close()


if __name__ == '__main__':
    main()
