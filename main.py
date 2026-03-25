from fastapi import FastAPI, UploadFile, File, HTTPException
from pydantic import BaseModel
from datetime import datetime, date
import re
import pdfplumber
from fastapi.responses import StreamingResponse
import io
from typing import Annotated
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet
from fastapi import FastAPI, UploadFile, File, HTTPException
from pydantic import BaseModel
from typing import Any, Dict, List, Optional
from datetime import datetime, date
import pdfplumber



app = FastAPI(title="Bank Statement Analyzer (Improved)")
#app = FastAPI()

# -----------------------------
# Models
# -----------------------------
class Transaction(BaseModel):
    txn_date: date
    description_raw: str
    description_clean: str
    amount: float
    balance: Optional[float] = None
    category: Optional[str] = None
    subcategory: Optional[str] = None
    tags: List[str] = []
    confidence: float = 0.0


class AnalysisResult(BaseModel):
    period: Dict[str, str]
    transactions_count: int
    income_profile: Dict[str, Any]
    expense_profile: Dict[str, Any]
    risk_indicators: Dict[str, Any]
    scores: Dict[str, Any]
    behaviour_summary: List[str]
    categorized_transactions: Optional[List[Transaction]] = None


_CLEAN_RE = re.compile(r"[^a-z0-9\s]+")

def clean_description(s:str)-> str:
    s = (s or "").lower().strip()
    s = _CLEAN_RE.sub(" ", s)
    s = re.sub(r"\s+", " ",s).strip()
    return s

def parse_money(value:str) -> Optional[float]:
    if value is None:
        return None
    v = value.strip()
    if not v:
        return None

    v = v.replace(" ","")
    if "," in v and "." not in v:
        v = v.replace(",",".")
    else:
        v = v.replace(",","")

    try:
        return float(v)
    except ValueError:
        return None
LINE_TXN_RE = re.compile(
    r"""
    ^(?P<date>\d{2}[/-]\d{2}[/-]\d{4})\s+
    (?P<desc>.+?)\s+
    (?P<amount>-?\d[\d,.\s]*\d)\s+
    (?P<balance>-?\d[\d,.\s]*\d)\s*$
    """,
    re.VERBOSE
)
def extract_text_from_pdf(pdf_bytes:bytes)->List[str]:
    lines:List[str] = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            text = page.extract_text() or ""
            for ln in text.splitlines():
                ln = ln.strip()
                if ln:
                    lines.append(ln)
    return lines

def parse_transactions_from_lines(lines:List[str]) -> List[Transaction]:
    txns: List[Transaction] =[]

    for ln in lines:
        m = LINE_TXN_RE.match(ln)
        if not m:
            continue

        date_raw = m.group("date")
        desc_raw = m.group("desc")
        amount_raw = m.group("amount")
        balance_raw = m.group("balance")

        dt = None
        for fmt in ("%d/%m/%Y","%d-%m-%Y"):
            try:
                dt = datetime.strptime(date_raw,fmt).date()
                break
            except ValueError:
                pass 

            if dt is None:
                continue
        amount = parse_money(amount_raw)
        balance = parse_money(balance_raw)
        if amount is None:
            continue

        txns.append(Transaction(
            txn_date = dt,
            description_raw = desc_raw,
            description_clean = clean_description(desc_raw),
            amount = amount,
            balance = balance

        ))

    txns.sort(key=lambda t: t.txn_date)
    return txns


RULES = {
    "income_salary":[
        r"\bsalary\b",r"\bpayroll\b",r"\bwage\b",r"\bremuneration\b",r"\bpay\s?run\b"
    ],
    "rent":[
        r"\brent\b",r"\brental\b",r"\blandlord\b",r"\bestate\b",r"\bproperty\b"
    ],
    "utilities":[
        r"\beskom\b",r"\bmunicipality\b",r"\bwater\b",r"\belectricity\b",r"\bcity of\b",r"\brates\b"
    ],
     "airtime_data":[
        r"\bmtn\b",r"\bvodacom\b",r"\btelkom\b",r"\bcell\s?c\b",r"\bairtime\b",r"\bdata\b",r"\bbundle\b",r"\bprepaid\b"
    ],
     "gambling":[
        r"\bbetway\b",r"\bhollywoodbets\b",r"\bsportingbet\b",r"\bsupabets\b",r"\beasybet\b",r"\bbetting\b",r"\blotto\b",r"\bworld sports betting\b"
    ],
    "nsf":[
        r"\bnsf\b",r"\binsufficient\b",r"\breturned debit\b",r"\bunpaid\b"
    ]

}

def matches_any(patterns: List[str], text:str)-> bool:
    return any(re.search(p,text) for p in patterns)



def month_key(dt:date)->str:
    return f"{dt.year:04d}-{dt.year:02d}"

def group_by_month(txns:List[Transaction])-> Dict[str, List[Transaction]]:
    out: Dict[str, List[Transaction]] = {}
    for t in txns:
        out.setdefault(month_key(t.txn_date),[]).append(t)
        return out




# -----------------------------
# Helpers
# -----------------------------
_CLEAN_RE = re.compile(r"[^a-z0-9\s]+")

def clean_description(s: str) -> str:
    s = (s or "").lower().strip()
    s = _CLEAN_RE.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def parse_money(value: str) -> Optional[float]:
    if not value:
        return None
    v = value.replace(" ", "")
    if "," in v and "." not in v:
        v = v.replace(",", ".")
    else:
        v = v.replace(",", "")
    try:
        return float(v)
    except:
        return None


# -----------------------------
# PDF Extraction
# -----------------------------
def extract_lines(pdf_bytes: bytes) -> List[str]:
    lines = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            text = page.extract_text() or ""
            lines.extend([ln.strip() for ln in text.splitlines() if ln.strip()])
    return lines


# -----------------------------
# Capitec Parser
# -----------------------------
CAPITEC_TXN_RE = re.compile(
    r"""
    (?P<date>\d{2}/\d{2}/\d{4})\s+
    (?P<desc>.+?)\s+
    (?P<category>[A-Za-z &]+)\s+
    (?P<money_in>\d[\d,.]*)?\s*
    (?P<money_out>\d[\d,.]*)?\s+
    (?P<fee>\d[\d,.]*)?\s+
    (?P<balance>-?\d[\d,.]*)
    """,
    re.VERBOSE
)


def parse_capitec(lines: List[str]) -> List[Transaction]:
    txns = []

    for ln in lines:
        m = CAPITEC_TXN_RE.search(ln)
        if not m:
            continue

        dt = datetime.strptime(m.group("date"), "%d/%m/%Y").date()
        desc = m.group("desc")

        money_in = parse_money(m.group("money_in"))
        money_out = parse_money(m.group("money_out"))

        if money_in:
            amount = money_in
        elif money_out:
            amount = -abs(money_out)
        else:
            continue

        balance = parse_money(m.group("balance"))

        category = (m.group("category") or "").upper().replace(" ", "_")

        txns.append(Transaction(
            txn_date=dt,
            description_raw=desc,
            description_clean=clean_description(desc),
            amount=amount,
            balance=balance,
            category="INCOME" if amount > 0 else "EXPENSE",
            subcategory=category,
            confidence=0.95
        ))

    txns.sort(key=lambda t: t.txn_date)
    return txns


# -----------------------------
# Summary Extraction
# -----------------------------
def extract_summary(lines: List[str]) -> Dict[str, float]:
    out = {}
    for ln in lines:
        if "Salary" in ln:
            out["salary"] = parse_money(ln.split()[-1])
        elif "Cash Deposit" in ln:
            out["cash_deposit"] = parse_money(ln.split()[-1])
    return out


def extract_fees(lines: List[str]) -> float:
    total = 0.0
    for ln in lines:
        if "Fee" in ln:
            val = parse_money(ln.split()[-1])
            if val:
                total += abs(val)
    return total


# -----------------------------
# Analysis
# -----------------------------
def detect_income(txns: List[Transaction]) -> Dict[str, Any]:
    income = [t.amount for t in txns if t.amount > 0]
    return {
        "total_income": round(sum(income), 2),
        "income_txn_count": len(income)
    }


def expense_breakdown(txns: List[Transaction]) -> Dict[str, float]:
    out = {}
    for t in txns:
        if t.amount < 0:
            out[t.subcategory] = out.get(t.subcategory, 0) + abs(t.amount)
    return {k: round(v, 2) for k, v in out.items()}


def behaviour(txns: List[Transaction], fees: float) -> List[str]:
    s = []

    income = sum(t.amount for t in txns if t.amount > 0)
    expense = -sum(t.amount for t in txns if t.amount < 0)

    if expense > income:
        s.append("Spending exceeds income.")

    if income and fees / income > 0.05:
        s.append("High banking fees relative to income.")

    cash = sum(abs(t.amount) for t in txns if t.subcategory == "CASH_WITHDRAWAL")
    if expense and cash / expense > 0.5:
        s.append("Heavy reliance on cash withdrawals.")

    return s


# -----------------------------
# PDF Report Generator
# -----------------------------



# def generate_pdf_report(result: AnalysisResult, file_path: str):
#     doc = SimpleDocTemplate(file_path)
#     styles = getSampleStyleSheet()
#     elements = []

#     elements.append(Paragraph("Bank Statement Credit Report", styles['Title']))
#     elements.append(Spacer(1, 12))

#     # Period
#     elements.append(Paragraph(f"Period: {result.period['from']} to {result.period['to']}", styles['Normal']))
#     elements.append(Spacer(1, 12))

#     # Income
#     elements.append(Paragraph("Income Profile", styles['Heading2']))
#     for k, v in result.income_profile.items():
#         elements.append(Paragraph(f"{k}: {v}", styles['Normal']))

#     elements.append(Spacer(1, 12))

#     # Expenses
#     elements.append(Paragraph("Expense Breakdown", styles['Heading2']))
#     exp_data = [["Category", "Amount"]]
#     for k, v in result.expense_profile.get("by_subcategory", {}).items():
#         exp_data.append([k, f"R{v}"])

#     table = Table(exp_data)
#     table.setStyle(TableStyle([
#         ('BACKGROUND', (0, 0), (-1, 0), colors.grey),
#         ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
#         ('GRID', (0, 0), (-1, -1), 1, colors.black)
#     ]))
#     elements.append(table)

#     elements.append(Spacer(1, 12))

#     # Risk
#     elements.append(Paragraph("Risk Indicators", styles['Heading2']))
#     for k, v in result.risk_indicators.items():
#         elements.append(Paragraph(f"{k}: {v}", styles['Normal']))

#     elements.append(Spacer(1, 12))

#     # Behaviour
#     elements.append(Paragraph("Behaviour Summary", styles['Heading2']))
#     for item in result.behaviour_summary:
#         elements.append(Paragraph(f"- {item}", styles['Normal']))

#     doc.build(elements)


def generate_pdf_report(result: AnalysisResult, file_obj):
    doc = SimpleDocTemplate(file_obj)

# -----------------------------
# Endpoint
# -----------------------------

@app.post("/analyze")
async def analyze(file: UploadFile = File(...),include_transactions: bool = False,download_pdf: bool = True):
    # -----------------------------
    # Validate file
    # -----------------------------
    if file.content_type != "application/pdf":
        raise HTTPException(status_code=400, detail="Upload a PDF file")

    pdf_bytes = await file.read()

    # -----------------------------
    # Extract & parse
    # -----------------------------
    lines = extract_lines(pdf_bytes)
    txns = parse_capitec(lines)

    if not txns:
        raise HTTPException(status_code=422, detail="Could not parse transactions")

    # -----------------------------
    # Analysis
    # -----------------------------
    fees = extract_fees(lines)

    period = {
        "from": txns[0].txn_date.isoformat(),
        "to": txns[-1].txn_date.isoformat()
    }

    income_profile = detect_income(txns)
    expense_profile = {"by_subcategory": expense_breakdown(txns)}
    behaviour_summary = behaviour(txns, fees)

    # -----------------------------
    # Simple scoring model
    # -----------------------------
    score = 100

    if fees > 1000:
        score -= 10

    if any("Spending exceeds income" in b for b in behaviour_summary):
        score -= 30

    score = max(score, 0)

    if score >= 75:
        risk_level = "LOW"
    elif score >= 50:
        risk_level = "MEDIUM"
    else:
        risk_level = "HIGH"

    # -----------------------------
    # Build result
    # -----------------------------
    result = AnalysisResult(
        period=period,
        transactions_count=len(txns),
        income_profile=income_profile,
        expense_profile=expense_profile,
        risk_indicators={
            "total_fees": fees,
            "risk_level": risk_level
        },
        scores={
            "credit_score": score
        },
        behaviour_summary=behaviour_summary,
        categorized_transactions=txns if include_transactions else None
    )

    # -----------------------------
    # Return PDF if requested
    # -----------------------------
    if download_pdf:
        buffer = io.BytesIO()
        generate_pdf_report(result, buffer)
        buffer.seek(0)

        return StreamingResponse(buffer,media_type="application/pdf",
            headers={"Content-Disposition": "attachment; filename=credit_report.pdf"})

    # -----------------------------
    # Default: return JSON
    # -----------------------------
    return result
# @app.post("/analyze", response_model=AnalysisResult)
# async def analyze(file: UploadFile = File(...), include_transactions: bool = False):
#     if file.content_type != "application/pdf":
#         raise HTTPException(400, "Upload a PDF")

#     pdf_bytes = await file.read()
#     lines = extract_lines(pdf_bytes)

#     txns = parse_capitec(lines)

#     if not txns:
#         raise HTTPException(422, "Could not parse transactions")

#     summary = extract_summary(lines)
#     fees = extract_fees(lines)

#     period = {
#         "from": txns[0].txn_date.isoformat(),
#         "to": txns[-1].txn_date.isoformat()
#     }

#     result = AnalysisResult(
#         period=period,
#         transactions_count=len(txns),
#         income_profile=detect_income(txns),
#         expense_profile={"by_subcategory": expense_breakdown(txns)},
#         risk_indicators={"total_fees": fees},
#         scores={},
#         behaviour_summary=behaviour(txns, fees),
#         categorized_transactions=txns if include_transactions else None
#     )

#     # Generate PDF
#     file_path = "/mnt/data/credit_report.pdf"
#     generate_pdf_report(result, file_path)

#     return result


# @app.post("/analyze")
#  async def analyze( file: UploadFile = File(...),
#     include_transactions: bool = False,
#     download_pdf: bool = False):
#     if file.content_type != "application/pdf":
#         raise HTTPException(400, "Upload a PDF")

#     pdf_bytes = await file.read()
#     lines = extract_lines(pdf_bytes)

#     txns = parse_capitec(lines)

#     if not txns:
#         raise HTTPException(422, "Could not parse transactions")

#     summary = extract_summary(lines)
#     fees = extract_fees(lines)

#     period = {
#         "from": txns[0].txn_date.isoformat(),
#         "to": txns[-1].txn_date.isoformat()
#     }

#     result = AnalysisResult(
#         period=period,
#         transactions_count=len(txns),
#         income_profile=detect_income(txns),
#         expense_profile={"by_subcategory": expense_breakdown(txns)},
#         risk_indicators={"total_fees": fees},
#         scores={},
#         behaviour_summary=behaviour(txns, fees),
#         categorized_transactions=txns if include_transactions else None
#     )

#     #  Generate PDF in memory
#     buffer = io.BytesIO()
#     generate_pdf_report(result, buffer)
#     buffer.seek(0)

#     return StreamingResponse(
#         buffer,
#         media_type="application/pdf",
#         headers={"Content-Disposition": "attachment; filename=credit_report.pdf"}
#     )
# @app.post("/files/")
# async def create_file(file: Annotated[bytes, File()]):
#     return {"file_size": len(file)}


# @app.post("/uploadfile/")
# async def create_upload_file(file: UploadFile):
#     return {"filename": file.filename}

