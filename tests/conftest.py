"""pytest 全局配置：让测试环境不触发 R0 Key 探测、不启动常驻生命循环。

- R0_KEY_PROBE=false：TestClient 的 lifespan 不做网络连通性探测（测试必须离线）
- LIFE_LOOP_ENABLED=false：lifespan 不挂 60s 后台 tick（测试自建 LifeLoop 手动 run_once）
- 标记 archival：档案新鲜度门禁（改了代码要先重建档案）。默认执行以强制规则；
  迭代中被它挡住时可用 `-m "not archival"` 临时跳过。
"""
import os

os.environ["R0_KEY_PROBE"] = "false"
os.environ["LIFE_LOOP_ENABLED"] = "false"


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "archival: 档案新鲜度门禁（需先运行 scripts/build_archive.py）")
