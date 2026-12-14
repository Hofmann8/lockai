"""换桶或换文件地址以后，把数据库里存着的旧地址前缀换成新前缀。对象在桶里的路径不变，只换前缀。

    python scripts/rewrite_bucket_urls.py <数据库> <旧前缀> <新前缀> [--clear-sandbox] [--dry-run]

    例（北京公开桶 → 私有桶的固定地址）：
    python scripts/rewrite_bucket_urls.py lockai.db https://lock-ai.oss-cn-beijing.aliyuncs.com https://ai.funk-and.love/api/f

所有表的所有文本列都查一遍（消息正文、工具记录、图片、附件……），不用列举。前缀末尾的 / 可写可不写。
--clear-sandbox：清空会话记着的沙箱 id。给测试用的数据库副本用，免得测试环境连上、关掉线上正在用的沙箱；
正式切换时不要加。
"""

import argparse
import sqlite3
import sys


def _text_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')
            if not r[2] or "TEXT" in r[2].upper() or "CHAR" in r[2].upper() or "JSON" in r[2].upper()]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("db")
    parser.add_argument("old_prefix")
    parser.add_argument("new_prefix")
    parser.add_argument("--clear-sandbox", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    old = args.old_prefix.rstrip("/") + "/"
    new = args.new_prefix.rstrip("/") + "/"
    if old == new or not old.startswith("http") or not new.startswith("http"):
        print("旧前缀和新前缀要不同，且都以 http(s):// 开头")
        return 2

    conn = sqlite3.connect(args.db)
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    total = 0
    for table in tables:
        for column in _text_columns(conn, table):
            n = conn.execute(f'SELECT COUNT(*) FROM "{table}" WHERE "{column}" LIKE ?', (f"%{old}%",)).fetchone()[0]
            if not n:
                continue
            total += n
            print(f"{table}.{column}: {n} 行")
            if not args.dry_run:
                conn.execute(f'UPDATE "{table}" SET "{column}" = REPLACE("{column}", ?, ?) WHERE "{column}" LIKE ?',
                             (old, new, f"%{old}%"))
    if args.clear_sandbox:
        n = conn.execute("SELECT COUNT(*) FROM chat_sessions WHERE sandbox_id IS NOT NULL").fetchone()[0]
        print(f"清空沙箱 id：{n} 个会话")
        if not args.dry_run:
            conn.execute("UPDATE chat_sessions SET sandbox_id = NULL")
    if args.dry_run:
        conn.rollback()
        print(f"共 {total} 行（演练，没有写入）")
    else:
        conn.commit()
        # 旧前缀去掉 https:// 再查一遍，连不带协议、写法不同的残留也算上
        bare = old.split("://", 1)[1].rstrip("/")
        left = sum(
            conn.execute(f'SELECT COUNT(*) FROM "{t}" WHERE "{c}" LIKE ?', (f"%{bare}%",)).fetchone()[0]
            for t in tables for c in _text_columns(conn, t)
        )
        print(f"共替换 {total} 行，剩余旧地址 {left} 处")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
