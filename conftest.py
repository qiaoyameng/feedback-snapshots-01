"""仓库根 pytest 引导。

确保无论测试文件放在哪个目录、以何种 import 模式收集，仓库根目录
都在 ``sys.path`` 上，使顶层 ``dailyhandoff`` 别名包与
``huey.contrib.daily_handoff`` 都可被导入。
"""

import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
