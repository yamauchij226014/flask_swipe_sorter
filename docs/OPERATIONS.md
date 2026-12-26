# 運用手順書(Swipe Sorter)

コマンドは、ラズパイに SSH で接続して実行します。

## 基本ルール

- コードは、ラズパイで更新して動作確認してから GitHub に反映する。
- 説明文(`.md`)は、GitHub で編集してラズパイに取り込む。
- 公開して困る情報(ホスト名、ユーザー名、保存先の実際のパス、パスワードなど)は書かない。

## 1. コードを更新する

```bash
cd ~/swipe-sorter
git status                            # 未コミットの変更がないことを確認
git pull --rebase                     # GitHub側の変更を取り込む
# ここでファイルを上書きする
sudo systemctl restart swipe-sorter   # 反映(start では反映されない)
```

スマホで画面を再読み込みして、動作を確認する。

```bash
git status                  # 変更されたファイルを確認
git diff                    # 変更内容を確認(q で終了)
git add .
git commit -m "変更内容の説明"
git push
```

## 2. 説明文を更新する

1. GitHub でファイルを開き、鉛筆アイコンで編集して「Commit changes」を押す。
2. ラズパイで取り込む。

```bash
cd ~/swipe-sorter
git pull --rebase
```

## 3. 元に戻す

### コミット前の変更を取り消す

指定したファイルの未コミットの変更は消える。

```bash
git restore app.py
sudo systemctl restart swipe-sorter
```

### コミット済みの変更を打ち消す

直前のコミットを打ち消すコミットを作る。

```bash
git log --oneline -5        # 直近の履歴を確認
git revert HEAD             # エディタが開いたら保存して閉じる
sudo systemctl restart swipe-sorter
git push
```

元に戻るのはコードだけで、選別記録(DB)は戻らない。

## 4. 新しいファイルを追加する

`.gitignore` は、指定したファイルだけを登録する方式にしている。
新しい種類のファイルは `!ファイル名` の行を追加しないと登録されない。

```bash
nano .gitignore             # 行を追加して保存
git status                  # 追加したいファイルが表示されることを確認
```

DB(`sorter.db` と関連ファイル)は登録しない。

## 5. 困ったとき

| 症状 | 確認すること |
|---|---|
| 変更が画面に反映されない | `restart` を実行したか。画面を再読み込みしたか |
| アプリが開かない | `systemctl status swipe-sorter` と `journalctl -u swipe-sorter -n 50` |
| `git push` が `rejected` になる | `git pull --rebase` の後に、もう一度 `git push` |
| `CONFLICT` と表示される | 作業を止めて表示を控える。`git rebase --abort` で取り込み前に戻せる |

`git push --force` は、GitHub 側の履歴を消すことがあるので使わない。
