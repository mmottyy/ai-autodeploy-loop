# ai-autodeploy-loop

[English](README.md)

AI のコーディングエージェントが、バックログから1項目を選んで実装・検証し、`main` に取り込み、
**人を挟まずに本番へデプロイする**ための無人のループ。push・デプロイ・「何を出してよいか」の判断といった危険な部分は、
エージェントの手の届かないホスト側に置く。

POSIX シェルのスクリプト、systemd のユニット、Python の起動コマンド1つ（標準ライブラリだけ）でできている。開発コンテナと本番が同じ小さな VM に同居する実際の環境から切り出したもので、
その環境では、一連の流れが人の操作なしで最後まで通っている。

準備と登録が済めば、ホストのコマンド1つで、隔離した新しいコンテナの中でループを動かせる。

```sh
./run.sh --list-projects                                # 登録済みのプロジェクト
./run.sh --project myapp --agent codex --check          # 確認だけ。コンテナもデプロイもなし
./run.sh --project myapp --agent codex --cycles 1       # バックログの1項目を実装・検証してデプロイする
```

初めて使うときは、まず[危険性](#最初に読むこと-危険性)を読む。次に[ホスト側を入れ](#インストール要約)、
[Codex](docs/codex.ja.md) か [Claude Code](docs/claude.ja.md) の開発コンテナを用意し、
[プロジェクトを登録する](#複数のプロジェクトを使い分ける---project)。

`AUTOLOOP_CYCLE_CMD` で Claude Code と OpenAI Codex CLI を切り替えられる。Codex は ChatGPT アカウントで
認証し、`codex exec` で動かす。[Oracle Linux 8/9・OCI Ampere ARM64 での導入手順](docs/codex.ja.md)（[英語版](docs/codex.md)）。
Claude Code も Codex と同じラッパーで動かせる。Git・`BACKLOG.md`・`cycle.json` はスクリプトが扱い、エージェントはファイルの編集だけを行う。
`AUTOLOOP_AGENT=claude` を設定する（[手順](docs/claude.ja.md)、[English](docs/claude.md)）。

---

## 最初に読むこと: 危険性

- **AI が書いたコミットが、人のレビューなしで本番に出る。** 検査を通ったサイクルは、すべて push されデプロイされる。
  検査が制限するのは「どのファイルを変えてよいか」と、テストが通ることだけ。変更の良し悪しは判断しない。
  デプロイの失敗が許され、すぐに戻せるプロジェクトだけで使うこと。
- **開発コンテナの中では、エージェントは何でもできる。** エージェントの権限設定は便利のためのもので、境界ではない。
  エージェントはファイルを書き換え、スクリプトを実行し、ループを通さずに **`.deploy/request` や `.deploy/result-*` を偽造**することもできる。
  コンテナは敵対的だと考える。
- **守りの本体はホストにある。** `host/bin/autodeploy.sh` が、エージェントの触れない設定ファイルに基づいて、その SHA を出してよいかを決める。
  条件は、変更が許可リストの中だけであること、除外リストに当たらないこと、外部 URL が増えていないこと、秘密情報がないこと（gitleaks）、
  SHA が作業フォルダのブランチの先頭であること。さらに本番のビルドでテストを実行させる。
  そうすれば、ループの検証を飛ばしたコードでも、テストが落ちたままではデプロイされない。
- **分かっている穴。** URL の検査は、そのまま書かれた `http://`・`https://` の文字列しか見ない（`wss://`・`//host`・実行時に組み立てた URL は見ない）。
  これは見張りで、本当の歯止めは DENY に入れた厳しい CSP。gitleaks は、意図して避ければ（たとえば `gitleaks:allow`）すり抜けられる。
  `.deploy/` を確かめてから結果を書くまでの、ごく短い競合も残る（ファイル名と中身は固定なので、影響は小さい）。
  偽造された request でもホストの検査はすべて通る必要があるが、ループの検証は飛ばされる（残るのは本番ビルドのテストだけ）。
  偽造された result で、ループを先に進めることもできる。ループの出力とホストのジャーナルの両方を見ること。

### 止め方

- ループ: 起動したターミナルで `Ctrl+C`。`run.sh` ならホスト側（コンテナも片付ける）、`autoloop.sh` ならコンテナの中。
  失敗・`needs-human`・回数の上限でも自分で止まる。すでに書かれた request は、ホストがそのまま処理する。
- 自動起動（有効にした場合）: `./auto.sh --pause`。[詳しい止め方](#状態の確認と停止)
- ホスト（そのプロジェクトのデプロイをすべて止める。書かれた request も処理しない）:
  ```
  systemctl --user disable --now autodeploy@myapp.path autodeploy@myapp.timer
  ```

### 戻し方

- すぐに戻す: 本番用クローンで、前の SHA のイメージを起動する（`examples/docker/deploy.sh` は、イメージにコミットの SHA のタグを付ける）。
  ```
  cd /srv/myapp && APP_TAG=<前の SHA> docker compose up -d --no-build
  ```
- きちんと戻す: 作業フォルダ（コンテナの中）でそのコミットを `git revert` し、ループにデプロイさせる。
  または差分をレビューしてから、`~/bin/autodeploy.sh myapp --reviewed <SHA>` で手でデプロイする。
- デプロイの失敗は自動で戻る。デプロイコマンドは、前の版に戻してから0以外で終わる決まりになっている。

---

## 何をするものか

ループは必ず開発コンテナの中で動く。ホストの `run.sh` から始めると、コンテナの作成、隔離とログインの確認、終了後の
片付けまで行う。自分で用意したコンテナの中で `autoloop.sh` を直接動かすこともできる。

```
 開発コンテナ(エージェント。docker.sock も git の認証情報もない)    ホスト(systemd --user)
 ------------------------------------------------------------      ---------------------------------------------
 container/autoloop.sh
   1. AUTOLOOP_CYCLE_CMD(例: claude -p /autocycle)
        feat/ で1項目を実装し、main に ff マージして
        .deploy/cycle.json {"status":"ready","sha":...} を書く
   2. cycle.json・ブランチ・未コミットの変更・見張るファイルを確かめる
   3. AUTOLOOP_VERIFY_CMD をもう一度実行する(エージェントの申告を信じない)
   4. .deploy/request に <SHA> を書く  ------------------------->  autodeploy@myapp.path(または5分ごとの .timer)
                                                                  ~/bin/autodeploy.sh myapp
                                                                    ~/.config/autodeploy/myapp.conf を読む
                                                                    作業フォルダを file:// でホスト専用の bare に fetch
                                                                    SHA が作業フォルダのブランチの先頭か
                                                                    リモートに先を越されていないか、空き容量は足りるか
                                                                    変更が ALLOW の中だけで、DENY に当たらないか
                                                                    外部 URL が増えていないか、gitleaks で検出がないか
                                                                    push(bare から)
                                                                    cd PROD && DEPLOY_CMD <SHA>
   5. .deploy/result-<SHA> を待つ  <------------------------------  .deploy/result-<SHA> を書く
      ok なら次のサイクル。ほかは止まる                                {"status":"ok|fail|needs-human", ...}
```

コンテナとホストのやりとりは、作業フォルダの `.deploy/` だけ。
サイクル（エージェント）は `request` も `result-*` も書かない。結果は `cycle.json` で報告し、
request はループが自分で検証を通してから書く。

## 設計の要点（となぜそうするか）

- **ホストは、作業フォルダで git を実行しない。** そこの `.git/` はエージェントが書き換えられる。
  `.git/hooks` や `core.fsmonitor`・`core.sshCommand` などに仕込まれたコマンドが、`git status` を打った瞬間に、
  ホストの権限（とあなたの鍵）で動いてしまう。ホストは、作業フォルダのブランチを `file://` で**ホスト専用の bare リポジトリ**に fetch し、
  そこから push する。テストは、作業フォルダに hooks や設定を仕込み、どれも動かないことを確かめている。
- **変更されたパスは、除外リストではなく許可リスト（ALLOW）で判定する。** 除外リストだと、新しいファイル
  （新しい CI のワークフロー、新しい compose の上書き、新しいスクリプト）が素通りする。ALLOW の外はすべて `needs-human`。
  守りの要（たとえば Content-Security-Policy を設定するコードと、それを呼び出すコード）は **DENY** に入れ、ALLOW に当たっても人のレビューを必須にする。
  判定するのは最終結果だけでなく、前回デプロイからの**コミットごとの**変更（途中のコミットも push されるため）。
  マージコミット・シンボリックリンク・サブモジュールは必ず人が見る。`.git` が alternates を使う作業フォルダは断る。
- **許可リストは、ホストの設定ファイルにだけ置く。** リポジトリにあると、エージェントが同じコミットで広げられる。
  ホストは、自分が持ち主で、ほかの人が書けない設定ファイルしか読まない。
- **本番のビルドでテストを実行する。** 偽造された request は、ループの検証を飛ばす。`Dockerfile` の中でテストを
  （別の段階で、`RUN --network=none` で）実行すれば、その穴のほとんどがふさがる。`.dockerignore` も許可方式
  （いったん全部除外し、`COPY` に要るものだけ戻す）にし、両者が合っているかをテストで確かめる。`.env` や鍵がビルドに送られない。
- **ループは、エージェント自身の権限ファイルを見張る。** エージェントは、自分の設定・指示・スキル・検証スクリプト・ループ自体を書き換えられる。
  ループは起動時に、見張るファイル（設定ファイル自身とループ自身は必ず含む）のハッシュを取り、変わったら request を書く前に止まる。
- **無人の QA では、決まったコマンドだけを使う。** その場でシェルを組ませる（ヒアドキュメント、curl での待ち、即席のブラウザのスクリプト）と、
  許可の確認で止まるか、広い許可が要る。引数を検査する決まったスクリプトを1つだけ許可し（`examples/qa/qa-screenshot.js`）、それを見張る。
- **小さく、地味な部品で作る。** POSIX `sh`・`git`・`jq`・`flock`・systemd のユーザーユニット。
  ホスト側で完成した結果を `.deploy` 内に新規コピーして SELinux ラベルを引き継ぐ。
  公開前に `.deploy` がシンボリックリンクに差し替えられていないかを確かめ直し、同じディレクトリ内で名前を変更して公開する。
  request はタイムアウト付きで読み（FIFO 対策）、小文字の16進数40桁だけを受け付ける。同じ SHA は `MAX_ATTEMPTS` 回までしか試さない。

## 構成

| パス | 中身 |
|---|---|
| `host/bin/autodeploy.sh` | ホスト側の本体（検査・push・デプロイ・結果）。`~/bin/autodeploy.sh` に置く |
| `host/systemd/autodeploy@.path` `.service` `.timer` | テンプレートのユニット（インスタンス名がプロジェクト名）。timer は、path が拾い損ねたときの見直し |
| `host/config/example.conf` | `~/.config/autodeploy/<名前>.conf` の例。全項目に説明付き |
| `run.sh`、`host/bin/launch.py` | ホスト側の起動コマンド。隔離した新しいコンテナでループを動かす |
| `auto.sh`、`host/bin/auto.py`、`host/systemd/autoloop@.*`、`host/config/auto.example.json` | 任意。10分ごとにタスクを探し、最大1サイクルを始める |
| `host/config/project.example.json` | `run.sh --project` 用の `~/.config/autoloop/projects/<名前>.json` の例 |
| `container/autoloop.sh` | 開発コンテナのループ |
| `container/config.example` `verify.sh.example` | `.autoloop/config` と `.autoloop/verify.sh` の例 |
| `examples/claude-code/autocycle.md` | Claude Code 用の、単体で動く `/autocycle` スキル |
| `container/config.codex.example`、`container/codex-cycle.sh`、`examples/codex/` | Codex 用のループ設定、サイクル実行、指示、CLI 設定と Docker 開発イメージ |
| `container/config.claude.example` | 同じサイクル実行で Claude Code を動かすループ設定（`AUTOLOOP_AGENT=claude`、[docs/claude.ja.md](docs/claude.ja.md)） |
| `examples/qa/qa-screenshot.js` | 無人の QA 用の、決まったスクリーンショットのコマンド |
| `examples/docker/` | テストの段階を持つ `Dockerfile`、許可方式の `.dockerignore`、`test-dockerignore.sh`、`compose.yaml`、`deploy.sh` の例 |
| `tests/`, `scripts/test.sh` | スタブで動くテスト（docker・ネットワーク・本物のエージェントは使わない） |
| `docs/` | [ホストへのインストール](docs/install-host.md)、[ループ](docs/container.md)、[プロジェクトへの入れ方](docs/adopting.md)（英語） |

## 必要なもの

| 部品 | 版 | 理由・注意 |
|---|---|---|
| Linux + systemd | ユーザーインスタンスと `loginctl enable-linger` が使える systemd | テンプレートのユニット（`autodeploy@.path/.service/.timer`）を、ログアウト中も自分のユーザーで動かす |
| git（ホスト） | **2.39 以上** | エージェントの作業フォルダからの `file://` の fetch で、作業フォルダの設定から何も実行されないことを、この版以降で確かめている |
| gitleaks | **v8.30.1**（`GITLEAKS_IMAGE` で固定。このスクリプトで使ってきた版） | ホストが push の前に履歴を調べる。コンテナの検証スクリプトでも `gitleaks git` を実行する |
| Docker | **BuildKit**（23.0 から既定）と **Compose v2**（`docker compose`）が使える Docker Engine | Dockerfile の `RUN --network=none` には BuildKit が要る。例のデプロイは `docker compose` を使う。gitleaks は `docker run` で動かす |
| Podman（Docker の代わり） | 試していない | `GITLEAKS_CMD`（`GITLEAKS_CMD <bare> <SHA>` で呼ばれるラッパー）と `PRUNE_CMD`（例: `podman image prune -f`）を設定し、デプロイコマンドで `podman compose` を使う。使う podman/buildah の版が `RUN --network=none` に従うかを確かめる |
| `run.sh`（使う場合） | ホストに Python **3.9 以上**、`/var/run/docker.sock` で動く Docker Engine **29** | ホストからループを始めるときだけ要る。Python の追加パッケージは要らない |
| ほかのホストのツール | `flock` と、バックログ取り込み時の `setsid --wait`（util-linux）。ホストに `jq` は要らない | |
| 開発コンテナ | エージェントの CLI、git、`jq`、`flock`、gitleaks（同じ版）、QA の例には node 18 以上。`run.sh` と Codex・Claude のラッパーには `python3` | ループとテストは `jq` を使う。テストは git 2.39.5・node 22 で通している |

- 作業フォルダはホストからバインドマウントし、uid をホストのユーザーとそろえる。**docker のソケットと git の認証情報は、コンテナに入れない。**
- リポジトリには、書き込み権限付きの deploy key を1つ（リポジトリごとに別。ホストにだけ置く）。
- プロジェクトには、検証スクリプト、決まりごとに従うデプロイコマンド、テストを実行する本番ビルドが要る。[docs/adopting.md](docs/adopting.md) を参照。

## インストール（要約）

手順の全体は [docs/install-host.md](docs/install-host.md)。要約すると、ホストのユーザー（ここでは `deploy`、プロジェクトは `myapp`）で次を行う。

```
N=myapp
B=$HOME/.local/share/autodeploy/$N.git
# 1. このリポジトリ専用の deploy key と、ホスト専用の bare リポジトリ
ssh-keygen -t ed25519 -N '' -C "autodeploy-$N" -f ~/.ssh/autodeploy_$N
git init --bare "$B"
git --git-dir="$B" remote add origin git@github.com:<owner>/<repo>.git
git --git-dir="$B" config core.sshCommand "ssh -i $HOME/.ssh/autodeploy_$N -o IdentitiesOnly=yes"
# 2. スクリプトとユニットは、レビューしたこのリポジトリのチェックアウトから置く(エージェントの作業フォルダからは置かない)
install -m 755 host/bin/autodeploy.sh ~/bin/autodeploy.sh
install -m 644 host/systemd/autodeploy@.* ~/.config/systemd/user/
install -m 600 host/config/example.conf ~/.config/autodeploy/$N.conf   # そのあと値を直す
# 3. 試す → 1回だけ手でデプロイする → 有効にする
~/bin/autodeploy.sh $N --dry-run
~/bin/autodeploy.sh $N --reviewed <SHA>
systemctl --user daemon-reload
systemctl --user enable --now autodeploy@$N.path autodeploy@$N.timer
```

そのあとプロジェクトに `.autoloop/config` と `.autoloop/verify.sh` を置き、1サイクルから始める。ホストから `run.sh` で
起動するか（次の節）、開発コンテナの tmux の中で `MAX_CYCLES=1 container/autoloop.sh` を実行する
（[docs/container.md](docs/container.md)）。

## ホストから開発ループを起動する

Linux ホストの信頼済みチェックアウトで実行する。開発クローンとは別に置く。
Python 3.9 以上、ローカル Docker Engine 29（`/var/run/docker.sock`）、Docker を使用できる
非 root ユーザーを想定する。既存の配布サービスを先に設定する。通常の起動コマンド自体は
push や配布を行わないが、ループが出す要求によって通常の自動配布が実行される。

[Codex](docs/codex.ja.md) または [Claude Code](docs/claude.ja.md) に従い、確認済みの
ローカルイメージと、リモートも未コミット変更もない独立した開発クローンを用意する。
対応する `container/config.<agent>.example` を `.autoloop/config` として配置し、
ガードを有効にする。選択したエージェントと設定が一致した場合に既存の
`AUTOLOOP_CYCLE_CMD` と検証設定を使う。従来のコンテナ内からの起動も引き続き使える。

```sh
# 確認済みのイメージ名と専用ディレクトリに合わせて設定する
export APP_WORKSPACE="$HOME/myapp-dev"
export AUTOLOOP_CODEX_STATE="$HOME/myapp-codex-home"
export AUTOLOOP_CODEX_IMAGE="$(docker image inspect -f '{{.Id}}' myapp-codex:reviewed)"
./run.sh --agent codex --cycles 1 --timeout 3600

# Claude 用の開発クローンを使う場合
export APP_WORKSPACE="$HOME/myapp-claude-dev"
export AUTOLOOP_CLAUDE_STATE="$HOME/myapp-claude-home"
export AUTOLOOP_CLAUDE_IMAGE="$(docker image inspect -f '{{.Id}}' myapp-claude:reviewed)"
./run.sh --agent claude
```

両ディレクトリは実行者が所有し、グループや他ユーザーの書き込みを禁止する。
リンクを避け、英数字と `/._-` だけを使った絶対パスを指定する。各エージェント専用の
HOME（0700）を分け、隔離した準備用コンテナで同じ HOME を使い、事前に
`codex login`（ChatGPT）または `claude auth login` を済ませる。Codex には
`.codex/config.toml`、Claude には `claude auth status` 対応版が必要。
イメージとマウント元にはホストの鍵、ソケット、無関係なデータを入れない。
親ディレクトリも確認する。

ホストでは保守中の Python 3.9 以上を使う。Claude 専用 HOME の直下に
`<STATE>/.claude/` と `<STATE>/.claude.json` を並べる。
Claude の認証では loggedIn が真で authMethod が claude.ai の場合だけ許可する。

SELinux 環境では Docker の SELinux 連携を有効にする。[準備手順](docs/codex.ja.md)
に従い、初回準備用コンテナに専用の両領域を同時に `:Z` でマウントする。
準備用コンテナを停止し、`ls -Zd "$APP_WORKSPACE" "$AUTOLOOP_CODEX_STATE"`
で確認する。Claude の場合は後者を AUTOLOOP_CLAUDE_STATE に替える。
両方とも container_file_t で同一の専用カテゴリ対（例 `s0:c100,c200`）が必要。
起動時は読み取った値を `--security-opt label=level:s0:c100,c200` の形式で渡す。
ラベルは変更しない。不一致時は停止し、準備時の構成を見直す。

**tmux の中で実行する。** SSH が切れるとループも止まる。`starting <agent>` のあとは、終わるまで画面に何も出ない。
途中経過は、表示された非公開ログのパスを `tail -f` で見る。`--timeout` は全サイクルの合計なので、`--cycles` を増やす
ときは一緒に延ばす。1サイクルで、エージェントに最長900秒、デプロイ結果の待ちに最長1200秒、ほかに検証の時間がかかる。

両領域をロックして専用コンテナで隔離と認証を確認する。既定は1回、後片付けを
除く制限時間は3600秒。終了時に主な停止理由と退避記録を表示する。
表示されたホスト専用ログ（0600）にはループの生出力が入り、秘密情報が含まれ得る。
公開せず定期的に整理する。Ctrl-C（130）、TERM（143）、時間切れ（124）では
ループのプロセスグループに TERM を送り、最長8秒待って今回のコンテナだけを
停止・削除する。通常はループの終了コードを返す。Codex の利用枠が切れたときは 75 で止まり、
分かる場合はリセット時刻を表示する。壊れたわけではないので、リセット後に同じコマンドで再開する。

中断後は `docker ps -a --filter label=autoloop.run` で残存コンテナを確認する。
作成時の時間切れでも、表示された ID を使い `--filter label=autoloop.run=ID` で
対象を絞れる。隔離した開発環境でブランチ、未コミット変更、配布要求を確認する。
作業内容を保全し、両領域の監視対象を確認して承認済みのクリーンなブランチに
戻してから再開する。発行済みの配布要求はループ停止後も取り消されない。

### 複数のプロジェクトを使い分ける: `--project`

環境変数を毎回設定する代わりに、プロジェクトをホストに一度だけ登録する。ファイルは JSON
（`~/.config/autoloop/projects/<名前>.json`。例は `host/config/project.example.json`）。

```sh
install -d -m 700 ~/.config/autoloop ~/.config/autoloop/projects
install -m 600 host/config/project.example.json ~/.config/autoloop/projects/myapp.json
# 編集する。パスは絶対パス、image は次のコマンドで出るイメージ ID の全体
#   docker image inspect -f '{{.Id}}' myapp-codex:reviewed
# 使わないエージェントの項目は消す

./run.sh --list-projects
./run.sh --project myapp --agent codex --check
./run.sh --project myapp --agent codex --cycles 3
```

- **優先順位。** `--project` を付けると、workspace・state・image はこのファイルだけから読む。環境変数は無視し、
  不足分の補完にも使わない。付けなければ、これまで通り上の環境変数で動き、プロジェクトのファイルは読まない。
  `--cycles`（1）と `--timeout`（3600）の既定値は変わらない。
- **名前**は配布サービスと同じ規則。`a-z`・`0-9`・`-` だけで、`-` から始めない。
- **ファイルはただのデータ。** `$HOME`、`~`、`$(...)` は展開しない。未知のキーや重複したキーは拒否するので、
  API キーなどの認証情報を書く場所はない。
- **権限。** `autoloop` と `projects` は 0700、ファイルは 0600。自分が所有し、シンボリックリンクやハードリンクは使わない。
  `XDG_CONFIG_HOME` は使わない。
- **取り違えの防止。** 起動のたびに、登録済みの全プロジェクトを読む。ほかのプロジェクトが使う workspace や state は、
  親子の関係にあるだけでも拒否する。そのため、壊れたファイルが1つあると、直すまで `--project` での起動はすべて止まる。
  どのファイルかは `--list-projects` で分かる。

#### 候補ブランチからタスクを取り込んで終了する

```sh
./run.sh --project myapp --agent codex --import-backlog backlog/next
```

**このコマンドは push と配布を行う。AI のログイン確認や開発ループの起動は行わない。**
エージェント名は作業領域とイメージを選ぶために使う。通常の同期と同じ準備が必要。
`--cycles`、`--check`、`--sync-backlog` は併用できない。対象は既存の同一リモートの
`backlog/` ブランチ1本（英数字と `_./-`）。取得先と push 先は同じ単一 URL とする。
新しいトークンは不要。候補のマージ、削除、PR 操作はしない。

1. ループを止めて実行する。処理中は直接起動もしない。作業領域、プロファイル、配布のロックと、
   前後の同期に共用する隔離コンテナ内のループロックを保持する。起動元の標準入力用パイプが
   閉じるとコンテナは終了する。最初の同期で以前の配布も復旧するため、候補が不適格でも既存の変更は配布され得る。
2. 一意の共通基点と候補先端の差分がルートの通常ファイル `BACKLOG.md` の Next 内への
   `- [ ] 本文` の追加だけであることを確認する。途中の誤字修正や配布対象の取り込みは可能。
   UTF-8、除外前で最大20件、接頭辞込み1行500文字まで。制御文字、方向制御、重複行は不可。
   見出しはループと同じく行頭の `#` 列と空白で判定し、Next は1か所だけとする。
3. 配布対象の全履歴で既出の本文は、完了・削除済みも除外する。再依頼するときは文面を区別する。
   最新の Next の末尾の空行の前に追加する。挿入直前に改行がなければ停止するため、先に改行を整える。
4. 新規分があれば親が1つのコミットをホストで生成し、パス、URL、Gitleaks などを push 前にも検査する。
   件数（候補・除外・新規）と合格した新規行を表示し、確認入力なしで通常 push して再同期する。
   全件既知なら件数だけ表示し、空コミットを作らない。中断・通信断後は同じコマンドを再実行する。
   履歴が分岐した場合は次節に従って確認する。保護ルールは迂回しない。

`backlog/` に書ける人は将来の AI に作業を指示できる。書き込み権限を信頼する人に限定し、
承認が必要な領域は配布設定の `DENY` で保護する。本文の表示先や端末の記録も適切に管理する。

#### マージ済みのバックログを同期して起動する

```sh
./run.sh --project myapp --agent codex --sync-backlog --cycles 3
```

**マージは対象のループを止め、最後の配布が終わってから行う。** 実行中にリモートが進むと、
未配布のコミットが残り、配布が `needs-human` で止まることがある。同期は両方の履歴を保持して停止する。
起動を繰り返さず、隔離した開発環境で未配布の先端を別ブランチに保存する。
信頼済みの別クローンでリモートの最新履歴に未配布の変更を取り込み、競合とタスクの完了状態を
確認してテストする。通常の手動レビューと配布を経て、リモートと配布先の SHA をそろえ、
その SHA からリモートなしの開発クローンを再作成する。設定と `--check` を確認してから再開する。
ホストで開発クローンの Git を直接実行しない。

中断時は復旧を最長5分待つ。配布中の記録は手で消さない。記録の SHA を含む後続の版が配布済みで上流の履歴にもあれば、古い記録を破棄して最新へ同期する。それ以外では次回の同期で配布先の HEAD が
一致しても記録の SHA を再配布するため、配布コマンドは同じ SHA で再実行できるものを使う。
その間にリモートがさらに進んだ場合は復旧後に停止するので、再度同期する。

レビュー済みの `BACKLOG.md` だけを Squash Merge した後に使う。PR 番号や SHA の入力は不要。
**AI の認証確認より先に配布が走る。** 通常起動では同期しない。`--check` とは併用できない。

配布先の照合が必須。信頼済みチェックアウトの配布スクリプトが、該当サービスのホスト設定を
シェルとして読み、配布ロック下で bare のリモートから設定済みブランチを取得する。
配布中の SHA 以降は直線履歴で、変更は全コミットを通じてルートの通常ファイル
`BACKLOG.md` のみ。既存のパス・URL・秘密情報の検査も通す。同期自体は push しない。

開発用イメージには Git と flock、作業領域には既存の `.deploy` が必要。ネットワークと
エージェントの HOME を持たない一時コンテナで Git pack を受け取り、開発側を早送りする。
変更があれば `DEPLOY_CMD` を実行し、配布先の HEAD が取得した SHA と一致してから通常起動する。
両方が最新なら再配布しない。未処理の要求、未コミット変更、履歴の分岐、別ファイルの変更は停止。
配布失敗時は開発側だけ進んでいる場合がある。ログと配布先を確認し、リモートが同じなら
原因を直して同じコマンドで再試行できる。同期と通常起動のログは別々に保存する。

#### 要求はどの配布サービスに届くか

JSON に配布の設定は書かないので、二重に管理するものはない。ループは workspace に要求を書き、その workspace を `REPO` に
持つサービスが配布する。配布先の照合では `~/.config/autodeploy/*.conf` の `REPO` を文字として読み（実行はしない）、
workspace が `<プロジェクト>` か `<プロジェクト>-<エージェント>` 以外のサービスのものだった場合と、複数のサービスのもの
だった場合は止まる。この2つの名前のサービスが別の workspace を使っている場合も、要求に応えるサービスがないので止まる。
読み取れるのは `REPO=/srv/dev/myapp` や `REPO=$HOME/myapp-dev` のような単純な値だけ。この名前のサービスがない場合と、
`REPO` がほかの書き方の場合は `NOT CHECKED` と表示し、起動はできる。systemd のユニットが見張るパスは確認しないので、
`REPO` とそろえておく。

両方のエージェントを使うプロジェクトでは、次のどちらかにする。

- **workspace を1つにして交代で使う（簡単）。** 両方に同じ `workspace` と、別々の `state` を指定する。配布サービスは `myapp` の
  1つで足りる。`.autoloop/config` と違うエージェントでの起動は拒否するので、次の手順で切り替える。
  1. ループを止める。隔離した開発環境で `.autoloop/config` をもう一方のエージェント用に置き換え、その変更だけを
     対象ブランチにコミットする。
  2. `.autoloop/` は通常 `ALLOW` の外か `DENY` の中にあり、配布は前回以降の全コミットを検査する。コミットしただけでは、
     次のサイクルが `needs-human` で止まる。ホストで [needs-human の手順](docs/install-host.md#day-to-day)どおりに差分を
     確認し、`~/bin/autodeploy.sh myapp --reviewed <SHA>` で push と配布を済ませる。これで本番もそのコミットにそろう。
  3. `--check` で確認してから、もう一方のエージェントで起動する。
- **エージェントごとに workspace を分ける。** それぞれに `REPO` と `BARE` を分けた配布サービス（`myapp-codex`、`myapp-claude`）が
  要る。もう一方がリモートのブランチを先に進めていると配布は拒否されるので、使う前にその workspace を最新にする。

#### 起動前の確認と中断後の復旧

```sh
./run.sh --project myapp --agent codex --check
./run.sh --project myapp --agent codex --diagnose
```

- `--check` はコンテナを起動せず、設定、両ディレクトリ、実行中のループ、配布先、Docker、イメージ、SELinux を調べる。
  ブランチと作業ツリー、コンテナ内の隔離、ループ設定、認証は `NOT CHECKED`。終了コードは `READY FOR LAUNCH` が 0、`NOT READY` が 1。
- `--diagnose` はネットワークを切った使い捨てコンテナに作業領域とエージェントの状態を読み取り専用でマウントする。
  通常起動と共通の検査を順に行い、最初に失敗した項目の理由を固定文で表示する。以降は `NOT CHECKED`。
  プロジェクトの設定とラッパーの事前検査を実行するが、書き込みの可否、認証、利用枠は確認しない。
  AIへの依頼、復旧、同期、配布は行わない。全項目が通れば 0、復旧可能なブランチを含む検査不合格は 1。
  `--check`、`--cycles`、`--list-projects`、同期、取り込みとの併用はできない。

通常起動では、前回の中断で残った `feat/autocycle-YYYYMMDD-HHMMSS-PID` 形式のブランチだけを自動復旧の対象にする。
隔離コンテナ内でループロックを保持し、次の条件をすべて確認してから復旧する。

- HEAD と設定された対象ブランチ（既定は `main`）が同じコミットを指す。
- ステージ済み・未ステージ・未追跡の変更がなく、Git のインデックスロックや進行中のマージ、リベース、cherry-pick などがない。

フックを無効にして対象へ切り替え、元のブランチを `git branch -d` で削除する。成功すると1行表示し、そのまま開発と配布に進む。
条件を確認できなければ停止する。切り替え後に削除できなかった場合は両方のブランチが残る。未保存の作業やロックは自動で消さない。
失敗時は `--diagnose` で確認し、残った変更やコミットを保全してから再開する。
`--sync-backlog` の同期は起動前に行われ、`--import-backlog` は起動せずに終了するため、どちらも同期段階でのブランチ不一致は自動復旧しない。

#### 環境変数からの移行

1. 今の値を `myapp.json` に写す。`APP_WORKSPACE` → `workspace`、`AUTOLOOP_<AGENT>_STATE` → `state`、
   `AUTOLOOP_<AGENT>_IMAGE` → `image`。ディレクトリ、ログイン、ラベルはそのままでよい。
2. `--check` で確認し、`--cycles 1` で起動する。
3. 古い `export` の行を消す。`--project` では無視されるが、付けずに起動すると使われる。

プロジェクトを増やすときは、最初と同じように専用の workspace・state・イメージ・配布サービスを用意し、ファイルを1つ足す。
SELinux 環境では、新しい workspace と state を1つの準備用コンテナに同時に `:Z` でマウントする。別のプロジェクトの
ディレクトリを同じコンテナにマウントしない（同じカテゴリが付いてしまう）。イメージを作り直したら `image` も更新する。

### 自動で起動する: `auto.sh`

タスクの追加を検知して、開発ループを自動で起動する。**既定は無効**で、プロジェクトごとの設定ファイルがあるときだけ動く。Codex 専用。

systemd の timer が10分ごとに `./auto.sh NAME` を呼ぶ。1回に行うのは、タスクの取り込みと、最大1件の開発・配布。

1. 設定した `backlog/` ブランチに新しいコミットがあれば、`--import-backlog` と同じ検査をして取り込む。
2. 配布済みの `BACKLOG.md` の `Next` に未完了の項目があれば、1サイクルを始める。なければ終わる。
   **ここまでは Git だけで判断する。仕事がなければ、コンテナも Codex も使わない。**
3. 始める直前に残量を読む。使用率が上限以上か、読めなければ始めない。

| 結果 | 次の動き |
|---|---|
| 成功、仕事なし | 10分後にまた見る |
| 利用枠の不足、残量が不明 | リセット時刻まで Codex を起動しない（不明なら1時間、最長6時間）。その後に読み直す。操作は不要。**待つ間もタスクの取り込みは続ける** |
| 手動のループなどが使用中 | 10分後にまた試す |
| 通常の再起動や `systemctl stop` で、後片付けまで終えて中断した | 次の回は Codex を使わず、残ったブランチの復旧と、作業領域・リモート・本番の一致だけを確かめる。合えば続ける。2回続いたら停止。**中断の前に失敗（検査、取り込みなど）が決まっていれば、失敗を優先して停止。配布が成功する前に中断したときも停止** |
| 強制終了や電源断で、結果が分からない | **停止** |
| それ以外の失敗（検証、配布、要判断、ログイン切れなど） | **停止**。`--resume` するまで何も始めない |

#### 有効にする

**`backlog/` に書ける人は、確認なしで AI に作業を指示でき、その結果が本番に配布される。** 先に、人の承認が要る領域
（資金、認証、発注、CI、配布など）を配布設定の `DENY` に入れる。`DENY` が空なら起動しない。

```sh
# 1. 作業領域の .autoloop/ を新しい版に更新し、--reviewed で配布しておく
# 2. 設定を置く
install -d -m 700 ~/.config/autoloop/auto
install -m 600 host/config/auto.example.json ~/.config/autoloop/auto/myapp.json
# 3. ユニットを置く。チェックアウトが ~/ai-autodeploy-loop でなければ ExecStart を直す
install -m 644 host/systemd/autoloop@.service host/systemd/autoloop@.timer ~/.config/systemd/user/
systemctl --user daemon-reload
# 4. 1回だけ手で動かして確かめてから、有効にする
./auto.sh myapp
systemctl --user enable --now autoloop@myapp.timer
```

| 設定 | 既定 | 意味 |
|---|---|---|
| `branch` | 必須 | 取り込む `backlog/` ブランチ1本 |
| `max_runs` | 9 | 直近5時間に始める件数の上限（1〜100） |
| `max_usage` | 80 | この使用率（%）に達した枠が1つでもあれば始めない（1〜100） |

`max_runs` は、Codex に依頼した回をすべて数える。途中で枠が切れた回も含む。依頼する前に止まった回は数えない。

**枠を待つ間も、本番は変わることがある。** タスクの取り込みには `BACKLOG.md` の push と配布が含まれ、サイトのビルドや再起動も行われる。
前に main へ入れた未配布の `BACKLOG.md` の変更も、このとき配布される。ほかのファイルの未配布の変更があれば、配布せずに停止する。
配布も止めたいときは `--pause` を使う。

途中で使用率が上限を超えることはあり、購入済みのクレジットが使われる可能性も残る。使いたくなければ残高を持たない。

#### 状態の確認と停止

```sh
./auto.sh myapp --status    # 状態、停止理由、次の時刻、件数、最後に読んだ使用率
./auto.sh myapp --resume    # 停止の理由を確かめてから解除する。次の回は、先に作業領域を確かめる
./auto.sh --pause           # 全プロジェクトの次の起動を止める（--unpause で戻す）
systemctl --user disable --now autoloop@myapp.timer
journalctl --user-unit 'autoloop@myapp'
```

`--pause` は実行中の1件を止めない。すぐ止めるには `systemctl --user stop autoloop@myapp.service`。後片付けとロールバックを
最長6分待つ。記録は `~/.local/state/autoloop/` にあり、コンテナには渡さない。

## 設定項目

ホスト: `~/.config/autodeploy/<名前>.conf`（シェルとして読み込む。例は `host/config/example.conf`）。

| 名前 | 必須 | 意味 |
|---|---|---|
| `REPO` | ○ | エージェントの作業フォルダ。path ユニットは `~/<名前>/.deploy/request` を見張る（違う場所なら上書きする） |
| `PROD` | ○ | 本番用クローン。ここで `DEPLOY_CMD` を実行する |
| `BARE` | ○ | ホスト専用の bare リポジトリ。push はここから |
| `ALLOW` | ○ | レビューなしで変えてよいパス。`dir/` はその下すべて、`/` を含まないものはルート直下だけ、`/` を含むものはパス全体に当てる |
| `GITLEAKS_IMAGE` | ○ | gitleaks のイメージ（版を固定する） |
| `MIN_FREE_KB` | ○ | ビルド前に必要な空き容量（足りなければ `needs-human`） |
| `DENY` | | ALLOW に当たっても、必ず人が見るパス。`/` を含まないパターンは、どの階層の同じ名前にも当たる |
| `URL_CHECK_PATHS` | | ここに外部 URL が増えたら `needs-human`（git の pathspec。空なら確かめない） |
| `DEPLOY_CMD` | | 既定 `deploy/deploy.sh`。`PROD` の中で `DEPLOY_CMD <SHA>` として実行する（空白で分ける。下を参照） |
| `BRANCH` / `REMOTE` | | 既定 `main` / `origin` |
| `DISK_PATH` | | 空き容量を見る場所（既定 `/`） |
| `MAX_ATTEMPTS` | | 同じ SHA を試す回数（既定2） |
| `MIN_INTERVAL` | | デプロイを試す最小の間隔（秒。既定60。早すぎる request は、timer が拾うまで待つ） |
| `STATE_DIR` | | ロックと一時ファイル（既定 `~/.local/state/autodeploy/<名前>`。`REPO` と別のファイルシステムでも可） |
| `PRUNE_CMD` | | 成功後の掃除（既定 `docker builder prune -f --filter until=72h`。ホスト全体に効く） |
| `GITLEAKS_CMD` | | gitleaks の `docker run` の代わり（テスト用） |

`DEPLOY_CMD`・`PRUNE_CMD`・`GITLEAKS_CMD` は、**クォートせずに**実行する（`exec $DEPLOY_CMD "$SHA"`）。固定の引数付きのコマンドを書けるようにするため。
値は空白で分けるだけで、シェルの構文（`;` `|` `&&` `>` `$(...)`、バッククォート、クォート）は**解釈されず**、そのまま引数になる。空白を含む引数も書けない。
複雑なことはスクリプトにまとめ、そのスクリプトを指定する。クォートしないで済むのは、設定ファイルがホストにあり、あなたしか書けないから。
これらの値を、作業フォルダの中身から作らないこと。

ループ: リポジトリの `.autoloop/config`（または `AUTOLOOP_CONFIG`。例は `container/config.example`）。

| 名前 | 必須 | 意味 |
|---|---|---|
| `AUTOLOOP_CYCLE_CMD` | ○ | 1サイクル。`</dev/null` で実行する。最後に `.deploy/cycle.json` を書くこと |
| `AUTOLOOP_VERIFY_CMD` | ○ | 検証。`</dev/null` で、起動時と各サイクルのあとに実行する |
| `AUTOLOOP_GUARD_FILES` | | 見張るリポジトリ内のパス（既定: Claude Code の設定と指示のファイル、`.autoloop`） |
| `AUTOLOOP_GUARD_HOME_FILES` | | 見張る `$HOME` の下のパス（既定: `~/.claude` の設定・agents・skills・commands・プラグイン） |
| `AUTOLOOP_GUARD_CLAUDE_JSON` | | `~/.claude.json` の権限に関わる項目も比べる（既定 `yes`） |
| `AUTOLOOP_GUARD_CODEX` | | ラッパー方式（`codex-cycle.sh`）を使う。エージェントのポリシーファイルを監視し、ループの診断を固定文言にする（既定 `no`、Codex と Claude のラッパーの例では有効） |
| `AUTOLOOP_AGENT` | | ラッパー方式のエージェント: `codex`（既定）か `claude` |
| `AUTOLOOP_CODEX_ISOLATION` | ラッパー方式 | `docker` を指定する。隔離したコンテナの中だけで動かすことの確認（両エージェント共通） |
| `AUTOLOOP_CODEX_TIMEOUT` | | ラッパー方式で、エージェント1回の実行の上限秒数（両エージェント共通。既定 900） |
| `AUTOLOOP_NAME` / `AUTOLOOP_BRANCH` | | メッセージに出す名前 / ブランチ（既定 `main`） |
| `MAX_CYCLES` `RESULT_TIMEOUT` `POLL` | | 環境変数（または設定の `AUTOLOOP_*`）。既定は 5 サイクル・1200 秒・10 秒。`run.sh` では回数を `--cycles` で指定し、ほかの2つは設定に書く |

設定ファイル自身と `autoloop.sh` 自身は、一覧に関わらず必ず見張る。

## 注意点

- **デプロイスクリプトを変えた直後の1回は、古いスクリプトが動く。** `autodeploy.sh` が実行するのは、いま本番にあるコミットのデプロイスクリプト。
  そのスクリプトが新しいコミットを merge して、自分自身を入れ替える。そのため、変更が効くのは次のデプロイから
  （例のスクリプトが、すべてを `main()` の中で実行しているのも、このため）。
- **`journalctl --user-unit` を使う。** ディストリビューションによっては（たとえば Oracle Linux）、`journalctl --user -u autodeploy@myapp` では何も出ない。
  `journalctl --user-unit 'autodeploy@myapp'` なら読める。
- `fail` と `needs-human` の SHA は処理済みになり、自動では試し直さない。原因を片付けてから `--reviewed` でデプロイするか、
  次のサイクルで新しい SHA を作る。
- 小さなホスト1台では、ループを同時に複数動かさない。ビルドは CPU・メモリ・docker のディスクを共有する。

## 開発

エージェントに開発を任せるときのルールは [AGENTS.md](AGENTS.md)（日本語）。

```
make test     # または ./scripts/test.sh
make lint     # すべての *.sh に shellcheck(CI では push と PR のたびに両方を実行する)
```

## ライセンス

MIT。[LICENSE](LICENSE) を参照。脆弱性の報告は [SECURITY.md](SECURITY.md)。
リポジトリ: <https://github.com/mmottyy/ai-autodeploy-loop>
