"""get_astrbot_data_path 桩：返回本地可写数据根目录。"""

import os
import tempfile


def get_astrbot_data_path():
    return os.environ.get("PUSH_HUB_TEST_DATA_ROOT") or os.path.join(
        tempfile.gettempdir(), "astrbot_data"
    )
