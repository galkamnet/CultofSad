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
import dashboard_service


async def main():
    d = tempfile.mkdtemp()
    conn = await database.init_db(Path(d) / "bot.db")
    await database.create_tables(conn)
    await database.seed_default_data(conn)
    await repo.create_admin(conn, tg_user_id=7201, display_tag="DashAdmin", role="admin")
    print("service conn is global", dashboard_service.get_conn() is database.get_conn())
    print("direct on service conn", await repo.get_admin_by_tg_id(dashboard_service.get_conn(), 7201))
    print("direct on global", await repo.get_admin_by_tg_id(database.get_conn(), 7201))
    # copy of the first lines
    c = dashboard_service.get_conn()
    a = await repo.get_admin_by_tg_id(c, 7201)
    print("copy admin", a)
    print("is_admin", dashboard_service._is_admin(a))
    data = await dashboard_service.get_dashboard_data(7201, "group")
    print("data", data)
    await database.close_db()


asyncio.run(main())