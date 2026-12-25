"""Invoice image display stays identical while its empty fallback uses one query."""
from crm.models import Lead, ProductionOrder, ProductReferenceImage
import io
from PIL import Image
from django.core.files.uploadedfile import SimpleUploadedFile
from crm.tests import test_step3a_invoice_performance as fixture
from crm.views_invoice import _invoice_reference_images


class InvoiceImageDisplayTests(fixture.InvoiceProfileBudgetTests):
    def setUp(self):
        super().setUp()
        opportunity = self.invoice.opportunity
        opportunity.lead = Lead.objects.create(account_brand="Isolated image source", market="BD", assigned_to=self.user)
        opportunity.save(update_fields=["lead"])
        self.order = ProductionOrder.objects.create(
            title="Isolated UI display order", opportunity=opportunity,
            lead_id=opportunity.lead_id, customer=self.customer,
        )
        self.invoice.order = self.order
        self.invoice.save(update_fields=["order"])

    def image(self):
        stream = io.BytesIO()
        Image.new("RGB", (2, 2), "white").save(stream, format="JPEG")
        return SimpleUploadedFile("isolated-image.jpg", stream.getvalue(), content_type="image/jpeg")

    def test_matching_empty_sources_use_one_query(self):
        with self.assertNumQueries(1):
            self.assertEqual(_invoice_reference_images(self.invoice), [])
        self.check_route("invoice_view", (self.invoice.pk,))

    def test_different_lead_source_keeps_fallback(self):
        self.order.lead = None
        self.order.save(update_fields=["lead"])
        image = ProductReferenceImage.objects.create(
            lead_id=self.invoice.opportunity.lead_id, slot=1,
            image=self.image(), caption="Lead reference",
        )
        with self.assertNumQueries(2):
            self.assertEqual([row.pk for row in _invoice_reference_images(self.invoice)], [image.pk])

    def test_different_opportunity_keeps_fallback(self):
        self.order.opportunity = None
        self.order.lead = None
        self.order.save(update_fields=["opportunity", "lead"])
        image = ProductReferenceImage.objects.create(
            opportunity=self.invoice.opportunity, slot=1,
            image=self.image(), caption="Invoice reference",
        )
        with self.assertNumQueries(2):
            self.assertEqual([row.pk for row in _invoice_reference_images(self.invoice)], [image.pk])

    def test_existing_production_image_keeps_priority(self):
        image = ProductReferenceImage.objects.create(
            production_order=self.order, slot=1,
            image=self.image(), caption="Production reference",
        )
        with self.assertNumQueries(1):
            self.assertEqual([row.pk for row in _invoice_reference_images(self.invoice)], [image.pk])

    def test_legacy_blank_image_record_is_preserved(self):
        image = ProductReferenceImage(opportunity=self.invoice.opportunity, slot=1, image="")
        ProductReferenceImage.objects.bulk_create([image])
        with self.assertNumQueries(1):
            self.assertEqual([row.pk for row in _invoice_reference_images(self.invoice)], [image.pk])
