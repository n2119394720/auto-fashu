"""
convert_state.py —— 把 Cookie-Editor 导出的原始 cookie JSON 转成 Playwright 可用的 storage_state
====================================================================================
用法:
    py -3 convert_state.py state_a3.json          # 原地转换（原始内容自动备份到 state_a3.json.bak.json）
    py -3 convert_state.py in.json out.json       # 从 in.json 读、写到 out.json（不覆盖源文件）

背景:
    Cookie-Editor 的默认 JSON 导出是"浏览器 cookie 数组"（字段名 expirationDate / sameSite: null /
    含 hostOnly、session、storeId 等），Playwright 的 new_context(storage_state=...) 只认
    {"cookies": [...], "origins": [...]} 且字段名为 expires、sameSite 取值 Lax/Strict/None。
    本脚本做字段映射并删掉 Playwright 不认识的字段；已经是 storage_state 格式的文件也能安全重跑。
    注意：转换不需要装任何依赖，系统自带 Python 就能跑。
"""
import json
import sys


def convert_cookie(c):
    """一条浏览器格式 cookie -> 一条 Playwright 格式 cookie。"""
    cookie = {
        "name": c["name"],
        "value": c.get("value", ""),
        "domain": c.get("domain") or c.get("url", ""),
        "path": c.get("path", "/"),
        "httpOnly": bool(c.get("httpOnly", False)),
        "secure": bool(c.get("secure", False)),
    }
    # 会话 cookie（无过期时间）记 -1
    exp = c.get("expirationDate")
    if exp in (None, 0) or c.get("session"):
        cookie["expires"] = -1
    else:
        cookie["expires"] = exp
    # sameSite: 浏览器导出可能是 null / "NoRestriction" 等，统一成 Playwright 枚举
    ss = c.get("sameSite")
    if ss:
        ss = "None" if str(ss).lower() in ("norestriction", "none") else str(ss).title()
        if ss in ("Lax", "Strict", "None"):
            cookie["sameSite"] = ss
    return cookie


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    src = sys.argv[1]
    dst = sys.argv[2] if len(sys.argv) >= 3 else src

    # utf-8-sig：兼容记事本"UTF-8 带 BOM"保存的文件，无 BOM 时行为与普通 utf-8 一致
    with open(src, "r", encoding="utf-8-sig") as f:
        raw = json.load(f)

    # 已经是 storage_state 格式（带 cookies/origins 外壳）则原样保留
    if isinstance(raw, dict) and "cookies" in raw:
        state = {"cookies": [convert_cookie(c) for c in raw["cookies"]],
                 "origins": raw.get("origins", [])}
    elif isinstance(raw, list):
        state = {"cookies": [convert_cookie(c) for c in raw], "origins": []}
    else:
        print(f"ERROR {src} 内容既不是 cookie 数组也不是 storage_state，无法识别：{type(raw)}")
        sys.exit(1)

    # 原地转换前备份原始文件
    if dst == src and isinstance(raw, list):
        bak = src + ".bak.json"
        with open(bak, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False, indent=4)
        print(f"原始内容已备份 -> {bak}")

    with open(dst, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=4)
    print(f"OK 已转换 {len(state['cookies'])} 条 cookie -> {dst}")


if __name__ == "__main__":
    main()
