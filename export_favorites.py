"""お気に入りに選んだ画像を別フォルダへコピーする。

使い方:
  IMAGE_ROOT=/path/to/ai-generated python export_favorites.py /path/to/favorites
元画像は移動も削除もしない。コピー先に同名ファイルがあればスキップする。
画像名は運用上ユニークであることを前提とし、衝突時に別名へ変更する処理は行わない。
"""
from contextlib import closing
import os
import shutil
import sqlite3
import sys
import tempfile

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
IMAGE_ROOT = os.environ.get("IMAGE_ROOT", "")
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "sorter.db"))


def main():
    if len(sys.argv) != 2 or not IMAGE_ROOT or not os.path.isdir(IMAGE_ROOT):
        sys.exit(
            "使い方: IMAGE_ROOT=... python export_favorites.py <コピー先フォルダ> "
            "(IMAGE_ROOTには元画像フォルダを指定してください)"
        )

    dest = os.path.abspath(sys.argv[1])
    try:
        os.makedirs(dest, exist_ok=True)
    except OSError as exc:
        sys.exit(f"コピー先フォルダを作成できません: {dest} ({exc})")

    image_root = os.path.abspath(IMAGE_ROOT)
    copied = skipped = missing = failed = 0

    try:
        # sqlite3.Connectionのwith文はトランザクション管理であり、closeはしないためclosingを併用。
        with closing(sqlite3.connect(DB_PATH, timeout=30)) as con:
            rows = con.execute(
                "SELECT path FROM images WHERE status = 'favorite' ORDER BY path"
            )
            for (rel,) in rows:
                # DB内の相対パスを使い、IMAGE_ROOT外を参照しないようにする。
                normalized = os.path.normpath(rel.replace("/", os.sep))
                src = os.path.abspath(os.path.join(image_root, normalized))
                try:
                    if os.path.commonpath((image_root, src)) != image_root:
                        print(f"不正なパスのためスキップ: {rel}", file=sys.stderr)
                        failed += 1
                        continue
                except ValueError:
                    print(f"不正なパスのためスキップ: {rel}", file=sys.stderr)
                    failed += 1
                    continue

                dst = os.path.join(dest, os.path.basename(rel))
                if not os.path.isfile(src):
                    missing += 1
                    continue
                if os.path.exists(dst):
                    # 再実行時の上書き防止。同名衝突が発生しても、別名への自動変更はしない。
                    skipped += 1
                    continue

                tmp_dst = None
                try:
                    # 途中で失敗したコピーが完成ファイルとして残らないよう、同じフォルダの一時ファイルへコピーする。
                    with tempfile.NamedTemporaryFile(
                        dir=dest, prefix=f".{os.path.basename(rel)}.", suffix=".tmp", delete=False
                    ) as tmp_file:
                        tmp_dst = tmp_file.name
                    shutil.copy2(src, tmp_dst)
                    os.replace(tmp_dst, dst)
                    copied += 1
                except OSError as exc:
                    failed += 1
                    print(f"コピー失敗: {rel} -> {dst} ({exc})", file=sys.stderr)
                finally:
                    if tmp_dst and os.path.exists(tmp_dst):
                        try:
                            os.remove(tmp_dst)
                        except OSError:
                            pass

    except (OSError, sqlite3.Error) as exc:
        print(f"DBの読み込みに失敗しました: {exc}", file=sys.stderr)
        return 1

    print(
        f"コピー {copied} 件 / 既存スキップ {skipped} 件 / "
        f"元ファイルなし {missing} 件 / エラー {failed} 件"
    )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
