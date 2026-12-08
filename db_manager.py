import aiosqlite
import json

DB_NAME = "volz_bot.db"

async def init_db():
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS profiles (
                profile_code TEXT PRIMARY KEY,
                user_id INTEGER,
                payload TEXT,
                airline_filter TEXT
            )
        """)
        await db.commit()

async def save_profile(profile_code, user_id, payload_dict, airline_filter):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "INSERT OR REPLACE INTO profiles (profile_code, user_id, payload, airline_filter) VALUES (?, ?, ?, ?)",
            (profile_code, user_id, json.dumps(payload_dict), airline_filter)
        )
        await db.commit()

async def get_profile(profile_code):
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute("SELECT payload, airline_filter FROM profiles WHERE profile_code = ?", (profile_code,)) as cursor:
            row = await cursor.fetchone()
            if row:
                return json.loads(row[0]), row[1]
            return None, None
        
async def get_user_profiles(user_id):
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute("SELECT profile_code, payload, airline_filter FROM profiles WHERE user_id = ?", (user_id,)) as cursor:
            rows = await cursor.fetchall()
            profiles = []
            for row in rows:
                profiles.append({
                    "code": row[0],
                    "payload": json.loads(row[1]),
                    "airline": row[2]
                })
            return profiles

async def delete_profile(profile_code, user_id):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("DELETE FROM profiles WHERE profile_code = ? AND user_id = ?", (profile_code, user_id))
        await db.commit()