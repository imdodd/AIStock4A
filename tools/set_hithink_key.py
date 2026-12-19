"""同花顺 API Key 安全配置工具（本地终端交互，不经过聊天/不进 Git）。

用 getpass 隐藏回显读取 key，写入 backend/data/.secrets/hithink.json。
.gitignore 已覆盖 **/.secrets/，该文件永不进仓库；本脚本也绝不打印 key 本身。

用法：
  python tools/set_hithink_key.py            # 交互输入（隐藏回显）
  python tools/set_hithink_key.py --status   # 只看是否已配置（不显示 key 值）
  python tools/set_hithink_key.py --clear    # 删除本地 key 文件

说明：
  - 优先级：.secrets/hithink.json > 环境变量 HITHINK_FINANCE_API_KEY
  - 配置页 POST /api/config/save 与本工具写入同一文件；保存后即时生效
  - 若同时设了环境变量，文件仍优先生效；报告会标注实际来源
  - key 去 fuyao.aicubes.cn/admin 申请；不要贴到任何聊天、日志或代码里
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

sys.path.insert(0, os.path.join(ROOT, "backend"))
try:
    import env_loader
    env_loader.load_env()
except Exception:                          # 无 env_loader 时退回仅环境变量
    pass


def _data_dir() -> str:
    """与 backend/data_paths.py 同规则：跟随 ASTOCK_DATA_DIR，默认 backend/data。"""
    raw = (os.environ.get("ASTOCK_DATA_DIR") or "").strip()
    base = os.path.join(ROOT, "backend")
    return os.path.abspath(raw if os.path.isabs(raw) else os.path.join(base, raw)) \
        if raw else os.path.join(base, "data")


SECRET_DIR = os.path.join(_data_dir(), ".secrets")
SECRET_FILE = os.path.join(SECRET_DIR, "hithink.json")


def _mask(key: str) -> str:
    """只显示首4末4，中间打码；短 key 全打码。绝不回显完整值。"""
    if len(key) <= 8:
        return "*" * len(key)
    return key[:4] + "*" * (len(key) - 8) + key[-4:]


def _read_file() -> str:
    try:
        with open(SECRET_FILE, encoding="utf-8") as f:
            d = json.load(f) or {}
        return str(d.get("api_key") or "")
    except Exception:
        return ""


def status() -> int:
    env = os.environ.get("HITHINK_FINANCE_API_KEY") or ""
    file_key = _read_file()
    print("=== 同花顺 Key 配置状态（不显示完整值）===")
    print(f"  环境变量 HITHINK_FINANCE_API_KEY : {'已设置 ' + _mask(env) if env else '未设置'}")
    print(f"  配置文件 .secrets/hithink.json   : {'已设置 ' + _mask(file_key) if file_key else '未设置'}")
    print(f"  实际生效                          : {'配置文件（优先）' if file_key else ('环境变量' if env else '无 — 探针会报缺 key')}")
    print(f"  配置路径                          : {SECRET_FILE}")
    return 0


def write_key(key: str) -> int:
    key = (key or "").strip()
    if not key:
        print("key 为空，未写入。", file=sys.stderr)
        return 2
    if len(key) < 16:
        print(f"警告：key 只有 {len(key)} 字符，看起来偏短；如需继续请重新运行确认。", file=sys.stderr)
        confirm = getpass.getpass("确认仍要写入？输入 yes 继续: ")
        if confirm.strip().lower() != "yes":
            print("已取消。")
            return 2
    os.makedirs(SECRET_DIR, exist_ok=True)
    payload = {
        "api_key": key,
        "note": "同花顺金融数据 API Key；本地私密文件，勿提交/勿外传",
    }
    tmp = SECRET_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    os.replace(tmp, SECRET_FILE)
    try:
        os.chmod(SECRET_FILE, 0o600)   # Windows 上尽力而为，NTFS 语义不同
    except Exception:
        pass
    print(f"已写入 {SECRET_FILE}")
    print(f"  key 长度 {len(key)}，掩码 {_mask(key)}")
    print("该文件已被 .gitignore 覆盖（**/.secrets/），不会进 Git。")
    if os.environ.get("HITHINK_FINANCE_API_KEY"):
        print("注意：当前环境变量已设 HITHINK_FINANCE_API_KEY；本文件优先级更高，为实际生效值。")
    return 0


def clear_key() -> int:
    if not os.path.isfile(SECRET_FILE):
        print("本地 key 文件不存在，无需清除。")
        return 0
    os.remove(SECRET_FILE)
    print(f"已删除 {SECRET_FILE}")
    if os.environ.get("HITHINK_FINANCE_API_KEY"):
        print("注意：环境变量 HITHINK_FINANCE_API_KEY 仍在，需自行 unset 才会彻底失效。")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="同花顺 API Key 安全配置（本地输入，不进 Git）")
    ap.add_argument("--status", action="store_true", help="只看配置状态，不显示 key 值")
    ap.add_argument("--clear", action="store_true", help="删除本地 key 文件")
    a = ap.parse_args()
    if a.status:
        return status()
    if a.clear:
        return clear_key()
    print("同花顺 API Key 配置（输入不回显；来源 fuyao.aicubes.cn/admin）")
    key = getpass.getpass("请粘贴 API Key: ")
    return write_key(key)


if __name__ == "__main__":
    raise SystemExit(main())
