"""启动文字 bot：python main.py [配置名]（或用环境变量 BOT_PROFILE 指定）。"""
import asyncio
import os
import sys

if len(sys.argv) > 1:
    os.environ["BOT_PROFILE"] = sys.argv[1]

from core.bot import main  # noqa: E402  先确定配置名

asyncio.run(main())
