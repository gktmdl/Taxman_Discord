import discord
import re
from datetime import datetime, date, timedelta

intents = discord.Intents.default()
intents.message_content = True  # 메시지 본문 읽기 권한 활성화

client = discord.Client(intents=intents)

with open("C:/Users/이하승/Desktop/API Keys/Taxman.txt", encoding="utf-8") as token_file:
    token = token_file.read().strip()

COMMAND_PREFIX = "t!"

# 회계 태그 저장소 예시: [{'고깃집': {'ABC': 15600, 'BCD': 7800}}]
Accounting_List = []

# 구독 태그 저장소 예시: [{'넷플릭스': {'members': {'ABC': 7500, 'BCD': 7500}, 'cycle_days': 30, 'cycle_label': '매월', 'start_date': '2026-02-01'}}]
Subscribing_List = []

# 회계 결제 상태 저장소 (태그별 결제자 집합)
Accounting_Paid = {}

# 구독 결제 상태 저장소 (태그별 회차별 결제자 집합)
# 예시: {'넷플릭스': {'2026-02-01': {'ABC'}}}
Subscribing_Paid = {}


def _mention_id_list(text):
    # 본문에서 멘션 ID를 순서대로 추출
    return [int(match.group(1)) for match in re.finditer(r"<@!?(\d+)>", text)]


def _get_member_name(message, member_id):
    # 길드의 표시명(닉네임)을 우선 사용
    if message.guild is not None:
        member = message.guild.get_member(member_id)
        if member is not None:
            return member.display_name

    for user in message.mentions:
        if user.id == member_id:
            return user.display_name

    return str(member_id)


def _parse_member_names(message, text):
    # 멘션 목록을 사용자 표시명 목록으로 변환 (최소 1명 필요)
    member_ids = _mention_id_list(text)
    if not member_ids:
        return []

    member_names = []
    for member_id in member_ids:
        member_name = _get_member_name(message, member_id)
        if member_name not in member_names:
            member_names.append(member_name)
    return member_names


def _upsert_accounting_tag(tag_name, member_amounts):
    # 회계 태그를 추가 또는 수정하고 결제 상태를 초기화
    for entry in Accounting_List:
        if tag_name in entry:
            entry[tag_name] = member_amounts
            Accounting_Paid[tag_name] = set()
            return

    Accounting_List.append({tag_name: member_amounts})
    Accounting_Paid[tag_name] = set()


def _upsert_subs_tag(tag_name, subs_data):
    # 구독 태그를 추가 또는 수정하고 해당 태그 결제 상태를 초기화
    for entry in Subscribing_List:
        if tag_name in entry:
            entry[tag_name] = subs_data
            Subscribing_Paid[tag_name] = {}
            return

    Subscribing_List.append({tag_name: subs_data})
    Subscribing_Paid[tag_name] = {}


def _find_tag(data_list, tag_name):
    # 태그명으로 저장된 항목 검색
    for entry in data_list:
        if tag_name in entry:
            return entry[tag_name]
    return None


def _parse_amount(text):
    # 금액 문자열(예: 15,600원)에서 정수 금액 추출
    match = re.search(r"(\d[\d,]*)\s*원?", text)
    if not match:
        return None
    return int(match.group(1).replace(",", ""))


def _parse_cycle_to_days(cycle_text):
    # 주기 문자열을 일(day) 단위 정수로 변환
    normalized = cycle_text.strip().lower()

    fixed_map = {
        "매일": (1, "매일"),
        "daily": (1, "매일"),
        "매주": (7, "매주"),
        "weekly": (7, "매주"),
        "격주": (14, "격주"),
        "biweekly": (14, "격주"),
        "매월": (30, "매월"),
        "monthly": (30, "매월"),
    }
    if normalized in fixed_map:
        return fixed_map[normalized]

    week_match = re.fullmatch(r"(\d+)\s*주", normalized)
    if week_match:
        weeks = int(week_match.group(1))
        if weeks >= 1:
            return weeks * 7, f"{weeks}주"

    month_match = re.fullmatch(r"(\d+)\s*개월", normalized)
    if month_match:
        months = int(month_match.group(1))
        if months >= 1:
            return months * 30, f"{months}개월"

    day_match = re.fullmatch(r"(\d+)\s*(일|day|days)", normalized)
    if day_match:
        days = int(day_match.group(1))
        if days >= 1:
            return days, f"{days}일"

    return None, None


def _parse_date(text):
    # 날짜 문자열을 YYYY-MM-DD 형식으로 파싱
    raw = text.strip()
    formats = ["%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"]
    for fmt in formats:
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def _current_subs_period_key(start_date, cycle_days, today=None):
    # 오늘 기준 현재 회차의 시작일 키를 계산
    if today is None:
        today = date.today()

    if today < start_date:
        return None

    diff_days = (today - start_date).days
    cycle_index = diff_days // cycle_days
    period_start = start_date + timedelta(days=cycle_index * cycle_days)
    return period_start.isoformat()


def _parse_tag_command(message, payload):
    # t!tag 형식: 태그명: @유저 금액, @유저 금액, ... (최소 1명)
    if ":" not in payload:
        return None, None

    tag_name, raw_items = payload.split(":", 1)
    tag_name = tag_name.strip()
    if not tag_name:
        return None, None

    member_amounts = {}
    for item in raw_items.split(","):
        item = item.strip()
        if not item:
            continue

        mention_ids = _mention_id_list(item)
        amount = _parse_amount(item)
        if not mention_ids or amount is None:
            continue

        member_name = _get_member_name(message, mention_ids[0])
        member_amounts[member_name] = amount

    if len(member_amounts) < 1:
        return None, None

    return tag_name, member_amounts


def _parse_subs_command(message, payload):
    # t!subs 권장 형식: 태그명 | @유저, @유저, ... | 금액원 | 주기 | 시작일
    # 예시: t!subs 넷플릭스 | @ABC, @BCD | 7500원 | 매월 | 2026-02-01
    parts = [part.strip() for part in payload.split("|")]
    if len(parts) != 5:
        return None, None

    tag_name, members_text, amount_text, cycle_text, start_date_text = parts
    if not tag_name:
        return None, None

    member_names = _parse_member_names(message, members_text)
    if len(member_names) < 1:
        return None, None

    amount = _parse_amount(amount_text)
    if amount is None:
        return None, None

    cycle_days, cycle_label = _parse_cycle_to_days(cycle_text)
    if cycle_days is None:
        return None, None

    start_date = _parse_date(start_date_text)
    if start_date is None:
        return None, None

    member_amounts = {name: amount for name in member_names}
    subs_data = {
        "members": member_amounts,
        "cycle_days": cycle_days,
        "cycle_label": cycle_label,
        "start_date": start_date.isoformat(),
    }
    return tag_name, subs_data


def _find_payer_name(message):
    # pay 명령에서 멘션이 있으면 해당 유저를 결제자로 사용
    mention_ids = _mention_id_list(message.content)
    if mention_ids:
        return _get_member_name(message, mention_ids[0])
    return message.author.display_name


def _parse_show_payload(payload):
    # show 명령의 카테고리/태그 필터 해석
    arg = payload.strip()
    if not arg:
        return "all", None

    if arg in ["회계", "accounting"]:
        return "accounting", None

    if arg in ["구독", "subs", "subscription"]:
        return "subs", None

    return "all", arg


def _build_dashboard_text(filter_tag=None, section_filter="all"):
    # 저장된 회계/구독 태그와 결제 진행 상황을 문자열로 구성
    title = "[Taxman 대시보드]" if filter_tag is None else f"[Taxman 대시보드: {filter_tag}]"
    lines = [title]
    accounting_found = False
    subscribing_found = False

    if section_filter in ["all", "accounting"]:
        lines.append("\n[회계 태그]")
        if not Accounting_List:
            lines.append("- 없음")
        else:
            for entry in Accounting_List:
                for tag_name, members in entry.items():
                    if filter_tag is not None and tag_name != filter_tag:
                        continue
                    accounting_found = True
                    paid_set = Accounting_Paid.get(tag_name, set())
                    total_amount = sum(members.values())
                    lines.append(
                        f"- {tag_name} | 총액 {total_amount:,}원 | 결제 {len(paid_set)}/{len(members)}"
                    )
                    for member_name, amount in members.items():
                        paid_mark = "✅" if member_name in paid_set else "❌"
                        lines.append(f"  · {paid_mark} {member_name}: {amount:,}원")
            if not accounting_found:
                lines.append("- 없음")

    if section_filter in ["all", "subs"]:
        lines.append("\n[구독 태그]")
        if not Subscribing_List:
            lines.append("- 없음")
        else:
            for entry in Subscribing_List:
                for tag_name, subs_data in entry.items():
                    if filter_tag is not None and tag_name != filter_tag:
                        continue

                    members = subs_data["members"]
                    cycle_days = subs_data["cycle_days"]
                    cycle_label = subs_data["cycle_label"]
                    start_date = _parse_date(subs_data["start_date"])
                    if start_date is None:
                        continue

                    period_key = _current_subs_period_key(start_date, cycle_days)
                    paid_set = set()
                    if period_key is not None:
                        paid_set = Subscribing_Paid.get(tag_name, {}).get(period_key, set())

                    subscribing_found = True
                    one_fee = next(iter(members.values())) if members else 0
                    lines.append(
                        f"- {tag_name} | 1인 {one_fee:,}원 | 주기 {cycle_label} | 시작 {start_date.isoformat()}"
                    )

                    if period_key is None:
                        lines.append("  · 아직 첫 정산 시작일 전입니다.")
                    else:
                        lines.append(
                            f"  · 현재 회차 시작 {period_key} | 결제 {len(paid_set)}/{len(members)}"
                        )

                    for member_name, amount in members.items():
                        paid_mark = "✅" if member_name in paid_set else "❌"
                        lines.append(f"  · {paid_mark} {member_name}: {amount:,}원")

            if not subscribing_found:
                lines.append("- 없음")

    if filter_tag is not None and section_filter == "all" and not accounting_found and not subscribing_found:
        lines.append("\n해당 태그를 찾지 못했습니다.")

    if filter_tag is not None and section_filter == "accounting" and not accounting_found:
        lines.append("\n해당 회계 태그를 찾지 못했습니다.")

    if filter_tag is not None and section_filter == "subs" and not subscribing_found:
        lines.append("\n해당 구독 태그를 찾지 못했습니다.")

    return "\n".join(lines)


def _build_bill_text(user_name):
    # 요청 사용자 기준 현재 즉시 납부 대상 금액 목록과 총합 계산
    lines = [f"[이번 청구서: {user_name}]"]
    total_due = 0
    line_count = 0

    lines.append("\n[회계]")
    has_accounting_due = False
    for entry in Accounting_List:
        for tag_name, members in entry.items():
            if user_name not in members:
                continue

            paid_set = Accounting_Paid.get(tag_name, set())
            if user_name in paid_set:
                continue

            due_amount = members[user_name]
            total_due += due_amount
            has_accounting_due = True
            line_count += 1
            lines.append(f"- {tag_name}: {due_amount:,}원")

    if not has_accounting_due:
        lines.append("- 없음")

    lines.append("\n[구독]")
    has_subs_due = False
    for entry in Subscribing_List:
        for tag_name, subs_data in entry.items():
            members = subs_data["members"]
            if user_name not in members:
                continue

            cycle_days = subs_data["cycle_days"]
            start_date = _parse_date(subs_data["start_date"])
            if start_date is None:
                continue

            period_key = _current_subs_period_key(start_date, cycle_days)
            if period_key is None:
                continue

            paid_set = Subscribing_Paid.get(tag_name, {}).get(period_key, set())
            if user_name in paid_set:
                continue

            due_amount = members[user_name]
            total_due += due_amount
            has_subs_due = True
            line_count += 1
            lines.append(f"- {tag_name} (회차 시작 {period_key}): {due_amount:,}원")

    if not has_subs_due:
        lines.append("- 없음")

    lines.append(f"\n합계: {total_due:,}원")

    if line_count == 0:
        lines.append("현재 바로 납부할 금액이 없습니다.")

    return "\n".join(lines)


def _resolve_bill_user_name(message, payload):
    # bill 명령 조회 대상을 결정 (미입력 시 본인, 멘션 입력 시 해당 유저)
    raw = payload.strip()
    if not raw:
        return message.author.display_name, None

    mention_ids = _mention_id_list(raw)
    if not mention_ids:
        return None, "형식 오류: t!bill 또는 t!bill @유저 형태로 입력해 주세요."

    target_name = _get_member_name(message, mention_ids[0])
    return target_name, None


def _help_text():
    # 도움말 문구 구성
    return "\n".join([
        "사용 가능한 명령어",
        "- t!help",
        "- t!tag <태그명>: @유저 금액, @유저 금액, ...",
        "  예) t!tag 고깃집: @ABC 15600원, @BCD 7800원",
        "- t!t <...> (tag 축약)",
        "- t!subs <태그명> | @유저, @유저, ... | 금액원 | 주기 | 시작일",
        "  예) t!subs 넷플릭스 | @ABC, @BCD | 7500원 | 매월 | 2026-02-01",
        "  주기 예시: 매일, 매주, 격주, 매월, 2주, 3개월, 45일",
        "- t!s <...> (subs 축약)",
        "- t!pay <태그명> [from @결제자]",
        "  예) t!pay 고깃집",
        "  예) t!p 넷플릭스 from @ABC",
        "- t!p <...> (pay 축약)",
        "- t!show / t!display / t!dashboard / t!d",
        "  예) t!show",
        "  예) t!show 고깃집",
        "  예) t!show 회계",
        "  예) t!show 구독",
        "- t!bill / t!b",
        "  예) t!bill",
        "  예) t!bill @ABC",
    ])


@client.event
async def on_ready():
    print(f"We have logged in as {client.user}")


@client.event
async def on_message(message):
    # 봇 자신의 메시지는 무시
    if message.author == client.user:
        return

    # 접두사가 다르면 무시
    if not message.content.startswith(COMMAND_PREFIX):
        return

    content = message.content[len(COMMAND_PREFIX):].strip()
    if not content:
        await message.channel.send("명령어가 비어 있습니다. t!help 를 확인해 주세요.")
        return

    parts = content.split(maxsplit=1)
    command = parts[0].lower()
    payload = parts[1] if len(parts) > 1 else ""

    if command == "help":
        await message.channel.send(_help_text())
        return

    if command in ["show", "display", "dashboard", "d"]:
        section_filter, filter_tag = _parse_show_payload(payload)
        await message.channel.send(_build_dashboard_text(filter_tag, section_filter))
        return

    if command in ["bill", "b"]:
        target_name, error_message = _resolve_bill_user_name(message, payload)
        if error_message is not None:
            await message.channel.send(error_message)
            return

        await message.channel.send(_build_bill_text(target_name))
        return

    if command in ["tag", "t"]:
        tag_name, member_amounts = _parse_tag_command(message, payload)
        if tag_name is None:
            await message.channel.send("형식 오류: t!tag 고깃집: @ABC 15600원, @BCD 7800원")
            return

        _upsert_accounting_tag(tag_name, member_amounts)
        total_amount = sum(member_amounts.values())
        await message.channel.send(
            f"회계 태그 저장 완료: {tag_name} | 인원 {len(member_amounts)}명 | 총액 {total_amount:,}원"
        )
        return

    if command in ["subs", "s"]:
        tag_name, subs_data = _parse_subs_command(message, payload)
        if tag_name is None:
            await message.channel.send(
                "형식 오류: t!subs 넷플릭스 | @ABC, @BCD | 7500원 | 매월 | 2026-02-01"
            )
            return

        _upsert_subs_tag(tag_name, subs_data)
        members = subs_data["members"]
        one_fee = next(iter(members.values())) if members else 0
        await message.channel.send(
            f"구독 태그 저장 완료: {tag_name} | 인원 {len(members)}명 | 1인 {one_fee:,}원 | 주기 {subs_data['cycle_label']} | 시작 {subs_data['start_date']}"
        )
        return

    if command in ["pay", "p"]:
        tag_name = payload.split()[0] if payload.strip() else ""
        if not tag_name:
            await message.channel.send("형식 오류: t!pay 고깃집 또는 t!p 넷플릭스 from @ABC")
            return

        payer_name = _find_payer_name(message)

        accounting_entry = _find_tag(Accounting_List, tag_name)
        if accounting_entry is not None:
            if payer_name not in accounting_entry:
                await message.channel.send(f"{payer_name}님은 '{tag_name}' 회계 대상이 아닙니다.")
                return
            Accounting_Paid.setdefault(tag_name, set()).add(payer_name)
            paid_count = len(Accounting_Paid.get(tag_name, set()))
            total_count = len(accounting_entry)
            await message.channel.send(
                f"회계 결제 반영: {tag_name} | 결제자 {payer_name} | ({paid_count}/{total_count} 완료)"
            )
            return

        subs_entry = _find_tag(Subscribing_List, tag_name)
        if subs_entry is not None:
            members = subs_entry["members"]
            if payer_name not in members:
                await message.channel.send(f"{payer_name}님은 '{tag_name}' 구독 대상이 아닙니다.")
                return

            start_date = _parse_date(subs_entry["start_date"])
            cycle_days = subs_entry["cycle_days"]
            if start_date is None:
                await message.channel.send(f"'{tag_name}' 구독 시작일 데이터가 올바르지 않습니다.")
                return

            period_key = _current_subs_period_key(start_date, cycle_days)
            if period_key is None:
                await message.channel.send(f"'{tag_name}'는 아직 첫 정산 시작일 전입니다.")
                return

            Subscribing_Paid.setdefault(tag_name, {}).setdefault(period_key, set()).add(payer_name)
            paid_count = len(Subscribing_Paid.get(tag_name, {}).get(period_key, set()))
            total_count = len(members)
            await message.channel.send(
                f"구독 결제 반영: {tag_name} | 회차 시작 {period_key} | 결제자 {payer_name} | ({paid_count}/{total_count} 완료)"
            )
            return

        await message.channel.send(f"'{tag_name}' 태그를 찾지 못했습니다. 먼저 t!tag 또는 t!subs 로 등록해 주세요.")
        return

    # 지원하지 않는 명령어 처리
    await message.channel.send("알 수 없는 명령어입니다. t!help 를 확인하세요.")


client.run(token)
