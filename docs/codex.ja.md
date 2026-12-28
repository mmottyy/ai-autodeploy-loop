# Docker 上で OpenAI Codex CLI を動かす

[English](codex.md)

Codex はサイクルごとに新しい `codex exec` セッションで1項目を実装・テストする。開発コンテナの制御シェルが項目の選択、ステージ内容の検査、コミット、対象ブランチへの fast-forward、再検証を担当する。共通ループは検証済みの SHA をデプロイ要求として発行する。最終判定、push、デプロイには[既存のホスト側セットアップ](install-host.md)を使う。

## V1 の隔離境界

V1 の実行隔離境界は専用の Docker 開発コンテナだけです。`.autoloop/config` の `export AUTOLOOP_CODEX_ISOLATION=docker` で、この方式を明示的に選びます。設定が未指定、不明な値、または隔離検査に失敗した場合は、Codex を起動せず停止します。サイクルは `codex exec --dangerously-bypass-approvals-and-sandbox` を使い、Codex 内部のサンドボックスと承認プロンプトを無効にします。通常の検証スクリプトも同じ開発コンテナで実行します。Docker 標準 seccomp、非 root、`cap_drop: [ALL]`、`no-new-privileges` を使います。開発コンテナには専用ワークスペースと専用 Codex 状態ディレクトリだけをホストからマウントします。Docker ソケット、ホストのホーム、SSH キーやエージェント、GitHub・クラウド認証情報、本番ファイルはコンテナ外に置きます。ホスト上で Codex サイクルを直接実行しないでください。[Codex CLI の実行オプション](https://learn.chatgpt.com/docs/developer-commands?surface=cli) · [Docker seccomp](https://docs.docker.com/engine/security/seccomp/) · [Docker の SELinux マウントラベル](https://docs.docker.com/engine/storage/bind-mounts/#configure-the-selinux-label)

V1 では同じ UID で動く Codex とテストコードが `CODEX_HOME` の ChatGPT 認証情報、`.git`、検証・制御ファイル、`.deploy/` を読み書きできます。コンテナから到達可能な宛先への通信も可能です。認証情報やソースの流出、検証結果の改変、デプロイ要求・応答の偽造が残存リスクです。監視ファイルのハッシュ、ロック、秘密検査、SHA 照合は通常の運用ミスや一部の変更を検出するための仕組みで、同じ UID に対するアクセス制御にはなりません。Docker の SELinux 連携はホストとの隔離に作用します。コンテナ内の同一 UID からは、引き続き同じファイルにアクセスできます。偽造リクエストにもホスト側の既存ポリシーとデプロイ前の検証が適用されます。専用の試験用アカウントと使い捨てクローンで検証してください。将来の設計は [V3 設計メモ](codex-v3.md) に記録しています。

## 試験ホスト での V1 単一サイクル検証結果

**完全合格。** 選択した項目の実装とテストが通り、制御スクリプトが実装と `BACKLOG.md` の完了更新をそれぞれコミットした。試験ブランチは fast-forward し、`.deploy/cycle.json`、`.deploy/request`、ブランチ先端の SHA が一致した。app-server で標準スキルを事前初期化した後、改変監視を有効にしたままサイクルを完了し、標準スキルのハッシュが前後で一致した。今回の合格範囲はデプロイ要求の生成まで。

## Oracle Linux 9.9（ARM64）での V1 検証結果

試験ホストでは Docker Engine 29.10.2、Docker Compose 5.8.1、Codex CLI 0.177.4 を使用した。Docker デーモンに `"selinux-enabled": true` を設定し、SELinux Enforcing の下で、実プロセスが `container_t`、専用バインド元が `container_file_t` となり、両者の MCS カテゴリが一致した。このバージョンの組み合わせでは、Compose が長形式の `bind.selinux: Z` を解決しても Engine のマウント設定に再ラベルの指定が渡らなかった。Phase 1 で使う短形式 `:Z` は Engine に渡り、専用ディレクトリの再ラベル付与に成功した。

- **起動時の隔離検査。** コンテナ外、Docker の明示指定なし、root、capability の上限が非ゼロ、`no-new-privileges` 無効、seccomp 無効はそれぞれ終了コード 1 で停止した。隔離条件を満たすコンテナでは起動を許可した。拒否試験でモデルは呼び出していない。
- **3サイクル連続運転。** 認証済み Codex が3件を完了し、直線履歴に6コミットを生成した。各サイクルの SHAでテストが通り、レポート、要求、模擬応答、Git 履歴が一致した。標準スキルと監視対象のハッシュは基準値と一致し、作業ツリーはクリーンだった。ループは `MAX_CYCLES=3` に到達し、終了コード 0 で停止した。
- **実際の自動デプロイ。** 初回は試験イメージ内で Node.js の上位ディレクトリが root 所有の `0700` となり、UID 1000 が実行ファイルに到達できなかった。既存のホストスクリプトは `fail` を返し、ループは終了コード 1 で停止した。再試験では試験イメージに必要なディレクトリの通過権限、アプリの読み取り権限、Node.js の実行権限を付与した。イメージの起動とヘルスチェックを事前確認し、新規環境で dry-run に続いて既存のホストスクリプトを実行した。ローカル bare に限定した push、ビルド、起動、ヘルスチェックが成功し、HTTP 応答で `Trail map online` を確認した。レポート、要求、ローカル bare、デプロイ先、イメージのリビジョン、成功結果の SHA はすべて一致した。ループは成功結果を受け取り、終了コード 0 で停止した。ホスト Git は試験を通して `file` プロトコルに限定した。

## Phase 1 · OCI Ampere 上で隔離した試験環境を構築する

隔離試験用の ARM64 ホストにある Docker Engine と Compose プラグイン（`docker compose`） を使う。以下は同じ Bash セッションで順に実行し、想定外の非ゼロ終了があれば停止する。新規ディレクトリと固有の Compose プロジェクトを使う。例では開発サービスを CPU 1 コア相当、メモリ 2 GiB、256 プロセスに制限する。ビルド前に空きメモリ、作業領域と Docker データ領域の空き容量、既存負荷を確認する。本番や Claude Code のループに影響する場合はビルドを見送る。試験中は全体の prune、デーモン再起動、別サービスの変更を避ける。

ここでの SELinux 検査は Oracle Linux／RHEL 系の実機試験条件です。V1 の実行時検査は Docker の明示指定、コンテナマーカー、UID、capability、`no-new-privileges`、seccomp を確認します。Ubuntu、Debian、AppArmor 環境、Docker Desktop は未検証です。Oracle Linux／RHEL 系の試験ホストでは、ホスト管理者が既存のデーモン設定を保持したうえで、`/etc/docker/daemon.json` に `"selinux-enabled": true` を設定します。計画した再起動の前に `dockerd --validate --config-file=/etc/docker/daemon.json` で検証してください。短形式 `:Z` の対象は2つの専用バインド元に限定します。[Oracle Linux 向け Docker](https://docs.docker.com/engine/install/oraclelinux/) · [Compose のサービス設定](https://docs.docker.com/reference/compose-file/services/)

```sh
set -euo pipefail
umask 077
EVIDENCE=$(mktemp -d "$(realpath -e "$HOME")/codex-arm64-evidence.XXXXXX")
test "$(uname -m)" = aarch64
test "$(id -u)" -ne 0
docker version
docker compose version
docker buildx version
test "$(getenforce)" = Enforcing
git --version                  # 2.39+ for the host deployment script
{
  free -h
  df -h "$HOME"
  docker_root=$(docker info --format '{{.DockerRootDir}}')
  df -h "$docker_root" || printf 'Confirm Docker data filesystem headroom with the host operator.\n'
  docker system df
} 2>&1 | tee "$EVIDENCE/resources.log"
```

### 検証対象のリビジョンを反映する

V1 のレビュー済みコミットの完全な SHA を `REV` に設定する。対象コミットが 試験ホスト にあれば、レビュー済みチェックアウトからその場で `git archive` する。チェックアウトのブランチや作業ツリーはそのまま使える。オブジェクトがない場合は、対象コミットを持つ端末で同じ Git tar を作り、SHA-256 を控えて tar だけを SSH で `$TRIAL_DIR/source.tar` に送る。その場合は展開前に転送前後の SHA-256 が一致することを確認する。どちらの方法でも tar 内のコミット ID を照合する。[git archive](https://git-scm.com/docs/git-archive) · [git get-tar-commit-id](https://git-scm.com/docs/git-get-tar-commit-id)

```sh
umask 077
REV='REPLACE_WITH_REVIEWED_COMMIT_SHA'
[[ "$REV" =~ ^[0-9a-f]{40}$ ]]
REVIEWED_REPO="$HOME/ai-autodeploy-loop"
TRIAL_DIR=$(mktemp -d "$(realpath -e "$HOME")/codex-arm64-trial.XXXXXX")
PROJECT="codex-arm64-$(basename "$TRIAL_DIR" | sed 's/.*\.//' | tr '[:upper:]' '[:lower:]')"
printf '%s\n%s\n' "$PROJECT" "$REV" >"$TRIAL_DIR/.trial-owner"
printf 'TRIAL_DIR=%s\nEVIDENCE=%s\n' "$TRIAL_DIR" "$EVIDENCE"

if git -C "$REVIEWED_REPO" cat-file -e "$REV^{commit}" 2>/dev/null; then
  git -C "$REVIEWED_REPO" archive --format=tar "$REV" >"$TRIAL_DIR/source.tar"
else
  printf 'Archive the exact revision elsewhere, transfer and verify it at %s/source.tar\n' "$TRIAL_DIR"
fi
```
対象がなかった場合だけ、コミットを持つ端末で実行する。`trial-user@trial-host.example.invalid` と `TRIAL_ON_HOST` は実際の接続先・表示された絶対パスに置き換える。試験ホスト 側の同じ試験ディレクトリで `sha256sum -c source.tar.sha256` が成功してから次へ進む。

```sh
(
  set -eu
  REV='REPLACE_WITH_REVIEWED_COMMIT_SHA'
  TRIAL_ON_HOST='/home/trial-user/codex-arm64-trial.XXXXXX'
  transfer=$(mktemp -d)
  trap 'rm -f -- "$transfer/source.tar" "$transfer/source.tar.sha256"; rmdir -- "$transfer"' EXIT
  git archive --format=tar "$REV" >"$transfer/source.tar"
  (cd "$transfer" && sha256sum source.tar >source.tar.sha256)
  scp "$transfer/source.tar" "$transfer/source.tar.sha256" "trial-user@trial-host.example.invalid:$TRIAL_ON_HOST/"
)
```


### 試験アプリと開発イメージを準備する

レビュー済み対象アプリから、ホストの監視対象外に使い捨ての単独クローンを作る。対象アプリの `AGENTS.md` をレビューし、ビルド・テストと履歴の秘密検査を `.autoloop/verify.sh` に設定する。`BACKLOG.md` を用意する。単一サイクル試験では `## Next` に無害な項目を1件追加する。3サイクル試験では Phase 3 のブランチとバックログの準備手順に従う。セットアップを試験用クローンにコミットする。アプリ固有の依存は開発イメージに組み込む。

```sh
if [ -f "$TRIAL_DIR/source.tar.sha256" ]; then
  (cd "$TRIAL_DIR" && sha256sum -c source.tar.sha256)
fi
test "$(git get-tar-commit-id <"$TRIAL_DIR/source.tar")" = "$REV"
sha256sum "$TRIAL_DIR/source.tar" >"$EVIDENCE/source.sha256"
printf '%s\n' "$REV" >"$EVIDENCE/source.commit"
mkdir "$TRIAL_DIR/source" "$TRIAL_DIR/build"
tar -xf "$TRIAL_DIR/source.tar" -C "$TRIAL_DIR/source"
LOOP_SOURCE="$TRIAL_DIR/source"

export APP_WORKSPACE="$TRIAL_DIR/app" CODEX_STATE="$TRIAL_DIR/state"
export DEV_UID="$(id -u)" DEV_GID="$(id -g)"
git clone --no-local --branch main "$HOME/myapp-reviewed" "$APP_WORKSPACE"
cd "$APP_WORKSPACE"
git remote remove origin
git config --local user.name Autoloop
git config --local user.email autoloop@example.invalid
mkdir -p .autoloop
cp "$LOOP_SOURCE/container/autoloop.sh" "$LOOP_SOURCE/container/codex-cycle.sh" \
  "$LOOP_SOURCE/container/codex-supervise.py" "$LOOP_SOURCE/container/codex-usage.py" .autoloop/
cp "$LOOP_SOURCE/container/config.codex.example" .autoloop/config
cp "$LOOP_SOURCE/container/verify.sh.example" .autoloop/verify.sh
cp "$LOOP_SOURCE/examples/codex/autocycle.md" .autoloop/
test -e AGENTS.md || cp "$LOOP_SOURCE/examples/codex/AGENTS.md" AGENTS.md
printf '\n/.deploy/\n' >> .gitignore
install -d -m 700 "$CODEX_STATE" "$CODEX_STATE/.codex"
install -m 600 "$LOOP_SOURCE/examples/codex/config.toml.example" "$CODEX_STATE/.codex/config.toml"

dc() {
  docker compose -p "$PROJECT" -f "$TRIAL_DIR/compose.yaml" "$@"
}
```

レビュー済みのベースタグを両方とも digest に解決し、マニフェストで `linux/arm64` 対応を確認してからビルドする。使用したイメージ参照、npm のバージョンと integrity、完成した開発イメージ ID を証跡に残す。再試験では記録した digest を再利用する。例の Debian パッケージは設定済みリポジトリから解決される。ビルドコンテキストは専用のビルド用ファイルだけに絞り、アプリ、Codex 認証情報、証跡は含めない。[Docker のマニフェスト確認](https://docs.docker.com/reference/cli/docker/buildx/imagetools/inspect/) · [npm view](https://docs.npmjs.com/cli/v11/commands/npm-view/)

```sh
pin_image() {
  local tag=$1 manifest=$2 digest
  docker buildx imagetools inspect "$tag" >"$manifest" || return 1
  digest=$(awk '$1 == "Digest:" && !seen++ { print $2 }' "$manifest")
  [[ "$digest" =~ ^sha256:[a-f0-9]{64}$ ]] || return 1
  docker buildx imagetools inspect "$tag@$digest" >"$manifest" || return 1
  grep -Eq 'Platform:[[:blank:]]+linux/arm64([/[:blank:]]|$)' "$manifest" || return 1
  printf '%s@%s\n' "$tag" "$digest"
}
NODE_IMAGE=$(pin_image docker.io/library/node:24-bookworm-slim "$EVIDENCE/node-manifest.txt")
GITLEAKS_IMAGE=$(pin_image ghcr.io/gitleaks/gitleaks:v8.30.1 "$EVIDENCE/gitleaks-manifest.txt")
export NODE_IMAGE GITLEAKS_IMAGE
printf '%s\n' "$NODE_IMAGE" "$GITLEAKS_IMAGE" >"$EVIDENCE/base-images.txt"
```

同梱の Containerfile を専用ビルドコンテキストにコピーし、`$TRIAL_DIR/compose.yaml` を作る。例はホスト UID/GID を使う。Docker が UID を再マッピングする場合は、試験用の2つのマウントがコンテナ内 UID で書き込み可能か確認する。SELinux は有効のままにする。

```sh
cp "$LOOP_SOURCE/examples/codex/Containerfile" "$TRIAL_DIR/build/Dockerfile"
```

```yaml
services:
  codex-dev:
    platform: linux/arm64
    build:
      context: ./build
      args:
        NODE_IMAGE: "${NODE_IMAGE:?set NODE_IMAGE}"
        GITLEAKS_IMAGE: "${GITLEAKS_IMAGE:?set GITLEAKS_IMAGE}"
    user: "${DEV_UID:?set DEV_UID}:${DEV_GID:?set DEV_GID}"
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
      - "${APP_WORKSPACE:?set APP_WORKSPACE}:/workspace:Z"
      - "${CODEX_STATE:?set CODEX_STATE}:/home/codex:Z"
```

```sh
dc config >"$EVIDENCE/compose.resolved.yaml"
dc --progress plain build codex-dev 2>&1 | tee "$EVIDENCE/build.log"
dc up -d --no-deps codex-dev
cid=$(dc ps -q codex-dev)
test -n "$cid"
docker image inspect --format '{{.Id}} {{.Os}}/{{.Architecture}}' \
  "$(docker inspect --format '{{.Image}}' "$cid")" >"$EVIDENCE/image-id.txt"
dc exec -T codex-dev cat /usr/local/share/codex-npm.json >"$EVIDENCE/codex-npm.json"
dc exec -T codex-dev sh -ec '
  test "$(id -u)" -ne 0
  test -w /workspace
  test -w "$CODEX_HOME"
  codex --version
' | tee "$EVIDENCE/codex-version.txt"
grep -qx 'codex-cli 0.177.4' "$EVIDENCE/codex-version.txt"
```

### ログイン前に Docker の隔離と CLI 設定を確認する

Docker の SELinux サポートとコンテナのラベル、標準 seccomp の有効状態、実効 capability、`no-new-privileges` を確認する。`--preflight` はモードの明示指定、Docker の `/.dockerenv` マーカー、プロセスの UID・capability・`no-new-privileges`・seccomp フィルターを確認してから、CLI とタイムアウト監視の前提、MCP と実行ルールを検査する。標準 seccomp プロファイルの指定と SELinux Enforcing はホスト側のコマンドで確認する。必要に応じて承認済みのホスト権限で `/proc` を読み、実プロセスと両方のバインド元のラベルをログイン前に照合する。確認が失敗したらログイン前に停止し、非公開の `preflight.log` を確認する。所有権・ラベルの確認は試験専用のマウントで行い、Docker やホストの保護設定を緩めない。

```sh
{
  getenforce
  test "$(getenforce)" = Enforcing
  docker_security=$(docker info --format '{{json .SecurityOptions}}')
  printf '%s\n' "$docker_security" | jq -e '
    index("name=selinux") != null and index("name=seccomp,profile=builtin") != null'
  docker inspect --format '{{json .HostConfig.SecurityOpt}}' "$cid" |
    jq -e '. == ["no-new-privileges:true"]'
  process_label=$(docker inspect --format '{{.ProcessLabel}}' "$cid")
  mount_label=$(docker inspect --format '{{.MountLabel}}' "$cid")
  [[ "$process_label" == *:container_t:s0:c*,c* ]]
  mcs=${process_label#*:container_t:}
  [[ "$mount_label" == *":container_file_t:$mcs" ]]
  pid=$(docker inspect --format '{{.State.Pid}}' "$cid")
  live_label=$(tr -d '\000' <"/proc/$pid/attr/current")
  test "$live_label" = "$process_label"
  printf 'process=%s\nmount=%s\n' "$live_label" "$mount_label"
  for directory in "$APP_WORKSPACE" "$CODEX_STATE"; do
    bind_label=$(stat -c %C -- "$directory")
    [[ "$bind_label" == *":container_file_t:$mcs" ]]
    printf '%s %s\n' "$bind_label" "$directory"
  done
  dc exec -T codex-dev sh -ec '
    grep -E "^(Uid|Cap(Prm|Eff|Bnd)|NoNewPrivs|Seccomp):" /proc/self/status
    . ./.autoloop/config
    sh .autoloop/codex-cycle.sh --preflight
  '
} >"$EVIDENCE/preflight.log" 2>&1
cat "$EVIDENCE/preflight.log"
```

確認が通ったら、端末を記録しない対話セッションでデバイスコード認証を行う。ChatGPT 側でデバイスコード認証を許可する。ログイン出力とワンタイムコードは証跡に含めない。`codex login status` が ChatGPT ログインを示すことを確認してからサイクルに進む。[ヘッドレス環境での ChatGPT 認証](https://learn.chatgpt.com/docs/auth#login-on-headless-devices)

```sh
dc exec codex-dev sh -c 'umask 077; codex login --device-auth'
dc exec -T codex-dev codex login status
```

### ループ起動前に標準スキルを初期化する

新規の `CODEX_HOME` では、Codex が初回利用時に `skills/.system` を展開することがある。ループは `$CODEX_HOME/skills` 全体を監視し、起動時に基準ハッシュを記録するため、サイクル中に初回展開が起きると改変検知で停止する。事前検査とログインの後、ループと同じコンテナ、作業ディレクトリ、UID、`CODEX_HOME` で標準スキルを初期化する。標準入出力で app-server に `initialize` と `initialized` を送り、`skills/list` を呼び出す。app-server が終了してからループを起動する。`AUTOLOOP_GUARD_CODEX=yes` と監視パスを維持し、新しい試験用状態ディレクトリごとに実施する。スキルの検出や基準ハッシュの取得に失敗したら停止する。[Codex CLI 0.177.4 の app-server プロトコル](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/app-server/README.md)

```sh
dc exec -T codex-dev timeout --kill-after=5s 60s python3 -I - \
  >"$EVIDENCE/skills-init.log" 2>&1 <<'PY'
import json
import os
import subprocess

cwd = os.getcwd()
with subprocess.Popen(
    ["sh", "-ec", """
        . ./.autoloop/config
        CODEX_SOURCE_ONLY=yes
        . ./.autoloop/codex-cycle.sh
        codex_cli app-server --listen stdio://
    """],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
) as server:
    def send(method, params, request_id=None):
        message = {"method": method, "params": params}
        if request_id is not None:
            message["id"] = request_id
        print(json.dumps(message), file=server.stdin, flush=True)

    def response(request_id):
        for line in server.stdout:
            message = json.loads(line)
            if message.get("id") == request_id:
                if "error" in message or "result" not in message:
                    raise SystemExit(f"app-server request {request_id} failed")
                return message["result"]
        raise SystemExit(f"no response to app-server request {request_id}")

    send("initialize", {"clientInfo": {"name": "autoloop_trial", "version": "1"}}, 1)
    response(1)
    send("initialized", {})
    send("skills/list", {"cwds": [cwd], "forceReload": True}, 2)
    listing = response(2)
    if not any(entry["cwd"] == cwd and not entry["errors"] for entry in listing["data"]):
        raise SystemExit("skill discovery did not succeed for the workspace")
    server.stdin.close()
    if server.wait() != 0:
        raise SystemExit("app-server exited with an error")
print("Standard skill discovery completed")
PY

skills_snapshot() {
  dc exec -T codex-dev sh -ec '
    CODEX_SOURCE_ONLY=yes
    . ./.autoloop/codex-cycle.sh
    root="$CODEX_HOME/skills/.system"
    test -d "$root"
    skill=$(find "$root" -type f -name SKILL.md -print -quit)
    test -n "$skill"
    manifest=$(codex_policy_path "$root")
    printf "%s\n" "$manifest" | LC_ALL=C sort | sha256sum
  '
}
skills_snapshot >"$EVIDENCE/skills.before.sha256"
```

## Phase 2 · ホストの監視を付けずに1サイクル

```sh
test -z "$(git -C "$APP_WORKSPACE" remote)"
baseline=$(git -C "$APP_WORKSPACE" rev-parse HEAD)
printf '%s\n' "$baseline" >"$EVIDENCE/app-baseline.txt"
cycle_rc=0
dc exec -T -e MAX_CYCLES=1 -e RESULT_TIMEOUT=10 -e POLL=1 \
  codex-dev sh .autoloop/autoloop.sh >"$EVIDENCE/single-cycle.log" 2>&1 || cycle_rc=$?
printf '%s\n' "$cycle_rc" >"$EVIDENCE/single-cycle.exit"
tail -n 25 "$EVIDENCE/single-cycle.log"
dc exec -T codex-dev jq '{status,sha,summary}' .deploy/cycle.json
git -C "$APP_WORKSPACE" log -2 --oneline
cat "$APP_WORKSPACE/.deploy/request"
head_sha=$(git -C "$APP_WORKSPACE" rev-parse HEAD)
test "$cycle_rc" -eq 1
test "$(cat "$APP_WORKSPACE/.deploy/request")" = "$head_sha"
test ! -e "$APP_WORKSPACE/.deploy/result-$head_sha"
grep -Fq "requested a deploy of $head_sha" "$EVIDENCE/single-cycle.log"
grep -Fq 'no deploy result within 10s' "$EVIDENCE/single-cycle.log"
dc exec -T codex-dev jq -e --arg sha "$head_sha" '.status == "ready" and .sha == $sha' .deploy/cycle.json
```

**合格**は、選ばれた項目だけが完了し、実装・バックログの両コミットがステージ検査を通り、対象ブランチが fast-forward され、`cycle.json`、`request`、HEAD が同じ SHA を示すこと。ホスト監視がないため、結果待ちタイムアウトによる終了コード 1 は想定内。**停止**は、改変、不正なレポート、検証失敗、SHA 不一致。**復旧**は、feature ブランチ、差分、レポートを確認する。Codex が止まった場合や fast-forward 前に検証が失敗した場合、途中の作業はステージ検査を通したうえで feature ブランチに `wip: <状態>: <項目>` としてコミットされ、対象ブランチに戻るので、作業ツリーはきれいになる。検査に引っかかった場合は、コミットせず feature ブランチに残す。fast-forward 後に失敗した場合は、対象ブランチの変更をレビューまたは取り消してから再開する。未解決の要求は調査のために残る。

ループ停止後、初期化直後と停止後の標準スキルのハッシュを照合する。スナップショットには Codex の改変監視と同じパス、モード、ファイルハッシュの検査を使う。

```sh
skills_snapshot >"$EVIDENCE/skills.after.sha256"
cmp "$EVIDENCE/skills.before.sha256" "$EVIDENCE/skills.after.sha256"
```

## Phase 3 · 独立した環境で3サイクル連続運転

Phase 1 を、新しい Compose プロジェクト、単独クローン、状態ディレクトリ、デバイスログイン、非公開の証跡ディレクトリでやり直す。レビュー済みの V1 リビジョンを使用し、イメージ ID と CLI のバージョンを記録する。レビュー済みのアプリを起点にし、単一サイクル試験のクローン、その試験で作成したコミット、認証情報、`.deploy/` は元の環境に置く。同じ Docker 隔離検査を実施し、新しいクローンがホストの監視やタイマーの対象外であることを確認する。Git リモートを持たない状態で、下記の模擬応答だけを使う。

Phase 1 の試験アプリ準備時に、ローカルの `codex-v1-trial` ブランチを作成して切り替える。`.autoloop/config` で `AUTOLOOP_BRANCH=codex-v1-trial` を設定し、試験用の `BACKLOG.md` には、`## Next` の下に `- [ ] ` で始まる無害で内容が異なる3件だけを未完了項目として用意する。各項目は独立して検証できる変更にし、セットアップを試験ブランチにコミットする。Phase 1 の事前検査、ログイン、標準スキルの初期化を済ませたら、この3サイクル試験に進む。開始時点のコミットにタグを付ける。

```sh
dc exec -T codex-dev git tag codex-v1-trial-start
```

`MAX_CYCLES=3` でループを1回だけ起動する。同じ試験コンテナ内の模擬応答処理は、各 `ready` レポートを保存してから対応する SHA に応答する。最初の2件の要求は、ループが次のサイクルを開始する際に退避する。3件目の要求は、上限で停止した時点で残る。模擬応答処理が書き込むのは試験の証跡と模擬結果ファイルだけ。

```sh
trial_rc=0
dc exec -T -e MAX_CYCLES=3 -e RESULT_TIMEOUT=30 -e POLL=1 \
  codex-dev bash -seuo pipefail >"$EVIDENCE/three-cycles.log" 2>&1 <<'SH' || trial_rc=$?
umask 077
branch=codex-v1-trial
test "$(git branch --show-current)" = "$branch"
test -z "$(git remote)"
test -z "$(git status --porcelain)"
[[ ! -e .deploy && ! -L .deploy ]]
test "$(grep -c '^- \[ \] ' BACKLOG.md)" -eq 3
test "$(git rev-parse HEAD)" = "$(git rev-parse refs/tags/codex-v1-trial-start)"

CODEX_SOURCE_ONLY=yes
. ./.autoloop/codex-cycle.sh
receive() {
  for n in 1 2 3; do
    while [[ ! -e .deploy/request && ! -L .deploy/request ]]; do sleep 1; done
    [[ -d .deploy && ! -L .deploy && -f .deploy/request && ! -L .deploy/request ]] || return 1
    sha=$(cat .deploy/request)
    [[ "$sha" =~ ^[0-9a-f]{40}$ ]]
    codex_request_matches "$sha"
    test "$(git rev-parse --verify "refs/heads/$branch")" = "$sha"
    test "$(git symbolic-ref --short HEAD)" = "$branch"
    result=".deploy/result-$sha"
    test ! -e "$result" && test ! -L "$result" || return 1
    jq -e --arg sha "$sha" 'select(.status == "ready" and .sha == $sha) | {status,sha,item}' \
      .deploy/cycle.json >".deploy/trial-cycle-$n.json"
    printf 'simulated result %s: %s\n' "$n" "$sha"
    tmp=$(mktemp .deploy/.trial-result.XXXXXX)
    printf '{"status":"ok","sha":"%s"}\n' "$sha" >"$tmp"
    mv -nT -- "$tmp" "$result"
    test ! -e "$tmp"
    if [[ "$n" != 3 ]]; then
      until [[ -f ".deploy/request-$sha" ]]; do sleep 1; done
    fi
  done
}

receive &
receiver_pid=$!
trap 'kill "$receiver_pid" 2>/dev/null || true; wait "$receiver_pid" 2>/dev/null || true' EXIT
timeout --kill-after=20s 55m sh .autoloop/autoloop.sh
wait "$receiver_pid"
SH
printf '%s\n' "$trial_rc" >"$EVIDENCE/three-cycles.exit"
skills_snapshot >"$EVIDENCE/skills.after.sha256"
cmp "$EVIDENCE/skills.before.sha256" "$EVIDENCE/skills.after.sha256"
test "$trial_rc" -eq 0
grep -Fq 'reached MAX_CYCLES (3)' "$EVIDENCE/three-cycles.log"
test "$(grep -c 'requested a deploy of ' "$EVIDENCE/three-cycles.log")" -eq 3
test "$(grep -c 'deploy ok: ' "$EVIDENCE/three-cycles.log")" -eq 3
```

保存したレポートをコミット履歴と要求・結果ファイルに照合する。各実装コミットが選択項目に対応することを確認し、[検証証跡の保存手順](#検証証跡を保存して試験環境を片付ける)にある伏字付きの履歴検査を実施する。

```sh
dc exec -T codex-dev bash -seuo pipefail \
  >"$EVIDENCE/three-cycles-evidence.log" <<'SH'
branch=codex-v1-trial
test "$(git branch --show-current)" = "$branch"
test -z "$(git status --porcelain)"
base=$(git rev-parse refs/tags/codex-v1-trial-start)
test "$(git rev-list --count "$base..HEAD")" -eq 6
test -z "$(git rev-list --merges "$base..HEAD")"

previous=$base
for n in 1 2 3; do
  report=".deploy/trial-cycle-$n.json"
  sha=$(jq -er '.sha' "$report")
  [[ "$sha" =~ ^[0-9a-f]{40}$ ]]
  test "$(git rev-parse "$sha~2")" = "$previous"
  test -n "$(git diff-tree --no-commit-id --name-only -r "$sha^")"
  git diff --quiet "$sha~2" "$sha^" -- BACKLOG.md
  test "$(git diff-tree --no-commit-id --name-only -r "$sha")" = BACKLOG.md
  item=$(jq -er '.item | select(startswith("- [ ] "))' "$report")
  grep -Fxq -- "$item" <(git show "$previous:BACKLOG.md")
  expected=$(git show "$previous:BACKLOG.md" |
    ITEM="$item" awk '$0 == ENVIRON["ITEM"] {sub(/\[ \]/, "[x]")} 1')
  printf '%s\n' "$expected" | cmp -s - <(git show "$sha:BACKLOG.md")

  request=".deploy/request-$sha"
  if [[ "$n" == 3 ]]; then request=.deploy/request; fi
  printf '%s\n' "$sha" | cmp -s - "$request"
  result=".deploy/result-$sha"
  [[ -f "$result" && ! -L "$result" && "$result" -nt "$request" ]]
  jq -e --arg sha "$sha" '.status == "ok" and .sha == $sha' "$result" >/dev/null
  jq -c . "$report"
  git log -2 --format='%H %P %s' "$sha"
  git diff --stat "$previous" "$sha"
  previous=$sha
done
test "$previous" = "$(git rev-parse HEAD)"
SH
```

**合格条件**は、1回の起動で3サイクルの上限に到達して終了コードが 0 になること、3件とも検証が通ること、毎回実装と BACKLOG 更新の2コミットが fast-forward で取り込まれること、および相異なる3つの SHA がレポート・要求・結果・ブランチ履歴でそれぞれ一致すること。作業ツリーがクリーンで、履歴の秘密検査が通り、標準スキルのハッシュも一致することを確認する。改変検知、タイムアウト、不正または欠落した結果、SHA 不一致、途中停止は不合格とし、ログと未解決の要求・結果を保存する。再試験は新しい隔離環境で始める。

### 以降の試験 · 5回・10回の連続運転と再起動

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

5回用と10回用には別の試験用クローンを使うか、再起動時の自動退避を利用する。試験項目を必要な件数だけ用意し、新しい状態ディレクトリごとにループ起動前に標準スキルを初期化する。

```sh
dc exec -T -e MAX_CYCLES=5 codex-dev sh .autoloop/autoloop.sh
# In the separate 10-item trial
dc exec -T -e MAX_CYCLES=10 codex-dev sh .autoloop/autoloop.sh
```

**合格**は、項目ごとに別の SHA と対応する応答が1つずつあり、同じワークスペースの二重起動が排他ロックで停止し、再起動時に未応答の要求も退避して新しいサイクルが始まること。中断試験では、Codex 実行中の試験サービスだけを停止するか、結果待ちの間に応答スタブを停止する。サービスを再起動し、単一サイクルのコマンドで確認する。**停止**は、要求の上書き、再起動後の旧応答の採用、起動タイムアウト後の実行プロセス残留。**復旧**は、要求 SHA と応答を照合し、未解決や失敗時はファイルを残して調査する。退避は配布成功を意味しないため、ブランチと作業ツリーを確認して再開する。

## Phase 4 · 承認後の24時間運転と隔離デプロイ試験

明示的な承認を得てから、専用の試験プロジェクトと利用枠を確保したアカウントで行う。十分な無害な項目を用意し、応答スタブまたは専用の試験ホストを用意する。Phase 1 の環境変数と `dc` 関数を確立した tmux セッションで非公開ログを記録する。時間制限は既存の試験コンテナ内で適用する。

```sh
umask 077
dc exec -T -e MAX_CYCLES=1000 codex-dev \
  timeout --kill-after=20s 24h sh .autoloop/autoloop.sh >>"$EVIDENCE/soak.log" 2>&1
```

```sh
docker stats --no-stream
docker system df
df -h "$APP_WORKSPACE" "$CODEX_STATE"
tail -f "$EVIDENCE/soak.log"
```

**合格**は、合意した時間まで CPU・メモリ・ディスクの使用量が予算内で推移すること、または、意図的に試した利用枠・タイムアウト境界で安全に停止すること。予定時間に達しなかった場合は途中終了として記録する。デプロイは別の隔離環境で、試験用 bare リポジトリ、ローカルファイルのリモート、使い捨てのデプロイ先、レビュー済みのホストスクリプトを使って試す。最初は `autodeploy.sh codex-trial --dry-run` を実行する。対象が試験環境だけであることを確認してから、応答スタブを外して通常の `autodeploy.sh codex-trial` の要求処理を検証する。**停止**は、検証エラー、OOM、ディスク不足、利用枠切れ、復旧失敗。**復旧**は、ログと要求状態を確認し、容量・利用枠・サービスの状態を正常にしてから、確認済みの試験状態でやり直す。このリポジトリに DB マイグレーション処理はない。

## 検証証跡を保存して試験環境を片付ける

サイクル停止後、試験ディレクトリ外の非公開の証跡を確認する。コミット ID、イメージ、リソース、事前検査、終了コード、ループログ、サイクル結果の必要項目を保存する。通常のループは検査の生出力を抑制するので、別途履歴を検査し、秘密値を完全に伏せた gitleaks のログと終了コードを保存する。これは制御シェルが実施済みのステージ検査に加える証跡であり、終了コードが非ゼロなら秘密検査は不合格。伏字付きでもパス、コミット情報、診断内容は非公開で扱う。`CODEX_HOME`、ログイン出力、セッション、ワークスペース全体は証跡に含めない。レポートが生成されなかった場合はその事実を記録し、存在するログだけを保存する。[gitleaks 8.30.1](https://github.com/gitleaks/gitleaks/tree/v8.30.1)

```sh
if [ -f "$APP_WORKSPACE/.deploy/cycle.json" ] && [ ! -L "$APP_WORKSPACE/.deploy/cycle.json" ]; then
  dc exec -T codex-dev jq '{status, sha, summary}' .deploy/cycle.json \
    >"$EVIDENCE/cycle-summary.json"
else
  printf 'Cycle report unavailable\n' >"$EVIDENCE/cycle-summary.txt"
fi
git -C "$APP_WORKSPACE" rev-parse HEAD >"$EVIDENCE/app-head.txt"
git -C "$APP_WORKSPACE" status --porcelain >"$EVIDENCE/app-status.txt"
if [ -f "$APP_WORKSPACE/.deploy/request" ]; then
  cat "$APP_WORKSPACE/.deploy/request" >"$EVIDENCE/request.sha"
fi

scan_rc=0
dc exec -T codex-dev sh -ec '
  scan=$(mktemp -d)
  trap '\''rm -rf -- "$scan"'\'' EXIT
  printf "[extend]\nuseDefault = true\n" >"$scan/config.toml"
  gitleaks git --redact=100 --verbose --no-color --ignore-gitleaks-allow \
    --config "$scan/config.toml" --gitleaks-ignore-path "$scan" .
' >"$EVIDENCE/gitleaks.log" 2>&1 || scan_rc=$?
printf 'gitleaks exit=%s\n' "$scan_rc" | tee -a "$EVIDENCE/gitleaks.log"
```

以下はこのガイドで新規作成した試験環境のパスを前提とする。旧手順で作成済みの場合は、実際のマウントとプロジェクトを確認してから同じ順序で片付ける。

試験ループと試験応答スタブを停止した後、対象コンテナのプロジェクトラベルと認証用マウントを照合する。そのコンテナ内で停止前にログアウトする。ログアウト、認証状態の確認、認証ファイルの不存在確認のいずれかに失敗した場合は、資格情報が未解決であることを記録し、アカウント管理者と失効を確認する。別用途のセッションは失効させない。停止と削除はこの試験プロジェクトに限り、Compose のボリューム・イメージ削除オプションは付けない。[Codex 0.177.4 のログアウト処理](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/cli/src/login.rs#L651-L746)

```sh
cid=$(dc ps -q codex-dev)
test -n "$cid"
test "$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$cid")" = "$PROJECT"
test "$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/home/codex"}}{{.Source}}{{end}}{{end}}' "$cid")" = "$CODEX_STATE"
dc exec -T codex-dev codex logout
login_rc=0
login_status=$(dc exec -T codex-dev codex login status 2>&1) || login_rc=$?
test "$login_rc" -eq 1
printf '%s\n' "$login_status" | grep -qx 'Not logged in'
test ! -e "$CODEX_STATE/.codex/auth.json"
test ! -L "$CODEX_STATE/.codex/auth.json"
printf 'Trial logout verified\n' >"$EVIDENCE/logout.txt"
dc stop codex-dev
dc down
test -z "$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT")"
```

証跡を確認し、試験コンテナが消えたことを確認してから、使い捨ての試験用ディレクトリの削除を明示的に承認する。別ディレクトリの証跡は残す。通常のファイル削除ではスナップショットやバックアップは消えない。試験認証の保存先はバックアップ対象に含めず、コピーが存在する場合はストレージ管理者の保管・消去手順に従う。

```sh
(
  set -eu
  home_dir=$(realpath -e -- "$HOME")
  target=$(realpath -e -- "$TRIAL_DIR")
  test "$target" = "$TRIAL_DIR"
  test "$(dirname "$target")" = "$home_dir"
  case "$(basename "$target")" in codex-arm64-trial.*) ;; *) exit 1 ;; esac
  test "$APP_WORKSPACE" = "$target/app"
  test "$CODEX_STATE" = "$target/state"
  test "$(dirname "$(realpath -e -- "$EVIDENCE")")" = "$home_dir"
  case "$(basename "$EVIDENCE")" in codex-arm64-evidence.*) ;; *) exit 1 ;; esac
  printf '%s\n%s\n' "$PROJECT" "$REV" | cmp -s - "$target/.trial-owner"
  test -f "$EVIDENCE/logout.txt"
  remaining=$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT")
  test -z "$remaining"
  cd "$home_dir"
  printf 'Remove this trial only? %s [type yes] ' "$target"
  IFS= read -r answer
  test "$answer" = yes
  rm -rf --one-file-system -- "$target"
  test ! -e "$target"
)
```

## 設定、保護機構、停止手順

- `AUTOLOOP_CODEX_TIMEOUT` は正の整数秒で、既定は900秒。GNU `timeout` が TERM を送り、5秒経っても終了しない場合は KILL を送る。Linux の子プロセス回収機構が、別のプロセスグループやセッションに移った子孫も制御シェルの続行前に回収する。Python 3、GNU `timeout`、読み取り可能な Linux procfs が必要。`flock` は検証、Codex 実行、Git 更新、デプロイ結果待ちの全体で `.deploy/.codex-loop.lock` を保持する。ロックファイルの inode は維持する。`MAX_CYCLES`、`RESULT_TIMEOUT`、`POLL` でループを制御する。自動リトライや API キーへの切り替えは行わない。障害時は結果、認証状況、利用枠を確認する。[Linux の子プロセス回収機構](https://man7.org/linux/man-pages/man2/PR_SET_CHILD_SUBREAPER.2const.html)
- **利用枠**：各サイクルで最初の依頼を送る前と、Codex が異常終了したときに、`codex app-server` の `account/rateLimits/read` で残量の状態を読む（`codex-usage.py`。依頼は送らず、30秒で打ち切る）。`ordinaryUsageAllowed` が false なら `usage-limited` として終了コード **75** で止まり、分かる場合はリセット時刻を表示する。開始前ならブランチも作らない。途中で切れた場合、変更は `wip` コミットとして `feat/autocycle-…` に残り、項目は未完了のまま対象ブランチへ戻る。保存や復帰ができないときは現状を残し、75 ではなく `needs-human`（終了コード1）で止まる。リセット後に同じコマンドで起動すれば、最初からやり直す。状態を読めないときは枠切れとみなさず、非公開ログに記録して続ける。使用率から残量の有無を推測しない。`run.sh --max-usage <%>`（自動起動が使う）を付けると、使用率がその値に達しているか状態を読めないときも、開始せずに 75 で止まる。購入済みクレジットの扱いは[料金の公式説明](https://learn.chatgpt.com/docs/pricing.md)を参照。Claude Code は対象外。[App Server の公式説明](https://learn.chatgpt.com/docs/app-server.md)
- ガード有効時は起動時のロック取得直後に一度だけ、既存の要求（リンクを含む）を結果や内容を読まずに `.deploy/request-stale-<UTC日時>-<PID>` へ移し、退避先をログに残して続行する。退避先の衝突や移動失敗、リンクの `.deploy`、起動後の予期しない要求では停止する。実行中は自身の要求より新しく、SHA が一致する結果だけを採用する。同じループが次のサイクルに進む際に成功を確認済みの要求を退避し、上限で停止した場合は最後の要求を残す。エージェント・認証・検証の生出力はループログへ流さない。理由は非公開の端末で `jq -r '.summary' .deploy/cycle.json` で確認し、デプロイの詳細はホストの journal を確認する。運用ログはローテーションする。
- `.autoloop/verify.sh` でビルド・テストと履歴の秘密検査を実施する。監視パスには検証に使う補助スクリプトも含める。既存のサンドボックス版から移行する場合は、V1 の `.autoloop/config` と `CODEX_HOME/config.toml` に更新し、内部権限プロファイルや `AUTOLOOP_CODEX_ACCEPTANCE*` の設定を取り除く。設定の更新時は同じ試験用状態ディレクトリにある既存の認証キャッシュを保持できる。
- 無人運転では tmux 内で起動し、非公開ログに追記する。`Ctrl-b d` で離脱できる。`dc stop codex-dev` は隔離した試験サービスを停止する。運用環境で未処理のデプロイ要求を扱うときは、先にホスト監視とタイマーを停止し、起動済みのデプロイを確認する。即時復旧はアプリの既知の正常イメージを使い、恒久対応はレビュー済みの revert を使う。デプロイ例は旧イメージへの復旧を試みるため、復旧失敗は別途調査する。
- Claude Code に切り替える場合はループを停止し、要求を確認して、Claude 用イメージと別の状態ディレクトリを用意し、[同じラッパーで動かす設定](../container/config.claude.example)（[手順](claude.ja.md)）を使う。従来の[Claude のスキル](../examples/claude-code/autocycle.md)と[設定](../container/config.example)も使える。どちらも `AUTOLOOP_CYCLE_CMD` で切り替える。Codex に戻す場合は現行のスクリプト・設定をまとめて入れ替え、事前検査と標準スキルの初期化を済ませてから単一サイクルを行う。
- 複数のプロジェクトがあるホストでは、この作業領域、状態ディレクトリ、イメージ ID を `~/.config/autoloop/projects/<名前>.json` の `codex` に登録し、`./run.sh --project <名前> --agent codex` で起動する。先に `--check` で確認する。両方のエージェントで作業領域を共有する場合、切り替えると `.autoloop/config` が変わるので、次のサイクルの前に確認済みの配布（`--reviewed`）が必要。[README の説明](../README.ja.md#複数のプロジェクトを使い分ける---project)を参照。

`make test` はスタブとローカル Git フィクスチャを使用する。`make lint` は ShellCheck を実行する。`sh tests/test-codex-offline.sh` はインストール済みの Codex CLI と gitleaks を使い、合成の認証情報でモデルを呼び出さずに検証する。他のホスト環境と長時間運転は未検証です。
