import asyncio
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, ".")
os.environ.setdefault("BOT_TOKEN", "123456789:AAHfakeTokenForTests123456789")
os.environ.setdefault("DATABASE_PATH", "./data/test.db")
os.environ.setdefault("ADMIN_GROUP_ID", "-1001234567890")
os.environ.setdefault("OWNER_IDS", "111")

import database
import repositories as repo


async def main():
    d = tempfile.mkdtemp()
    conn = await database.init_db(Path(d) / "bot.db")
    await database.create_tables(conn)
    await database.seed_default_data(conn)
    a = await repo.create_admin(conn, tg_user_id=7201, display_tag="DashAdmin", role="admin")
    print("created", dict(a))
    print("global is conn", database.get_conn() is conn)
    print("get by tg", await repo.get_admin_by_tg_id(database.get_conn(), 7201))
    async with database.get_conn() as c:
        cur = await c.execute("SELECT id, tg_user_id, role, is_active FROM admins")
        print(await cur.fetchall())
    await database.close_db()


asyncio.run(main())