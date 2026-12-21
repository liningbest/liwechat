#!/bin/bash
cd "$(dirname "$0")" || exit 1
echo "============================================"
echo "   liwechat — 微信聊天记录与备份管理中心"
echo "============================================"
exec uv run liwechat serve "$@"
