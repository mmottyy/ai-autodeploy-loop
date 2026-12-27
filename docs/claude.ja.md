# Claude Code を Codex と同じラッパーで動かす

[English](claude.md)

Claude Code は、Codex と同じサイクルのスクリプト（`container/codex-cycle.sh`）で動かせる。`Next` の最初の未完了項目を選ぶこと、`feat/` ブランチを作ること、変更のステージと秘密情報の検査、コミット、`BACKLOG.md` の完了印、対象ブランチへの fast-forward、もう一度の検証、`.deploy/cycle.json` の作成は、エージェントではなくスクリプトが行う。Claude Code は作業ツリーを編集し、`{"status":"ready"}` のような JSON を1つ返すだけ。ループとホストは変わらない。

これは、Claude Code 自身が Git を操作し、`BACKLOG.md` を書き換え、`cycle.json` を書いていた従来のスキル方式（`examples/claude-code/autocycle.md`）の後継。スキル方式も、すでに導入している環境のために残してある。新しく導入するときはラッパー方式を使うこと。

## 導入

1. [docs/codex.ja.md](codex.ja.md) の、強化した Docker 開発コンテナを使う（root 以外の UID、`cap_drop: [ALL]`、`no-new-privileges`、既定の seccomp。docker のソケット、ホストのホーム、Git やクラウドの認証情報は入れない）。イメージには git・jq・python3・util-linux・gitleaks と並べて Claude Code の CLI を入れる（例: `npm install --global @anthropic-ai/claude-code@<固定した版>`）。
2. 専用ディレクトリをコンテナの HOME 全体にマウントする。作業領域外に `<STATE>/.claude/` と `<STATE>/.claude.json` を並べ、隔離したコンテナ内で Claude のサブスクリプションにログインする。ループは `ANTHROPIC_API_KEY` と `ANTHROPIC_AUTH_TOKEN` を消す。
3. プロジェクトに次をコピーする。
   - `container/config.claude.example` → `.autoloop/config`
   - `container/codex-cycle.sh`、`container/codex-supervise.py` → `.autoloop/`
   - `examples/codex/autocycle.md` → `.autoloop/autocycle.md`（指示はエージェントに依存しない）
   - `examples/codex/AGENTS.md` → `AGENTS.md`（ホストの ALLOW/DENY/URL_CHECK_PATHS を確認して写す）
4. いつも通りループを起動する: `sh .autoloop/autoloop.sh`（`container/autoloop.sh` のコピー）。
5. ホストから起動するときは、作業領域、状態ディレクトリ、イメージ ID を `~/.config/autoloop/projects/<名前>.json` の `claude` に登録し、`./run.sh --project <名前> --agent claude --check` で確認してから、`--check` を外して実行する。状態ディレクトリは Codex と共有しない。作業領域を共有する場合、切り替え時には `.autoloop/config` の変更を確認済みで配布（`--reviewed`）する。[README の説明](../README.ja.md#複数のプロジェクトを使い分ける---project)を参照。

## Claude Code の起動のしかた

```
claude -p --output-format json --dangerously-skip-permissions --strict-mcp-config \
  --setting-sources user --no-session-persistence
```

- Codex と同じ Docker の隔離チェック（`AUTOLOOP_CODEX_ISOLATION=docker`、コンテナの目印、root 以外、ケーパビリティなし、`no-new-privileges`、seccomp）を通ったときだけ動く。V1 の Codex が内側のサンドボックスを切るのと同じく、Claude Code の許可確認も切る。境界はコンテナ。
- 環境変数は `PATH`・`HOME`・`TMPDIR`・`LANG` と自動メモリの無効化以外を消す（`env -i`）。`codex-supervise.py` のもとで `AUTOLOOP_CODEX_TIMEOUT`（既定 900 秒）で打ち切り、残ったプロセスも片付ける。
- MCP サーバー・プロジェクトとローカルの設定・セッションの保存・自動メモリ（`CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`）は使わない。毎回の事前確認で、ユーザーか管理者の設定に `hooks`、`env` の指定、有効なプラグイン、コマンドを実行する設定（`apiKeyHelper`、`gcpAuthRefresh`、`statusLine` など。[公式の設定一覧](https://code.claude.com/docs/en/settings-reference)を参照）があれば止まる。今後の版で増えそうな、似た名前の設定でも止まる。
- ラッパーは Claude Code の方針ファイルを見張る: `~/.claude/settings*.json`、`~/.claude/CLAUDE.md`、`agents`、`skills`、`commands`、`output-styles`、`rules`、`/etc/claude-code`、作業フォルダ内の `CLAUDE.md`・`CLAUDE.local.md`・`.mcp.json`・`.claude/`。変わればコミットの前にサイクルを止める。
- コミットにはバックログの項目名を付ける（`feat: <項目>`、`docs: mark backlog item complete: <項目>`）。Claude Code が止まった場合や fast-forward 前に検証が失敗した場合、途中の作業は秘密情報の検査のあと feature ブランチに `wip: <状態>: <項目>` としてコミットし、対象ブランチに戻る（スキル方式と同じ）。
- 使うのは最後のメッセージだけ。JSON を囲む Markdown のコードフェンスは取り除く。それ以外の文章が混じれば報告は無効になり、サイクルは止まる。

## 状況

`tests/test-claude.sh` で、CLI のスタブを使って確かめている（ネットワークも本物のモデルも使わない）。試験用コンテナで本物の Claude Code CLI を動かした記録はまだない。本番のループを切り替える前に、使い捨てのクローンで一度試すこと。
