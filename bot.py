import os
import re
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
DB_PATH = os.getenv("DB_PATH", "dorm_split.db")
TZ = ZoneInfo("Asia/Taipei")
MAX_MEMBERS = 12
CURRENCY = "NT$"


def current_month():
    return datetime.now(TZ).strftime("%Y-%m")


def connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    with connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS members (
            guild_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            display_name TEXT NOT NULL,
            joined_at TEXT NOT NULL,
            PRIMARY KEY (guild_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id TEXT NOT NULL,
            month TEXT NOT NULL,
            payer_id TEXT NOT NULL,
            item TEXT NOT NULL,
            amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS participants (
            expense_id INTEGER NOT NULL REFERENCES expenses(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL,
            PRIMARY KEY (expense_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS expense_shares (
            expense_id INTEGER NOT NULL REFERENCES expenses(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL,
            amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
            PRIMARY KEY (expense_id, user_id)
        );
        CREATE INDEX IF NOT EXISTS idx_expenses_guild_month
            ON expenses(guild_id, month);
        """)
        db.commit()


def money(cents):
    return f"{CURRENCY}{cents / 100:,.2f}"


def get_member(guild_id, user_id):
    with connect() as db:
        return db.execute(
            "SELECT * FROM members WHERE guild_id=? AND user_id=?",
            (str(guild_id), str(user_id))
        ).fetchone()


def get_members(guild_id):
    with connect() as db:
        return db.execute(
            "SELECT * FROM members WHERE guild_id=? ORDER BY joined_at",
            (str(guild_id),)
        ).fetchall()


def get_expenses(guild_id, month):
    with connect() as db:
        rows = db.execute(
            "SELECT * FROM expenses WHERE guild_id=? AND month=? ORDER BY id DESC",
            (str(guild_id), month)
        ).fetchall()
        result = []
        for row in rows:
            p = db.execute(
                "SELECT user_id FROM participants WHERE expense_id=? ORDER BY user_id",
                (row["id"],)
            ).fetchall()
            result.append((row, [x["user_id"] for x in p]))
        return result


def get_expense_shares(expense_id, participant_ids, total_cents):
    """Return exact shares. Old records without saved shares remain equally split."""
    with connect() as db:
        rows = db.execute(
            "SELECT user_id, amount_cents FROM expense_shares WHERE expense_id=?",
            (expense_id,)
        ).fetchall()
    if rows:
        return {row["user_id"]: row["amount_cents"] for row in rows}
    if not participant_ids:
        return {}
    base, remainder = divmod(total_cents, len(participant_ids))
    return {
        uid: base + (1 if index < remainder else 0)
        for index, uid in enumerate(sorted(participant_ids))
    }


def format_share_lines(guild_id, expense_id, participant_ids, total_cents):
    shares = get_expense_shares(expense_id, participant_ids, total_cents)
    return "、".join(
        f"{display_name(guild_id, uid)} {money(shares[uid])}"
        for uid in sorted(shares, key=lambda x: display_name(guild_id, x).casefold())
    )


def display_name(guild_id, user_id):
    member = get_member(guild_id, user_id)
    return member["display_name"] if member else f"已退出成員({user_id[-4:]})"


def parse_amount(value: str):
    try:
        amount = round(float(value) * 100)
        if amount <= 0 or amount > 100_000_000_00:
            return None
        return amount
    except (TypeError, ValueError):
        return None


def calculate(guild_id, month):
    members = get_members(guild_id)
    expenses = get_expenses(guild_id, month)
    paid = {m["user_id"]: 0 for m in members}
    balances = {m["user_id"]: 0 for m in members}
    total = 0

    for expense, participant_ids in expenses:
        amount = expense["amount_cents"]
        total += amount
        payer = expense["payer_id"]
        if payer in paid:
            paid[payer] += amount
        if not participant_ids:
            continue
        shares = get_expense_shares(expense["id"], participant_ids, amount)
        for uid, share in shares.items():
            if uid in balances:
                balances[uid] -= share
        if payer in balances:
            balances[payer] += amount

    debtors = [[uid, -bal] for uid, bal in balances.items() if bal < -1]
    creditors = [[uid, bal] for uid, bal in balances.items() if bal > 1]
    debtors.sort(key=lambda x: x[1], reverse=True)
    creditors.sort(key=lambda x: x[1], reverse=True)

    transfers = []
    i = j = 0
    while i < len(debtors) and j < len(creditors):
        amount = min(debtors[i][1], creditors[j][1])
        transfers.append((debtors[i][0], creditors[j][0], amount))
        debtors[i][1] -= amount
        creditors[j][1] -= amount
        if debtors[i][1] <= 1:
            i += 1
        if creditors[j][1] <= 1:
            j += 1

    ranking = sorted(
        [(uid, amount) for uid, amount in paid.items()],
        key=lambda x: (-x[1], display_name(guild_id, x[0]).casefold())
    )
    return members, expenses, paid, balances, total, transfers, ranking


def make_embed(title, description=None, color=discord.Color.blurple()):
    embed = discord.Embed(title=title, description=description, color=color)
    embed.set_footer(text="宿舍分帳達人 · 金額以新台幣計")
    return embed


TEST_GUILD_ID = 1543619648824672296

class DormSplitBot(commands.Bot):
    async def setup_hook(self):
        init_db()

        guild = discord.Object(id=TEST_GUILD_ID)
        self.tree.copy_global_to(guild=guild)

        synced = await self.tree.sync(guild=guild)
        print(f"已同步 {len(synced)} 個伺服器指令")


intents = discord.Intents.default()
bot = DormSplitBot(command_prefix="!", intents=intents)


@bot.event
async def on_ready():
    print(f"已登入：{bot.user}（ID: {bot.user.id}）")
    print(f"目前月份：{current_month()}")


def guild_only(interaction):
    return interaction.guild is not None


@bot.tree.command(name="join", description="加入本伺服器的宿舍分帳名單")
async def join(interaction: discord.Interaction):
    if not guild_only(interaction):
        return await interaction.response.send_message("請在 Discord 伺服器內使用。", ephemeral=True)
    guild_id = str(interaction.guild_id)
    user_id = str(interaction.user.id)
    with connect() as db:
        exists = db.execute(
            "SELECT 1 FROM members WHERE guild_id=? AND user_id=?",
            (guild_id, user_id)
        ).fetchone()
        count = db.execute(
            "SELECT COUNT(*) AS n FROM members WHERE guild_id=?",
            (guild_id,)
        ).fetchone()["n"]
        if exists:
            return await interaction.response.send_message("你已經在宿舍帳本名單內了。", ephemeral=True)
        if count >= MAX_MEMBERS:
            return await interaction.response.send_message(f"目前最多支援 {MAX_MEMBERS} 位室友。", ephemeral=True)
        name = interaction.user.display_name[:32]
        db.execute(
            "INSERT INTO members VALUES (?, ?, ?, ?)",
            (guild_id, user_id, name, datetime.now(TZ).isoformat())
        )
    await interaction.response.send_message(f"🎉 {interaction.user.mention} 已加入宿舍帳本！顯示名稱：**{discord.utils.escape_markdown(name)}**")


@bot.tree.command(name="rename", description="修改你在宿舍帳本中的顯示名稱")
@app_commands.describe(name="帳本中要顯示的名字（最多 12 字）")
async def rename(interaction: discord.Interaction, name: str):
    if not guild_only(interaction):
        return await interaction.response.send_message("請在伺服器內使用。", ephemeral=True)
    name = name.strip()[:12]
    if not name:
        return await interaction.response.send_message("名稱不能空白。", ephemeral=True)
    if not get_member(interaction.guild_id, interaction.user.id):
        return await interaction.response.send_message("請先使用 `/join` 加入帳本。", ephemeral=True)
    with connect() as db:
        duplicate = db.execute(
            "SELECT 1 FROM members WHERE guild_id=? AND lower(display_name)=lower(?) AND user_id<>?",
            (str(interaction.guild_id), name, str(interaction.user.id))
        ).fetchone()
        if duplicate:
            return await interaction.response.send_message("這個名稱已經有人使用，請換一個。", ephemeral=True)
        db.execute(
            "UPDATE members SET display_name=? WHERE guild_id=? AND user_id=?",
            (name, str(interaction.guild_id), str(interaction.user.id))
        )
    await interaction.response.send_message(f"你的帳本名稱已更新為 **{discord.utils.escape_markdown(name)}**。")


class CustomSplitModal(discord.ui.Modal, title="輸入每位成員的分攤金額"):
    shares_text = discord.ui.TextInput(
        label="每行一位，格式：帳本名稱=金額",
        placeholder="例如：\n小戴=400\n室友A=300\n室友B=300",
        style=discord.TextStyle.paragraph,
        max_length=4000,
        required=True
    )

    def __init__(self, guild_id, payer_id, item, total_cents, participant_ids, month):
        super().__init__()
        self.guild_id = guild_id
        self.payer_id = payer_id
        self.item = item
        self.total_cents = total_cents
        self.participant_ids = participant_ids
        self.month = month

    async def on_submit(self, interaction: discord.Interaction):
        members = get_members(self.guild_id)
        selected = {str(m["user_id"]): m["display_name"] for m in members
                    if str(m["user_id"]) in self.participant_ids}
        name_to_ids = {}
        for uid, name in selected.items():
            name_to_ids.setdefault(name.casefold(), []).append(uid)

        parsed = {}
        errors = []
        for line_no, raw_line in enumerate(str(self.shares_text.value).splitlines(), start=1):
            line = raw_line.strip()
            if not line:
                continue
            if "=" not in line:
                errors.append(f"第 {line_no} 行格式錯誤，請使用 名稱=金額")
                continue
            name, amount_text = [part.strip() for part in line.split("=", 1)]
            matches = name_to_ids.get(name.casefold(), [])
            if len(matches) != 1:
                errors.append(f"找不到唯一的分攤成員：{name}")
                continue
            uid = matches[0]
            if uid in parsed:
                errors.append(f"{name} 重複輸入了")
                continue
            cents = parse_amount(amount_text)
            if cents is None:
                errors.append(f"{name} 的金額無效，請輸入大於 0 的金額")
                continue
            parsed[uid] = cents

        missing = [selected[uid] for uid in self.participant_ids if uid not in parsed and uid in selected]
        extra_total = sum(parsed.values())
        if missing:
            errors.append("尚未輸入：" + "、".join(missing))
        if set(parsed) != set(self.participant_ids):
            if not missing and not errors:
                errors.append("輸入的成員必須與指令中 @提及 的分攤成員完全相同")
        if extra_total != self.total_cents:
            errors.append(f"分攤總額目前為 {money(extra_total)}，必須剛好等於 {money(self.total_cents)}")
        if errors:
            return await interaction.response.send_message("❌ 自訂分攤未成立：\n" + "\n".join(errors), ephemeral=True)

        with connect() as db:
            cur = db.execute(
                "INSERT INTO expenses(guild_id, month, payer_id, item, amount_cents, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (self.guild_id, self.month, self.payer_id, self.item, self.total_cents, datetime.now(TZ).isoformat())
            )
            expense_id = cur.lastrowid
            db.executemany(
                "INSERT INTO participants(expense_id, user_id) VALUES (?, ?)",
                [(expense_id, uid) for uid in self.participant_ids]
            )
            db.executemany(
                "INSERT INTO expense_shares(expense_id, user_id, amount_cents) VALUES (?, ?, ?)",
                [(expense_id, uid, cents) for uid, cents in parsed.items()]
            )

        details = "\n".join(
            f"• {discord.utils.escape_markdown(selected[uid])}：{money(parsed[uid])}"
            for uid in sorted(parsed, key=lambda x: selected[x].casefold())
        )
        await interaction.response.send_message(
            f"🧾 已記入 **{self.month}** 帳本（自訂分攤）！\n"
            f"付款人：<@{self.payer_id}>\n項目：**{discord.utils.escape_markdown(self.item)}**\n"
            f"總金額：**{money(self.total_cents)}**\n{details}\n紀錄編號：`#{expense_id}`"
        )


@bot.tree.command(name="expense", description="新增代墊紀錄，可選平均或自訂分攤")
@app_commands.describe(
    item="消費項目，例如：水電費、冷氣卡",
    amount="總金額（新台幣，可輸入小數）",
    participants="分攤成員，請用 @提及 方式列出一人或多人",
    split_mode="選擇平均分攤或自訂每個人的金額"
)
@app_commands.choices(split_mode=[
    app_commands.Choice(name="平均分攤", value="average"),
    app_commands.Choice(name="自訂分攤", value="custom")
])
async def expense(interaction: discord.Interaction, item: str, amount: str, participants: str, split_mode: str = "average"):
    if not guild_only(interaction):
        return await interaction.response.send_message("請在 Discord 伺服器內使用。", ephemeral=True)
    guild_id, payer_id = str(interaction.guild_id), str(interaction.user.id)
    if not get_member(guild_id, payer_id):
        return await interaction.response.send_message("請先使用 `/join` 加入帳本。", ephemeral=True)
    cents = parse_amount(amount)
    if cents is None:
        return await interaction.response.send_message("金額格式錯誤，請輸入大於 0 的金額，例如 `320` 或 `320.5`。", ephemeral=True)
    item = item.strip()[:80]
    if not item:
        return await interaction.response.send_message("項目名稱不能空白。", ephemeral=True)

    ids = list(dict.fromkeys(re.findall(r"<@!?(\d+)>", participants)))
    if not ids:
        return await interaction.response.send_message("請至少 @提及 一位分攤成員。", ephemeral=True)
    if len(ids) > MAX_MEMBERS:
        return await interaction.response.send_message(f"分攤人數不能超過 {MAX_MEMBERS} 位。", ephemeral=True)
    missing = [uid for uid in ids if not get_member(guild_id, uid)]
    if missing:
        return await interaction.response.send_message("以下成員尚未加入帳本，請先讓他們使用 `/join`： " + ", ".join(f"<@{u}>" for u in missing), ephemeral=True)

    month = current_month()
    if split_mode == "custom":
        return await interaction.response.send_modal(
            CustomSplitModal(guild_id, payer_id, item, cents, ids, month)
        )

    with connect() as db:
        cur = db.execute(
            "INSERT INTO expenses(guild_id, month, payer_id, item, amount_cents, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (guild_id, month, payer_id, item, cents, datetime.now(TZ).isoformat())
        )
        expense_id = cur.lastrowid
        db.executemany(
            "INSERT INTO participants(expense_id, user_id) VALUES (?, ?)",
            [(expense_id, uid) for uid in ids]
        )
    names = "、".join(display_name(guild_id, uid) for uid in ids)
    await interaction.response.send_message(
        f"🧾 已記入 **{month}** 帳本（平均分攤）！\n"
        f"付款人：{interaction.user.mention}\n項目：**{discord.utils.escape_markdown(item)}**\n"
        f"金額：**{money(cents)}**\n分攤成員：{discord.utils.escape_markdown(names)}\n"
        f"每人約：**{money(cents // len(ids))}**（若有零頭會自動分配）\n紀錄編號：`#{expense_id}`"
    )


@bot.tree.command(name="board", description="查看本月代墊排行榜")
async def board(interaction: discord.Interaction):
    if not guild_only(interaction):
        return await interaction.response.send_message("請在伺服器內使用。", ephemeral=True)
    guild_id, month = str(interaction.guild_id), current_month()
    members, expenses, paid, balances, total, transfers, ranking = calculate(guild_id, month)
    if not members:
        return await interaction.response.send_message("目前還沒有人加入帳本，請使用 `/join`。", ephemeral=True)
    lines = []
    for index, (uid, cents) in enumerate(ranking):
        title = ""
        if cents > 0 and index == 0:
            title = " 👑 **賠錢貨**"
        elif cents != ranking[0][1] and index == len(ranking) - 1:
            title = " 🪶 **薄薄家庭**"
        lines.append(f"**{index + 1}. {discord.utils.escape_markdown(display_name(guild_id, uid))}**{title} — {money(cents)}")
    embed = make_embed(f"🏆 {month} 本月課金英雄榜", "\n".join(lines), discord.Color.gold())
    embed.add_field(name="本月總消費", value=money(total), inline=True)
    embed.add_field(name="代墊筆數", value=f"{len(expenses)} 筆", inline=True)
    embed.add_field(name="帳本成員", value=f"{len(members)} 人", inline=True)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="settle", description="計算本月一鍵平帳轉帳指引")
async def settle(interaction: discord.Interaction):
    if not guild_only(interaction):
        return await interaction.response.send_message("請在伺服器內使用。", ephemeral=True)
    guild_id, month = str(interaction.guild_id), current_month()
    members, expenses, paid, balances, total, transfers, ranking = calculate(guild_id, month)
    if not members:
        return await interaction.response.send_message("目前還沒有人加入帳本，請使用 `/join`。", ephemeral=True)
    embed = make_embed(f"💸 {month} 一鍵平帳", color=discord.Color.green())
    embed.add_field(name="總消費", value=money(total), inline=True)
    embed.add_field(name="人均應付（參考值）", value=money(round(total / len(members))) if members else money(0), inline=True)
    embed.add_field(name="筆數", value=f"{len(expenses)} 筆", inline=True)
    if not transfers:
        embed.description = "🎉 目前帳目已平衡，無須轉帳！"
    else:
        lines = [
            f"**{discord.utils.escape_markdown(display_name(guild_id, debtor))}** ➜ "
            f"**{discord.utils.escape_markdown(display_name(guild_id, creditor))}**：{money(amount)}"
            for debtor, creditor, amount in transfers
        ]
        embed.description = "\n".join(lines)
    embed.add_field(name="提醒", value="平帳依每筆消費的實際分攤名單計算；人均數字僅供參考。", inline=False)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="history", description="查看本月或指定月份的代墊明細")
@app_commands.describe(month="月份格式 YYYY-MM；留空代表本月")
async def history(interaction: discord.Interaction, month: str = None):
    if not guild_only(interaction):
        return await interaction.response.send_message("請在伺服器內使用。", ephemeral=True)
    month = month or current_month()
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        return await interaction.response.send_message("月份格式請使用 `YYYY-MM`，例如 `2026-11`。", ephemeral=True)
    guild_id = str(interaction.guild_id)
    expenses = get_expenses(guild_id, month)
    if not expenses:
        return await interaction.response.send_message(f"📭 **{month}** 沒有代墊紀錄。", ephemeral=True)
    lines = []
    for row, ids in expenses[:15]:
        payer = display_name(guild_id, row["payer_id"])
        shares = format_share_lines(guild_id, row["id"], ids, row["amount_cents"])
        with connect() as db:
            custom = db.execute(
                "SELECT 1 FROM expense_shares WHERE expense_id=? LIMIT 1", (row["id"],)
            ).fetchone() is not None
        mode = "自訂分攤" if custom else "平均分攤"
        lines.append(f"`#{row['id']}` **{discord.utils.escape_markdown(row['item'])}** — {money(row['amount_cents'])}（{mode}）\n付款：{discord.utils.escape_markdown(payer)}｜分攤金額：{discord.utils.escape_markdown(shares)}")
    embed = make_embed(f"📋 {month} 代墊明細", "\n\n".join(lines))
    if len(expenses) > 15:
        embed.set_footer(text=f"僅顯示最近 15 筆，共 {len(expenses)} 筆")
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="delete_expense", description="刪除一筆代墊紀錄（僅管理員）")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(record_id="要刪除的紀錄編號")
async def delete_expense(interaction: discord.Interaction, record_id: int):
    if not guild_only(interaction):
        return await interaction.response.send_message("請在伺服器內使用。", ephemeral=True)
    with connect() as db:
        cur = db.execute(
            "DELETE FROM expenses WHERE id=? AND guild_id=?",
            (record_id, str(interaction.guild_id))
        )
        deleted = cur.rowcount
    await interaction.response.send_message(
        f"已刪除紀錄 `#{record_id}`。" if deleted else "找不到這筆紀錄。",
        ephemeral=True
    )


@bot.tree.command(name="remove_member", description="將成員移出帳本（僅管理員）")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(member="要移出帳本的 Discord 成員")
async def remove_member(interaction: discord.Interaction, member: discord.Member):
    if not guild_only(interaction):
        return await interaction.response.send_message("請在伺服器內使用。", ephemeral=True)
    guild_id, uid = str(interaction.guild_id), str(member.id)
    with connect() as db:
        exists = db.execute(
            "SELECT 1 FROM members WHERE guild_id=? AND user_id=?",
            (guild_id, uid)
        ).fetchone()
        if not exists:
            return await interaction.response.send_message("這位成員不在帳本名單內。", ephemeral=True)
        # 保留歷史交易；移出名單後仍以歷史名稱快照呈現，避免破壞舊帳。
        db.execute(
            "UPDATE members SET display_name=? WHERE guild_id=? AND user_id=?",
            (f"{member.display_name}（已退出）"[:32], guild_id, uid)
        )
        # 不刪除成員紀錄，以維持歷史結算正確性；該成員不再可新增交易的功能將在下一版擴充。
    await interaction.response.send_message(
        f"已將 {member.mention} 標記為已退出。為保留歷史帳務，舊紀錄不會刪除。",
        ephemeral=True
    )


@bot.tree.command(name="report", description="產生可複製貼到宿舍群組的本月結算報表")
async def report(interaction: discord.Interaction):
    if not guild_only(interaction):
        return await interaction.response.send_message("請在伺服器內使用。", ephemeral=True)
    guild_id, month = str(interaction.guild_id), current_month()
    members, expenses, paid, balances, total, transfers, ranking = calculate(guild_id, month)
    if not members:
        return await interaction.response.send_message("目前還沒有人加入帳本，請使用 `/join`。", ephemeral=True)
    lines = [f"📊【宿舍 {month} 結算與霸王榜】"]
    if ranking and ranking[0][1] > 0:
        lines.append(f"👑 本月賠錢貨：{display_name(guild_id, ranking[0][0])}（{money(ranking[0][1])}）")
    if ranking and ranking[-1][1] != ranking[0][1]:
        lines.append(f"🪶 本月薄薄家庭：{display_name(guild_id, ranking[-1][0])}（{money(ranking[-1][1])}）")
    lines.append("------------------------")
    lines.append(f"💰 總消費：{money(total)}｜筆數：{len(expenses)}")
    lines.append("💸 轉帳指引：")
    if not transfers:
        lines.append("恭喜！目前無欠款，已平帳。")
    else:
        lines.extend(
            f"• {display_name(guild_id, d)} ➜ {display_name(guild_id, c)} {money(a)}"
            for d, c, a in transfers
        )
    await interaction.response.send_message("```text\n" + "\n".join(lines)[:1850] + "\n```", ephemeral=True)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        message = "這個指令只有伺服器管理員可以使用。"
    else:
        print(f"指令錯誤：{error}")
        message = "執行時發生錯誤，請稍後再試；若持續發生請聯絡機器人管理員。"
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


if not TOKEN:
    raise RuntimeError("找不到 DISCORD_TOKEN。請複製 .env.example 為 .env 並填入 Bot Token。")

bot.run(TOKEN)
