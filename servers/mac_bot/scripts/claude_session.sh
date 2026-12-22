#!/usr/bin/env zsh
# 在 tmux 会话里启动 Claude Code，mac_bot 可以转发它的提问 / 确认，并把你的回复送回去。
#   scripts/claude_session.sh <会话名> [目录]     目录默认 ~/claude-work/<会话名>
#   查看：tmux attach -t <会话名>（退出查看但保持运行：Ctrl-b 然后 d）
set -e
name=${1:?用法：claude_session.sh <会话名> [目录]}
dir=${2:-$HOME/claude-work/$name}
mkdir -p "$dir"
tmux has-session -t "=$name" 2>/dev/null && { echo "会话 $name 已存在"; exit 0; }
tmux new-session -d -s "$name" -x 160 -y 45 -c "$dir" "zsh -lic claude"
echo "已启动 claude 会话 $name（目录 $dir）。查看：tmux attach -t $name"
