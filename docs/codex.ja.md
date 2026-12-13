# Docker 上で OpenAI Codex CLI を動かす

[English](codex.md)

Codex はサイクルごとに新しい `codex exec` セッションで1項目を実装・テストする。開発コンテナの制御シェルが項目の選択、ステージ内容の検査、コミット、対象ブランチへの fast-forward、再検証を担当する。共通ループは検証済みの SHA をデプロイ要求として発行する。最終判定、push、デプロイには[既存のホスト側セットアップ](install-host.md)を使う。

## Phase 1 · OCI Ampere 上で隔離した試験環境を構築する

Oracle Linux 8/9・OCI Ampere の 試験ホスト で既存の Docker Engine と Docker Compose v2 を確認する。新規 VM への導入は Docker の公式手順を参照する。例では開発コンテナを CPU 1 コア相当、メモリ 2 GiB、プロセス数 256 に制限する。ホストでのビルドやデプロイに必要な余力を確保し、本番の Compose プロジェクトとは分ける。[Oracle Linux 向け Docker の導入](https://docs.docker.com/engine/install/oraclelinux/) · [Compose のサービス設定](https://docs.docker.com/reference/compose-file/services/)

```sh
uname -m                      # aarch64
docker version
docker compose version
git --version                 # 2.39+ for the host deployment script
```

レビュー済みの ai-autodeploy-loop のチェックアウトと、対象アプリのローカルソースを指定し、使い捨ての単独クローンを作る。本番の監視対象から外し、認証情報も分ける。

```sh
LOOP_SOURCE="$HOME/ai-autodeploy-loop"
export APP_WORKSPACE="$HOME/myapp-codex-trial"
export CODEX_STATE="$HOME/.local/share/myapp-codex-trial"
export DEV_UID="$(id -u)" DEV_GID="$(id -g)"
TRIAL_DIR="$(mktemp -d "$HOME/codex-compose.XXXXXX")"
git clone --no-local --branch main "$HOME/myapp-reviewed" "$APP_WORKSPACE"
cd "$APP_WORKSPACE"
git remote remove origin
git config --local user.name Autoloop
git config --local user.email autoloop@example.invalid
mkdir -p .autoloop
cp "$LOOP_SOURCE/container/autoloop.sh" .autoloop/
cp "$LOOP_SOURCE/container/codex-cycle.sh" .autoloop/
cp "$LOOP_SOURCE/container/codex-supervise.py" .autoloop/
cp "$LOOP_SOURCE/container/config.codex.example" .autoloop/config
cp "$LOOP_SOURCE/container/verify.sh.example" .autoloop/verify.sh
cp "$LOOP_SOURCE/examples/codex/autocycle.md" .autoloop/
cp -n "$LOOP_SOURCE/examples/codex/AGENTS.md" AGENTS.md
printf '\n/.deploy/\n' >> .gitignore
install -d -m 700 "$CODEX_STATE" "$CODEX_STATE/.codex"
install -m 600 "$LOOP_SOURCE/examples/codex/config.toml.example" "$CODEX_STATE/.codex/config.toml"
```

対象アプリの `AGENTS.md`、バックログ、検証コマンドをレビューする。`.autoloop/verify.sh` にビルド・テストと Git 履歴の秘密検査を設定する。`BACKLOG.md` の `## Next` に無害な試験項目を追加し、セットアップを試験用クローンにコミットする。アプリ固有の依存はイメージに組み込み、サンドボックスから読み取れるようにする。

`$TRIAL_DIR` に `Dockerfile` と `compose.yaml` を作る。ワークスペースと認証用ディレクトリはコンテナ内 UID が書き込める必要がある。例はホストと同じ UID/GID を指定する。rootless Docker やユーザー名前空間の再マッピングを使う場合は、バインドマウント前に実際の UID/GID の対応を確認する。SELinux は有効のままにする。

```dockerfile
FROM ghcr.io/gitleaks/gitleaks:v8.30.1 AS gitleaks
FROM docker.io/library/node:24-bookworm-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git jq bubblewrap python3 util-linux \
    && rm -rf /var/lib/apt/lists/* \
    && npm install --global @openai/codex@0.177.4
COPY --from=gitleaks /usr/bin/gitleaks /usr/local/bin/gitleaks
WORKDIR /workspace
```

```yaml
services:
  codex-dev:
    build: .
    user: "${DEV_UID}:${DEV_GID}"
    init: true
    command: ["sleep", "infinity"]
    working_dir: /workspace
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    cpus: 1.0
    mem_limit: 2g
    pids_limit: 256
    environment:
      HOME: /home/codex
      CODEX_HOME: /home/codex/.codex
    volumes:
      - "${APP_WORKSPACE}:/workspace:Z"
      - "${CODEX_STATE}:/home/codex:Z"
```

```sh
cd "$TRIAL_DIR"
docker compose build codex-dev
docker compose up -d codex-dev
docker compose exec -T codex-dev codex --version
docker compose exec -T codex-dev sh -ec '
  mkdir -p .deploy
  TMPDIR=$(mktemp -d)
  export TMPDIR
  trap '\''rm -rf -- "$TMPDIR"'\'' EXIT
  sh .autoloop/codex-cycle.sh --preflight
'
docker compose exec codex-dev sh -c 'umask 077; codex login --device-auth'
docker compose exec -T codex-dev codex login status
```

**合格**は、想定した非 root ユーザーで動き、事前検査が終了コード 0 で、ログイン状態が ChatGPT と表示されること。デバイスコード認証は ChatGPT のアカウントまたはワークスペースで許可し、ワンタイムコードは記録されない対話端末で入力する。**停止**は、Docker やカーネルの制約でサンドボックスが起動しない場合、または権限確認が失敗した場合。**復旧**は、所有権、マウントラベル、ランタイムの互換性を調べ、セキュリティ制御を保った状態で事前検査をやり直す。ChatGPT と通信する必要があるのは CLI 本体だけ。Docker ソケット、ホストのホーム、SSH エージェントと秘密鍵、GitHub・クラウドの認証情報、本番ファイルはコンテナ外に置く。[Docker の seccomp](https://docs.docker.com/engine/security/seccomp/) · [ヘッドレス環境での ChatGPT 認証](https://learn.chatgpt.com/docs/auth#login-on-headless-devices)

## Phase 2 · ホストの監視を付けずに1サイクル

```sh
docker compose exec -T -e MAX_CYCLES=1 -e RESULT_TIMEOUT=10 -e POLL=1 \
  codex-dev sh .autoloop/autoloop.sh
jq '{status,sha,summary}' "$APP_WORKSPACE/.deploy/cycle.json"
git -C "$APP_WORKSPACE" log -2 --oneline
cat "$APP_WORKSPACE/.deploy/request"
```

**合格**は、選ばれた項目だけが完了し、実装・バックログの両コミットがステージ検査を通り、対象ブランチが fast-forward され、`cycle.json`、`request`、HEAD が同じ SHA を示すこと。ホスト監視がないため、結果待ちタイムアウトによる終了コード 1 は想定内。**停止**は、改変、不正なレポート、検証失敗、SHA 不一致。**復旧**は、feature ブランチ、差分、レポートを確認する。fast-forward 後に失敗した場合は、対象ブランチの変更をレビューまたは取り消してから再開する。未解決の要求は調査のために残る。

## Phase 3 · 5回・10回の連続運転と再起動

以下は試験用クローンだけで、別の端末から動かすホスト応答スタブ。ローカル `main` と要求が一致する場合だけ応答し、push やデプロイは行わない。

```sh
cd "$APP_WORKSPACE"
while sleep 1; do
  [ -f .deploy/request ] && [ ! -L .deploy/request ] || continue
  sha=$(cat .deploy/request) || continue
  [ "$sha" = "$(git rev-parse --verify main)" ] || break
  [ ! -e ".deploy/result-$sha" ] || continue
  result_tmp=$(mktemp .deploy/.trial-result.XXXXXX) || break
  printf '{"status":"ok","sha":"%s"}\n' "$sha" >"$result_tmp"
  mv -T -- "$result_tmp" ".deploy/result-$sha"
done
```

5回用と10回用には別の試験用クローンを使うか、前回の結果を確認して要求を手動で退避する。試験項目を必要な件数だけ用意する。

```sh
docker compose exec -T -e MAX_CYCLES=5 codex-dev sh .autoloop/autoloop.sh
# In the separate 10-item trial
docker compose exec -T -e MAX_CYCLES=10 codex-dev sh .autoloop/autoloop.sh
```

**合格**は、項目ごとに別の SHA と対応する応答が1つずつあり、同じワークスペースの二重起動が排他ロックで停止し、未応答の要求が残る状態では再起動後に Codex が始動しないこと。中断試験では、Codex 実行中の試験サービスだけを停止するか、結果待ちの間に応答スタブを停止する。サービスを再起動し、単一サイクルのコマンドで確認する。**停止**は、要求の上書き、再起動後の旧応答の採用、起動タイムアウト後の実行プロセス残留。**復旧**は、要求 SHA と応答を照合し、未解決や失敗時はファイルを残して調査する。結果を確定できたら明示的に退避し、ブランチと作業ツリーを確認して再開する。

## Phase 4 · 承認後の24時間運転と隔離デプロイ試験

明示的な承認を得てから、専用の試験プロジェクトと利用枠を確保したアカウントで行う。十分な無害な項目を用意し、応答スタブまたは専用の試験ホストを用意する。tmux で非公開のログを記録する。実行時間の制限は別の Compose コンテナ内で適用する。

```sh
tmux new -s codex-soak
```

```sh
umask 077
docker compose run --rm --no-deps -T -e MAX_CYCLES=1000 codex-dev \
  timeout --kill-after=20s 24h sh .autoloop/autoloop.sh >>"$TRIAL_DIR/soak.log" 2>&1
```

```sh
docker stats --no-stream
docker system df
df -h "$APP_WORKSPACE" "$CODEX_STATE"
tail -f "$TRIAL_DIR/soak.log"
```

**合格**は、合意した時間まで CPU・メモリ・ディスクの使用量が予算内で推移すること、または、意図的に試した利用枠・タイムアウト境界で安全に停止すること。予定時間に達しなかった場合は途中終了として記録する。デプロイは別の隔離環境で、試験用 bare リポジトリ、ローカルファイルのリモート、使い捨てのデプロイ先、レビュー済みのホストスクリプトを使って試す。最初は `autodeploy.sh codex-trial --dry-run` を実行する。対象が試験環境だけであることを確認してから、応答スタブを外して通常の `autodeploy.sh codex-trial` の要求処理を検証する。**停止**は、検証エラー、OOM、ディスク不足、利用枠切れ、復旧失敗。**復旧**は、ログと要求状態を確認し、容量・利用枠・サービスの状態を正常にしてから、確認済みの試験状態でやり直す。このリポジトリに DB マイグレーション処理はない。

## 設定、保護機構、停止手順

- `AUTOLOOP_CODEX_TIMEOUT` は正の整数秒で、既定は900秒。GNU `timeout` が TERM を送り、5秒経っても終了しない場合は KILL を送る。Linux の子プロセス回収機構が、別のプロセスグループやセッションに移った子孫も制御シェルの続行前に回収する。Python 3、GNU `timeout`、読み取り可能な Linux procfs が必要。`flock` は検証、Codex 実行、Git 更新、デプロイ結果待ちの全体で `.deploy/.codex-loop.lock` を保持する。ロックファイルの inode は維持する。`MAX_CYCLES`、`RESULT_TIMEOUT`、`POLL` でループを制御する。自動リトライや API キーへの切り替えは行わない。障害時は結果、認証状況、利用枠を確認する。[Linux の子プロセス回収機構](https://man7.org/linux/man-pages/man2/PR_SET_CHILD_SUBREAPER.2const.html)
- 既存の要求がある場合、再起動したループは事前検証より前に停止する。実行中は自身の要求より新しく、SHA が一致する結果だけを採用する。同じループが次のサイクルに進む場合だけ、成功を確認済みの要求を退避する。エージェント・認証・検証の生出力はループログへ流さない。理由は非公開の端末で `jq -r '.summary' .deploy/cycle.json` で確認し、デプロイの詳細はホストの journal を確認する。運用ログはローテーションする。
- 受け入れテストが無効でも、保護された検証コマンドの失敗、改変検知、Git 状態の不一致、gitleaks の検出でローカルの fast-forward を止める。fast-forward 後や共通ループの検証に失敗するとデプロイ要求を発行しない。独立した受け入れ判定が必要な場合は `AUTOLOOP_CODEX_ACCEPTANCE=yes` を設定し、`.autoloop/acceptance.sh` と信頼するヘルパー・期待値を `.autoloop/` で追跡する。それ以外に依存する場合は、リポジトリ内の正規パスを `AUTOLOOP_CODEX_ACCEPTANCE_DEPS` に空白区切りで列挙する。コミット内容と一致しないファイル、未追跡ファイル、リンクを拒否する。アプリはテスト対象として使い、判定と実行制御は信頼する側に置く。任意のシェルスクリプトの未申告依存は自動検出できない。受け入れテストはオフラインで、ワークスペースを読み取り専用にして実行する。一時データは `TMPDIR` に書く。
- `CODEX_HOME` はプロジェクトごとに専用の非公開ディレクトリをワークスペース外に用意する。認証とログも非公開で扱う。ループはプロファイルを指定し、プロジェクト設定を未信頼として扱い、モデルを呼ぶ前に隔離を確認する。独自の検証スクリプトやポリシーも監視対象に入れる。チェック間に元に戻された変更は見逃す可能性があるため、ホストの許可リスト、履歴スキャン、本番ビルド時のオフラインテストも維持する。[Codex の権限](https://learn.chatgpt.com/docs/permissions)
- 無人運転では tmux 内で起動し、非公開ログに追記する。`Ctrl-b d` で離脱できる。`docker compose stop codex-dev` は隔離した試験サービスを停止する。運用環境で未処理のデプロイ要求を扱うときは、先にホスト監視とタイマーを停止し、起動済みのデプロイを確認する。即時復旧はアプリの既知の正常イメージを使い、恒久対応はレビュー済みの revert を使う。デプロイ例は旧イメージへの復旧を試みるため、復旧失敗は別途調査する。
- Claude Code に切り替える場合はループを停止し、要求を確認して、Claude 用イメージと別の状態ディレクトリ、[Claude のスキル](../examples/claude-code/autocycle.md)と[設定](../container/config.example)を使う。どちらも `AUTOLOOP_CYCLE_CMD` で切り替える。Codex に戻す場合は現行のスクリプト・設定をまとめて入れ替え、事前検査と単一サイクルから始める。

`make test` はスタブと一時 Git リポジトリを使用する。`make lint` は ShellCheck を使用する。`sh tests/test-codex-offline.sh` は実 Codex CLI と gitleaks を合成データで検査し、モデルは呼び出さない。npm 版の実行ファイルがシステムパス外にある場合は、`CODEX_TEST_RUNTIME_DIR` に Codex のランタイムディレクトリだけを指定する。認証済み実エージェント、試験ホスト の Docker 統合、長時間運転は導入先で別途検証する。
