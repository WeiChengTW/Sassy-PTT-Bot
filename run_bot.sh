#!/bin/bash
set -e
cd "$(dirname "$0")"
export LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8 PYTHONUTF8=1
export PYTHONPATH=.
export TRAVEL_STORAGE_ENABLED=true
# 模型已快取在本機；啟動時禁止 Hugging Face 網路探測，避免 429 卡住整個 bot。
export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1
export DB_PATH=data/chat.db
exec ./venv/bin/python line_bot/bot.py