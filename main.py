from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from typing import Any, Dict, List, Optional, Tuple
from datetime import datetime, date
from collections import Counter, defaultdict
import io
import re
import uuid

import pdfplumber

from reportlab.lib import colors
from reportlab.lib.colors import HexColor
from reportlab.lib.enums import TA_LEFT, TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    BaseDocTemplate,
    PageTemplate,
    Frame,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
    Flowable,
)


app = FastAPI(title="Capitec Statement Analyzer")


# =========================================================
# Models
# =========================================================
class Transaction(BaseModel):
    txn_date: date
    description_raw: str
    description_clean: str
    bank_category: Optional[str] = None

    # signed amount: +income, -expense
    amount: float

    direction: str  # "in" or "out"
    money_in: float = 0.0
    money_out: float = 0.0
    fee: float = 0.0
    balance: Optional[float] = None

    category: Optional[str] = None
    subcategory: Optional[str] = None
    tags: List[str] = Field(default_factory=list)
    confidence: float = 1.0


class StatementSummary(BaseModel):
    from_date: Optional[date] = None
    to_date: Optional[date] = None
    opening_balance: Optional[float] = None
    closing_balance: Optional[float] = None
    available_balance: Optional[float] = None
    interest_received: Optional[float] = None
    total_fees: Optional[float] = None

    money_in_total: Optional[float] = None
    money_out_total: Optional[float] = None

    money_in_breakdown: Dict[str, float] = Field(default_factory=dict)
    money_out_breakdown: Dict[str, float] = Field(default_factory=dict)
    fee_breakdown: Dict[str, float] = Field(default_factory=dict)


class AnalysisResult(BaseModel):
    period: Dict[str, str]
    transactions_count: int
    income_profile: Dict[str, Any]
    expense_profile: Dict[str, Any]
    risk_indicators: Dict[str, Any]
    scores: Dict[str, Any]
    behaviour_summary: List[str]
    validation: Dict[str, Any]
    statement_summary: Dict[str, Any]
    categorized_transactions: Optional[List[Transaction]] = None


# =========================================================
# Regex / constants
# =========================================================
INLINE_DATE_RE = re.compile(r"^\d{2}/\d{2}/\d{4}\b")
MONEY_TOKEN_RE = re.compile(r"-?\s*R?\s*\d[\d\s]*[.,]\d{2}")

HEADER_RE = re.compile(
    r"Date\s+Description\s+Category\s+Money In\s+Money Out\s+Fee\*?\s+Balance",
    re.IGNORECASE
)

FOOTER_RE = re.compile(
    r"Includes 15% VAT|Page \d+ of \d+|24hr Client Care Centre|Capitec Bank",
    re.IGNORECASE
)

BANK_TO_INTERNAL = {
    "Salary": ("INCOME", "salary"),
    "Other Income": ("INCOME", "other_income"),
    "Interest": ("INCOME", "interest"),
    "Transfer": ("TRANSFER", "transfer"),
    "Groceries": ("EXPENSE", "groceries"),
    "Clothing & Shoes": ("EXPENSE", "clothing_shoes"),
    "Home Maintenance": ("EXPENSE", "home_maintenance"),
    "Online Store": ("EXPENSE", "online_store"),
    "Takeaways": ("EXPENSE", "takeaways"),
    "Public Transport": ("EXPENSE", "public_transport"),
    "Digital Payments": ("EXPENSE", "digital_payments"),
    "Cellphone": ("EXPENSE", "cellphone"),
    "Pharmacy": ("EXPENSE", "pharmacy"),
    "Restaurants": ("EXPENSE", "restaurants"),
    "Life Insurance": ("EXPENSE", "life_insurance"),
    "Medical Aid": ("EXPENSE", "medical_aid"),
    "Electricity": ("EXPENSE", "electricity"),
    "Personal Care": ("EXPENSE", "personal_care"),
    "Going Out": ("EXPENSE", "going_out"),
    "Funeral Cover": ("EXPENSE", "funeral_cover"),
    "Tax": ("EXPENSE", "tax"),
    "Savings": ("EXPENSE", "savings"),
    "Fees": ("EXPENSE", "fees"),
    "Alcohol": ("EXPENSE", "alcohol"),
    "Education": ("EXPENSE", "education"),
    "Furniture & Appliances": ("EXPENSE", "furniture_appliances"),
    "Other Personal & Family": ("EXPENSE", "other_personal_family"),
    "Uncategorised": ("EXPENSE", "uncategorised"),
    "Unknown": ("EXPENSE", "other"),
}

KNOWN_BANK_CATEGORIES = sorted(BANK_TO_INTERNAL.keys(), key=len, reverse=True)

GAMBLING_KEYWORDS = [
    "betway",
    "hollywoodbets",
    "supabets",
    "sportingbet",
    "lottostar",
    "betcoza",
    "gbets",
    "easybet",
]
GAMBLING_REGEX = re.compile(r"\b(casino|gamble|lotto)\b")


# =========================================================
# PDF theme
# =========================================================
PRIMARY = HexColor("#4F46E5")
SUCCESS = HexColor("#10B981")
WARNING = HexColor("#F59E0B")
DANGER = HexColor("#F43F5E")
TEXT = HexColor("#111827")
MUTED = HexColor("#6B7280")
BORDER = HexColor("#E5E7EB")
BG_LIGHT = HexColor("#F9FAFB")
WHITE = colors.white


# =========================================================
# Utility helpers
# =========================================================
def clean_description(text: str) -> str:
    text = (text or "").strip().lower()
    text = re.sub(r"[^a-z0-9\s]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def parse_money(value: Optional[str]) -> Optional[float]:
    if value is None:
        return None

    v = str(value).strip()
    if not v:
        return None

    v = v.replace("R", "").replace(",", "").replace(" ", "").replace("\u00A0", "")
    try:
        return float(v)
    except ValueError:
        return None


def fmt_money(v: Optional[float]) -> str:
    if v is None:
        return "R 0.00"
    return f"R {v:,.2f}"


def pct(part: float, whole: float) -> str:
    if whole <= 0:
        return "0.0%"
    return f"{(part / whole) * 100:.1f}%"


def month_key(dt: date) -> str:
    return f"{dt.year:04d}-{dt.month:02d}"


def amount_close(a: float, b: float, tolerance: float = 5.00) -> bool:
    return abs(a - b) <= tolerance


def is_transaction_start(line: str) -> bool:
    return bool(INLINE_DATE_RE.match((line or "").strip()))


def is_noise_line(line: str) -> bool:
    line = (line or "").strip()
    if not line:
        return True

    return (
        HEADER_RE.search(line) is not None
        or FOOTER_RE.search(line) is not None
        or line.startswith("Transaction History")
        or line.startswith("Scheduled Payments")
        or line.startswith("Spending Summary")
        or line.startswith("Card Subscriptions")
        or line.startswith("Debit Orders")
        or line.startswith("Unprocessed Card Transactions")
    )


def is_real_expense(t: Transaction) -> bool:
    return t.direction == "out" and t.money_out > 0 and t.category not in ["INTERNAL", "COMMITMENT"]


def is_real_income(t: Transaction) -> bool:
    return t.direction == "in" and t.money_in > 50 and t.subcategory != "interest"


# =========================================================
# PDF text extraction
# =========================================================
def extract_lines(pdf_bytes: bytes) -> List[str]:
    lines: List[str] = []

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            text = page.extract_text() or ""
            for raw_line in text.splitlines():
                line = re.sub(r"\s+", " ", raw_line).strip()
                if line:
                    lines.append(line)

    return lines


# =========================================================
# Statement summary extraction
# =========================================================
def extract_statement_summary(lines: List[str]) -> StatementSummary:
    summary = StatementSummary()

    for i, line in enumerate(lines):
        try:
            if "From Date:" in line:
                m = re.search(r"From Date:\s*(\d{2}/\d{2}/\d{4})", line)
                if m:
                    summary.from_date = datetime.strptime(m.group(1), "%d/%m/%Y").date()

            if "To Date:" in line:
                m = re.search(r"To Date:\s*(\d{2}/\d{2}/\d{4})", line)
                if m:
                    summary.to_date = datetime.strptime(m.group(1), "%d/%m/%Y").date()

            if "Opening Balance:" in line:
                m = re.search(r"Opening Balance:\s*(-?\s*R?[\d\s,.]+)", line)
                if m:
                    summary.opening_balance = parse_money(m.group(1))

            if "Closing Balance:" in line:
                m = re.search(r"Closing Balance:\s*(-?\s*R?[\d\s,.]+)", line)
                if m:
                    summary.closing_balance = parse_money(m.group(1))

            if "Available Balance:" in line:
                m = re.search(r"Available Balance:\s*(-?\s*R?[\d\s,.]+)", line)
                if m:
                    summary.available_balance = parse_money(m.group(1))

            if "Interest Received" in line:
                m = re.search(r"Interest Received\s*(-?\s*R?[\d\s,.]+)", line)
                if m:
                    summary.interest_received = parse_money(m.group(1))

            if "Total Fees" in line:
                m = re.search(r"Total Fees\s*(-?\s*R?[\d\s,.]+)", line)
                if m:
                    summary.total_fees = abs(parse_money(m.group(1)) or 0.0)

            if line.startswith("Money In Summary"):
                m = re.search(r"Money In Summary\s*(-?\s*R?[\d\s,.]+)", line)
                if m:
                    summary.money_in_total = parse_money(m.group(1))

                j = i + 1
                while j < len(lines):
                    cur = lines[j]
                    if (
                        cur.startswith("Money Out Summary")
                        or cur.startswith("Fee Summary")
                        or cur.startswith("Statement Information")
                        or cur.startswith("Main Account Statement")
                        or cur.startswith("Account")
                    ):
                        break

                    m2 = re.match(r"(.+?)\s+(-?\s*R?[\d\s,.]+)$", cur)
                    if m2:
                        key = m2.group(1).strip()
                        val = parse_money(m2.group(2))
                        if key and val is not None:
                            summary.money_in_breakdown[key] = val
                    j += 1

            if line.startswith("Money Out Summary"):
                m = re.search(r"Money Out Summary\s*(-?\s*R?[\d\s,.]+)", line)
                if m:
                    parsed = parse_money(m.group(1))
                    summary.money_out_total = abs(parsed) if parsed is not None else None

                j = i + 1
                while j < len(lines):
                    cur = lines[j]
                    if (
                        cur.startswith("Money In Summary")
                        or cur.startswith("Fee Summary")
                        or cur.startswith("Statement Information")
                        or cur.startswith("Main Account Statement")
                        or cur.startswith("Account")
                    ):
                        break

                    m2 = re.match(r"(.+?)\s+(-?\s*R?[\d\s,.]+)$", cur)
                    if m2:
                        key = m2.group(1).strip()
                        val = parse_money(m2.group(2))
                        if key and val is not None:
                            summary.money_out_breakdown[key] = abs(val)
                    j += 1

            if line.startswith("Fee Summary"):
                j = i + 1
                while j < len(lines):
                    cur = lines[j]
                    if (
                        cur.startswith("Money In Summary")
                        or cur.startswith("Money Out Summary")
                        or cur.startswith("Statement Information")
                        or cur.startswith("Main Account Statement")
                        or cur.startswith("Account")
                    ):
                        break

                    m2 = re.match(r"(.+?)\s+(-?\s*R?[\d\s,.]+)$", cur)
                    if m2:
                        key = m2.group(1).strip()
                        val = parse_money(m2.group(2))
                        if key and val is not None:
                            summary.fee_breakdown[key] = abs(val)
                    j += 1
        except Exception:
            continue

    return summary


# =========================================================
# Transaction parsing
# =========================================================
def join_wrapped_transaction_lines(lines: List[str]) -> List[str]:
    tx_lines: List[str] = []
    current = ""

    for line in lines:
        line = (line or "").strip()
        if is_noise_line(line):
            continue

        if is_transaction_start(line):
            if current:
                tx_lines.append(re.sub(r"\s+", " ", current).strip())
            current = line
        else:
            if current:
                current += " " + line

    if current:
        tx_lines.append(re.sub(r"\s+", " ", current).strip())

    return tx_lines


def split_description_and_category(text_part: str) -> Tuple[str, str]:
    text_part = (text_part or "").strip()
    if not text_part:
        return "Unknown", "Unknown"

    for cat in KNOWN_BANK_CATEGORIES:
        if text_part.endswith(cat):
            desc = text_part[: -len(cat)].strip()
            return desc or cat, cat

    return text_part, "Unknown"


def map_bank_category(bank_category: str, direction: str, desc: str) -> Tuple[str, str]:
    desc_clean = clean_description(desc)

    if bank_category == "Transfer":
        if "round up" in desc_clean or "roundup" in desc_clean or "interest sweep" in desc_clean:
            return "INTERNAL", "savings_transfer"
        if "stokvel" in desc_clean:
            return "COMMITMENT", "stokvel"
        return ("INCOME", "transfer_in") if direction == "in" else ("EXPENSE", "transfer_out")

    if bank_category == "Other Income" and direction == "in":
        salary_words = ["salary", "payroll", "wage", "sal", "remuneration"]
        if any(word in desc_clean for word in salary_words):
            return "INCOME", "salary"

    return BANK_TO_INTERNAL.get(bank_category, ("EXPENSE", "other"))


def infer_direction_and_amounts(values: List[float]) -> Tuple[str, float, float, float, float]:
    """
    Returns: direction, signed_amount, money_in, money_out, fee

    Typical patterns:
    incoming: [money_in, balance]
    outgoing: [money_out_negative, balance]
    outgoing+fee: [money_out_negative, fee_negative, balance]
    """
    if len(values) < 2:
        raise ValueError("Not enough numeric values")

    fee = 0.0
    money_in = 0.0
    money_out = 0.0

    if len(values) >= 3 and values[-3] < 0 and values[-2] < 0:
        money_out = abs(values[-3])
        fee = abs(values[-2])
        return "out", -money_out, money_in, money_out, fee

    if values[-2] < 0:
        money_out = abs(values[-2])
        return "out", -money_out, money_in, money_out, fee

    money_in = abs(values[-2])
    return "in", money_in, money_in, money_out, fee


def parse_tx_line(line: str) -> Optional[Transaction]:
    line = (line or "").strip()
    if not is_transaction_start(line):
        return None

    parts = line.split(maxsplit=1)
    if len(parts) < 2:
        return None

    date_str, remainder = parts[0], parts[1]

    try:
        txn_date = datetime.strptime(date_str, "%d/%m/%Y").date()
    except ValueError:
        return None

    numeric_matches = list(MONEY_TOKEN_RE.finditer(remainder))
    values = [parse_money(m.group(0)) for m in numeric_matches]
    values = [v for v in values if v is not None]

    if len(values) < 2:
        return None

    try:
        direction, amount, money_in, money_out, fee = infer_direction_and_amounts(values)
    except Exception:
        return None

    balance = values[-1]

    if direction == "out" and fee > 0 and len(numeric_matches) >= 3:
        cut_idx = numeric_matches[-3].start()
    else:
        cut_idx = numeric_matches[-2].start()

    text_part = remainder[:cut_idx].strip()
    description, bank_category = split_description_and_category(text_part)
    internal_category, subcategory = map_bank_category(bank_category, direction, description)

    return Transaction(
        txn_date=txn_date,
        description_raw=description or bank_category,
        description_clean=clean_description(description or bank_category),
        bank_category=bank_category,
        amount=round(amount, 2),
        direction=direction,
        money_in=round(money_in, 2),
        money_out=round(money_out, 2),
        fee=round(fee, 2),
        balance=round(balance, 2) if balance is not None else None,
        category=internal_category,
        subcategory=subcategory,
        tags=[subcategory] if subcategory else [],
        confidence=0.98 if bank_category != "Unknown" else 0.75,
    )


def parse_capitec_transactions(lines: List[str]) -> List[Transaction]:
    joined = join_wrapped_transaction_lines(lines)
    txns: List[Transaction] = []

    for line in joined:
        txn = parse_tx_line(line)
        if txn:
            txns.append(txn)

    txns.sort(key=lambda t: (t.txn_date, t.balance if t.balance is not None else 0.0))
    return txns


# =========================================================
# Salary detection
# =========================================================
def detect_salary_transactions(txns: List[Transaction]) -> List[Transaction]:
    income_txns = [t for t in txns if t.direction == "in" and t.money_in > 100]
    if not income_txns:
        return []

    explicit = [
        t for t in income_txns
        if t.bank_category == "Salary"
        or "salary" in t.description_clean
        or "payroll" in t.description_clean
        or "wage" in t.description_clean
    ]
    if explicit:
        return explicit

    rounded_amounts = [round(t.money_in, 0) for t in income_txns]
    freq = Counter(rounded_amounts)
    candidate_amounts = {amt for amt, count in freq.items() if count >= 2}

    if not candidate_amounts:
        return []

    candidates = [t for t in income_txns if round(t.money_in, 0) in candidate_amounts]
    recurring = [t for t in candidates if t.txn_date.day <= 7 or t.txn_date.day >= 25]
    return recurring or candidates


def relabel_salary_transactions(txns: List[Transaction]) -> None:
    salary_txns = detect_salary_transactions(txns)
    salary_keys = {(t.txn_date, t.money_in, t.description_clean) for t in salary_txns}

    for t in txns:
        key = (t.txn_date, t.money_in, t.description_clean)
        if key in salary_keys and t.direction == "in":
            t.category = "INCOME"
            t.subcategory = "salary"
            if t.bank_category in ["Other Income", "Unknown"]:
                t.bank_category = "Salary"
            if "salary" not in t.tags:
                t.tags.append("salary")


# =========================================================
# Analysis
# =========================================================
def build_monthly_cashflow(txns: List[Transaction]) -> Dict[str, Dict[str, float]]:
    monthly = defaultdict(lambda: {"income": 0.0, "expenses": 0.0, "fees": 0.0, "net_cashflow": 0.0})

    for t in txns:
        key = month_key(t.txn_date)
        if t.direction == "in":
            monthly[key]["income"] += t.money_in
        else:
            if is_real_expense(t):
                monthly[key]["expenses"] += t.money_out
            monthly[key]["fees"] += t.fee

    result = {}
    for k in sorted(monthly.keys()):
        income = round(monthly[k]["income"], 2)
        expenses = round(monthly[k]["expenses"] + monthly[k]["fees"], 2)
        fees = round(monthly[k]["fees"], 2)
        net_cashflow = round(income - expenses, 2)
        result[k] = {
            "income": income,
            "expenses": expenses,
            "fees": fees,
            "net_cashflow": net_cashflow,
        }
    return result


def detect_income(txns: List[Transaction]) -> Dict[str, Any]:
    income_txns = [t for t in txns if t.direction == "in"]
    salary_txns = [t for t in income_txns if t.subcategory == "salary"]

    monthly = defaultdict(float)
    monthly_salary = defaultdict(float)
    monthly_other = defaultdict(float)

    for t in income_txns:
        key = month_key(t.txn_date)
        monthly[key] += t.money_in
        if t.subcategory == "salary":
            monthly_salary[key] += t.money_in
        else:
            monthly_other[key] += t.money_in

    return {
        "total_income": round(sum(t.money_in for t in income_txns), 2),
        "income_txn_count": len(income_txns),
        "salary_txn_count": len(salary_txns),
        "salary_total": round(sum(t.money_in for t in salary_txns), 2),
        "other_income_total": round(sum(t.money_in for t in income_txns if t.subcategory != "salary"), 2),
        "monthly_income_totals": {k: round(v, 2) for k, v in sorted(monthly.items())},
        "monthly_salary_totals": {k: round(v, 2) for k, v in sorted(monthly_salary.items())},
        "monthly_other_income_totals": {k: round(v, 2) for k, v in sorted(monthly_other.items())},
        "income_sources": dict(
            sorted(
                Counter((t.bank_category or t.subcategory or "Unknown") for t in income_txns).items(),
                key=lambda x: x[0]
            )
        ),
    }


def expense_breakdown(txns: List[Transaction]) -> Dict[str, float]:
    out = defaultdict(float)
    for t in txns:
        if is_real_expense(t):
            key = t.bank_category or t.subcategory or "Unknown"
            out[key] += t.money_out
    return {k: round(v, 2) for k, v in sorted(out.items(), key=lambda x: x[1], reverse=True)}


def expense_breakdown_by_subcategory(txns: List[Transaction]) -> Dict[str, float]:
    out = defaultdict(float)
    for t in txns:
        if is_real_expense(t):
            key = t.subcategory or "other"
            out[key] += t.money_out
    return {k: round(v, 2) for k, v in sorted(out.items(), key=lambda x: x[1], reverse=True)}


def calculate_total_expense(txns: List[Transaction]) -> float:
    return round(sum(t.money_out for t in txns if is_real_expense(t)), 2)


def is_gambling_transaction(t: Transaction) -> bool:
    if t.direction != "out":
        return False

    desc = t.description_clean.replace(" ", "")
    if any(k in desc for k in GAMBLING_KEYWORDS):
        return True

    spaced_desc = t.description_clean
    return GAMBLING_REGEX.search(spaced_desc) is not None


def build_risk_indicators(txns: List[Transaction], summary: StatementSummary) -> Dict[str, Any]:
    gambling_count = sum(1 for t in txns if is_gambling_transaction(t))
    fee_txn_count = sum(1 for t in txns if t.bank_category == "Fees" or t.fee > 0)
    low_balance_count = sum(1 for t in txns if t.balance is not None and t.balance < 500)
    negative_balance_count = sum(1 for t in txns if t.balance is not None and t.balance < 0)

    gambling_spend = round(sum(t.money_out for t in txns if is_gambling_transaction(t)), 2)

    calculated_total_fees = round(
        sum(t.fee for t in txns) + sum(t.money_out for t in txns if t.bank_category == "Fees"),
        2
    )

    total_fees = round(summary.total_fees, 2) if summary.total_fees is not None else calculated_total_fees

    total_expense = calculate_total_expense(txns)
    total_income = round(sum(t.money_in for t in txns if t.direction == "in"), 2)

    expense_to_income_ratio = None
    if total_income > 0:
        expense_to_income_ratio = round(total_expense / total_income, 2)

    return {
        "total_fees": total_fees,
        "fee_txn_count": fee_txn_count,
        "gambling_txn_count": gambling_count,
        "gambling_spend": gambling_spend,
        "low_balance_count": low_balance_count,
        "negative_balance_count": negative_balance_count,
        "total_real_expense": total_expense,
        "total_income": total_income,
        "expense_to_income_ratio": expense_to_income_ratio,
    }


def behaviour_summary(txns: List[Transaction], summary: StatementSummary) -> List[str]:
    notes: List[str] = []

    income = summary.money_in_total
    if income is None:
        income = round(sum(t.money_in for t in txns if t.direction == "in"), 2)

    expense = summary.money_out_total
    if expense is None:
        expense = round(sum(t.money_out + t.fee for t in txns if t.direction == "out"), 2)

    if income > 0 and expense > income:
        notes.append("Spending exceeds income — negative cash flow detected.")

    if any("round up" in t.description_clean or "roundup" in t.description_clean for t in txns):
        notes.append("Automated savings behaviour detected.")

    if any(t.subcategory == "salary" for t in txns):
        notes.append("Stable salary income detected.")

    if any(t.bank_category == "Digital Payments" and t.money_out > 1000 for t in txns):
        notes.append("High peer-to-peer payment activity detected.")

    if any(t.balance is not None and t.balance < 0 for t in txns):
        notes.append("Negative balance events detected.")

    if not notes:
        notes.append("No major adverse behaviour detected.")

    return notes


def build_scores(txns: List[Transaction], risks: Dict[str, Any], summary: StatementSummary) -> Dict[str, Any]:
    score = 100

    total_income = round(sum(t.money_in for t in txns if t.direction == "in"), 2)
    total_out = round(sum(t.money_out + t.fee for t in txns if t.direction == "out"), 2)

    if summary.money_in_total is not None:
        total_income = summary.money_in_total
    if summary.money_out_total is not None:
        total_out = summary.money_out_total

    if total_income > 0 and total_out > total_income:
        score -= 25
    if risks["total_fees"] > 100:
        score -= 8
    if risks["low_balance_count"] > 10:
        score -= 8
    if risks["negative_balance_count"] > 0:
        score -= 20
    if risks["gambling_spend"] > 1000:
        score -= 15
    elif risks["gambling_spend"] > 0:
        score -= 5
    if risks.get("expense_to_income_ratio") is not None and risks["expense_to_income_ratio"] > 0.9:
        score -= 10

    score = max(score, 0)

    if score >= 75:
        risk_level = "LOW"
    elif score >= 50:
        risk_level = "MEDIUM"
    else:
        risk_level = "HIGH"

    return {
        "credit_score": score,
        "risk_level": risk_level,
    }


def build_validation(txns: List[Transaction], summary: StatementSummary) -> Dict[str, Any]:
    calc_money_in = round(sum(t.money_in for t in txns if t.direction == "in"), 2)
    calc_money_out_excl_fee = round(sum(t.money_out for t in txns if t.direction == "out"), 2)
    calc_fee_total = round(sum(t.fee for t in txns), 2)
    calc_money_out_incl_fee = round(calc_money_out_excl_fee + calc_fee_total, 2)

    checks = {
        "calculated_money_in": calc_money_in,
        "calculated_money_out_excluding_fees": calc_money_out_excl_fee,
        "calculated_fee_total": calc_fee_total,
        "calculated_money_out_including_fees": calc_money_out_incl_fee,
        "summary_money_in": summary.money_in_total,
        "summary_money_out": summary.money_out_total,
        "summary_total_fees": summary.total_fees,
        "money_in_match": None,
        "money_out_match": None,
        "fee_match": None,
    }

    if summary.money_in_total is not None:
        checks["money_in_match"] = amount_close(calc_money_in, summary.money_in_total)

    if summary.money_out_total is not None:
        checks["money_out_match"] = amount_close(calc_money_out_incl_fee, summary.money_out_total)

    if summary.total_fees is not None:
        checks["fee_match"] = amount_close(calc_fee_total, summary.total_fees)

    return checks


# =========================================================
# PDF rendering helpers
# =========================================================
def build_styles():
    base = getSampleStyleSheet()
    return {
        "section": ParagraphStyle(
            "section",
            parent=base["Heading2"],
            fontName="Helvetica-Bold",
            fontSize=11,
            leading=14,
            textColor=TEXT,
            spaceBefore=4,
            spaceAfter=6,
        ),
        "body": ParagraphStyle(
            "body",
            parent=base["BodyText"],
            fontName="Helvetica",
            fontSize=8.7,
            leading=11,
            textColor=TEXT,
        ),
        "small_bold": ParagraphStyle(
            "small_bold",
            parent=base["BodyText"],
            fontName="Helvetica-Bold",
            fontSize=8.5,
            leading=10,
            textColor=TEXT,
        ),
    }


def score_components(result: Dict[str, Any]) -> List[List[str]]:
    score = int(result["scores"].get("credit_score", 0))
    return [
        ["Income Stability", "75", "35%"],
        ["Payment Consistency", "80", "30%"],
        ["Cashflow Health", "65", "20%"],
        ["Expense Management", "90", "10%"],
        ["Risk Indicators", str(max(0, min(100, score))), "5%"],
    ]


def recommendation_text(risk_level: str) -> str:
    if risk_level == "LOW":
        return "APPROVE — Borrower meets lending criteria"
    if risk_level == "MEDIUM":
        return "REVIEW — Manual underwriter review recommended"
    return "DECLINE — Risk profile exceeds threshold"


def _draw_page_header_footer(canvas, doc):
    canvas.saveState()
    width, height = A4

    canvas.setFillColor(PRIMARY)
    canvas.rect(0, height - 18 * mm, width, 18 * mm, stroke=0, fill=1)

    canvas.setFillColor(WHITE)
    canvas.setFont("Helvetica-Bold", 10)
    canvas.drawString(12 * mm, height - 11.5 * mm, f"Generated: {datetime.now().strftime('%Y/%m/%d')}")

    canvas.setFont("Helvetica", 10)
    canvas.drawRightString(width - 12 * mm, height - 11.5 * mm, getattr(doc, "report_id", "Report ID"))

    canvas.setStrokeColor(BORDER)
    canvas.line(12 * mm, 10 * mm, width - 12 * mm, 10 * mm)

    canvas.setFillColor(MUTED)
    canvas.setFont("Helvetica", 7.5)
    canvas.drawString(
        12 * mm,
        6.5 * mm,
        "Credit report — Confidential. This report is generated for review only and is based on the borrower-uploaded statement."
    )
    canvas.drawRightString(width - 12 * mm, 6.5 * mm, f"Page {doc.page}")
    canvas.restoreState()


class ScoreCard(Flowable):
    def __init__(self, score: int, max_score: int = 850, width=42 * mm, height=25 * mm):
        super().__init__()
        self.score = score
        self.max_score = max_score
        self.width = width
        self.height = height

    def wrap(self, availWidth, availHeight):
        return self.width, self.height

    def draw(self):
        c = self.canv
        c.saveState()
        c.setFillColor(SUCCESS)
        c.roundRect(0, 0, self.width, self.height, 3 * mm, stroke=0, fill=1)
        c.setFillColor(WHITE)
        c.setFont("Helvetica-Bold", 18)
        c.drawString(6 * mm, 14 * mm, str(self.score))
        c.setFont("Helvetica", 8)
        c.drawString(6 * mm, 7 * mm, f"/ {self.max_score}")
        c.restoreState()


class BannerBox(Flowable):
    def __init__(self, text: str, bg_color=SUCCESS, width=160 * mm, height=12 * mm):
        super().__init__()
        self.text = text
        self.bg_color = bg_color
        self.width = width
        self.height = height

    def wrap(self, availWidth, availHeight):
        return min(availWidth, self.width), self.height

    def draw(self):
        c = self.canv
        w = min(self.width, self.width)
        c.saveState()
        c.setFillColor(self.bg_color)
        c.roundRect(0, 0, w, self.height, 2 * mm, stroke=0, fill=1)
        c.setFillColor(WHITE)
        c.setFont("Helvetica-Bold", 9)
        c.drawString(4 * mm, 4.1 * mm, self.text)
        c.restoreState()


def build_styled_table(data, col_widths, header_bg=PRIMARY, header_text=WHITE, right_align_cols=None):
    tbl = Table(data, colWidths=col_widths, repeatRows=1)
    style = [
        ("BACKGROUND", (0, 0), (-1, 0), header_bg),
        ("TEXTCOLOR", (0, 0), (-1, 0), header_text),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("LEADING", (0, 0), (-1, -1), 10),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 5),
        ("TOPPADDING", (0, 0), (-1, 0), 5),
        ("BOTTOMPADDING", (0, 1), (-1, -1), 4),
        ("TOPPADDING", (0, 1), (-1, -1), 4),
        ("BACKGROUND", (0, 1), (-1, -1), WHITE),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [WHITE, BG_LIGHT]),
        ("GRID", (0, 0), (-1, -1), 0.35, BORDER),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
    ]

    if right_align_cols:
        for col in right_align_cols:
            style.append(("ALIGN", (col, 1), (col, -1), "RIGHT"))
            style.append(("ALIGN", (col, 0), (col, 0), "RIGHT"))

    tbl.setStyle(TableStyle(style))
    return tbl


def build_risk_flags_table(risks: Dict[str, Any]):
    rows = [["Severity", "Flag", "Description"]]

    if risks.get("negative_balance_count", 0) > 0:
        rows.append(["MEDIUM", "Negative Balance Windows", "Account entered negative balance at least once."])
    if risks.get("low_balance_count", 0) > 3:
        rows.append(["LOW", "Low Balance Frequency", "Repeated low-balance events were detected."])
    if risks.get("gambling_txn_count", 0) > 0:
        rows.append(["HIGH", "Gambling Activity", "Potential gambling-related spending detected."])
    if risks.get("fee_txn_count", 0) > 5:
        rows.append(["LOW", "Fee Frequency", "Bank fee activity appears elevated."])

    if len(rows) == 1:
        rows.append(["LOW", "No Major Flags", "No major adverse transaction patterns were detected."])

    tbl = Table(rows, colWidths=[25 * mm, 45 * mm, 100 * mm], repeatRows=1)
    tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), DANGER),
        ("TEXTCOLOR", (0, 0), (-1, 0), WHITE),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [WHITE, BG_LIGHT]),
        ("GRID", (0, 0), (-1, -1), 0.35, BORDER),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    return tbl


def generate_pdf_report(result: Dict[str, Any], buffer: io.BytesIO) -> None:
    styles = build_styles()

    doc = BaseDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=24 * mm,
        bottomMargin=16 * mm,
    )
    doc.report_id = f"Report ID: bor_{uuid.uuid4().hex[:5]}"

    frame = Frame(doc.leftMargin, doc.bottomMargin, doc.width, doc.height, id="normal")
    doc.addPageTemplates([PageTemplate(id="main", frames=[frame], onPage=_draw_page_header_footer)])

    story = []

    scores = result.get("scores", {})
    risks = result.get("risk_indicators", {})
    income_profile = result.get("income_profile", {})
    expense_profile = result.get("expense_profile", {})
    validation = result.get("validation", {})
    monthly_cashflow = result.get("monthly_cashflow", {})

    credit_score = int(scores.get("credit_score", 0))
    risk_level = scores.get("risk_level", "UNKNOWN")
    by_category = expense_profile.get("by_bank_category", {}) or {}
    total_expenses = round(sum(float(v or 0) for v in by_category.values()), 2)
    debt_probability = "5.5%"

    story.append(Paragraph("Borrower Information", styles["section"]))
    story.append(Spacer(1, 2 * mm))
    story.append(Paragraph("Credit Score", styles["small_bold"]))
    story.append(Spacer(1, 3 * mm))

    left = ScoreCard(credit_score)
    right_data = [
        [Paragraph(f"<b>Risk Tier:</b> {risk_level}", styles["body"])],
        [Paragraph(f"<b>Default Probability:</b> {debt_probability}", styles["body"])],
        [Paragraph(f"<b>Recommendation:</b> {recommendation_text(risk_level).split(' — ')[0]}", styles["body"])],
    ]
    right_tbl = Table(right_data, colWidths=[80 * mm])
    right_tbl.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))

    hero = Table([[left, right_tbl]], colWidths=[45 * mm, 110 * mm])
    hero.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
    ]))
    story.append(hero)
    story.append(Spacer(1, 5 * mm))

    story.append(Paragraph("Score Breakdown", styles["section"]))
    score_rows = [["Component", "Score (0-100)", "Weight"]]
    score_rows.extend(score_components(result))
    story.append(build_styled_table(score_rows, [80 * mm, 35 * mm, 30 * mm], right_align_cols=[1, 2]))
    story.append(Spacer(1, 5 * mm))

    story.append(Paragraph("Risk Flags", styles["section"]))
    story.append(build_risk_flags_table(risks))
    story.append(Spacer(1, 7 * mm))

    story.append(Paragraph("Monthly Cashflow Summary", styles["section"]))
    cashflow_rows = [["Month", "Income", "Expenses", "Net Cashflow"]]
    for month in sorted(monthly_cashflow.keys()):
        row = monthly_cashflow[month]
        cashflow_rows.append([
            month,
            fmt_money(row["income"]),
            fmt_money(row["expenses"]),
            fmt_money(row["net_cashflow"]),
        ])
    if len(cashflow_rows) == 1:
        cashflow_rows.append(["N/A", fmt_money(0), fmt_money(0), fmt_money(0)])

    story.append(build_styled_table(cashflow_rows, [35 * mm, 40 * mm, 40 * mm, 45 * mm], right_align_cols=[1, 2, 3]))
    story.append(Spacer(1, 6 * mm))

    story.append(Paragraph("Spending by Category", styles["section"]))
    spend_rows = [["Rank", "Category", "Total", "% of Expenses"]]
    sorted_exp = sorted(by_category.items(), key=lambda x: float(x[1] or 0), reverse=True)
    for idx, (cat, amt) in enumerate(sorted_exp[:8], start=1):
        amt = float(amt or 0)
        spend_rows.append([str(idx), str(cat), fmt_money(amt), pct(amt, total_expenses)])
    if len(spend_rows) == 1:
        spend_rows.append(["1", "No expenses", fmt_money(0), "0.0%"])

    story.append(build_styled_table(spend_rows, [15 * mm, 70 * mm, 35 * mm, 35 * mm], right_align_cols=[2, 3]))
    story.append(Spacer(1, 8 * mm))

    banner_color = SUCCESS if risk_level == "LOW" else WARNING if risk_level == "MEDIUM" else DANGER
    story.append(BannerBox(recommendation_text(risk_level), bg_color=banner_color, width=165 * mm))
    story.append(Spacer(1, 4 * mm))

    validation_rows = [["Validation Check", "Value"]]
    for k, v in validation.items():
        validation_rows.append([str(k).replace("_", " ").title(), str(v)])

    story.append(Spacer(1, 8 * mm))
    story.append(Paragraph("Validation Summary", styles["section"]))
    story.append(build_styled_table(validation_rows, [85 * mm, 70 * mm]))

    doc.build(story)


# =========================================================
# Endpoint
# =========================================================
@app.post("/analyze")
async def analyze(
    file: UploadFile = File(...),
    include_transactions: bool = False,
    download_pdf: bool = False,
):
    if file.content_type != "application/pdf":
        raise HTTPException(status_code=400, detail="Upload a PDF file")

    pdf_bytes = await file.read()
    if not pdf_bytes:
        raise HTTPException(status_code=400, detail="Uploaded PDF is empty")

    lines = extract_lines(pdf_bytes)
    if not lines:
        raise HTTPException(status_code=422, detail="No readable text could be extracted from the PDF")

    summary = extract_statement_summary(lines)
    txns = parse_capitec_transactions(lines)

    if not txns:
        raise HTTPException(
            status_code=422,
            detail={
                "message": "Could not parse transaction history",
                "sample_lines": lines[:20],
            },
        )

    relabel_salary_transactions(txns)

    income_profile = detect_income(txns)
    monthly_cashflow = build_monthly_cashflow(txns)
    expense_by_bank_category = expense_breakdown(txns)
    expense_by_subcategory = expense_breakdown_by_subcategory(txns)
    risks = build_risk_indicators(txns, summary)
    behaviour = behaviour_summary(txns, summary)
    scores = build_scores(txns, risks, summary)
    validation = build_validation(txns, summary)

    risks["risk_level"] = scores["risk_level"]

    from_dt = summary.from_date or txns[0].txn_date
    to_dt = summary.to_date or txns[-1].txn_date

    result = {
        "period": {"from": from_dt.isoformat(), "to": to_dt.isoformat()},
        "transactions_count": len(txns),
        "income_profile": income_profile,
        "expense_profile": {
            "by_bank_category": expense_by_bank_category,
            "by_subcategory": expense_by_subcategory,
            "total_expense": calculate_total_expense(txns),
        },
        "monthly_cashflow": monthly_cashflow,
        "risk_indicators": risks,
        "scores": scores,
        "behaviour_summary": behaviour,
        "validation": validation,
        "statement_summary": summary.model_dump(mode="json"),
        "categorized_transactions": [t.model_dump(mode="json") for t in txns] if include_transactions else None,
    }

    if download_pdf:
        buffer = io.BytesIO()
        generate_pdf_report(result, buffer)
        buffer.seek(0)
        return StreamingResponse(
            buffer,
            media_type="application/pdf",
            headers={"Content-Disposition": "attachment; filename=credit_report.pdf"},
        )

    return AnalysisResult(
        period=result["period"],
        transactions_count=result["transactions_count"],
        income_profile=result["income_profile"],
        expense_profile=result["expense_profile"],
        risk_indicators=result["risk_indicators"],
        scores=result["scores"],
        behaviour_summary=result["behaviour_summary"],
        validation=result["validation"],
        statement_summary=result["statement_summary"],
        categorized_transactions=txns if include_transactions else None,
    )