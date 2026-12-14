from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal
from xml.etree import ElementTree as ET

from django.apps import apps
from django.utils import timezone

NS_PAIN008 = "urn:iso:std:iso:20022:tech:xsd:pain.008.001.02"

_UMLAUT_MAP = str.maketrans({
    "ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss",
    "Ä": "Ae", "Ö": "Oe", "Ü": "Ue",
})


def clean_iban(raw: str) -> str:
    return re.sub(r"\s+", "", str(raw or "")).upper()


def validate_iban(raw: str) -> bool:
    iban = clean_iban(raw)
    if len(iban) < 15 or len(iban) > 34:
        return False
    if not re.match(r"^[A-Z]{2}\d{2}[A-Z0-9]+$", iban):
        return False
    rearranged = iban[4:] + iban[:4]
    numeric = "".join(str(ord(ch) - 55) if ch.isalpha() else ch for ch in rearranged)
    return int(numeric) % 97 == 1


def _sepa_text(raw: str, max_len: int = 70) -> str:
    txt = str(raw or "").translate(_UMLAUT_MAP)
    txt = re.sub(r"[^A-Za-z0-9/\-?:().,'+ ]+", " ", txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt[:max_len] or "N/A"


def _sub(parent: ET.Element, tag: str, text: str | None = None, attrib: dict | None = None) -> ET.Element:
    el = ET.SubElement(parent, f"{{{NS_PAIN008}}}{tag}", attrib or {})
    if text is not None:
        el.text = text
    return el


def build_sepa_direct_debit_xml(
    cfg,
    fees,
    collection_date: date,
    sequence_type: str = "RCUR",
    batch_ref: str = "",
) -> dict:
    """Erzeugt eine SEPA-Basislastschrift (pain.008.001.02) für offene SEPA-Mitgliedsbeiträge."""
    creditor_name = _sepa_text(getattr(cfg, "org_name", "") or "Verein", 70)
    creditor_iban = clean_iban(getattr(cfg, "iban", ""))
    creditor_bic = re.sub(r"\s+", "", str(getattr(cfg, "bic", "") or "")).upper()
    creditor_id = re.sub(r"\s+", "", str(getattr(cfg, "sepa_creditor_id", "") or "")).upper()

    errors = []
    if not validate_iban(creditor_iban):
        errors.append("Vereins-IBAN in Finanzen → Stammdaten fehlt oder ist ungültig.")
    if not creditor_id:
        errors.append("SEPA-Gläubiger-ID in Finanzen → Stammdaten fehlt.")

    if errors:
        return {"ok": False, "errors": errors, "xml": b"", "included": [], "skipped": [], "batch_ref": ""}

    person_map = {}
    if apps.is_installed("domain_kit"):
        from domain_kit.models import Person
        pids = []
        for f in fees:
            if f.person_ref.startswith("person:"):
                raw_id = f.person_ref.split(":", 1)[1]
                if raw_id.isdigit():
                    pids.append(int(raw_id))
        if pids:
            person_map = {p.id: p for p in Person.objects.filter(pk__in=pids)}

    included = []
    skipped = []
    for f in fees:
        if f.status == "paid":
            continue
        if f.amount <= Decimal("0.00"):
            skipped.append({"fee": f, "reason": "Betrag ist 0,00 €"})
            continue
        pid = int(f.person_ref.split(":", 1)[1]) if f.person_ref.startswith("person:") and f.person_ref.split(":", 1)[1].isdigit() else None
        p = person_map.get(pid) if pid else None
        if not p:
            skipped.append({"fee": f, "reason": "Verknüpfte Person nicht gefunden"})
            continue
        if not p.sepa_mandate_active:
            skipped.append({"fee": f, "reason": "Kein aktives SEPA-Mandat"})
            continue
        iban = clean_iban(p.iban)
        if not validate_iban(iban):
            skipped.append({"fee": f, "reason": "IBAN fehlt oder ungültig"})
            continue
        m_ref = (p.sepa_mandate_ref or f"M-{p.id:05d}").strip()[:35]
        m_date = p.sepa_mandate_date or p.member_since or timezone.localdate()
        holder = (p.account_holder or p.full_name or f.person_name).strip()
        bic = re.sub(r"\s+", "", str(p.bic or "")).upper()
        included.append({
            "fee": f,
            "person": p,
            "iban": iban,
            "bic": bic,
            "mandate_ref": _sepa_text(m_ref, 35),
            "mandate_date": m_date,
            "holder": _sepa_text(holder, 70),
        })

    if not included:
        return {
            "ok": False,
            "errors": ["Keine einzugsfähigen SEPA-Beiträge gefunden."],
            "xml": b"",
            "included": [],
            "skipped": skipped,
            "batch_ref": "",
        }

    now = timezone.localtime()
    if not batch_ref:
        batch_ref = f"SEPA-{now.strftime('%Y%m%d-%H%M%S')}"
    msg_id = _sepa_text(batch_ref, 35)
    seq = sequence_type if sequence_type in ("FRST", "RCUR", "OOFF", "FNAL") else "RCUR"
    total_sum = sum((item["fee"].amount for item in included), Decimal("0.00"))
    remit_tpl = (getattr(cfg, "sepa_remittance_template", "") or "Mitgliedsbeitrag {year} ({tariff})").strip()

    ET.register_namespace("", NS_PAIN008)
    doc = ET.Element(f"{{{NS_PAIN008}}}Document")
    root = _sub(doc, "CstmrDrctDbtInitn")

    grp = _sub(root, "GrpHdr")
    _sub(grp, "MsgId", msg_id)
    _sub(grp, "CreDtTm", now.strftime("%Y-%m-%dT%H:%M:%S"))
    _sub(grp, "NbOfTxs", str(len(included)))
    _sub(grp, "CtrlSum", f"{total_sum:.2f}")
    initg = _sub(grp, "InitgPty")
    _sub(initg, "Nm", creditor_name)

    pmt = _sub(root, "PmtInf")
    _sub(pmt, "PmtInfId", _sepa_text(f"{msg_id}-P1", 35))
    _sub(pmt, "PmtMtd", "DD")
    _sub(pmt, "BtchBookg", "true")
    _sub(pmt, "NbOfTxs", str(len(included)))
    _sub(pmt, "CtrlSum", f"{total_sum:.2f}")

    pmt_tp = _sub(pmt, "PmtTpInf")
    svc = _sub(pmt_tp, "SvcLvl")
    _sub(svc, "Cd", "SEPA")
    lcl = _sub(pmt_tp, "LclInstrm")
    _sub(lcl, "Cd", "CORE")
    _sub(pmt_tp, "SeqTp", seq)

    _sub(pmt, "ReqdColltnDt", collection_date.strftime("%Y-%m-%d"))

    cdtr = _sub(pmt, "Cdtr")
    _sub(cdtr, "Nm", creditor_name)
    cdtr_acct = _sub(pmt, "CdtrAcct")
    cdtr_acct_id = _sub(cdtr_acct, "Id")
    _sub(cdtr_acct_id, "IBAN", creditor_iban)
    cdtr_agt = _sub(pmt, "CdtrAgt")
    cdtr_fi = _sub(cdtr_agt, "FinInstnId")
    if creditor_bic:
        _sub(cdtr_fi, "BIC", creditor_bic)
    else:
        othr_fi = _sub(cdtr_fi, "Othr")
        _sub(othr_fi, "Id", "NOTPROVIDED")
    _sub(pmt, "ChrgBr", "SLEV")

    cdtr_schme = _sub(pmt, "CdtrSchmeId")
    cs_id = _sub(cdtr_schme, "Id")
    prvt = _sub(cs_id, "PrvtId")
    othr = _sub(prvt, "Othr")
    _sub(othr, "Id", creditor_id)
    schme_nm = _sub(othr, "SchmeNm")
    _sub(schme_nm, "Prtry", "SEPA")

    for idx, item in enumerate(included, start=1):
        fee = item["fee"]
        tx = _sub(pmt, "DrctDbtTxInf")
        pmt_id = _sub(tx, "PmtId")
        _sub(pmt_id, "EndToEndId", _sepa_text(f"MB-{fee.year}-{fee.id}-{idx}", 35))
        _sub(tx, "InstdAmt", f"{fee.amount:.2f}", {"Ccy": "EUR"})

        dd_tx = _sub(tx, "DrctDbtTx")
        mndt = _sub(dd_tx, "MndtRltdInf")
        _sub(mndt, "MndtId", item["mandate_ref"])
        _sub(mndt, "DtOfSgntr", item["mandate_date"].strftime("%Y-%m-%d"))

        dbtr_agt = _sub(tx, "DbtrAgt")
        dbtr_fi = _sub(dbtr_agt, "FinInstnId")
        if item["bic"]:
            _sub(dbtr_fi, "BIC", item["bic"])
        else:
            othr_dbtr = _sub(dbtr_fi, "Othr")
            _sub(othr_dbtr, "Id", "NOTPROVIDED")

        dbtr = _sub(tx, "Dbtr")
        _sub(dbtr, "Nm", item["holder"])
        dbtr_acct = _sub(tx, "DbtrAcct")
        dbtr_acct_id = _sub(dbtr_acct, "Id")
        _sub(dbtr_acct_id, "IBAN", item["iban"])

        rmt = _sub(tx, "RmtInf")
        try:
            remit = remit_tpl.format(year=fee.year, tariff=fee.tariff_label or "Mitglied", name=fee.person_name)
        except Exception:
            remit = f"Mitgliedsbeitrag {fee.year}"
        _sub(rmt, "Ustrd", _sepa_text(remit, 140))

    xml_bytes = ET.tostring(doc, encoding="utf-8", xml_declaration=True)
    return {
        "ok": True,
        "errors": [],
        "xml": xml_bytes,
        "included": included,
        "skipped": skipped,
        "batch_ref": msg_id,
        "total_sum": total_sum,
    }
