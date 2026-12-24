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
    print("get_conn module", dashboard_service.get_conn)
    print("repo module", dashboard_service.repo)
    print("same repo", dashboard_service.repo is repo)
    c = dashboard_service.get_conn()
    print("conn id", id(c), id(database.get_conn()))
    a = await dashboard_service.repo.get_admin_by_tg_id(c, 7201)
    print("a", a)
    print("is None", a is None)
    # call inner logic manually
    print("role field", dashboard_service._field(a, "role") if a else None)
    print("is_admin", dashboard_service._is_admin(a))
    await database.close_db()


asyncio.run(main())