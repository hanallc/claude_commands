"""Group the saved AWS bill amounts for Builds History."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
import re
from typing import Literal, NotRequired, TypedDict

from scripts.aws_target import config, ledger
from scripts.buildlog import aws_costs
from scripts.lib import conf
from scripts.build_targets.target_config import ssh_target_state_directory

type BillPartKind = Literal["machine", "route", "charge"]


class BillCategoryPart(TypedDict):
    name: str
    location: str
    amount_usd: str


class BillCategory(TypedDict):
    usage: NotRequired[str]
    amount_usd: str
    name: str
    detail: BillPartKind
    parts: list[BillCategoryPart]


class BilledCategoryDay(TypedDict):
    state: Literal["billed", "final"]
    amount_usd: str
    categories: list[BillCategory]


@dataclass(frozen=True)
class BillCategoryRule:
    name: str
    usage: re.Pattern[str]
    detail: BillPartKind = "charge"


BILL_CATEGORIES = (
    BillCategoryRule("Machines", re.compile(r"^(?:SpotUsage|BoxUsage):", re.I), "machine"),
    BillCategoryRule("Disks", re.compile(r"^EBS:", re.I)),
    BillCategoryRule("S3 requests", re.compile(r"^(?:Requests-(?:Tier|S3)|S3.*Requests)", re.I)),
    BillCategoryRule("IPv4 addresses", re.compile(r"^PublicIPv4:", re.I)),
    BillCategoryRule("Data transfer", re.compile(r"DataTransfer|DataXfer|AWS-(?:Out|In)-Bytes|Regional-Bytes", re.I),
                     "route"),
    BillCategoryRule("AWS API requests", re.compile(r"APIRequests?$", re.I)),
    BillCategoryRule("S3 storage", re.compile(r"^(?:TimedStorage-|S3.*Storage)", re.I)),
    BillCategoryRule("KMS requests", re.compile(r"^KMS-Requests", re.I)),
)
REGIONS_BY_CODE = {code: region for region, codes in ledger.REGION_USAGE_PREFIXES.items() for code in codes}
REGION_CODE = re.compile(r"[A-Z]{2,4}\d+")
REGION_NAME_PREFIX = re.compile(r"([a-z]{2}(?:-[a-z]+)+-\d+)-(.+)")
SERVICE_PREFIX = re.compile(r"((?:Amazon|AWS)[A-Za-z0-9]+)-")


def usage_location(usage: str) -> tuple[str, str]:
    # Some services, such as KMS, start with the full region name.
    named = REGION_NAME_PREFIX.fullmatch(usage)
    if named:
        return named[1], named[2]
    code, dash, name = usage.partition("-")
    if dash and (code in REGIONS_BY_CODE or REGION_CODE.fullmatch(code)):
        return REGIONS_BY_CODE.get(code, code), name
    return REGIONS_BY_CODE[""], usage


def transfer_route(region: str, usage: str) -> tuple[str, str]:
    match = re.fullmatch(r"([A-Z]{2,4}\d*)-AWS-(In|Out)-Bytes", usage)
    if match:
        code, direction = match.groups()
        endpoint = REGIONS_BY_CODE.get(code, code)
    else:
        name = usage.lower()
        direction = "In" if "-in-" in name else "Out"
        if "regional" in name:
            endpoint = region
        elif "-in-" in name or "-out-" in name:
            endpoint = "Internet"
        else:
            endpoint = usage
    return (endpoint, region) if direction == "In" else (region, endpoint)


def bill_part(usage: str) -> tuple[str, BillPartKind, str, str, str]:
    region, name = usage_location(usage)
    for rule in BILL_CATEGORIES:
        if rule.usage.search(name):
            if rule.detail == "machine":
                return rule.name, rule.detail, "", name.partition(":")[2], region
            if rule.detail == "route":
                return rule.name, rule.detail, "", *transfer_route(region, name)
            return rule.name, rule.detail, "", name, region
    service = SERVICE_PREFIX.match(name)
    if service:
        return service[1], "charge", name, name, region
    # The ledger has no separate service field. Keep each unknown charge distinct.
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|[-_:]+", " ", name).strip()
    return f"AWS service · {words.capitalize()}", "charge", name, name, region


def category_day(bill: ledger.ChargeRead) -> BilledCategoryDay:
    groups: dict[tuple[str, BillPartKind, str], dict[tuple[str, str], Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for charge in bill.usage_types:
        if charge.usd:
            category, detail, usage, name, location = bill_part(charge.usage_type)
            groups[category, detail, usage][name, location] += charge.usd
    categories: list[BillCategory] = []
    for (category, detail, usage), parts in sorted(groups.items()):
        row: BillCategory = {
            "name": category, "detail": detail, "amount_usd": format(sum(parts.values(), Decimal(0)), "f"),
            "parts": [{"name": name, "location": location, "amount_usd": format(amount, "f")}
                      for (name, location), amount in sorted(parts.items())],
        }
        if usage:
            row["usage"] = usage
        categories.append(row)
    return {"state": "billed" if bill.provisional else "final",
            "amount_usd": format(bill.actual_usd, "f"), "categories": categories}


def history_amount(amount: Decimal) -> str:
    """Keep the exact bill amount with two or more decimals. The page rounds each sum one time."""
    whole, _, fraction = format(amount, "f").partition(".")
    return f"{whole}.{fraction.ljust(2, '0')}"


class CostReport(aws_costs.AwsCosts):
    bill_days: dict[str, BilledCategoryDay]


def read_report(instant: int) -> aws_costs.AwsCosts:
    """Use the same saved bills for History and the category tables."""
    book = ledger.CostLedger(ssh_target_state_directory("aws"))
    if not book.directory.exists():
        empty = aws_costs.read_saved_costs(instant)
        if not empty["days"]:
            return empty
    configuration = conf.read(config.account_settings_path())
    try:
        settings = config.read_settings(configuration)
    except aws_costs.SPEND_READ_ERRORS:
        settings = None
    if settings is not None:
        try:
            return ledger.retry_gate_spending(lambda: build_report(
                book, instant, configuration, settings, book.report_day_inputs(settings, instant)))
        except ledger.LedgerUnavailable:
            # Read all days without the cache after a failure or two changes to the files.
            pass
    return build_report(book, instant, configuration, settings, None)


def build_report(book: ledger.CostLedger, instant: int, configuration: conf.ConfigRead,
                 settings: config.SpendingSettings | None, inputs: ledger.ReportDayInputs | None) -> CostReport:
    if inputs is not None:
        readings, estimate_days = inputs.readings, inputs.estimate_days
    else:
        try:
            # The ledger decodes the latest amount and its settlement history from the same bytes.
            reader = ledger.GateSpendingReader(book.directory)
            readings, histories = reader._read_bills()  # pyright: ignore[reportPrivateUsage]
            estimate_days = ledger.NO_ESTIMATE_DAYS
            if settings is not None:
                bills = ledger._utc_account_bill_reads(histories, instant)  # pyright: ignore[reportPrivateUsage]
                estimate_days = frozenset(history.latest.day for history in bills
                    if not ledger._bill_is_complete(history, settings, instant))  # pyright: ignore[reportPrivateUsage]
        except ledger.SpendingInputsChanged:
            # The feed keeps the last complete report until the next refresh.
            raise
        except aws_costs.SPEND_READ_ERRORS:
            readings, estimate_days = (), ledger.NO_ESTIMATE_DAYS
    try:
        state = book.read_account_evidence()
    except aws_costs.SPEND_READ_ERRORS as error:
        if inputs is not None and book.path.exists():
            raise ledger.LedgerUnavailable(str(error)) from error
        state = ledger.LedgerEvidence()
    try:
        launches, journal = book.report_launch_rows(state.charge_refresh_at, with_history=True)
    except aws_costs.SPEND_READ_ERRORS as error:
        if inputs is not None:
            raise ledger.LedgerUnavailable(str(error)) from error
        launches, journal = (), ledger.ReportDaysNeedFullRead()
    try:
        names = aws_costs.job_names()
    except aws_costs.SPEND_READ_ERRORS:
        names = {}
    try:
        home = configuration.text("region")
    except aws_costs.SPEND_READ_ERRORS:
        home = ""

    def render(evidence: ledger.LedgerEvidence, kept: Mapping[str, aws_costs.Day],
               pruned: frozenset[str]) -> list[aws_costs.Day]:
        skip = frozenset(kept)
        days = (ledger.gate_spend_days(evidence, settings, readings, instant,
                                       estimate_days=estimate_days, skip_days=skip)
                if settings and evidence.inventories else ())
        remaining = [row for row in launches if str(row.get("attempt", "")) not in pruned]
        return aws_costs.day_rows(evidence, days, readings, remaining, settings, names, home, instant,
                                  estimate_days=estimate_days, kept_days=skip)

    cached: dict[str, aws_costs.Day] | ledger.ReportDaysNeedFullRead = ledger.ReportDaysNeedFullRead()
    if inputs is not None and state.inventories:
        try:
            cached = book.kept_build_report(inputs, extra=(names, home), launches=launches, journal=journal,
                decode=aws_costs._decode_kept_day,  # pyright: ignore[reportPrivateUsage]
                day_of=lambda day: day["day"], render=render)
        except ledger.SpendingInputsChanged:
            raise
        except ledger.LedgerUnavailable:
            # Keep the bill readings for the full report. Check their versions after rendering.
            pass
    if isinstance(cached, ledger.ReportDaysNeedFullRead):
        evidence = ledger.LedgerEvidence()
        try:
            evidence = book.read_snapshot() if book.path.exists() else state
            if settings and state.inventories:
                book.price_build_report(evidence, readings, instant, journal)
            rows = render(evidence, {}, frozenset())
        except aws_costs.SPEND_READ_ERRORS as error:
            if inputs is not None:
                raise ledger.LedgerUnavailable(str(error)) from error
            rows = aws_costs.day_rows(evidence, (), readings, launches, settings, names, home, instant,
                                      estimate_days=estimate_days)
        if inputs is not None:
            book.require_current_report_inputs(inputs)
    else:
        rows = [cached[day] for day in sorted(cached, reverse=True)]
    read_at = state.charge_refresh_at
    bill_days = {bill.day: category_day(bill) for bill in readings if bill.account_bill and bill.period_end <= instant}
    for row in rows:
        bill = bill_days.get(row["day"])
        if bill is not None and row["state"] in ("billed", "final"):
            row["amount_usd"] = history_amount(Decimal(bill["amount_usd"]))
    return {**aws_costs.empty_costs(instant), "limits": aws_costs.read_limits(configuration),
            "read_at": read_at or None, "read_error": aws_costs.read_error(launches, read_at),
            "next_read_at": read_at + settings.cost_explorer_interval_seconds if read_at and settings else None,
            "kept": aws_costs.fixed_costs(state, instant), "days": rows, "bill_days": bill_days,
            "records_start": rows[-1]["day"] if rows else None,
            "price_day": next((row["day"] for row in rows if row["state"] in ("billed", "final")), None)}
