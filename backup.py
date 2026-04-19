import shutil
import os
from datetime import datetime, timedelta

DB = os.path.join(os.path.dirname(__file__), 'inventory.db')
BACKUP_DIR = os.path.join(os.path.dirname(__file__), 'backups')
KEEP_DAYS = 30

def run():
    os.makedirs(BACKUP_DIR, exist_ok=True)

    # バックアップ作成
    filename = f"inventory_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db"
    dest = os.path.join(BACKUP_DIR, filename)
    shutil.copy2(DB, dest)
    print(f"[backup] 作成: {dest}")

    # 30日以上前のファイルを削除
    cutoff = datetime.now() - timedelta(days=KEEP_DAYS)
    for f in os.listdir(BACKUP_DIR):
        path = os.path.join(BACKUP_DIR, f)
        if os.path.isfile(path):
            mtime = datetime.fromtimestamp(os.path.getmtime(path))
            if mtime < cutoff:
                os.remove(path)
                print(f"[backup] 削除: {path}")

if __name__ == '__main__':
    run()
