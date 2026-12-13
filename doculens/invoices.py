from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import re
from urllib.request import Request, urlopen


FIELDS = ("number", "date", "supplier", "customer", "subtotal", "tax", "total", "currency", "discount", "shipping")
MONEY = {"subtotal", "tax", "total", "discount", "shipping", "quantity", "unit_price", "amount"}
ALIASES = {
    "number": r"invoice\s*(?:no\.?|number|#|id)|receipt\s*(?:no\.?|number|#|id)|invoice$|receipt$",
    "date": r"(?:invoice\s*|receipt\s*)?date|issued(?:\s*on)?",
    "supplier": r"supplier(?:\s*name)?|vendor(?:\s*name)?|seller|from|merchant",
    "customer": r"customer(?:\s*name)?|bill(?:ed)?\s*to|buyer|client",
    "subtotal": r"sub[\s-]*total|net\s*(?:amount|total)|before\s*tax",
    "tax": r"tax(?:\s*amount)?|vat(?:\s*amount)?|gst",
    "total": r"(?:grand\s*)?total(?:\s*amount)?|amount\s*(?:due|paid)|balance\s*due",
    "currency": r"currency(?:\s*code)?",
    "discount": r"discount",
    "shipping": r"shipping|freight|delivery",
    "description": r"description|item(?:\s*description)?|product|service",
    "quantity": r"qty|quantity|units",
    "unit_price": r"unit\s*(?:price|cost)|rate|price",
    "amount": r"line\s*(?:amount|total)|amount|extended\s*price",
}
LABELS = {key: re.compile(r"^(?:" + pattern + r")$", re.I) for key, pattern in ALIASES.items()}
TEXT_LABEL = re.compile(
    r"^\s*(?P<label>" + "|".join("(?:%s)" % ALIASES[key] for key in FIELDS)
    + r")\s*(?:[:=]\s*|\s+)(?P<value>.+?)\s*$", re.I,
)
BARE_NUMBER = re.compile(r"^\s*(?:invoice|receipt)\s*[:#]?\s+([A-Z]*[-/]?\d[\w/-]*)\s*$", re.I)
LINE = re.compile(
    r"^(.+?)\s+(?:\|\s*)?(-?\d+(?:[.,]\d+)?)\s+(?:\|\s*)?"
    r"([$€£]?\s*-?\d[\d.,]*)\s+(?:\|\s*)?([$€£]?\s*-?\d[\d.,]*)$"
)
TABLE_HEADER = re.compile(r"(?:description|item|product|service).*(?:qty|quantity|units).*(?:price|rate|amount)", re.I)
CONCEPTS = {
    "conceptsupplier": "supplier vendor seller merchant provider contractor",
    "conceptcustomer": "customer buyer client purchaser",
    "conceptinvoice": "invoice bill receipt billing payable",
    "conceptshipping": "shipping freight delivery transport logistics courier postage",
    "concepttax": "tax vat gst levy taxation",
    "conceptsupport": "support maintenance repair upkeep servicing",
    "concepttech": "technology software digital computing computer",
    "conceptoffice": "office stationery paper supplies",
    "conceptcredit": "refund reimbursement credit return",
    "conceptsalestotal": "total payable balance owed due",
}


def concepts(text):
    words = set(re.findall(r"\w+", text.lower()))
    return " ".join(key for key, synonyms in CONCEPTS.items() if words.intersection(synonyms.split()))


def key_for(value):
    if value.casefold() in FIELDS:
        return value.casefold()
    return next((key for key, pattern in LABELS.items() if pattern.fullmatch(value.strip())), None)


def money(value):
    if value is None or isinstance(value, bool):
        return None
    text = re.sub(r"(?i)\b(?:USD|EUR|GBP|BDT|CAD|AUD|JPY|INR|CHF|CNY|AED|SGD)\b|[$€£৳₹\s]", "", str(value)).strip()
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1]
    if "," in text and "." in text:
        text = text.replace(",", "") if text.rfind(".") > text.rfind(",") else text.replace(".", "").replace(",", ".")
    elif "," in text:
        text = text.replace(",", "") if re.fullmatch(r"-?\d{1,3}(?:,\d{3})+", text) else text.replace(",", ".")
    if not re.fullmatch(r"[+-]?\d{1,16}(?:\.\d{1,8})?", text):
        return None
    try:
        return format(Decimal(text), "f")
    except InvalidOperation:
        return None


def clean(key, value):
    if value is None:
        return None
    if key in MONEY:
        return money(value)
    value = str(value).strip()
    if not value or len(value) > 500 or value.casefold() in {"null", "none", "n/a", "unknown", "-", "—"}:
        return None
    if key == "date":
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}T[\d:.]+", value):
            value = value[:10]
        for pattern in ("%Y-%m-%d", "%Y/%m/%d", "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y"):
            try:
                return datetime.strptime(value, pattern).date().isoformat()
            except ValueError:
                pass
        numeric = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})[/-](\d{4})", value)
        if numeric:
            first, second, year = map(int, numeric.groups())
            if first == second or max(first, second) > 12:
                month, day = (second, first) if first > 12 else (first, second)
                try:
                    return datetime(year, month, day).date().isoformat()
                except ValueError:
                    pass
        return None
    if key == "currency":
        return value.upper() if re.fullmatch(r"[A-Za-z]{3}", value) else None
    return value


def invoice():
    return dict.fromkeys(FIELDS) | {"line_items": [], "evidence": {}, "flags": [], "extractor": "rules"}


def extract_label(line):
    match = TEXT_LABEL.match(line)
    if match:
        key = key_for(match["label"])
        if key:
            return key, match["value"]
    match = BARE_NUMBER.match(line)
    if match:
        return "number", match[1]
    return None, None


def page_groups(sources):
    group = []
    number = None
    for source in sources:
        unit, text = source["unit"], source["content"]
        if not text.strip():
            continue
        for line in text.splitlines():
            key, value = extract_label(line)
            if key == "number":
                value = clean(key, value)
                if number and value and number.casefold() != value.casefold():
                    trailing = []
                    while group and re.fullmatch(r"\s*(invoice|tax invoice|receipt)\s*", group[-1][1], re.I):
                        trailing.insert(0, group.pop())
                    yield group
                    group = trailing
                number = value or number
            group.append((unit, line))
    if group:
        yield group


def from_lines(lines):
    result = invoice()
    in_table = False
    for unit, line in lines:
        if TABLE_HEADER.search(line):
            in_table = True
            continue
        if in_table and (match := LINE.match(line.strip())):
            values = dict(zip(("description", "quantity", "unit_price", "amount"), match.groups()))
            item = {key: clean(key, value.strip(" |")) for key, value in values.items()}
            item["evidence"] = {"unit": unit, "quote": line}
            result["line_items"].append(item)
            continue
        key, raw = extract_label(line)
        if key:
            value = clean(key, raw)
            if value is not None:
                if result[key] is not None and result[key] != value:
                    result["flags"].append(f"Conflicting {key} values in the source")
                    result[key] = None
                    result["evidence"].pop(key, None)
                elif f"Conflicting {key} values in the source" not in result["flags"]:
                    result[key] = value
                    result["evidence"][key] = {"unit": unit, "quote": line}
            if key in MONEY:
                in_table = False
            if key in MONEY and result["currency"] is None:
                explicit = re.search(r"\b(?:USD|EUR|GBP|BDT|CAD|AUD|JPY|INR|CHF|CNY|AED|SGD)\b", raw, re.I)
                symbol = next((code for char, code in {"€": "EUR", "£": "GBP", "৳": "BDT", "₹": "INR"}.items() if char in raw), None)
                if explicit or symbol:
                    result["currency"] = explicit[0].upper() if explicit else symbol
                    result["evidence"]["currency"] = {"unit": unit, "quote": line}
    return result


def from_rows(sources):
    grouped = {}
    for source in sources:
        raw = json.loads(source["payload"] or "{}")
        fields = raw.get("fields", {})
        if not fields:
            continue
        values = {key: clean(key, value) for key, value in fields.items()}
        number = values.get("number")
        supplier = values.get("supplier")
        group_key = (raw.get("sheet"), number, supplier) if number else (source["unit"],)
        result, units = grouped.setdefault(group_key, (invoice(), []))
        units.append(source["unit"])
        for key in FIELDS:
            value = values.get(key)
            flag = f"Conflicting {key} values in the source"
            if value is None or flag in result["flags"]:
                continue
            if result[key] is not None and result[key] != value:
                result["flags"].append(flag)
                result[key] = None
                result["evidence"].pop(key, None)
            elif result[key] is None:
                result[key] = value
                result["evidence"][key] = {"unit": source["unit"], "quote": fields[key], "cell": raw["cells"].get(key)}
        if any(values.get(key) is not None for key in ("description", "quantity", "unit_price", "amount")):
            item = {key: values.get(key) for key in ("description", "quantity", "unit_price", "amount")}
            item["evidence"] = {"unit": source["unit"], "quote": source["content"]}
            result["line_items"].append(item)
    return list(grouped.values())


def ai_enabled():
    return bool(os.getenv("DOCULENS_LLM_MODEL"))


def ai_extract(result, lines):
    if not ai_enabled() or not lines:
        return result
    prompt = Path(__file__).with_name("invoice_prompt.txt").read_text(encoding="utf-8")
    base = os.getenv("DOCULENS_LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    allowed = defaultdict(list)
    for unit, line in lines:
        allowed[unit].append(line)
    chunks, chunk, length = [], [], 0
    for unit, line in lines:
        line = line[:4000]
        if length + len(line) > 14_000:
            chunks.append(chunk)
            chunk, length = [], 0
        chunk.append({"unit": unit, "text": line})
        length += len(line) + 30
    if chunk:
        chunks.append(chunk)
    if len(chunks) > 25:
        result["flags"].append("Invoice exceeds the AI review limit")
    ai_items = []
    for chunk in chunks[:25]:
        body = {"model": os.environ["DOCULENS_LLM_MODEL"], "response_format": {"type": "json_object"}, "messages": [
            {"role": "system", "content": prompt}, {"role": "user", "content": json.dumps(chunk, ensure_ascii=False)},
        ]}
        try:
            request = Request(base + "/chat/completions", data=json.dumps(body).encode(), headers={
                "Content-Type": "application/json", "Authorization": "Bearer " + os.getenv("DOCULENS_LLM_KEY", ""),
            })
            with urlopen(request, timeout=35) as response:
                payload = json.loads(response.read(2_000_000))
            extracted = json.loads(payload["choices"][0]["message"]["content"])
            if not isinstance(extracted.get("fields"), dict) or not isinstance(extracted.get("line_items"), list):
                raise ValueError("Invalid AI response schema")
            result["extractor"] = "rules + LLM"
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
            result["flags"].append("AI extraction unavailable or returned invalid JSON")
            break
        def supported(entry):
            return isinstance(entry, dict) and isinstance(entry.get("unit"), int) and isinstance(entry.get("quote"), str) and (
                bool(entry["quote"].strip()) and any(entry["quote"] in line for line in allowed[entry["unit"]])
            )
        def grounded(key, raw, quote):
            value = clean(key, raw) if isinstance(raw, (str, int, float)) else None
            if value is None:
                return None
            if str(raw).strip().casefold() in quote.casefold():
                return value
            if key in MONEY and any(money(match) == value for match in re.findall(r"[-+]?\d[\d.,]*", quote)):
                return value
            return None
        for key in FIELDS:
            entry = extracted["fields"].get(key)
            if supported(entry) and (value := grounded(key, entry.get("value"), entry["quote"])) is not None:
                flag = f"Conflicting {key} values in the source"
                if flag in result["flags"]:
                    continue
                if result[key] is None:
                    result[key] = value
                    result["evidence"][key] = {"unit": entry["unit"], "quote": entry["quote"]}
                elif result[key] != value and key in result["evidence"] and result["evidence"][key]["quote"] != entry["quote"]:
                    result["flags"].append(f"AI and source rules disagree on {key}")
        for entry in extracted["line_items"]:
            if not supported(entry):
                continue
            item = {key: grounded(key, entry.get(key), entry["quote"]) for key in ("description", "quantity", "unit_price", "amount")}
            if item["description"] and item["amount"] is not None:
                item["evidence"] = {"unit": entry["unit"], "quote": entry["quote"]}
                ai_items.append(item)
    rule_units = {item["evidence"]["unit"] for item in result["line_items"]}
    seen = set()
    for item in ai_items:
        evidence = item["evidence"]
        signature = (evidence["unit"], evidence["quote"])
        if evidence["unit"] not in rule_units and signature not in seen:
            result["line_items"].append(item)
            seen.add(signature)
    return result


def identity(data):
    if not data["supplier"] or not data["number"]:
        return None
    supplier = " ".join(re.findall(r"\w+", data["supplier"].casefold()))
    number = re.sub(r"\s+", "", data["number"].casefold())
    return json.dumps([supplier, number]) if supplier and number else None


def tolerance(currency):
    return Decimal("1" if currency in {"JPY", "KRW", "VND"} else "0.001" if currency in {"KWD", "BHD", "OMR", "JOD", "TND"} else "0.01")


def validate(data, duplicate=False):
    issues = [{"code": "source_uncertainty", "message": flag} for flag in dict.fromkeys(data["flags"])]
    def add(code, message, field=None):
        issues.append({"code": code, "field": field, "message": message})
    for key in FIELDS[:8]:
        if data[key] is None:
            add("missing_field", f"{key.replace('_', ' ').title()} is missing or uncertain", key)
    if not data["line_items"]:
        add("missing_items", "No line items were found", "line_items")
    if duplicate:
        add("duplicate", "Another record has this supplier and invoice number", "number")
    decimals = {key: Decimal(data[key]) if data[key] is not None else None for key in MONEY.intersection(FIELDS)}
    limit = tolerance(data["currency"])
    subtotal, tax, total = (decimals[key] for key in ("subtotal", "tax", "total"))
    if None not in (subtotal, tax, total):
        expected = subtotal + tax + (decimals["shipping"] or Decimal(0)) - (decimals["discount"] or Decimal(0))
        if abs(expected - total) > limit:
            add("total_mismatch", f"Expected total {expected:f}, extracted {total:f}", "total")
    amounts = []
    for index, item in enumerate(data["line_items"], 1):
        qty, rate, amount = (Decimal(item[key]) if item.get(key) is not None else None for key in ("quantity", "unit_price", "amount"))
        if amount is not None:
            amounts.append(amount)
        if not item.get("description") or None in (qty, rate, amount):
            add("incomplete_item", f"Line {index} is missing a description or numeric value", "line_items")
        elif abs(qty * rate - amount) > limit:
            add("line_mismatch", f"Line {index}: quantity × unit price differs from its amount", "line_items")
    if amounts and len(amounts) == len(data["line_items"]) and subtotal is not None:
        if abs(sum(amounts) - subtotal) > limit:
            add("subtotal_mismatch", f"Line items add to {sum(amounts):f}, subtotal is {subtotal:f}", "subtotal")
    return issues


def differences(left, right):
    differences, unknown = [], []
    for field in ("date", "customer", "currency", "subtotal", "tax", "total", "discount", "shipping"):
        a, b = left[field], right[field]
        if a is None or b is None:
            if field not in {"discount", "shipping"} or a != b:
                unknown.append(field)
            continue
        equal = abs(Decimal(a) - Decimal(b)) <= tolerance(left["currency"]) if field in MONEY else a.casefold() == b.casefold()
        if not equal:
            differences.append({"field": field, "left": a, "right": b})
    def signature(item):
        return (re.sub(r"\W+", " ", (item.get("description") or "").casefold()).strip(), *(
            Decimal(item[key]) if item.get(key) is not None else None for key in ("quantity", "unit_price", "amount")
        ))
    a, b = left["line_items"], right["line_items"]
    if a and b and all(all(part is not None and part != "" for part in signature(item)) for item in a + b):
        if Counter(map(signature, a)) != Counter(map(signature, b)):
            differences.append({"field": "line_items", "left": a, "right": b})
    else:
        unknown.append("line_items")
    return differences, unknown
