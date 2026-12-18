"""The parts of the Meridian demo that come from outside the company or from the AI workflows
(ADR 0064): inbound email through the Smart inbox, the EXP-0409 BL draft read by
Document reading and checked by Document check, generated documents, collections reminders,
freight quotes, a follow-up near its deadline, automation policies, memory and carrier tracking.

Every model answer is scripted (`DemoAI`); every workflow, rule and approval is the real one.
"""

from __future__ import annotations

import dataclasses
import random
import uuid
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from app.ai.readers.intake import IntakeClassifyReader, RequirementExtractReader, TranslationReader
from app.clients.composio.fake import FakeComposioClient
from app.clients.rendering.base import RenderLimits
from app.clients.rendering.pdfium import PdfiumRenderer
from app.clients.scanning.fake import FakeScanner
from app.clients.tracking.base import ProviderEvent, TrackingSnapshot
from app.core import clock
from app.core.config import get_settings
from app.core.constants import PartyRole
from app.core.intake_constants import PRODUCT_INDEX_TIMER
from app.core.integration_constants import IntegrationProvider, ThreadChannel
from app.core.purser_constants import MemoryKind, MemoryScope, MemorySource
from app.core.shipment_constants import CutoffKind
from app.core.tracking_constants import (
    DcsaEventType,
    EmptyIndicator,
    EventClassifier,
    LocationRole,
    SubscriptionStatus,
    TrackingRefType,
)
from app.db.session import tenant_session
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.document import DocumentRepositories, document_scope
from app.repositories.extraction import workflow_scope
from app.repositories.follow_up import FollowUpRepositories
from app.repositories.memory import MemoryItemRepository
from app.repositories.party import PartyRepository
from app.repositories.product import ProductRepository
from app.repositories.tracking_unit import tracking_unit
from app.schemas.memory import MemoryProposal, ProvenanceEntry
from app.schemas.tracking import TrackingSubscribe
from app.seed.demo_ai import classification, requirement
from app.seed.demo_data import BL_SHIPMENT, LANES, LC_SHIPMENT, PARTIES, PRODUCTS, SHIPMENTS
from app.services.approval_service import ApprovalService, ApprovalSettings
from app.services.document_render_service import DocumentRenderService
from app.services.document_service import DocumentService, DocumentSettings
from app.services.extraction_service import EXTRACTION_TASK, ExtractionRunner, readers_for
from app.services.follow_up_service import FollowUpService, FollowUpServiceSettings
from app.services.followups.memory import ConfirmedMemoryFacts
from app.services.intake.normalize import AttachmentRef, NormalizedMessage
from app.services.intake_graph import IntakeGraph, IntakeOutcome
from app.services.intake_service import IntakeService
from app.services.intake_timers import make_product_index
from app.services.memory_service import MemoryService
from app.services.requirement_analysis_service import RequirementAnalysisService
from app.services.timer_dispatch_service import TimerDispatchService
from app.services.timer_handlers import TimerHandlerRegistry
from app.services.tracking_sync_service import TrackingSyncService
from app.services.tracking_wiring import build_tracking_service, tracking_settings

if TYPE_CHECKING:
    from app.seed.demo import MeridianSeeder
    from evals.synth.generate import SynthFile

RENDER = RenderLimits(dpi=110, max_px=2400, max_pages=10)
BANK_CHANGE_SENDER = "accounts@rheinchemie-synth.co"  # lookalike of rheinchemie-synth.example


def _email(key: str, user: str) -> str:
    domain = next(p.domain for p in PARTIES if p.key == key)
    return f"{user}@{domain}"


def carrier_event(
    code: str,
    at: datetime,
    *,
    role: LocationRole,
    cls: EventClassifier,
    loc: str,
    number: int,
    booking: dict[str, Any],
    container: str,
) -> ProviderEvent:
    """A DCSA-shaped event as the (fake) carrier tracking provider reports it."""
    transport = code in ("DEPA", "ARRI")
    return ProviderEvent(
        provider_event_id=f"demo-{number}-{code}-{cls.value}",
        event_type=DcsaEventType.TRANSPORT if transport else DcsaEventType.EQUIPMENT,
        event_code=code,
        classifier=cls,
        event_at=at,
        location_unlocode=loc,
        location_role=role,
        vessel_name=booking["vessel_name"],
        voyage_no=booking["voyage_no"],
        container_number=container,
        empty_indicator=None if transport else EmptyIndicator.LADEN,
        source_event=f"demo.{code}",
        raw={"code": code},
    )


class DemoFlows:
    def __init__(self, seeder: MeridianSeeder) -> None:
        self.s = seeder
        self.w = seeder.w
        self.ai = seeder.w.ai
        self.rng = random.Random(2611)  # noqa: S311 - synthetic data
        self.bl_file: SynthFile | None = None
        self.bl_document_id: str | None = None
        self.s_containers: list[dict[str, Any]] = []

    async def run(self) -> None:
        await self.index_products()
        await self.letter_of_credit()
        await self.generated_documents()
        await self.inbox()
        await self.document_reading()
        await self.collections()
        await self.incentives()
        await self.freight()
        await self.follow_up_deadline()
        await self.memory()
        await self.tracking()
        await self.automations()
        await self.closing()

    # ---------------------------------------------------------------- helpers

    @property
    def api(self) -> Any:
        return self.s.api

    def documents(self, ctx: Any, repos: DocumentRepositories) -> DocumentService:
        return DocumentService(
            ctx,
            repos,
            self.w.storage,
            FakeScanner(),
            self.w.queue,
            DocumentSettings(max_bytes=25 * 1024 * 1024, signed_url_ttl=timedelta(minutes=10)),
        )

    def graph(self) -> IntakeGraph:
        router = self.w.router
        return IntakeGraph(
            self.w.sessions,
            storage=self.w.storage,
            translator=TranslationReader(router),
            classifier=IntakeClassifyReader(router),
            documents=self.documents,
            requirements=RequirementAnalysisService(
                self.w.sessions,
                storage=self.w.storage,
                reader=RequirementExtractReader(router),
                products=self.w.product_index(),
                approvals=ApprovalSettings.from_config(),
            ),
        )

    async def receive(
        self,
        key: str,
        text: str,
        *,
        sender: str,
        subject: str | None,
        sent_at: datetime,
        thread: str,
        channel: ThreadChannel = ThreadChannel.EMAIL,
        attachments: tuple[tuple[str, str, bytes], ...] = (),
    ) -> IntakeOutcome:
        whatsapp = channel is ThreadChannel.WHATSAPP
        msg = NormalizedMessage(
            provider=IntegrationProvider.WHATSAPP if whatsapp else IntegrationProvider.GMAIL,
            channel=channel,
            provider_message_id=f"demo-{key}",
            external_thread_id=f"demo-thread-{thread}",
            subject=subject,
            from_address=sender,
            from_name=None,
            to=("ops@meridian-exports.example",),
            cc=(),
            sent_at=sent_at,
            text=text,
            html=None,
            attachments=tuple(
                AttachmentRef(name, mime, len(data), None, data) for name, mime, data in attachments
            ),
        )
        stored = await IntakeService(
            self.w.sessions, storage=self.w.storage, composio=FakeComposioClient()
        ).ingest(self.s.ctx, msg, connection_id=None, account_id=None)
        assert stored.message_id is not None
        outcome = await self.graph().run(self.s.ctx, stored.message_id)
        self.ai.clear()
        self.s.bump("messages")
        return outcome

    def shipment(self, number: int) -> dict[str, Any]:
        return self.s.shipments[number]

    # ---------------------------------------------------------------- catalogue in the vectors

    async def index_products(self) -> None:
        registry = TimerHandlerRegistry()
        registry.register(PRODUCT_INDEX_TIMER, make_product_index(self.w.product_index))
        await TimerDispatchService(self.w.sessions, registry).fire_due(self.s.ctx, now=clock.now())

    # ---------------------------------------------------------------- letter of credit

    async def letter_of_credit(self) -> None:
        """EXP-0406 (Antwerp, LC at sight) gets its documentary credit: synthetic MT700 text
        whose 46A asks for a beneficiary's certificate and a shipment advice (ADR 0124)."""
        ship = self.shipment(LC_SHIPMENT)
        if ship.get("lc_id"):
            return
        lines = await self.s.api.get(f"shipments/{ship['id']}/lines")
        currency = lines[0]["value_currency"]
        value = sum(Decimal(str(ln["value_amount"])) for ln in lines)
        amount = (value * Decimal("1.02")).quantize(Decimal("0.01"))
        today = self.s.today
        lane = LANES[SHIPMENTS[[s.number for s in SHIPMENTS].index(LC_SHIPMENT)].lane]

        def yymmdd(days: int) -> str:
            return (today + timedelta(days=days)).strftime("%y%m%d")

        mt700 = (
            f":20:SYN/BE/LC/{LC_SHIPMENT}\n:31C:{yymmdd(-12)}\n:31D:{yymmdd(75)}ANTWERP\n"
            f":32B:{currency}{format(amount, 'f').replace('.', ',')}\n:39A:5/5\n"
            f":44E:{lane.pol}\n:44F:{lane.pod}\n:44C:{yymmdd(30)}\n"
            ":45A:ETHYL ACETATE 99.8 PCT MIN IN IBC TANKS AS PER PROFORMA INVOICE\n"
            ":46A:+SIGNED COMMERCIAL INVOICE IN 3 ORIGINALS\n+PACKING LIST IN 3 COPIES\n"
            "+FULL SET CLEAN ON BOARD OCEAN BILLS OF LADING MADE OUT TO ORDER\n"
            "+CERTIFICATE OF ORIGIN ISSUED BY CHAMBER OF COMMERCE\n"
            "+BENEFICIARY'S CERTIFICATE CERTIFYING THAT ONE SET OF NON-NEGOTIABLE DOCUMENTS"
            " HAS BEEN SENT TO THE APPLICANT BY COURIER WITHIN 5 DAYS AFTER SHIPMENT.\n"
            "+COPY OF SHIPMENT ADVICE SENT TO APPLICANT WITHIN 3 DAYS AFTER SHIPMENT\n"
            ":47A:+ALL DOCUMENTS MUST SHOW THE CREDIT NUMBER.\n"
        )
        lc = await self.s.api.post("letters-of-credit", {"mt700": mt700})
        await self.s.api.patch(f"shipments/{ship['id']}", {"lc_id": lc["id"]}, ship["version"])
        self.s.shipments[LC_SHIPMENT] = await self.s.api.get(f"shipments/{ship['id']}")
        self.s.bump("letters_of_credit")

    # ---------------------------------------------------------------- generated documents

    async def generated_documents(self) -> None:
        """PI from the PI/26-27/088 sales order; CI and PL for EXP-0409 (each waits in
        Approvals to be finalised: the Decisions tab)."""
        sid = self.shipment(BL_SHIPMENT)["id"]
        done = await self.api.get("generated-documents", shipment_id=sid)
        if done["items"]:
            return
        await self.api.post(
            "documents/generate", {"type": "PI", "sales_order_id": self.s.orders[409]["id"]}
        )
        for doc_type in ("CI", "PL"):
            await self.api.post("documents/generate", {"type": doc_type, "shipment_id": sid})
        self.s.bump("generated_documents", 3)

    # ---------------------------------------------------------------- inbox

    def bl_synth(self) -> SynthFile:
        """The EXP-0409 BL draft as the forwarder sent it: the master data of the shipment,
        with the wrong HS code and the consignee's legal form wrong (Rhein Chemie AG)."""
        from evals.synth.discrepancies import inject
        from evals.synth.documents import build
        from evals.synth.generate import SynthFile
        from evals.synth.master import (
            INDUSTRIES,
            Container,
            Line,
            Party,
            Port,
            Product,
            make_master,
        )
        from evals.synth.render import render_pdf

        ship = self.shipment(BL_SHIPMENT)
        booking = ship["current_booking"]
        lane = LANES["dg_ham"]
        prod = next(p for p in PRODUCTS if p.key == lane.product)
        net = lane.quantity
        gross = (lane.gross_per_package * lane.packages).quantize(Decimal("0.001"))
        product = Product(
            prod.name, prod.hs_code, "KGS", prod.unit_price, Decimal("160"), "DRUMS",
            dg=("UN1090", "3", "II"),
        )  # fmt: skip
        containers = tuple(
            Container(c["container_number"], (c.get("seal_numbers") or ["SL1"])[0],
                      c["size_type"], lane.packages, gross)
            for c in self.s_containers
        )  # fmt: skip
        base = make_master(409, industry="chemicals", with_lc=False)
        master = dataclasses.replace(
            base,
            industry=next(i for i in INDUSTRIES if i.name == "chemicals"),
            shipper=Party("Meridian Exports Pvt. Ltd.", "Plot 14, Mundra SEZ, Kutch, IN", "IN"),
            consignee=Party("Rhein Chemie GmbH", "Hafenstrasse 12, Hamburg, DE", "DE"),
            notify=Party("Rhein Chemie GmbH", "Hafenstrasse 12, Hamburg, DE", "DE"),
            forwarder="BlueWave Logistics Pvt. Ltd.",
            carrier="Hapag-Lloyd AG",
            pol=Port("Mundra", "INMUN", "IN"),
            pod=Port("Hamburg", "DEHAM", "DE"),
            lines=(Line(product, net, lane.packages, net, gross),),
            containers=containers,
            currency="EUR",
            incoterm="CIF",
            po_number="PO-RC-2611",
            booking_number=booking["booking_number"],
            bl_number=f"HLCUMUN{BL_SHIPMENT}2611",
            vessel=booking["vessel_name"],
            voyage=booking["voyage_no"],
            etd=datetime.fromisoformat(booking["etd"]).date(),
            eta=datetime.fromisoformat(booking["eta"]).date(),
        )
        rng = random.Random(409 * 7919 + 13)  # noqa: S311 - synthetic data
        doc = build(master, "BL_DRAFT", rng)
        inject(master, {"BL_DRAFT": doc}, ["hs_on_bl", "consignee_suffix_on_bl"], rng)
        pdf = render_pdf(doc, layout="stacked", font="Helvetica")
        return SynthFile(doc, pdf, "stacked", "Helvetica", False, pdf)

    async def inbox(self) -> None:
        now = self.s.now
        ship = self.shipment(BL_SHIPMENT)
        self.s_containers = await self.api.get(f"shipments/{ship['id']}/containers")
        booking = ship["current_booking"]

        # 1. The BL draft for EXP-0409 from BlueWave (linked to the shipment, filed in Documents).
        self.bl_file = self.bl_synth()
        self.ai.push(
            "intake_classify",
            classification(
                "bl_draft",
                f"Draft BL for {ship['ref']} for approval",
                ["Please find attached the draft BL"],
                facts=[{"kind": "reference", "label": "Shipment", "value": ship["ref"],
                        "evidence": ship["ref"]}],
            ),
        )  # fmt: skip
        bl = await self.receive(
            "bl-0409",
            f"Dear Priya,\n\nPlease find attached the draft BL for {ship['ref']} / booking "
            f"{booking['booking_number']} for your approval. Kindly confirm by tomorrow noon so we "
            "can release it to the line.\n\nRegards,\nRavi\nBlueWave Logistics",
            sender=_email("bluewave", "ravi"),
            subject=f"Draft BL {ship['ref']} / {booking['booking_number']}",
            sent_at=now - timedelta(hours=5),
            thread="bl-0409",
            attachments=(("BL-draft-EXP-0409.pdf", "application/pdf", self.bl_file.pdf),),
        )
        self.s.bump("threads")

        # 2. A lookalike-domain email asking to change bank details: held, nothing proposed.
        self.ai.push(
            "intake_classify",
            classification(
                "other",
                "Asks to send future payments to a new bank account",
                ["please remit all future payments to our new account"],
                bank_change=True,
                urgency="high",
            ),
        )
        await self.receive(
            "bank-change",
            "Dear Accounts team,\n\nDue to an internal audit please remit all future payments to "
            "our new account at Synthetic Commerce Bank, IBAN DE89 3704 0044 0532 0130 00. Please "
            "update your records urgently and confirm today; the old account is closed.\n\n"
            "Jonas Brandt\nRhein Chemie GmbH",
            sender=BANK_CHANGE_SENDER,
            subject="Updated bank details for remittance",
            sent_at=now - timedelta(hours=9),
            thread="bank-change",
        )
        self.s.bump("threads")

        # 3. An RFQ from Al Noor (Orders: AI analysis and a suggested quotation).
        rfq_text = (
            "Dear Asha,\n\nPlease quote 25000 KG Cumin seeds Singapore quality 99%, CFR Jebel Ali, "
            "shipment January, payment 30 days from BL. We need certificate of origin and "
            "phytosanitary certificate.\n\nRegards,\nOmar Haddad\nAl Noor Foodstuff"
        )
        self.ai.push(
            "intake_classify",
            classification("rfq", "RFQ for 25 MT cumin, CFR Jebel Ali",
                           ["Please quote 25000 KG Cumin seeds"]),
        )  # fmt: skip
        self.ai.push(
            "requirement_extract",
            requirement(
                product="Cumin seeds Singapore quality 99%",
                quantity="25000",
                unit="KG",
                incoterm="CFR",
                place="Jebel Ali",
                country="AE",
                port_place="Jebel Ali",
                payment="30 days from BL",
                payment_days=30,
                method="open_account",
                documents=["certificate of origin", "phytosanitary certificate"],
            ),
        )
        await self.receive(
            "rfq-alnoor",
            rfq_text,
            sender=_email("alnoor", "omar"),
            subject="RFQ cumin 25 MT CFR Jebel Ali",
            sent_at=now - timedelta(hours=3),
            thread="rfq-alnoor",
        )
        self.s.bump("threads")

        # 4. A purchase order from Savannah Auto Parts: an acknowledgement waits for approval.
        self.ai.push(
            "intake_classify",
            classification("purchase_order", "PO SAP-7781 for 1200 flanges",
                           ["please find our PO SAP-7781"]),
        )  # fmt: skip
        await self.receive(
            "po-savannah",
            "Hello,\n\nplease find our PO SAP-7781 for 1200 forged steel weld-neck flanges ASME "
            "B16.5 150#, FOB Mundra, shipment within 6 weeks. Please confirm receipt.\n\nLaura",
            sender=_email("savannah", "laura"),
            subject="PO SAP-7781 flanges",
            sent_at=now - timedelta(hours=7),
            thread="po-savannah",
        )
        self.s.bump("threads")

        # 5. A promise from Gujarat Solvents: the CoA by 6 pm (Follow-ups chases it if missed).
        self.ai.push(
            "intake_classify",
            classification(
                "commitment",
                "Promises the certificate of analysis for EXP-0409 by 6 pm",
                ["will send the CoA for EXP-0409 by 6 pm today"],
                commitment={
                    "promise": "send the certificate of analysis",
                    "due_text": "by 6 pm today",
                    "due_local": None,
                    "involves_document": True,
                    "evidence": "will send the CoA for EXP-0409 by 6 pm today",
                },
            ),
        )
        await self.receive(
            "coa-promise",
            "Noted Priya ji, we will send the CoA for EXP-0409 by 6 pm today.\n\nHitesh",
            sender=_email("gujarat", "hitesh"),
            subject="Re: CoA for EXP-0409",
            sent_at=now - timedelta(hours=2),
            thread="coa-0409",
        )
        self.s.bump("threads")

        # 6. A bank's payment advice (Collections: a suggested payment, never applied).
        inv = self.s.invoices[388]
        self.ai.push(
            "intake_classify",
            classification("payment_advice", f"Bank advice of a payment against {inv['ref']}",
                           ["has been credited to your account"]),
        )  # fmt: skip
        await self.receive(
            "advice-coastal",
            f"Dear Customer,\n\nWe advise that {inv['currency']} {inv['outstanding_amount']} has "
            f"been credited to your account on {(self.s.today - timedelta(days=1)).isoformat()} "
            f"by order of VELDHUIS PHARMA B.V., ref CB26113044, against invoice {inv['ref']}.\n\n"
            "Coastal Bank Ltd., Trade Finance",
            sender=_email("coastal", "tradefinance"),
            subject="Inward remittance advice CB26113044",
            sent_at=now - timedelta(hours=1),
            thread="advice-coastal",
        )
        self.s.bump("threads")

        # 7. An email status question from Busan Textile.
        self.ai.push(
            "intake_classify",
            classification(
                "query", "Asks for the ETA of EXP-0394", ["ETA of EXP-0394"],
                facts=[{"kind": "reference", "label": "Shipment", "value": "EXP-0394",
                        "evidence": "EXP-0394"}],
            ),
        )  # fmt: skip
        await self.receive(
            "eta-busan",
            "Hi, can you share the latest ETA of EXP-0394? Our warehouse needs to plan.",
            sender=_email("busan", "minjun"),
            subject="ETA of EXP-0394",
            sent_at=now - timedelta(minutes=40),
            thread="eta-busan",
        )
        self.s.bump("threads")
        assert bl.message_id is not None

    # ---------------------------------------------------------------- Document reading + check

    async def document_reading(self) -> None:
        sid = self.shipment(BL_SHIPMENT)["id"]
        docs = (await self.api.get("documents", shipment_id=sid, document_type_code="BL_DRAFT"))[
            "items"
        ]
        if not docs:
            return
        doc_id = docs[0]["id"]
        self.bl_document_id = doc_id
        render = DocumentRenderService(
            document_scope(self.w.sessions), self.w.storage, PdfiumRenderer(), RENDER, wait_s=0
        )
        await render.render(self.s.ctx, uuid.UUID(doc_id))
        before = self._queued_runs()
        await self.api.post(f"documents/{doc_id}/extract", expect=(200, 201, 202))
        runner = ExtractionRunner(
            workflow_scope(self.w.sessions),
            self.w.storage,
            self.w.queue,
            readers_for(self.w.router),
            ocr=None,
        )
        self.ai.document = self.bl_file
        for run_id in [r for r in self._queued_runs() if r not in before]:
            await runner.run(self.s.ai_ctx, run_id)
        self.ai.document = None
        # Document check across the shipment's documents: HS code and consignee mismatches,
        # a correction request to BlueWave waiting in Approvals.
        await self.api.post(f"shipments/{sid}/ai-check", expect=(200,))
        self.s.bump("documents_read")

    def _queued_runs(self) -> list[uuid.UUID]:
        return [
            uuid.UUID(str(t.payload["run_id"]))
            for t in self.w.queue.enqueued
            if t.task == EXTRACTION_TASK
        ]

    # ---------------------------------------------------------------- collections

    async def collections(self) -> None:
        """Reminders for the most overdue unpaid invoices (the Money tab)."""
        for number in (386, 389):
            await self.api.post(
                f"invoices/{self.s.invoices[number]['id']}/reminders", user="finance"
            )
            self.s.bump("reminders")

    # ---------------------------------------------------------------- incentives (IN pack)

    async def incentives(self) -> None:
        """RoDTEP claims on two shipped orders: one eligible, one blocked because the shipping
        bill lacks the RoDTEP declaration (a correction to Shah & Co. waits in Approvals)."""
        if (await self.api.get("incentives", user="finance"))["items"]:
            return
        for number, declared in ((384, True), (387, False)):
            inv = self.s.invoices[number]
            etd = datetime.fromisoformat(self.shipment(number)["etd"])
            data: dict[str, Any] = {
                "invoice_value": inv["total_amount"],
                "invoice_currency": inv["currency"],
            }
            if declared:
                data["rodtep_claimed"] = True
            await self.api.post(
                "incentives",
                {
                    "shipment_id": self.shipment(number)["id"],
                    "invoice_id": inv["id"],
                    "programme_code": "RODTEP",
                    "declaration_ref": f"SB-73{number}01",
                    "declaration_date": (etd - timedelta(days=1)).date().isoformat(),
                    "declaration_data": data,
                    "currency": "INR",
                    "expected_amount": "18400.00" if declared else "21750.00",
                    "broker_party_id": self.s.parties["shah"],
                },
                user="finance",
            )
            self.s.bump("incentive_claims")

    # ---------------------------------------------------------------- freight

    async def freight(self) -> None:
        """Two quotes on the Mundra-Hamburg DG lane for EXP-0415; choosing the cheaper one is a
        decision with its landed cost (Money and Decisions tabs)."""
        sid = self.shipment(415)["id"]
        if (await self.api.get("freight-quotes", shipment_id=sid))["items"]:
            return
        valid = (self.s.today + timedelta(days=21)).isoformat()
        quotes = []
        for provider, ocean, transit, free in (
            ("bluewave", "1850", 24, 10),
            ("hapag", "2100", 22, 14),
        ):
            quotes.append(
                await self.api.post(
                    "freight-quotes",
                    {
                        "provider_party_id": self.s.parties[provider],
                        "shipment_id": sid,
                        "origin": "INMUN",
                        "destination": "DEHAM",
                        "equipment": "22G1",
                        "container_count": 1,
                        "transit_days": transit,
                        "free_days_destination": free,
                        "valid_until": valid,
                        "charges": [
                            {"code": "OCEAN", "side": "freight", "unit_amount": ocean,
                             "currency": "USD"},
                            {"code": "BAF", "side": "freight", "unit_amount": "310",
                             "currency": "USD"},
                            {"code": "THC", "side": "origin", "unit_amount": "165",
                             "currency": "USD"},
                            {"code": "DOC", "side": "origin", "basis": "per_bl",
                             "unit_amount": "45", "currency": "USD"},
                        ],
                    },
                )
            )  # fmt: skip
        await self.api.post(f"freight-quotes/{quotes[0]['id']}/select")
        self.s.bump("freight_quotes", len(quotes))

    # ---------------------------------------------------------------- deadline-risk follow-up

    async def follow_up_deadline(self) -> None:
        """EXP-0408's SI cut-off is in 18 hours and BlueWave hasn't confirmed the SI: Follow-ups
        drafts a reminder that expires at the cut-off (the Deadline-risk tab)."""
        ship = self.shipment(408)
        booking = ship["current_booking"]
        cutoff_at = (clock.now() + timedelta(hours=18)).replace(microsecond=0)
        await self.api.call(
            "PUT",
            f"shipments/{ship['id']}/bookings/{booking['id']}/cutoffs/si",
            {"at": cutoff_at.isoformat()},
        )
        # Drafted in working hours for the recipient (Mumbai): 11:00 local today.
        working = datetime.combine(clock.now().date(), time(5, 30), tzinfo=UTC)
        with clock.frozen_at(working):
            async with tenant_session(self.s.ctx, self.w.sessions) as s:
                repos = FollowUpRepositories.on(s)
                service = FollowUpService(
                    self.s.ctx,
                    repos,
                    ApprovalService(
                        self.s.ctx, repos.approvals, settings=ApprovalSettings.from_config()
                    ),
                    memory=ConfirmedMemoryFacts(MemoryItemRepository(s)),
                    settings=FollowUpServiceSettings.from_config(),
                )
                await service.on_cutoff_reminder(
                    uuid.UUID(ship["id"]),
                    booking_id=uuid.UUID(booking["id"]),
                    cutoff=CutoffKind.SI,
                    cutoff_at=cutoff_at,
                )
        self.s.bump("follow_ups")

    # ---------------------------------------------------------------- memory

    async def memory(self) -> None:
        """Facts the AI learned: two confirmed (used in drafts), two proposed (awaiting a person)."""
        ravi = next(c for c in self.s.contacts["bluewave"] if c["name"] == "Ravi Kumar")
        items = [
            ("bluewave", MemoryKind.PREFERENCE,
             "Ravi at BlueWave prefers email.",
             {"field": "preferred_channel", "value": "email", "contact_id": ravi["id"]},
             True),
            ("rhein", MemoryKind.FACT,
             "Rhein Chemie wants the 8-digit HS code (29141100) on every BL and invoice.",
             {"field": "hs_code_digits", "value": "8"}, True),
            ("alnoor", MemoryKind.FACT,
             "Al Noor Foodstuff usually pays about 5 days after the due date.",
             {"field": "payment_delay_days", "value": "5"}, False),
            ("busan", MemoryKind.PREFERENCE,
             "Busan Textile asks for the certificate of origin with every shipment.",
             {"field": "required_document", "value": "COO"}, False),
        ]  # fmt: skip
        confirm: list[str] = []
        async with tenant_session(self.s.ctx, self.w.sessions) as s:
            service = MemoryService(
                self.s.ctx,
                MemoryItemRepository(s),
                PartyRepository(s),
                ProductRepository(s),
                AuditRepository(s),
                EventRepository(s),
            )
            for key, kind, text, structured, confirmed in items:
                read = await service.propose(
                    MemoryProposal(
                        scope=MemoryScope.PARTY,
                        scope_id=uuid.UUID(self.s.parties[key]),
                        kind=kind,
                        text=text,
                        structured=structured,
                        source=MemorySource.LEARNING,
                        provenance=[
                            ProvenanceEntry(
                                kind="approval_edit",
                                ref=f"demo:{key}",
                                summary="Learned from three similar edits in Approvals",
                            )
                        ],
                        confidence=Decimal("0.82"),
                        dedupe_key=f"demo:{key}:{structured['field']}",
                    )
                )
                if confirmed and read.status.value == "proposed":
                    confirm.append(str(read.id))
        for memory_id in confirm:
            await self.api.post(f"memory/{memory_id}/confirm", {"note": "Checked with the team"})
        self.s.bump("memory_items", len(items))

    # ---------------------------------------------------------------- tracking

    async def tracking(self) -> None:
        """Carrier events (fake provider) for the tracked shipments: gate-in, loading and
        departure move each from Customs to At sea through the same coordinator as live data."""
        settings = get_settings()
        tracked = [s for s in SHIPMENTS if s.tracked]
        subs: list[tuple[uuid.UUID, str]] = []
        for spec in tracked:
            ship = self.shipment(spec.number)
            containers = await self.api.get(f"shipments/{ship['id']}/containers")
            if not containers:
                continue
            box = containers[0]["container_number"]
            booking = ship["current_booking"]
            lane = LANES[spec.lane]
            etd = datetime.fromisoformat(booking["etd"])

            def ev(
                code: str,
                at: datetime,
                *,
                role: LocationRole = LocationRole.ORIGIN,
                cls: EventClassifier = EventClassifier.ACT,
                loc: str = lane.pol,
                _n: int = spec.number,
                _b: dict[str, Any] = booking,
                _box: str = box,
            ) -> ProviderEvent:
                return carrier_event(code, at, role=role, cls=cls, loc=loc, number=_n,
                                     booking=_b, container=_box)  # fmt: skip

            self.w.tracking.script(
                box,
                TrackingSnapshot(
                    status=SubscriptionStatus.ACTIVE,
                    events=(
                        ev("GTIN", etd - timedelta(hours=30)),
                        ev("LOAD", etd - timedelta(hours=4)),
                        ev("DEPA", etd + timedelta(hours=3)),
                        ev("ARRI", datetime.fromisoformat(booking["eta"]),
                           role=LocationRole.DESTINATION, cls=EventClassifier.EST, loc=lane.pod),
                    ),
                ),
            )  # fmt: skip
            async with tracking_unit(self.s.ctx, self.w.sessions) as u:
                service = build_tracking_service(
                    self.s.ctx, u, providers=self.w.providers, settings=settings
                )
                sub = await service.subscribe(
                    uuid.UUID(ship["id"]),
                    TrackingSubscribe(ref_type=TrackingRefType.CONTAINER, ref_value=box),
                )
                subs.append((sub.id, box))
        sync = TrackingSyncService(
            self.w.sessions,
            self.w.providers,
            settings=tracking_settings(settings),
            build=lambda ctx, unit: build_tracking_service(
                ctx, unit, providers=self.w.providers, settings=settings
            ),
        )
        # The worker's first pass registers each container with the provider ...
        await sync.poll_tenant(self.s.ctx)
        # ... and its next pass (an interval later) brings the carrier's events: ingest them now.
        for sub_id, box in subs:
            async with tracking_unit(self.s.ctx, self.w.sessions) as u:
                row = await u.tracking.subscriptions.get(sub_id)
                if row is None:
                    continue
                service = build_tracking_service(
                    self.s.ctx, u, providers=self.w.providers, settings=settings
                )
                await service.ingest(row, self.w.tracking.snapshots[box])
        # Whatever the carrier data didn't sail (it always should) is recorded by hand.
        for spec in tracked:
            ship = await self.api.get(f"shipments/{self.shipment(spec.number)['id']}")
            if ship["tracks"]["ops"]["state"] != "sailed":
                etd = datetime.fromisoformat(ship["current_booking"]["etd"])
                await self.s.milestone(ship["id"], "SAILED", etd + timedelta(hours=3))
            self.s.shipments[spec.number] = await self.api.get(f"shipments/{ship['id']}")
        self.s.bump("tracked_shipments", len(tracked))

    # ---------------------------------------------------------------- automations

    async def automations(self) -> None:
        """Approval levels per automation, and a few decisions so the stats aren't empty.

        Every policy stays at "always ask": raising a level needs the pair's autonomy gate met on
        the workspace's own evidence (ADR 0213, ADR 0210 §5.1), and a fresh demo workspace has
        none. The gates read real shadow comparisons, real human decisions and the deployment's
        nightly golden-set results (`evals/results/latest.json`, shared by every tenant), so the
        seed does not invent evidence for them; `send_message` to a customer has no gate at all
        and can never run on its own. The Automations readiness screen shows what each pair still
        needs. Lowering is always allowed, so re-seeding an older demo workspace also works."""
        policies = [
            ("smart_inbox", "send_message", "customer"),
            ("follow_ups", "send_reminder", "regular_forwarder"),
            ("follow_ups", "send_reminder", "customer"),
            ("document_check", "request_amendment", "regular_forwarder"),
            ("collections", "send_payment_reminder", "customer"),
            ("live_tracking", "send_buyer_update", "customer"),
        ]
        for key, action, recipient in policies:
            body = {"action_type": action, "recipient_class": recipient, "level": "always_ask"}
            await self.api.call("PUT", f"automations/{key}/policy", body)
        # Decide some of what's waiting so the stats aren't empty: the bank advice's
        # acknowledgement is approved as-is (the PO's stays for the walkthrough), and the PI is
        # finalised.
        coastal = self.s.parties["coastal"]
        inbox = (await self.api.get("approvals", automation="smart_inbox", limit=50))["items"]
        for approval in [a for a in inbox if (a.get("recipient") or {}).get("party_id") == coastal]:
            await self.api.post(f"approvals/{approval['id']}/approve", {}, user="ops")
        drafting = (await self.api.get("approvals", automation="document_drafting", limit=50))[
            "items"
        ]
        for approval in [a for a in drafting if "PI" in a["summary"] or "roforma" in a["summary"]][
            :1
        ]:
            await self.api.post(f"approvals/{approval['id']}/approve", {}, user="owner")
        self.s.bump("policies", len(policies))

    # ---------------------------------------------------------------- closing (ADR 0071)

    async def closing(self) -> None:
        """A shipment closes only when all four status tracks are complete: delivered, documents
        released, paid and realised (bank advice, e-BRC filed and issued), the RoDTEP credit
        received. Recorded here by hand, as finance would, then the shipment is closed."""
        for spec in [s for s in SHIPMENTS if s.progress == "closed"]:
            sid = self.shipment(spec.number)["id"]
            records = await self.api.get("realisations", shipment_id=sid, user="finance")
            for record in records["items"]:
                for stage, ref in (
                    ("bank_advice", f"FIRA{spec.number}01"),
                    ("ebrc_filed", f"EBRCF{spec.number}"),
                    ("ebrc_issued", f"EBRC{spec.number}0001"),
                ):
                    if record["status"] == "complete":
                        break
                    record = await self.api.post(
                        f"realisations/{record['id']}/stages",
                        {"stage": stage, "reference": ref},
                        user="finance",
                    )
            claims = await self.api.get("incentives", shipment_id=sid, user="finance")
            for claim in claims["items"]:
                for status in ("claimed", "received"):
                    if claim["status"] in ("received", "rejected", "expired", "blocked"):
                        break
                    body: dict[str, Any] = {"status": status}
                    if status == "received":
                        # A credit is recorded with its amount (ADR 0105).
                        body["received_amount"] = claim["expected_amount"]
                    claim = await self.api.patch(
                        f"incentives/{claim['id']}", body, claim["version"], user="finance"
                    )
            await self.s.to(sid, "shipment", "closed")
            self.s.shipments[spec.number] = await self.api.get(f"shipments/{sid}")
            self.s.bump("closed_shipments")


__all__ = ["DemoFlows", "PartyRole"]
