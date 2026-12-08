"""ZUGFeRD 2.x / Factur-X 1.0 (EN 16931 / Comfort) XML generator, PDF embedder & E-Invoice parser.

Zero-dependency XML generation & parsing (stdlib xml.etree.ElementTree).
PDF attachment embedding & extraction uses pypdf (graceful fallback if unavailable).
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import hashlib
import io
import re
import xml.etree.ElementTree as ET

NS_RSM = "urn:un:unece:uncefact:data:standard:CrossIndustryInvoice:100"
NS_RAM = "urn:un:unece:uncefact:data:standard:ReusableAggregateBusinessInformationEntity:100"
NS_QDT = "urn:un:unece:uncefact:data:standard:QualifiedDataType:100"
NS_UDT = "urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100"

EN16931_GUIDELINE_URN = "urn:cen.eu:en16931:2017"


def _fmt_dec(val, places: int = 2) -> str:
    try:
        d = Decimal(str(val or "0"))
    except (InvalidOperation, ValueError):
        d = Decimal("0")
    q = Decimal("10") ** (-places)
    return f"{d.quantize(q):f}"


def _parse_address_text(raw: str, default_country: str = "DE") -> tuple[str, str, str, str]:
    """Extract (street, postcode, city, country) heuristically from freeform address text."""
    lines = [ln.strip() for ln in (raw or "").splitlines() if ln.strip()]
    street = ""
    postcode = ""
    city = ""
    country = (default_country or "DE").strip().upper()[:2] or "DE"
    plz_re = re.compile(r"\b(\d{4,5})\s+([A-Za-zÄÖÜäöüß\-\.\s]{2,})$")
    for ln in lines:
        m = plz_re.search(ln)
        if m and not postcode:
            postcode = m.group(1).strip()
            city = m.group(2).strip()
        elif not street:
            street = ln
    if not street and lines:
        street = lines[0]
    return street[:160], postcode[:16], city[:80], country


def _el(parent, tag: str, text: str | None = None, attrib: dict | None = None):
    node = ET.SubElement(parent, tag, attrib or {})
    if text is not None:
        node.text = str(text)
    return node


def build_en16931_xml(doc, cfg) -> bytes:
    """Build ZUGFeRD 2.x / Factur-X 1.0 (EN 16931 / Comfort) CrossIndustryInvoice XML."""
    ET.register_namespace("rsm", NS_RSM)
    ET.register_namespace("ram", NS_RAM)
    ET.register_namespace("qdt", NS_QDT)
    ET.register_namespace("udt", NS_UDT)

    root = ET.Element(f"{{{NS_RSM}}}CrossIndustryInvoice")

    # 1. ExchangedDocumentContext (EN 16931 / Comfort)
    ctx = _el(root, f"{{{NS_RSM}}}ExchangedDocumentContext")
    guide = _el(ctx, f"{{{NS_RAM}}}GuidelineSpecifiedDocumentContextParameter")
    _el(guide, f"{{{NS_RAM}}}ID", EN16931_GUIDELINE_URN)

    # 2. ExchangedDocument
    ex_doc = _el(root, f"{{{NS_RSM}}}ExchangedDocument")
    _el(ex_doc, f"{{{NS_RAM}}}ID", (doc.doc_number or str(doc.id))[:40])
    type_code = "381" if doc.doc_type == "credit_note" else "380"
    _el(ex_doc, f"{{{NS_RAM}}}TypeCode", type_code)
    idt = _el(ex_doc, f"{{{NS_RAM}}}IssueDateTime")
    issue_d = doc.issue_date or date.today()
    _el(idt, f"{{{NS_UDT}}}DateTimeString", issue_d.strftime("%Y%m%d"), {"format": "102"})

    if doc.notes:
        note = _el(ex_doc, f"{{{NS_RAM}}}IncludedNote")
        _el(note, f"{{{NS_RAM}}}Content", doc.notes.strip()[:500])

    is_small_biz = bool(getattr(cfg, "small_business_rule", False))
    tax_rate = Decimal(str(doc.tax_rate or "0.00"))
    tax_cat = "E" if (is_small_biz or tax_rate <= Decimal("0.00")) else "S"
    exemption_reason = (
        "Kein Ausweis von Umsatzsteuer gemäß § 19 UStG (Kleinunternehmerregelung)."
        if is_small_biz
        else ("Steuerbefreite Leistung." if tax_cat == "E" else "")
    )

    # 3. SupplyChainTradeTransaction
    tx = _el(root, f"{{{NS_RSM}}}SupplyChainTradeTransaction")

    # 3a. Line Items
    raw_lines = doc.lines_json if isinstance(doc.lines_json, list) and doc.lines_json else []
    if not raw_lines:
        raw_lines = [{
            "description": doc.subject or "Leistung",
            "qty": "1",
            "unit_price": _fmt_dec(doc.total_net),
            "line_total": _fmt_dec(doc.total_net),
        }]

    line_total_sum = Decimal("0.00")
    for idx, ln in enumerate(raw_lines, start=1):
        try:
            qty = Decimal(str(ln.get("qty") or "1"))
        except (InvalidOperation, ValueError):
            qty = Decimal("1")
        try:
            unit_p = Decimal(str(ln.get("unit_price") or ln.get("price") or doc.total_net or "0"))
        except (InvalidOperation, ValueError):
            unit_p = Decimal("0.00")
        try:
            l_tot = Decimal(str(ln.get("line_total"))) if ln.get("line_total") is not None else (qty * unit_p).quantize(Decimal("0.01"))
        except (InvalidOperation, ValueError):
            l_tot = (qty * unit_p).quantize(Decimal("0.01"))
        line_total_sum += l_tot

        li = _el(tx, f"{{{NS_RAM}}}IncludedSupplyChainTradeLineItem")
        adld = _el(li, f"{{{NS_RAM}}}AssociatedDocumentLineDocument")
        _el(adld, f"{{{NS_RAM}}}LineID", str(idx))
        prod = _el(li, f"{{{NS_RAM}}}SpecifiedTradeProduct")
        _el(prod, f"{{{NS_RAM}}}Name", str(ln.get("description") or doc.subject or "Leistung")[:200])

        l_agr = _el(li, f"{{{NS_RAM}}}SpecifiedLineTradeAgreement")
        net_p = _el(l_agr, f"{{{NS_RAM}}}NetPriceProductTradePrice")
        _el(net_p, f"{{{NS_RAM}}}ChargeAmount", _fmt_dec(unit_p))

        l_del = _el(li, f"{{{NS_RAM}}}SpecifiedLineTradeDelivery")
        _el(l_del, f"{{{NS_RAM}}}BilledQuantity", _fmt_dec(qty, 4), {"unitCode": str(ln.get("unit_code") or "C62")})

        l_set = _el(li, f"{{{NS_RAM}}}SpecifiedLineTradeSettlement")
        l_tax = _el(l_set, f"{{{NS_RAM}}}ApplicableTradeTax")
        _el(l_tax, f"{{{NS_RAM}}}TypeCode", "VAT")
        _el(l_tax, f"{{{NS_RAM}}}CategoryCode", tax_cat)
        if tax_cat == "S":
            _el(l_tax, f"{{{NS_RAM}}}RateApplicablePercent", _fmt_dec(tax_rate))
        else:
            _el(l_tax, f"{{{NS_RAM}}}RateApplicablePercent", "0.00")
        l_sum = _el(l_set, f"{{{NS_RAM}}}SpecifiedTradeSettlementLineMonetarySummation")
        _el(l_sum, f"{{{NS_RAM}}}LineTotalAmount", _fmt_dec(l_tot))

    # 3b. ApplicableHeaderTradeAgreement (Seller & Buyer)
    agr = _el(tx, f"{{{NS_RAM}}}ApplicableHeaderTradeAgreement")
    if getattr(doc, "buyer_reference", ""):
        _el(agr, f"{{{NS_RAM}}}BuyerReference", doc.buyer_reference.strip()[:80])

    seller = _el(agr, f"{{{NS_RAM}}}SellerTradeParty")
    _el(seller, f"{{{NS_RAM}}}Name", (cfg.org_name or "Organisation")[:160])
    p_street, p_plz, p_city, p_country = _parse_address_text(cfg.org_address, getattr(cfg, "org_country", "DE"))
    s_street = (getattr(cfg, "org_street", "") or p_street).strip()
    s_plz = (getattr(cfg, "org_postcode", "") or p_plz).strip()
    s_city = (getattr(cfg, "org_city", "") or p_city).strip()
    s_country = (getattr(cfg, "org_country", "") or p_country or "DE").strip().upper()[:2]
    s_addr = _el(seller, f"{{{NS_RAM}}}PostalTradeAddress")
    if s_plz:
        _el(s_addr, f"{{{NS_RAM}}}PostcodeCode", s_plz)
    if s_street:
        _el(s_addr, f"{{{NS_RAM}}}LineOne", s_street)
    if s_city:
        _el(s_addr, f"{{{NS_RAM}}}CityName", s_city)
    _el(s_addr, f"{{{NS_RAM}}}CountryID", s_country)
    if getattr(cfg, "org_email", ""):
        s_uri = _el(seller, f"{{{NS_RAM}}}URIUniversalCommunication")
        _el(s_uri, f"{{{NS_RAM}}}URIID", cfg.org_email.strip(), {"schemeID": "EM"})
    if getattr(cfg, "vat_id", ""):
        tr_va = _el(seller, f"{{{NS_RAM}}}SpecifiedTaxRegistration")
        _el(tr_va, f"{{{NS_RAM}}}ID", cfg.vat_id.strip(), {"schemeID": "VA"})
    if getattr(cfg, "tax_number", ""):
        tr_fc = _el(seller, f"{{{NS_RAM}}}SpecifiedTaxRegistration")
        _el(tr_fc, f"{{{NS_RAM}}}ID", cfg.tax_number.strip(), {"schemeID": "FC"})

    buyer = _el(agr, f"{{{NS_RAM}}}BuyerTradeParty")
    _el(buyer, f"{{{NS_RAM}}}Name", (doc.recipient_name or "Empfänger")[:160])
    b_street, b_plz, b_city, b_country = _parse_address_text(doc.recipient_address, "DE")
    b_addr = _el(buyer, f"{{{NS_RAM}}}PostalTradeAddress")
    if b_plz:
        _el(b_addr, f"{{{NS_RAM}}}PostcodeCode", b_plz)
    if b_street:
        _el(b_addr, f"{{{NS_RAM}}}LineOne", b_street)
    if b_city:
        _el(b_addr, f"{{{NS_RAM}}}CityName", b_city)
    _el(b_addr, f"{{{NS_RAM}}}CountryID", b_country)
    if getattr(doc, "recipient_email", ""):
        b_uri = _el(buyer, f"{{{NS_RAM}}}URIUniversalCommunication")
        _el(b_uri, f"{{{NS_RAM}}}URIID", doc.recipient_email.strip(), {"schemeID": "EM"})

    # 3c. ApplicableHeaderTradeDelivery
    h_del = _el(tx, f"{{{NS_RAM}}}ApplicableHeaderTradeDelivery")
    occ = _el(h_del, f"{{{NS_RAM}}}ActualDeliverySupplyChainEvent")
    occ_dt = _el(occ, f"{{{NS_RAM}}}OccurrenceDateTime")
    _el(occ_dt, f"{{{NS_UDT}}}DateTimeString", issue_d.strftime("%Y%m%d"), {"format": "102"})

    # 3d. ApplicableHeaderTradeSettlement
    h_set = _el(tx, f"{{{NS_RAM}}}ApplicableHeaderTradeSettlement")
    _el(h_set, f"{{{NS_RAM}}}PaymentReference", (doc.doc_number or str(doc.id))[:40])
    _el(h_set, f"{{{NS_RAM}}}InvoiceCurrencyCode", "EUR")

    iban_clean = re.sub(r"\s+", "", getattr(cfg, "iban", "") or "")
    if iban_clean:
        pm = _el(h_set, f"{{{NS_RAM}}}SpecifiedTradeSettlementPaymentMeans")
        _el(pm, f"{{{NS_RAM}}}TypeCode", "58")
        acc = _el(pm, f"{{{NS_RAM}}}PayeePartyCreditorFinancialAccount")
        _el(acc, f"{{{NS_RAM}}}IBANID", iban_clean)
        bic_clean = re.sub(r"\s+", "", getattr(cfg, "bic", "") or "")
        if bic_clean:
            inst = _el(pm, f"{{{NS_RAM}}}PayeeSpecifiedCreditorFinancialInstitution")
            _el(inst, f"{{{NS_RAM}}}BICID", bic_clean)

    net_total = Decimal(str(doc.total_net or line_total_sum)).quantize(Decimal("0.01"))
    gross_total = Decimal(str(doc.total_gross or net_total)).quantize(Decimal("0.01"))
    tax_total = (gross_total - net_total).quantize(Decimal("0.01"))

    h_tax = _el(h_set, f"{{{NS_RAM}}}ApplicableTradeTax")
    _el(h_tax, f"{{{NS_RAM}}}CalculatedAmount", _fmt_dec(tax_total))
    _el(h_tax, f"{{{NS_RAM}}}TypeCode", "VAT")
    if exemption_reason:
        _el(h_tax, f"{{{NS_RAM}}}ExemptionReason", exemption_reason)
    _el(h_tax, f"{{{NS_RAM}}}BasisAmount", _fmt_dec(net_total))
    _el(h_tax, f"{{{NS_RAM}}}CategoryCode", tax_cat)
    _el(h_tax, f"{{{NS_RAM}}}RateApplicablePercent", _fmt_dec(tax_rate if tax_cat == "S" else Decimal("0.00")))

    if doc.due_date:
        terms = _el(h_set, f"{{{NS_RAM}}}SpecifiedTradePaymentTerms")
        ddt = _el(terms, f"{{{NS_RAM}}}DueDateDateTime")
        _el(ddt, f"{{{NS_UDT}}}DateTimeString", doc.due_date.strftime("%Y%m%d"), {"format": "102"})

    msum = _el(h_set, f"{{{NS_RAM}}}SpecifiedTradeSettlementHeaderMonetarySummation")
    _el(msum, f"{{{NS_RAM}}}LineTotalAmount", _fmt_dec(net_total))
    _el(msum, f"{{{NS_RAM}}}TaxBasisTotalAmount", _fmt_dec(net_total))
    _el(msum, f"{{{NS_RAM}}}TaxTotalAmount", _fmt_dec(tax_total), {"currencyID": "EUR"})
    _el(msum, f"{{{NS_RAM}}}GrandTotalAmount", _fmt_dec(gross_total))
    _el(msum, f"{{{NS_RAM}}}DuePayableAmount", _fmt_dec(gross_total))

    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def _build_facturx_xmp(filename: str = "factur-x.xml") -> bytes:
    xmp = f'''<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
  <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
    <rdf:Description rdf:about="" xmlns:fx="urn:factur-x:pdfa:CrossIndustryDocument:invoice:1p0#">
      <fx:DocumentType>INVOICE</fx:DocumentType>
      <fx:DocumentFileName>{filename}</fx:DocumentFileName>
      <fx:Version>1.0</fx:Version>
      <fx:ConformanceLevel>EN 16931</fx:ConformanceLevel>
    </rdf:Description>
  </rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>'''
    return xmp.encode("utf-8")


def embed_zugferd_xml_in_pdf(pdf_bytes: bytes, xml_bytes: bytes, filename: str = "factur-x.xml") -> bytes:
    """Embed EN 16931 factur-x.xml as PDF attachment + Factur-X XMP metadata via pypdf."""
    try:
        from pypdf import PdfReader, PdfWriter
        from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, TextStringObject
    except Exception:
        return pdf_bytes

    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        writer = PdfWriter()
        writer.append(reader)

        # Attach XML file
        writer.add_attachment(filename, xml_bytes)

        # Enrich EmbeddedFile Filespec with /AFRelationship /Alternative and /AF catalog array
        root_obj = writer.root_object
        names = root_obj.get("/Names")
        if names and "/EmbeddedFiles" in names:
            ef_tree = names["/EmbeddedFiles"].get_object()
            ef_names = ef_tree.get("/Names")
            if ef_names and len(ef_names) >= 2:
                filespec_ref = ef_names[1]
                filespec = filespec_ref.get_object()
                filespec[NameObject("/AFRelationship")] = NameObject("/Alternative")
                filespec[NameObject("/Desc")] = TextStringObject("ZUGFeRD / Factur-X EN 16931 E-Invoice XML")
                if "/EF" in filespec and "/F" in filespec["/EF"]:
                    ef_stream = filespec["/EF"]["/F"].get_object()
                    ef_stream[NameObject("/Subtype")] = NameObject("/text#2Fxml")
                root_obj[NameObject("/AF")] = ArrayObject([filespec_ref])

        # Attach Factur-X XMP metadata stream
        xmp_stream = DecodedStreamObject()
        xmp_stream.set_data(_build_facturx_xmp(filename))
        xmp_stream[NameObject("/Type")] = NameObject("/Metadata")
        xmp_stream[NameObject("/Subtype")] = NameObject("/XML")
        root_obj[NameObject("/Metadata")] = writer._add_object(xmp_stream)

        out = io.BytesIO()
        writer.write(out)
        return out.getvalue()
    except Exception:
        return pdf_bytes


def _collect_filespec_xml(fs_obj, results: list[tuple[str, bytes]]):
    """Extract (filename, bytes) from a PDF FileSpec dictionary if it looks like XML."""
    try:
        fs = fs_obj.get_object() if hasattr(fs_obj, "get_object") else fs_obj
        if not isinstance(fs, dict):
            return
        fname = str(fs.get("/UF") or fs.get("/F") or "").strip()
        ef = fs.get("/EF")
        if ef is None:
            return
        ef = ef.get_object() if hasattr(ef, "get_object") else ef
        stream_ref = ef.get("/UF") or ef.get("/F")
        if stream_ref is None:
            return
        stream = stream_ref.get_object() if hasattr(stream_ref, "get_object") else stream_ref
        data = stream.get_data() if hasattr(stream, "get_data") else None
        if isinstance(data, (bytes, bytearray)) and data:
            stripped = bytes(data).lstrip(b"\xef\xbb\xbf \t\r\n")
            if fname.lower().endswith(".xml") or stripped.startswith(b"<?xml") or stripped.startswith(b"<"):
                results.append((fname or "embedded.xml", bytes(data)))
    except Exception:
        pass


def _walk_name_tree(node_obj, results: list[tuple[str, bytes]]):
    try:
        node = node_obj.get_object() if hasattr(node_obj, "get_object") else node_obj
        if not isinstance(node, dict):
            return
        names = node.get("/Names")
        if names:
            names = names.get_object() if hasattr(names, "get_object") else names
            for i in range(1, len(names), 2):
                _collect_filespec_xml(names[i], results)
        kids = node.get("/Kids")
        if kids:
            kids = kids.get_object() if hasattr(kids, "get_object") else kids
            for kid in kids:
                _walk_name_tree(kid, results)
    except Exception:
        pass


def _extract_xml_from_pdf(pdf_bytes: bytes) -> tuple[bytes | None, str, str]:
    """Extract embedded ZUGFeRD / Factur-X / XRechnung XML from a PDF via pypdf.

    Returns (xml_bytes_or_none, attachment_name, error_reason).
    """
    try:
        from pypdf import PdfReader
    except Exception:
        return None, "", "Python-Paket 'pypdf' ist auf dem Server nicht installiert."

    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
    except Exception as exc:
        return None, "", f"PDF konnte nicht gelesen werden ({exc})."

    candidates: list[tuple[str, bytes]] = []

    # 1. pypdf high-level attachments API
    try:
        attachments = getattr(reader, "attachments", None) or {}
        for k, v in attachments.items():
            items = v if isinstance(v, list) else [v]
            for data in items:
                if isinstance(data, (bytes, bytearray)) and data:
                    stripped = bytes(data).lstrip(b"\xef\xbb\xbf \t\r\n")
                    if k.lower().endswith(".xml") or stripped.startswith(b"<?xml") or stripped.startswith(b"<"):
                        candidates.append((k, bytes(data)))
    except Exception:
        pass

    # 2. PDF/A-3 Catalog /AF (Associated Files) — standard for ZUGFeRD 2.x / Factur-X
    try:
        root = reader.trailer.get("/Root")
        if root is not None:
            root = root.get_object()
            af = root.get("/AF")
            if af is not None:
                af = af.get_object()
                if isinstance(af, list):
                    for item in af:
                        _collect_filespec_xml(item, candidates)
                else:
                    _collect_filespec_xml(af, candidates)
            # 3. Recursive /Names/EmbeddedFiles tree (handles /Kids)
            names = root.get("/Names")
            if names is not None:
                names = names.get_object()
                ef_tree = names.get("/EmbeddedFiles")
                if ef_tree is not None:
                    _walk_name_tree(ef_tree, candidates)
    except Exception:
        pass

    # 4. Page /Annots with /Subtype /FileAttachment
    if not candidates:
        try:
            for page in reader.pages:
                annots = page.get("/Annots") or []
                annots = annots.get_object() if hasattr(annots, "get_object") else annots
                for a_ref in annots:
                    annot = a_ref.get_object() if hasattr(a_ref, "get_object") else a_ref
                    if isinstance(annot, dict) and str(annot.get("/Subtype")) == "/FileAttachment" and annot.get("/FS"):
                        _collect_filespec_xml(annot.get("/FS"), candidates)
        except Exception:
            pass

    if not candidates:
        return None, "", "Kein eingebettetes ZUGFeRD-/Factur-X-XML in dieser PDF-Datei gefunden (normales PDF ohne E-Rechnungsdaten)."

    preferred = ("factur-x.xml", "zugferd-invoice.xml", "xrechnung.xml", "order-x.xml")
    for pname in preferred:
        for k, data in candidates:
            if k.lower() == pname:
                return data, k, ""
    return candidates[0][1], candidates[0][0], ""


def _parse_iso_or_102_date(raw: str) -> date:
    s = (raw or "").strip()
    for fmt in ("%Y%m%d", "%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            pass
    return date.today()


def _find_text_local(node, *local_names: str) -> str:
    """Walk descendants matching sequence of local XML tag names (namespace-agnostic)."""
    cur = node
    for lname in local_names:
        found = None
        for child in cur.iter():
            if child is cur:
                continue
            tag = child.tag.split("}", 1)[-1]
            if tag == lname:
                found = child
                break
        if found is None:
            return ""
        cur = found
    return (cur.text or "").strip()


def _parse_dec(raw: str, default: Decimal = Decimal("0.00")) -> Decimal:
    try:
        return Decimal(str(raw or "").strip().replace(",", ".")).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return default


def parse_einvoice_file_with_error(file_bytes: bytes, filename: str = "") -> tuple[dict | None, str]:
    """Parse an incoming ZUGFeRD/Factur-X PDF or XRechnung (CII/UBL) XML. Returns (dict|None, error_reason)."""
    if not file_bytes:
        return None, "Die hochgeladene Datei ist leer."
    xml_bytes = None
    is_pdf = file_bytes[:4] == b"%PDF" or (filename or "").lower().endswith(".pdf")
    if is_pdf:
        xml_bytes, _, err = _extract_xml_from_pdf(file_bytes)
        if not xml_bytes:
            return None, err
    else:
        xml_bytes = file_bytes

    cleaned_xml = xml_bytes.lstrip(b"\xef\xbb\xbf \t\r\n")
    try:
        root = ET.fromstring(cleaned_xml)
    except ET.ParseError as exc:
        return None, f"Eingebettetes XML konnte nicht geparst werden ({exc})."

    root_local = root.tag.split("}", 1)[-1]
    if root_local == "CrossIndustryInvoice":
        inv_no = _find_text_local(root, "ExchangedDocument", "ID")
        issue_raw = _find_text_local(root, "ExchangedDocument", "IssueDateTime", "DateTimeString")
        seller_name = _find_text_local(root, "SellerTradeParty", "Name")
        line_name = _find_text_local(root, "IncludedSupplyChainTradeLineItem", "SpecifiedTradeProduct", "Name")
        pay_ref = _find_text_local(root, "ApplicableHeaderTradeSettlement", "PaymentReference")
        iban = _find_text_local(root, "PayeePartyCreditorFinancialAccount", "IBANID")
        gross = _parse_dec(
            _find_text_local(root, "SpecifiedTradeSettlementHeaderMonetarySummation", "GrandTotalAmount")
            or _find_text_local(root, "SpecifiedTradeSettlementHeaderMonetarySummation", "DuePayableAmount")
        )
        net = _parse_dec(_find_text_local(root, "SpecifiedTradeSettlementHeaderMonetarySummation", "TaxBasisTotalAmount"))
        tax_rate = _parse_dec(_find_text_local(root, "ApplicableHeaderTradeSettlement", "ApplicableTradeTax", "RateApplicablePercent"))
        currency = _find_text_local(root, "ApplicableHeaderTradeSettlement", "InvoiceCurrencyCode") or "EUR"
        fmt_label = "ZUGFeRD / Factur-X (PDF)" if is_pdf else "XRechnung / CII (XML)"
    elif root_local in ("Invoice", "CreditNote"):
        inv_no = _find_text_local(root, "ID")
        issue_raw = _find_text_local(root, "IssueDate")
        seller_name = (
            _find_text_local(root, "AccountingSupplierParty", "RegistrationName")
            or _find_text_local(root, "AccountingSupplierParty", "Name")
        )
        line_name = _find_text_local(root, "InvoiceLine", "Item", "Name") or _find_text_local(root, "Note")
        pay_ref = _find_text_local(root, "PaymentID")
        iban = _find_text_local(root, "PayeeFinancialAccount", "ID")
        gross = _parse_dec(
            _find_text_local(root, "LegalMonetaryTotal", "PayableAmount")
            or _find_text_local(root, "LegalMonetaryTotal", "TaxInclusiveAmount")
        )
        net = _parse_dec(_find_text_local(root, "LegalMonetaryTotal", "TaxExclusiveAmount"))
        tax_rate = _parse_dec(_find_text_local(root, "TaxTotal", "TaxSubtotal", "Percent"))
        currency = _find_text_local(root, "DocumentCurrencyCode") or "EUR"
        fmt_label = "XRechnung / UBL (XML)"
    else:
        return None, f"Unbekanntes XML-Root-Element „{root_local}“ (erwartet ZUGFeRD/CII oder XRechnung/UBL)."

    if gross <= Decimal("0.00") and net <= Decimal("0.00"):
        return None, "Kein gültiger Rechnungsbetrag (> 0,00 €) im XML gefunden."
    if gross <= Decimal("0.00"):
        gross = net
    if net <= Decimal("0.00"):
        net = gross

    issue_d = _parse_iso_or_102_date(issue_raw)
    desc_parts = [p for p in (seller_name, line_name or pay_ref) if p]
    description = " — ".join(desc_parts)[:220] or f"E-Rechnung {inv_no}"
    sig = hashlib.sha1(f"{inv_no}|{issue_d.isoformat()}|{gross}|{seller_name}".encode("utf-8")).hexdigest()[:16]

    return {
        "invoice_number": inv_no[:60],
        "issue_date": issue_d,
        "seller_name": seller_name[:140],
        "total_gross": gross,
        "total_net": net,
        "tax_rate": tax_rate,
        "description": description,
        "iban": iban[:40],
        "currency": currency[:8],
        "format_label": fmt_label,
        "signature": sig,
    }, ""


def parse_einvoice_file(file_bytes: bytes, filename: str = "") -> dict | None:
    """Parse an incoming ZUGFeRD/Factur-X PDF or XRechnung (CII or UBL) XML file."""
    parsed, _ = parse_einvoice_file_with_error(file_bytes, filename=filename)
    return parsed
