from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
app = FastAPI()

# @app.get("/")
# def root():
#     return {"Hello":"World"}

# users =[]

# class User(BaseModel):
#     id: int
#     name: str
#     email: str


# @app.get("/users")
# def get_users():
#     return users
    
# @app.get("/users/{user_id}")
# def get_user(user_id: int):
#     for user in users:
#         if user.id == user_id:
#             return user
#     raise HTTPException(status_code=404, detail="User not found")

# @app.post("/users")
# def create_user(user: User):
#     users.append(user)
#     return user
    
# @app.put("/users/{user_id}")
# def update_user(user_id: int, updated_user: User):
#     for index, user in enumerate(users):
#         if user.id == user_id:
#             users[index] = updated_user
#             return updated_user
#     raise HTTPException(status_code=404, detail="User not found")

# @app.delete("/users/{user_id}")
# def delete_user(user_id: int):
#     for index, user in enumerate(users):
#         if user.id == user_id:
#             users.pop(index)
#             return {"message": "User deleted"}
#     raise HTTPException(status_code=404, detail="User not found")


from fastapi import FastAPI, UploadFile, File, HTTPException
from pydantic import BaseModel
from datetime import datetime, date
import re
import pdfplumber

from typing import Annotated

app = FastAPI()
class  Transaction(BaseModel):
    txn_date:date
    description_raw:str
    description_clean:str
    amount: float
    balance: Optional[float] = None
    category: Optional[str] = None
    sub_category: Optional[str] = None
    tags: List[str] = []
    confience: float = 0.0


class AnalysisResult(BaseModel):
    period:Dict[str,str]
    transactions_count:int
    income_profile:Dict[str,Any]
    expense_profile: Dict[str,Any]
    risk_indicators: Dict[str,Any]
    scores: Dict[str,Any]
    behaviour_summary: List[str]
    categorized_transactions: Optional[List[Transaction]]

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
    ^(?P<date>\d{2}[/-]\d{4})\s+
    (?P<desc>.+?\s+
    (?P<amount>[-]?\d[\d,.\s]*\d)\s+
    (?P<balance>\d{2}[/[-]?\d[\d,.\s]*\d)\s+*$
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





@app.post("/files/")
async def create_file(file: Annotated[bytes, File()]):
    return {"file_size": len(file)}


@app.post("/uploadfile/")
async def create_upload_file(file: UploadFile):
    return {"filename": file.filename}

