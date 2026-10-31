English: [README.md](README.md)

# baton

AIの開発支援エージェントの間で、話の流れを切らさずに作業を渡します。

- **会話が続く：** 名前を付けた会話（タグ）の中で、渡した相手はそれぞれ自分の会話を保持します。次に送ると続きから進みます。
- **記録がファイルに残る：** タグのやり取りはすべて通常のファイルに残ります。読むことも検索することも、別のエージェントへ渡すこともできます。

Claude Code、Codex、OpenCode、DeepSeek Harness、OpenAI互換APIに対応しています。複数の相手へ同時に送信でき、必要ならClaudeとCodexのデスクトップアプリ経由でも送れます。
Python 3.9以上が必要です。CLIで動く参加者を使うには、対応するCLIを`PATH`に置いてください。
Pythonの追加パッケージは不要です。
macOSとLinuxで動作します。

## 導入

```sh
./install.sh
# Ensure ~/.local/bin is on PATH.
./install.sh --uninstall
```

導入用のスクリプトは、実行ファイルへのシンボリックリンクを`${BATON_BIN_DIR:-$HOME/.local/bin}`に作ります。
また、既存の`~/.claude`、`~/.codex`、`${XDG_CONFIG_HOME:-$HOME/.config}/opencode`の各ディレクトリに、
スキルを配置します（`skills/baton`内）。
ClaudeとCodexの配置先の親ディレクトリは、`BATON_CLAUDE_DIR`と`BATON_CODEX_DIR`で変更できます。
OpenCodeの配置先は`XDG_CONFIG_HOME`に従います。
対応するディレクトリがない場合や、配置先に既存のファイルなどがある場合は処理を飛ばします。
ただし、この作業用コピー内を指すシンボリックリンクは更新します。それ以外の既存の配置先には`skipped (exists)`と表示します。
削除時は、この作業用コピー内を指すリンクだけを削除します。導入後も作業用コピーを残してください。

## 設定

設定ファイルは、`$BATON_CONFIG`、`$XDG_CONFIG_HOME/baton/config.json`、
`~/.config/baton/config.json`の順に探します。ファイルがなければ、組み込みの参加者`claude`と
`codex`を使います。モデルと推論にかける労力は、各CLIの標準設定に従います。
参加者の設定は、項目ごとに組み込みの設定を上書きします。[DESIGN.md](DESIGN.md)の設定例です。

```json
{
  "seats": {
    "claude":   {"adapter": "claude", "model": "opus"},
    "codex":    {"adapter": "codex", "effort": "high"},
    "deepseek": {"adapter": "opencode", "model": "opencode-go/deepseek-v4.1-flash"},
    "ds_api":   {"adapter": "openai", "base_url": "https://api.deepseek.com/v1",
                 "model": "deepseek-v4.1-flash", "key_env": "DEEPSEEK_API_KEY"},
    "dsh":      {"adapter": "dsh", "patches": ["~/dsh/go.patch.yml"]}
  },
  "timeout_sec": 1800
}
```

参加者には、`extra_args`（CLIの引数に追加する文字列）、`env`（子プロセスの環境変数の上書き）、
Codexの`service_tier`も設定できます。
`--model`と`--effort`は、その送信に限り参加者の設定を上書きします。
設定ファイルに秘密情報を書かないでください。API接続用の`key_env`には環境変数の名前を指定します。
その値が、保存する設定に展開されることはありません。
参加者名にはASCIIの英字、数字、アンダースコアを使えます（`[A-Za-z0-9_]+`）。
`baton seats`は環境変数の名前だけを表示し、値は表示しません。

## CodexとClaudeのアプリ

コマンド経由で作った会話を、対応するアプリで開けます。

```sh
baton open review
baton open review codex
baton open review claude
```

参加者を省略すると、そのタグに会話IDを保存しているCodexまたはClaudeの参加者を、設定順で最初に選びます。
ロックは取らず、読み取り位置も変えません。Codexでは`codex://threads/…`のリンクを、
macOSでは`open`、Linuxでは`xdg-open`で開きます。
Claudeではタグの作業ディレクトリで`claude --desktop --resume SID`を実行します。
擬似端末を使い、30秒でタイムアウトします。会話IDや起動コマンドが見つからない場合や、
アプリに対応していない接続方法を指定した場合はエラーになります。
Claudeの新しい会話には、プロンプトの先頭行を`--name`で渡して名前を付けます。再開時には名前を変えません。

Codexの参加者は、標準で`codex app-server`を使います。スレッドを開くと、アプリのサイドバーに表示されます。
アプリがスレッドへの書き込みを保持している場合、batonはタグの記録全体を渡して新しいスレッドで会話を続け、
応答に成功してから参加者名を添えて通知します。
アプリから送ったやり取りはbatonの記録には残りません。そのやり取りの権限は、アプリ自身の設定に従います。

従来の`codex exec`を使うには、参加者に`"transport": "exec"`を設定してください。
この形式のスレッドはアプリに表示されません。標準値は`"app-server"`で、それ以外の値はエラーになります。
どちらも`--write`を指定しなければ読み取り専用で、`model`、`effort`、`service_tier`に対応します。
標準の接続方法では、`extra_args`を`app-server`の後に追加します。

## デスクトップ経由の送信

ヘッドレスのCLIではなく実際のアプリの画面から送ります。会話が、人が入力する場所に表示されます。
macOS専用です。

```json
{
  "seats": {
    "claude": {"adapter": "claude", "transport": "desktop"},
    "codex":  {"adapter": "codex", "transport": "desktop"}
  }
}
```

その参加者への最初の送信は従来どおりヘッドレスで実行され、会話と会話IDが作られます。
2回目以降はその会話を開き、メッセージ欄にフォーカスし、プロンプトを貼り付けてReturnを押します。
参加者の`app`（標準は`Codex`または`Claude`）は起動するアプリ、`process`（標準は`app`と同じ）は
System Eventsでのプロセス名、`desktop_focus_sec`（標準は15）はメッセージ欄を待つ上限、
`desktop_settle_sec`（標準は2）はアプリが会話を切り替える待ち時間、
`desktop_delivery_sec`（標準は20）はプロンプトが会話の記録に現れるまでの上限です。
Claudeの標準の接続方法はCLIで、`"transport": "cli"`と明示できます。Codexの標準は`app-server`です。

アクセシビリティとオートメーションは、送信先のアプリではなくbatonを実行するアプリ（ターミナルなど）に許可します。
システム設定 > プライバシーとセキュリティ > アクセシビリティとオートメーション。
この許可があれば、`baton serve`を通してスマートフォンからデスクトップアプリを操作できます。

制限: アプリが前面に出るため画面を占有します。Macのロック解除とログインが必要です。
権限はアプリ自身の設定に従うため、`--write`と読み取り専用は強制できません。
`model`、`effort`、`extra_args`は無視され、その旨が表示されます。
メッセージ欄に下書きがある場合は、下書きを変えずに失敗します。
クリップボードはプレーンテキストだけを保存・復元し、リッチな内容は保持しません。
アプリは表示中の会話を教えてくれないため、配送は後から確認します。
`desktop_delivery_sec`以内にbatonのメッセージが保存済みの会話の記録に現れなければ失敗し、
アプリを確認するよう表示します。これは防止ではなく検出であり、
別に開いている会話へメッセージが入る可能性は残ります。
ヘッドレスへのフォールバックはないため、別の会話から応答を取ることはありません。

## DeepSeek Harness（dsh）

```sh
npm i -g @deepseek-ai/dsh
```

使うdshパッチファイルを参加者の設定に指定します。

```json
"dsh": {"adapter": "dsh", "patches": ["~/dsh/provider.patch.yml", "~/dsh/model.patch.yml"]}
```

パッチは指定した順に読み込み、パスの`~`を展開します。`command`には実行ファイルの文字列か
引数のリストを指定できます（標準値は`"dsh"`）。`profile`の標準値は`"headless"`です。
`model`、`provider`、`effort`のいずれかを指定する場合、`provider`と`model`が両方必要です。
batonがモデル設定用の一時パッチを最後に追加します。指定がなければ、パッチ側のモデル設定を使います。

読み取り専用では書き込みを拒否します。`--write`では、タグの作業ディレクトリを範囲とする
サンドボックスで動作します。`DSH_PERMISSION_MODE`は、参加者の`env`よりbatonの指定を優先します。
会話はdsh自身のホームディレクトリに保存されます。batonはタグごとに会話IDを保持し、
タグの作業ディレクトリから会話を再開します。

## OpenCode

設定例の参加者`deepseek`はOpenCodeを使います。

```json
"deepseek": {"adapter": "opencode", "model": "opencode-go/deepseek-v4.1-flash"}
```

指示文は標準入力から渡します。各タグは`--session`を使い、OpenCodeの会話を再開します。
最後のメッセージに含まれる本文だけを返答として使います。それ以前のツール操作の説明は省きます。
`model`は`-m`に対応します。`effort`は`model#effort`の形で動作の種類を追加します。モデルの指定が必要です。
参加者の設定`agent_read` / `agent_write`で、標準の`plan` / `build`エージェントを変更できます。

読み取り専用の送信には`--agent plan`を使います。`--write`では`--agent build --auto`を使います。
**OpenCodeの`--write`には、操作を隔離して制限する仕組みがありません。`--auto`は、OpenCodeの設定で
拒否されていない操作をすべて承認します。**

OpenCode用スキルは`--from opencode`で送信します。使うには、
`"opencode": {"adapter": "opencode"}`を`seats`に追加してください。
組み込みの参加者は`claude`と`codex`です。

## OpenAI互換API

HTTP(S)のchat completions接続先には`openai`を使います。手元で動くモデルにも対応しています。

```json
{
  "seats": {
    "ds_api": {"adapter": "openai", "base_url": "https://api.deepseek.com/v1",
               "model": "deepseek-v4.1-flash", "key_env": "DEEPSEEK_API_KEY"},
    "local": {"adapter": "openai", "base_url": "http://localhost:1234/v1",
              "model": "your-local-model", "params": {"temperature": 0.2}}
  }
}
```

`ds_api`を使う前に、環境変数`DEEPSEEK_API_KEY`を設定してください。`key_env`は省略できます。
省略するとAuthorizationヘッダーは送りません。指定した環境変数が未設定か空の場合は、
その変数名を示してエラーにします。キーは保存も表示もしません。
接続先が返答やエラーにキーを含めた場合も同じです。

`base_url`と`model`は必須です。接続先のURLには認証情報、クエリ、フラグメントを含めないでください。
batonが`/chat/completions`を末尾に追加します。送信にはurllibを使い、待ち時間の上限は
`timeout_sec`に従います。`params`でJSON本文の項目を追加できます。
ただし、batonが指定するモデル、単一のユーザーメッセージ、`stream: false`を優先します。
`effort`を指定すると`reasoning_effort`に設定され、同じ項目を上書きします。

APIを使う参加者は、会話の状態を保持しません。送信のたびに、タグの記録全体を新しい会話用の指示文に含めます。
会話IDは保存も一覧表示もしません。モデルは記録をもとに答え、ファイルの読み取りやコマンドの実行はできません。
必要なコードは依頼に含めてください。
`--write`は受け付けません。

```sh
baton send --from codex --to ds_api --tag review --note 'Review the code in this log.'
baton send --from claude --to local --tag local_review --body - < question.txt
```

## 使い方

```sh
baton send --from claude --to codex --tag review --body - <<'BODY'
Please review the locking in this working directory.
BODY
baton send --from claude --tag '#review' --note 'What about interruption?'
baton log review 4
baton list
baton reset review codex
baton seats
baton send --from claude --to codex,deepseek --tag review --note 'Review independently.'
```

`--body -`（標準入力）と`--note TEXT`の少なくとも一方が必要です。補足は`[note] TEXT`の形で追記します。
`--to`を省略すると、そのタグで送信者が最後に使った宛先一覧を使います。初回は宛先を明示してください。
タグにはASCIIの英字、数字、ドット、アンダースコア、ハイフンを1〜64文字使えます。先頭にドットは使えません。
`--cwd DIR`は、最初に成功した送信の作業ディレクトリを指定します。その後もタグはこの場所を使います。
相手にファイルを編集してほしい場合だけ、`--write`を使ってください。

スキルは`/baton #tag [@seat ...] text`を受け付け、batonの出力をそのまま表示します。
`/baton #tag @a @b text`は`--to a,b`に対応し、宛先の順番も保ちます。
リセットすると、会話と、どこまで渡したかを示す位置の情報を削除します。次の呼び出しでは、残っている記録をすべて渡します。

`--to a,b`は、今回の依頼までを含む同じ記録を使い、両方の相手を同時に動かします。
次のやり取りまで、相手同士の返答は見えません。会話を保持するCLIと、保持しないAPIを混ぜて使えます。
宛先の重複や、`--from`で指定した参加者を宛先にすることはできません。
返答は`--to`の順に保存して表示します。その後、失敗した相手の情報と標準エラー出力の末尾を、標準エラー出力に表示します。
一部の相手が失敗しても、成功した返答は残ります。失敗した参加者の会話と、記録を渡した位置は変わりません。
全員が答えた場合だけ、終了状態は0になります。全員が失敗した場合は、依頼を削除します。
相手が動いている間にCtrl-C、SIGTERM、SIGHUPを受けると、すべての子プロセス群を終了します。
すでに受け取った返答も含め、その回のやり取りを破棄します。

## 閲覧

```sh
baton view review --open
baton view review --out review.html
```

閲覧用のHTMLを、単独で開ける1つのファイルに書き出し、絶対パスを表示します。
標準の保存先は`$BATON_HOME/<tag>/view.html`です。書き込みは一度の置き換えで行い、権限は`0600`にします。
既存のファイルを置き換える場合も同じです。`--open`は、macOSでは`open`、Linuxでは`xdg-open`を使います。
開くためのコマンドがない場合や失敗した場合は、警告だけを表示します。

ページには、作業ディレクトリ、記録の件数、参加者と会話ID、生成日時を表示します。
各記録は参加者ごとに色分けした枠に、記録順で表示します。同時送信の返答は、広い画面では横に、携帯電話では縦に並びます。
明るい配色と暗い配色は、システムの設定に従います。
記録の本文はHTMLの特殊文字を変換し、原文のまま表示します。コードブロックは横にスクロールできます。
スクリプトや外部の素材は使いません。
閲覧時はロックを取らず、読み取り位置も変えないため、送信中でも使えます。

## Web画面

`baton serve`を実行し、起動のたびに表示される新しいトークン付きリンクを開きます。
タグを閲覧し、`me`として送信できます。接続を受け付けるのは`127.0.0.1`だけで、標準のポートは8766です。
画面を閉じても、その端末では次の起動まで使えます。サーバーはトークンをメモリ内だけに保持します。リンクは他人に共有しないでください。

トークンとHost/Originの検査は、別の端末やWebページからの不正なアクセスを防ぎますが、同じユーザーとして動くプログラムは防げません。
エージェントへの制限は各エージェントのOSサンドボックスに依存するため、標準は読み取り専用とし、ファイル変更は送信ごとに明示的に許可します。

自分のTailscaleネットワーク内から使う場合は、端末のTailscaleホスト名を指定します。

```sh
baton serve --allow-host NAME.ts.net
tailscale serve --bg 8766
```

batonが表示したトークンを使って、`https://NAME.ts.net/#t=TOKEN`を開きます。
公開トンネルやTailscale Funnelは絶対に使わないでください。

## 保存と安全性

`BATON_HOME`の標準値は`~/.baton`です。各タグには次のファイルを保存します。

```text
<tag>/cwd
<tag>/msgs/0001-claude-codex.md
<tag>/msgs/0003-claude-codex+deepseek.md
<tag>/sessions/<seat>
<tag>/seen/<seat>
<tag>/read/<seat>
<tag>/last_to/<seat>
<tag>/.lock/pid
<tag>/.stderr.<seat>.log
```

メッセージはUTF-8で、そのまま保存します。`seen`はエージェントの会話にどこまで渡したかを、
`read`はその参加者を使う人にどこまで表示したかを記録します。
その位置より後の記録は、すべて返答の前に表示します。人の操作なしで動いたエージェントが、
その人自身の参加者名で返した内容も含みます。今回送信した依頼は除きます。
最初の返答を書き込んだ時点で、その回のやり取りが確定します。
返答が1件も確定していなければ、失敗時には処理中の依頼だけを削除します。
時間切れ、Ctrl-C、SIGTERM、SIGHUPの場合も同じです。
同時送信では、記録を渡した位置を依頼の位置にとどめるため、次のやり取りで他の参加者の返答をすべて渡します。
返答と管理情報は、画面への出力より先に保存を確定します。
出力に失敗すると終了状態は1になりますが、記録と位置の情報は残ります。
初回の送信に失敗した場合、タグの作業ディレクトリは固定しません。
子プロセスの標準エラー出力は記録ファイルに残し、失敗した場合だけ末尾20行を表示します。
ロックには送信元プロセスのpidを保存します。別の送信やリセットが競合した場合は、そのプロセスが動作中か終了済みかを表示します。
処理の完了時や、失敗を処理した後にロックを解除します。
プロセスが強制終了された場合は、停止を確認してからロックを削除してください。

秘密情報の検査は、新しい本文と補足だけを対象に、保存や送信の前に行います。
トークンの接頭辞（`sk-`、GitHub、GitLab、Slack、AWS、Google）、PGPを含む秘密鍵のヘッダー、
長い`Authorization: Bearer`の値、ユーザー名とパスワードを含むURLを調べます。
該当したパターンの名前だけを表示し、値は表示しません。
再送する過去の記録や、`num_tokens = count_tokens(messages)`のような一般的な代入文は検査しません。
`--force`を使うと、このパターンによる検査を意図的に省略できます。
すべての秘密情報を検出できるわけではありません。記録や標準エラー出力は通常のファイルなので、
他の手元のエージェント用データと同じように保護してください。
標準では、CLIの権限と指示を読み取り専用にします。
独自の`extra_args`で権限が変わる場合があるため、内容を確認してください。
子プロセスには中継の繰り返しを防ぐために`BATON_ACTIVE=1`を渡し、環境変数`CLAUDECODE`は取り除きます。

古い`~/.relay`の状態は移行しません。新しく始めてください。
[MIT](LICENSE)の条件で利用できます。

## 開発

```sh
python3 -m unittest discover -s tests -v
python3 -m py_compile baton
bash -n install.sh
```

テストでは、分離した一時ホームディレクトリと模擬CLIを使います。
手元のHTTPサーバーは、別のスレッドで動かします。
外部への通信は行いません。
