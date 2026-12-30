# Mutark

[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](./LICENSE)
[![Stack](https://img.shields.io/badge/stack-Electron%2042%20%2B%20Bun%20%2B%20React%20%2B%20TS-brightgreen)]()
[![Platform](https://img.shields.io/badge/platform-Windows%20x64-0078D6)]()

🌐 [English](./README.md) · [简体中文](./README.zh-CN.md) · **日本語** · [한국어](./README.ko.md)

開発者およびエンジニアリング自動化向けに独自構築されたデスクトップ AI Agent ワークベンチ（**Desktop + CLI + Mobile + IM**）です。**マルチ Agent / Swarm の可視化コラボレーション、モバイルからのリモート監視・承認、フルスタックなローカルツールチェーン**に焦点を当てています。

> ⚠️ **活発に開発中です。** API・データ形式・UI は今後変更される可能性があります。バグ報告やご提案は Issue にて歓迎します。

---

## 主な機能

### 1. 完全自社実装の Agent Runtime
- **重厚なフレームワーク非依存**：Agent Loop 状態遷移マシン、ツールオーケストレーション、ストリーミング出力、コンテキスト長自動検出・圧縮をすべて独自実装。独立した Runtime プロセスとして動作します（開発時は Bun で TypeScript を直接実行、パッケージ版は単体実行ファイル `mutark-runtime.exe` にコンパイル）。
- **バージョン管理された会話と安全なロールバック**：セッション分岐（Fork）、ターンごとの自動ファイルスナップショットとホバーからのワンクリック **ここまで元に戻す（Undo to Here）**、およびチャット / 検索可能なトラジェクトリ（Trajectory）のデュアルビュー切替に対応。
- **ネイティブ Web 検索とプロキシ対応**：各モデルプロバイダーのネイティブ WebSearch / WebFetch を優先利用し、Windows システムプロキシおよびカスタムプロキシに自動対応します。

### 2. Subagents と Swarm ハイブ型マルチエージェント協調
- **Subagents（並列サブエージェント）**：会話ストリーム内へのリアルタイム進捗カード埋め込み、詳細ドロワー、Todo リスト連動に加え、Git `worktree` 分離・共有タスクボード・`TeamPlan` 承認ゲートを備えています。
- **Swarm モード**：`/swarm` で明示的に起動。ドット絵ミツバチの役割モデル（Coordinator / Worker / Verifier / Monitor / Narrator）、`@` メンション対応の共有掲示板、アニメーション付き **Hive / Mentions グラフ**（タイムライン再生・倍速・GIF 書き出し）を搭載。

### 3. マルチモデル即時切替とローカル暗号化保存
- **統一 IR アーキテクチャ**：内部表現として Anthropic Messages を統一採用し、Anthropic ネイティブおよび OpenAI 互換エンドポイントの両方に対応。
- **すぐに使えるプリセット**：**Anthropic Claude、DeepSeek、Zhipu GLM、Kimi (Moonshot)、Meta Muse（1M コンテキスト）、OpenAI 互換エンドポイント、カスタム設定**をカード形式で管理でき、会話中でもモデルと推論強度を中断なくホットスワップできます。  
  <sub>注：各モデル提供元の API Key はご自身でご用意いただく必要があります。Mutark はローカルクライアントおよびランタイムツールであり、ソフトウェア自体は大規模言語モデルサービスを提供しません。</sub>
- **ローカル暗号化永続化**：Electron ホストでは OS レベルの `safeStorage` を利用し、Runtime 側では AES-256-GCM（`~/.mutark/secret.key`、権限 `0600`）で暗号化保存。会話イベントは JSONL + SQLite インデックスで永続化されます。

### 4. MCP・Skills・Plugins とデスクトップ自動化
- **`/` と `@` の明確な分離**：`/` スラッシュコマンドと `@` コンテキスト参照（ワークスペースファイル・スキル・メンバー）を分離。
- **MCP とプラグインエコシステム**：MCP クライアントランタイムおよびチャット内埋め込み **MCP Apps インタラクティブ UI** をフルサポート。プラグインカタログと同梱プラグイン（`cad-zh`、`wps-office`）、Skills / Plugins / `mcp.json` の保存先カスタマイズに対応。
- **拡張機能**：**Computer Use**（安全ゲート付きデスクトップ操作）、**Browser Use**（ブラウザ自動化）、永続 **Memory**、**Scheduled Tasks**（定期タスク）、ローカル **音声入力**、**プロンプト最適化**を内蔵。

### 5. モバイル接続（同一 Wi-Fi + Cloudflare リモートアクセス）
- **デュアルチャネルのリモート運用**：**同一 Wi-Fi LAN 直接接続**と **Cloudflare リモートアクセス**（`cloudflared` 同梱、設定不要の Quick Tunnel と固定ドメイン Named Tunnel に対応）。
- **制御されたペアリングとリアルタイム在席表示**：両チャネル共通で **5 分間有効のワンタイム QR ペアリング＋デスクトップ承認**、デバイス単位の即時失効、接続中デバイス（名称・IP・OS）のリアルタイム表示を提供。**API Key は端末側へ一切送信しません。**
- **モバイル最適化 UI**：
  - スマートフォン向け単一スタック遷移（戻るジェスチャー対応）/ タブレット向け 2 ペイン分割、ライト / ダーク / 端末設定連動テーマ、フローティング「最新へ戻る」ボタン；
  - 切断時の差分再送に対応する再開可能 WebSocket、シークレットモード（iOS Safari プライベートブラウズ等）対応の 30 秒ワンタイム `ws-ticket` 認証、親指操作向け承認 Dock、ワークスペースファイルの読み取り専用プレビュー・ダウンロード。

### 6. IM プラットフォーム連携
- 独立ワーカー監視付きの IM アダプターを内蔵し、**QQ、WeChat、WeCom、DingTalk、Feishu/Lark、Telegram、Slack** および **Meta Muse（Bearer / OAuth 2.1 PKCE 対応 Remote Streamable HTTP MCP）** に対応。
- QR ペアリング / 6 桁ペアリングコード承認、ストリーミング返信、作業ディレクトリ境界内の画像添付、リモートからのツール承認操作に対応します。

### 7. 内蔵 PTY ターミナルと `mutark` / `mtk` CLI
- **内蔵ホストターミナル**：`node-pty` + `xterm.js` ベースで下部 / 右側ドックのワンクリック切替、マルチタブ、PowerShell 7 / Windows PowerShell / CMD / Git Bash 起動設定に対応。
- **CLI（`mutark` / 短縮エイリアス `mtk`）**：プロバイダー・セッション・Skills・Plugins・MCP 設定をデスクトップと共有。対話型 REPL、パイプ対応の `-p` 非対話モード（`text` / `json` / `stream-json`）、`-c` / `-r` セッション再開、設定画面や Windows インストーラーからのワンクリック `PATH` 登録に対応します。

### 8. ローカルセキュリティ・細粒度権限とワンクリック診断
- **細粒度権限ガバナンス**：永続 `allow` / `ask` / `deny` ルールエンジン（`~/.mutark/permission-rules.json`、デスクトップのみ変更可）、副作用のない読み取り専用 Bash コマンドの自動許可、コマンドプレフィックス単位の記憶（例：`Bash(bun test:*)`）、機密パス強制保護（`~/.mutark/secret.key`、`~/.ssh`、`.git/hooks` 等）、PowerShell / Bash 深層リスク解析、子プロセス向け AI/検索 API Key 環境変数除去を実装。
- **診断 & Doctor**：設定画面の診断センターと `mutark doctor` コマンドで、実行環境・Runtime 健全性・モデル疎通・プロキシ・Shell/PATH 検証およびマスク済み診断レポート書き出しに対応。

---

## 技術スタックとアーキテクチャ

**Electron 42 + Bun + React 19 + TypeScript + Zustand + Vite**

- **Electron メインプロセス（`electron/`）**：ウィンドウ/トレイ管理、`safeStorage` 鍵管理、`node-pty` ターミナル、`cloudflared` トンネル状態機械とローカルプロキシブリッジ、CLI `PATH` Shim 管理。
- **独立 Agent Runtime（`src/runtime/`）**：`Bun.serve` によるローカル HTTP/WS ゲートウェイ、制限付き LAN/リモートモバイルゲートウェイ、IM スーパーバイザー、暗号化永続層を提供。
- **React UI（`desktop/src/`）**：単一ビルド成果物で Electron デスクトップ版とモバイル/タブレット H5 版を駆動。

### ディレクトリ構成

各ディレクトリをクリックすると、配下の詳細な構成説明へ移動します：

| ディレクトリ | 説明 |
|---|---|
| [`src/runtime/`](./src/runtime/) | 独立 Agent Runtime（Agent Loop・ツール・権限・MCP・Swarm・IM・ゲートウェイ・永続化） |
| [`src/cli/`](./src/cli/) | Mutark CLI ソース（対話型 REPL・`-p` プリントモード・セッション連携・管理サブコマンド） |
| [`desktop/src/`](./desktop/src/) | React フロントエンド（デスクトップおよびモバイル/タブレット H5 共通ビルド） |
| [`electron/`](./electron/) | Electron メインプロセス＆プリロード（ウィンドウ・鍵管理・PTY・Cloudflare トンネル・CLI Shim） |
| [`builtin-plugins/`](./builtin-plugins/) | 同梱プラグイン（`cad-zh`、`wps-office`） |
| [`bin/`](./bin/) | CLI エントリラッパー（`mutark` / `mtk`） |
| [`tests/`](./tests/) | ユニット＆結合テストスイート（モックモデル使用、API コスト不要） |

---

## インストールと実行

### 動作要件
- **Bun**（Runtime 実行・テスト・ビルドに推奨）
- **Node.js ≥ 20**
- **Windows x64**（現在の主要ターゲットおよびインストーラー構築環境）

### 開発とテスト

```bash
# 1. ルートおよびフロントエンドの依存関係をインストール
bun install
cd desktop && bun install && cd ..

# 2. 型チェック（ルート + フロントエンド）
bun run typecheck

# 3. 全テスト実行
bun test

# 4. ビルドしてデスクトップアプリを起動（開発モード：Runtime は TS を直接実行）
bun run start
```

> フロントエンド変更後は `bun run build:desktop` を実行してアプリを再起動、Electron メインプロセス変更後は `bun run build:electron` を実行してください。

### Windows インストーラーのビルド

```bash
bun run dist:win
```

同梱 `cloudflared` の準備、アイコン生成、Electron/フロントエンドのビルド、単体 `mutark-runtime.exe` のコンパイル、NSIS インストーラー生成を一括実行し、`release/Mutark Setup 0.1.0.exe` に出力します。

---

## CLI クイックスタート

デスクトップの **設定 → ターミナルと CLI** からユーザー `PATH` へ登録（または Windows インストーラーで `PATH` 追加にチェック）すると、任意の端末から `mutark` または短縮エイリアス `mtk` を実行できます：

```bash
# カレントディレクトリで対話セッションを開始（デスクトップと設定・履歴を共有）
mutark
mtk "このリポジトリのモジュール依存関係を分析して"

# 直近セッションの再開 / 履歴から選択して再開
mutark -c
mutark -r

# 非対話ワンショット実行とパイプ経由のコードレビュー
mutark -p "直近の git コミットを要約して"
git diff | mtk -p "この差分をレビューして潜在リスクを挙げて"
mutark -p --output-format json "主要なエントリファイルを一覧表示して"

# 管理サブコマンド
mutark sessions list          # 共有セッション一覧
mutark providers              # 同期済みプロバイダーとモデル一覧
mutark mcp list               # 設定済み MCP サーバー一覧
mutark doctor --probe         # 環境・疎通診断を実行
```

---

## モデルプロバイダー設定

初回起動後、**設定 → モデルとプロバイダー**を開きます：

1. **「＋ モデルを追加」**をクリックし、プリセット（Claude / DeepSeek / Zhipu GLM / Kimi / Meta Muse / OpenAI 互換）を選択するか、独自の Base URL・API Key・モデルを入力します；  
   <sub>注：API Key はご自身でご用意ください。Mutark 自体は LLM サービスを提供しません。</sub>
2. カード上の**「テスト」**で接続を確認し、デフォルトに設定します；
3. コンテキスト長は自動検出およびプリセットフォールバックで管理されます。

> すべての API Key はお使いの端末内に暗号化保存され（Electron `safeStorage` + `~/.mutark/secret.key` AES-256-GCM）、モバイル側・IM 側にはマスク済みプロバイダー情報のみが共有されます。

---

## Runtime の単体起動（デバッグ用）

```bash
MUTARK_PORT=39999 bun run src/runtime/server/index.ts
# GET  /health
# POST /api/sessions   { cwd, provider: { providerId, apiFormat, apiKey, defaultModel } }
# WS   /ws/:sessionId?lastSeq=N
# MUTARK_TOKEN 設定時は /health 以外の全エンドポイントで
# Authorization: Bearer <token>（または mutark_token cookie / ?token=）が必要です
```

---

## 開発状況

- [x] 独自 Agent Runtime、ツールオーケストレーション、権限承認、コンテキスト圧縮、ターン別ファイル復元（Undo to Here）
- [x] マルチモデル即時切替、ネイティブ WebSearch / WebFetch、システムプロキシ、ローカル鍵暗号化
- [x] チャット内 Subagents カード/ドロワー + ドット絵ミツバチ Swarm グラフ（再生・倍速・GIF 書き出し）
- [x] MCP ランタイム、MCP Apps インタラクティブ UI、Skills / Plugins、同梱プラグイン
- [x] モバイル接続（LAN Wi-Fi + Cloudflare リモートアクセス、ペアリング承認、再開可能 WS、プライベートブラウズ `ws-ticket`、ライト/ダーク連動テーマ）
- [x] IM プラットフォーム連携（QQ / WeChat / WeCom / DingTalk / Feishu / Telegram / Slack / Meta Muse）
- [x] 内蔵 PTY ターミナル（下部/右側ドック）と `mutark` / `mtk` CLI
- [x] 細粒度永続権限ルール（`allow` / `ask` / `deny`）、機密パス保護、PowerShell/Bash 深層解析、子プロセス環境変数除去
- [x] 診断センター（Diagnostics & Doctor）、定期タスク、永続メモリ、音声入力、Computer Use & Browser Use
- [ ] **計画中**：トークンコスト統計パネル、macOS / Linux インストーラー

## 既知事項

1. **セキュリティ境界（OS レベルのサンドボックス分離は非実装）**：Mutark は機密パス強制保護（`~/.mutark/secret.key`、`~/.ssh`、`.git/hooks` 等）、PowerShell/Bash 深層リスク解析、子プロセス環境変数除去、細粒度権限ルールによるローカルアプリケーション層防御を提供しており、AppContainer やコンテナなどの OS レベルのサンドボックス分離は**現在も今後も内蔵しません**。信頼できないコードを厳格に隔離実行したい場合は、外部コンテナや仮想マシン上でご利用ください。
2. **TeamPlan 実行**：計画提出 → 人間による承認 → 実行をサポートし、詳細なサブタスク分割・配分は承認済み計画に基づきコーディネーターが自律進行します。

## ライセンス

[MIT](./LICENSE) © 2026 MikhailTail
