import csv
from datetime import date as _date, timedelta
from decimal import Decimal, InvalidOperation

from django.apps import apps
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q, Sum
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.http import require_POST

from .models import (
    AssetDepreciation,
    AuditReport,
    BusinessDocument,
    CategoryBudget,
    DonationReceipt,
    FinanceSettings,
    IncomingInvoice,
    LedgerEntry,
    MembershipFee,
    MembershipTariff,
)
from .sepa import build_sepa_direct_debit_xml
from .services import (
    book_incoming_invoice_paid,
    calculate_tax_summary,
    cancel_ledger_entry,
    convert_business_doc,
    delete_csv_import_entries,
    generate_due_recurring_invoices,
    generate_membership_fees,
    get_account_balances,
    get_allowance_monitor,
    get_audit_findings,
    get_budget_status,
    get_category_summary,
    get_domain_options,
    get_project_options,
    get_sphere_summary,
    import_bank_csv,
    next_doc_number,
    preview_membership_fees,
    reset_account_ledger,
    seed_default_tariffs,
    seed_finance_categories,
    sync_tariffs_to_membership_form,
)


def _has_finance_access(user, write: bool = False, audit_write: bool = False) -> bool:
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    if user.is_staff and not apps.is_installed("domain_kit"):
        return True
    gnames = set(user.groups.values_list("name", flat=True))
    from design_studio.permissions import get_role_group_names
    if gnames & set(get_role_group_names("finance")):
        return True
    if "Kassenprüfer" in gnames:
        return True if (not write or audit_write) else False
    if apps.is_installed("domain_kit"):
        try:
            from domain_kit.services import get_module_access
            acc = get_module_access(user, "accounts")
            return acc == "write" if write else acc in ("read", "write")
        except Exception:
            pass
    return False


def _dec(raw, default=Decimal("0.00")) -> Decimal:
    try:
        return Decimal(str(raw or "").strip().replace(",", "."))
    except (InvalidOperation, ValueError):
        return default


def _render_pdf_or_html(template_name: str, ctx: dict, filename: str, zugferd_xml: bytes | None = None) -> HttpResponse:
    html = render_to_string(template_name, ctx)
    try:
        from io import BytesIO
        from xhtml2pdf import pisa
        buf = BytesIO()
        status = pisa.CreatePDF(html, dest=buf, encoding="utf-8")
        if not status.err:
            pdf_bytes = buf.getvalue()
            if zugferd_xml:
                from .einvoice import embed_zugferd_xml_in_pdf
                pdf_bytes = embed_zugferd_xml_in_pdf(pdf_bytes, zugferd_xml)
            resp = HttpResponse(pdf_bytes, content_type="application/pdf")
            resp["Content-Disposition"] = f'inline; filename="{filename}"'
            return resp
    except Exception:
        pass
    return HttpResponse(html)


@login_required
def finance_dashboard_view(request):
    if not _has_finance_access(request.user):
        return HttpResponseForbidden("Kein Zugriff auf Finanzen.")
    seed_finance_categories()
    cfg = FinanceSettings.get_solo()
    year = timezone.localdate().year
    spheres = get_sphere_summary(year=year)
    total_income = sum((s["income"] for s in spheres), Decimal("0.00"))
    total_expense = sum((s["expense"] for s in spheres), Decimal("0.00"))
    open_invoices = BusinessDocument.objects.filter(doc_type="invoice", status__in=["draft", "sent"]).count()
    open_fees = MembershipFee.objects.filter(year=year, status="open").count()
    allowances = get_allowance_monitor(year=year)
    account_balances = get_account_balances(year=year)
    budget_rows = get_budget_status(year=year)
    category_summary = get_category_summary(year=year)
    return render(request, "finance_kit/dashboard.html", {
        "cfg": cfg,
        "year": year,
        "spheres": spheres,
        "category_summary": category_summary,
        "budget_rows": budget_rows,
        "total_income": total_income,
        "total_expense": total_expense,
        "net_balance": total_income - total_expense,
        "open_invoices": open_invoices,
        "open_fees": open_fees,
        "allowances": allowances,
        "account_balances": account_balances,
        "recent_entries": LedgerEntry.objects.all()[:6],
        "active_tab": "dashboard",
    })


@login_required
def annual_report_pdf_view(request):
    if not _has_finance_access(request.user):
        return HttpResponseForbidden("Kein Zugriff.")
    year = int(request.GET.get("year") or timezone.localdate().year)
    spheres = get_sphere_summary(year=year)
    total_income = sum((s["income"] for s in spheres), Decimal("0.00"))
    total_expense = sum((s["expense"] for s in spheres), Decimal("0.00"))
    return _render_pdf_or_html(
        "finance_kit/annual_report_pdf.html",
        {
            "year": year,
            "cfg": FinanceSettings.get_solo(),
            "spheres": spheres,
            "total_income": total_income,
            "total_expense": total_expense,
            "net_balance": total_income - total_expense,
            "account_balances": get_account_balances(year=year),
            "allowances": get_allowance_monitor(year=year),
            "donations_total": DonationReceipt.objects.filter(date_received__year=year).count(),
            "entries_count": LedgerEntry.objects.filter(date__year=year, is_cancelled=False).count(),
            "issued_date": timezone.localdate(),
        },
        f"jahresabschluss-{year}.pdf",
    )


@login_required
def ledger_view(request):
    if not _has_finance_access(request.user):
        return HttpResponseForbidden("Kein Zugriff auf Finanzen.")
    can_write = _has_finance_access(request.user, write=True)
    cfg = FinanceSettings.get_solo()
    seed_finance_categories()
    opts = get_domain_options()
    project_options = get_project_options()
    project_map = {p["ref"]: p["label"] for p in project_options}
    person_map = {p["ref"]: p["name"] for p in opts["persons"]}
    cat_map = {str(c["id"]): c for c in opts["categories"]}

    if request.method == "POST":
        if not can_write:
            return HttpResponseForbidden("Schreibzugriff verweigert.")
        action = request.POST.get("action") or "create"
        if action == "storno":
            entry = get_object_or_404(LedgerEntry, pk=request.POST.get("pk"))
            cancel_ledger_entry(entry, user=request.user)
            messages.success(request, "Storno-Gegenbuchung erzeugt.")
            return redirect("finance_kit:ledger")
        if action == "update_assignment":
            entry = get_object_or_404(LedgerEntry, pk=request.POST.get("pk"))
            if entry.is_cancelled:
                messages.warning(request, "Stornierte Buchungen können nicht mehr geändert werden.")
                return redirect("finance_kit:ledger")
            cat_id = (request.POST.get("category_id") or "").strip()
            cat_info = cat_map.get(cat_id, {})
            if cat_info:
                entry.category_name = (cat_info.get("name") or "")[:80]
            else:
                entry.category_name = (request.POST.get("category_name") or "").strip()[:80]
            req_sphere = (request.POST.get("sphere") or "").strip()
            if req_sphere in dict(LedgerEntry.SPHERE_CHOICES):
                entry.sphere = req_sphere
            elif cat_info.get("sphere"):
                entry.sphere = cat_info["sphere"]
            entry.account_ref = (request.POST.get("account_ref") or "").strip()[:64]
            pref = (request.POST.get("person_ref") or "").strip()
            entry.person_ref = pref[:64]
            pname = (request.POST.get("person_name") or "").strip()
            if pref:
                entry.person_name = (person_map.get(pref, "") or pname)[:140]
            elif pname:
                entry.person_name = pname[:140]
            proj_ref = (request.POST.get("project_ref") or "").strip()[:80]
            entry.project_ref = proj_ref
            entry.project_label = project_map.get(proj_ref, "")[:140] if proj_ref else ""
            tax_p = (request.POST.get("tax_exempt_paragraph") or "").strip()
            entry.tax_exempt_paragraph = tax_p if tax_p in dict(LedgerEntry.TAX_EXEMPT_CHOICES) else ""
            new_receipt = request.FILES.get("receipt_file")
            if new_receipt:
                entry.receipt_file = new_receipt
            entry.save()
            messages.success(request, f"Zuordnung für {entry.receipt_number or entry.id} aktualisiert.")
            return redirect("finance_kit:ledger")
        if action == "undo_csv_import":
            if request.POST.get("confirm_undo") not in ("1", "on", "true"):
                messages.warning(request, "Bitte bestätigen Sie das Entfernen der CSV-Import-Buchungen per Checkbox.")
                return redirect("finance_kit:ledger")
            batch_val = (request.POST.get("import_batch") or "").strip()
            acc_val = (request.POST.get("account_ref") or "").strip()
            removed = delete_csv_import_entries(account_ref=acc_val, import_batch=batch_val, user=request.user)
            if removed:
                messages.success(request, f"{removed} CSV-importierte Buchung(en) entfernt.")
            else:
                messages.info(request, "Keine passenden CSV-importierten Buchungen gefunden.")
            return redirect("finance_kit:ledger")
        if action == "reset_account":
            if not (request.user.is_superuser or request.user.is_staff):
                return HttpResponseForbidden("Konto-Reset ist nur für Admins / Vorstand erlaubt.")
            acc_val = (request.POST.get("account_ref") or "").strip()
            confirm_txt = (request.POST.get("confirm_reset") or "").strip().upper()
            if not acc_val:
                messages.error(request, "Bitte ein Konto zum Zurücksetzen auswählen.")
                return redirect("finance_kit:ledger")
            if confirm_txt != "RESET":
                messages.warning(request, "Konto-Reset abgebrochen: Bitte zur Bestätigung das Wort RESET eingeben.")
                return redirect("finance_kit:ledger")
            removed = reset_account_ledger(acc_val, user=request.user)
            messages.success(request, f"Konto zurückgesetzt: {removed} Buchung(en) entfernt.")
            return redirect("finance_kit:ledger")
        if action == "delete":
            messages.warning(request, "Direktes Löschen von Buchungen ist GoBD-widrig. Bitte verwenden Sie die Storno-Funktion.")
            return redirect("finance_kit:ledger")

        amt = _dec(request.POST.get("amount"))
        if amt <= Decimal("0.00"):
            messages.error(request, "Betrag muss größer als 0,00 € sein.")
            return redirect("finance_kit:ledger")
        pref = (request.POST.get("person_ref") or "").strip()
        cat_info = cat_map.get((request.POST.get("category_id") or "").strip(), {})
        sphere = cat_info.get("sphere") or (
            request.POST.get("sphere") if request.POST.get("sphere") in dict(LedgerEntry.SPHERE_CHOICES) else "ideell"
        )
        cat_name = (cat_info.get("name") or request.POST.get("category_name") or "").strip()[:80]
        rec_no = (request.POST.get("receipt_number") or "").strip()[:60] or next_doc_number("BEL", LedgerEntry, "receipt_number")
        proj_ref = (request.POST.get("project_ref") or "").strip()[:80]
        proj_lbl = (request.POST.get("project_label") or project_map.get(proj_ref, "")).strip()[:140]
        entry = LedgerEntry.objects.create(
            date=request.POST.get("date") or timezone.localdate(),
            entry_type=request.POST.get("entry_type") if request.POST.get("entry_type") in ("income", "expense") else (cat_info.get("default_type") or "income"),
            sphere=sphere,
            amount=amt,
            tax_rate=_dec(request.POST.get("tax_rate")),
            description=(request.POST.get("description") or cat_name or "Buchung").strip()[:220],
            category_name=cat_name,
            receipt_number=rec_no,
            receipt_file=request.FILES.get("receipt_file"),
            account_ref=(request.POST.get("account_ref") or "").strip()[:64],
            person_ref=pref[:64],
            person_name=(request.POST.get("person_name") or person_map.get(pref, "")).strip()[:140],
            tax_exempt_paragraph=(request.POST.get("tax_exempt_paragraph") or "").strip()[:16],
            project_ref=proj_ref,
            project_label=proj_lbl,
            created_by=request.user,
        )
        if entry.receipt_file and apps.is_installed("domain_kit"):
            try:
                from domain_kit.models import Document
                Document.objects.create(
                    title=f"{entry.receipt_number}: {entry.description}"[:160],
                    topic="finance",
                    file=entry.receipt_file,
                    file_name=getattr(entry.receipt_file, "name", "")[:180],
                    amount=entry.amount,
                    document_date=entry.date,
                )
            except Exception:
                pass
        messages.success(request, f"Buchung {entry.receipt_number} gespeichert.")
        return redirect("finance_kit:ledger")

    sphere_filter = (request.GET.get("sphere") or "").strip()
    project_filter = (request.GET.get("project") or "").strip()
    account_filter = (request.GET.get("account") or "").strip()
    source_filter = (request.GET.get("source") or "").strip()
    type_filter = (request.GET.get("type") or "").strip()
    year_filter = (request.GET.get("year") or "").strip()
    entries_qs = LedgerEntry.objects.all()
    if sphere_filter:
        entries_qs = entries_qs.filter(sphere=sphere_filter)
    if project_filter:
        entries_qs = entries_qs.filter(project_ref=project_filter)
    if account_filter == "__none__":
        entries_qs = entries_qs.filter(account_ref="")
    elif account_filter:
        entries_qs = entries_qs.filter(account_ref=account_filter)
    if source_filter == "csv":
        entries_qs = entries_qs.filter(source_ref__startswith="bankcsv:")
    elif source_filter == "einvoice":
        entries_qs = entries_qs.filter(source_ref__startswith="einvoice:")
    elif source_filter == "uncategorized":
        entries_qs = entries_qs.filter(category_name="", is_cancelled=False)
    if type_filter in ("income", "expense"):
        entries_qs = entries_qs.filter(entry_type=type_filter)
    if year_filter.isdigit():
        entries_qs = entries_qs.filter(date__year=int(year_filter))

    account_map = {a["ref"]: a["name"] for a in opts["accounts"]}
    entries = list(entries_qs)
    for e in entries:
        e.is_csv_import = (e.source_ref or "").startswith("bankcsv:")
        e.is_einvoice_import = (e.source_ref or "").startswith("einvoice:")
        e.account_label = account_map.get(e.account_ref, e.account_ref) if e.account_ref else ""

    csv_total_count = LedgerEntry.objects.filter(source_ref__startswith="bankcsv:").count()
    einvoice_total_count = LedgerEntry.objects.filter(source_ref__startswith="einvoice:").count()
    csv_batches = list(
        LedgerEntry.objects.filter(source_ref__startswith="bankcsv:")
        .exclude(import_batch="")
        .values_list("import_batch", flat=True)
        .distinct()[:15]
    )
    import_feedback = request.session.pop("finance_import_feedback", None)

    return render(request, "finance_kit/ledger.html", {
        "cfg": cfg,
        "entries": entries,
        "sphere_filter": sphere_filter,
        "project_filter": project_filter,
        "account_filter": account_filter,
        "source_filter": source_filter,
        "project_options": project_options,
        "sphere_choices": LedgerEntry.SPHERE_CHOICES,
        "tax_exempt_choices": LedgerEntry.TAX_EXEMPT_CHOICES,
        "domain_opts": opts,
        "csv_total_count": csv_total_count,
        "einvoice_total_count": einvoice_total_count,
        "csv_batches": csv_batches,
        "import_feedback": import_feedback,
        "can_write": can_write,
        "can_reset_account": bool(request.user.is_superuser or request.user.is_staff),
        "active_tab": "ledger",
    })


@login_required
def ledger_csv_view(request):
    if not _has_finance_access(request.user):
        return HttpResponseForbidden("Kein Zugriff.")
    resp = HttpResponse(content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = 'attachment; filename="buchungsjournal.csv"'
    resp.write("\ufeff")
    w = csv.writer(resp, delimiter=";")
    w.writerow(["Datum", "Typ", "Sphäre", "Betrag (€)", "Beschreibung", "Kategorie", "Zuordnung / Projekt", "Person", "Beleg", "Pauschale"])
    for e in LedgerEntry.objects.all():
        w.writerow([
            e.date.isoformat(),
            e.get_entry_type_display(),
            e.get_sphere_display(),
            f"{e.amount:.2f}",
            e.description,
            e.category_name,
            e.project_label or e.project_ref,
            e.person_name,
            e.receipt_number,
            e.get_tax_exempt_paragraph_display(),
        ])
    return resp


@login_required
def donations_view(request):
    if not _has_finance_access(request.user):
        return HttpResponseForbidden("Kein Zugriff.")
    can_write = _has_finance_access(request.user, write=True)
    opts = get_domain_options()
    person_map = {p["ref"]: p for p in opts["persons"]}

    if request.method == "POST":
        if not can_write:
            return HttpResponseForbidden("Schreibzugriff verweigert.")
        if request.POST.get("action") == "delete":
            messages.warning(request, "Ausgestellte Zuwendungsbestätigungen dürfen nach § 10b EStG nicht gelöscht werden.")
            return redirect("finance_kit:donations")
        dref = (request.POST.get("donor_ref") or "").strip()
        pinfo = person_map.get(dref, {})
        amt = _dec(request.POST.get("amount"))
        if amt <= Decimal("0.00"):
            messages.error(request, "Spendenbetrag muss größer als 0,00 € sein.")
            return redirect("finance_kit:donations")
        d_date = request.POST.get("date_received") or timezone.localdate()
        dname = (request.POST.get("donor_name") or pinfo.get("name") or "Spender").strip()[:160]
        daddr = (request.POST.get("donor_address") or pinfo.get("address") or "").strip()
        entry = LedgerEntry.objects.create(
            date=d_date,
            entry_type="income",
            sphere="ideell",
            amount=amt,
            description=f"Spende: {dname}",
            person_ref=dref[:64],
            person_name=dname[:140],
            created_by=request.user,
        )
        DonationReceipt.objects.create(
            receipt_number=next_doc_number("SP", DonationReceipt, "receipt_number"),
            donor_ref=dref[:64],
            donor_name=dname,
            donor_address=daddr,
            amount=amt,
            donation_type=request.POST.get("donation_type") if request.POST.get("donation_type") in ("cash", "in_kind") else "cash",
            date_received=d_date,
            purpose_note=(request.POST.get("purpose_note") or "Förderung von Kunst und Kultur").strip()[:220],
            waiver_of_reimbursement=bool(request.POST.get("waiver_of_reimbursement")),
            ledger_entry=entry,
        )
        messages.success(request, "Zuwendungsbestätigung erstellt und im ideellen Bereich verbucht.")
        return redirect("finance_kit:donations")

    return render(request, "finance_kit/donations.html", {
        "receipts": DonationReceipt.objects.all(),
        "domain_opts": opts,
        "can_write": can_write,
        "active_tab": "donations",
    })


@login_required
def donation_pdf_view(request, pk):
    if not _has_finance_access(request.user):
        return HttpResponseForbidden("Kein Zugriff.")
    rec = get_object_or_404(DonationReceipt, pk=pk)
    cfg = FinanceSettings.get_solo()
    return _render_pdf_or_html(
        "finance_kit/donation_pdf.html",
        {"receipt": rec, "cfg": cfg},
        f"spendenquittung-{rec.receipt_number}.pdf",
    )


@login_required
def documents_view(request):
    if not _has_finance_access(request.user):
        return HttpResponseForbidden("Kein Zugriff.")
    can_write = _has_finance_access(request.user, write=True)
    opts = get_domain_options()
    person_map = {p["ref"]: p for p in opts["persons"]}

    if request.method == "POST":
        if not can_write:
            return HttpResponseForbidden("Schreibzugriff verweigert.")
        action = request.POST.get("action") or "create"
        if action == "delete":
            doc_del = BusinessDocument.objects.filter(pk=request.POST.get("pk"), status="draft").first()
            if not doc_del:
                messages.warning(request, "Nur Entwürfe dürfen gelöscht werden (GoBD). Versendete/bezahlte Belege bitte stornieren.")
            else:
                dnum = doc_del.doc_number
                doc_del.delete()
                messages.success(request, f"Entwurf {dnum} gelöscht.")
            return redirect("finance_kit:documents")
        if action == "edit_doc":
            doc = get_object_or_404(BusinessDocument, pk=request.POST.get("pk"))
            if doc.status != "draft":
                messages.warning(request, "Nur Entwürfe dürfen bearbeitet werden (GoBD).")
                return redirect("finance_kit:documents")
            rref = (request.POST.get("recipient_ref") or "").strip()
            pinfo = person_map.get(rref, {})
            net = _dec(request.POST.get("total_net"), doc.total_net)
            tax_r = _dec(request.POST.get("tax_rate"), doc.tax_rate)
            gross = (net * (Decimal("1.00") + tax_r / Decimal("100.00"))).quantize(Decimal("0.01"))
            dtype = request.POST.get("doc_type")
            if dtype in dict(BusinessDocument.DOC_TYPE_CHOICES):
                doc.doc_type = dtype
            doc.recipient_ref = rref[:64]
            doc.recipient_name = (request.POST.get("recipient_name") or pinfo.get("name") or doc.recipient_name).strip()[:160]
            doc.recipient_address = (request.POST.get("recipient_address") or pinfo.get("address") or "").strip()
            doc.recipient_email = (request.POST.get("recipient_email") or pinfo.get("email") or "").strip()[:254]
            doc.buyer_reference = (request.POST.get("buyer_reference") or "").strip()[:80]
            doc.subject = (request.POST.get("subject") or doc.subject).strip()[:200]
            if request.POST.get("issue_date"):
                doc.issue_date = request.POST.get("issue_date")
            doc.due_date = request.POST.get("due_date") or None
            doc.total_net = net
            doc.tax_rate = tax_r
            doc.total_gross = gross
            doc.is_recurring = bool(request.POST.get("is_recurring"))
            doc.recurrence_months = max(1, int(request.POST.get("recurrence_months") or 12))
            doc.notes = (request.POST.get("notes") or "").strip()
            doc.save()
            messages.success(request, f"Entwurf {doc.doc_number} aktualisiert.")
            return redirect("finance_kit:documents")
        if action == "mark_sent":
            doc = get_object_or_404(BusinessDocument, pk=request.POST.get("pk"))
            if doc.status == "draft":
                doc.status = "sent"
                doc.save(update_fields=["status"])
                messages.success(request, f"{doc.doc_number} als versendet markiert.")
            return redirect("finance_kit:documents")
        if action == "cancel_doc":
            doc = get_object_or_404(BusinessDocument, pk=request.POST.get("pk"))
            if doc.status != "cancelled":
                doc.status = "cancelled"
                doc.save(update_fields=["status"])
                linked_le = LedgerEntry.objects.filter(source_ref=f"doc:{doc.id}:paid", is_cancelled=False).first()
                if linked_le:
                    cancel_ledger_entry(linked_le, user=request.user)
                    messages.success(request, f"{doc.doc_number} storniert und zugehörige Kassenbuch-Buchung gegenbebucht.")
                else:
                    messages.success(request, f"{doc.doc_number} storniert.")
            return redirect("finance_kit:documents")
        if action == "mark_paid":
            doc = get_object_or_404(BusinessDocument, pk=request.POST.get("pk"))
            doc.status = "paid"
            doc.save(update_fields=["status"])
            if doc.doc_type == "invoice" and doc.total_gross > Decimal("0.00"):
                LedgerEntry.objects.get_or_create(
                    source_ref=f"doc:{doc.id}:paid",
                    defaults={
                        "date": timezone.localdate(),
                        "entry_type": "income",
                        "sphere": "wirtschaftlich" if doc.tax_rate > Decimal("0.00") else "zweckbetrieb",
                        "amount": doc.total_gross,
                        "tax_rate": doc.tax_rate,
                        "description": f"Rechnung bezahlt: {doc.doc_number} ({doc.recipient_name})"[:220],
                        "category_name": "Rechnungseingang",
                        "receipt_number": next_doc_number("BEL", LedgerEntry, "receipt_number"),
                        "person_ref": doc.recipient_ref[:64],
                        "person_name": doc.recipient_name[:140],
                        "created_by": request.user,
                    },
                )
            messages.success(request, f"{doc.doc_number} als bezahlt markiert und im Kassenbuch erfasst.")
            return redirect("finance_kit:documents")

        dtype = request.POST.get("doc_type") if request.POST.get("doc_type") in dict(BusinessDocument.DOC_TYPE_CHOICES) else "quote"
        prefix_map = {"quote": "ANG", "order": "AB", "invoice": "RE", "credit_note": "GS"}
        rref = (request.POST.get("recipient_ref") or "").strip()
        pinfo = person_map.get(rref, {})
        net = _dec(request.POST.get("total_net"))
        tax_r = _dec(request.POST.get("tax_rate"))
        gross = (net * (Decimal("1.00") + tax_r / Decimal("100.00"))).quantize(Decimal("0.01"))
        is_rec = bool(request.POST.get("is_recurring"))
        rec_months = max(1, int(request.POST.get("recurrence_months") or 12))
        issue_d = request.POST.get("issue_date") or timezone.localdate()
        BusinessDocument.objects.create(
            doc_type=dtype,
            doc_number=next_doc_number(prefix_map[dtype], BusinessDocument),
            status="draft",
            recipient_ref=rref[:64],
            recipient_name=(request.POST.get("recipient_name") or pinfo.get("name") or "Empfänger").strip()[:160],
            recipient_address=(request.POST.get("recipient_address") or pinfo.get("address") or "").strip(),
            recipient_email=(request.POST.get("recipient_email") or pinfo.get("email") or "").strip()[:254],
            buyer_reference=(request.POST.get("buyer_reference") or "").strip()[:80],
            subject=(request.POST.get("subject") or "Leistung").strip()[:200],
            issue_date=issue_d,
            due_date=request.POST.get("due_date") or None,
            is_recurring=is_rec,
            recurrence_months=rec_months,
            next_run_date=(request.POST.get("next_run_date") or issue_d) if is_rec else None,
            total_net=net,
            tax_rate=tax_r,
            total_gross=gross,
            notes=(request.POST.get("notes") or "").strip(),
        )
        messages.success(request, "Beleg angelegt.")
        return redirect("finance_kit:documents")

    return render(request, "finance_kit/documents.html", {
        "docs": BusinessDocument.objects.all(),
        "doc_type_choices": BusinessDocument.DOC_TYPE_CHOICES,
        "domain_opts": opts,
        "cfg": FinanceSettings.get_solo(),
        "can_write": can_write,
        "active_tab": "documents",
    })


@login_required
@require_POST
def document_convert_view(request, pk):
    if not _has_finance_access(request.user, write=True):
        return HttpResponseForbidden("Kein Zugriff.")
    src = get_object_or_404(BusinessDocument, pk=pk)
    target = request.POST.get("target_type") or "invoice"
    if target not in dict(BusinessDocument.DOC_TYPE_CHOICES):
        target = "invoice"
    new_doc = convert_business_doc(src, target)
    messages.success(request, f"{src.doc_number} → {new_doc.doc_number} ({new_doc.get_doc_type_display()}) erstellt.")
    return redirect("finance_kit:documents")


@login_required
@require_POST
def run_recurring_view(request):
    if not _has_finance_access(request.user, write=True):
        return HttpResponseForbidden("Kein Zugriff.")
    created = generate_due_recurring_invoices()
    messages.success(request, f"{len(created)} fällige Abo-Rechnung(en) erzeugt.")
    return redirect("finance_kit:documents")


@login_required
def document_pdf_view(request, pk):
    if not _has_finance_access(request.user):
        return HttpResponseForbidden("Kein Zugriff.")
    doc = get_object_or_404(BusinessDocument, pk=pk)
    cfg = FinanceSettings.get_solo()
    zugferd_xml = None
    if doc.doc_type in ("invoice", "credit_note") and request.GET.get("plain") != "1":
        from .einvoice import build_en16931_xml
        zugferd_xml = build_en16931_xml(doc, cfg)
    return _render_pdf_or_html(
        "finance_kit/document_pdf.html",
        {"doc": doc, "cfg": cfg},
        f"{doc.doc_number}.pdf",
        zugferd_xml=zugferd_xml,
    )


@login_required
def document_xml_view(request, pk):
    if not _has_finance_access(request.user):
        return HttpResponseForbidden("Kein Zugriff.")
    doc = get_object_or_404(BusinessDocument, pk=pk)
    cfg = FinanceSettings.get_solo()
    from .einvoice import build_en16931_xml
    xml_bytes = build_en16931_xml(doc, cfg)
    resp = HttpResponse(xml_bytes, content_type="application/xml; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="{doc.doc_number}-factur-x.xml"'
    return resp


@login_required
def afa_view(request):
    if not _has_finance_access(request.user):
        return HttpResponseForbidden("Kein Zugriff.")
    can_write = _has_finance_access(request.user, write=True)
    opts = get_domain_options()
    inv_map = {i["ref"]: i for i in opts["inventories"]}

    if request.method == "POST":
        if not can_write:
            return HttpResponseForbidden("Schreibzugriff verweigert.")
        if request.POST.get("action") == "delete":
            AssetDepreciation.objects.filter(pk=request.POST.get("pk")).delete()
            return redirect("finance_kit:afa")
        aref = (request.POST.get("asset_ref") or "").strip()
        ainfo = inv_map.get(aref, {})
        AssetDepreciation.objects.create(
            asset_ref=aref[:64],
            asset_title=(request.POST.get("asset_title") or ainfo.get("name") or "Anlagegut").strip()[:160],
            acquisition_date=request.POST.get("acquisition_date") or timezone.localdate(),
            acquisition_cost=_dec(request.POST.get("acquisition_cost") or ainfo.get("cost")),
            useful_life_years=max(1, int(request.POST.get("useful_life_years") or 5)),
            residual_value=_dec(request.POST.get("residual_value"), Decimal("1.00")),
            sphere=request.POST.get("sphere") if request.POST.get("sphere") in dict(LedgerEntry.SPHERE_CHOICES) else "zweckbetrieb",
            notes=(request.POST.get("notes") or "").strip()[:220],
        )
        messages.success(request, "Anlagegut im AfA-Verzeichnis gespeichert.")
        return redirect("finance_kit:afa")

    return render(request, "finance_kit/afa.html", {
        "assets": AssetDepreciation.objects.all(),
        "sphere_choices": LedgerEntry.SPHERE_CHOICES,
        "domain_opts": opts,
        "current_year": timezone.localdate().year,
        "can_write": can_write,
        "active_tab": "afa",
    })


@login_required
@require_POST
def afa_book_view(request, pk):
    if not _has_finance_access(request.user, write=True):
        return HttpResponseForbidden("Kein Zugriff.")
    item = get_object_or_404(AssetDepreciation, pk=pk)
    year = timezone.localdate().year
    LedgerEntry.objects.create(
        date=timezone.localdate(),
        entry_type="expense",
        sphere=item.sphere,
        amount=item.annual_afa,
        description=f"AfA {year}: {item.asset_title}",
        category_name="Abschreibung (AfA)",
        created_by=request.user,
    )
    item.last_booked_year = year
    item.save(update_fields=["last_booked_year"])
    messages.success(request, f"AfA {year} ({item.annual_afa} €) für „{item.asset_title}“ verbucht.")
    return redirect("finance_kit:afa")


@login_required
def finance_settings_view(request):
    if not _has_finance_access(request.user, write=True):
        return HttpResponseForbidden("Kein Zugriff.")
    cfg = FinanceSettings.get_solo()
    year = int(request.GET.get("year") or request.POST.get("year") or timezone.localdate().year)
    if request.method == "POST":
        action = request.POST.get("action") or "save_settings"
        if action == "save_budget":
            cname = (request.POST.get("category_name") or "").strip()[:80]
            b_amt = _dec(request.POST.get("budget_amount"))
            if cname and b_amt > Decimal("0.00"):
                CategoryBudget.objects.update_or_create(
                    year=year,
                    category_name=cname,
                    defaults={"budget_amount": b_amt, "notes": (request.POST.get("notes") or "").strip()[:160]},
                )
                messages.success(request, f"Budget für „{cname}“ ({year}) gespeichert.")
            return redirect("finance_kit:settings")
        if action == "delete_budget":
            CategoryBudget.objects.filter(pk=request.POST.get("budget_id")).delete()
            messages.success(request, "Budget entfernt.")
            return redirect("finance_kit:settings")
        if action == "save_tariff":
            t_id = (request.POST.get("tariff_id") or "").strip()
            t_name = (request.POST.get("tariff_name") or "").strip()[:120]
            t_amount = _dec(request.POST.get("tariff_amount"), Decimal("0.00"))
            t_is_family = bool(request.POST.get("tariff_is_family"))
            t_is_active = bool(request.POST.get("tariff_is_active"))
            t_show_app = bool(request.POST.get("tariff_show_in_application"))
            t_desc = (request.POST.get("tariff_description") or "").strip()[:240]
            try:
                t_order = int(request.POST.get("tariff_sort_order") or 10)
            except ValueError:
                t_order = 10
            if t_name:
                if t_id.isdigit():
                    tariff = get_object_or_404(MembershipTariff, pk=int(t_id))
                    tariff.name = t_name
                    tariff.annual_amount = max(Decimal("0.00"), t_amount)
                    tariff.is_family = t_is_family
                    tariff.is_active = t_is_active
                    tariff.show_in_application = t_show_app
                    tariff.sort_order = max(0, t_order)
                    tariff.description = t_desc
                    tariff.save()
                else:
                    base_slug = slugify(t_name)[:70] or "tarif"
                    slug = base_slug
                    idx = 2
                    while MembershipTariff.objects.filter(slug=slug).exists():
                        slug = f"{base_slug[:64]}-{idx}"
                        idx += 1
                    MembershipTariff.objects.create(
                        slug=slug,
                        name=t_name,
                        annual_amount=max(Decimal("0.00"), t_amount),
                        is_family=t_is_family,
                        is_active=True if not t_id else t_is_active,
                        show_in_application=t_show_app,
                        sort_order=max(0, t_order),
                        description=t_desc,
                    )
                synced = sync_tariffs_to_membership_form()
                sync_hint = " (Mitgliedsantrag-Formular synchronisiert)" if synced else ""
                messages.success(request, f"Tarif „{t_name}“ gespeichert{sync_hint}.")
            return redirect("finance_kit:settings")
        if action == "delete_tariff":
            MembershipTariff.objects.filter(pk=request.POST.get("tariff_id")).delete()
            sync_tariffs_to_membership_form()
            messages.success(request, "Tarif gelöscht.")
            return redirect("finance_kit:settings")
        cfg.org_name = (request.POST.get("org_name") or cfg.org_name).strip()[:160]
        cfg.org_address = (request.POST.get("org_address") or "").strip()
        cfg.org_street = (request.POST.get("org_street") or "").strip()[:160]
        cfg.org_postcode = (request.POST.get("org_postcode") or "").strip()[:16]
        cfg.org_city = (request.POST.get("org_city") or "").strip()[:80]
        cfg.org_country = ((request.POST.get("org_country") or "DE").strip().upper()[:2]) or "DE"
        cfg.org_email = (request.POST.get("org_email") or "").strip()[:254]
        cfg.tax_number = (request.POST.get("tax_number") or "").strip()[:80]
        cfg.vat_id = (request.POST.get("vat_id") or "").strip()[:40]
        cfg.tax_office = (request.POST.get("tax_office") or "").strip()[:120]
        cfg.iban = "".join((request.POST.get("iban") or "").upper().split())[:40]
        cfg.bic = "".join((request.POST.get("bic") or "").upper().split())[:16]
        cfg.sepa_creditor_id = "".join((request.POST.get("sepa_creditor_id") or "").upper().split())[:64]
        cfg.sepa_remittance_template = (request.POST.get("sepa_remittance_template") or "Mitgliedsbeitrag {year} ({tariff})").strip()[:140]
        cfg.exemption_date = request.POST.get("exemption_date") or None
        cfg.small_business_rule = bool(request.POST.get("small_business_rule"))
        cfg.show_npo_spheres = bool(request.POST.get("show_npo_spheres"))
        cfg.default_vat_rate = _dec(request.POST.get("default_vat_rate"), Decimal("19.00"))
        cfg.save()
        messages.success(request, "Finanz-Einstellungen gespeichert.")
        return redirect("finance_kit:settings")
    seed_default_tariffs()
    opts = get_domain_options()
    budgets = CategoryBudget.objects.filter(year=year)
    tariffs = list(MembershipTariff.objects.all())
    return render(request, "finance_kit/settings.html", {
        "cfg": cfg,
        "year": year,
        "budgets": budgets,
        "tariffs": tariffs,
        "domain_opts": opts,
        "active_tab": "settings",
    })


@login_required
def fees_view(request):
    if not _has_finance_access(request.user):
        return HttpResponseForbidden("Kein Zugriff.")
    can_write = _has_finance_access(request.user, write=True)
    seed_default_tariffs()
    today = timezone.localdate()
    raw_year = (request.GET.get("year") or request.POST.get("year") or str(today.year)).strip()
    show_all_years = raw_year == "all"
    try:
        year = today.year if show_all_years else int(raw_year)
    except ValueError:
        year = today.year
        show_all_years = False

    if request.method == "POST":
        if not can_write:
            return HttpResponseForbidden("Schreibzugriff verweigert.")
        action = request.POST.get("action") or ""
        if action == "generate":
            raw_def = (request.POST.get("default_amount") or "").strip()
            def_amt = _dec(raw_def, Decimal("0.00")) if raw_def else None
            if def_amt is not None and def_amt <= Decimal("0.00"):
                def_amt = None
            cnt = generate_membership_fees(year, default_amount=def_amt)
            messages.success(request, f"{cnt} neuer Beitragssatz / neue Beitragssätze für {year} erzeugt (bestehende unverändert).")
        elif action == "mark_paid":
            fee = get_object_or_404(MembershipFee, pk=request.POST.get("pk"))
            if fee.status != "paid":
                entry = LedgerEntry.objects.create(
                    date=today,
                    entry_type="income",
                    sphere="ideell",
                    amount=fee.amount,
                    description=f"Mitgliedsbeitrag {fee.year}: {fee.person_name}",
                    category_name="Mitgliedsbeiträge",
                    receipt_number=next_doc_number("BEL", LedgerEntry, "receipt_number"),
                    account_ref=(request.POST.get("account_ref") or "").strip()[:64],
                    person_ref=fee.person_ref,
                    person_name=fee.person_name[:140],
                    source_ref=f"fee:{fee.year}:{fee.person_ref}",
                    created_by=request.user,
                )
                fee.status = "paid"
                fee.paid_date = today
                fee.ledger_entry = entry
                fee.save(update_fields=["status", "paid_date", "ledger_entry"])
                messages.success(request, f"Beitrag für {fee.person_name} als bezahlt verbucht ({entry.receipt_number}).")
        elif action == "mark_sepa_paid":
            acc_ref = (request.POST.get("account_ref") or "").strip()[:64]
            raw_bdate = (request.POST.get("booking_date") or "").strip()
            try:
                bdate = _date.fromisoformat(raw_bdate) if raw_bdate else today
            except ValueError:
                bdate = today
            sepa_qs = MembershipFee.objects.filter(year=year, status="open", payment_method="sepa")
            batch_filter = (request.POST.get("sepa_batch_ref") or "").strip()
            if batch_filter:
                sepa_qs = sepa_qs.filter(sepa_batch_ref=batch_filter)
            booked = 0
            for fee in sepa_qs:
                entry = LedgerEntry.objects.create(
                    date=bdate,
                    entry_type="income",
                    sphere="ideell",
                    amount=fee.amount,
                    description=f"SEPA-Lastschrift Mitgliedsbeitrag {fee.year}: {fee.person_name}",
                    category_name="Mitgliedsbeiträge",
                    receipt_number=next_doc_number("BEL", LedgerEntry, "receipt_number"),
                    account_ref=acc_ref,
                    person_ref=fee.person_ref,
                    person_name=fee.person_name[:140],
                    source_ref=f"fee:{fee.year}:{fee.person_ref}",
                    created_by=request.user,
                )
                fee.status = "paid"
                fee.paid_date = bdate
                fee.ledger_entry = entry
                fee.save(update_fields=["status", "paid_date", "ledger_entry"])
                booked += 1
            messages.success(request, f"{booked} SEPA-Beitrag/Beiträge für {year} als bezahlt verbucht.")
        elif action == "send_reminders":
            sent = 0
            if apps.is_installed("domain_kit"):
                from django.conf import settings as dj_settings
                from django.core.mail import send_mail
                from domain_kit.models import Person
                cfg = FinanceSettings.get_solo()
                open_fees = MembershipFee.objects.filter(year=year, status="open").exclude(payment_method="sepa")
                for f in open_fees:
                    if not f.person_ref.startswith("person:"):
                        continue
                    pid = int(f.person_ref.split(":", 1)[1])
                    p = Person.objects.filter(pk=pid).first()
                    if p and p.email and "@" in p.email:
                        try:
                            send_mail(
                                f"Erinnerung Mitgliedsbeitrag {year} ({cfg.org_name})",
                                f"Hallo {f.person_name},\n\nbitte überweisen Sie Ihren offenen Mitgliedsbeitrag für {year} in Höhe von {f.amount:.2f} €.\n\nVielen Dank!\n{cfg.org_name}",
                                getattr(dj_settings, "DEFAULT_FROM_EMAIL", "noreply@example.com"),
                                [p.email],
                                fail_silently=True,
                            )
                            sent += 1
                        except Exception:
                            pass
            messages.success(request, f"{sent} Zahlungserinnerung(en) an Überweiser versendet.")
        elif action == "delete_fee":
            fee = get_object_or_404(MembershipFee, pk=request.POST.get("pk"))
            if fee.status == "paid":
                messages.warning(request, f"Bezahlter Beitrag für {fee.person_name} kann nicht gelöscht werden (bitte ggf. im Kassenbuch stornieren).")
            else:
                name = fee.person_name
                fee.delete()
                messages.success(request, f"Offener Beitrag für {name} gelöscht.")
        elif action == "delete_open":
            deleted, _ = MembershipFee.objects.filter(year=year, status="open").delete()
            messages.success(request, f"{deleted} offene(r) Beitragssatz/Beitragssätze für {year} gelöscht.")
        return redirect(f"{request.path}?year={'all' if show_all_years else year}")

    base_qs = MembershipFee.objects.select_related("ledger_entry").all()
    if not show_all_years:
        base_qs = base_qs.filter(year=year)

    q = (request.GET.get("q") or "").strip()
    status_filter = (request.GET.get("status") or "").strip()
    tariff_filter = (request.GET.get("tariff") or "").strip()
    payment_filter = (request.GET.get("payment") or "").strip()
    person_ref_filter = (request.GET.get("person_ref") or "").strip()

    fees = base_qs
    if q:
        fees = fees.filter(Q(person_name__icontains=q) | Q(tariff_label__icontains=q) | Q(sepa_batch_ref__icontains=q))
    if status_filter in ("open", "paid"):
        fees = fees.filter(status=status_filter)
    if tariff_filter:
        fees = fees.filter(Q(tariff_slug=tariff_filter) | Q(tariff_label__iexact=tariff_filter))
    if payment_filter in ("transfer", "sepa", "cash", "exempt"):
        fees = fees.filter(payment_method=payment_filter)
    if person_ref_filter:
        fees = fees.filter(person_ref=person_ref_filter)
    fees = fees.order_by("-year", "person_name", "id") if show_all_years else fees.order_by("person_name", "id")

    db_years = set(MembershipFee.objects.values_list("year", flat=True).distinct())
    available_years = sorted(db_years | {today.year - 1, today.year, today.year + 1}, reverse=True)

    open_count = base_qs.filter(status="open").count()
    paid_count = base_qs.filter(status="paid").count()
    open_sepa_qs = base_qs.filter(status="open", payment_method="sepa")
    open_sepa_count = open_sepa_qs.count()
    open_sepa_sum = open_sepa_qs.aggregate(s=Sum("amount"))["s"] or Decimal("0.00")
    total_paid_sum = base_qs.filter(status="paid").aggregate(s=Sum("amount"))["s"] or Decimal("0.00")
    total_open_sum = base_qs.filter(status="open").aggregate(s=Sum("amount"))["s"] or Decimal("0.00")

    gen_preview = preview_membership_fees(year) if (can_write and not show_all_years) else None
    cfg = FinanceSettings.get_solo()
    default_collection_date = today + timedelta(days=5)

    return render(request, "finance_kit/fees.html", {
        "year": year,
        "show_all_years": show_all_years,
        "available_years": available_years,
        "fees": fees,
        "open_count": open_count,
        "paid_count": paid_count,
        "open_sepa_count": open_sepa_count,
        "open_sepa_sum": open_sepa_sum,
        "total_paid_sum": total_paid_sum,
        "total_open_sum": total_open_sum,
        "tariffs": list(MembershipTariff.objects.all()),
        "q": q,
        "status_filter": status_filter,
        "tariff_filter": tariff_filter,
        "payment_filter": payment_filter,
        "person_ref_filter": person_ref_filter,
        "gen_preview": gen_preview,
        "cfg": cfg,
        "default_collection_date": default_collection_date,
        "domain_opts": get_domain_options(),
        "can_write": can_write,
        "active_tab": "fees",
    })


@login_required
def fees_sepa_xml_view(request):
    if not _has_finance_access(request.user, write=True):
        return HttpResponseForbidden("Schreibzugriff verweigert.")
    today = timezone.localdate()
    try:
        year = int(request.POST.get("year") or request.GET.get("year") or today.year)
    except ValueError:
        year = today.year
    raw_cdate = (request.POST.get("collection_date") or request.GET.get("collection_date") or "").strip()
    try:
        collection_date = _date.fromisoformat(raw_cdate) if raw_cdate else (today + timedelta(days=5))
    except ValueError:
        collection_date = today + timedelta(days=5)
    seq_type = (request.POST.get("sequence_type") or request.GET.get("sequence_type") or "RCUR").strip().upper()

    cfg = FinanceSettings.get_solo()
    open_sepa_fees = list(MembershipFee.objects.filter(year=year, status="open", payment_method="sepa").order_by("person_name", "id"))
    result = build_sepa_direct_debit_xml(cfg, open_sepa_fees, collection_date=collection_date, sequence_type=seq_type)
    if not result["ok"]:
        for err in result["errors"]:
            messages.error(request, err)
        return redirect(f"/finance/fees/?year={year}")

    now = timezone.now()
    batch_ref = result["batch_ref"]
    for item in result["included"]:
        f = item["fee"]
        f.sepa_batch_ref = batch_ref
        f.sepa_exported_at = now
        f.save(update_fields=["sepa_batch_ref", "sepa_exported_at"])

    resp = HttpResponse(result["xml"], content_type="application/xml; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="sepa-lastschrift-{year}-{batch_ref}.xml"'
    return resp


@login_required
@require_POST
def ledger_import_csv_view(request):
    if not _has_finance_access(request.user, write=True):
        return HttpResponseForbidden("Kein Zugriff.")
    f = request.FILES.get("csv_file")
    if not f:
        request.session["finance_import_feedback"] = {
            "level": "danger",
            "title": "CSV-Import fehlgeschlagen",
            "text": "Bitte eine CSV-Datei auswählen.",
        }
        return redirect("finance_kit:ledger")
    fname = getattr(f, "name", "bank.csv")
    text = f.read().decode("utf-8-sig", errors="replace")
    batch_label = f"{timezone.localtime():%Y-%m-%d %H:%M} · {fname}"[:80]
    created, skipped = import_bank_csv(
        text,
        account_ref=(request.POST.get("account_ref") or "").strip(),
        user=request.user,
        batch_label=batch_label,
    )
    if created > 0:
        msg = f"Bank-CSV „{fname}“ erfolgreich eingelesen: {created} neue Buchung(en) angelegt, {skipped} Duplikat(e)/Leerzeilen übersprungen."
        request.session["finance_import_feedback"] = {"level": "success", "title": "CSV-Import erfolgreich", "text": msg}
        messages.success(request, msg)
    else:
        msg = f"Bank-CSV „{fname}“ geprüft: Keine neuen Buchungen angelegt ({skipped} bereits vorhanden oder ohne gültigen Betrag)."
        request.session["finance_import_feedback"] = {"level": "info", "title": "CSV-Import — keine neuen Einträge", "text": msg}
        messages.info(request, msg)
    return redirect("finance_kit:ledger")


@login_required
@require_POST
def ledger_import_einvoice_view(request):
    from datetime import timedelta
    if not _has_finance_access(request.user, write=True):
        return HttpResponseForbidden("Kein Zugriff.")
    f = request.FILES.get("einvoice_file")
    if not f:
        request.session["finance_import_feedback"] = {
            "level": "danger",
            "title": "E-Rechnung nicht geladen",
            "text": "Bitte eine ZUGFeRD-PDF oder XRechnung-XML auswählen.",
        }
        return redirect("finance_kit:ledger")
    fname = getattr(f, "name", "einvoice")
    raw = f.read()
    from .einvoice import parse_einvoice_file_with_error
    parsed, err = parse_einvoice_file_with_error(raw, filename=fname)
    if not parsed:
        msg = f"Datei „{fname}“ konnte nicht als E-Rechnung eingelesen werden: {err}"
        request.session["finance_import_feedback"] = {"level": "danger", "title": "E-Rechnung-Import fehlgeschlagen", "text": msg}
        messages.error(request, msg)
        return redirect("finance_kit:ledger")

    sref = f"einvoice:{parsed['signature']}"
    existing_exact = LedgerEntry.objects.filter(source_ref=sref).first()
    if existing_exact:
        msg = (
            f"Diese E-Rechnung ({parsed['invoice_number'] or fname} · {parsed['seller_name']} · {parsed['total_gross']:.2f} €) "
            f"wurde bereits zuvor als Beleg „{existing_exact.receipt_number or existing_exact.id}“ im Buchungsjournal erfasst."
        )
        request.session["finance_import_feedback"] = {"level": "info", "title": "E-Rechnung bereits vorhanden", "text": msg}
        messages.info(request, msg)
        return redirect("finance_kit:ledger")

    # Smart match: if an active expense without receipt with same amount within ±14 days already exists (e.g. from bank CSV), attach receipt instead of duplicating!
    d_from = parsed["issue_date"] - timedelta(days=14)
    d_to = parsed["issue_date"] + timedelta(days=14)
    matched = (
        LedgerEntry.objects.filter(
            is_cancelled=False,
            entry_type="expense",
            amount=parsed["total_gross"],
            date__range=(d_from, d_to),
            receipt_file="",
        )
        .order_by("date")
        .first()
    )
    f.seek(0)
    if matched:
        matched.receipt_file = f
        update_fields = ["receipt_file"]
        if parsed["invoice_number"] and (not matched.receipt_number or matched.receipt_number.startswith("BEL-")):
            matched.receipt_number = parsed["invoice_number"][:60]
            update_fields.append("receipt_number")
        if parsed["seller_name"] and not matched.person_name:
            matched.person_name = parsed["seller_name"][:140]
            update_fields.append("person_name")
        matched.save(update_fields=update_fields)
        msg = (
            f"{parsed['format_label']} „{fname}“ erfolgreich mit bestehender Buchung vom {matched.date:%d.%m.%Y} "
            f"({parsed['total_gross']:.2f} €, {parsed['seller_name']}) verknüpft und als Beleg angehängt — keine Doppelbuchung."
        )
        request.session["finance_import_feedback"] = {"level": "success", "title": "E-Rechnung an bestehende Buchung angehängt", "text": msg}
        messages.success(request, msg)
        return redirect("finance_kit:ledger")

    account_ref = (request.POST.get("account_ref") or "").strip()[:64]
    entry = LedgerEntry.objects.create(
        source_ref=sref,
        date=parsed["issue_date"],
        entry_type="expense",
        sphere="ideell",
        amount=parsed["total_gross"],
        tax_rate=parsed["tax_rate"],
        description=parsed["description"],
        category_name="E-Rechnung (Eingang)",
        receipt_number=parsed["invoice_number"] or next_doc_number("BEL", LedgerEntry, "receipt_number"),
        receipt_file=f,
        account_ref=account_ref,
        person_name=parsed["seller_name"],
        import_batch=f"{timezone.localtime():%Y-%m-%d %H:%M} · {fname}"[:80],
        created_by=request.user,
    )
    msg = (
        f"{parsed['format_label']} „{fname}“ erfolgreich eingelesen: {entry.receipt_number} · "
        f"{parsed['seller_name']} · {parsed['total_gross']:.2f} € (als neue Ausgabe inkl. Beleg im Buchungsjournal gespeichert)."
    )
    request.session["finance_import_feedback"] = {"level": "success", "title": "E-Rechnung erfolgreich eingelesen", "text": msg}
    messages.success(request, msg)
    return redirect("finance_kit:ledger")


@login_required
def audit_view(request):
    if not _has_finance_access(request.user):
        return HttpResponseForbidden("Kein Zugriff.")
    can_write = _has_finance_access(request.user, write=True, audit_write=True)
    year = int(request.GET.get("year") or request.POST.get("year") or timezone.localdate().year)
    if request.method == "POST":
        if not can_write:
            return HttpResponseForbidden("Schreibzugriff verweigert.")
        AuditReport.objects.create(
            year=year,
            auditor_1=(request.POST.get("auditor_1") or "Kassenprüfer 1").strip()[:120],
            auditor_2=(request.POST.get("auditor_2") or "").strip()[:120],
            audit_date=request.POST.get("audit_date") or timezone.localdate(),
            result=request.POST.get("result") if request.POST.get("result") in ("ok", "notes") else "ok",
            findings=(request.POST.get("findings") or "").strip(),
        )
        messages.success(request, f"Kassenprüfungsbericht {year} gespeichert.")
        return redirect(f"{request.path}?year={year}")
    return render(request, "finance_kit/audit.html", {
        "year": year,
        "findings": get_audit_findings(year),
        "reports": AuditReport.objects.filter(year=year),
        "can_write": can_write,
        "active_tab": "audit",
    })


@login_required
def audit_report_pdf_view(request, pk):
    if not _has_finance_access(request.user):
        return HttpResponseForbidden("Kein Zugriff.")
    rep = get_object_or_404(AuditReport, pk=pk)
    return _render_pdf_or_html(
        "finance_kit/audit_report_pdf.html",
        {
            "report": rep,
            "cfg": FinanceSettings.get_solo(),
            "findings": get_audit_findings(rep.year),
            "spheres": get_sphere_summary(year=rep.year),
        },
        f"kassenpruefung-{rep.year}.pdf",
    )


@login_required
def incoming_invoices_view(request):
    if not _has_finance_access(request.user, write=(request.method == "POST")):
        return HttpResponseForbidden("Keine Berechtigung für Finanzen.")
    cfg = FinanceSettings.get_solo()
    can_write = _has_finance_access(request.user, write=True)

    if request.method == "POST":
        action = (request.POST.get("action") or "create").strip()
        if action == "delete":
            inv = get_object_or_404(IncomingInvoice, pk=request.POST.get("pk"))
            if inv.ledger_entry_id:
                messages.error(request, "Bereits verbuchte Eingangsrechnung kann nicht gelöscht werden (GoBD).")
            else:
                inv.delete()
                messages.success(request, "Eingangsrechnung gelöscht.")
            return redirect("finance_kit:incoming_invoices")
        if action == "cancel":
            inv = get_object_or_404(IncomingInvoice, pk=request.POST.get("pk"))
            inv.status = "cancelled"
            inv.save(update_fields=["status"])
            if inv.ledger_entry_id and not inv.ledger_entry.is_cancelled:
                cancel_ledger_entry(inv.ledger_entry, user=request.user)
            messages.info(request, f"Eingangsrechnung {inv.invoice_number or inv.id} storniert.")
            return redirect("finance_kit:incoming_invoices")

        uploaded = request.FILES.get("receipt_file")
        parsed = None
        if uploaded:
            try:
                from .einvoice import parse_einvoice_file
                raw_bytes = uploaded.read()
                uploaded.seek(0)
                parsed = parse_einvoice_file(raw_bytes, uploaded.name or "")
            except Exception:
                parsed = None

        supplier_name = (request.POST.get("supplier_name") or (parsed.get("seller_name") if parsed else "") or "").strip()[:160]
        invoice_number = (request.POST.get("invoice_number") or (parsed.get("doc_number") if parsed else "") or "").strip()[:80]
        raw_inv_date = (request.POST.get("invoice_date") or "").strip()
        inv_date = _date.fromisoformat(raw_inv_date) if raw_inv_date else ((parsed.get("issue_date") if parsed else None) or timezone.localdate())
        raw_due_date = (request.POST.get("due_date") or "").strip()
        due_date = _date.fromisoformat(raw_due_date) if raw_due_date else ((parsed.get("due_date") if parsed else None) or (inv_date + timedelta(days=14)))

        raw_gross = (request.POST.get("amount_gross") or "").strip()
        raw_net = (request.POST.get("amount_net") or "").strip()
        amount_gross = _dec(raw_gross) if raw_gross else (_dec(parsed.get("amount_gross")) if parsed and parsed.get("amount_gross") else Decimal("0.00"))
        amount_net = _dec(raw_net) if raw_net else Decimal("0.00")
        raw_tax = (request.POST.get("tax_rate") or "").strip()
        tax_rate = _dec(raw_tax, cfg.default_vat_rate) if raw_tax else (Decimal("0.00") if cfg.small_business_rule else (cfg.default_vat_rate or Decimal("19.00")))

        if not supplier_name:
            messages.error(request, "Bitte Lieferant angeben (oder gültige E-Rechnung hochladen).")
            return redirect("finance_kit:incoming_invoices")

        inv = IncomingInvoice.objects.create(
            invoice_number=invoice_number,
            supplier_name=supplier_name,
            invoice_date=inv_date,
            due_date=due_date,
            amount_net=amount_net,
            tax_rate=tax_rate,
            amount_gross=amount_gross,
            category_name=(request.POST.get("category_name") or "Wareneinkauf / Lieferant").strip()[:80],
            receipt_file=uploaded if uploaded else None,
            notes=(request.POST.get("notes") or "").strip(),
        )
        if request.POST.get("mark_paid") == "1":
            book_incoming_invoice_paid(inv, user=request.user)
            messages.success(request, f"Eingangsrechnung „{inv.supplier_name}“ erfasst & direkt als bezahlt verbucht.")
        else:
            messages.success(request, f"Eingangsrechnung „{inv.supplier_name}“ ({inv.amount_gross:.2f} €) erfasst.")
        return redirect("finance_kit:incoming_invoices")

    status_filter = (request.GET.get("status") or "all").strip()
    q = (request.GET.get("q") or "").strip()
    today = timezone.localdate()

    qs = IncomingInvoice.objects.select_related("ledger_entry")
    if q:
        qs = qs.filter(Q(supplier_name__icontains=q) | Q(invoice_number__icontains=q) | Q(category_name__icontains=q))
    if status_filter == "open":
        qs = qs.filter(status="open")
    elif status_filter == "overdue":
        qs = qs.filter(status="open", due_date__lt=today)
    elif status_filter == "paid":
        qs = qs.filter(status="paid")

    open_qs = IncomingInvoice.objects.filter(status="open")
    open_sum = open_qs.aggregate(s=Sum("amount_gross"))["s"] or Decimal("0.00")
    overdue_count = open_qs.filter(due_date__lt=today).count()

    return render(request, "finance_kit/incoming_invoices.html", {
        "cfg": cfg,
        "active_tab": "incoming",
        "can_write": can_write,
        "invoices": list(qs[:150]),
        "status_filter": status_filter,
        "q": q,
        "open_count": open_qs.count(),
        "open_sum": open_sum,
        "overdue_count": overdue_count,
        "today": today,
    })


@login_required
@require_POST
def incoming_invoice_pay_view(request, pk):
    if not _has_finance_access(request.user, write=True):
        return HttpResponseForbidden("Keine Berechtigung für Finanzen.")
    inv = get_object_or_404(IncomingInvoice, pk=pk)
    raw_pdate = (request.POST.get("paid_date") or "").strip()
    pdate = _date.fromisoformat(raw_pdate) if raw_pdate else timezone.localdate()
    book_incoming_invoice_paid(inv, user=request.user, paid_date=pdate)
    messages.success(request, f"Eingangsrechnung {inv.invoice_number or inv.id} als bezahlt im Journal verbucht.")
    return redirect("finance_kit:incoming_invoices")


@login_required
def taxes_view(request):
    if not _has_finance_access(request.user, write=False):
        return HttpResponseForbidden("Keine Berechtigung für Finanzen.")
    cfg = FinanceSettings.get_solo()
    now = timezone.localdate()
    try:
        year = int(request.GET.get("year") or now.year)
    except ValueError:
        year = now.year
    period_type = (request.GET.get("period_type") or "year").strip()
    if period_type not in ("year", "quarter", "month"):
        period_type = "year"
    try:
        period_value = int(request.GET.get("period_value") or (now.month if period_type == "month" else ((now.month - 1) // 3 + 1)))
    except ValueError:
        period_value = 1

    summary = calculate_tax_summary(year=year, period_type=period_type, period_value=period_value)
    return render(request, "finance_kit/taxes.html", {
        "cfg": cfg,
        "active_tab": "taxes",
        "summary": summary,
        "year_choices": [now.year - 2, now.year - 1, now.year, now.year + 1],
        "quarter_choices": [(1, "Q1 (Jan–Mär)"), (2, "Q2 (Apr–Jun)"), (3, "Q3 (Jul–Sep)"), (4, "Q4 (Okt–Dez)")],
        "month_choices": [(m, f"{m:02d}") for m in range(1, 13)],
    })


@login_required
def taxes_csv_view(request):
    if not _has_finance_access(request.user, write=False):
        return HttpResponseForbidden("Keine Berechtigung für Finanzen.")
    now = timezone.localdate()
    try:
        year = int(request.GET.get("year") or now.year)
    except ValueError:
        year = now.year
    period_type = (request.GET.get("period_type") or "year").strip()
    try:
        period_value = int(request.GET.get("period_value") or 1)
    except ValueError:
        period_value = 1

    summary = calculate_tax_summary(year=year, period_type=period_type, period_value=period_value)
    resp = HttpResponse(content_type="text/csv; charset=utf-8")
    fname = f"steuer_export_{year}_{period_type}_{period_value}.csv"
    resp["Content-Disposition"] = f'attachment; filename="{fname}"'
    resp.write("\ufeff")
    w = csv.writer(resp, delimiter=";")
    w.writerow(["Datum", "Typ", "Belegnummer", "Kategorie", "Beschreibung", "Steuersatz (%)", "Netto", "MwSt / Vorsteuer", "Brutto", "Person / Lieferant"])
    for e in summary["entries"]:
        amt = e.amount or Decimal("0.00")
        rate = e.tax_rate or Decimal("0.00")
        factor = Decimal("1.00") + (rate / Decimal("100.00"))
        net = (amt / factor).quantize(Decimal("0.01")) if rate > 0 else amt
        vat = (amt - net).quantize(Decimal("0.01")) if rate > 0 else Decimal("0.00")
        w.writerow([
            e.date.strftime("%d.%m.%Y"),
            e.get_entry_type_display(),
            e.receipt_number,
            e.category_name,
            e.description,
            f"{rate:.2f}".replace(".", ","),
            f"{net:.2f}".replace(".", ","),
            f"{vat:.2f}".replace(".", ","),
            f"{amt:.2f}".replace(".", ","),
            e.person_name,
        ])
    return resp
