#!/bin/zsh
# 保持一个运行 Claude Code 的 tmux 会话（默认 claude-cli），并开启 Remote Control：
# 可以在手机 Claude App / claude.ai/code 里接着用，bot 也能转发它的提问和确认（见 agents/claude_code.py）。
# 由 launchd 服务 io.synneu.claude-cli 运行（.env 里 CLAUDE_CLI_AUTOSTART=1 时 install.sh 安装）；claude 退出后 30 秒内重开。
# Remote Control 需要用 `claude auth login` 完整登录（setup-token 的长期令牌不行），所以这个会话不用长期令牌；
# 其他会话和 claude -p 仍用 ~/.claude_token（一年有效）。完整登录过期后只有远程接入断开。
# 重新登录：ssh -t macmini ~/.local/bin/tmux attach -t claude-cli，在 claude 里 /login（离开：Ctrl-b 再按 d）。
[[ -f ${0:A:h}/../.env ]] && { set -a; source ${0:A:h}/../.env; set +a; }
NAME=${CLAUDE_CLI_SESSION:-claude-cli}
DIR=${CLAUDE_CLI_DIR:-$HOME/claude-work/$NAME}
RC_NAME=${CLAUDE_CLI_RC_NAME:-Mac mini}
TMUX_BIN=${TMUX_BIN:-$HOME/.local/bin/tmux}
mkdir -p "$DIR"
log() { print -r -- "$(date '+%F %T') $*"; }
CHECK_URL=${CLAUDE_CLI_CHECK_URL:-https://api.anthropic.com}

# 刚开机时网络往往还没就绪，这时启动 claude，Remote Control 会创建失败且不再重试：先等网络（最多 5 分钟）
wait_network() {
  local i
  for i in {1..60}; do
    curl -s -o /dev/null -m 5 "$CHECK_URL" && { (( i > 1 )) && log "network ready"; return 0; }
    (( i == 1 )) && log "waiting for network"
    sleep 5
  done
  log "network still unavailable, starting claude anyway"
}

log "keeper started: session=$NAME dir=$DIR"
retries=0
while true; do
  if ! "$TMUX_BIN" has-session -t "=$NAME" 2>/dev/null; then
    wait_network
    if "$TMUX_BIN" new-session -d -s "$NAME" -x 160 -y 45 -c "$DIR" "zsh -lic 'unset CLAUDE_CODE_OAUTH_TOKEN; exec claude --remote-control ${(q)RC_NAME}'"; then
      log "started claude in tmux session $NAME"
      # 只在刚启动后检查一次；仍失败就重开（最多连续 5 次），不会动已经在使用的会话
      sleep 20
      if "$TMUX_BIN" capture-pane -p -t "=$NAME:" 2>/dev/null | grep -q '/rc failed'; then
        if (( retries < 5 )); then
          (( ++retries ))
          log "remote control failed, restarting claude (retry $retries/5)"
          "$TMUX_BIN" kill-session -t "=$NAME"
        else
          log "remote control still failing, giving up (run /remote-control in the session)"
          retries=0
        fi
      else
        retries=0
      fi
    else
      log "failed to start tmux session $NAME"
    fi
  fi
  sleep 30
done
