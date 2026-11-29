"""חישובי כספים ומס לעוסק מורשה (עצמאי) - הערכה בלבד, לא תחליף לרואה חשבון.

כל השיעורים והמדרגות מגיעים מ-settings (ניתנים לעריכה במסך "כספים"), כי הם
משתנים מדי שנה. ברירות המחדל כאן הן לשנת 2026 לפי הידוע בזמן הכתיבה - יש לאמת
מול רואה החשבון.

מוסכמות:
- כל הסכומים שנרשמים (הכנסות והוצאות) הם ברוטו, כולל מע"מ, כמו שנגבו/שולמו.
- "מע"מ מוכר" בהוצאה = המע"מ שבה מקוזז ממע"מ העסקאות, וההוצאה למס הכנסה היא בלי מע"מ.
  הוצאה בלי מע"מ מוכר נכנסת למס הכנסה במלואה.
"""

DEFAULT_SETTINGS = {
    "vat_rate": 18.0,
    # מס הכנסה - מדרגות שנתיות (₪) ושיעורים (%). הסכומים הם התקרה של כל מדרגה.
    "tax_brackets": "84120:10,120720:14,193800:20,269280:31,560280:35,721560:47,0:50",
    "credit_points": 2.25,
    "credit_point_value": 2904.0,  # שווי נקודת זיכוי לשנה
    # ביטוח לאומי + בריאות לעצמאי - חודשי
    "bl_threshold": 7522.0,        # עד סכום זה - שיעור מופחת
    "bl_ceiling": 50695.0,         # הכנסה מרבית לחישוב
    "bl_reduced_ni": 4.47, "bl_reduced_health": 3.23,
    "bl_full_ni": 12.83, "bl_full_health": 5.17,
    "bl_deductible_share": 52.0,   # אחוז מדמי ביטוח לאומי (בלי בריאות) שמוכר כהוצאה למס הכנסה
}

SETTING_LABELS = {
    "vat_rate": "מע\"מ (%)",
    "tax_brackets": "מדרגות מס הכנסה שנתיות (תקרה:אחוז, 0 = מעל הכל)",
    "credit_points": "נקודות זיכוי",
    "credit_point_value": "שווי נקודת זיכוי לשנה (₪)",
    "bl_threshold": "ביטוח לאומי - תקרת שיעור מופחת לחודש (₪)",
    "bl_ceiling": "ביטוח לאומי - הכנסה מרבית לחודש (₪)",
    "bl_reduced_ni": "ביטוח לאומי מופחת (%)",
    "bl_reduced_health": "ביטוח בריאות מופחת (%)",
    "bl_full_ni": "ביטוח לאומי מלא (%)",
    "bl_full_health": "ביטוח בריאות מלא (%)",
    "bl_deductible_share": "חלק מביטוח לאומי שמוכר כהוצאה (%)",
}

EXPENSE_CATEGORIES = [
    "שכירות", "ארנונה", "חשמל", "מים", "גז", "טלפון ואינטרנט", "חומרים וצבעים",
    "מוצרים למכירה", "ציוד וכלים", "תחזוקה ותיקונים", "ניקיון", "ביטוח",
    "הנהלת חשבונות", "פרסום ושיווק", "תוכנות ומנויים", "עמלות אשראי ובנק",
    "רכב ודלק", "השתלמויות", "אחר",
]
# קטגוריות של תשלומי מס: לא נספרות כהוצאה, אלא כ"שולם" מול המס המחושב
TAX_PAYMENT_CATEGORIES = ["תשלום מע\"מ", "מקדמות מס הכנסה", "ביטוח לאומי"]
OTHER_INCOME_CATEGORIES = ["החזר", "זיכוי", "הלוואה", "הפקדה מהחשבון הפרטי", "אחר"]


def merged_settings(stored):
    out = dict(DEFAULT_SETTINGS)
    for k, v in (stored or {}).items():
        if k not in DEFAULT_SETTINGS or v in (None, ""):
            continue
        if k == "tax_brackets":
            if parse_brackets(v):
                out[k] = v
        else:
            try:
                out[k] = float(v)
            except ValueError:
                pass
    return out


def parse_brackets(text):
    """'84120:10,120720:14,0:50' -> [(84120, 10), (120720, 14), (inf, 50)]"""
    out = []
    try:
        for part in str(text).split(","):
            cap, rate = part.split(":")
            cap = float(cap)
            out.append((cap if cap > 0 else float("inf"), float(rate)))
    except ValueError:
        return []
    out.sort(key=lambda t: t[0])
    return out if out and out[-1][0] == float("inf") else []


def progressive_tax(income, brackets):
    tax, prev = 0.0, 0.0
    for cap, rate in brackets:
        if income <= prev:
            break
        tax += (min(income, cap) - prev) * rate / 100
        prev = cap
    return tax


def bituach_leumi_month(profit, s):
    """דמי ביטוח לאומי + בריאות לחודש, על רווח חודשי. מחזיר (סה"כ, חלק ביטוח לאומי)."""
    if profit <= 0:
        return 0.0, 0.0
    base = min(profit, s["bl_ceiling"])
    reduced = min(base, s["bl_threshold"])
    full = max(base - s["bl_threshold"], 0)
    ni = reduced * s["bl_reduced_ni"] / 100 + full * s["bl_full_ni"] / 100
    health = reduced * s["bl_reduced_health"] / 100 + full * s["bl_full_health"] / 100
    return ni + health, ni


def income_tax_year(taxable, s):
    """מס הכנסה שנתי על הכנסה חייבת (אחרי ניכוי ביטוח לאומי), אחרי נקודות זיכוי."""
    brackets = parse_brackets(s["tax_brackets"]) or parse_brackets(DEFAULT_SETTINGS["tax_brackets"])
    tax = progressive_tax(max(taxable, 0), brackets)
    return max(tax - s["credit_points"] * s["credit_point_value"], 0.0)


def split_vat(gross, rate):
    """ברוטו כולל מע"מ -> (נטו, מע"מ)"""
    net = gross / (1 + rate / 100)
    return net, gross - net


def fixed_applies(exp, ym):
    start = exp.get("start") or "0000-00"
    end = exp.get("end") or "9999-99"
    return start <= ym <= end


def month_numbers(ym, income_gross, expenses, other_income, s):
    """חישוב לחודש אחד.
    expenses: רשימת {"amount", "vat", "category"} שחלות על החודש (קבועות + משתנות).
    מחזיר dict עם כל השורות של החישוב."""
    rate = s["vat_rate"]
    income_net, vat_out = split_vat(income_gross, rate)

    exp_gross = exp_net = vat_in = 0.0
    tax_paid = {c: 0.0 for c in TAX_PAYMENT_CATEGORIES}
    by_cat = {}
    for e in expenses:
        amt = e["amount"]
        if e["category"] in TAX_PAYMENT_CATEGORIES:
            tax_paid[e["category"]] += amt
            continue
        if e.get("vat"):
            net, v = split_vat(amt, rate)
        else:
            net, v = amt, 0.0
        exp_gross += amt
        exp_net += net
        vat_in += v
        by_cat[e["category"] or "אחר"] = by_cat.get(e["category"] or "אחר", 0.0) + amt

    profit = income_net - exp_net
    bl_total, bl_ni = bituach_leumi_month(profit, s)
    taxable = profit - bl_ni * s["bl_deductible_share"] / 100
    # הערכה חודשית: מס שנתי על החודש כאילו כל השנה כמוהו, חלקי 12
    income_tax = income_tax_year(taxable * 12, s) / 12 if taxable > 0 else 0.0
    vat_due = vat_out - vat_in

    other_total = sum(o["amount"] for o in other_income)
    return {
        "ym": ym,
        # הכנסה ללא מס נספרת כהכנסה רגילה בסיכומים - רק לא בחישובי המס (מע"מ, ב"ל, מס הכנסה)
        "income_all_gross": income_gross + other_total,
        "income_all_net": income_net + other_total,
        "net_total": profit - bl_total - income_tax + other_total,
        "income_gross": income_gross, "income_net": income_net, "vat_out": vat_out,
        "exp_gross": exp_gross, "exp_net": exp_net, "vat_in": vat_in,
        "vat_due": vat_due, "profit": profit,
        "bl": bl_total, "bl_ni": bl_ni, "taxable": taxable, "income_tax": income_tax,
        "net_after_tax": profit - bl_total - income_tax,
        "tax_paid": tax_paid, "by_cat": by_cat,
        "other_income": sum(o["amount"] for o in other_income),
    }


def year_numbers(months, s):
    """סיכום שנתי מרשימת חודשים. מס הכנסה מחושב מחדש על הרווח השנתי (לא סכום ההערכות)."""
    keys = ["income_gross", "income_net", "vat_out", "exp_gross", "exp_net", "vat_in",
            "vat_due", "profit", "bl", "bl_ni", "other_income"]
    tot = {k: sum(m[k] for m in months) for k in keys}
    taxable = tot["profit"] - tot["bl_ni"] * s["bl_deductible_share"] / 100
    tot["taxable"] = taxable
    tot["income_tax"] = income_tax_year(taxable, s)
    tot["income_tax_monthly_sum"] = sum(m["income_tax"] for m in months)
    tot["net_after_tax"] = tot["profit"] - tot["bl"] - tot["income_tax"]
    tot["income_all_gross"] = tot["income_gross"] + tot["other_income"]
    tot["income_all_net"] = tot["income_net"] + tot["other_income"]
    tot["net_total"] = tot["net_after_tax"] + tot["other_income"]
    tot["tax_paid"] = {c: sum(m["tax_paid"][c] for m in months) for c in TAX_PAYMENT_CATEGORIES}
    by_cat = {}
    for m in months:
        for c, v in m["by_cat"].items():
            by_cat[c] = by_cat.get(c, 0.0) + v
    tot["by_cat"] = by_cat
    return tot
