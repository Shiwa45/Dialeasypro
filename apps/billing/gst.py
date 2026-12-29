"""
GST helpers for DialSathi's own invoices: state codes and amounts in words.
"""
from decimal import ROUND_HALF_UP, Decimal

# 2-letter code (as Tenant.state stores it) → GST state code.
STATE_CODES = {
    "JK": "01", "HP": "02", "PB": "03", "CH": "04", "UK": "05", "UT": "05", "HR": "06", "DL": "07",
    "RJ": "08", "UP": "09", "BR": "10", "SK": "11", "AR": "12", "NL": "13", "MN": "14", "MZ": "15",
    "TR": "16", "ML": "17", "AS": "18", "WB": "19", "JH": "20", "OD": "21", "OR": "21", "CG": "22",
    "CT": "22", "MP": "23", "GJ": "24", "DD": "26", "DN": "26", "MH": "27", "KA": "29", "GA": "30",
    "LD": "31", "KL": "32", "TN": "33", "PY": "34", "AN": "35", "TS": "36", "TG": "36", "AP": "37",
    "LA": "38",
}

STATE_CHOICES = [
    ("01", "01 — Jammu & Kashmir"), ("02", "02 — Himachal Pradesh"), ("03", "03 — Punjab"),
    ("04", "04 — Chandigarh"), ("05", "05 — Uttarakhand"), ("06", "06 — Haryana"), ("07", "07 — Delhi"),
    ("08", "08 — Rajasthan"), ("09", "09 — Uttar Pradesh"), ("10", "10 — Bihar"), ("11", "11 — Sikkim"),
    ("12", "12 — Arunachal Pradesh"), ("13", "13 — Nagaland"), ("14", "14 — Manipur"), ("15", "15 — Mizoram"),
    ("16", "16 — Tripura"), ("17", "17 — Meghalaya"), ("18", "18 — Assam"), ("19", "19 — West Bengal"),
    ("20", "20 — Jharkhand"), ("21", "21 — Odisha"), ("22", "22 — Chhattisgarh"), ("23", "23 — Madhya Pradesh"),
    ("24", "24 — Gujarat"), ("26", "26 — Dadra & Nagar Haveli and Daman & Diu"), ("27", "27 — Maharashtra"),
    ("29", "29 — Karnataka"), ("30", "30 — Goa"), ("31", "31 — Lakshadweep"), ("32", "32 — Kerala"),
    ("33", "33 — Tamil Nadu"), ("34", "34 — Puducherry"), ("35", "35 — Andaman & Nicobar"),
    ("36", "36 — Telangana"), ("37", "37 — Andhra Pradesh"), ("38", "38 — Ladakh"), ("97", "97 — Other territory"),
]


def state_code_for(value: str) -> str:
    """'MH' or '27' or a GSTIN → '27'. '' when unknown."""
    value = (value or "").strip().upper()
    if len(value) >= 2 and value[:2].isdigit():
        return value[:2]
    return STATE_CODES.get(value, "")


def money(value) -> Decimal:
    return Decimal(value or 0).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def inr(value) -> str:
    """12345678.5 → '1,23,45,678.50' (Indian grouping)."""
    v = money(value)
    sign = "-" if v < 0 else ""
    rupees, paise = f"{abs(v):.2f}".split(".")
    if len(rupees) > 3:
        head, tail = rupees[:-3], rupees[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        rupees = ",".join(groups + [tail])
    return f"{sign}{rupees}.{paise}"


_ONES = ("", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten", "Eleven",
         "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen", "Seventeen", "Eighteen", "Nineteen")
_TENS = ("", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety")


def _two(n: int) -> str:
    return _ONES[n] if n < 20 else (_TENS[n // 10] + (" " + _ONES[n % 10] if n % 10 else ""))


def _three(n: int) -> str:
    h, r = divmod(n, 100)
    return " ".join(p for p in ((_ONES[h] + " Hundred") if h else "", _two(r) if r else "") if p)


def number_words(n: int) -> str:
    if n == 0:
        return "Zero"
    parts = []
    for size, name in ((10**7, "Crore"), (10**5, "Lakh"), (1000, "Thousand")):
        q, n = divmod(n, size)
        if q:
            parts.append(f"{number_words(q) if q >= 100 else _two(q)} {name}")
    if n:
        parts.append(_three(n))
    return " ".join(parts)


def amount_in_words(value) -> str:
    """1,234.50 → 'Rupees One Thousand Two Hundred Thirty Four and Fifty Paise Only'."""
    v = money(value)
    rupees = int(v)
    paise = int((v - rupees) * 100)
    text = f"Rupees {number_words(rupees)}"
    if paise:
        text += f" and {_two(paise)} Paise"
    return text + " Only"
