from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
import json
import logging
import os
from pathlib import Path
import re
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

log = logging.getLogger("doculens.llm")
# Some providers (Groq via Cloudflare) reject urllib's default User-Agent with HTTP 403.
USER_AGENT = "DocuLens/1.0"

FIELDS = ("number", "date", "supplier", "customer", "subtotal", "tax", "total", "currency", "discount", "shipping")
MONEY = {"subtotal", "tax", "total", "discount", "shipping", "quantity", "unit_price", "amount"}
ALIASES = {
    "number": (r"(?:tax\s*)?invoice\s*(?:no\.?|number|#|id|ref(?:erence)?)|receipt\s*(?:no\.?|number|#|id)"
               r"|bill\s*(?:no\.?|number|#)|invoice$|receipt$"),
    "date": r"(?:invoice\s*|receipt\s*|bill\s*|issue\s*)?date(?:\s*of\s*issue)?|dated|issued(?:\s*on)?",
    "supplier": r"supplier(?:\s*name)?|vendor(?:\s*name)?|seller|from|merchant|sold\s*by|issued\s*by",
    "customer": (r"customer(?:\s*name)?|bill(?:ed)?\s*to(?:\s*address)?|invoice\s*to|sold\s*to|buyer|client"
                 r"|attn\.?|attention"),
    "subtotal": r"sub[\s-]*total|net\s*(?:amount|total)?|total\s*before\s*tax|before\s*tax",
    "tax": r"(?:tax|vat|gst|sales\s*tax)(?:\s*\(?\s*\d+(?:[.,]\d+)?\s*%\s*\)?)?(?:\s*amount)?",
    "total": (r"(?:grand\s*|invoice\s*)?total(?:\s*amount)?(?:\s*due)?|amount\s*(?:due|paid|payable)"
              r"|balance\s*due|total\s*payable|total\s*for\s*this\s*invoice"),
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
    if key == "number":
        value = value.lstrip("#:").strip()
    if not value or len(value) > 500 or value.casefold() in {"null", "none", "n/a", "unknown", "-", "—"}:
        return None
    if key == "date":
        value = re.sub(r"\s+,", ",", value)
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}T[\d:.]+", value):
            value = value[:10]
        for pattern in ("%Y-%m-%d", "%Y/%m/%d", "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y", "%b %d %Y",
                        "%d-%b-%Y", "%d.%m.%Y"):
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
    return dict.fromkeys(FIELDS) | {"line_items": [], "evidence": {}, "confidence": {}, "flags": [], "extractor": "rules"}


# Headings that look like labels but never introduce a value on the next line.
BARE_HEADINGS = {"invoice", "receipt", "tax invoice"}
# Labels that only count on a line of their own, such as "To:" above the customer.
STACKED_ONLY = {"to": "customer"}
COLUMN_GAP = re.compile(r"\s{3,}|\t+")
# PDF text sometimes glues an amount to the next label: "$4.11ATTN: iViveLabs Limited".
GLUED_LABEL = re.compile(r"(?<=\d)(?=[A-Z][A-Za-z .]{1,30}:\s)")


def stacked_label(line):
    """Return the field for a line that is only a label, such as 'Bill To' above the customer name."""
    text = line.strip().rstrip(":").strip()
    if not text or text.casefold() in BARE_HEADINGS or len(text) > 40:
        return None
    key = key_for(text) or STACKED_ONLY.get(text.casefold())
    return key if key in FIELDS else None  # column headings like "Description" are not invoice fields


def columns(text):
    return [piece.strip() for part in COLUMN_GAP.split(text.strip())
            for piece in GLUED_LABEL.split(part) if piece.strip()]


def segments(lines):
    """Split side-by-side PDF columns ("Supplier ...      Order Number 123") into separate lines.

    Yields (unit, text, columns left on the same source line, source line index). Table headers and rows with the
    header's column count keep their spacing so the table parser still sees them whole. A row of labels over a row of values
    ("Invoice Date:   Due Date:" above "03/20/2023   04/04/2023") is paired column by column.
    """
    lines = list(lines)
    table_width, skip = None, set()
    for index, (unit, line) in enumerate(lines):
        if index in skip:
            continue
        text = line.strip()
        if TABLE_HEADER.search(text):
            table_width = len(columns(text))
            yield unit, line, 0, index
            continue
        if not (COLUMN_GAP.search(text) or GLUED_LABEL.search(text)) or LINE.match(text):
            yield unit, line, 0, index
            continue
        parts = columns(text)
        if table_width and len(parts) == table_width:
            yield unit, line, 0, index
            continue
        if len(parts) > 1 and all(part.endswith(":") for part in parts):
            following = next((j for j in range(index + 1, min(index + 4, len(lines))) if lines[j][1].strip()), None)
            values = columns(lines[following][1]) if following is not None and lines[following][0] == unit else []
            if len(values) == len(parts) and not any(value.endswith(":") for value in values):
                for label, value in zip(parts, values):
                    yield unit, f"{label} {value}", 0, index
                skip.add(following)
                continue
        for position, part in enumerate(parts):
            yield unit, part, len(parts) - position - 1, index


def labelled(lines):
    """Yield (unit, line, field, raw value), pairing a label-only line with the value on the next line."""
    for unit, line, key, raw, _ in labelled_lines(lines):
        yield unit, line, key, raw


def labelled_lines(lines):
    """labelled(), plus the index of the source line each piece came from."""
    pending = None
    for unit, line, left, index in segments(lines):
        if not line.strip():
            yield unit, line, None, None, index  # OCR often leaves blank lines between a label and its value.
            continue
        whole_label = stacked_label(line)
        # "Date of Issue" or "Total Due" alone is a label; its value is on the next line.
        key, raw = (None, None) if whole_label else extract_label(line)
        if key is None and pending and not whole_label and not TABLE_HEADER.search(line) and not looks_like_label(line):
            key, raw = pending, line.strip()
            pending = None
        elif key in MONEY and money(raw) is None and left == 1:
            # "Tax 15% on $ 112.90      $ 16.94": the amount is the one column after the label.
            # The label text still goes out so its currency ("Total EUR") is seen.
            yield unit, line, key, raw, index
            pending = key
            continue
        else:
            pending = whole_label if key is None else None
        yield unit, line, key, raw, index


def looks_like_label(value):
    text = value.strip()
    return text.endswith(":") or key_for(text.rstrip(":").strip()) is not None


def extract_label(line):
    match = TEXT_LABEL.match(line)
    if match:
        key = key_for(match["label"])
        if key and not looks_like_label(match["value"]):
            return key, match["value"]
    match = BARE_NUMBER.match(line)
    if match:
        return "number", match[1]
    return None, None


def page_groups(sources):
    """Split the source into one group of original lines per invoice number.

    Groups hold whole source lines, not column pieces, so from_lines sees each line's layout.
    """
    lines = [(source["unit"], line) for source in sources if source["content"].strip()
             for line in source["content"].splitlines()]
    start, number = 0, None
    for _, _, key, value, index in labelled_lines(lines):
        if key != "number":
            continue
        value = clean(key, value)
        if number and value and number.casefold() != value.casefold():
            cut = index
            # Blank lines, headings and a label-only "Invoice No." line belong to the next invoice.
            while cut > start and (not lines[cut - 1][1].strip()
                                   or re.fullmatch(r"\s*(invoice|tax invoice|receipt)\s*", lines[cut - 1][1], re.I)
                                   or stacked_label(lines[cut - 1][1]) == "number"):
                cut -= 1
            if cut > start:
                yield lines[start:cut]
                start = cut
        number = value or number
    if start < len(lines):
        yield lines[start:]


ITEM_KEYS = ("description", "quantity", "unit_price", "amount")


def table_columns(line):
    """Map each table heading to an item field; a "Total" column is the line amount when none is named."""
    cells = columns(line)
    header = [next((name for name in ITEM_KEYS if LABELS[name].fullmatch(cell)), None) for cell in cells]
    if "amount" not in header:
        totals = [index for index, cell in enumerate(cells) if header[index] is None and LABELS["total"].fullmatch(cell)]
        if totals:
            header[totals[-1]] = "amount"
    return header


def summary_row(description):
    """'Total   1   278.61 ...' under a table is a summary, not an item."""
    first = columns(description)[0] if description and description.strip() else ""
    return key_for(first.rstrip(":")) in FIELDS


def column_item(header, line):
    """Read a table row by the header's columns, for tables with extra columns or units ("1.00 kg")."""
    cells = columns(line)
    if not header or len(cells) != len(header):
        return None
    item = dict.fromkeys(ITEM_KEYS)
    for key, cell in zip(header, cells):
        if key == "quantity":
            number = re.match(r"-?\d[\d.,]*", cell)
            item[key] = money(number[0]) if number else None
        elif key:
            item[key] = clean(key, cell)
    if summary_row(item["description"]):
        return None
    return item if item["description"] and item["amount"] is not None else None


def settle_subtotal(result, candidates):
    """Section subtotals repeat the label; keep the one that adds up to the total."""
    flag = "Conflicting subtotal values in the source"
    if flag not in result["flags"] or result["total"] is None:
        return
    extra = sum(Decimal(result[key] or 0) for key in ("tax", "shipping")) - Decimal(result["discount"] or 0)
    matches = {value: evidence for value, evidence in candidates
               if abs(Decimal(value) + extra - Decimal(result["total"])) <= Decimal("0.01")}
    if len(matches) == 1:
        (value, evidence), = matches.items()
        result["subtotal"] = value
        result["evidence"]["subtotal"] = evidence
        result["flags"] = [item for item in result["flags"] if item != flag]


WEBSITE = re.compile(r"(?i)\b(?:https?://)?(?:www\.)?([a-z0-9][a-z0-9-]{2,62})\.(?:com|net|org|io|co|biz|info|de|fr|nl|uk|in|bd|eu|us|ca|au)\b")
SHARED_DOMAINS = {"gmail", "yahoo", "hotmail", "outlook", "example", "icloud", "aol", "live", "mail", "protonmail"}


def domain_supplier(lines):
    """Supplier name printed near the top that matches the document's own website ("Azure Interior" / azure-interior.com)."""
    domains = {match[1].casefold().replace("-", "") for _, line in lines for match in WEBSITE.finditer(line)}
    domains -= SHARED_DOMAINS
    if not domains:
        return None
    top = [(unit, part) for unit, line in lines[:40] for part in columns(line)][:30]
    for unit, part in top:
        name = re.sub(r"[^a-z0-9]", "", part.casefold())
        if len(name) >= 5 and len(part) <= 60 and not re.search(r"\d", part) and name in domains:
            return part, {"unit": unit, "quote": part}
    return None


def from_lines(lines):
    lines = list(lines)
    result = invoice()
    in_table, header, subtotals = False, None, []
    for unit, line, key, raw in labelled(lines):
        if TABLE_HEADER.search(line):
            in_table = True
            header = table_columns(line)
            continue
        if in_table and (item := column_item(header, line)):  # the header's columns win when they fit
            item["evidence"] = {"unit": unit, "quote": line}
            result["line_items"].append(item)
            continue
        if in_table and (match := LINE.match(line.strip())) and not summary_row(match[1]):
            values = dict(zip(ITEM_KEYS, match.groups()))
            item = {key: clean(key, value.strip(" |")) for key, value in values.items()}
            item["evidence"] = {"unit": unit, "quote": line}
            result["line_items"].append(item)
            continue
        if key and raw is not None:
            value = clean(key, raw)
            if key == "subtotal" and value is not None:
                subtotals.append((value, {"unit": unit, "quote": line}))
            if value is not None:
                if result[key] is not None and result[key] != value:
                    result["flags"].append(f"Conflicting {key} values in the source")
                    result[key] = None
                    result["evidence"].pop(key, None)
                elif f"Conflicting {key} values in the source" not in result["flags"]:
                    result[key] = value
                    result["evidence"][key] = {"unit": unit, "quote": line}
            if key in MONEY and value is not None and not (key == "subtotal" and header and any(header)):
                in_table = False  # "Tax: 0.2%" under an item, or a section subtotal, does not end the table
            if key in MONEY and result["currency"] is None:
                explicit = re.search(r"\b(?:USD|EUR|GBP|BDT|CAD|AUD|JPY|INR|CHF|CNY|AED|SGD)\b", raw, re.I)
                symbol = next((code for char, code in {"€": "EUR", "£": "GBP", "৳": "BDT", "₹": "INR"}.items() if char in raw), None)
                if explicit or symbol:
                    result["currency"] = explicit[0].upper() if explicit else symbol
                    result["evidence"]["currency"] = {"unit": unit, "quote": line}
    settle_subtotal(result, subtotals)
    if result["supplier"] is None and (found := domain_supplier(lines)):
        result["supplier"], result["evidence"]["supplier"] = found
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
                result["confidence"].pop(key, None)
            elif result[key] is None:
                result[key] = value
                result["evidence"][key] = {"unit": source["unit"], "quote": fields[key], "cell": raw["cells"].get(key)}
                result["confidence"][key] = "medium" if raw.get("mapped_by") == "llm" else "high"
                if raw.get("mapped_by") == "llm":
                    result["evidence"][key]["mapped_by"] = "llm"
                    result["extractor"] = "rules + LLM header mapping"
        if any(values.get(key) is not None for key in ("description", "quantity", "unit_price", "amount")):
            item = {key: values.get(key) for key in ("description", "quantity", "unit_price", "amount")}
            item["evidence"] = {"unit": source["unit"], "quote": source["content"]}
            result["line_items"].append(item)
    return list(grouped.values())


class LLMError(Exception):
    pass


def ai_enabled():
    return bool(os.getenv("DOCULENS_LLM_MODEL"))


def ai_model():
    return os.getenv("DOCULENS_LLM_MODEL") or None


def prompt(name):
    return Path(__file__).with_name(name).read_text(encoding="utf-8")


def llm_json(system, content):
    """Call an OpenAI-compatible Chat Completions endpoint and return its JSON object reply.

    Retries rate limits and transient server errors with backoff, and retries once
    without response_format for providers that do not support JSON mode.
    """
    base = os.getenv("DOCULENS_LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    timeout = float(os.getenv("DOCULENS_LLM_TIMEOUT", "45"))
    body = {"model": os.environ["DOCULENS_LLM_MODEL"], "response_format": {"type": "json_object"}, "messages": [
        {"role": "system", "content": system}, {"role": "user", "content": content},
    ]}
    for attempt in range(4):
        request = Request(base + "/chat/completions", data=json.dumps(body).encode(), headers={
            "Content-Type": "application/json", "User-Agent": USER_AGENT,
            "Authorization": "Bearer " + os.getenv("DOCULENS_LLM_KEY", ""),
        })
        try:
            with urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read(2_000_000))
            text = payload["choices"][0]["message"]["content"].strip()
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
            reply = json.loads(text)
            if not isinstance(reply, dict):
                raise LLMError("The model did not return a JSON object")
            return reply
        except HTTPError as exc:
            if exc.code == 400 and "response_format" in body:
                body.pop("response_format")
                continue
            if exc.code not in {408, 409, 429, 500, 502, 503, 504} or attempt == 3:
                raise LLMError(f"LLM provider returned HTTP {exc.code}") from exc
            retry_after = exc.headers.get("Retry-After", "") if exc.headers else ""
            delay = float(retry_after) if retry_after.replace(".", "", 1).isdigit() else 2 ** attempt
            time.sleep(min(delay, 20))
        except (URLError, OSError) as exc:
            if attempt == 3:
                raise LLMError("LLM provider is unreachable") from exc
            time.sleep(2 ** attempt)
        except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
            raise LLMError("LLM returned invalid JSON") from exc
    raise LLMError("LLM provider is unavailable")


def score_confidence(result, rule_values, llm_values, ai_ran):
    """high: rules and LLM agree; medium: one extractor found it; low: they disagree."""
    confidence = {}
    for key in FIELDS:
        if result[key] is None:
            continue
        if any(flag.startswith((f"AI and source rules disagree on {key}", f"Conflicting {key} ")) for flag in result["flags"]):
            confidence[key] = "low"
        elif ai_ran and rule_values.get(key) is not None and llm_values.get(key) == result[key]:
            confidence[key] = "high"
        else:
            confidence[key] = "medium"
    result["confidence"] = confidence
    return result


def ai_extract(result, lines):
    """Ask the LLM for the same invoice and keep only values quoted verbatim from the source lines."""
    rule_values = {key: result[key] for key in FIELDS}
    if not ai_enabled() or not lines:
        return score_confidence(result, rule_values, {}, False)
    system = prompt("invoice_prompt.txt")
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
    ai_items, llm_values, ai_ran = [], {}, False

    def supported(entry):
        return isinstance(entry, dict) and isinstance(entry.get("unit"), int) and isinstance(entry.get("quote"), str) and (
            bool(entry["quote"].strip()) and any(entry["quote"] in line for line in allowed[entry["unit"]])
        )

    def grounded(key, raw, quote):
        value = clean(key, raw) if isinstance(raw, (str, int, float)) and not isinstance(raw, bool) else None
        if value is None:
            return None
        if key in MONEY:
            # Compare whole numbers only: "5.00" must not be found inside "55.00".
            tokens = re.findall(r"(?<![\d.,])[-+]?\d[\d.,]*\d|(?<![\d.,])\d", quote)
            return value if any(money(token) == value for token in tokens) else None
        # A letter must not touch the value, but a digit may ("$4.11ATTN: iViveLabs Limited").
        if re.search(r"(?<![^\W\d_])" + re.escape(str(raw).strip()) + r"(?![^\W\d_])", quote, re.I):
            return value
        if key == "date" and any(clean("date", part) == value for part in re.split(r"[:|]", quote)):
            return value
        return None

    for chunk in chunks[:25]:
        try:
            extracted = llm_json(system, json.dumps(chunk, ensure_ascii=False))
            if not isinstance(extracted.get("fields"), dict) or not isinstance(extracted.get("line_items"), list):
                raise LLMError("Invalid AI response schema")
        except LLMError as exc:
            log.warning("AI extraction failed: %s", exc)
            result["flags"].append("AI extraction unavailable or returned invalid JSON")
            break
        ai_ran = True
        result["extractor"] = "rules + LLM"
        for key in FIELDS:
            entry = extracted["fields"].get(key)
            if not supported(entry) or (value := grounded(key, entry.get("value"), entry["quote"])) is None:
                continue
            llm_values.setdefault(key, value)
            if f"Conflicting {key} values in the source" in result["flags"]:
                continue
            if result[key] is None:
                result[key] = value
                result["evidence"][key] = {"unit": entry["unit"], "quote": entry["quote"], "extractor": "llm"}
            elif result[key] != value and key in result["evidence"] and result["evidence"][key]["quote"] != entry["quote"]:
                result["flags"].append(f"AI and source rules disagree on {key}")
        for entry in extracted["line_items"]:
            if not supported(entry):
                continue
            item = {key: grounded(key, entry.get(key), entry["quote"]) for key in ("description", "quantity", "unit_price", "amount")}
            if item["description"] and item["amount"] is not None:
                item["evidence"] = {"unit": entry["unit"], "quote": entry["quote"], "extractor": "llm"}
                ai_items.append(item)
    rule_units = {item["evidence"]["unit"] for item in result["line_items"]}
    seen = set()
    for item in ai_items:
        evidence = item["evidence"]
        signature = (evidence["unit"], evidence["quote"])
        if evidence["unit"] not in rule_units and signature not in seen:
            result["line_items"].append(item)
            seen.add(signature)
    return score_confidence(result, rule_values, llm_values, ai_ran)


HEADER_FIELDS = (*FIELDS, "description", "quantity", "unit_price", "amount")


def ai_map_headers(headers):
    """Map unfamiliar spreadsheet column headings to invoice fields. Values still come from the cells."""
    if not ai_enabled():
        return None
    try:
        reply = llm_json(prompt("header_prompt.txt"), json.dumps(
            [{"column": index, "header": header} for index, header in enumerate(headers)], ensure_ascii=False))
    except LLMError as exc:
        log.warning("AI header mapping failed: %s", exc)
        return None
    columns = reply.get("columns")
    if not isinstance(columns, dict):
        return None
    mapped, used = [None] * len(headers), set()
    for index, field in columns.items():
        if not str(index).isdigit() or not 0 <= int(index) < len(headers) or field not in HEADER_FIELDS or field in used:
            continue
        if not headers[int(index)].strip():
            continue
        mapped[int(index)] = field
        used.add(field)
    return mapped if "number" in used and len(used) >= 2 else None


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
