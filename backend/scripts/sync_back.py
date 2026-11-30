"""Incrementally sync final videos, assets, and safe SQLite backup from cloud to local disk."""
import argparse
import os
import posixpath
import stat
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
PROJECT_DIR = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import cloud_multi_gpu
from scripts.cloud_probe import load_dotenv


def _remote_exists(sftp, path):
    try:
        sftp.stat(path)
        return True
    except OSError:
        return False


def pull_tree(sftp, remote_root: str, local_root: Path):
    downloaded = 0
    skipped = 0
    if not _remote_exists(sftp, remote_root):
        return downloaded, skipped

    stack = [(remote_root, local_root)]
    while stack:
        r_dir, l_dir = stack.pop()
        l_dir.mkdir(parents=True, exist_ok=True)
        for attr in sftp.listdir_attr(r_dir):
            name = attr.filename
            if name.endswith(('.part', '.tmp', '-wal', '-shm', '.part.mp4', '.part.png')):
                continue
            r_path = posixpath.join(r_dir, name)
            l_path = l_dir / name
            if stat.S_ISDIR(attr.st_mode):
                if name in ('__pycache__', 'logs'):
                    continue
                stack.append((r_path, l_path))
                continue
            # Never copy raw active SQLite DB directly; handled via sqlite backup snapshot
            if name in ('catalog.sqlite3', 'catalog.sqlite3-wal', 'catalog.sqlite3-shm', 'catalog.db', 'catalog.db-wal', 'catalog.db-shm'):
                continue
            need = True
            if l_path.is_file():
                l_st = l_path.stat()
                if l_st.st_size == attr.st_size and int(l_st.st_mtime) >= int(attr.st_mtime) - 2:
                    need = False
            if need:
                tmp = l_path.with_name(f'.{l_path.name}.part')
                sftp.get(r_path, str(tmp))
                os.utime(tmp, (attr.st_atime, attr.st_mtime))
                tmp.replace(l_path)
                downloaded += 1
            else:
                skipped += 1
    return downloaded, skipped


def backup_and_pull_sqlite(client, sftp, remote_db: str, local_db: Path):
    if not _remote_exists(sftp, remote_db):
        return False
    snap = '/tmp/story_rework_catalog_snapshot.db'
    cmd = (
        f"python3 -c \"import sqlite3; "
        f"src=sqlite3.connect({remote_db!r}); dst=sqlite3.connect({snap!r}); "
        f"src.backup(dst); dst.close(); src.close()\""
    )
    cloud_multi_gpu.ssh_exec(client, cmd)
    local_db.parent.mkdir(parents=True, exist_ok=True)
    tmp = local_db.with_suffix('.part.db')
    sftp.get(snap, str(tmp))
    tmp.replace(local_db)
    cloud_multi_gpu.ssh_exec(client, f'rm -f {snap}')
    return True


def sync_once(host, port, user, password, remote_root, local_mirror):
    client = cloud_multi_gpu.ssh_connect(host, port, user, password)
    sftp = client.open_sftp()
    try:
        dl1, sk1 = pull_tree(sftp, posixpath.join(remote_root, 'final_videos'), local_mirror / 'final_videos')
        dl2, sk2 = pull_tree(sftp, posixpath.join(remote_root, 'backend/data/novels'), local_mirror / 'data/novels')
        db_ok = backup_and_pull_sqlite(
            client, sftp,
            posixpath.join(remote_root, 'backend/data/catalog.sqlite3'),
            local_mirror / 'data' / 'catalog_snapshot.sqlite3',
        )
        print(
            f'[{time.strftime("%H:%M:%S")}] Sync done -> {local_mirror} '
            f'(final_videos: +{dl1}/{sk1}, novels: +{dl2}/{sk2}, sqlite_snapshot={db_ok})',
            flush=True,
        )
    finally:
        sftp.close()
        client.close()


def main():
    load_dotenv(PROJECT_DIR / '.env')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default=os.environ.get('CLOUD_SSH_HOST', ''))
    parser.add_argument('--port', type=int, default=int(os.environ.get('CLOUD_SSH_PORT', '22')))
    parser.add_argument('--user', default=os.environ.get('CLOUD_SSH_USER', 'root'))
    parser.add_argument('--password-env', default='CLOUD_SSH_PASSWORD')
    parser.add_argument('--remote-root', default='/root/story-rework')
    parser.add_argument('--local-mirror', type=Path, default=Path(r'D:\exports\story-rework-mirror'))
    parser.add_argument('--watch', type=int, default=0, help='每隔 N 秒自动增量同步（0 表示仅同步一次）')
    args = parser.parse_args()

    password = os.environ.get(args.password_env, '')
    if not args.host or not password:
        raise SystemExit('缺少 CLOUD_SSH_HOST 或 CLOUD_SSH_PASSWORD。')

    while True:
        try:
            sync_once(args.host, args.port, args.user, password, args.remote_root, args.local_mirror)
        except Exception as exc:
            print(f'[sync_back] ERROR: {exc}', flush=True)
            if args.watch <= 0:
                raise
        if args.watch <= 0:
            break
        time.sleep(max(10, args.watch))


if __name__ == '__main__':
    main()
