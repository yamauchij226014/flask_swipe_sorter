"""スワイプ選別アプリ (Flask + SQLite)

ラズパイ上で動かし、スマホのブラウザからTailscale経由で使う。
  python app.py scan          画像フォルダを走査してDBに登録(差分のみ)
  python app.py thumbs        お気に入りとゴミ箱の画像のサムネイルをまとめて生成
  python app.py thumbs all    全画像のサムネイルをまとめて生成
  python app.py               開発用サーバー起動
本番は gunicorn --workers 1 --threads 4 app:app

接続元IPの制限: 環境変数 ALLOWED_NETS(カンマ区切りのCIDR)に含まれる接続元だけ許可する。
  既定は Tailscale・家庭内LAN・ローカルホスト。Tailscaleだけにするなら
  ALLOWED_NETS=127.0.0.0/8,100.64.0.0/10,fd7a:115c:a1e0::/48 。制限しないなら ALLOWED_NETS=any

HDD上の ai-generated の隣に ai-generated_app フォルダを作り、次のものを置く。
  thumbs/             サムネイル(元画像と同じ月フォルダ構成)
  deleted_list.txt    PC側のSDカードから完全削除画像を消すための同期記録(追記のみ)
  sorter.db.backup    SQLiteデータベースの日次バックアップ

画像の状態(status):
  unreviewed 未選別 / favorite お気に入り / skipped スキップ
             super_liked=1 はお気に入りの中のスーパーライク
  trashed    ゴミ箱(ファイルは元の場所に残したまま、記録だけ変える)
  purged     完全削除済み(ファイルとサムネイルは削除済み。再登録を防ぐため記録だけ残す)
"""
import ipaddress
import os
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, abort, g, jsonify, request, send_from_directory
from werkzeug.utils import safe_join

try:
    from PIL import Image, ImageOps
except ImportError:  # Pillow が無くても動く(サムネイルの代わりに元画像を返す)
    Image = ImageOps = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
IMAGE_ROOT = os.environ.get("IMAGE_ROOT", "")
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "sorter.db"))
# 更新から何秒以内のファイルをスキャン対象外にするか(コピー途中のファイルを拾わないため)
SCAN_MIN_AGE = float(os.environ.get("SCAN_MIN_AGE", "60"))
EXTS = (".jpg", ".jpeg")
HISTORY_LIMIT = 200
THUMB_SIZE = int(os.environ.get("THUMB_SIZE", "480"))
THUMB_QUALITY = 80
DB_BACKUP_INTERVAL = int(os.environ.get("DB_BACKUP_INTERVAL", str(24 * 60 * 60)))

_DEFAULT_NETS = (
    "127.0.0.0/8,::1/128,"                       # ローカルホスト
    "100.64.0.0/10,fd7a:115c:a1e0::/48,"         # Tailscale
    "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fe80::/10"  # 家庭内LAN
)


def _parse_nets(text):
    text = (text or "").strip()
    if text.lower() == "any":
        return None  # 制限なし
    nets = []
    for part in (text or _DEFAULT_NETS).split(","):
        part = part.strip()
        if part:
            nets.append(ipaddress.ip_network(part, strict=False))
    return nets


ALLOWED_NETS = _parse_nets(os.environ.get("ALLOWED_NETS", ""))

if not IMAGE_ROOT or not os.path.isdir(IMAGE_ROOT):
    raise RuntimeError(
        "環境変数 IMAGE_ROOT に画像フォルダ(ai-generated)のパスを指定してください。"
        f" 現在の値: {IMAGE_ROOT!r}"
    )
IMAGE_ROOT = os.path.normpath(IMAGE_ROOT)

# サムネイル・削除一覧・DBバックアップの置き場所(HDD上の ai-generated の隣)
APP_DATA_DIR = os.environ.get("APP_DATA_DIR") or os.path.join(
    os.path.dirname(IMAGE_ROOT), "ai-generated_app"
)
THUMB_DIR = os.path.join(APP_DATA_DIR, "thumbs")
DELETED_LIST = os.path.join(APP_DATA_DIR, "deleted_list.txt")
DB_BACKUP_PATH = os.environ.get(
    "DB_BACKUP_PATH", os.path.join(APP_DATA_DIR, "sorter.db.backup")
)
try:
    os.makedirs(THUMB_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(DB_BACKUP_PATH) or ".", exist_ok=True)
    with open(DELETED_LIST, "a", encoding="utf-8"):
        pass
except OSError as exc:
    raise RuntimeError(
        f"{APP_DATA_DIR} を作成できません。HDDの書き込み権限を確認してください: {exc}"
    ) from exc

app = Flask(__name__)


# ---------------------------------------------------------------- DB

def connect():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=30000")
    # WALでは synchronous=NORMAL でもDBは壊れない(停電時に直前の数操作が失われることはある)。
    # microSD上の書き込み待ちが減り、スワイプの保存が速くなる。
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA wal_autocheckpoint=1000")
    return con


def init_db():
    con = connect()
    try:
        with con:
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS images (
                    id INTEGER PRIMARY KEY,
                    path TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'unreviewed',
                    reviewed_at REAL,
                    trashed_at REAL,
                    super_liked INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_images_status_path
                    ON images(status, path);
                CREATE TABLE IF NOT EXISTS history (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    image_id INTEGER NOT NULL,
                    prev_status TEXT NOT NULL
                );
                """
            )
            # 旧DBとの互換性を保ちながら、必要な列を追加する。
            cols = {r["name"] for r in con.execute("PRAGMA table_info(images)")}
            if "reviewed_at" not in cols:
                con.execute("ALTER TABLE images ADD COLUMN reviewed_at REAL")
            if "trashed_at" not in cols:
                con.execute("ALTER TABLE images ADD COLUMN trashed_at REAL")
            if "super_liked" not in cols:
                con.execute("ALTER TABLE images ADD COLUMN super_liked INTEGER NOT NULL DEFAULT 0")
            # お気に入りでなくなったら(解除・取り消し・選別し直し)、スーパーライクも外す。
            con.execute(
                "CREATE TRIGGER IF NOT EXISTS trg_clear_super AFTER UPDATE OF status ON images "
                "WHEN NEW.status != 'favorite' AND NEW.super_liked != 0 "
                "BEGIN UPDATE images SET super_liked = 0 WHERE id = NEW.id; END"
            )
            # お気に入り・ゴミ箱一覧の並び替えを補助する複合インデックス。
            con.execute(
                "CREATE INDEX IF NOT EXISTS idx_images_fav "
                "ON images(status, reviewed_at DESC, id DESC)"
            )
            con.execute(
                "CREATE INDEX IF NOT EXISTS idx_images_trash "
                "ON images(status, trashed_at DESC, id DESC)"
            )
    finally:
        con.close()


def db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    con = g.pop("db", None)
    if con is not None:
        con.close()


def folder_condition(folder):
    """月フォルダで絞り込むSQL条件と引数を返す。空文字なら絞り込まない。

    "0" は "/" の次の文字なので、この範囲指定でフォルダ配下だけになり、インデックスも使える。
    """
    if not folder:
        return "", []
    return " AND path >= ? AND path < ?", [folder + "/", folder + "0"]


def get_stats(con, folder=""):
    """状態ごとの件数。folderを指定した場合、未選別だけはそのフォルダ内の件数にする。"""
    stats = {"unreviewed": 0, "favorite": 0, "skipped": 0, "trashed": 0, "purged": 0}
    for row in con.execute("SELECT status, COUNT(*) AS c FROM images GROUP BY status"):
        stats[row["status"]] = row["c"]
    if folder:
        cond, params = folder_condition(folder)
        stats["unreviewed"] = con.execute(
            "SELECT COUNT(*) FROM images WHERE status = 'unreviewed'" + cond, params
        ).fetchone()[0]
    return stats


def item(img_id, path):
    return {
        "id": img_id,
        "url": f"/img/{img_id}",
        "thumb": f"/thumb/{img_id}",
        "name": os.path.basename(path),
        "folder": path.split("/", 1)[0] if "/" in path else "",
    }


# ---------------------------------------------------------------- SQLiteバックアップ
_backup_lock = threading.Lock()
_last_backup_check = 0.0
BACKUP_CHECK_INTERVAL = 300  # 毎リクエストでHDDをstatしないよう、確認は5分に1回。


def maybe_backup_db(force=False):
    """DBをHDD側へバックアップする。日次で更新し、一時ファイルから置き換える。"""
    global _last_backup_check
    if not os.path.isfile(DB_PATH):
        return False
    now = time.time()
    if not force and now - _last_backup_check < BACKUP_CHECK_INTERVAL:
        return False

    # 同時リクエストが複数あってもバックアップを重複実行しない。
    if not _backup_lock.acquire(blocking=False):
        return False

    tmp_path = f"{DB_BACKUP_PATH}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        now = time.time()
        if not force and now - _last_backup_check < BACKUP_CHECK_INTERVAL:
            return False
        _last_backup_check = now
        if not force:
            try:
                if now - os.path.getmtime(DB_BACKUP_PATH) < DB_BACKUP_INTERVAL:
                    return False
            except OSError:
                pass
        src = sqlite3.connect(DB_PATH, timeout=30)
        dst = sqlite3.connect(tmp_path, timeout=30)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        os.replace(tmp_path, DB_BACKUP_PATH)
        print(f"DBバックアップを更新しました: {DB_BACKUP_PATH}", flush=True)
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"DBバックアップに失敗しました: {exc}", file=sys.stderr, flush=True)
        return False
    finally:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        _backup_lock.release()


@app.before_request
def protect_post_requests_and_backup():
    # 許可した接続元(Tailscale・LAN等)以外は拒否する。削除機能があるため。
    if ALLOWED_NETS is not None:
        try:
            ip = ipaddress.ip_address(request.remote_addr or "")
            if ip.version == 6 and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
        except ValueError:
            abort(403)
        if not any(ip in net for net in ALLOWED_NETS):
            print(f"許可されていない接続元を拒否しました: {ip}", flush=True)
            abort(403, description="Forbidden")
    # 別サイトからの単純なPOSTフォーム等によるCSRFを避けるため、全POST APIに独自ヘッダーを要求。
    if request.method == "POST" and request.path.startswith("/api/"):
        if request.headers.get("X-Requested-With") != "swipe-sorter":
            abort(403, description="Required request header is missing")
    # 通常利用があれば、前回バックアップから24時間経過後に1回だけ更新する。
    maybe_backup_db()


# ---------------------------------------------------------------- スキャン

def iter_images(root):
    stack = [root]
    while stack:
        directory = stack.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.name.startswith((".", "@")):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                    elif entry.name.lower().endswith(EXTS):
                        yield entry
        except OSError:
            continue


def scan():
    """新しい画像だけをDBに追加する。選別済みの状態には触れない。"""
    now = time.time()
    con = connect()
    before = con.total_changes
    batch = []
    try:
        purged = {row[0] for row in con.execute("SELECT path FROM images WHERE status = 'purged'")}
        for entry in iter_images(IMAGE_ROOT):
            try:
                if now - entry.stat().st_mtime < SCAN_MIN_AGE:
                    continue
            except OSError:
                continue
            rel = os.path.relpath(entry.path, IMAGE_ROOT).replace(os.sep, "/")
            if rel in purged:
                # 完全削除済み画像がSDから再コピーされていた場合は、HDD側から再削除する。
                try:
                    os.remove(entry.path)
                    print(f"完全削除済みの画像が再コピーされていたため削除しました: {rel}", flush=True)
                except OSError as exc:
                    print(f"再コピーされた完全削除画像を消せませんでした: {rel} ({exc})", flush=True)
                continue
            batch.append((rel,))
            if len(batch) >= 5000:
                with con:
                    con.executemany("INSERT OR IGNORE INTO images(path) VALUES (?)", batch)
                batch = []
        if batch:
            with con:
                con.executemany("INSERT OR IGNORE INTO images(path) VALUES (?)", batch)
        return con.total_changes - before
    finally:
        con.close()


scan_state = {"running": False, "added": None, "error": None}
scan_lock = threading.Lock()


def _scan_worker():
    try:
        added = scan()
        maybe_backup_db(force=True)  # 再スキャン完了時は、日次間隔に関係なく最新DBを保存する。
        error = None
    except Exception as exc:  # noqa: BLE001
        added = None
        error = str(exc)
    finally:
        with scan_lock:
            scan_state.update(running=False, added=added, error=error)


# ---------------------------------------------------------------- サムネイル
_thumb_pool = ThreadPoolExecutor(max_workers=1)
_thumb_semaphore = threading.Semaphore(1)  # HTTPリクエスト経由も含め、生成は同時に1件まで。


def ensure_thumb(rel):
    """相対パスrelのサムネイルを作る。生成中の重複要求もセマフォで直列化する。"""
    if Image is None:
        raise RuntimeError("Pillow がインストールされていません")

    with _thumb_semaphore:
        src = safe_join(IMAGE_ROOT, rel)
        dst = safe_join(THUMB_DIR, rel)
        if not src or not dst:
            raise ValueError("不正な画像パスです")
        try:
            if os.path.getmtime(dst) >= os.path.getmtime(src):
                return dst
        except OSError:
            pass

        os.makedirs(os.path.dirname(dst), exist_ok=True)
        tmp = f"{dst}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with Image.open(src) as im:
                im.draft("RGB", (THUMB_SIZE, THUMB_SIZE))
                thumb = ImageOps.exif_transpose(im).convert("RGB")
            thumb.thumbnail((THUMB_SIZE, THUMB_SIZE))
            thumb.save(tmp, "JPEG", quality=THUMB_QUALITY, optimize=True)
            os.replace(tmp, dst)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        return dst


def _ensure_thumb_quiet(rel):
    try:
        ensure_thumb(rel)
    except Exception as exc:  # noqa: BLE001
        # サムネイル作成失敗でお気に入り・ゴミ箱への状態変更は取り消さない。
        print(f"サムネイル生成に失敗しました: {rel} ({exc})", flush=True)


def make_thumbs(all_images=False):
    """サムネイルをまとめて作る。戻り値は(対象件数、失敗件数)。"""
    where = "status != 'purged'" if all_images else "status IN ('favorite', 'trashed')"
    con = connect()
    try:
        paths = [row["path"] for row in con.execute(
            f"SELECT path FROM images WHERE {where} ORDER BY path"
        )]
    finally:
        con.close()

    failed = 0
    for i, rel in enumerate(paths, 1):
        try:
            ensure_thumb(rel)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"失敗: {rel} ({exc})", flush=True)
        if i % 500 == 0:
            print(f"{i} / {len(paths)}", flush=True)
    return len(paths), failed


# ---------------------------------------------------------------- ゴミ箱・完全削除
_deleted_list_lock = threading.Lock()
trash_job = {"running": False, "done": 0, "total": 0, "failed": 0, "error": None}
trash_lock = threading.Lock()


def purge_paths(con, pairs):
    """pairs=[(id, 相対パス), ...]を完全削除する。戻り値は失敗した [(id, 相対パス, 理由), ...]。

    1件ずつ処理し、失敗した画像だけをゴミ箱に残す(他の画像の処理は続ける)。
    順番: ①HDDの元画像とサムネイルを削除 ②削除一覧に追記(PC側がSDから消すための記録)
          ③DBをpurgedにする。途中で止まっても、再実行すれば続きから完了する。
    """
    done, failed = [], []
    for img_id, rel in pairs:
        try:
            for base in (IMAGE_ROOT, THUMB_DIR):
                full = safe_join(base, rel)
                if not full:
                    raise ValueError(f"不正な削除パスです: {rel}")
                try:
                    os.remove(full)
                except FileNotFoundError:
                    pass
            done.append((img_id, rel))
        except (OSError, ValueError) as exc:
            failed.append((img_id, rel, str(exc)))
            print(f"完全削除に失敗しました: {rel} ({exc})", flush=True)

    if done:
        # deleted_list.txt は同期記録なのでローテーション・切り詰めをしない。
        with _deleted_list_lock:
            with open(DELETED_LIST, "a", encoding="utf-8", newline="\n") as file:
                file.write("".join(rel + "\n" for _img_id, rel in done))
                file.flush()
                os.fsync(file.fileno())
        with con:
            con.executemany(
                "UPDATE images SET status = 'purged', trashed_at = NULL "
                "WHERE id = ? AND status = 'trashed'",
                [(img_id,) for img_id, _rel in done],
            )
    return failed


def _empty_trash_worker():
    con = connect()
    try:
        rows = con.execute(
            "SELECT id, path FROM images WHERE status = 'trashed' ORDER BY id"
        ).fetchall()
        with trash_lock:
            trash_job.update(total=len(rows), done=0, failed=0)
        for start in range(0, len(rows), 200):
            chunk = [(row["id"], row["path"]) for row in rows[start : start + 200]]
            failed = purge_paths(con, chunk)
            with trash_lock:
                trash_job["done"] = start + len(chunk)
                trash_job["failed"] += len(failed)
    except Exception as exc:  # noqa: BLE001
        with trash_lock:
            trash_job["error"] = str(exc)
    finally:
        con.close()
        with trash_lock:
            trash_job["running"] = False


# ---------------------------------------------------------------- 画面
@app.get("/")
def index():
    return send_from_directory(BASE_DIR, "index.html", max_age=0)


@app.get("/favorites")
def favorites_page():
    return send_from_directory(BASE_DIR, "favorites.html", max_age=0)


@app.get("/trash")
def trash_page():
    return send_from_directory(BASE_DIR, "trash.html", max_age=0)


@app.get("/skipped")
def skipped_page():
    return send_from_directory(BASE_DIR, "skipped.html", max_age=0)


# ---------------------------------------------------------------- API
@app.get("/api/folders")
def api_folders():
    """月フォルダの一覧と、フォルダごとの件数(status=unreviewed|favorite)。新しい月が先。"""
    status = request.args.get("status", "unreviewed")
    if status not in ("unreviewed", "favorite", "skipped"):
        abort(400)
    rows = db().execute(
        "SELECT substr(path, 1, instr(path, '/') - 1) AS name, SUM(status = ?) AS c "
        "FROM images WHERE status != 'purged' AND instr(path, '/') > 0 "
        "GROUP BY name ORDER BY name DESC",
        (status,),
    ).fetchall()
    super_count = db().execute(
        "SELECT COUNT(*) FROM images WHERE status = 'favorite' AND super_liked = 1"
    ).fetchone()[0]
    return jsonify(
        folders=[{"name": row["name"], "count": row["c"]} for row in rows],
        super_count=super_count,
    )


@app.get("/api/favorites")
def api_favorites():
    limit = min(max(request.args.get("limit", 30, type=int), 1), 100)
    offset = max(request.args.get("offset", 0, type=int), 0)
    # recent: お気に入りにした順 / name: ファイル名(年月フォルダを含むパス)順。dir=asc は古い順。
    col = "path" if request.args.get("order") == "name" else "reviewed_at"
    direction = "ASC" if request.args.get("dir") == "asc" else "DESC"
    folder = request.args.get("folder", "")
    # "@super" はスーパーライクのみ("@"で始まるフォルダはスキャン対象外なので、月フォルダと重ならない)。
    cond, params = (" AND super_liked = 1", []) if folder == "@super" else folder_condition(folder)
    con = db()
    rows = con.execute(
        f"SELECT id, path, super_liked FROM images WHERE status = 'favorite'{cond} "
        f"ORDER BY {col} {direction}, id {direction} LIMIT ? OFFSET ?",
        (*params, limit, offset),
    ).fetchall()
    total = con.execute(
        "SELECT COUNT(*) FROM images WHERE status = 'favorite'" + cond, params
    ).fetchone()[0]
    items = [{**item(row["id"], row["path"]), "super": bool(row["super_liked"])} for row in rows]
    return jsonify(items=items, total=total)


@app.post("/api/superlike")
def api_superlike():
    """お気に入りの画像にスーパーライクを付ける(value=false で外す)。"""
    data = request.get_json(silent=True) or {}
    img_id, value = data.get("id"), data.get("value")
    if not isinstance(img_id, int) or isinstance(img_id, bool) or not isinstance(value, bool):
        abort(400)
    con = db()
    with con:
        cur = con.execute(
            "UPDATE images SET super_liked = ? WHERE id = ? AND status = 'favorite'",
            (int(value), img_id),
        )
    if cur.rowcount == 0:
        abort(404)
    return jsonify(ok=True)


@app.get("/api/skipped")
def api_skipped():
    """スキップした画像(お気に入り解除を含む)の一覧。dir=asc は古い順(ファイル名順)。"""
    limit = min(max(request.args.get("limit", 30, type=int), 1), 100)
    offset = max(request.args.get("offset", 0, type=int), 0)
    direction = "ASC" if request.args.get("dir") == "asc" else "DESC"
    cond, params = folder_condition(request.args.get("folder", ""))
    con = db()
    rows = con.execute(
        f"SELECT id, path FROM images WHERE status = 'skipped'{cond} "
        f"ORDER BY path {direction}, id {direction} LIMIT ? OFFSET ?",
        (*params, limit, offset),
    ).fetchall()
    total = con.execute(
        "SELECT COUNT(*) FROM images WHERE status = 'skipped'" + cond, params
    ).fetchone()[0]
    return jsonify(items=[item(row["id"], row["path"]) for row in rows], total=total)


@app.post("/api/from_skipped")
def api_from_skipped():
    """スキップ一覧から、お気に入りまたはゴミ箱へ移す(取り消し履歴には残さない)。"""
    data = request.get_json(silent=True) or {}
    img_id, status = data.get("id"), data.get("status")
    if status not in ("favorite", "trashed"):
        abort(400)
    if not isinstance(img_id, int) or isinstance(img_id, bool):
        abort(400)
    with trash_lock:
        if trash_job["running"]:
            abort(409, description="ゴミ箱の一括削除中は操作できません")
        con = db()
        now = time.time()
        with con:
            cur = con.execute(
                "UPDATE images SET status = ?, reviewed_at = ?, trashed_at = ? "
                "WHERE id = ? AND status = 'skipped'",
                (status, now, now if status == "trashed" else None, img_id),
            )
            # 状態を変えたので、その画像の古い取り消し履歴は無効にする(「↩」で古い状態に戻らないように)。
            if cur.rowcount:
                con.execute("DELETE FROM history WHERE image_id = ?", (img_id,))
            row = con.execute("SELECT path FROM images WHERE id = ?", (img_id,)).fetchone()
    if cur.rowcount == 0:
        abort(404)
    _thumb_pool.submit(_ensure_thumb_quiet, row["path"])
    return jsonify(ok=True)


@app.post("/api/unfavorite")
def api_unfavorite():
    """お気に入りを解除する(スキップ扱いにして、選別画面には戻さない)。"""
    img_id = (request.get_json(silent=True) or {}).get("id")
    if not isinstance(img_id, int) or isinstance(img_id, bool):
        abort(400)
    con = db()
    with con:
        cur = con.execute(
            "UPDATE images SET status = 'skipped' WHERE id = ? AND status = 'favorite'",
            (img_id,),
        )
        # 状態を変えたので、その画像の古い取り消し履歴は無効にする(「↩」で古い状態に戻らないように)。
        if cur.rowcount:
            con.execute("DELETE FROM history WHERE image_id = ?", (img_id,))
    if cur.rowcount == 0:
        abort(404)
    return jsonify(ok=True)


@app.get("/api/trash")
def api_trash():
    limit = min(max(request.args.get("limit", 30, type=int), 1), 100)
    offset = max(request.args.get("offset", 0, type=int), 0)
    con = db()
    rows = con.execute(
        "SELECT id, path FROM images WHERE status = 'trashed' "
        "ORDER BY trashed_at DESC, id DESC LIMIT ? OFFSET ?",
        (limit, offset),
    ).fetchall()
    total = con.execute("SELECT COUNT(*) FROM images WHERE status = 'trashed'").fetchone()[0]
    return jsonify(items=[item(row["id"], row["path"]) for row in rows], total=total)


@app.post("/api/restore")
def api_restore():
    """ゴミ箱から出して、未選別に戻す。一括削除中は409で拒否する。"""
    img_id = (request.get_json(silent=True) or {}).get("id")
    if not isinstance(img_id, int) or isinstance(img_id, bool):
        abort(400)
    with trash_lock:
        if trash_job["running"]:
            abort(409, description="ゴミ箱の一括削除中は復元できません")
        con = db()
        with con:
            cur = con.execute(
                "UPDATE images SET status = 'unreviewed', trashed_at = NULL, reviewed_at = NULL "
                "WHERE id = ? AND status = 'trashed'",
                (img_id,),
            )
            # 状態を変えたので、その画像の古い取り消し履歴は無効にする(「↩」で古い状態に戻らないように)。
            if cur.rowcount:
                con.execute("DELETE FROM history WHERE image_id = ?", (img_id,))
    if cur.rowcount == 0:
        abort(404)
    return jsonify(ok=True)


@app.post("/api/purge")
def api_purge():
    """ゴミ箱の画像を1枚、完全に削除する。一括削除中は409で拒否する。"""
    img_id = (request.get_json(silent=True) or {}).get("id")
    if not isinstance(img_id, int) or isinstance(img_id, bool):
        abort(400)
    with trash_lock:
        if trash_job["running"]:
            abort(409, description="ゴミ箱の一括削除中は個別削除できません")
        con = db()
        row = con.execute(
            "SELECT path FROM images WHERE id = ? AND status = 'trashed'", (img_id,)
        ).fetchone()
        if row is None:
            abort(404)
        failed = purge_paths(con, [(img_id, row["path"])])
    if failed:
        abort(500, description=f"削除できませんでした: {failed[0][2]}")
    return jsonify(ok=True)


@app.post("/api/empty_trash")
def api_empty_trash_start():
    """ゴミ箱を空にする(時間がかかるので裏で実行。進み具合はGETで確認)。"""
    with trash_lock:
        if not trash_job["running"]:
            total = db().execute(
                "SELECT COUNT(*) FROM images WHERE status = 'trashed'"
            ).fetchone()[0]
            trash_job.update(running=True, done=0, total=total, failed=0, error=None)
            try:
                threading.Thread(target=_empty_trash_worker, daemon=True).start()
            except Exception:
                trash_job["running"] = False
                raise
        snapshot = dict(trash_job)
    return jsonify(snapshot)


@app.get("/api/empty_trash")
def api_empty_trash_status():
    with trash_lock:
        snapshot = dict(trash_job)
    return jsonify(snapshot)


@app.get("/api/next")
def api_next():
    n = min(max(request.args.get("n", 10, type=int), 1), 50)
    order = "DESC" if request.args.get("order", "new") == "new" else "ASC"
    exclude = [
        int(value)
        for value in request.args.get("exclude", "").split(",")
        if value.strip().isdigit()
    ]
    folder = request.args.get("folder", "")
    cond, params = folder_condition(folder)
    sql = "SELECT id, path FROM images WHERE status = 'unreviewed'" + cond
    if exclude:
        sql += " AND id NOT IN (%s)" % ",".join("?" * len(exclude))
        params += exclude
    sql += f" ORDER BY path {order} LIMIT ?"
    params.append(n)
    con = db()
    image_items = [item(row["id"], row["path"]) for row in con.execute(sql, params)]
    return jsonify(items=image_items, stats=get_stats(con, folder))


@app.post("/api/mark")
def api_mark():
    data = request.get_json(silent=True) or {}
    status, img_id = data.get("status"), data.get("id")
    if status not in ("favorite", "skipped", "trashed"):
        abort(400)
    if not isinstance(img_id, int) or isinstance(img_id, bool):
        abort(400)

    # 一括削除開始との競合を防ぐ。削除中は選別状態の変更も拒否する。
    with trash_lock:
        if trash_job["running"]:
            abort(409, description="ゴミ箱の一括削除中は選別操作できません")
        con = db()
        with con:
            row = con.execute(
                "SELECT status, path FROM images WHERE id = ?", (img_id,)
            ).fetchone()
            if row is None:
                abort(404)
            if row["status"] == "purged":
                abort(409, description="完全削除済みの画像です")
            now = time.time()
            con.execute(
                "UPDATE images SET status = ?, reviewed_at = ?, trashed_at = ? WHERE id = ?",
                (status, now, now if status == "trashed" else None, img_id),
            )
            con.execute(
                "INSERT INTO history(image_id, prev_status) VALUES (?, ?)",
                (img_id, row["status"]),
            )
            con.execute(
                "DELETE FROM history WHERE seq <= "
                "(SELECT MAX(seq) FROM history) - ?",
                (HISTORY_LIMIT,),
            )

    if status in ("favorite", "trashed"):
        _thumb_pool.submit(_ensure_thumb_quiet, row["path"])
    return jsonify(ok=True)


@app.post("/api/undo")
def api_undo():
    """状態変更を取り消す。返却する統計はDBから再集計する。

    {"id": 画像ID} を付けると、その画像の直近の変更だけを取り消す(画面側が先に元に戻した画像と一致させる)。
    付けない場合は、全体で直前の変更を取り消す。
    """
    target = (request.get_json(silent=True) or {}).get("id")
    if target is not None and (not isinstance(target, int) or isinstance(target, bool)):
        abort(400)
    with trash_lock:
        if trash_job["running"]:
            abort(409, description="ゴミ箱の一括削除中は取り消しできません")
        con = db()
        result = None
        with con:
            while True:
                if target is None:
                    history_row = con.execute(
                        "SELECT seq, image_id, prev_status FROM history ORDER BY seq DESC LIMIT 1"
                    ).fetchone()
                else:
                    history_row = con.execute(
                        "SELECT seq, image_id, prev_status FROM history "
                        "WHERE image_id = ? ORDER BY seq DESC LIMIT 1",
                        (target,),
                    ).fetchone()
                if history_row is None:
                    break
                con.execute("DELETE FROM history WHERE seq = ?", (history_row["seq"],))
                current = con.execute(
                    "SELECT status, path FROM images WHERE id = ?", (history_row["image_id"],)
                ).fetchone()
                if current is None or current["status"] == "purged":
                    continue
                con.execute(
                    "UPDATE images SET status = ?, reviewed_at = NULL, trashed_at = NULL "
                    "WHERE id = ?",
                    (history_row["prev_status"], history_row["image_id"]),
                )
                result = {
                    "item": item(history_row["image_id"], current["path"]),
                    "undone": current["status"],
                }
                break
        stats = get_stats(con, request.args.get("folder", ""))
    if result is None:
        if target is not None:
            abort(404, description="取り消せる履歴がありません")
        return jsonify(item=None, stats=stats)
    return jsonify(**result, stats=stats)


@app.get("/api/stats")
def api_stats():
    return jsonify(get_stats(db(), request.args.get("folder", "")))


@app.post("/api/rescan")
def api_rescan_start():
    with scan_lock:
        if not scan_state["running"]:
            scan_state.update(running=True, added=None, error=None)
            try:
                threading.Thread(target=_scan_worker, daemon=True).start()
            except Exception:
                scan_state["running"] = False
                raise
        snapshot = dict(scan_state)
    return jsonify(snapshot)


@app.get("/api/rescan")
def api_rescan_status():
    with scan_lock:
        snapshot = dict(scan_state)
    return jsonify(snapshot)


@app.get("/img/<int:img_id>")
def img(img_id):
    row = db().execute("SELECT path FROM images WHERE id = ?", (img_id,)).fetchone()
    if row is None:
        abort(404)
    return send_from_directory(IMAGE_ROOT, row["path"], max_age=86400)


@app.get("/thumb/<int:img_id>")
def thumb(img_id):
    row = db().execute("SELECT path FROM images WHERE id = ?", (img_id,)).fetchone()
    if row is None:
        abort(404)
    try:
        ensure_thumb(row["path"])
    except Exception:  # noqa: BLE001 Pillow未導入・壊れた画像等は元画像で代用
        return send_from_directory(IMAGE_ROOT, row["path"], max_age=3600)
    return send_from_directory(THUMB_DIR, row["path"], max_age=604800)


init_db()

# 閉じない接続を1本だけ持ち続ける。
# SQLiteは「最後の接続が閉じるとき」に、書き込みの整理(チェックポイント)とWALファイルの削除を行う。
# リクエストごとに接続を開閉していると、保存のたびにこれが走り、microSD上で毎回数回の
# fsync(同期書き込み)が発生して、1回の保存が数秒かかっていた。この接続があれば、
# 整理はWALが一定の大きさ(約4MB)になったときだけ行われる。
_keeper = connect()
_keeper.execute("PRAGMA journal_mode").fetchall()

if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "scan":
        print(f"追加: {scan()} 件")
        maybe_backup_db(force=True)
    elif command == "thumbs":
        total, failed = make_thumbs(
            all_images=len(sys.argv) > 2 and sys.argv[2] == "all"
        )
        print(f"サムネイル: 対象 {total} 件 / 失敗 {failed} 件")
    else:
        app.run(host="0.0.0.0", port=5000, threaded=True)
