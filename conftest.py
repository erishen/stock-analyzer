import sys
from pathlib import Path

src_dir = str(Path(__file__).parent / "src")
# 强制置顶: 仓库根目录也在 sys.path 上, 且同样有 notify.py 等同名模块,
# 只"不存在才插入"会让裸导入优先命中仓库根的那份。
if src_dir in sys.path:
    sys.path.remove(src_dir)
sys.path.insert(0, src_dir)
