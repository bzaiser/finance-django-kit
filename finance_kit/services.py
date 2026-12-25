from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import csv
import hashlib
import io

from django.apps import apps
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from .models import AssetDepreciation, BusinessDocument, CategoryBudget, DonationReceipt, FinanceSettings, IncomingInvoice, LedgerEntry, MembershipFee, MembershipTariff

LIMIT_3_26 = Decimal("3000.00")
LIMIT_3_26A = Decimal("840.00")

DEFAULT_FINANCE_CATEGORIES = [
    ("Mitgliedsbeiträge", "ideell", "income"),
    ("Spenden & Zuwendungen", "ideell", "income"),
    ("Zuschüsse & Fördermittel", "ideell", "income"),
    ("Kurs- & Teilnahmegebühren", "zweckbetrieb", "income"),
    ("Ausstellungs- & Eintrittsgelder", "zweckbetrieb", "income"),
    ("Dozenten-Honorar", "zweckbetrieb", "expense"),
    ("Katalog- & Werkverkauf", "wirtschaftlich", "income"),
    ("Bewirtung / Catering", "wirtschaftlich", "expense"),
    ("Raummiete & Nebenkosten", "ideell", "expense"),
    ("Material, Büro & Porto", "ideell", "expense"),
    ("Zinsen & Kapitalerträge", "vermoegen", "income"),
]


def seed_finance_categories() -> int:
    if not apps.is_installed("domain_kit"):
        return 0
    try:
        from domain_kit.models import Category
        if Category.objects.filter(purpose="account").exists():
            return 0
        created = 0
        for idx, (name, sphere_code, default_type) in enumerate(DEFAULT_FINANCE_CATEGORIES, start=1):
            _, was_created = Category.objects.get_or_create(
                name=name,
                purpose="account",
                defaults={"code": sphere_code, "value": default_type, "position": idx * 10},
            )
            if was_created:
                created += 1
        return created
    except Exception:
        return 0


def get_sphere_summary(year: int | None = None) -> list[dict]:
    qs = LedgerEntry.objects.all()
    if year:
        qs = qs.filter(date__year=year)
    rows = []
    for key, label in LedgerEntry.SPHERE_CHOICES:
        sub = qs.filter(sphere=key)
        inc = sub.filter(entry_type="income").aggregate(s=Sum("amount"))["s"] or Decimal("0.00")
        exp = sub.filter(entry_type="expense").aggregate(s=Sum("amount"))["s"] or Decimal("0.00")
        rows.append({
            "key": key,
            "label": label,
            "income": inc,
            "expense": exp,
            "balance": inc - exp,
        })
    return rows


def get_allowance_monitor(year: int | None = None) -> list[dict]:
    """Sum § 3 Nr. 26 (3.000 €) and § 3 Nr. 26a (840 €) payouts per person & year."""
    target_year = year or timezone.localdate().year
    qs = (
        LedgerEntry.objects.filter(
            date__year=target_year,
            entry_type="expense",
            is_cancelled=False,
            tax_exempt_paragraph__in=["3_26", "3_26a"],
        )
        .values("person_ref", "person_name", "tax_exempt_paragraph")
        .annotate(total=Sum("amount"))
        .order_by("-total")
    )
    rows = []
    for r in qs:
        limit = LIMIT_3_26 if r["tax_exempt_paragraph"] == "3_26" else LIMIT_3_26A
        total = r["total"] or Decimal("0.00")
        pct = min(999, int((total / limit) * 100)) if limit > 0 else 0
        rows.append({
            "person_ref": r["person_ref"],
            "person_name": r["person_name"] or r["person_ref"] or "Unbekannt",
            "paragraph": "§ 3 Nr. 26 EStG" if r["tax_exempt_paragraph"] == "3_26" else "§ 3 Nr. 26a EStG",
            "total": total,
            "limit": limit,
            "remaining": max(Decimal("0.00"), limit - total),
            "pct": pct,
            "status": "danger" if total >= limit else ("warning" if pct >= 80 else "ok"),
        })
    return rows


def next_doc_number(prefix: str, model_cls, field_name: str = "doc_number") -> str:
    year = timezone.localdate().year
    base = f"{prefix}-{year}-"
    existing = model_cls.objects.filter(**{f"{field_name}__startswith": base}).count() + 1
    cand = f"{base}{existing:04d}"
    while model_cls.objects.filter(**{field_name: cand}).exists():
        existing += 1
        cand = f"{base}{existing:04d}"
    return cand


def cancel_ledger_entry(entry: LedgerEntry, user=None) -> LedgerEntry:
    """Create a GoBD-compliant counter-booking (Storno) and mark the original cancelled."""
    if entry.is_cancelled:
        return entry
    with transaction.atomic():
        entry.is_cancelled = True
        entry.save(update_fields=["is_cancelled"])
        storno = LedgerEntry.objects.create(
            date=entry.date,
            entry_type=entry.entry_type,
            sphere=entry.sphere,
            amount=-abs(entry.amount) if entry.amount > 0 else abs(entry.amount),
            tax_rate=entry.tax_rate,
            description=f"Storno zu {entry.receipt_number or entry.id}: {entry.description}"[:220],
            category_name=entry.category_name,
            receipt_number=next_doc_number("ST", LedgerEntry, "receipt_number"),
            account_ref=entry.account_ref,
            person_ref=entry.person_ref,
            person_name=entry.person_name,
            tax_exempt_paragraph=entry.tax_exempt_paragraph,
            project_ref=entry.project_ref,
            project_label=entry.project_label,
            is_cancelled=True,
            storno_of=entry,
            created_by=user,
        )
        MembershipFee.objects.filter(ledger_entry=entry).update(status="open", ledger_entry=None)
    return storno


def get_account_balances(year: int | None = None) -> list[dict]:
    if not apps.is_installed("domain_kit"):
        return []
    try:
        from domain_kit.models import AssetItem
        rows = []
        for acc in AssetItem.objects.filter(asset_type="account").order_by("title"):
            ref = f"account:{acc.id}"
            base_qs = LedgerEntry.objects.filter(account_ref=ref)
            opening = acc.quantity or Decimal("0.00")
            if year:
                prior_qs = base_qs.filter(date__year__lt=year)
                prior_inc = prior_qs.filter(entry_type="income").aggregate(s=Sum("amount"))["s"] or Decimal("0.00")
                prior_exp = prior_qs.filter(entry_type="expense").aggregate(s=Sum("amount"))["s"] or Decimal("0.00")
                opening = opening + prior_inc - prior_exp
                qs = base_qs.filter(date__year=year)
            else:
                qs = base_qs
            inc = qs.filter(entry_type="income").aggregate(s=Sum("amount"))["s"] or Decimal("0.00")
            exp = qs.filter(entry_type="expense").aggregate(s=Sum("amount"))["s"] or Decimal("0.00")
            rows.append({
                "ref": ref,
                "name": acc.title,
                "identifier": acc.identifier,
                "opening": opening,
                "income": inc,
                "expense": exp,
                "balance": opening + inc - exp,
            })
        return rows
    except Exception:
        return []


DEFAULT_MEMBERSHIP_TARIFFS = [
    ("aktives-mitglied", "Aktives Mitglied", Decimal("62.00"), False, True, 10, "Ordentliches aktives Mitglied"),
    ("foerdermitglied", "Fördermitglied", Decimal("31.00"), False, True, 20, "Fördernde Mitgliedschaft"),
    ("familienmitglied", "Familienmitglied", Decimal("93.00"), True, True, 30, "Familienmitgliedschaft inkl. Angehörige"),
    ("beitragsfrei", "Ehrenmitglied / Beitragsfrei", Decimal("0.00"), False, False, 40, "Beitragsfreie Mitgliedschaft"),
]


def seed_default_tariffs() -> list[MembershipTariff]:
    if MembershipTariff.objects.exists():
        return list(MembershipTariff.objects.all())
    created = []
    for slug, name, amount, is_family, show_app, order, desc in DEFAULT_MEMBERSHIP_TARIFFS:
        obj, _ = MembershipTariff.objects.get_or_create(
            slug=slug,
            defaults={
                "name": name,
                "annual_amount": amount,
                "is_family": is_family,
                "is_active": True,
                "show_in_application": show_app,
                "sort_order": order,
                "description": desc,
            },
        )
        created.append(obj)
    return created


def sync_tariffs_to_membership_form() -> bool:
    """Synchronisiert aktive Antrags-Tarife als Radio-Optionen ins list_kit-Formular 'mitgliedsantrag'."""
    if not apps.is_installed("list_kit"):
        return False
    try:
        from list_kit.models import ListTemplate
        tpl = ListTemplate.objects.filter(slug="mitgliedsantrag").first()
        if not tpl:
            return False
        tariffs = list(
            MembershipTariff.objects.filter(is_active=True, show_in_application=True).order_by("sort_order", "name")
        )
        if not tariffs:
            return False
        opts = []
        for t in tariffs:
            amt_str = f"{t.annual_amount:.2f}".replace(".", ",")
            if amt_str.endswith(",00"):
                amt_str = amt_str[:-3]
            opts.append(f"{t.name} ({amt_str} Euro)")
        options_str = ", ".join(opts)
        fields = list(tpl.custom_fields_json or [])
        updated = False
        for f in fields:
            if isinstance(f, dict) and f.get("key") == "mitgliedsart":
                f["options"] = options_str
                updated = True
                break
        if updated:
            tpl.custom_fields_json = fields
            tpl.save(update_fields=["custom_fields_json"])
        return updated
    except Exception:
        return False


def match_tariff_from_text(raw_text: str) -> MembershipTariff | None:
    """Ordnet einen Text aus dem Mitgliedsantrag (z. B. 'Aktives Mitglied (62 Euro)') dem passenden Tarif zu."""
    txt = (raw_text or "").strip().lower()
    if not txt:
        return None
    tariffs = list(MembershipTariff.objects.filter(is_active=True).order_by("sort_order", "name"))
    for t in tariffs:
        if t.slug.lower() == txt or t.name.lower() == txt:
            return t
    for t in tariffs:
        if t.name.lower() in txt or txt.startswith(t.name.lower()):
            return t
    return None


def _resolve_person_fee(person, tariff_map: dict, default_amount: Decimal | None = None):
    tariff = tariff_map.get(person.membership_tariff_slug) if person.membership_tariff_slug else None
    tariff_label = tariff.name if tariff else (person.membership_tariff_slug or "Standard")
    tariff_slug = tariff.slug if tariff else (person.membership_tariff_slug or "")
    if person.custom_fee_amount is not None:
        amount = person.custom_fee_amount
    elif tariff is not None:
        amount = tariff.annual_amount
    elif default_amount is not None and default_amount > Decimal("0.00"):
        amount = default_amount
    else:
        return None, tariff_slug, tariff_label
    return amount, tariff_slug, tariff_label


def preview_membership_fees(year: int, default_amount: Decimal | None = None) -> dict:
    """Berechnet Vorschau für die Beitragserzeugung ohne DB-Schreibzugriff."""
    res = {
        "year": year,
        "to_create": [],
        "already_exists": 0,
        "exempt_or_zero": 0,
        "missing_tariff": [],
        "inactive_or_non_member": 0,
        "total_amount": Decimal("0.00"),
    }
    if not apps.is_installed("domain_kit"):
        return res
    from domain_kit.models import Person

    tariff_map = {t.slug: t for t in MembershipTariff.objects.all()}
    existing_refs = set(MembershipFee.objects.filter(year=year).values_list("person_ref", flat=True))
    year_start = date(year, 1, 1)
    year_end = date(year, 12, 31)

    for p in Person.objects.all().order_by("last_name", "first_name", "id"):
        if p.membership_status != "active":
            res["inactive_or_non_member"] += 1
            continue
        if p.member_since and p.member_since > year_end:
            res["inactive_or_non_member"] += 1
            continue
        if p.member_until and p.member_until < year_start:
            res["inactive_or_non_member"] += 1
            continue
        pref = f"person:{p.id}"
        if pref in existing_refs:
            res["already_exists"] += 1
            continue
        amount, t_slug, t_label = _resolve_person_fee(p, tariff_map, default_amount=default_amount)
        if amount is None:
            res["missing_tariff"].append(p)
            continue
        if amount <= Decimal("0.00"):
            res["exempt_or_zero"] += 1
            continue
        pm = "sepa" if (p.sepa_mandate_active and (p.iban or "").strip()) else "transfer"
        res["to_create"].append({
            "person": p,
            "person_ref": pref,
            "person_name": p.full_name,
            "tariff_slug": t_slug,
            "tariff_label": t_label,
            "amount": amount,
            "payment_method": pm,
        })
        res["total_amount"] += amount
    return res


def generate_membership_fees(year: int, default_amount: Decimal | None = None) -> int:
    if not apps.is_installed("domain_kit"):
        return 0
    preview = preview_membership_fees(year, default_amount=default_amount)
    created = 0
    for item in preview["to_create"]:
        _, was_created = MembershipFee.objects.get_or_create(
            year=year,
            person_ref=item["person_ref"],
            defaults={
                "person_name": item["person_name"],
                "tariff_slug": item["tariff_slug"],
                "tariff_label": item["tariff_label"],
                "amount": item["amount"],
                "payment_method": item["payment_method"],
            },
        )
        if was_created:
            created += 1
    return created


def convert_business_doc(source: BusinessDocument, target_type: str) -> BusinessDocument:
    prefix_map = {"quote": "ANG", "order": "AB", "invoice": "RE", "credit_note": "GS"}
    prefix = prefix_map.get(target_type, "DOC")
    today = timezone.localdate()
    return BusinessDocument.objects.create(
        doc_type=target_type,
        doc_number=next_doc_number(prefix, BusinessDocument),
        status="draft",
        recipient_ref=source.recipient_ref,
        recipient_name=source.recipient_name,
        recipient_address=source.recipient_address,
        subject=source.subject,
        issue_date=today,
        due_date=date.fromordinal(today.toordinal() + 14) if target_type == "invoice" else None,
        lines_json=list(source.lines_json or []),
        total_net=source.total_net,
        tax_rate=source.tax_rate,
        total_gross=source.total_gross,
        notes=source.notes,
        source_doc=source,
    )


def _add_months(d: date, months: int) -> date:
    m = d.month - 1 + months
    y = d.year + m // 12
    m = m % 12 + 1
    day = min(d.day, [31, 29 if y % 4 == 0 and (y % 100 != 0 or y % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1])
    return date(y, m, day)


def generate_due_recurring_invoices(as_of: date | None = None) -> list[BusinessDocument]:
    today = as_of or timezone.localdate()
    due_qs = BusinessDocument.objects.filter(
        is_recurring=True,
        next_run_date__lte=today,
    ).exclude(status="cancelled")
    created = []
    for tpl in due_qs:
        inv = convert_business_doc(tpl, "invoice")
        created.append(inv)
        tpl.next_run_date = _add_months(tpl.next_run_date, max(1, int(tpl.recurrence_months or 1)))
        tpl.save(update_fields=["next_run_date"])
    return created


def get_domain_options() -> dict:
    persons, accounts, inventories, categories = [], [], [], []
    if apps.is_installed("domain_kit"):
        try:
            from domain_kit.models import AssetItem, Category, Person
            for p in Person.objects.select_related("category").prefetch_related("addresses").all():
                addr = p.addresses.first()
                addr_str = f"{addr.street}, {addr.postal_code} {addr.city}".strip(", ") if addr else ""
                persons.append({"ref": f"person:{p.id}", "name": p.full_name, "address": addr_str})
            for a in AssetItem.objects.filter(asset_type="account"):
                accounts.append({"ref": f"account:{a.id}", "name": a.title})
            for a in AssetItem.objects.filter(asset_type="inventory"):
                inventories.append({"ref": f"inventory:{a.id}", "name": a.title, "cost": str(a.quantity)})
            for c in Category.for_purpose("finance", "account", "general"):
                categories.append({
                    "id": c.id,
                    "name": c.name,
                    "sphere": c.code if c.code in dict(LedgerEntry.SPHERE_CHOICES) else "ideell",
                    "default_type": c.value if c.value in ("income", "expense") else "",
                })
        except Exception:
            pass
    return {"persons": persons, "accounts": accounts, "inventories": inventories, "categories": categories}


def _parse_csv_date(raw: str) -> date:
    s = (raw or "").strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d.%m.%y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return timezone.localdate()


def import_bank_csv(csv_text: str, account_ref: str = "", user=None, batch_label: str = "") -> tuple[int, int]:
    """Parse bank CSV (Datum;Beschreibung;Betrag) idempotently into LedgerEntry."""
    text = (csv_text or "").lstrip("\ufeff").strip()
    if not text:
        return 0, 0
    delim = ";" if text.count(";") >= text.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delim)
    batch = (batch_label or f"{timezone.localtime():%Y-%m-%d %H:%M} · CSV").strip()[:80]
    created, skipped = 0, 0
    for row in reader:
        norm = {str(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        raw_amt = norm.get("betrag") or norm.get("umsatz") or norm.get("amount") or ""
        raw_amt_clean = raw_amt.replace(".", "").replace(",", ".") if "," in raw_amt else raw_amt
        try:
            amt = Decimal(raw_amt_clean)
        except (InvalidOperation, ValueError):
            skipped += 1
            continue
        if amt == 0:
            skipped += 1
            continue
        b_date = _parse_csv_date(norm.get("datum") or norm.get("buchungstag") or norm.get("valuta") or "")
        desc = (
            norm.get("verwendungszweck")
            or norm.get("beschreibung")
            or norm.get("buchungstext")
            or norm.get("empfänger")
            or "Bankumsatz"
        )[:220]
        partner = (norm.get("empfänger") or norm.get("auftraggeber") or norm.get("name") or "")[:140]
        sig = hashlib.sha1(f"{b_date.isoformat()}|{amt}|{desc}|{account_ref}".encode("utf-8")).hexdigest()[:16]
        sref = f"bankcsv:{sig}"
        _, was_created = LedgerEntry.objects.get_or_create(
            source_ref=sref,
            defaults={
                "date": b_date,
                "entry_type": "income" if amt > 0 else "expense",
                "sphere": "ideell",
                "amount": abs(amt),
                "description": desc,
                "person_name": partner,
                "account_ref": account_ref[:64],
                "import_batch": batch,
                "receipt_number": next_doc_number("BEL", LedgerEntry, "receipt_number"),
                "created_by": user,
            },
        )
        if was_created:
            created += 1
        else:
            skipped += 1
    return created, skipped


def _log_finance_audit(user, action: str, target: str, details: str):
    if not apps.is_installed("ops_kit"):
        return
    try:
        from ops_kit.services import log_audit
        log_audit(user, action, target=target[:160], details=details[:500])
    except Exception:
        pass


def delete_csv_import_entries(account_ref: str = "", import_batch: str = "", user=None) -> int:
    """Delete CSV-imported LedgerEntry rows (optionally scoped by batch or account)."""
    qs = LedgerEntry.objects.filter(source_ref__startswith="bankcsv:")
    if import_batch:
        qs = qs.filter(import_batch=import_batch)
    if account_ref == "__none__":
        qs = qs.filter(account_ref="")
    elif account_ref:
        qs = qs.filter(account_ref=account_ref)
    count = qs.count()
    if count:
        qs.delete()
        _log_finance_audit(
            user,
            "FINANCE_CSV_IMPORT_UNDO",
            target=import_batch or account_ref or "all_csv",
            details=f"{count} CSV-importierte Buchung(en) entfernt.",
        )
    return count


def reset_account_ledger(account_ref: str, user=None) -> int:
    """Remove all LedgerEntry rows belonging to a given account_ref (or '__none__' for unassigned)."""
    if account_ref == "__none__":
        qs = LedgerEntry.objects.filter(account_ref="")
        label = "Ohne Konto"
    else:
        qs = LedgerEntry.objects.filter(account_ref=account_ref)
        label = account_ref
    count = qs.count()
    if count:
        qs.delete()
        _log_finance_audit(
            user,
            "FINANCE_ACCOUNT_RESET",
            target=label,
            details=f"Konto zurückgesetzt: {count} Buchung(en) entfernt.",
        )
    return count


def get_audit_findings(year: int) -> dict:
    qs = LedgerEntry.objects.filter(date__year=year)
    missing_receipts = list(qs.filter(is_cancelled=False, receipt_file="").order_by("date")[:50])
    cancelled_entries = list(qs.filter(is_cancelled=True, storno_of__isnull=True).order_by("date"))
    allowances_over = [a for a in get_allowance_monitor(year=year) if a["status"] != "ok"]
    return {
        "total_entries": qs.filter(is_cancelled=False).count(),
        "missing_receipts": missing_receipts,
        "missing_receipts_count": qs.filter(is_cancelled=False, receipt_file="").count(),
        "cancelled_count": len(cancelled_entries),
        "allowances_over": allowances_over,
    }


def get_project_options() -> list[dict]:
    """Return industry-neutral project/event/program assignment options (optional cal_kit)."""
    items = []
    if apps.is_installed("cal_kit"):
        try:
            from cal_kit.models import CalendarEvent, Program
            for p in Program.objects.exclude(status="archived").order_by("position", "title")[:60]:
                items.append({
                    "ref": f"cal_program:{p.id}",
                    "label": f"Programm: {p.title}"[:140],
                    "group": "Programme / Projekte",
                })
            for ev in CalendarEvent.objects.order_by("-start_at")[:120]:
                d_str = timezone.localtime(ev.start_at).strftime("%d.%m.%Y") if ev.start_at else ""
                items.append({
                    "ref": f"cal_event:{ev.id}",
                    "label": f"{ev.title} ({d_str})"[:140] if d_str else ev.title[:140],
                    "group": "Termine / Kurse",
                })
        except Exception:
            pass
    return items


def get_category_summary(year: int | None = None) -> list[dict]:
    """Aggregate income/expense/balance by category_name (for industry-neutral EÜR view)."""
    qs = LedgerEntry.objects.filter(is_cancelled=False)
    if year:
        qs = qs.filter(date__year=year)
    buckets = {}
    for row in qs.values("category_name", "entry_type").annotate(s=Sum("amount")):
        cname = (row["category_name"] or "Sonstiges").strip() or "Sonstiges"
        b = buckets.setdefault(cname, {"label": cname, "income": Decimal("0.00"), "expense": Decimal("0.00")})
        if row["entry_type"] == "income":
            b["income"] += row["s"] or Decimal("0.00")
        else:
            b["expense"] += row["s"] or Decimal("0.00")
    out = []
    for b in sorted(buckets.values(), key=lambda x: x["label"].lower()):
        b["balance"] = b["income"] - b["expense"]
        out.append(b)
    return out


def get_budget_status(year: int | None = None) -> list[dict]:
    """Return Soll-Ist budget rows for CategoryBudgets and (optional) cal_kit Programs."""
    target_year = year or timezone.localdate().year
    rows = []
    for b in CategoryBudget.objects.filter(year=target_year, budget_amount__gt=0):
        spent = (
            LedgerEntry.objects.filter(
                date__year=target_year,
                entry_type="expense",
                is_cancelled=False,
                category_name=b.category_name,
            ).aggregate(s=Sum("amount"))["s"]
            or Decimal("0.00")
        )
        budget = b.budget_amount or Decimal("0.00")
        pct = min(999, int((spent / budget) * 100)) if budget > 0 else 0
        rows.append({
            "kind": "Kategorie",
            "label": b.category_name,
            "budget": budget,
            "spent": spent,
            "remaining": budget - spent,
            "pct": pct,
            "status": "danger" if spent > budget else ("warning" if pct >= 80 else "ok"),
        })
    if apps.is_installed("cal_kit"):
        try:
            from cal_kit.models import Program
            from cal_kit.services import get_program_billing_summary
            for p in Program.objects.filter(budget_amount__gt=0).order_by("position", "title"):
                ps = get_program_billing_summary(p)
                budget = p.budget_amount or Decimal("0.00")
                spent = ps["total_costs"]
                pct = min(999, int((spent / budget) * 100)) if budget > 0 else 0
                rows.append({
                    "kind": "Programm",
                    "label": p.title,
                    "budget": budget,
                    "spent": spent,
                    "remaining": budget - spent,
                    "pct": pct,
                    "status": "danger" if spent > budget else ("warning" if pct >= 80 else "ok"),
                })
        except Exception:
            pass
    return rows


def book_incoming_invoice_paid(inv: IncomingInvoice, user=None, paid_date: date | None = None) -> IncomingInvoice:
    """Mark an IncomingInvoice as paid and create a GoBD LedgerEntry (expense + input VAT)."""
    pdate = paid_date or timezone.localdate()
    with transaction.atomic():
        if not inv.ledger_entry_id:
            entry = LedgerEntry.objects.create(
                date=pdate,
                entry_type="expense",
                sphere="wirtschaftlich",
                amount=inv.amount_gross,
                tax_rate=inv.tax_rate or Decimal("0.00"),
                description=f"Eingangsrechnung {inv.invoice_number or inv.id}: {inv.supplier_name}"[:220],
                category_name=(inv.category_name or "Wareneinkauf / Lieferant")[:80],
                receipt_number=(inv.invoice_number or next_doc_number("ER", LedgerEntry, "receipt_number"))[:60],
                receipt_file=inv.receipt_file if inv.receipt_file else None,
                person_ref=inv.supplier_ref[:64],
                person_name=inv.supplier_name[:140],
                source_ref=f"incoming_invoice:{inv.id}",
                created_by=user if getattr(user, "is_authenticated", False) else None,
            )
            inv.ledger_entry = entry
        inv.status = "paid"
        inv.paid_date = pdate
        inv.save(update_fields=["status", "paid_date", "ledger_entry"])
    return inv


def calculate_tax_summary(year: int, period_type: str = "year", period_value: int = 1) -> dict:
    """Calculate German UStVA (ELSTER KZ 81, 86, 66, 83) and EÜR summary for a month, quarter, or full year."""
    qs = LedgerEntry.objects.filter(date__year=year, is_cancelled=False)
    period_label = f"Jahr {year}"
    if period_type == "month":
        m = max(1, min(12, int(period_value or 1)))
        qs = qs.filter(date__month=m)
        period_label = f"{m:02d}/{year}"
    elif period_type == "quarter":
        q = max(1, min(4, int(period_value or 1)))
        months = [(q - 1) * 3 + 1, (q - 1) * 3 + 2, (q - 1) * 3 + 3]
        qs = qs.filter(date__month__in=months)
        period_label = f"Q{q} {year}"

    kz81_net = Decimal("0.00")
    kz81_vat = Decimal("0.00")
    kz86_net = Decimal("0.00")
    kz86_vat = Decimal("0.00")
    other_income_net = Decimal("0.00")
    other_income_vat = Decimal("0.00")
    taxfree_income = Decimal("0.00")

    kz66_input_vat = Decimal("0.00")
    expense_net_total = Decimal("0.00")
    expense_gross_total = Decimal("0.00")
    income_gross_total = Decimal("0.00")

    entries = list(qs.order_by("date", "id"))
    for e in entries:
        amt = e.amount or Decimal("0.00")
        rate = e.tax_rate or Decimal("0.00")
        factor = Decimal("1.00") + (rate / Decimal("100.00"))
        net = (amt / factor).quantize(Decimal("0.01")) if rate > 0 else amt
        vat = (amt - net).quantize(Decimal("0.01")) if rate > 0 else Decimal("0.00")

        if e.entry_type == "income":
            income_gross_total += amt
            if rate == Decimal("19.00"):
                kz81_net += net
                kz81_vat += vat
            elif rate == Decimal("7.00"):
                kz86_net += net
                kz86_vat += vat
            elif rate > Decimal("0.00"):
                other_income_net += net
                other_income_vat += vat
            else:
                taxfree_income += amt
        else:
            expense_gross_total += amt
            expense_net_total += net
            if rate > Decimal("0.00"):
                kz66_input_vat += vat

    output_vat_total = (kz81_vat + kz86_vat + other_income_vat).quantize(Decimal("0.01"))
    kz83_payable = (output_vat_total - kz66_input_vat).quantize(Decimal("0.01"))
    income_net_total = (kz81_net + kz86_net + other_income_net + taxfree_income).quantize(Decimal("0.01"))

    # Planned annual AfA (pro-rata for quarter/month in EÜR overview)
    afa_annual = sum((a.annual_afa for a in AssetDepreciation.objects.filter(acquisition_date__year__lte=year)), Decimal("0.00"))
    if period_type == "quarter":
        afa_period = (afa_annual / Decimal("4")).quantize(Decimal("0.01"))
    elif period_type == "month":
        afa_period = (afa_annual / Decimal("12")).quantize(Decimal("0.01"))
    else:
        afa_period = afa_annual.quantize(Decimal("0.01"))

    euer_profit = (income_net_total - expense_net_total - afa_period).quantize(Decimal("0.01"))
    fcfg = FinanceSettings.get_solo()

    return {
        "year": year,
        "period_type": period_type,
        "period_value": period_value,
        "period_label": period_label,
        "small_business_rule": fcfg.small_business_rule,
        "kz81_net": kz81_net,
        "kz81_vat": kz81_vat,
        "kz86_net": kz86_net,
        "kz86_vat": kz86_vat,
        "other_income_net": other_income_net,
        "other_income_vat": other_income_vat,
        "taxfree_income": taxfree_income,
        "output_vat_total": output_vat_total,
        "kz66_input_vat": kz66_input_vat,
        "kz83_payable": kz83_payable,
        "income_gross_total": income_gross_total,
        "income_net_total": income_net_total,
        "expense_gross_total": expense_gross_total,
        "expense_net_total": expense_net_total,
        "afa_period": afa_period,
        "euer_profit": euer_profit,
        "entry_count": len(entries),
        "entries": entries,
    }
