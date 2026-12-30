# 各家 agent 的启动与续接

只在用命令行启动成员（`--via cli`）时需要本文。在 T3 Code 里用 `delegate_task` 即可，不用管这些差异。

命令会随版本变化。报参数错误时先看 `<命令> --help`，以本机输出为准。

## 通用规则

- 启动和续接都是一次性命令，成员做完就退出。放到后台运行，等进程退出后再查看任务板。
- 一律加 `</dev/null`。Codex 等会一直等标准输入，不关掉就卡住。
- 成员要能写 `~/.agent-teams`，它在工作目录之外，所以有沙箱的 agent 要加 `--add-dir`。
- 模型不指定时用各家默认；用户点名了就用用户说的。
- 首轮输出里有会话 id，用 `team.py member <名字> --address <id>` 登记，续接时要用。同一个会话不要同时跑两个续接命令。
- 下表的权限参数是能完成工作的较小范围。不够用时先问用户，不要自行换成跳过全部确认的参数。

记号：`$BRIEF` 是 SKILL.md 里的成员提示词，`$T` 是 `team.py` 的绝对路径，`$SKILL` 是本 skill 的绝对路径，`$WAKE` 例如 `团队 demo：你有新消息或任务，按成员守则继续。`

## 命令

以下六家都实测过启动、完成任务、续接：

- 2026-12-27，Linux：claude 2.1.358、codex 0.180.0、agy 1.6.4、opencode 2.6.7
- 2026-12-29，macOS：kimi 2.11.0、pi 1.12.0

### Claude Code

```bash
claude -p "$BRIEF" --output-format json --permission-mode acceptEdits --allowedTools "Bash(python3 $T:*)" Read </dev/null
claude -p "$WAKE" --resume <session_id> ...同样的参数... </dev/null
```

会话 id：输出 JSON 的 `session_id`。任务要跑测试时，把对应命令也加进 `--allowedTools`，例如 `"Bash(python3 -m unittest:*)"`；没授权的命令会被直接拒绝，记录在 `permission_denials` 里。

### Codex

```bash
codex exec --json -s workspace-write --add-dir ~/.agent-teams "$BRIEF" </dev/null
codex exec -s workspace-write --add-dir ~/.agent-teams resume --json <thread_id> "$WAKE" </dev/null
```

会话 id：首个事件里的 `thread_id`。不在 git 仓库里时加 `--skip-git-repo-check`。

### Antigravity

```bash
agy -p "$BRIEF" --mode auto --output-format json --add-dir ~/.agent-teams --add-dir "$SKILL" </dev/null
agy -p "$WAKE" --conversation <conversation_id> ...同样的参数... </dev/null
```

会话 id：输出 JSON 的 `conversation_id`。

### OpenCode

```bash
opencode run --format json --auto "$BRIEF" </dev/null
opencode run --format json --auto -s <sessionID> "$WAKE" </dev/null
```

会话 id：事件里的 `sessionID`。`--auto` 会批准所有没有明确禁止的操作。

### Kimi Code

```bash
kimi -p "$BRIEF" --output-format stream-json --add-dir ~/.agent-teams </dev/null
kimi -S <session_id> -p "$WAKE" --output-format stream-json --add-dir ~/.agent-teams </dev/null
```

会话 id：最后一行 `session.resume_hint` 的 `session_id`。`-p` 模式会自动批准常规的文件和命令操作，配置里的 `deny` 规则仍然有效。旧版 `kimi-cli` 的参数不同（`-c` 是提示词，不是继续）。文档：https://moonshotai.github.io/kimi-code/en/reference/kimi-command.html

### Pi

```bash
pi -p --mode json "$BRIEF" </dev/null
pi -p --mode json --session <id> "$WAKE" </dev/null
```

会话 id：首行会话头里的 id。Pi 没有内置的权限确认和沙箱，会以当前用户的权限直接执行命令，启动前要让用户知道。文档：https://pi.dev/docs/latest/cli

### 其他 agent

能执行 shell 命令就能加入。没有合适的非交互模式时，请用户在自己的终端里打开它，把成员提示词贴进去，登记为 `poll`。

## skill 安装位置

正本放在 `~/.agents/skills/agent-team`。按各家文档，Codex、Antigravity、OpenCode、Kimi Code、Pi 都会读取 `~/.agents/skills`；Claude Code 需要软链：

```bash
ln -s ../../.agents/skills/agent-team ~/.claude/skills/agent-team
```

成员不需要安装 skill，提示词里已经给了守则和脚本的绝对路径。只有要当 lead 的 agent 才需要。
