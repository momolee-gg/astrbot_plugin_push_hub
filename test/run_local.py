"""本地测试启动器（无 AstrBot 环境 / 无 pytest 时使用）。

把 test/_local 放到 sys.path 最前作为 astrbot 桩，再加载 test/ 下全部
test_*.py 用例运行。

用法：python test/run_local.py
"""

import importlib.util
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_ROOT = os.path.dirname(HERE)
PLUGIN_PARENT = os.path.dirname(PLUGIN_ROOT)
LOCAL_STUBS = os.path.join(HERE, "_local")

for entry in (PLUGIN_PARENT, LOCAL_STUBS):
    if entry in sys.path:
        sys.path.remove(entry)
sys.path.insert(0, PLUGIN_PARENT)
sys.path.insert(0, LOCAL_STUBS)


SKIP_DIRS = {"__pycache__", "fixtures", "_local"}


def iter_test_files(root):
    """递归收集 root 下的 test_*.py（跳过桩目录 / 私有目录 / 缓存目录）。"""
    files = []
    for base, dirs, names in os.walk(root):
        dirs[:] = sorted(
            name
            for name in dirs
            if name not in SKIP_DIRS
            and not name.startswith(".")
            and not name.startswith("_")
        )
        for name in sorted(names):
            if name.startswith("test_") and name.endswith(".py"):
                files.append(os.path.join(base, name))
    return files


def load_suite():
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for path in iter_test_files(HERE):
        rel = os.path.relpath(path, HERE)[:-3]
        mod_name = "push_hub_tests_" + rel.replace(os.sep, "_").replace("/", "_")
        spec = importlib.util.spec_from_file_location(mod_name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = module
        spec.loader.exec_module(module)
        suite.addTests(loader.loadTestsFromModule(module))
    return suite


if __name__ == "__main__":
    result = unittest.TextTestRunner(verbosity=2).run(load_suite())
    print(
        f"\nran={result.testsRun} failures={len(result.failures)} "
        f"errors={len(result.errors)}"
    )
    if result.testsRun == 0:
        print("ERROR: 未发现任何测试用例（test/test_*.py）")
        sys.exit(2)
    sys.exit(0 if result.wasSuccessful() else 1)
