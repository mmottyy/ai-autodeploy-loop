# OpenAI Codex CLI でループを動かす

[English](codex.md)

Codex はサイクルごとに新しい `codex exec` セッションでバックログを1件実装し、テストする。Git の更新は開発コンテナのサイクルスクリプトが担当する。コミット前にステージ内容を gitleaks で検査し、`BACKLOG.md` を更新して対象アプリのブランチ（既定は `main`）に fast-forward する。再検証して `.deploy/cycle.json` を生成し、共通ループが結果をさらに検証してからデプロイを要求する。デプロイ可否の判定、push、実際のデプロイには[既存のホスト側セットアップ](install-host.md)を使う。

## Oracle Linux 8/9・OCI Ampere ARM64

一般ユーザーで作業し、カーネルとコンテナランタイムは更新しておく。VM 上の `uname -m` が `aarch64` であることを確認する。ホスト側のデプロイ設定を行う前に Git 2.39 以上を用意する。rootless コンテナで CPU やメモリを制限するには、cgroups v2 と適切な systemd の委譲が必要になる。インストール後に `podman info` で確認する。[Oracle Linux の Podman 導入手順](https://docs.oracle.com/en/learn/ol-podman-intro/index.html)、[Podman run のオプション](https://docs.podman.io/en/latest/markdown/podman-run.1.html)。

```sh
# Oracle Linux 8
sudo dnf module install -y container-tools:ol8
# Oracle Linux 9
sudo dnf install -y container-tools
# 共通
sudo dnf install -y git tmux
podman info
git --version
```

レビュー済みの ai-autodeploy-loop のチェックアウトで、開発イメージをビルドする。例では npm で Codex CLI 0.177.4 を入れ、gitleaks v8.30.1、Git、jq、bubblewrap を同梱する。アプリ固有のツールや依存関係は Containerfile に追加し、ビルド時にインストールする。サンドボックス内で必要なツールはシステムのパスに置くか、該当パスへの読み取りを許可する。再現性が必要ならイメージと依存バージョンを固定する。[Codex CLI のインストール](https://github.com/openai/codex#quickstart)、[Codex CLI 0.177.4 のリリース](https://github.com/openai/codex/releases/tag/rust-v0.177.4)。

```sh
LOOP_SOURCE=$PWD
build_context=$(mktemp -d)
podman build -f "$LOOP_SOURCE/examples/codex/Containerfile" -t myapp-codex-dev "$build_context"
rmdir "$build_context"
```

### 対象アプリと開発コンテナの準備

初回は、autodeploy の path・timer が監視していない専用ディレクトリに、**対象アプリ**の試験用クローンを作る。`$HOME/myapp-reviewed` は信頼できるローカルソースに置き換える。コンテナ内でもコミットできるように試験用クローンのローカル Git 設定で作成者を指定する。コンテナと認証用ボリュームはプロジェクトごとに用意する。

```sh
APP_WORKSPACE="$HOME/myapp-codex-trial"
git clone --no-local --branch main "$HOME/myapp-reviewed" "$APP_WORKSPACE"
cd "$APP_WORKSPACE"
git remote remove origin
git config --local user.name 'Autoloop'
git config --local user.email 'autoloop@example.invalid'
mkdir -p .autoloop
cp "$LOOP_SOURCE/container/autoloop.sh" .autoloop/
cp "$LOOP_SOURCE/container/codex-cycle.sh" .autoloop/
cp "$LOOP_SOURCE/container/config.codex.example" .autoloop/config
cp "$LOOP_SOURCE/container/verify.sh.example" .autoloop/verify.sh
cp "$LOOP_SOURCE/examples/codex/autocycle.md" .autoloop/
# AGENTS.md が存在しない場合
cp -n "$LOOP_SOURCE/examples/codex/AGENTS.md" AGENTS.md
```

`AGENTS.md` に対象アプリのレビュー済み `ALLOW`、`DENY`、`URL_CHECK_PATHS` を反映する。`.autoloop/verify.sh` にビルドとテストを加え、履歴の秘密検査を残す。`BACKLOG.md` には `## Next` 見出しと、`- [ ] 設定画面の回帰テストを追加する` のような未完了項目を用意する。`.gitignore` に `/.deploy/` を加え、Git の追跡対象から外す。必要に応じて `.autoloop/config` のループ名と対象ブランチを設定し、試験用クローンで設定をコミットする。TOML はコンテナの標準入力から専用ボリュームに配置する。

```sh
podman volume create myapp-codex-state
podman run -dit --name myapp-codex --userns=keep-id \
  --cap-drop=ALL --security-opt=no-new-privileges \
  --cpus=2 --memory=2g --pids-limit=256 \
  -e HOME=/home/codex -e CODEX_HOME=/home/codex/.codex \
  -v "$APP_WORKSPACE:/workspace:Z" \
  -v myapp-codex-state:/home/codex:Z,U \
  myapp-codex-dev sleep infinity
podman exec -i myapp-codex sh -ec '
  umask 077
  mkdir -p "$CODEX_HOME"
  cat >"$CODEX_HOME/config.toml"
' <"$LOOP_SOURCE/examples/codex/config.toml.example"
podman exec myapp-codex codex --version
```

この例では CPU 2 コア相当、メモリ 2 GiB、プロセス数 256 に制限する。`podman stats --no-stream` で上限の適用状況を、`podman system df` でディスク使用量を確認する。SELinux のマウントラベルを維持し、Git の所有者を確認する。rootless のリソース制限やサンドボックスの起動に失敗した場合は、ホストやランタイムの互換性を解消してからループを有効にする。コンテナは引き続き非特権で動かし、他のセキュリティ制御も維持する。

### 隔離を確認し、ChatGPT にログインする

ログイン前に試験用クローンで以下を実行する。ワークスペースに書き込めること、Git メタデータに書き込めず、デプロイ用ディレクトリと Codex の設定を読み取れないことを確認する。この確認は実 CLI のサンドボックスを使い、AI モデルを呼び出さない。

```sh
podman exec myapp-codex sh -ec '
  mkdir -p .deploy
  TMPDIR=$(mktemp -d)
  export TMPDIR
  trap '\''rm -rf -- "$TMPDIR"; rm -f .autoloop-sandbox-probe'\'' EXIT
  codex sandbox -P autoloop -- sh -ec '\''
    test -r .autoloop/autocycle.md
    test ! -w .git
    test ! -r .deploy
    test ! -r "$CODEX_HOME/config.toml"
    touch .autoloop-sandbox-probe
  '\''
'
```

ChatGPT のセキュリティ設定でデバイスコード認証を有効にする。管理対象ワークスペースの場合は管理者に依頼する。対話端末でログインを開始し、表示された URL を信頼できるブラウザーで開いてワンタイムコードを入力する。ログイン操作はログを収集していない端末で行う。ファイル認証情報は `$CODEX_HOME/auth.json` に保存される。`CODEX_HOME` 未指定時の既定は `$HOME/.codex`。ループは ChatGPT 認証を使い、API キーやアクセストークンによる環境変数の上書きを解除する。[ヘッドレス環境の ChatGPT 認証](https://learn.chatgpt.com/docs/auth#login-on-headless-devices)、[Codex の環境変数](https://learn.chatgpt.com/docs/config-file/environment-variables)。

```sh
podman exec -it myapp-codex sh -c 'umask 077; codex login --device-auth'
podman exec myapp-codex codex login status
```

## 1回だけ試し、無人運転に移行する

試験用クローンのホスト監視は無効のまま、1サイクルだけ実行する。

```sh
podman exec -e MAX_CYCLES=1 -e RESULT_TIMEOUT=10 -e POLL=1 \
  myapp-codex sh .autoloop/autoloop.sh
```

実装が成功すると `ready`、対象ブランチ先頭の SHA、デプロイ要求が生成される。監視がない試験環境では結果待ちがタイムアウトし、終了コードは 1 になる。ローカルのコミット、バックログ、`.deploy/cycle.json` を確認する。`no-work` は要求を生成せず終了コード 0 で停止する。他のステータスでもループは停止する。認証失敗なら対話的に再ログインし、実行エラーならログイン状態、ChatGPT の利用上限、通信、サンドボックスを確認する。中断や失敗によって未コミットの編集が feature ブランチに残ることがある。変更をレビューし、対象ブランチをクリーンにしてから再開する。

試験結果を確認し、運用対象アプリ用のホストを[ホスト側セットアップ](install-host.md)に沿って構成した後は、ホストの tmux セッションでループを起動する。

```sh
tmux new -s myapp-codex
```

セッション内で以下を実行する。`Ctrl-b d` で離脱し、`tmux attach -t myapp-codex` で戻れる。

```sh
umask 077
mkdir -p "$HOME/.local/state/myapp-codex"
podman exec myapp-codex sh .autoloop/autoloop.sh \
  >>"$HOME/.local/state/myapp-codex/loop.log" 2>&1
```

ループの進行は `tail -f "$HOME/.local/state/myapp-codex/loop.log"`、デプロイはホストで `journalctl --user-unit autodeploy@myapp.service -f` を使って確認する。Codex の例はモデル、認証、検証の生出力を破棄する。固定の停止理由は対象アプリで `jq -r '.summary' .deploy/cycle.json` を使い、非公開の端末で確認する。検証に失敗した詳細が必要なら、同じ権限プロファイルで対話的に再現する。Codex の内部状態とレポート内のバックログには機密情報が含まれ得る。ループログは運用上の保存期間に従ってローテーションする。

### 停止、ロールバック、エージェント切り替え

- 先にホストで `systemctl --user disable --now autodeploy@myapp.path autodeploy@myapp.timer` を実行する。デプロイが進行中かどうかは `systemctl --user status autodeploy@myapp.service` で確認する。監視の停止後も起動済みのサービスは継続し、必要に応じて自身のロールバック処理を実行する。
- 開発コンテナは `podman stop myapp-codex` で停止する。再開する前に、ホスト監視が無効な状態で未処理のリクエストを確認する。
- 即時ロールバックは、本番クローンから直前の正常なイメージをアプリ固有のコマンドで起動する。既存の Docker Compose 例では、`<previous-sha>` を実際の SHA に置き換えて `APP_TAG=<previous-sha> docker compose up -d --no-build` を実行する。恒久対応では `git revert` で取り消しコミットを作ってレビューし、ホストの手順でデプロイする。fast-forward 後の検証に失敗した場合は、対象ブランチをローカルで確認し、不具合のある変更を取り消してから再開する。
- Claude Code に切り替える場合は、先に停止し、Claude Code 入りの開発イメージと別の状態ボリュームを使う。[スキル](../examples/claude-code/autocycle.md)を配置し、`.autoloop/config` をレビューした [Claude Code 用の例](../container/config.example)に切り替える。Codex に戻す場合は Codex 用の設定を使う。対象アプリに切り替え設定をコミットし、1サイクルから確認する。

## セキュリティ上の制約と検証範囲

- 開発コンテナへのマウントは対象アプリのワークスペースと Codex 専用ボリュームに限定する。Docker や Podman のソケット、GitHub の認証情報、SSH 秘密鍵とエージェント、クラウドの認証情報、ホストのホーム、本番クローンは渡さない。ホストネットワークを共有せず、開発コンテナの送信先を制限する。サイクル中に ChatGPT と通信するのは CLI 本体だけでよい。
- 権限プロファイルは `.git`、`.autoloop`、ルートの指示、バックログへの書き込みと、`.deploy` へのアクセスを禁止する。エージェントのコマンドとアプリの検証に同じプロファイルを使い、ネットワークを無効にする。プロジェクトの Codex 設定は未信頼のままにし、MCP サーバー、フック、コマンド許可ルール、外部連携が入っていない専用の Codex ホームを使う。[Codex の権限](https://learn.chatgpt.com/docs/permissions)、[Codex の指示ファイル](https://learn.chatgpt.com/docs/agent-configuration/agents-md)。
- 改変監視の対象は、ネストした `AGENTS.md` と `AGENTS.override.md`、リポジトリ内の `.codex` と `.agents`、実際の `CODEX_HOME` の設定・指示・ルール・スキル、`$HOME/.agents`、`/etc/codex`、ローカルの Git 設定とフック。追加の指示やポリシーファイルは監視対象に加える。Codex 専用ディレクトリの認証・セッション・履歴・ログ・SQLite 状態は、正常動作でも更新されるためハッシュ監視から除外する。
- ホストの許可リスト、履歴スキャン、ネットワークを切った本番ビルドのテストを維持する。監視チェック間で元に戻された変更は検知できない場合があり、侵害されたコンテナは要求を偽造し得る。許可パスにも有害なコードは書け、秘密検査には検知漏れがあり得る。ChatGPT に渡るコードとコマンド出力は、所属ワークスペースに開示されるデータとして扱う。
- `make test` は Codex スタブ、テスト用 Git リポジトリとホストスタブを使う。API アクセスは不要。`make lint` は ShellCheck を使う。上の隔離確認は実 CLI をオフラインで動かす。1サイクルの試験運転は実エージェントを使用し、ChatGPT プランの利用枠を消費するため、導入先 VM で別途実施する。
