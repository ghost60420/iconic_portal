# crm/forms.py
# Cleaned and fixed version of your full forms file
# Fixes:
# 1) Removed duplicate imports and duplicate class blocks
# 2) Kept only one MultiFileInput and one helper for multi upload
# 3) Fixed MultipleFileField to work with request.FILES.getlist
# 4) Fixed AccountingEntryForm attachments clean logic
# 5) Fixed BD daily form to lock BD rules on server and save subtype
# 6) Removed double "return cleaned"
# 7) Removed broken stray indented imports inside BDStaffMonthForm
# 8) Kept ShipmentForm helpers only once
# 9) Added safe money validation and stable widgets

from decimal import Decimal
from uuid import uuid4
from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.contrib.auth import get_user_model

from .models import (
    AccountingEntry,
    AccountingAttachment,
    AccountingDocument,
    BDStaff,
    BDStaffMonth,
    CashBankAccount,
    Customer,
    Event,
    InventoryItem,
    Invoice,
    InvoicePayment,
    InvoiceSettings,
    Lead,
    Opportunity,
    ProductionOrder,
    Shipment,
    Product,
    ProductReferenceImage,
    Fabric,
    Accessory,
    Trim,
    ThreadOption,
    LibraryAttachment,
    lead_product_interest_choices,
)
from .services.financial_permissions import accessible_financial_sides
from .services.living_catalog import CATALOG_IMAGE_FIELDS, prepare_catalog_image
from .services.financial_journal import JournalError, resolve_open_financial_period
from .services.payment_reconciliation import (
    customer_payment_reference_exists,
    invoice_payment_side,
)
from .services.receivable_accounting import (
    FACTORY_FUNDING_ONLY_ACCOUNT_NAMES,
    customer_payment_method_available,
    CUSTOMER_PAYMENT_METHOD_CHOICES,
    PAYMENT_METHOD_ACCOUNT_KINDS,
)

# --------------------------------------------------
# Opportunity production assignment
# --------------------------------------------------
class OpportunityProductionTypeForm(forms.ModelForm):
    """Optional production assignment on the existing opportunity edit screen."""

    class Meta:
        model = Opportunity
        fields = ("production_type", "third_party_name", "third_party_notes")
        labels = {
            "production_type": "Production Type",
            "third_party_name": "Third Party Name (optional)",
            "third_party_notes": "Notes (optional)",
        }
        widgets = {
            "third_party_notes": forms.Textarea(attrs={"rows": 3}),
        }


# --------------------------------------------------
# Shared multi file widgets
# --------------------------------------------------
class MultiFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    """
    Use this with MultiFileInput.
    In the view, use request.FILES.getlist("attachments") to save.
    This clean returns a list of files.
    """
    def clean(self, data, initial=None):
        if not data:
            return []
        parent_clean = super(MultipleFileField, self).clean
        if isinstance(data, (list, tuple)):
            return [parent_clean(f, initial) for f in data]
        return [parent_clean(data, initial)]


# --------------------------------------------------
# Lead form
# --------------------------------------------------
class LeadForm(forms.ModelForm):
    reference_image_1 = forms.ImageField(
        required=False,
        label="Image 1",
        widget=forms.ClearableFileInput(attrs={"accept": ".jpg,.jpeg,.png,.webp,image/jpeg,image/png,image/webp"}),
    )
    reference_caption_1 = forms.CharField(
        required=False,
        label="Caption / style name 1",
        max_length=160,
        widget=forms.TextInput(attrs={"placeholder": "Style 1 Hoodie"}),
    )
    reference_image_2 = forms.ImageField(
        required=False,
        label="Image 2",
        widget=forms.ClearableFileInput(attrs={"accept": ".jpg,.jpeg,.png,.webp,image/jpeg,image/png,image/webp"}),
    )
    reference_caption_2 = forms.CharField(
        required=False,
        label="Caption / style name 2",
        max_length=160,
        widget=forms.TextInput(attrs={"placeholder": "Style 2 T Shirt"}),
    )
    reference_image_3 = forms.ImageField(
        required=False,
        label="Image 3",
        widget=forms.ClearableFileInput(attrs={"accept": ".jpg,.jpeg,.png,.webp,image/jpeg,image/png,image/webp"}),
    )
    reference_caption_3 = forms.CharField(
        required=False,
        label="Caption / style name 3",
        max_length=160,
        widget=forms.TextInput(attrs={"placeholder": "Style 3 Sweatpant"}),
    )
    reference_image_4 = forms.ImageField(
        required=False,
        label="Image 4",
        widget=forms.ClearableFileInput(attrs={"accept": ".jpg,.jpeg,.png,.webp,image/jpeg,image/png,image/webp"}),
    )
    reference_caption_4 = forms.CharField(
        required=False,
        label="Caption / style name 4",
        max_length=160,
        widget=forms.TextInput(attrs={"placeholder": "Style 4"}),
    )
    reference_image_5 = forms.ImageField(
        required=False,
        label="Image 5",
        widget=forms.ClearableFileInput(attrs={"accept": ".jpg,.jpeg,.png,.webp,image/jpeg,image/png,image/webp"}),
    )
    reference_caption_5 = forms.CharField(
        required=False,
        label="Caption / style name 5",
        max_length=160,
        widget=forms.TextInput(attrs={"placeholder": "Style 5"}),
    )
    reference_image_6 = forms.ImageField(
        required=False,
        label="Image 6",
        widget=forms.ClearableFileInput(attrs={"accept": ".jpg,.jpeg,.png,.webp,image/jpeg,image/png,image/webp"}),
    )
    reference_caption_6 = forms.CharField(
        required=False,
        label="Caption / style name 6",
        max_length=160,
        widget=forms.TextInput(attrs={"placeholder": "Style 6"}),
    )

    class Meta:
        model = Lead
        fields = [
            "account_brand",
            "website",
            "market",
            "country",
            "region",
            "city",
            "source",
            "source_channel",
            "lead_type",
            "brand_stage",
            "outbound_method",
            "outbound_status",
            "lead_status",
            "priority",
            "priority_level",
            "product_category",
            "primary_product_type",
            "product_interest",
            "order_quantity",
            "budget",
            "preferred_contact_time",
            "owner",
            "assigned_to",
            "next_follow_up_date",
            "last_outreach_date",
            "last_reply_date",
            "contact_name",
            "email",
            "phone",
            "instagram_handle",
            "linkedin_url",
            "attachment",
            "target_order_volume_min",
            "target_order_volume_max",
            "brand_fit_score",
            "ideal_customer_profile_match",
            "qualification_status",
            "qualification_reason",
            "confidence_level",
            "target_order_range_estimate",
            "product_category_guess",
            "recommended_channel",
            "recommended_next_action",
            "disqualification_reason",
            "notes",
        ]
        widgets = {
            "next_follow_up_date": forms.DateInput(attrs={"type": "date"}),
            "last_outreach_date": forms.DateInput(attrs={"type": "date"}),
            "last_reply_date": forms.DateInput(attrs={"type": "date"}),
            "target_order_volume_min": forms.NumberInput(attrs={"min": 0, "step": 1}),
            "target_order_volume_max": forms.NumberInput(attrs={"min": 0, "step": 1}),
            "brand_fit_score": forms.NumberInput(attrs={"min": 0, "max": 100, "step": 1}),
            "website": forms.TextInput(attrs={"placeholder": "https://"}),
            "instagram_handle": forms.TextInput(attrs={"placeholder": "@brand"}),
            "linkedin_url": forms.URLInput(attrs={"placeholder": "https://linkedin.com/company/..."}),
            "qualification_reason": forms.Textarea(attrs={"rows": 3}),
            "recommended_channel": forms.TextInput(attrs={"placeholder": "Email, Instagram"}),
            "recommended_next_action": forms.TextInput(attrs={"placeholder": "Follow up, call, etc"}),
            "target_order_range_estimate": forms.TextInput(attrs={"placeholder": "1000-5000 pcs"}),
            "product_category_guess": forms.TextInput(attrs={"placeholder": "Activewear"}),
            "confidence_level": forms.NumberInput(attrs={"min": 0, "max": 100, "step": 1}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        category_choices = [("", "Select a category")] + list(Opportunity.PRODUCT_CATEGORY_CHOICES)
        interest_choices = [("", "Select an interest")] + list(lead_product_interest_choices())

        if "product_category" in self.fields:
            self.fields["product_category"].choices = category_choices
            self.fields["product_category"].required = True
            self.fields["product_category"].widget.attrs.update({"class": "form-control"})

            current_value = getattr(self.instance, "product_category", "") or ""
            if current_value and current_value not in dict(Opportunity.PRODUCT_CATEGORY_CHOICES):
                self.fields["product_category"].choices.append((current_value, current_value))

        if "primary_product_type" in self.fields:
            self.fields["primary_product_type"].choices = [("", "Select a product type")] + list(Opportunity.PRODUCT_TYPE_CHOICES)
            self.fields["primary_product_type"].required = False
            self.fields["primary_product_type"].widget.attrs.update({"class": "form-control"})

        if "product_interest" in self.fields:
            self.fields["product_interest"].choices = interest_choices
            self.fields["product_interest"].required = True
            self.fields["product_interest"].widget.attrs.update({"class": "form-control"})

            current_value = getattr(self.instance, "product_interest", "") or ""
            if current_value and current_value not in dict(self.fields["product_interest"].choices):
                self.fields["product_interest"].choices.append((current_value, current_value))

        if "assigned_to" in self.fields:
            self.fields["assigned_to"].queryset = get_user_model().objects.filter(
                is_active=True,
                employee_profile__is_archived=False,
            ).order_by("first_name", "last_name", "username")
            self.fields["assigned_to"].required = False
            self.fields["assigned_to"].empty_label = "Unassigned"
            self.fields["assigned_to"].widget.attrs.update({"class": "form-control"})

        if not self.instance.pk and not self.is_bound and "lead_type" in self.fields:
            self.fields["lead_type"].initial = "outbound"

    def _clean_reference_image(self, field_name):
        image = self.cleaned_data.get(field_name)
        if not image:
            return image
        extension = "." + image.name.rsplit(".", 1)[-1].lower() if "." in image.name else ""
        if extension not in ProductReferenceImage.ALLOWED_EXTENSIONS:
            raise ValidationError("Upload a JPG, PNG, or WEBP image.")
        if getattr(image, "size", 0) and image.size > ProductReferenceImage.MAX_UPLOAD_SIZE_BYTES:
            raise ValidationError("Reference image file size must be 8MB or smaller.")
        return image

    def clean_reference_image_1(self):
        return self._clean_reference_image("reference_image_1")

    def clean_reference_image_2(self):
        return self._clean_reference_image("reference_image_2")

    def clean_reference_image_3(self):
        return self._clean_reference_image("reference_image_3")

    def clean_reference_image_4(self):
        return self._clean_reference_image("reference_image_4")

    def clean_reference_image_5(self):
        return self._clean_reference_image("reference_image_5")

    def clean_reference_image_6(self):
        return self._clean_reference_image("reference_image_6")


# --------------------------------------------------
# Quick outbound lead form
# --------------------------------------------------
class QuickOutboundLeadForm(forms.ModelForm):
    class Meta:
        model = Lead
        fields = [
            "account_brand",
            "contact_name",
            "email",
            "phone",
            "website",
            "instagram_handle",
            "linkedin_url",
            "country",
            "product_interest",
            "target_order_volume_min",
            "target_order_volume_max",
            "source_channel",
            "outbound_method",
            "assigned_to",
            "notes",
        ]
        widgets = {
            "website": forms.TextInput(attrs={"placeholder": "https://"}),
            "instagram_handle": forms.TextInput(attrs={"placeholder": "@brand"}),
            "linkedin_url": forms.URLInput(attrs={"placeholder": "https://linkedin.com/company/..."}),
            "target_order_volume_min": forms.NumberInput(attrs={"min": 0, "step": 1}),
            "target_order_volume_max": forms.NumberInput(attrs={"min": 0, "step": 1}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "product_interest" in self.fields:
            self.fields["product_interest"].choices = [("", "Select an interest")] + list(lead_product_interest_choices())
        if "assigned_to" in self.fields:
            self.fields["assigned_to"].queryset = get_user_model().objects.filter(
                is_active=True,
                employee_profile__is_archived=False,
            ).order_by("first_name", "last_name", "username")

# --------------------------------------------------
# Library forms
# --------------------------------------------------
ACCESSORY_TYPE_CHOICES = [
    ("", "Select type"),
    ("Zipper", "Zipper"),
    ("Button", "Button"),
    ("Snap", "Snap"),
    ("Buckle", "Buckle"),
    ("Patch", "Patch"),
    ("Label", "Label"),
    ("Hang Tag", "Hang Tag"),
    ("Packaging", "Packaging"),
    ("Drawcord End", "Drawcord End"),
    ("Other", "Other"),
]

TRIM_TYPE_CHOICES = [
    ("", "Select type"),
    ("Neck Rib", "Neck Rib"),
    ("Cuff Rib", "Cuff Rib"),
    ("Waist Rib", "Waist Rib"),
    ("Elastic", "Elastic"),
    ("Drawcord", "Drawcord"),
    ("Tape", "Tape"),
    ("Binding", "Binding"),
    ("Webbing", "Webbing"),
    ("Piping", "Piping"),
    ("Other", "Other"),
]

THREAD_TYPE_CHOICES = [
    ("", "Select type"),
    ("Sewing Thread", "Sewing Thread"),
    ("Overlock Thread", "Overlock Thread"),
    ("Embroidery Thread", "Embroidery Thread"),
    ("Topstitch Thread", "Topstitch Thread"),
    ("Elastic Thread", "Elastic Thread"),
    ("Other", "Other"),
]

FABRIC_TYPE_CHOICES = [
    ("", "Select fabric type"),
    ("Mesh", "Mesh"),
    ("Single Jersey", "Single Jersey"),
    ("French Terry", "French Terry"),
    ("Fleece", "Fleece"),
    ("Rib", "Rib"),
    ("Interlock", "Interlock"),
    ("Pique", "Pique"),
    ("Tricot", "Tricot"),
    ("Woven", "Woven"),
    ("Denim", "Denim"),
    ("Other", "Other"),
]


def _format_gsm_label(value):
    text = str(value or "").strip()
    if not text:
        return ""
    return text if text.lower().endswith("gsm") else f"{text} GSM"


def _clean_positive_gsm(value):
    text = str(value or "").strip()
    if text.lower().endswith("gsm"):
        text = text[:-3].strip()
    if not text:
        return ""
    if not text.isdigit() or int(text) <= 0:
        raise ValidationError("Enter GSM as a positive whole number.")
    return str(int(text))


class FabricModelChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        parts = [obj.name]
        if obj.fabric_type and obj.fabric_type.strip().lower() != obj.name.strip().lower():
            parts.append(obj.fabric_type)
        if obj.composition:
            parts.append(obj.composition)
        gsm = _format_gsm_label(obj.gsm)
        if gsm:
            parts.append(gsm)
        return " | ".join(part for part in parts if part)


class CatalogImageFormMixin:
    image_widget_attrs = {
        "accept": ".jpg,.jpeg,.png,.webp,image/jpeg,image/png,image/webp",
        "class": "catalog-file-input",
    }

    def __init__(self, *args, **kwargs):
        self.can_view_internal = kwargs.pop("can_view_internal", False)
        super().__init__(*args, **kwargs)
        for _slot, field_name in CATALOG_IMAGE_FIELDS:
            if field_name in self.fields:
                self.fields[field_name].widget = forms.FileInput(attrs=self.image_widget_attrs)
                self.fields[field_name].required = False
        for field in self.fields.values():
            css_class = field.widget.attrs.get("class", "")
            field.widget.attrs["class"] = f"{css_class} catalog-input".strip()

    def _clean_catalog_image(self, field_name, slot):
        image = self.cleaned_data.get(field_name)
        if not image:
            return image
        return prepare_catalog_image(image, slot)

    def clean_image(self):
        return self._clean_catalog_image("image", 1)

    def clean_image_2(self):
        return self._clean_catalog_image("image_2", 2)

    def clean_image_3(self):
        return self._clean_catalog_image("image_3", 3)


class ProductForm(CatalogImageFormMixin, forms.ModelForm):
    main_fabric = FabricModelChoiceField(
        queryset=Fabric.objects.none(),
        required=False,
        empty_label="Select a fabric",
    )
    use_temporary_fabric = forms.BooleanField(required=False, widget=forms.HiddenInput)
    new_fabric_name = forms.CharField(label="Fabric name", max_length=200, required=False)
    new_fabric_type = forms.ChoiceField(label="Fabric type", choices=FABRIC_TYPE_CHOICES, required=False)
    new_fabric_gsm = forms.IntegerField(
        label="GSM",
        min_value=1,
        required=False,
        widget=forms.NumberInput(attrs={"min": 1, "step": 1}),
        error_messages={"min_value": "Enter GSM as a positive whole number.", "invalid": "Enter GSM as a positive whole number."},
    )
    new_fabric_composition = forms.CharField(label="Composition", max_length=200, required=False)

    class Meta:
        model = Product
        fields = [
            "product_code",
            "name",
            "product_type",
            "product_category",
            "main_fabric",
            "main_decoration",
            "short_description",
            "status",
            "image",
            "image_2",
            "image_3",
            "fit",
            "main_colour",
            "available_colours",
            "size_range",
            "default_moq",
            "notes",
            "tags",
            "accessories",
            "trims",
            "threads",
            "default_price",
            "internal_cost",
            "suggested_selling_price",
            "internal_notes",
            "is_active",
        ]
        widgets = {
            "short_description": forms.Textarea(attrs={"rows": 3}),
            "notes": forms.Textarea(attrs={"rows": 3}),
            "internal_notes": forms.Textarea(attrs={"rows": 3}),
            "accessories": forms.SelectMultiple(attrs={"size": 6}),
            "trims": forms.SelectMultiple(attrs={"size": 6}),
            "threads": forms.SelectMultiple(attrs={"size": 6}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["name"].label = "Product name"
        self.fields["product_type"].label = "Product type"
        self.fields["product_category"].label = "Category"
        self.fields["main_fabric"].label = "Main fabric"
        self.fields["main_fabric"].queryset = Fabric.objects.filter(is_active=True).exclude(status="Archived").order_by("name")
        self.fields["main_decoration"].label = "Main decoration"
        self.fields["main_decoration"].required = True
        self.fields["short_description"].required = True
        self.fields["status"].required = True
        self.fields["default_moq"].label = "MOQ"
        self.fields["main_colour"].label = "Main colour"
        self.fields["available_colours"].label = "Available colours"
        self.fields["accessories"].queryset = Accessory.objects.filter(is_active=True).order_by("name")
        self.fields["trims"].queryset = Trim.objects.filter(is_active=True).order_by("name")
        self.fields["threads"].queryset = ThreadOption.objects.filter(is_active=True).order_by("name")
        if not self.can_view_internal:
            for field_name in ("default_price", "internal_cost", "suggested_selling_price", "internal_notes"):
                self.fields.pop(field_name, None)

    def clean(self):
        cleaned = super().clean()
        use_temporary = cleaned.get("use_temporary_fabric")
        main_fabric = cleaned.get("main_fabric")
        has_legacy_fabric = bool(getattr(self.instance, "pk", None) and getattr(self.instance, "default_fabric", ""))

        self._new_fabric_data = None
        if use_temporary:
            required_fields = (
                ("new_fabric_name", "Enter the fabric name."),
                ("new_fabric_type", "Select the fabric type."),
                ("new_fabric_gsm", "Enter GSM as a positive whole number."),
                ("new_fabric_composition", "Enter the fabric composition."),
            )
            for field_name, message in required_fields:
                if not cleaned.get(field_name):
                    self.add_error(field_name, message)
            if not any(self.errors.get(field_name) for field_name, _message in required_fields):
                self._new_fabric_data = {
                    "name": cleaned["new_fabric_name"].strip(),
                    "fabric_type": cleaned["new_fabric_type"],
                    "gsm": str(cleaned["new_fabric_gsm"]),
                    "composition": cleaned["new_fabric_composition"].strip(),
                }
                cleaned["main_fabric"] = None
            return cleaned

        if not main_fabric and not has_legacy_fabric:
            self.add_error("main_fabric", "Select a fabric or use Add new fabric.")
        return cleaned

    def _resolve_new_fabric(self):
        if not self._new_fabric_data:
            return None
        data = self._new_fabric_data
        existing = (
            Fabric.objects.filter(
                is_active=True,
                name__iexact=data["name"],
                composition__iexact=data["composition"],
                gsm=data["gsm"],
                fabric_type=data["fabric_type"],
            )
            .exclude(status="Archived")
            .first()
        )
        if existing:
            return existing
        return Fabric.objects.create(
            name=data["name"],
            fabric_type=data["fabric_type"],
            gsm=data["gsm"],
            composition=data["composition"],
            best_use="Product catalog",
            status="Available",
        )

    def _resolve_legacy_fabric(self):
        if not getattr(self.instance, "pk", None):
            return None
        legacy_name = (getattr(self.instance, "default_fabric", "") or "").strip()
        if not legacy_name:
            return None
        matches = list(
            Fabric.objects.filter(is_active=True, name__iexact=legacy_name)
            .exclude(status="Archived")
            .order_by("pk")[:2]
        )
        return matches[0] if len(matches) == 1 else None

    def save(self, commit=True):
        product = super().save(commit=False)
        new_fabric = self._resolve_new_fabric()
        if new_fabric:
            product.main_fabric = new_fabric
        elif not product.main_fabric_id:
            legacy_fabric = self._resolve_legacy_fabric()
            if legacy_fabric:
                product.main_fabric = legacy_fabric
        if commit:
            product.save()
            self.save_m2m()
        return product


class FabricForm(CatalogImageFormMixin, forms.ModelForm):
    fabric_type = forms.ChoiceField(choices=FABRIC_TYPE_CHOICES, required=False)

    class Meta:
        model = Fabric
        fields = [
            "fabric_code",
            "name",
            "composition",
            "gsm",
            "best_use",
            "status",
            "image",
            "image_2",
            "image_3",
            "fabric_type",
            "stretch_type",
            "color_options",
            "notes",
            "tags",
            "fabric_group",
            "weave",
            "knit_structure",
            "construction",
            "surface",
            "handfeel",
            "drape",
            "warmth",
            "weight_class",
            "breathability",
            "sheerness",
            "shrinkage",
            "durability",
            "price_per_kg",
            "price_per_meter",
            "internal_cost",
            "suggested_selling_price",
            "internal_notes",
            "is_active",
        ]
        widgets = {
            "notes": forms.Textarea(attrs={"rows": 3}),
            "internal_notes": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["name"].label = "Fabric name"
        self.fields["best_use"].label = "Best use"
        for field_name in ("name", "composition", "gsm", "best_use", "status"):
            self.fields[field_name].required = True
        current_fabric_type = (getattr(self.instance, "fabric_type", "") or self.initial.get("fabric_type") or "").strip()
        if current_fabric_type and current_fabric_type not in dict(FABRIC_TYPE_CHOICES):
            self.fields["fabric_type"].choices = list(FABRIC_TYPE_CHOICES) + [(current_fabric_type, current_fabric_type)]
        self.fields["gsm"].widget = forms.NumberInput(attrs={"min": 1, "step": 1})
        self.fields["color_options"].label = "Colour"
        self.fields["stretch_type"].label = "Stretch"
        if not self.can_view_internal:
            for field_name in ("price_per_kg", "price_per_meter", "internal_cost", "suggested_selling_price", "internal_notes"):
                self.fields.pop(field_name, None)

    def clean_gsm(self):
        return _clean_positive_gsm(self.cleaned_data.get("gsm"))


class AccessoryForm(CatalogImageFormMixin, forms.ModelForm):
    accessory_type = forms.ChoiceField(choices=ACCESSORY_TYPE_CHOICES, required=True)

    class Meta:
        model = Accessory
        fields = [
            "accessory_code",
            "name",
            "accessory_type",
            "color",
            "status",
            "image",
            "image_2",
            "image_3",
            "material",
            "best_use",
            "notes",
            "tags",
            "size",
            "finish",
            "supplier",
            "price_per_unit",
            "internal_cost",
            "suggested_selling_price",
            "internal_notes",
            "is_active",
        ]
        widgets = {
            "notes": forms.Textarea(attrs={"rows": 3}),
            "internal_notes": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name in ("name", "accessory_type", "color", "status"):
            self.fields[field_name].required = True
        self.fields["color"].label = "Colour"
        self.fields["best_use"].label = "Best use"
        if not self.can_view_internal:
            for field_name in ("supplier", "price_per_unit", "internal_cost", "suggested_selling_price", "internal_notes"):
                self.fields.pop(field_name, None)


class TrimForm(CatalogImageFormMixin, forms.ModelForm):
    trim_type = forms.ChoiceField(choices=TRIM_TYPE_CHOICES, required=True)

    class Meta:
        model = Trim
        fields = [
            "trim_code",
            "name",
            "trim_type",
            "color",
            "status",
            "image",
            "image_2",
            "image_3",
            "material",
            "best_use",
            "notes",
            "tags",
            "width",
            "price_per_meter",
            "internal_cost",
            "suggested_selling_price",
            "internal_notes",
            "is_active",
        ]
        widgets = {
            "notes": forms.Textarea(attrs={"rows": 3}),
            "internal_notes": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name in ("name", "trim_type", "color", "status"):
            self.fields[field_name].required = True
        self.fields["color"].label = "Colour"
        self.fields["best_use"].label = "Best use"
        if not self.can_view_internal:
            for field_name in ("price_per_meter", "internal_cost", "suggested_selling_price", "internal_notes"):
                self.fields.pop(field_name, None)


class ThreadForm(CatalogImageFormMixin, forms.ModelForm):
    thread_type = forms.ChoiceField(choices=THREAD_TYPE_CHOICES, required=True)

    class Meta:
        model = ThreadOption
        fields = [
            "thread_code",
            "name",
            "thread_type",
            "color",
            "status",
            "image",
            "image_2",
            "image_3",
            "best_use",
            "notes",
            "tags",
            "count",
            "use_for",
            "brand",
            "price_per_cone",
            "internal_cost",
            "suggested_selling_price",
            "internal_notes",
            "is_active",
        ]
        widgets = {
            "notes": forms.Textarea(attrs={"rows": 3}),
            "internal_notes": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name in ("name", "thread_type", "color", "status"):
            self.fields[field_name].required = True
        self.fields["color"].label = "Colour"
        self.fields["use_for"].label = "Legacy use field"
        self.fields["best_use"].label = "Best use"
        if not self.can_view_internal:
            for field_name in ("price_per_cone", "internal_cost", "suggested_selling_price", "internal_notes"):
                self.fields.pop(field_name, None)


# --------------------------------------------------


class LibraryAttachmentForm(forms.ModelForm):
    class Meta:
        model = LibraryAttachment
        fields = ["title", "category", "file", "note"]
        widgets = {
            "title": forms.TextInput(attrs={"placeholder": "Catalog or document title"}),
            "note": forms.Textarea(attrs={"rows": 2, "placeholder": "Optional note"}),
        }
# Accounting entry form (supports multi attachments)
# --------------------------------------------------
STATUS_CHOICES = [
    ("", "Select"),
    ("PAID", "Paid"),
    ("UNPAID", "Unpaid"),
    ("PENDING", "Pending"),
    ("PARTIAL", "Partial"),
    ("CANCELLED", "Cancelled"),
]

MAIN_TYPE_CHOICES = [
    ("", "Select"),
    ("INCOME", "Income"),
    ("COGS", "COGS"),
    ("EXPENSE", "Expense"),
    ("TRANSFER", "Transfer"),
    ("TAX", "Tax"),
    ("OTHER", "Other"),
]

BD_MAIN_TYPE_CHOICES = [
    ("", "Select"),
    ("Office Rent", "Office Rent"),
    ("Utility Bill", "Utility Bill"),
    ("WiFi Bill", "WiFi Bill"),
    ("Salary", "Salary"),
    ("Overtime", "Overtime"),
    ("Transport", "Transport"),
    ("Food", "Food"),
    ("Production Cost", "Production Cost"),
    ("Sewing Cost", "Sewing Cost"),
    ("Fabric", "Fabric"),
    ("Accessories", "Accessories"),
    ("Printing", "Printing"),
    ("Embroidery", "Embroidery"),
    ("Delivery", "Delivery"),
    ("Maintenance", "Maintenance"),
    ("Loan", "Loan"),
    ("Advance", "Advance"),
    ("Customer Payment", "Customer Payment"),
    ("Other Income", "Other Income"),
    ("Other Expense", "Other Expense"),
]

BD_FLOW_CHOICES = [
    ("IN", "IN"),
    ("OUT", "OUT"),
]


def _choices_with_current(choices, *values):
    normalized = {str(value) for value, _label in choices}
    result = list(choices)
    for value in values:
        value = (value or "").strip()
        if value and value not in normalized:
            result.append((value, value))
            normalized.add(value)
    return result


class AccountingEntryForm(forms.ModelForm):
    attachments = MultipleFileField(
        required=False,
        widget=MultiFileInput(attrs={"class": "form-control", "multiple": True}),
    )

    status = forms.ChoiceField(
        choices=STATUS_CHOICES,
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    main_type = forms.ChoiceField(
        choices=MAIN_TYPE_CHOICES,
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    class Meta:
        model = AccountingEntry
        fields = [
            "date",
            "side",
            "direction",
            "status",
            "main_type",
            "sub_type",
            "customer",
            "opportunity",
            "production_order",
            "shipment",
            "currency",
            "amount_original",
            "rate_to_cad",
            "rate_to_bdt",
            "description",
            "internal_note",
        ]
        widgets = {
            "date": forms.DateInput(attrs={"type": "date", "class": "form-control"}),
            "side": forms.Select(attrs={"class": "form-select"}),
            "direction": forms.Select(attrs={"class": "form-select"}),
            "sub_type": forms.TextInput(attrs={"class": "form-control"}),
            "customer": forms.Select(attrs={"class": "form-select"}),
            "opportunity": forms.Select(attrs={"class": "form-select"}),
            "production_order": forms.Select(attrs={"class": "form-select"}),
            "shipment": forms.Select(attrs={"class": "form-select"}),
            "currency": forms.Select(attrs={"class": "form-select"}),
            "amount_original": forms.NumberInput(attrs={"class": "form-control", "step": "0.01", "min": "0"}),
            "rate_to_cad": forms.NumberInput(attrs={"class": "form-control", "step": "0.0001"}),
            "rate_to_bdt": forms.NumberInput(attrs={"class": "form-control", "step": "0.0001"}),
            "description": forms.Textarea(attrs={"class": "form-control", "rows": 3}),
            "internal_note": forms.Textarea(attrs={"class": "form-control", "rows": 3}),
        }

    def __init__(self, *args, lock_side=None, lock_direction=None, lock_currency=None, bd_mode=False, **kwargs):
        super().__init__(*args, **kwargs)

        current_status = ""
        current_main_type = ""
        if self.instance and self.instance.pk:
            current_status = (self.instance.status or "").strip()
            current_main_type = (self.instance.main_type or "").strip()
        current_status = current_status or (self.initial.get("status") or "")
        current_main_type = current_main_type or (self.initial.get("main_type") or "")
        legacy_main_type = ""
        if self.is_bound:
            posted_main_type = (self.data.get(self.add_prefix("main_type")) or "").strip()
            legacy_values = {value for value, _label in MAIN_TYPE_CHOICES if value}
            if posted_main_type in legacy_values:
                legacy_main_type = posted_main_type

        if bd_mode:
            if "direction" in self.fields:
                self.fields["direction"].choices = BD_FLOW_CHOICES
            if "status" in self.fields:
                self.fields["status"].choices = _choices_with_current(STATUS_CHOICES, current_status)
            if "main_type" in self.fields:
                self.fields["main_type"].choices = _choices_with_current(
                    BD_MAIN_TYPE_CHOICES,
                    current_main_type,
                    legacy_main_type,
                )

        if self.instance and self.instance.pk:
            if "status" in self.fields:
                self.fields["status"].initial = current_status
            if "main_type" in self.fields:
                self.fields["main_type"].initial = current_main_type

        if lock_side and "side" in self.fields:
            self.fields["side"].initial = lock_side
            self.fields["side"].disabled = True

        if lock_direction and "direction" in self.fields:
            self.fields["direction"].initial = lock_direction
            self.fields["direction"].disabled = True

        if lock_currency and "currency" in self.fields:
            self.fields["currency"].initial = lock_currency
            self.fields["currency"].disabled = True

        for name in ("side", "direction", "currency"):
            if name in self.fields and getattr(self.fields[name], "disabled", False):
                css = self.fields[name].widget.attrs.get("class", "")
                self.fields[name].widget.attrs["class"] = (css + " opacity-75").strip()

    def clean(self):
        cleaned = super().clean()

        if "side" in self.fields and self.fields["side"].disabled:
            cleaned["side"] = self.fields["side"].initial

        if "direction" in self.fields and self.fields["direction"].disabled:
            cleaned["direction"] = self.fields["direction"].initial

        if "currency" in self.fields and self.fields["currency"].disabled:
            cleaned["currency"] = self.fields["currency"].initial

        currency = (cleaned.get("currency") or "").upper().strip()
        rate_to_cad = cleaned.get("rate_to_cad")
        rate_to_bdt = cleaned.get("rate_to_bdt")

        if currency == "CAD":
            cleaned["rate_to_cad"] = Decimal("1")
            if not rate_to_bdt or rate_to_bdt <= 0:
                cad_to_bdt = _latest_rate_bdt_per_cad()
                if cad_to_bdt and cad_to_bdt > 0:
                    cleaned["rate_to_bdt"] = cad_to_bdt
        elif currency == "BDT":
            cleaned["rate_to_bdt"] = Decimal("1")
            if not rate_to_cad or rate_to_cad <= 0:
                cad_to_bdt = _latest_rate_bdt_per_cad()
                if cad_to_bdt and cad_to_bdt > 0:
                    cleaned["rate_to_cad"] = cad_to_bdt

        return cleaned

    def clean_attachments(self):
        files = self.files.getlist("attachments")
        if len(files) > 10:
            raise forms.ValidationError("Maximum 10 files allowed per entry.")
        return files


# --------------------------------------------------
# Accounting document forms
# --------------------------------------------------
class AccountingDocumentForm(forms.ModelForm):
    class Meta:
        model = AccountingDocument
        fields = [
            "side",
            "doc_type",
            "title",
            "vendor",
            "amount",
            "doc_date",
            "file",
            "note",
            "linked_entry",
        ]
        widgets = {
            "doc_date": forms.DateInput(attrs={"type": "date", "class": "form-control"}),
            "note": forms.Textarea(attrs={"rows": 3, "class": "form-control"}),
        }

    def __init__(self, *args, lock_side=None, **kwargs):
        super().__init__(*args, **kwargs)
        if lock_side and "side" in self.fields:
            self.fields["side"].initial = lock_side
            self.fields["side"].disabled = True

    def clean(self):
        cleaned = super().clean()
        if "side" in self.fields and self.fields["side"].disabled:
            cleaned["side"] = self.fields["side"].initial
        return cleaned


class AccountingDocsUploadForm(forms.Form):
    files = forms.FileField(
        required=True,
        widget=MultiFileInput(attrs={"multiple": True, "class": "form-control"}),
        help_text="Upload one or more files",
    )

    direction = forms.ChoiceField(
        required=True,
        choices=[("IN", "IN"), ("OUT", "OUT")],
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    main_type = forms.ChoiceField(
        required=True,
        choices=[
            ("INCOME", "INCOME"),
            ("COGS", "COGS"),
            ("EXPENSE", "EXPENSE"),
            ("TRANSFER", "TRANSFER"),
            ("TAX", "TAX"),
            ("OTHER", "OTHER"),
        ],
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    sub_type = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "Utilities, Rent, etc"}),
    )

    amount = forms.DecimalField(
        required=False,
        min_value=0,
        decimal_places=2,
        max_digits=14,
        widget=forms.NumberInput(attrs={"class": "form-control", "placeholder": "0.00"}),
    )

    invoice_number = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "Invoice number"}),
    )

    note = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 3, "placeholder": "What is this for"}),
    )

    def clean_files(self):
        files = self.files.getlist("files")
        if not files:
            raise forms.ValidationError("Please upload at least one file.")
        if len(files) > 20:
            raise forms.ValidationError("Maximum 20 files allowed.")
        return files


class AccountingEntryAttachForm(forms.Form):
    files = forms.FileField(
        required=True,
        widget=MultiFileInput(attrs={"multiple": True, "class": "form-control"}),
        help_text="You can select more than one file.",
    )

    note = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 2}),
    )

    def clean_files(self):
        files = self.files.getlist("files")
        if not files:
            raise forms.ValidationError("Please upload at least one file.")
        if len(files) > 10:
            raise forms.ValidationError("Maximum 10 files allowed.")
        return files


# --------------------------------------------------
# Shipment form helpers and form
# --------------------------------------------------
def _shipment_order_field_name():
    names = {f.name for f in Shipment._meta.fields}
    if "production_order" in names:
        return "production_order"
    if "order" in names:
        return "order"
    return None


def _model_field_names(model):
    return {f.name for f in model._meta.fields}


def _latest_rate_bdt_per_cad():
    try:
        from .models import ExchangeRate
        row = ExchangeRate.objects.order_by("-updated_at").first()
        if row and row.cad_to_bdt:
            return Decimal(str(row.cad_to_bdt))
    except Exception:
        return None
    return None


ORDER_FIELD = _shipment_order_field_name()
SHIPMENT_FIELDS = _model_field_names(Shipment)


class ShipmentForm(forms.ModelForm):
    rate_bdt_per_cad = forms.DecimalField(required=False, max_digits=14, decimal_places=4)

    class Meta:
        model = Shipment
        fields = [
            "opportunity",
            "customer",
            "carrier",
            "tracking_number",
            "ship_date",
            "estimated_delivery_date",
            "shipment_type",
            "status",
            "box_count",
            "total_weight_kg",
            "cost_bdt",
            "cost_cad",
            "notes",
        ]
        widgets = {
            "estimated_delivery_date": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, **kwargs):
        can_edit_internal_costing = kwargs.pop("can_edit_internal_costing", False)
        can_edit_estimated_delivery_date = kwargs.pop("can_edit_estimated_delivery_date", True)
        super().__init__(*args, **kwargs)

        if not can_edit_internal_costing:
            for field_name in ("cost_bdt", "cost_cad", "rate_bdt_per_cad"):
                self.fields.pop(field_name, None)

        if ORDER_FIELD and ORDER_FIELD in SHIPMENT_FIELDS and ORDER_FIELD not in self.fields:
            fk_model = Shipment._meta.get_field(ORDER_FIELD).remote_field.model
            self.fields[ORDER_FIELD] = forms.ModelChoiceField(
                queryset=fk_model.objects.all(),
                required=False,
            )
            ordered = [ORDER_FIELD] + [k for k in self.fields.keys() if k != ORDER_FIELD]
            self.order_fields(ordered)

        for field_name, placeholder in {
            "opportunity": "Search opportunity ID or brand",
            "customer": "Search customer or contact",
            ORDER_FIELD: "Search production order or style",
        }.items():
            if field_name and field_name in self.fields:
                css = self.fields[field_name].widget.attrs.get("class", "form-select")
                self.fields[field_name].widget.attrs["class"] = f"{css} crm-searchable-select".strip()
                self.fields[field_name].widget.attrs["data-search-placeholder"] = placeholder

        for f in ["box_count", "total_weight_kg", "cost_bdt", "cost_cad"]:
            if f in self.fields:
                self.fields[f].required = False

        if "estimated_delivery_date" in self.fields:
            self.fields["estimated_delivery_date"].required = False
            self.fields["estimated_delivery_date"].label = "Estimated delivery date"
            if not can_edit_estimated_delivery_date:
                self.fields["estimated_delivery_date"].disabled = True

        if not self.initial.get("rate_bdt_per_cad"):
            r = _latest_rate_bdt_per_cad()
            if r is not None:
                self.initial["rate_bdt_per_cad"] = r

    def clean(self):
        cleaned = super().clean()

        rate = cleaned.get("rate_bdt_per_cad")
        cost_bdt = cleaned.get("cost_bdt")
        cost_cad = cleaned.get("cost_cad")
        try:
            if rate is not None and Decimal(str(rate)) <= 0:
                cleaned["rate_bdt_per_cad"] = None
        except Exception:
            cleaned["rate_bdt_per_cad"] = None

        if (rate in [None, ""]) and cost_bdt and cost_cad and Decimal(str(cost_cad)) != 0:
            try:
                cleaned["rate_bdt_per_cad"] = (Decimal(str(cost_bdt)) / Decimal(str(cost_cad))).quantize(
                    Decimal("0.0001")
                )
            except Exception:
                pass

        if cleaned.get("rate_bdt_per_cad") in [None, ""]:
            r = _latest_rate_bdt_per_cad()
            if r is not None:
                cleaned["rate_bdt_per_cad"] = r

        return cleaned


# --------------------------------------------------
# Inventory form
# --------------------------------------------------
class InventoryItemForm(forms.ModelForm):
    INTERNAL_FIELDS = {
        "unit_cost",
        "supplier_name",
        "incoming_quantity",
        "reserved_quantity",
        "damaged_quantity",
        "waste_quantity",
    }

    class Meta:
        model = InventoryItem
        fields = "__all__"
        widgets = {
            "notes": forms.Textarea(attrs={"rows": 3, "class": "form-control"}),
        }

    def __init__(self, *args, can_edit_internal_costing=True, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name, field in self.fields.items():
            if isinstance(field.widget, forms.Select):
                field.widget.attrs.setdefault("class", "form-control")
            elif isinstance(field.widget, forms.CheckboxInput):
                field.widget.attrs.setdefault("class", "form-check-input")
            else:
                field.widget.attrs.setdefault("class", "form-control")
        if not can_edit_internal_costing:
            for field_name in self.INTERNAL_FIELDS:
                self.fields.pop(field_name, None)


# --------------------------------------------------
# Event form
# --------------------------------------------------
class EventForm(forms.ModelForm):
    reminder_minutes_before = forms.TypedChoiceField(
        required=False,
        coerce=int,
        empty_value=None,
        choices=[
            ("", "No CRM reminder"),
            (15, "15 minutes before"),
            (60, "1 hour before"),
            (1440, "1 day before"),
        ],
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    class Meta:
        model = Event
        fields = [
            "title",
            "start_datetime",
            "end_datetime",
            "event_type",
            "priority",
            "status",
            "location",
            "meeting_link",
            "lead",
            "opportunity",
            "customer",
            "production",
            "production_stage",
            "assigned_to_name",
            "assigned_to_email",
            "attendees",
            "external_attendees",
            "reminder_minutes_before",
            "note",
        ]
        widgets = {
            "title": forms.TextInput(attrs={"class": "form-control"}),
            "start_datetime": forms.DateTimeInput(attrs={"type": "datetime-local", "class": "form-control"}),
            "end_datetime": forms.DateTimeInput(attrs={"type": "datetime-local", "class": "form-control"}),
            "event_type": forms.Select(attrs={"class": "form-select"}),
            "priority": forms.Select(attrs={"class": "form-select"}),
            "status": forms.Select(attrs={"class": "form-select"}),
            "location": forms.TextInput(attrs={"class": "form-control", "placeholder": "Office, showroom, Zoom, Google Meet"}),
            "meeting_link": forms.URLInput(attrs={"class": "form-control", "placeholder": "https://..."}),
            "lead": forms.Select(attrs={"class": "form-select crm-searchable-select", "data-search-placeholder": "Search lead ID, brand, or contact"}),
            "opportunity": forms.Select(attrs={"class": "form-select crm-searchable-select", "data-search-placeholder": "Search opportunity ID or brand"}),
            "customer": forms.Select(attrs={"class": "form-select crm-searchable-select", "data-search-placeholder": "Search customer or contact"}),
            "production": forms.Select(attrs={"class": "form-select crm-searchable-select", "data-search-placeholder": "Search production order or style"}),
            "production_stage": forms.Select(attrs={"class": "form-select"}),
            "assigned_to_name": forms.TextInput(attrs={"class": "form-control"}),
            "assigned_to_email": forms.EmailInput(attrs={"class": "form-control"}),
            "attendees": forms.SelectMultiple(attrs={"class": "form-select", "size": 6}),
            "external_attendees": forms.Textarea(attrs={"class": "form-control", "rows": 3, "placeholder": "client@example.com, buyer@example.com"}),
            "note": forms.Textarea(attrs={"class": "form-control", "rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        optional_fields = [
            "end_datetime",
            "note",
            "lead",
            "opportunity",
            "customer",
            "production",
            "production_stage",
            "assigned_to_name",
            "assigned_to_email",
            "attendees",
            "external_attendees",
            "reminder_minutes_before",
            "location",
            "meeting_link",
        ]
        for k in optional_fields:
            if k in self.fields:
                self.fields[k].required = False

        if "lead" in self.fields:
            self.fields["lead"].queryset = Lead.objects.order_by("-id")
        if "opportunity" in self.fields:
            self.fields["opportunity"].queryset = Opportunity.objects.order_by("-id")
        if "customer" in self.fields:
            self.fields["customer"].queryset = Customer.objects.order_by("id")
        if "production" in self.fields:
            self.fields["production"].queryset = ProductionOrder.objects.select_related("customer", "opportunity").order_by("-created_at", "-id")
            self.fields["production"].label = "Production order"
        if "attendees" in self.fields:
            self.fields["attendees"].queryset = get_user_model().objects.filter(is_active=True).order_by("first_name", "last_name", "username")
            self.fields["attendees"].label = "Internal attendees"
            self.fields["attendees"].help_text = "CRM users who should see this meeting on their calendar."
        if "external_attendees" in self.fields:
            self.fields["external_attendees"].label = "External attendee emails"
        if "reminder_minutes_before" in self.fields:
            current_minutes = getattr(self.instance, "reminder_minutes_before", None)
            preset_values = {"", 15, 60, 1440}
            if current_minutes not in preset_values and current_minutes is not None:
                self.fields["reminder_minutes_before"].choices = [
                    *self.fields["reminder_minutes_before"].choices,
                    (current_minutes, f"{current_minutes} minutes before"),
                ]


# --------------------------------------------------
# BD staff forms
# --------------------------------------------------
class BDStaffForm(forms.ModelForm):
    class Meta:
        model = BDStaff
        fields = ["name", "role", "base_salary_bdt", "is_active"]
        widgets = {
            "name": forms.TextInput(attrs={"class": "form-control", "placeholder": "Staff name"}),
            "role": forms.TextInput(attrs={"class": "form-control", "placeholder": "Role"}),
            "base_salary_bdt": forms.NumberInput(attrs={"class": "form-control", "step": "0.01"}),
            "is_active": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }


class BDStaffMonthForm(forms.ModelForm):
    class Meta:
        model = BDStaffMonth
        fields = [
            "base_salary_bdt",
            "overtime_hours",
            "overtime_rate_bdt",
            "bonus_bdt",
            "deduction_bdt",
            "is_paid",
            "paid_date",
            "note",
        ]
        widgets = {
            "base_salary_bdt": forms.NumberInput(attrs={"class": "form-control", "step": "0.01"}),
            "overtime_hours": forms.NumberInput(attrs={"class": "form-control", "step": "0.01"}),
            "overtime_rate_bdt": forms.NumberInput(attrs={"class": "form-control", "step": "0.01"}),
            "bonus_bdt": forms.NumberInput(attrs={"class": "form-control", "step": "0.01"}),
            "deduction_bdt": forms.NumberInput(attrs={"class": "form-control", "step": "0.01"}),
            "is_paid": forms.CheckboxInput(attrs={"class": "form-check-input"}),
            "paid_date": forms.DateInput(attrs={"type": "date", "class": "form-control"}),
            "note": forms.Textarea(attrs={"rows": 3, "class": "form-control"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "paid_date" in self.fields:
            self.fields["paid_date"].required = False

    def clean(self):
        cleaned = super().clean()

        is_paid = cleaned.get("is_paid")
        paid_date = cleaned.get("paid_date")

        if is_paid and not paid_date:
            cleaned["paid_date"] = timezone.localdate()

        if not is_paid:
            cleaned["paid_date"] = None

        return cleaned


# --------------------------------------------------
# Invoice form
# --------------------------------------------------
class InvoiceForm(forms.ModelForm):
    customer_po_number = forms.CharField(required=False, max_length=128, label="Customer PO Number",
        widget=forms.TextInput(attrs={"class": "form-control"}))
    invoice_adjustment_reason = forms.CharField(required=False, max_length=2000, label="Adjustment reason",
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 2}))
    invoice_adjustment_approved = forms.BooleanField(required=False,
        label="I approve this invoice price adjustment", widget=forms.CheckboxInput(attrs={"class": "form-check-input"}))
    historical_entry_mode = forms.BooleanField(
        required=False,
        label="Historical Entry",
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )

    class Meta:
        model = Invoice
        fields = [
            "order",
            "customer",
            "invoice_number",
            "issue_date",
            "invoice_date",
            "due_date",
            "currency",
            "invoice_market",
            "invoice_type",
            "deposit_percentage",
            "subtotal",
            "shipping_amount",
            "discount_amount",
            "tax_amount",
            "total_amount",
            "paid_amount",
            "status",
            "notes",
            "sewing_charge",
            "other_internal_cost",
            "internal_cost_note",
            "style_count", "production_quantity", "internal_sewing_cost_per_piece",
            "shipment_weight_kg", "chargeable_weight_kg", "fedex_rate_per_kg",
            "additional_shipping_charges", "shipping_treatment",
        ]
        widgets = {
            "invoice_number": forms.TextInput(attrs={"class": "form-control", "placeholder": "Auto if blank"}),
            "issue_date": forms.DateInput(attrs={"type": "date", "class": "form-control"}),
            "invoice_date": forms.DateInput(attrs={"type": "date", "class": "form-control"}),
            "due_date": forms.DateInput(attrs={"type": "date", "class": "form-control"}),
            "invoice_market": forms.Select(attrs={"class": "form-select"}),
            "invoice_type": forms.Select(attrs={"class": "form-select"}),
            "deposit_percentage": forms.NumberInput(attrs={"class": "form-control", "step": "0.01", "min": "0", "max": "100"}),
            "subtotal": forms.NumberInput(attrs={"class": "form-control", "step": "0.01", "min": "0"}),
            "shipping_amount": forms.NumberInput(attrs={"class": "form-control", "step": "0.01", "min": "0"}),
            "discount_amount": forms.NumberInput(attrs={"class": "form-control", "step": "0.01", "min": "0"}),
            "tax_amount": forms.NumberInput(attrs={"class": "form-control", "step": "0.01", "min": "0"}),
            "total_amount": forms.NumberInput(attrs={"class": "form-control", "step": "0.01", "min": "0", "readonly": "readonly"}),
            "paid_amount": forms.NumberInput(attrs={"class": "form-control", "step": "0.01", "min": "0"}),
            "notes": forms.Textarea(attrs={"class": "form-control", "rows": 4}),
            "sewing_charge": forms.NumberInput(attrs={"class": "form-control", "step": "0.01", "min": "0"}),
            "other_internal_cost": forms.NumberInput(attrs={"class": "form-control", "step": "0.01", "min": "0"}),
            "internal_cost_note": forms.Textarea(attrs={"class": "form-control", "rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        from crm.services.invoice_state import INVOICE_COST_INPUTS, can_manage_invoices, invoice_price_snapshot
        self.actor = kwargs.pop("actor", None)
        self.approved_price = kwargs.pop("approved_price", None)
        can_edit_internal_costs = kwargs.pop("can_edit_internal_costs", False)
        can_edit_historical_dates = kwargs.pop("can_edit_historical_dates", False)
        super().__init__(*args, **kwargs)
        self.can_approve_invoice_adjustment = can_manage_invoices(self.actor)
        if self.instance.pk and self.instance.invoice_region == "CA":
            self.approved_price = invoice_price_snapshot(self.instance)
        self.approved_source_total = (self.approved_price or {}).get("total_amount")
        self.initial.setdefault("customer_po_number", self.instance.customer_po_number)
        country_market = self.initial.get("invoice_market") or self.data.get("invoice_market") or self.instance.invoice_market
        currency = self.initial.get("currency") or self.data.get("currency") or self.instance.currency
        self.can_use_cost_inputs = country_market == "north_america" and currency == "CAD"
        for name in INVOICE_COST_INPUTS:
            if not self.can_use_cost_inputs:
                self.fields.pop(name, None)
                continue
            field = self.fields[name]
            if name == "shipping_treatment":
                field.widget.attrs["class"] = "form-select"
            else:
                field.widget = forms.NumberInput(attrs={"class": "form-control", "min": "0", "step": "1" if name in {"style_count", "production_quantity"} else "0.01"})
        if not self.approved_price:
            self.fields.pop("invoice_adjustment_reason", None)
            self.fields.pop("invoice_adjustment_approved", None)
        elif not self.can_approve_invoice_adjustment:
            self.fields.pop("invoice_adjustment_approved", None)

        if "invoice_number" in self.fields:
            self.fields["invoice_number"].required = False

        if "total_amount" in self.fields:
            self.fields["total_amount"].required = False
            self.fields["total_amount"].disabled = True

        if "status" in self.fields:
            self.fields["status"].required = False
            self.fields["status"].disabled = True

        if "paid_amount" in self.fields:
            self.fields["paid_amount"].required = False
            self.fields["paid_amount"].disabled = True

        if can_edit_historical_dates:
            if "historical_entry_mode" in self.fields:
                self.fields["historical_entry_mode"].required = False
                self.fields["historical_entry_mode"].initial = bool(getattr(self.instance, "invoice_date", None))
            if "invoice_date" in self.fields:
                self.fields["invoice_date"].required = False
        else:
            self.fields.pop("historical_entry_mode", None)
            self.fields.pop("invoice_date", None)

        for field_name in ("invoice_market", "invoice_type"):
            if field_name in self.fields:
                self.fields[field_name].required = False

        if "deposit_percentage" in self.fields:
            self.fields["deposit_percentage"].required = False

        if "invoice_type" in self.fields and not can_edit_internal_costs:
            choices = [choice for choice in self.fields["invoice_type"].choices if choice[0] != "sewing_charge"]
            if getattr(self.instance, "invoice_type", "") == "sewing_charge":
                choices.append(("sewing_charge", "Client charge invoice"))
            self.fields["invoice_type"].choices = choices

        if can_edit_internal_costs:
            for field_name in ("sewing_charge", "other_internal_cost", "internal_cost_note"):
                if field_name in self.fields:
                    self.fields[field_name].required = False
        else:
            for field_name in ("sewing_charge", "other_internal_cost", "internal_cost_note",
                               "internal_sewing_cost_per_piece", "fedex_rate_per_kg", "additional_shipping_charges"):
                self.fields.pop(field_name, None)

    def _clean_money(self, field_name):
        v = self.cleaned_data.get(field_name)
        if v in ("", None):
            return Decimal("0")
        try:
            return Decimal(str(v))
        except Exception:
            return Decimal("0")

    def clean_subtotal(self):
        return self._clean_money("subtotal")

    def clean_shipping_amount(self):
        return self._clean_money("shipping_amount")

    def clean_discount_amount(self):
        return self._clean_money("discount_amount")

    def clean_tax_amount(self):
        return self._clean_money("tax_amount")

    def clean_invoice_market(self):
        return self.cleaned_data.get("invoice_market") or "north_america"

    def clean_invoice_type(self):
        return self.cleaned_data.get("invoice_type") or "bulk"

    def clean_deposit_percentage(self):
        value = self.cleaned_data.get("deposit_percentage")
        if value in ("", None):
            invoice_type = (self.cleaned_data.get("invoice_type") or "").strip()
            invoice_market = (self.cleaned_data.get("invoice_market") or "").strip()
            settings_obj = InvoiceSettings.active()
            if invoice_type == "sample":
                return getattr(settings_obj, "default_sample_deposit_percentage", None) or Decimal("100")
            if invoice_market == "bangladesh" and invoice_type == "sewing_charge":
                return getattr(settings_obj, "default_bd_sewing_deposit_percentage", None) or Decimal("30")
            return getattr(settings_obj, "default_bulk_deposit_percentage", None) or Decimal("30")
        try:
            value = Decimal(str(value))
        except Exception:
            return Decimal("50")
        if value < 0:
            return Decimal("0")
        if value > 100:
            return Decimal("100")
        return value

    def clean(self):
        cleaned = super().clean()
        from crm.services.invoice_state import INVOICE_COST_INPUTS, InvoiceStateError, validate_invoice_price_adjustment
        from decimal import ROUND_HALF_UP
        if "historical_entry_mode" in self.fields:
            historical_mode = cleaned.get("historical_entry_mode")
            invoice_date = cleaned.get("invoice_date")
            if historical_mode and not invoice_date:
                self.add_error("invoice_date", "Invoice Date is required when Historical Entry mode is enabled.")
            if not historical_mode:
                cleaned["invoice_date"] = None
        if self.can_use_cost_inputs:
            # Older callers may omit new optional controls; preserve known source values.
            for name in INVOICE_COST_INPUTS:
                if name in self.fields and name not in self.data and name not in self.errors:
                    cleaned[name] = self.initial.get(name)
            quantity = cleaned.get("production_quantity")
            rate = cleaned.get("internal_sewing_cost_per_piece")
            if rate is not None:
                if not quantity:
                    self.add_error("production_quantity", "Quantity is required to calculate sewing cost.")
                else:
                    cleaned["sewing_charge"] = (quantity * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if quantity and cleaned.get("style_count") and cleaned["style_count"] > quantity:
                self.add_error("style_count", "Style count cannot exceed production quantity.")
            weight, freight_rate = cleaned.get("chargeable_weight_kg"), cleaned.get("fedex_rate_per_kg")
            treatment = cleaned.get("shipping_treatment")
            extras = cleaned.get("additional_shipping_charges") or Decimal("0")
            if (weight is not None or freight_rate is not None or extras or treatment == "separate") and "fedex_rate_per_kg" in self.fields:
                if weight is None:
                    self.add_error("chargeable_weight_kg", "Enter the carrier's chargeable weight.")
                if freight_rate is None:
                    self.add_error("fedex_rate_per_kg", "Enter a confirmed FedEx rate; no rate is assumed.")
                if not treatment:
                    self.add_error("shipping_treatment", "Choose how shipping is treated.")
            actual_weight = cleaned.get("shipment_weight_kg")
            if actual_weight is not None and weight is not None and weight < actual_weight:
                self.add_error("chargeable_weight_kg", "Chargeable weight cannot be less than actual weight.")
            if treatment == "separate":
                if not self.can_approve_invoice_adjustment:
                    self.add_error("shipping_treatment", "An authorized invoice approver must approve separate shipping.")
                elif weight is not None and freight_rate is not None:
                    cleaned["shipping_amount"] = (weight * freight_rate + extras).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            elif treatment in {"included", "internal"}:
                cleaned["shipping_amount"] = Decimal("0.00")
        total = max(Decimal("0"), (cleaned.get("subtotal") or Decimal("0")) +
                    (cleaned.get("shipping_amount") or Decimal("0")) +
                    (cleaned.get("tax_amount") or Decimal("0")) -
                    (cleaned.get("discount_amount") or Decimal("0")))
        cleaned["total_amount"] = total
        if self.approved_price and not self.errors:
            values = {**cleaned, "total_amount": total}
            try:
                changed = validate_invoice_price_adjustment(values, self.approved_price, actor=self.actor,
                    reason=cleaned.get("invoice_adjustment_reason"), approved=cleaned.get("invoice_adjustment_approved"))
                if changed and self.instance.pk and (self.instance.status != "draft" or self.instance.invoice_status != "DRAFT" or self.instance.paid_amount):
                    raise InvoiceStateError("Issued or paid invoice prices cannot be changed in this form.")
            except InvoiceStateError as exc:
                self.add_error(None, str(exc))
        return cleaned

    def clean_customer_po_number(self):
        value = self.cleaned_data.get("customer_po_number", "").strip()
        if "\n" in value or "\r" in value:
            raise forms.ValidationError("Enter a single customer PO reference.")
        return value

    def save(self, commit=True):
        invoice = super().save(commit=False)
        if "customer_po_number" in self.data or (not self.is_bound):
            invoice.customer_po_number = self.cleaned_data.get("customer_po_number", "")
        if commit:
            invoice.save()
            self.save_m2m()
        return invoice

    def clean_paid_amount(self):
        return self._clean_money("paid_amount")

    def clean_sewing_charge(self):
        return self._clean_money("sewing_charge")

    def clean_other_internal_cost(self):
        return self._clean_money("other_internal_cost")


class InvoiceSettingsForm(forms.ModelForm):
    class Meta:
        model = InvoiceSettings
        fields = [
            "company_name",
            "company_email",
            "company_phone",
            "website",
            "slogan",
            "invoice_footer_note",
            "authorized_by_name",
            "authorized_by_title",
            "paypal_email_or_id",
            "paypal_qr_image",
            "etransfer_email",
            "canada_bank_name",
            "canada_account_name",
            "canada_account_number",
            "canada_transit_number",
            "canada_institution_number",
            "canada_wire_note",
            "canada_payment_terms",
            "bd_bank_name",
            "bd_account_name",
            "bd_account_number",
            "bd_branch",
            "bd_routing_number",
            "bd_swift",
            "bkash_number",
            "bkash_qr_image",
            "nagad_number",
            "nagad_qr_image",
            "rocket_number",
            "rocket_qr_image",
            "bd_payment_terms",
            "default_sample_deposit_percentage",
            "default_bulk_deposit_percentage",
            "default_bd_sewing_deposit_percentage",
            "default_currency_na",
            "default_currency_bd",
            "default_tax_note",
            "terms_and_conditions_na",
            "terms_and_conditions_bd",
            "is_active",
        ]
        widgets = {
            "company_name": forms.TextInput(attrs={"class": "form-control"}),
            "company_email": forms.EmailInput(attrs={"class": "form-control"}),
            "company_phone": forms.TextInput(attrs={"class": "form-control"}),
            "website": forms.TextInput(attrs={"class": "form-control"}),
            "slogan": forms.TextInput(attrs={"class": "form-control"}),
            "invoice_footer_note": forms.TextInput(attrs={"class": "form-control"}),
            "authorized_by_name": forms.TextInput(attrs={"class": "form-control"}),
            "authorized_by_title": forms.TextInput(attrs={"class": "form-control"}),
            "paypal_email_or_id": forms.TextInput(attrs={"class": "form-control"}),
            "paypal_qr_image": forms.ClearableFileInput(attrs={"class": "form-control", "accept": "image/*"}),
            "etransfer_email": forms.EmailInput(attrs={"class": "form-control"}),
            "canada_bank_name": forms.TextInput(attrs={"class": "form-control"}),
            "canada_account_name": forms.TextInput(attrs={"class": "form-control"}),
            "canada_account_number": forms.TextInput(attrs={"class": "form-control"}),
            "canada_transit_number": forms.TextInput(attrs={"class": "form-control"}),
            "canada_institution_number": forms.TextInput(attrs={"class": "form-control"}),
            "canada_wire_note": forms.Textarea(attrs={"class": "form-control", "rows": 3}),
            "canada_payment_terms": forms.Textarea(attrs={"class": "form-control", "rows": 4}),
            "bd_bank_name": forms.TextInput(attrs={"class": "form-control"}),
            "bd_account_name": forms.TextInput(attrs={"class": "form-control"}),
            "bd_account_number": forms.TextInput(attrs={"class": "form-control"}),
            "bd_branch": forms.TextInput(attrs={"class": "form-control"}),
            "bd_routing_number": forms.TextInput(attrs={"class": "form-control"}),
            "bd_swift": forms.TextInput(attrs={"class": "form-control"}),
            "bkash_number": forms.TextInput(attrs={"class": "form-control"}),
            "bkash_qr_image": forms.ClearableFileInput(attrs={"class": "form-control", "accept": "image/*"}),
            "nagad_number": forms.TextInput(attrs={"class": "form-control"}),
            "nagad_qr_image": forms.ClearableFileInput(attrs={"class": "form-control", "accept": "image/*"}),
            "rocket_number": forms.TextInput(attrs={"class": "form-control"}),
            "rocket_qr_image": forms.ClearableFileInput(attrs={"class": "form-control", "accept": "image/*"}),
            "bd_payment_terms": forms.Textarea(attrs={"class": "form-control", "rows": 4}),
            "default_sample_deposit_percentage": forms.NumberInput(attrs={"class": "form-control", "step": "0.01", "min": "0", "max": "100"}),
            "default_bulk_deposit_percentage": forms.NumberInput(attrs={"class": "form-control", "step": "0.01", "min": "0", "max": "100"}),
            "default_bd_sewing_deposit_percentage": forms.NumberInput(attrs={"class": "form-control", "step": "0.01", "min": "0", "max": "100"}),
            "default_currency_na": forms.TextInput(attrs={"class": "form-control"}),
            "default_currency_bd": forms.TextInput(attrs={"class": "form-control"}),
            "default_tax_note": forms.TextInput(attrs={"class": "form-control"}),
            "terms_and_conditions_na": forms.Textarea(attrs={"class": "form-control", "rows": 8}),
            "terms_and_conditions_bd": forms.Textarea(attrs={"class": "form-control", "rows": 8}),
            "is_active": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }

    def clean_default_currency_na(self):
        return (self.cleaned_data.get("default_currency_na") or "CAD").upper().strip()

    def clean_default_currency_bd(self):
        return (self.cleaned_data.get("default_currency_bd") or "BDT").upper().strip()

    def _clean_percentage(self, field_name, fallback):
        value = self.cleaned_data.get(field_name)
        if value in ("", None):
            return Decimal(fallback)
        value = Decimal(str(value))
        if value < 0:
            return Decimal("0")
        if value > 100:
            return Decimal("100")
        return value

    def clean_default_sample_deposit_percentage(self):
        return self._clean_percentage("default_sample_deposit_percentage", "100.00")

    def clean_default_bulk_deposit_percentage(self):
        return self._clean_percentage("default_bulk_deposit_percentage", "30.00")

    def clean_default_bd_sewing_deposit_percentage(self):
        return self._clean_percentage("default_bd_sewing_deposit_percentage", "30.00")


class InvoicePaymentForm(forms.ModelForm):
    payment_method = forms.ChoiceField(
        choices=CUSTOMER_PAYMENT_METHOD_CHOICES,
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    payment_account = forms.ModelChoiceField(
        queryset=CashBankAccount.objects.none(),
        required=False,
        label="Receiving account",
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    reference = forms.CharField(
        max_length=120,
        required=False,
        label="Reference",
        help_text="Optional. Enter the bank, PayPal, transfer, or cash receipt reference when available.",
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )
    submission_token = forms.CharField(required=False, widget=forms.HiddenInput())
    receipt = forms.FileField(
        required=False,
        label="Receipt",
        help_text="Optional.",
        widget=forms.ClearableFileInput(
            attrs={"class": "form-control", "accept": ".pdf,.jpg,.jpeg,.png,.webp"}
        ),
    )

    class Meta:
        model = InvoicePayment
        fields = [
            "payment_date",
            "amount",
            "currency",
            "side",
            "payment_method",
            "payment_account",
            "reference",
            "submission_token",
            "rate_to_cad",
            "rate_to_bdt",
            "production_order",
            "notes",
            "receipt",
        ]
        widgets = {
            "payment_date": forms.DateInput(attrs={"type": "date", "class": "form-control"}),
            "amount": forms.NumberInput(attrs={"class": "form-control", "step": "0.01", "min": "0.01"}),
            "currency": forms.Select(attrs={"class": "form-select"}),
            "side": forms.Select(attrs={"class": "form-select"}),
            "payment_method": forms.Select(attrs={"class": "form-select"}),
            "rate_to_cad": forms.NumberInput(attrs={"class": "form-control", "step": "0.000001", "min": "0"}),
            "rate_to_bdt": forms.NumberInput(attrs={"class": "form-control", "step": "0.000001", "min": "0"}),
            "production_order": forms.Select(attrs={"class": "form-select"}),
            "notes": forms.Textarea(attrs={"class": "form-control", "rows": 3}),
        }

    def __init__(self, *args, invoice=None, user=None, operation=None, **kwargs):
        self.operation = operation
        self.invoice = invoice
        self.user = user
        super().__init__(*args, **kwargs)
        self.configuration_warnings = []
        self.fields["submission_token"].required = True
        self.fields["payment_account"].required = True
        self.fields["rate_to_cad"].required = False
        self.fields["rate_to_bdt"].required = False
        if not self.is_bound:
            self.initial.setdefault("submission_token", uuid4().hex)
        core_writes_enabled = getattr(settings, "FINANCIAL_CORE_WRITES_ENABLED", False)
        if core_writes_enabled:
            self.fields["payment_method"].initial = "e_transfer"
        else:
            self.fields["payment_method"].choices = InvoicePayment.METHOD_CHOICES
            self.fields["reference"].required = False

        if invoice is not None:
            invoice_currency = (getattr(invoice, "currency", "") or "CAD").upper()
            invoice_side = invoice_payment_side(invoice)

            self.fields["currency"].initial = invoice_currency
            self.fields["side"].initial = invoice_side
            self.fields["currency"].disabled = True
            self.fields["side"].disabled = True

            allowed_sides = accessible_financial_sides(user) if user else {invoice_side}
            accounts = CashBankAccount.objects.none()
            if invoice_side in allowed_sides:
                accounts = CashBankAccount.objects.filter(
                    side=invoice_side,
                    currency=invoice_currency,
                    kind__in=(
                        CashBankAccount.KIND_BANK,
                        CashBankAccount.KIND_PAYPAL,
                        CashBankAccount.KIND_CASH,
                    ),
                    is_active=True,
                    gl_account__is_active=True,
                    gl_account__account_type="ASSET",
                    gl_account__system_key__isnull=False,
                ).exclude(gl_account__system_key="").select_related("gl_account").order_by("kind", "name")
                for funding_only_name in FACTORY_FUNDING_ONLY_ACCOUNT_NAMES:
                    accounts = accounts.exclude(name__iexact=funding_only_name)
            self.fields["payment_account"].queryset = accounts
            from crm.services.financial_permissions import bank_choices_for_date, prepare_bank_field
            raw_date = self.data.get("payment_date") if self.is_bound else self.initial.get("payment_date", timezone.localdate())
            try:
                bank_date = parse_date(raw_date) if isinstance(raw_date, str) else raw_date
            except (TypeError, ValueError):
                bank_date = None  # The DateField reports invalid input; no default bank is inferred.
            accounts = bank_choices_for_date(accounts, bank_date)
            self.fields["payment_account"].queryset = accounts
            eligible_accounts = list(accounts)
            from crm.services.financial_permissions import verified_payment_defaults
            self.payment_account_defaults = verified_payment_defaults(eligible_accounts, side=invoice_side, currency=invoice_currency)
            account_choices = [(account.pk, str(account)) for account in eligible_accounts]
            self.fields["payment_account"].choices = [("", "Select receiving account"), *account_choices]
            if not self.instance.pk:
                prepare_bank_field(self, "payment_account", transaction_date=bank_date,
                                   side=invoice_side, currency=invoice_currency, accounts=eligible_accounts)
            if core_writes_enabled and not self.instance.pk:
                account_kinds = {account.kind for account in eligible_accounts}
                available_methods = [
                    (method, label) for method, label in CUSTOMER_PAYMENT_METHOD_CHOICES
                    if account_kinds & PAYMENT_METHOD_ACCOUNT_KINDS.get(method, set())
                    and customer_payment_method_available(method, invoice_side, invoice_currency)
                ]
                self.fields["payment_method"].choices = available_methods
                self.fields["payment_method"].initial = available_methods[0][0] if available_methods else ""
                if not self.is_bound and "payment_account" not in self.initial:
                    default = self.payment_account_defaults.get(self.initial.get("payment_method", self.fields["payment_method"].initial))
                    if default:
                        self.initial["payment_account"] = default
                self.fields["payment_method"].error_messages["invalid_choice"] = (
                    "This payment method is unavailable: no eligible receiving account is configured for this invoice's country and currency. Ask Finance to confirm the account and asset mapping."
                )
                unavailable_labels = [label for method, label in CUSTOMER_PAYMENT_METHOD_CHOICES
                                      if (method, label) not in available_methods]
                if unavailable_labels and account_choices:
                    self.configuration_warnings.append(
                        f"{', '.join(unavailable_labels)} unavailable for {invoice_side}/{invoice_currency}: no eligible receiving account. Ask Finance to confirm an active account and its Financial Core asset mapping. Available payment methods can still be used."
                    )
            if not account_choices:
                self.configuration_warnings.append(
                    f"No eligible {invoice_side}/{invoice_currency} receiving account is available. Ask Finance to configure an active bank, PayPal or cash account mapped to an active Financial Core asset account. No account will be guessed."
                )
            try:
                selected_date = parse_date(str(self.data.get("payment_date", ""))) if self.is_bound else self.initial.get("payment_date", timezone.localdate())
            except ValueError:
                selected_date = None  # DateField will render the validation error.
            if selected_date:
                try:
                    if not self.is_bound and getattr(invoice, "_display_payment_date", None) == selected_date:
                        # Same-date GET hint only. Bound forms and posting always
                        # call the existing accounting validation afresh.
                        period = invoice._display_payment_period
                        if not period:
                            raise JournalError("No Financial Core period is configured for the journal date and side.")
                        if period.state != "OPEN":
                            raise JournalError(f"Financial period '{period.name}' is {period.state.lower()}.")
                    else:
                        resolve_open_financial_period(selected_date, invoice_side)
                except JournalError as exc:
                    self.configuration_warnings.append(f"{exc} Ask Finance to configure the correct period for {selected_date} / {invoice_side}. Closed periods will not be opened automatically.")
            # Entry users select money received, not accounting conversion rates.
            from crm.services.financial_currency import resolve_currency_snapshot, MissingExchangeRate
            rates = {"rate_to_cad": Decimal("0"), "rate_to_bdt": Decimal("0")}
            try:
                snapshot = resolve_currency_snapshot(
                    native_amount=Decimal("1"), currency=invoice_currency,
                    transaction_date=selected_date or timezone.localdate(), create_review=False,
                )
                rates = {
                    "rate_to_cad": (Decimal("1") / snapshot.rate_to_cad if invoice_currency == "BDT" else snapshot.rate_to_cad),
                    "rate_to_bdt": snapshot.rate_to_bdt,
                }
            except MissingExchangeRate:
                configured = invoice._display_fallback_rate if not self.is_bound and hasattr(invoice, "_display_fallback_rate") else _latest_rate_bdt_per_cad()
                if configured is not None and configured > 1 and invoice_currency in {"CAD", "BDT"}:
                    rates = {"rate_to_cad": Decimal("1") if invoice_currency == "CAD" else configured,
                             "rate_to_bdt": configured if invoice_currency == "CAD" else Decimal("1")}
                else:
                    self.configuration_warnings.append("An accounting exchange rate is missing. Ask Finance to configure an approved rate before recording payment.")
            for field, value in rates.items():
                self.initial[field] = value.quantize(Decimal("0.000001"))
                self.fields[field].disabled = True

            if getattr(invoice, "order_id", None):
                self.fields["production_order"].initial = invoice.order_id
            self.fields["production_order"].queryset = ProductionOrder.objects.filter(pk=invoice.order_id)
            self.fields["production_order"].disabled = True
            self.fields["production_order"].widget = forms.HiddenInput()

        self.fields["production_order"].required = False
        self.fields["notes"].required = False

    def clean_amount(self):
        amount = self.cleaned_data.get("amount") or Decimal("0")
        if amount <= 0:
            raise forms.ValidationError("Enter a payment amount greater than zero.")
        return amount

    def clean(self):
        cleaned = super().clean()
        currency = (cleaned.get("currency") or "").upper().strip()
        rate_to_cad = cleaned.get("rate_to_cad") or Decimal("0")
        rate_to_bdt = cleaned.get("rate_to_bdt") or Decimal("0")
        payment_account = cleaned.get("payment_account")
        payment_method = (cleaned.get("payment_method") or "").lower().strip()
        payment_date = cleaned.get("payment_date")
        reference = (cleaned.get("reference") or "").strip()

        if self.invoice is not None:
            invoice_currency = (self.invoice.currency or "").upper().strip()
            if currency and currency != invoice_currency:
                self.add_error("currency", "Payment currency must match the invoice currency.")
            if self.user and invoice_payment_side(self.invoice) not in accessible_financial_sides(self.user):
                raise forms.ValidationError("You do not have access to this invoice country.")
            if self.invoice.balance <= 0:
                self.add_error("amount", "This invoice has no outstanding balance.")
            elif cleaned.get("amount") and cleaned["amount"] > self.invoice.balance:
                self.add_error(
                    "amount",
                    "Payment exceeds the outstanding invoice balance. Use the approved customer credit workflow for any excess.",
                )
            if reference and customer_payment_reference_exists(self.invoice.customer, reference, exclude_operation=self.operation):
                self.add_error(
                    "reference",
                    "A customer payment with this reference already exists. Review the existing payment before recording another.",
                )

        if (
            getattr(settings, "FINANCIAL_CORE_WRITES_ENABLED", False)
            and payment_date
            and self.invoice is not None
        ):
            try:
                resolve_open_financial_period(payment_date, invoice_payment_side(self.invoice))
            except JournalError as exc:
                self.add_error("payment_date", str(exc))

        if payment_account is None and getattr(settings, "FINANCIAL_CORE_WRITES_ENABLED", False):
            self.add_error("payment_account", "Select the receiving bank, PayPal, or cash account.")
        elif payment_account is not None:
            allowed_kinds = PAYMENT_METHOD_ACCOUNT_KINDS.get(payment_method, set())
            if payment_account.kind not in allowed_kinds:
                method_label = dict(CUSTOMER_PAYMENT_METHOD_CHOICES).get(
                    payment_method, "selected payment method"
                )
                self.add_error(
                    "payment_account",
                    f"Select a valid receiving account for {method_label}.",
                )

        if currency == "CAD":
            cleaned["rate_to_cad"] = Decimal("1")
            if rate_to_bdt <= 0:
                cad_to_bdt = _latest_rate_bdt_per_cad() or Decimal("0")
                if cad_to_bdt > 0:
                    cleaned["rate_to_bdt"] = cad_to_bdt
                else:
                    self.add_error(None, "An accounting exchange rate is missing. Ask Finance to configure an approved rate before recording payment.")
        elif currency == "BDT":
            cleaned["rate_to_bdt"] = Decimal("1")
            if not rate_to_cad:
                rate_to_cad = _latest_rate_bdt_per_cad() or Decimal("0")
                cleaned["rate_to_cad"] = rate_to_cad
            if rate_to_cad <= 1:
                self.add_error(
                    "rate_to_cad",
                    "Enter the BDT-per-CAD rate, for example 85. BDT payments are divided by this rate.",
                )
        elif currency == "USD":
            if rate_to_cad <= 0:
                self.add_error("rate_to_cad", "Enter the positive CAD value of one USD.")
            if rate_to_bdt <= 0:
                self.add_error("rate_to_bdt", "Enter the positive BDT value of one USD.")
        else:
            self.add_error("currency", "Select CAD, USD, or BDT.")

        return cleaned
