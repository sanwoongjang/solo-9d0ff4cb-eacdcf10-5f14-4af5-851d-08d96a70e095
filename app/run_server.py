"""本机隔离环境(-I)启动器:显式加入依赖目录后再起 waitress。

容器内依赖装在标准 site-packages,DEPS 环境变量留空即可。
"""

import os
import sys

# -I 隐含 -P,脚本目录不会自动入 sys.path,显式补上
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

deps = os.environ.get("DEPS")
if deps:
    sys.path.insert(0, deps)

from waitress import serve  # noqa: E402

import app  # noqa: E402

if __name__ == "__main__":
    serve(app.app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
