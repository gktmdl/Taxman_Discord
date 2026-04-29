import calendar
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path

import discord
from discord.ext import commands


intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(command_prefix="t!", intents=intents, help_command=None)

_original_add_command = bot.add_command


def _safe_add_command(command):
    if bot.get_command(command.name) is not None:
        return command
    return _original_add_command(command)


bot.add_command = _safe_add_command

Accounting_List = {}
Subscribing_List = {}
resolved_user_cache = {}

DATE_FORMAT = "%Y-%m-%d"
TEXT_LIMIT = 1800
ACCOUNTING_KEYWORDS = {"회계", "accounting", "account"}
SUBSCRIPTION_KEYWORDS = {"구독", "subs", "subscription", "sub"}

TAG_PATTERN = re.compile(r"^(.+?)\s*:\s*(.+)$", re.DOTALL)
TAG_PAIR_PATTERN = re.compile(r"<@!?(\d+)>\s*([\d,]+)\s*원?")
SUBS_PATTERN = re.compile(r"^(.+?)\s+(\d{4}-\d{2}-\d{2})\s+(\d+[dDmM])\s+(.+)$", re.DOTALL)
MENTION_PATTERN = re.compile(r"<@!?(\d+)>")
CYCLE_PATTERN = re.compile(r"^(\d+)([dm])$")


class InputError(Exception):
    pass


def format_amount(amount):
    return f"{amount:,}원"


def format_date(value):
    return value.strftime(DATE_FORMAT)


def parse_currency_text(text):
    cleaned_text = text.replace(",", "").replace("원", "").strip()
    if not re.fullmatch(r"\d+", cleaned_text):
        raise InputError("금액은 숫자와 `원` 형식으로 입력해야 합니다.")
    return int(cleaned_text)


def parse_date_text(text):
    try:
        return datetime.strptime(text.strip(), DATE_FORMAT).date()
    except ValueError as error:
        raise InputError("날짜는 `YYYY-MM-DD` 형식으로 입력해야 합니다.") from error


def parse_cycle_text(text):
    match = CYCLE_PATTERN.fullmatch(text.strip().lower())
    if not match:
        raise InputError("주기는 `30d` 또는 `1m` 같은 형식으로 입력해야 합니다.")

    count = int(match.group(1))
    unit = match.group(2)
    if count <= 0:
        raise InputError("주기 숫자는 1 이상이어야 합니다.")

    return f"{count}{unit}"


def human_cycle_text(cycle_text):
    match = CYCLE_PATTERN.fullmatch(cycle_text.strip().lower())
    if not match:
        return cycle_text

    count = int(match.group(1))
    unit = match.group(2)
    if unit == "d":
        return f"{count}일"
    return f"{count}개월"


def add_months(source_date, months):
    month_index = source_date.month - 1 + months
    year = source_date.year + month_index // 12
    month = month_index % 12 + 1
    day = min(source_date.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def calculate_next_payment_date(start_date, cycle_text):
    match = CYCLE_PATTERN.fullmatch(cycle_text.strip().lower())
    if not match:
        raise InputError("주기 정보가 올바르지 않습니다.")

    count = int(match.group(1))
    unit = match.group(2)
    today = date.today()
    current_date = start_date

    if current_date >= today:
        return current_date

    if unit == "d":
        day_gap = (today - current_date).days
        steps = day_gap // count
        current_date = current_date + timedelta(days=steps * count)
        while current_date < today:
            current_date = current_date + timedelta(days=count)
        return current_date

    while current_date < today:
        current_date = add_months(current_date, count)
    return current_date


def split_text_by_limit(text, limit=TEXT_LIMIT):
    if not text:
        return [""]

    chunks = []
    current_chunk = ""

    for line in text.splitlines():
        next_chunk = line if not current_chunk else f"{current_chunk}\n{line}"

        if len(next_chunk) <= limit:
            current_chunk = next_chunk
            continue

        if current_chunk:
            chunks.append(current_chunk)
            current_chunk = ""

        if len(line) <= limit:
            current_chunk = line
            continue

        start_index = 0
        while start_index < len(line):
            chunks.append(line[start_index:start_index + limit])
            start_index += limit

    if current_chunk:
        chunks.append(current_chunk)

    return chunks


async def send_report(ctx, text):
    for chunk in split_text_by_limit(text):
        if not chunk.strip():
            continue
        await ctx.send(f"```text\n{chunk}\n```")


def remember_message_mentions(message):
    for mentioned_member in message.mentions:
        label = getattr(mentioned_member, "display_name", None) or mentioned_member.name
        resolved_user_cache[mentioned_member.id] = label


async def resolve_user_label(user_id, guild=None):
    cached_label = resolved_user_cache.get(user_id)
    if cached_label:
        return cached_label

    if guild is not None:
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                member = None

        if member is not None:
            label = member.display_name
            resolved_user_cache[user_id] = label
            return label

    user = bot.get_user(user_id)
    if user is None:
        try:
            user = await bot.fetch_user(user_id)
        except (discord.NotFound, discord.HTTPException):
            user = None

    if user is not None:
        label = getattr(user, "display_name", None) or user.name
        resolved_user_cache[user_id] = label
        return label

    return f"사용자 {user_id}"


def parse_tag_payload(raw_text):
    match = TAG_PATTERN.fullmatch(raw_text.strip())
    if not match:
        raise InputError("형식이 올바르지 않습니다. 예시: `t!tag 고깃집: @UserA 15600원, @UserB 7800원`")

    event_name = match.group(1).strip()
    payment_text = match.group(2).strip()
    if not event_name:
        raise InputError("태그 이름이 비어 있습니다.")

    entries = []
    seen_user_ids = set()

    for pair_match in TAG_PAIR_PATTERN.finditer(payment_text):
        user_id = int(pair_match.group(1))
        amount = parse_currency_text(pair_match.group(2))
        if user_id in seen_user_ids:
            raise InputError("같은 사용자가 중복으로 멘션되었습니다.")
        seen_user_ids.add(user_id)
        entries.append((user_id, amount))

    if not entries:
        raise InputError("멘션과 금액을 하나 이상 입력해야 합니다.")

    leftover_text = TAG_PAIR_PATTERN.sub("", payment_text)
    leftover_text = re.sub(r"[\s,]", "", leftover_text)
    if leftover_text:
        raise InputError("태그 형식이 올바르지 않습니다. 각 멘션 뒤에 금액을 붙여 주세요.")

    return event_name, entries


def parse_subs_payload(raw_text):
    match = SUBS_PATTERN.fullmatch(raw_text.strip())
    if not match:
        raise InputError("형식이 올바르지 않습니다. 예시: `t!subs 넷플릭스 2026-05-01 30d @UserA, @UserB 7500원`")

    service_name = match.group(1).strip()
    start_date = parse_date_text(match.group(2))
    cycle_text = parse_cycle_text(match.group(3))
    mention_block = match.group(4).strip()

    amount_match = re.search(r"([\d,]+)\s*원?\s*$", mention_block)
    if not amount_match:
        raise InputError("마지막에 사용자 1명당 금액을 입력해야 합니다.")

    amount = parse_currency_text(amount_match.group(1))
    mentions_text = mention_block[:amount_match.start()].strip(" ,")
    if not mentions_text:
        raise InputError("멘션을 하나 이상 입력해야 합니다.")

    user_ids = [int(value) for value in MENTION_PATTERN.findall(mentions_text)]
    if not user_ids:
        raise InputError("멘션을 하나 이상 입력해야 합니다.")

    if len(user_ids) != len(set(user_ids)):
        raise InputError("같은 사용자가 중복으로 멘션되었습니다.")

    leftover_text = MENTION_PATTERN.sub("", mentions_text)
    leftover_text = re.sub(r"[\s,]", "", leftover_text)
    if leftover_text:
        raise InputError("멘션 형식이 올바르지 않습니다. 멘션 뒤에는 금액만 남겨 주세요.")

    return service_name, start_date, cycle_text, user_ids, amount


def extract_single_mentioned_user_id(message):
    mentioned_ids = [int(user_id) for user_id in MENTION_PATTERN.findall(message.content)]
    unique_ids = list(dict.fromkeys(mentioned_ids))
    if not unique_ids:
        return None
    if len(unique_ids) != 1:
        raise InputError("`t!bill`은 한 명의 사용자만 멘션해야 합니다.")
    return unique_ids[0]


async def build_accounting_report(ctx):
    if not Accounting_List:
        return ["등록된 회계 항목이 없습니다."]

    sections = []
    for event_name, user_map in Accounting_List.items():
        lines = [f"[회계] {event_name}"]
        total_due = 0
        unpaid_lines = []

        for user_id, amount in user_map.items():
            if amount > 0:
                total_due += amount
                label = await resolve_user_label(user_id, ctx.guild)
                unpaid_lines.append(f"- {label}: {format_amount(amount)}")

        lines.append(f"총 미납: {format_amount(total_due)}")
        if unpaid_lines:
            lines.append("미납자:")
            lines.extend(unpaid_lines)
        else:
            lines.append("미납자: 없음")

        sections.append("\n".join(lines))

    return sections


async def build_subscription_report(ctx):
    if not Subscribing_List:
        return ["등록된 구독 항목이 없습니다."]

    sections = []
    for service_name, service_data in Subscribing_List.items():
        start_date = parse_date_text(service_data["StartDate"])
        cycle_text = service_data["Cycle"]
        next_payment_date = calculate_next_payment_date(start_date, cycle_text)
        user_map = service_data["Users"]

        lines = [
            f"[구독] {service_name}",
            f"시작일: {format_date(start_date)}",
            f"주기: {cycle_text} ({human_cycle_text(cycle_text)})",
            f"다음 결제일: {format_date(next_payment_date)}",
        ]

        total_due = 0
        unpaid_lines = []

        for user_id, amount in user_map.items():
            if amount > 0:
                total_due += amount
                label = await resolve_user_label(user_id, ctx.guild)
                unpaid_lines.append(f"- {label}: {format_amount(amount)}")

        lines.append(f"총 미납: {format_amount(total_due)}")
        if unpaid_lines:
            lines.append("미납자:")
            lines.extend(unpaid_lines)
        else:
            lines.append("미납자: 없음")

        sections.append("\n".join(lines))

    return sections


async def build_exact_report(ctx, target_name):
    sections = []

    if target_name in Accounting_List:
        user_map = Accounting_List[target_name]
        lines = [f"[회계] {target_name}"]
        total_due = 0

        for user_id, amount in user_map.items():
            label = await resolve_user_label(user_id, ctx.guild)
            if amount > 0:
                total_due += amount
                status_text = f"미납 {format_amount(amount)}"
            else:
                status_text = "납부 완료"
            lines.append(f"- {label}: {status_text}")

        lines.insert(1, f"총 미납: {format_amount(total_due)}")
        sections.append("\n".join(lines))

    if target_name in Subscribing_List:
        service_data = Subscribing_List[target_name]
        start_date = parse_date_text(service_data["StartDate"])
        cycle_text = service_data["Cycle"]
        next_payment_date = calculate_next_payment_date(start_date, cycle_text)
        user_map = service_data["Users"]

        lines = [
            f"[구독] {target_name}",
            f"시작일: {format_date(start_date)}",
            f"주기: {cycle_text} ({human_cycle_text(cycle_text)})",
            f"다음 결제일: {format_date(next_payment_date)}",
        ]

        total_due = 0
        for user_id, amount in user_map.items():
            label = await resolve_user_label(user_id, ctx.guild)
            if amount > 0:
                total_due += amount
                status_text = f"미납 {format_amount(amount)}"
            else:
                status_text = "납부 완료"
            lines.append(f"- {label}: {status_text}")

        lines.insert(4, f"총 미납: {format_amount(total_due)}")
        sections.append("\n".join(lines))

    return sections


@bot.event
async def on_ready():
    print(f"로그인 완료: {bot.user}")
    try:
        await bot.change_presence(activity=discord.Game(name="t!help"))
    except discord.HTTPException:
        pass


@bot.command(name="tag", aliases=["t"])
async def tag_command(ctx, *, raw_text=None):
    if not raw_text:
        await ctx.send("사용법: `t!tag 고깃집: @UserA 15600원, @UserB 7800원`")
        return

    try:
        event_name, entries = parse_tag_payload(raw_text)
    except InputError as error:
        await ctx.send(str(error))
        return

    remember_message_mentions(ctx.message)
    replaced = event_name in Accounting_List
    Accounting_List[event_name] = {user_id: amount for user_id, amount in entries}

    lines = [f"'{event_name}' 태그를 {'수정' if replaced else '저장'}했습니다."]
    for user_id, amount in entries:
        label = await resolve_user_label(user_id, ctx.guild)
        lines.append(f"- {label}: {format_amount(amount)}")

    await send_report(ctx, "\n".join(lines))


@bot.command(name="subs", aliases=["s"])
async def subs_command(ctx, *, raw_text=None):
    if not raw_text:
        await ctx.send("사용법: `t!subs 넷플릭스 2026-05-01 30d @UserA, @UserB 7500원`")
        return

    try:
        service_name, start_date, cycle_text, user_ids, amount = parse_subs_payload(raw_text)
    except InputError as error:
        await ctx.send(str(error))
        return

    remember_message_mentions(ctx.message)
    replaced = service_name in Subscribing_List
    Subscribing_List[service_name] = {
        "Cycle": cycle_text,
        "StartDate": format_date(start_date),
        "Users": {user_id: amount for user_id in user_ids},
    }

    lines = [
        f"'{service_name}' 구독을 {'수정' if replaced else '저장'}했습니다.",
        f"- 시작일: {format_date(start_date)}",
        f"- 주기: {cycle_text} ({human_cycle_text(cycle_text)})",
        f"- 1인당 금액: {format_amount(amount)}",
    ]

    for user_id in user_ids:
        label = await resolve_user_label(user_id, ctx.guild)
        lines.append(f"- {label}: {format_amount(amount)}")

    await send_report(ctx, "\n".join(lines))


@bot.command(name="pay", aliases=["p"])
async def pay_command(ctx, *, target_name=None):
    if not target_name:
        await ctx.send("사용법: `t!pay 고깃집`")
        return

    target_name = target_name.strip()
    if not target_name:
        await ctx.send("항목 이름을 입력해 주세요.")
        return

    updated_lines = []
    already_paid_lines = []
    not_registered_lines = []
    found_any = False
    updated_any = False
    matched_user = False

    if target_name in Accounting_List:
        found_any = True
        user_map = Accounting_List[target_name]
        if ctx.author.id in user_map:
            matched_user = True
            previous_amount = user_map[ctx.author.id]
            if previous_amount > 0:
                user_map[ctx.author.id] = 0
                updated_any = True
                updated_lines.append(f"- [회계] {target_name}: {format_amount(previous_amount)} -> 0원")
            else:
                already_paid_lines.append(f"- [회계] {target_name}: 이미 납부 완료")
        else:
            not_registered_lines.append(f"- [회계] {target_name}: 당신은 등록되어 있지 않습니다.")

    if target_name in Subscribing_List:
        found_any = True
        user_map = Subscribing_List[target_name]["Users"]
        if ctx.author.id in user_map:
            matched_user = True
            previous_amount = user_map[ctx.author.id]
            if previous_amount > 0:
                user_map[ctx.author.id] = 0
                updated_any = True
                updated_lines.append(f"- [구독] {target_name}: {format_amount(previous_amount)} -> 0원")
            else:
                already_paid_lines.append(f"- [구독] {target_name}: 이미 납부 완료")
        else:
            not_registered_lines.append(f"- [구독] {target_name}: 당신은 등록되어 있지 않습니다.")

    if not found_any:
        await ctx.send(f"'{target_name}' 항목을 찾을 수 없습니다.")
        return

    if updated_any:
        lines = [f"'{target_name}' 항목의 납부 처리를 완료했습니다."]
        lines.extend(updated_lines)
        if already_paid_lines:
            lines.append("이미 납부 완료 상태:")
            lines.extend(already_paid_lines)
        if not_registered_lines:
            lines.append("등록되지 않은 항목:")
            lines.extend(not_registered_lines)
        await send_report(ctx, "\n".join(lines))
        return

    if matched_user:
        lines = [f"'{target_name}' 항목은 이미 납부 완료 상태입니다."]
        lines.extend(already_paid_lines)
        await send_report(ctx, "\n".join(lines))
        return

    lines = [f"'{target_name}' 항목에 당신의 미납 내역이 없습니다."]
    lines.extend(not_registered_lines)
    await send_report(ctx, "\n".join(lines))


@bot.command(name="show")
async def show_command(ctx, *, target_name=None):
    if not target_name:
        await ctx.send("사용법: `t!show 회계`, `t!show 구독`, `t!show 고깃집`")
        return

    query = target_name.strip()
    if not query:
        await ctx.send("조회할 이름을 입력해 주세요.")
        return

    lowered_query = query.lower()
    if lowered_query in ACCOUNTING_KEYWORDS:
        sections = await build_accounting_report(ctx)
        await send_report(ctx, "\n\n".join(sections))
        return

    if lowered_query in SUBSCRIPTION_KEYWORDS:
        sections = await build_subscription_report(ctx)
        await send_report(ctx, "\n\n".join(sections))
        return

    sections = await build_exact_report(ctx, query)
    if not sections:
        await ctx.send(f"'{query}' 항목을 찾을 수 없습니다.")
        return

    await send_report(ctx, "\n\n".join(sections))


@bot.command(name="bill")
async def bill_command(ctx, *, raw_text=None):
    try:
        user_id = extract_single_mentioned_user_id(ctx.message)
    except InputError as error:
        await ctx.send(str(error))
        return

    if user_id is None:
        await ctx.send("사용법: `t!bill @UserA`")
        return

    remember_message_mentions(ctx.message)
    user_label = await resolve_user_label(user_id, ctx.guild)

    debt_lines = []
    total_due = 0

    for event_name, user_map in Accounting_List.items():
        amount = user_map.get(user_id, 0)
        if amount > 0:
            total_due += amount
            debt_lines.append(f"- [회계] {event_name}: {format_amount(amount)}")

    for service_name, service_data in Subscribing_List.items():
        amount = service_data["Users"].get(user_id, 0)
        if amount > 0:
            total_due += amount
            start_date = parse_date_text(service_data["StartDate"])
            next_payment_date = calculate_next_payment_date(start_date, service_data["Cycle"])
            debt_lines.append(
                f"- [구독] {service_name}: {format_amount(amount)} / 다음 결제일 {format_date(next_payment_date)}"
            )

    if not debt_lines:
        await ctx.send(f"{user_label} 님의 미납 내역이 없습니다.")
        return

    lines = [f"[{user_label}] 미납 요약", f"총 미납: {format_amount(total_due)}"]
    lines.extend(debt_lines)
    await send_report(ctx, "\n".join(lines))


@bot.command(name="help")
async def help_command(ctx):
    embed = discord.Embed(
        title="Taxman 도움말",
        description=(
            "회계, 구독, 납부 내역을 `t!` 접두사로 관리합니다.\n"
            "데이터는 메모리에만 저장되므로 봇을 재시작하면 초기화됩니다."
        ),
        color=discord.Color.blurple(),
    )

    embed.add_field(
        name="t!tag / t!t",
        value=(
            "예시: `t!tag 고깃집: @UserA 15600원, @UserB 7800원`\n"
            "이벤트 이름 뒤에 멘션과 각 금액을 나열해 저장합니다."
        ),
        inline=False,
    )

    embed.add_field(
        name="t!subs / t!s",
        value=(
            "예시: `t!subs 넷플릭스 2026-05-01 30d @UserA, @UserB 7500원`\n"
            "서비스명, 시작일, 주기, 멘션 목록, 1인당 금액 순서로 입력합니다."
        ),
        inline=False,
    )

    embed.add_field(
        name="t!pay / t!p",
        value=(
            "예시: `t!pay 고깃집`\n"
            "명령을 보낸 본인이 해당 항목에 등록되어 있으면 미납액을 0원으로 바꿉니다."
        ),
        inline=False,
    )

    embed.add_field(
        name="t!show",
        value=(
            "예시: `t!show 회계`, `t!show 구독`, `t!show 고깃집`\n"
            "회계/구독 전체 요약 또는 특정 항목의 상세 내역을 보여 줍니다."
        ),
        inline=False,
    )

    embed.add_field(
        name="t!bill",
        value=(
            "예시: `t!bill @UserA`\n"
            "멘션한 사용자의 회계와 구독 미납액을 모두 합쳐 보여 줍니다."
        ),
        inline=False,
    )

    embed.set_footer(text="오류가 나면 입력 형식부터 확인해 주세요.")
    await ctx.send(embed=embed)


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return

    if isinstance(error, commands.MissingRequiredArgument):
        await ctx.send("필수 인자가 부족합니다. `t!help`로 사용법을 확인해 주세요.")
        return

    if isinstance(error, commands.BadArgument):
        await ctx.send("입력 형식이 올바르지 않습니다. `t!help`를 확인해 주세요.")
        return

    if isinstance(error, commands.CommandInvokeError):
        print(f"명령 실행 오류: {error.original}")
        await ctx.send("명령 처리 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.")
        return

    print(f"알 수 없는 오류: {error}")
    await ctx.send("알 수 없는 오류가 발생했습니다.")


def load_token():
    env_token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if env_token:
        return env_token

    token_path = Path(r"C:\Users\이하승\Desktop\API Keys\Taxman.txt")
    if token_path.exists():
        token_text = token_path.read_text(encoding="utf-8").strip()
        if token_text:
            return token_text

    raise RuntimeError(
        "디스코드 봇 토큰을 찾을 수 없습니다. DISCORD_BOT_TOKEN 환경 변수 또는 "
        "C:\\Users\\이하승\\Desktop\\tokens\\Taxman_token.txt 파일을 확인해 주세요."
    )


def main():
    token = load_token()
    bot.run(token)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        print(error)


def parse_currency_text(text):
    cleaned_text = text.replace(",", "").replace("원", "").strip()
    if not re.fullmatch(r"\d+", cleaned_text):
        raise InputError("금액은 숫자와 `원` 형식으로 입력해야 합니다.")
    return int(cleaned_text)


def parse_date_text(text):
    try:
        return datetime.strptime(text.strip(), DATE_FORMAT).date()
    except ValueError as error:
        raise InputError("날짜는 `YYYY-MM-DD` 형식으로 입력해야 합니다.") from error


def parse_cycle_text(text):
    match = CYCLE_PATTERN.fullmatch(text.strip().lower())
    if not match:
        raise InputError("주기는 `30d` 또는 `1m` 같은 형식으로 입력해야 합니다.")

    count = int(match.group(1))
    unit = match.group(2)
    if count <= 0:
        raise InputError("주기 숫자는 1 이상이어야 합니다.")

    return f"{count}{unit}"


def human_cycle_text(cycle_text):
    match = CYCLE_PATTERN.fullmatch(cycle_text.strip().lower())
    if not match:
        return cycle_text

    count = int(match.group(1))
    unit = match.group(2)
    if unit == "d":
        return f"{count}일"
    return f"{count}개월"


def add_months(source_date, months):
    month_index = source_date.month - 1 + months
    year = source_date.year + month_index // 12
    month = month_index % 12 + 1
    day = min(source_date.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def calculate_next_payment_date(start_date, cycle_text):
    match = CYCLE_PATTERN.fullmatch(cycle_text.strip().lower())
    if not match:
        raise InputError("주기 정보가 올바르지 않습니다.")

    count = int(match.group(1))
    unit = match.group(2)
    today = date.today()
    current_date = start_date

    if current_date >= today:
        return current_date

    if unit == "d":
        day_gap = (today - current_date).days
        steps = day_gap // count
        current_date = current_date + timedelta(days=steps * count)
        while current_date < today:
            current_date = current_date + timedelta(days=count)
        return current_date

    while current_date < today:
        current_date = add_months(current_date, count)
    return current_date


def split_text_by_limit(text, limit=TEXT_LIMIT):
    if not text:
        return [""]

    chunks = []
    current_chunk = ""

    for line in text.splitlines():
        next_chunk = line if not current_chunk else f"{current_chunk}\n{line}"

        if len(next_chunk) <= limit:
            current_chunk = next_chunk
            continue

        if current_chunk:
            chunks.append(current_chunk)
            current_chunk = ""

        if len(line) <= limit:
            current_chunk = line
            continue

        start_index = 0
        while start_index < len(line):
            chunks.append(line[start_index:start_index + limit])
            start_index += limit

    if current_chunk:
        chunks.append(current_chunk)

    return chunks


async def send_report(ctx, text):
    for chunk in split_text_by_limit(text):
        if not chunk.strip():
            continue
        await ctx.send(f"```text\n{chunk}\n```")


def remember_message_mentions(message):
    for mentioned_member in message.mentions:
        label = getattr(mentioned_member, "display_name", None) or mentioned_member.name
        resolved_user_cache[mentioned_member.id] = label


async def resolve_user_label(user_id, guild=None):
    cached_label = resolved_user_cache.get(user_id)
    if cached_label:
        return cached_label

    if guild is not None:
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                member = None

        if member is not None:
            label = member.display_name
            resolved_user_cache[user_id] = label
            return label

    user = bot.get_user(user_id)
    if user is None:
        try:
            user = await bot.fetch_user(user_id)
        except (discord.NotFound, discord.HTTPException):
            user = None

    if user is not None:
        label = getattr(user, "display_name", None) or user.name
        resolved_user_cache[user_id] = label
        return label

    return f"사용자 {user_id}"


def parse_tag_payload(raw_text):
    match = TAG_PATTERN.fullmatch(raw_text.strip())
    if not match:
        raise InputError("형식이 올바르지 않습니다. 예시: `t!tag 고깃집: @UserA 15600원, @UserB 7800원`")

    event_name = match.group(1).strip()
    payment_text = match.group(2).strip()
    if not event_name:
        raise InputError("태그 이름이 비어 있습니다.")

    entries = []
    seen_user_ids = set()

    for pair_match in TAG_PAIR_PATTERN.finditer(payment_text):
        user_id = int(pair_match.group(1))
        amount = parse_currency_text(pair_match.group(2))
        if user_id in seen_user_ids:
            raise InputError("같은 사용자가 중복으로 멘션되었습니다.")
        seen_user_ids.add(user_id)
        entries.append((user_id, amount))

    if not entries:
        raise InputError("멘션과 금액을 하나 이상 입력해야 합니다.")

    leftover_text = TAG_PAIR_PATTERN.sub("", payment_text)
    leftover_text = re.sub(r"[\s,]", "", leftover_text)
    if leftover_text:
        raise InputError("태그 형식이 올바르지 않습니다. 각 멘션 뒤에 금액을 붙여 주세요.")

    return event_name, entries


def parse_subs_payload(raw_text):
    match = SUBS_PATTERN.fullmatch(raw_text.strip())
    if not match:
        raise InputError("형식이 올바르지 않습니다. 예시: `t!subs 넷플릭스 2026-05-01 30d @UserA, @UserB 7500원`")

    service_name = match.group(1).strip()
    start_date = parse_date_text(match.group(2))
    cycle_text = parse_cycle_text(match.group(3))
    mention_block = match.group(4).strip()

    amount_match = re.search(r"([\d,]+)\s*원?\s*$", mention_block)
    if not amount_match:
        raise InputError("마지막에 사용자 1명당 금액을 입력해야 합니다.")

    amount = parse_currency_text(amount_match.group(1))
    mentions_text = mention_block[:amount_match.start()].strip(" ,")
    if not mentions_text:
        raise InputError("멘션을 하나 이상 입력해야 합니다.")

    user_ids = [int(value) for value in MENTION_PATTERN.findall(mentions_text)]
    if not user_ids:
        raise InputError("멘션을 하나 이상 입력해야 합니다.")

    if len(user_ids) != len(set(user_ids)):
        raise InputError("같은 사용자가 중복으로 멘션되었습니다.")

    leftover_text = MENTION_PATTERN.sub("", mentions_text)
    leftover_text = re.sub(r"[\s,]", "", leftover_text)
    if leftover_text:
        raise InputError("멘션 형식이 올바르지 않습니다. 멘션 뒤에는 금액만 남겨 주세요.")

    return service_name, start_date, cycle_text, user_ids, amount


def extract_single_mentioned_user_id(message):
    mentioned_ids = [int(user_id) for user_id in MENTION_PATTERN.findall(message.content)]
    unique_ids = list(dict.fromkeys(mentioned_ids))
    if not unique_ids:
        return None
    if len(unique_ids) != 1:
        raise InputError("`t!bill`은 한 명의 사용자만 멘션해야 합니다.")
    return unique_ids[0]


async def build_accounting_report(ctx):
    if not Accounting_List:
        return ["등록된 회계 항목이 없습니다."]

    sections = []
    for event_name, user_map in Accounting_List.items():
        lines = [f"[회계] {event_name}"]
        total_due = 0
        unpaid_lines = []

        for user_id, amount in user_map.items():
            if amount > 0:
                total_due += amount
                label = await resolve_user_label(user_id, ctx.guild)
                unpaid_lines.append(f"- {label}: {format_amount(amount)}")

        lines.append(f"총 미납: {format_amount(total_due)}")
        if unpaid_lines:
            lines.append("미납자:")
            lines.extend(unpaid_lines)
        else:
            lines.append("미납자: 없음")

        sections.append("\n".join(lines))

    return sections


async def build_subscription_report(ctx):
    if not Subscribing_List:
        return ["등록된 구독 항목이 없습니다."]

    sections = []
    for service_name, service_data in Subscribing_List.items():
        start_date = parse_date_text(service_data["StartDate"])
        cycle_text = service_data["Cycle"]
        next_payment_date = calculate_next_payment_date(start_date, cycle_text)
        user_map = service_data["Users"]

        lines = [
            f"[구독] {service_name}",
            f"시작일: {format_date(start_date)}",
            f"주기: {cycle_text} ({human_cycle_text(cycle_text)})",
            f"다음 결제일: {format_date(next_payment_date)}",
        ]

        total_due = 0
        unpaid_lines = []

        for user_id, amount in user_map.items():
            if amount > 0:
                total_due += amount
                label = await resolve_user_label(user_id, ctx.guild)
                unpaid_lines.append(f"- {label}: {format_amount(amount)}")

        lines.append(f"총 미납: {format_amount(total_due)}")
        if unpaid_lines:
            lines.append("미납자:")
            lines.extend(unpaid_lines)
        else:
            lines.append("미납자: 없음")

        sections.append("\n".join(lines))

    return sections


async def build_exact_report(ctx, target_name):
    sections = []

    if target_name in Accounting_List:
        user_map = Accounting_List[target_name]
        lines = [f"[회계] {target_name}"]
        total_due = 0

        for user_id, amount in user_map.items():
            label = await resolve_user_label(user_id, ctx.guild)
            if amount > 0:
                total_due += amount
                status_text = f"미납 {format_amount(amount)}"
            else:
                status_text = "납부 완료"
            lines.append(f"- {label}: {status_text}")

        lines.insert(1, f"총 미납: {format_amount(total_due)}")
        sections.append("\n".join(lines))

    if target_name in Subscribing_List:
        service_data = Subscribing_List[target_name]
        start_date = parse_date_text(service_data["StartDate"])
        cycle_text = service_data["Cycle"]
        next_payment_date = calculate_next_payment_date(start_date, cycle_text)
        user_map = service_data["Users"]

        lines = [
            f"[구독] {target_name}",
            f"시작일: {format_date(start_date)}",
            f"주기: {cycle_text} ({human_cycle_text(cycle_text)})",
            f"다음 결제일: {format_date(next_payment_date)}",
        ]

        total_due = 0
        for user_id, amount in user_map.items():
            label = await resolve_user_label(user_id, ctx.guild)
            if amount > 0:
                total_due += amount
                status_text = f"미납 {format_amount(amount)}"
            else:
                status_text = "납부 완료"
            lines.append(f"- {label}: {status_text}")

        lines.insert(4, f"총 미납: {format_amount(total_due)}")
        sections.append("\n".join(lines))

    return sections


@bot.event
async def on_ready():
    print(f"로그인 완료: {bot.user}")
    try:
        await bot.change_presence(activity=discord.Game(name="t!help"))
    except discord.HTTPException:
        pass


@bot.command(name="tag", aliases=["t"])
async def tag_command(ctx, *, raw_text=None):
    if not raw_text:
        await ctx.send("사용법: `t!tag 고깃집: @UserA 15600원, @UserB 7800원`")
        return

    try:
        event_name, entries = parse_tag_payload(raw_text)
    except InputError as error:
        await ctx.send(str(error))
        return

    remember_message_mentions(ctx.message)
    replaced = event_name in Accounting_List
    Accounting_List[event_name] = {user_id: amount for user_id, amount in entries}

    lines = [f"'{event_name}' 태그를 {'수정' if replaced else '저장'}했습니다."]
    for user_id, amount in entries:
        label = await resolve_user_label(user_id, ctx.guild)
        lines.append(f"- {label}: {format_amount(amount)}")

    await send_report(ctx, "\n".join(lines))


@bot.command(name="subs", aliases=["s"])
async def subs_command(ctx, *, raw_text=None):
    if not raw_text:
        await ctx.send("사용법: `t!subs 넷플릭스 2026-05-01 30d @UserA, @UserB 7500원`")
        return

    try:
        service_name, start_date, cycle_text, user_ids, amount = parse_subs_payload(raw_text)
    except InputError as error:
        await ctx.send(str(error))
        return

    remember_message_mentions(ctx.message)
    replaced = service_name in Subscribing_List
    Subscribing_List[service_name] = {
        "Cycle": cycle_text,
        "StartDate": format_date(start_date),
        "Users": {user_id: amount for user_id in user_ids},
    }

    lines = [
        f"'{service_name}' 구독을 {'수정' if replaced else '저장'}했습니다.",
        f"- 시작일: {format_date(start_date)}",
        f"- 주기: {cycle_text} ({human_cycle_text(cycle_text)})",
        f"- 1인당 금액: {format_amount(amount)}",
    ]

    for user_id in user_ids:
        label = await resolve_user_label(user_id, ctx.guild)
        lines.append(f"- {label}: {format_amount(amount)}")

    await send_report(ctx, "\n".join(lines))


@bot.command(name="pay", aliases=["p"])
async def pay_command(ctx, *, target_name=None):
    if not target_name:
        await ctx.send("사용법: `t!pay 고깃집`")
        return

    target_name = target_name.strip()
    if not target_name:
        await ctx.send("항목 이름을 입력해 주세요.")
        return

    updated_lines = []
    already_paid_lines = []
    not_registered_lines = []
    found_any = False
    updated_any = False
    matched_user = False

    if target_name in Accounting_List:
        found_any = True
        user_map = Accounting_List[target_name]
        if ctx.author.id in user_map:
            matched_user = True
            previous_amount = user_map[ctx.author.id]
            if previous_amount > 0:
                user_map[ctx.author.id] = 0
                updated_any = True
                updated_lines.append(f"- [회계] {target_name}: {format_amount(previous_amount)} -> 0원")
            else:
                already_paid_lines.append(f"- [회계] {target_name}: 이미 납부 완료")
        else:
            not_registered_lines.append(f"- [회계] {target_name}: 당신은 등록되어 있지 않습니다.")

    if target_name in Subscribing_List:
        found_any = True
        user_map = Subscribing_List[target_name]["Users"]
        if ctx.author.id in user_map:
            matched_user = True
            previous_amount = user_map[ctx.author.id]
            if previous_amount > 0:
                user_map[ctx.author.id] = 0
                updated_any = True
                updated_lines.append(f"- [구독] {target_name}: {format_amount(previous_amount)} -> 0원")
            else:
                already_paid_lines.append(f"- [구독] {target_name}: 이미 납부 완료")
        else:
            not_registered_lines.append(f"- [구독] {target_name}: 당신은 등록되어 있지 않습니다.")

    if not found_any:
        await ctx.send(f"'{target_name}' 항목을 찾을 수 없습니다.")
        return

    if updated_any:
        lines = [f"'{target_name}' 항목의 납부 처리를 완료했습니다."]
        lines.extend(updated_lines)
        if already_paid_lines:
            lines.append("이미 납부 완료 상태:")
            lines.extend(already_paid_lines)
        if not_registered_lines:
            lines.append("등록되지 않은 항목:")
            lines.extend(not_registered_lines)
        await send_report(ctx, "\n".join(lines))
        return

    if matched_user:
        lines = [f"'{target_name}' 항목은 이미 납부 완료 상태입니다."]
        lines.extend(already_paid_lines)
        await send_report(ctx, "\n".join(lines))
        return

    lines = [f"'{target_name}' 항목에 당신의 미납 내역이 없습니다."]
    lines.extend(not_registered_lines)
    await send_report(ctx, "\n".join(lines))


@bot.command(name="show")
async def show_command(ctx, *, target_name=None):
    if not target_name:
        await ctx.send("사용법: `t!show 회계`, `t!show 구독`, `t!show 고깃집`")
        return

    query = target_name.strip()
    if not query:
        await ctx.send("조회할 이름을 입력해 주세요.")
        return

    lowered_query = query.lower()
    if lowered_query in ACCOUNTING_KEYWORDS:
        sections = await build_accounting_report(ctx)
        await send_report(ctx, "\n\n".join(sections))
        return

    if lowered_query in SUBSCRIPTION_KEYWORDS:
        sections = await build_subscription_report(ctx)
        await send_report(ctx, "\n\n".join(sections))
        return

    sections = await build_exact_report(ctx, query)
    if not sections:
        await ctx.send(f"'{query}' 항목을 찾을 수 없습니다.")
        return

    await send_report(ctx, "\n\n".join(sections))


@bot.command(name="bill")
async def bill_command(ctx, *, raw_text=None):
    try:
        user_id = extract_single_mentioned_user_id(ctx.message)
    except InputError as error:
        await ctx.send(str(error))
        return

    if user_id is None:
        await ctx.send("사용법: `t!bill @UserA`")
        return

    remember_message_mentions(ctx.message)
    user_label = await resolve_user_label(user_id, ctx.guild)

    debt_lines = []
    total_due = 0

    for event_name, user_map in Accounting_List.items():
        amount = user_map.get(user_id, 0)
        if amount > 0:
            total_due += amount
            debt_lines.append(f"- [회계] {event_name}: {format_amount(amount)}")

    for service_name, service_data in Subscribing_List.items():
        amount = service_data["Users"].get(user_id, 0)
        if amount > 0:
            total_due += amount
            start_date = parse_date_text(service_data["StartDate"])
            next_payment_date = calculate_next_payment_date(start_date, service_data["Cycle"])
            debt_lines.append(
                f"- [구독] {service_name}: {format_amount(amount)} / 다음 결제일 {format_date(next_payment_date)}"
            )

    if not debt_lines:
        await ctx.send(f"{user_label} 님의 미납 내역이 없습니다.")
        return

    lines = [f"[{user_label}] 미납 요약", f"총 미납: {format_amount(total_due)}"]
    lines.extend(debt_lines)
    await send_report(ctx, "\n".join(lines))


@bot.command(name="help")
async def help_command(ctx):
    embed = discord.Embed(
        title="Taxman 도움말",
        description=(
            "회계, 구독, 납부 내역을 `t!` 접두사로 관리합니다.\n"
            "데이터는 메모리에만 저장되므로 봇을 재시작하면 초기화됩니다."
        ),
        color=discord.Color.blurple(),
    )

    embed.add_field(
        name="t!tag / t!t",
        value=(
            "예시: `t!tag 고깃집: @UserA 15600원, @UserB 7800원`\n"
            "이벤트 이름 뒤에 멘션과 각 금액을 나열해 저장합니다."
        ),
        inline=False,
    )

    embed.add_field(
        name="t!subs / t!s",
        value=(
            "예시: `t!subs 넷플릭스 2026-05-01 30d @UserA, @UserB 7500원`\n"
            "서비스명, 시작일, 주기, 멘션 목록, 1인당 금액 순서로 입력합니다."
        ),
        inline=False,
    )

    embed.add_field(
        name="t!pay / t!p",
        value=(
            "예시: `t!pay 고깃집`\n"
            "명령을 보낸 본인이 해당 항목에 등록되어 있으면 미납액을 0원으로 바꿉니다."
        ),
        inline=False,
    )

    embed.add_field(
        name="t!show",
        value=(
            "예시: `t!show 회계`, `t!show 구독`, `t!show 고깃집`\n"
            "회계/구독 전체 요약 또는 특정 항목의 상세 내역을 보여 줍니다."
        ),
        inline=False,
    )

    embed.add_field(
        name="t!bill",
        value=(
            "예시: `t!bill @UserA`\n"
            "멘션한 사용자의 회계와 구독 미납액을 모두 합쳐 보여 줍니다."
        ),
        inline=False,
    )

    embed.set_footer(text="오류가 나면 입력 형식부터 확인해 주세요.")
    await ctx.send(embed=embed)


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return

    if isinstance(error, commands.MissingRequiredArgument):
        await ctx.send("필수 인자가 부족합니다. `t!help`로 사용법을 확인해 주세요.")
        return

    if isinstance(error, commands.BadArgument):
        await ctx.send("입력 형식이 올바르지 않습니다. `t!help`를 확인해 주세요.")
        return

    if isinstance(error, commands.CommandInvokeError):
        print(f"명령 실행 오류: {error.original}")
        await ctx.send("명령 처리 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.")
        return

    print(f"알 수 없는 오류: {error}")
    await ctx.send("알 수 없는 오류가 발생했습니다.")


def load_token():
    env_token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if env_token:
        return env_token

    token_path = Path(r"C:\Users\이하승\Desktop\tokens\Taxman_token.txt")
    if token_path.exists():
        token_text = token_path.read_text(encoding="utf-8").strip()
        if token_text:
            return token_text

    raise RuntimeError(
        "디스코드 봇 토큰을 찾을 수 없습니다. DISCORD_BOT_TOKEN 환경 변수 또는 "
        "C:\\Users\\이하승\\Desktop\\tokens\\Taxman_token.txt 파일을 확인해 주세요."
    )


def main():
    token = load_token()
    bot.run(token)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        print(error)