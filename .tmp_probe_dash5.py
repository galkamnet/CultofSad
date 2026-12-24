import asyncio
import inspect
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
    print(inspect.getsource(dashboard_service.get_dashboard_data))
    d = tempfile.mkdtemp()
    conn = await database.init_db(Path(d) / "bot.db")
    await database.create_tables(conn)
    await database.seed_default_data(conn)
    await repo.create_admin(conn, tg_user_id=7201, display_tag="DashAdmin", role="admin")
    data = await dashboard_service.get_dashboard_data(7201, "group")
    print("data", data)
    await database.close_db()


asyncio.run(main())