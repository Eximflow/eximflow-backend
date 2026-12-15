"""A synthetic data context: tenant templates are test-rendered against it before they are saved,
so a template that misses or alters a shared field is refused up front. No real data."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from app.core.compose_constants import ComposeDocType
from app.services.compose.context import (
    AddressSnap,
    AdviceSnap,
    AnalysisRowSnap,
    AnalysisSnap,
    BillSnap,
    BookingSnap,
    CertificateSnap,
    ComposeContext,
    ContainerSnap,
    DGSnap,
    EnclosureSnap,
    LCSnap,
    LcTermsClauseSnap,
    LcTermsDocumentSnap,
    LcTermsSnap,
    LineSnap,
    MasterSnapshot,
    OrderTotalsSnap,
    PackFormRowSnap,
    PackFormSnap,
    PartySnap,
    StatementSnap,
    TaxIdSnap,
    TransportDocSnap,
    WoodPackagingSnap,  # --- #678
)


def sample_master(*, with_lc: bool = True, with_totals: bool = False) -> MasterSnapshot:
    seller = PartySnap(
        name="Synthetic Exports & Co. Pvt Ltd",
        country="IN",
        address=AddressSnap(
            line1="Plot 12, GIDC Estate", city="Vapi", postal_code="396195", country="IN"
        ),
        tax_ids=[TaxIdSnap(type="REG", value="SYN-000-111")],
    )
    buyer = PartySnap(
        name="Rhein <Synthetic> Chemie GmbH",
        country="DE",
        address=AddressSnap(
            line1="Industriestraße 7",
            line2="Halle 3",
            city="Hamburg",
            postal_code="20457",
            country="DE",
        ),
    )
    lines = [
        LineSnap(
            line_no=1,
            description="Acetone 99.5% min, 160 kg drums",
            hs_code="291411",
            quantity=Decimal("16000"),
            unit="KGM",
            packages_count=100,
            package_type="DR",
            net_weight=Decimal("16000"),
            gross_weight=Decimal("17250.5"),
            weight_unit="KGM",
            unit_price=Decimal("1.2500"),
            amount=Decimal("20000.00"),
            origin_country="IN",
            marks="RSC/HAM/1-100",
            dg=DGSnap(
                un_number="1090",
                proper_shipping_name="ACETONE",
                imdg_class="3",
                packing_group="II",
                flash_point_c=Decimal("-20"),
                ems="F-E, S-D",
            ),
        ),
        LineSnap(
            line_no=2,
            description="Toluene, ISO tank",
            hs_code="290230",
            quantity=Decimal("2.5"),
            unit="TNE",
            packages_count=1,
            package_type="TK",
            net_weight=Decimal("2.5"),
            gross_weight=Decimal("2.62"),
            weight_unit="TNE",
            unit_price=Decimal("980.0000"),
            amount=Decimal("2450.00"),
            origin_country="IN",
        ),
    ]
    return MasterSnapshot(
        subject="shipment",
        seller=seller,
        letterhead_lines=["Plot 12, GIDC Estate, Vapi 396195, India", "exports@example.test"],
        buyer=buyer,
        consignee_lines=["TO THE ORDER OF SYNTHETIC BANK AG", "HAMBURG"]
        if with_lc
        else buyer.block(),
        notify_lines=buyer.block(),
        shipment_ref="EXP-0001",
        sales_order_ref="SO/26-27/0001",
        pi_number="PI/26-27/001",
        pi_date=date(2026, 11, 2),
        customer_po_number="PO-778",
        customer_po_date=date(2026, 10, 30),
        incoterm="CIF",
        incoterm_place="Hamburg",
        payment_terms="LC at sight",
        payment_method="lc_sight",
        currency="USD",
        mode="sea",
        pol="INNSA",
        pod="DEHAM",
        pol_name="Nhava Sheva",
        pod_name="Hamburg",
        origin_country="IN",
        destination_country="DE",
        lines=lines,
        containers=[
            ContainerSnap(
                number="MSKU1234565",
                size_type="22G1",
                seals=["SL-001", "SL-002"],
                tare_weight=Decimal("2200"),
                cargo_weight=Decimal("17250.5"),
                vgm_weight=Decimal("19450.5"),
                weight_unit="KGM",
                vgm_method="method_2",
                packages_count=100,
                net_weight=Decimal("16000"),
                gross_weight=Decimal("17250.5"),
                content_weight_unit="KGM",
            )
        ],
        booking=BookingSnap(
            booking_number="BKG-SYN-1",
            forwarder=PartySnap(name="BlueWave Synthetic Logistics", country="IN"),
            vessel_name="SYNTHETIC STAR",
            voyage_no="026W",
            etd=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
            eta=datetime(2027, 1, 5, 6, 0, tzinfo=UTC),
            si_cutoff=datetime(2026, 12, 7, 12, 0, tzinfo=UTC),
            vgm_cutoff=datetime(2026, 12, 8, 12, 0, tzinfo=UTC),
        ),
        lc=(
            LCSnap(
                lc_number="SYNLC0001",
                issue_date=date(2026, 11, 5),
                issuing_bank="SYNTHETIC BANK AG, HAMBURG",
                applicant="RHEIN SYNTHETIC CHEMIE GMBH",
                currency="USD",
                amount=Decimal("23000.00"),
                tolerance_plus_pct=Decimal(5),
                tolerance_minus_pct=Decimal(5),
                latest_shipment_date=date(2026, 12, 31),
                expiry_date=date(2027, 1, 21),
                expiry_place="HAMBURG",
                goods_description="ACETONE AND TOLUENE AS PER PROFORMA INVOICE PI/26-27/001 CIF HAMBURG",
                required_documents=["CI", "PL", "BL", "COO", "INS"],
            )
            if with_lc
            else None
        ),
        totals=(
            OrderTotalsSnap(
                subtotal=Decimal("22450.00"),
                goods=Decimal("22450.00"),
                freight=Decimal("1200.00"),
                insurance=Decimal("286.54"),
                total=Decimal("23936.54"),
            )
            if with_totals
            else None
        ),
    )


def sample_context(doc_type: ComposeDocType) -> ComposeContext:
    priced = doc_type in (
        ComposeDocType.PI,
        ComposeDocType.QUOTATION,
        ComposeDocType.SUPPLIER_PO,
        ComposeDocType.LC_TERMS,
    )
    master = sample_master(with_totals=priced)
    if doc_type is ComposeDocType.QUOTATION:
        master = master.model_copy(
            update={
                "subject": "quotation",
                "quotation_ref": "QT-SAMPLE-0001",
                "quotation_revision": 2,
                "valid_until": date(2026, 12, 31),
                "consignee_lines": master.buyer.block(),
            }
        )
    elif doc_type is ComposeDocType.SUPPLIER_PO:
        master = master.model_copy(
            update={
                "subject": "purchase_order",
                "purchase_order_ref": "PO-SAMPLE-0001",
                "cargo_ready_date": date(2026, 12, 20),
                "incoterm": "FCA",
                "incoterm_place": "Vapi",
            }
        )
    elif doc_type is ComposeDocType.LC_TERMS:
        master = master.model_copy(
            update={
                "subject": "sales_order",
                "lc_terms": LcTermsSnap(
                    ref="LTS-SAMPLE-0001",
                    revision=1,
                    clauses=[
                        LcTermsClauseSnap(tag="32B", label="Currency and amount", text="USD 22450"),
                        LcTermsClauseSnap(
                            tag="48", label="Presentation period", text="21 days after shipment"
                        ),
                    ],
                    documents=[
                        LcTermsDocumentSnap(
                            code="CI",
                            name="Commercial invoice",
                            wording="Signed commercial invoice in 3 originals.",
                            originals=3,
                        )
                    ],
                    conditions=["Third-party documents acceptable, except drafts and invoices."],
                ),
            }
        )
    elif doc_type in (ComposeDocType.DRAFT, ComposeDocType.LC_COVER):
        master = master.model_copy(
            update={
                "bill": BillSnap(
                    tenor="AT SIGHT",
                    drawee_lines=["SYNTHETIC BANK AG", "HAMBURG"],
                    payee="THE ORDER OF SYNTHETIC EXPORT BANK",
                    drawn_under="DRAWN UNDER DOCUMENTARY CREDIT NO. SYNLC0001",
                    collection_terms="LC",
                    instructions=["Please credit the proceeds to our account with you."],
                ),
                "enclosures": [
                    EnclosureSnap(
                        type_code="DRAFT", name="Bill of exchange", originals=2, copies=0
                    ),
                    EnclosureSnap(type_code="CI", name="Commercial invoice", number="INV-1"),
                ],
            }
        )
    elif doc_type is ComposeDocType.BC:
        master = master.model_copy(
            update={
                "invoice_number": "INV/26-27/0001",
                "invoice_date": date(2026, 12, 1),
                "certificate": CertificateSnap(
                    title="BENEFICIARY'S CERTIFICATE",
                    statements=[
                        StatementSnap(
                            source="lc_46a",
                            reference="46A 6",
                            clause=(
                                "BENEFICIARY'S CERTIFICATE CERTIFYING THAT ONE SET OF"
                                " NON-NEGOTIABLE DOCUMENTS HAS BEEN SENT TO THE APPLICANT"
                            ),
                            text=(
                                "WE HEREBY CERTIFY THAT ONE SET OF NON-NEGOTIABLE DOCUMENTS"
                                " HAS BEEN SENT TO THE APPLICANT."
                            ),
                        )
                    ],
                ),
            }
        )
    elif doc_type is ComposeDocType.SHIPPING_ADVICE:
        master = master.model_copy(
            update={
                "invoice_number": "INV/26-27/0001",
                "invoice_date": date(2026, 12, 1),
                "advice": AdviceSnap(
                    transport_document=TransportDocSnap(
                        type_code="BL",
                        number="SYNBL0000001",
                        issue_date=date(2026, 12, 10),
                        on_board_date=date(2026, 12, 10),
                        status="issued",
                    ),
                    buyer_insures=False,
                    lc_clauses=["COPY OF SHIPMENT ADVICE SENT TO APPLICANT WITHIN 3 DAYS"],
                ),
            }
        )
    elif doc_type is ComposeDocType.CLP:  # --- #274
        from app.services.compose.context import ContainerLoadSnap, LoadLineSnap, LoadPlanSnap

        master = master.model_copy(
            update={
                "load_plan": LoadPlanSnap(
                    containers=[
                        ContainerLoadSnap(
                            number="SYNU1234567",
                            size_type="22G1",
                            packages=20,
                            gross_weight_kg=Decimal("20000.00"),
                            volume_cbm=Decimal("24.000"),
                            max_payload_kg=Decimal("28300.00"),
                            internal_volume_cbm=Decimal("33.200"),
                            payload_utilisation_pct=Decimal("70.7"),
                            volume_utilisation_pct=Decimal("72.3"),
                            lines=[
                                LoadLineSnap(
                                    line_no=1,
                                    description="Synthetic goods",
                                    packages=20,
                                    gross_weight_kg=Decimal("20000.00"),
                                    volume_cbm=Decimal("24.000"),
                                )
                            ],
                        )
                    ],
                    unassigned_packages=4,
                    warnings=["4 packages not in a container"],
                )
            }
        )
    elif doc_type is ComposeDocType.LABELS:  # --- #324
        from app.services.compose.context import LabelSnap, LabelsSnap

        master = master.model_copy(
            update={
                "labels": LabelsSnap(
                    labels=[
                        LabelSnap(
                            package_no=n,
                            package_total=2,
                            package_count=1,
                            packages_text=str(n),
                            marks="SYN/HAM/1-2",
                            description="Synthetic goods",
                            batch="B-SAMPLE-01",
                            net_weight_kg=Decimal("180.0"),
                            gross_weight_kg=Decimal("200.0"),
                        )
                        for n in (1, 2)
                    ],
                    consignee="Synthetic Buyer Ltd",
                    destination="Port B",
                    buyer_labelling="Keep dry",
                )
            }
        )
    elif doc_type is ComposeDocType.CUSTOMS_INV:  # --- #646
        master = master.model_copy(
            update={
                "invoice_number": "INV/26-27/0001",
                "invoice_date": date(2026, 12, 1),
                "totals": OrderTotalsSnap(
                    subtotal=Decimal("22450.00"),
                    goods=Decimal("22450.00"),
                    freight=Decimal("1200.00"),
                    insurance=Decimal("286.54"),
                    total=Decimal("23936.54"),
                ),
            }
        )
    elif doc_type is ComposeDocType.SLI:  # --- #646
        master = master.model_copy(
            update={"addressee": PartySnap(name="BlueWave Synthetic Logistics", country="IN")}
        )
    elif doc_type is ComposeDocType.NON_HAZ:  # --- #678
        master = master.model_copy(
            # A non-hazardous example needs its own cargo, including the goods summary.
            update={
                "lc": None,
                "lines": [
                    LineSnap(
                        line_no=1,
                        description="Cotton T-shirts",
                        hs_code="610910",
                        quantity=Decimal("16000"),
                        unit="KGM",
                        packages_count=800,
                        package_type="CT",
                        net_weight=Decimal("16000"),
                        gross_weight=Decimal("17250.5"),
                        weight_unit="KGM",
                    ),
                    LineSnap(
                        line_no=2,
                        description="Cotton towels",
                        hs_code="630260",
                        quantity=Decimal("2500"),
                        unit="KGM",
                        packages_count=125,
                        package_type="CT",
                        net_weight=Decimal("2500"),
                        gross_weight=Decimal("2620"),
                        weight_unit="KGM",
                    ),
                ],
            }
        )
    elif doc_type is ComposeDocType.NWPD:  # --- #678
        master = master.model_copy(
            update={"wood_packaging": WoodPackagingSnap(statement="ispm15_treated")}
        )
    elif doc_type is ComposeDocType.EVD:  # --- #679 a synthetic form, not India's own wording
        master = master.model_copy(
            update={
                "pack_form": PackFormSnap(
                    doc_type="EVD",
                    title="SAMPLE PACK DOCUMENT",
                    rows=[
                        PackFormRowSnap(
                            key="invoice.number_and_date",
                            label="Invoice number and date",
                            value="INV/26-27/0001, 2026-12-01",
                        ),
                        PackFormRowSnap(key="incoterm", label="Terms of delivery", value="FOB"),
                        PackFormRowSnap(key=None, label="A particular the person fills in"),
                    ],
                    declaration="1. A sample declaration.\n2. A second sample line.",
                )
            }
        )
    elif doc_type is ComposeDocType.REALISATION_REQUEST:  # --- #291
        from app.services.compose.context import (
            RealisationLetterDeclarationSnap,
            RealisationLetterInvoiceSnap,
            RealisationLetterSnap,
        )

        master = master.model_copy(
            update={
                "subject": "realisation_request",
                "consignee_lines": [],
                "realisation_letter": RealisationLetterSnap(
                    request_ref="RRQ/26-27/0001",
                    kind="extension",
                    reason="Buyer's bank delayed payment under an LC discrepancy (synthetic)",
                    currency="USD",
                    requested_date=date(2027, 12, 31),
                    current_deadline=date(2027, 9, 1),
                    outstanding=Decimal("1350.00"),
                    authority="Authorised Dealer (AD) bank",
                    declarations=[
                        RealisationLetterDeclarationSnap(
                            ref="SB 1234567", declared_on=date(2026, 12, 3)
                        ),
                        RealisationLetterDeclarationSnap(ref="SB 1234568"),
                    ],
                    invoices=[
                        RealisationLetterInvoiceSnap(
                            ref="INV/26-27/0001",
                            issue_date=date(2026, 12, 1),
                            currency="USD",
                            total=Decimal("1000.00"),
                            outstanding=Decimal("600.00"),
                        ),
                        RealisationLetterInvoiceSnap(
                            ref="INV/26-27/0002",
                            issue_date=date(2026, 12, 1),
                            currency="USD",
                            total=Decimal("1000.00"),
                            outstanding=Decimal("750.00"),
                        ),
                    ],
                    enclosures=["Request to the AD bank citing the reasons for the delay"],
                ),
            }
        )
    # --- #680 synthetic letters, not India's own wording
    elif doc_type in (ComposeDocType.CB_AUTH, ComposeDocType.AD_LETTER):
        from app.services.compose.context import PackFormItemSnap

        letter = doc_type is ComposeDocType.AD_LETTER
        master = master.model_copy(
            update={
                "pack_form": PackFormSnap(
                    doc_type=doc_type.value,
                    purpose="sample_purpose" if letter else None,
                    title="SAMPLE PACK LETTER",
                    addressee=["Synthetic Addressee Ltd", "1 Sample Road", "Mumbai 400001"],
                    rows=[
                        PackFormRowSnap(
                            key="invoice.number_and_date",
                            label="Invoice number and date",
                            value="INV/26-27/0001, 2026-12-01",
                        ),
                        PackFormRowSnap(key=None, label="A particular the person fills in"),
                    ],
                    declaration="A sample request.\nA second sample line.",
                    items=(
                        [
                            PackFormItemSnap(
                                reference="IRM-SAMPLE-0001",
                                date=date(2026, 11, 30),
                                currency="USD",
                                amount=Decimal("12500.00"),
                                declaration_ref="1234567",
                                port_code="INNSA1",
                            )
                        ]
                        if letter
                        else []
                    ),
                )
            }
        )
    # --- end #680
    elif doc_type is ComposeDocType.COA:
        master = master.model_copy(
            update={"subject": "inspection", "consignee_lines": [], "analysis": sample_analysis()}
        )
    goods = master.lc.goods_description if master.lc else None
    return ComposeContext(
        doc_type=doc_type,
        doc_number=f"{doc_type.value}-SAMPLE-0001",
        doc_date=date(2026, 12, 1),
        master=master,
        goods_description=goods,
    )


def sample_analysis() -> AnalysisSnap:
    """A synthetic certificate of analysis (ADR 0135)."""
    return AnalysisSnap(
        inspection_ref="QC/SAMPLE/0001",
        product_name="Acetone 99.5% (synthetic)",
        sku="ACE-SAMPLE",
        grade="Technical",
        spec_revision=2,
        cas_number="67-64-1",
        batch_number="B-SAMPLE-01",
        manufactured_on=date(2026, 11, 20),
        expires_on=date(2028, 11, 19),
        inspected_on=date(2026, 11, 25),
        quantity=Decimal("16000"),
        quantity_unit="KGM",
        tested_by="Synthetic Labs",
        rows=[
            AnalysisRowSnap(
                parameter="Assay (GC)",
                method="ASTM D2804",
                unit="%",
                specification="99.5 to 100 %",
                result="99.82",
                outcome="pass",
            ),
            AnalysisRowSnap(
                parameter="Water",
                method="ASTM E203",
                unit="%",
                specification="<= 0.5 %",
                result="< 0.05",
                outcome="pass",
            ),
            AnalysisRowSnap(
                parameter="Appearance",
                specification="Clear colourless liquid",
                result="Clear colourless liquid",
                outcome="pass",
            ),
        ],
        outcome="pass",
    )
