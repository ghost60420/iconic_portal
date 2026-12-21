import io
import os

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db.models import Q
from PIL import Image, ImageOps

from crm.models import ProductReferenceImage


MAX_REFERENCE_IMAGES = 6
REFERENCE_IMAGE_SLOTS = tuple(range(1, MAX_REFERENCE_IMAGES + 1))
MAX_REFERENCE_IMAGE_UPLOAD_BYTES = 8 * 1024 * 1024
MAX_REFERENCE_IMAGE_DIMENSION = 1800
REFERENCE_IMAGE_ALLOWED_CONTENT_TYPES = {"image/jpeg", "image/png", "image/webp"}


def _request_user(user):
    if getattr(user, "is_authenticated", False):
        return user
    return None


def reference_image_payload_from_cleaned_data(cleaned_data):
    return [
        {
            "slot": slot,
            "image": cleaned_data.get(f"reference_image_{slot}"),
            "caption": cleaned_data.get(f"reference_caption_{slot}", ""),
            "remove": False,
        }
        for slot in REFERENCE_IMAGE_SLOTS
    ]


def reference_image_payload_from_request(request):
    return [
        {
            "slot": slot,
            "image": request.FILES.get(f"reference_image_{slot}"),
            "caption": request.POST.get(f"reference_caption_{slot}", ""),
            "remove": request.POST.get(f"reference_remove_{slot}") == "1",
        }
        for slot in REFERENCE_IMAGE_SLOTS
    ]


def _validate_slot(slot):
    if slot not in REFERENCE_IMAGE_SLOTS:
        raise ValidationError(f"Only {MAX_REFERENCE_IMAGES} product reference images are allowed.")


def _validate_reference_image_file(image, slot):
    if not image:
        return

    extension = os.path.splitext(image.name or "")[1].lower()
    if extension not in ProductReferenceImage.ALLOWED_EXTENSIONS:
        raise ValidationError(f"Image {slot}: upload a JPG, PNG, or WEBP image.")

    content_type = (getattr(image, "content_type", "") or "").lower()
    if content_type and content_type not in REFERENCE_IMAGE_ALLOWED_CONTENT_TYPES:
        raise ValidationError(f"Image {slot}: upload a JPG, PNG, or WEBP image.")

    size = getattr(image, "size", 0) or 0
    if size > MAX_REFERENCE_IMAGE_UPLOAD_BYTES:
        limit_mb = MAX_REFERENCE_IMAGE_UPLOAD_BYTES // (1024 * 1024)
        raise ValidationError(f"Image {slot}: file size must be {limit_mb}MB or smaller.")

    try:
        image.seek(0)
        with Image.open(image) as img:
            img.verify()
    except Exception as exc:
        raise ValidationError(f"Image {slot}: upload a valid image file.") from exc
    finally:
        try:
            image.seek(0)
        except Exception:
            pass


def validate_reference_image_payload(payload):
    for item in payload:
        slot = int(item.get("slot") or 0)
        _validate_slot(slot)
        _validate_reference_image_file(item.get("image"), slot)


def _prepared_reference_image(image, slot):
    _validate_reference_image_file(image, slot)

    extension = os.path.splitext(image.name or "")[1].lower()
    output_format = "JPEG"
    output_extension = ".jpg"
    if extension == ".png":
        output_format = "PNG"
        output_extension = ".png"
    elif extension == ".webp":
        output_format = "WEBP"
        output_extension = ".webp"

    image.seek(0)
    with Image.open(image) as img:
        img = ImageOps.exif_transpose(img)
        if max(img.size) > MAX_REFERENCE_IMAGE_DIMENSION:
            img.thumbnail(
                (MAX_REFERENCE_IMAGE_DIMENSION, MAX_REFERENCE_IMAGE_DIMENSION),
                Image.Resampling.LANCZOS,
            )

        if output_format in {"JPEG", "WEBP"} and img.mode not in {"RGB", "L"}:
            img = img.convert("RGB")

        buffer = io.BytesIO()
        save_kwargs = {"optimize": True}
        if output_format in {"JPEG", "WEBP"}:
            save_kwargs["quality"] = 82
        img.save(buffer, format=output_format, **save_kwargs)

    base_name = os.path.splitext(os.path.basename(image.name or f"reference_{slot}"))[0]
    safe_base = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in base_name).strip("_")
    safe_base = safe_base or f"reference_{slot}"
    return ContentFile(buffer.getvalue(), name=f"{safe_base}{output_extension}")


def _owner_filter(owner_field, owner):
    return {owner_field: owner}


def _save_reference_images(owner_field, owner, payload, user=None, *, extra_fields=None):
    saved_images = []
    upload_count = 0
    remove_count = 0
    acting_user = _request_user(user)
    extra_fields = extra_fields or {}

    for item in payload:
        slot = int(item.get("slot") or 0)
        _validate_slot(slot)

        image = item.get("image")
        caption = (item.get("caption") or "").strip()
        remove = bool(item.get("remove"))
        existing = ProductReferenceImage.objects.filter(slot=slot, **_owner_filter(owner_field, owner)).first()

        if remove:
            if existing:
                if existing.image:
                    existing.image.delete(save=False)
                existing.delete()
                remove_count += 1
            continue

        if image:
            prepared_image = _prepared_reference_image(image, slot)
            upload_count += 1
            if existing and existing.image:
                existing.image.delete(save=False)

            if existing:
                existing.image = prepared_image
                existing.caption = caption
                existing.uploaded_by = acting_user
                for field, value in extra_fields.items():
                    setattr(existing, field, value)
                existing.save()
                saved_images.append(existing)
            else:
                reference_image = ProductReferenceImage.objects.create(
                    slot=slot,
                    image=prepared_image,
                    caption=caption,
                    uploaded_by=acting_user,
                    **{owner_field: owner},
                    **extra_fields,
                )
                saved_images.append(reference_image)
        elif existing and caption != existing.caption:
            existing.caption = caption
            existing.save(update_fields=["caption"])
            saved_images.append(existing)

    if ProductReferenceImage.objects.filter(**_owner_filter(owner_field, owner)).count() > MAX_REFERENCE_IMAGES:
        raise ValidationError(f"Only {MAX_REFERENCE_IMAGES} product reference images are allowed.")

    return saved_images, upload_count, remove_count


def save_reference_images_for_lead(lead, payload, user=None):
    saved_images, upload_count, _remove_count = _save_reference_images("lead", lead, payload, user=user)
    return saved_images, upload_count


def save_reference_images_for_opportunity(opportunity, payload, user=None):
    saved_images, upload_count, _remove_count = _save_reference_images(
        "opportunity",
        opportunity,
        payload,
        user=user,
        extra_fields={"lead": getattr(opportunity, "lead", None)},
    )
    return saved_images, upload_count


def link_reference_images_to_opportunity(lead, opportunity):
    if not lead or not opportunity:
        return 0
    return ProductReferenceImage.objects.filter(lead=lead).update(opportunity=opportunity)


def link_reference_images_to_production(opportunity=None, production_order=None):
    if not production_order:
        return 0

    filters = Q()
    if opportunity:
        filters |= Q(opportunity=opportunity)
        if getattr(opportunity, "lead_id", None):
            filters |= Q(lead_id=opportunity.lead_id)
    if getattr(production_order, "lead_id", None):
        filters |= Q(lead_id=production_order.lead_id)

    if not filters:
        return 0
    return ProductReferenceImage.objects.filter(filters).update(production_order=production_order)


def reference_images_for_lead(lead):
    if not lead:
        return ProductReferenceImage.objects.none()
    return (
        ProductReferenceImage.objects.filter(lead=lead)
        .select_related("uploaded_by", "lead", "opportunity", "production_order")
        .order_by("slot", "uploaded_at", "id")[:MAX_REFERENCE_IMAGES]
    )


def reference_images_for_opportunity(opportunity):
    if not opportunity:
        return ProductReferenceImage.objects.none()

    filters = Q(opportunity_id=opportunity.pk)
    if getattr(opportunity, "lead_id", None):
        filters |= Q(lead_id=opportunity.lead_id)
    return (
        ProductReferenceImage.objects.filter(filters)
        .select_related("uploaded_by", "lead", "opportunity", "production_order")
        .distinct()
        .order_by("slot", "uploaded_at", "id")[:MAX_REFERENCE_IMAGES]
    )


def reference_images_for_production(production_order, *, images=None):
    if not production_order:
        return []

    filters = Q()
    opportunity_id = getattr(production_order, "opportunity_id", None)
    lead_id = getattr(production_order, "lead_id", None)
    production_order_id = getattr(production_order, "id", None)

    if opportunity_id:
        filters |= Q(opportunity_id=opportunity_id)
    if lead_id:
        filters |= Q(lead_id=lead_id)
    if production_order_id:
        filters |= Q(production_order_id=production_order_id)

    if not filters:
        return []

    def source_rank(image):
        if opportunity_id and image.opportunity_id == opportunity_id:
            return 0
        if lead_id and image.lead_id == lead_id:
            return 1
        if production_order_id and image.production_order_id == production_order_id:
            return 2
        return 3

    if images is None:
        images = list(
            ProductReferenceImage.objects.filter(filters)
            .select_related("uploaded_by", "lead", "opportunity", "production_order")
            .distinct()
        )
    images.sort(
        key=lambda image: (
            source_rank(image),
            image.slot or 0,
            image.uploaded_at,
            image.pk,
        )
    )

    prioritized = []
    seen_ids = set()
    for image in images:
        if image.pk in seen_ids:
            continue
        prioritized.append(image)
        seen_ids.add(image.pk)
        if len(prioritized) >= MAX_REFERENCE_IMAGES:
            break

    return prioritized


def _first_images_by_key(queryset, key_name):
    images = {}
    for image in queryset.order_by(key_name, "slot", "uploaded_at", "id"):
        key = getattr(image, key_name)
        if key and key not in images:
            images[key] = image
    return images


def attach_primary_reference_images_to_leads(leads):
    lead_list = list(leads)
    lead_ids = [lead.id for lead in lead_list if getattr(lead, "id", None)]
    images_by_lead = _first_images_by_key(
        ProductReferenceImage.objects.filter(lead_id__in=lead_ids),
        "lead_id",
    )
    for lead in lead_list:
        lead.primary_reference_image = images_by_lead.get(lead.id)
    return lead_list


def attach_primary_reference_images_to_opportunities(opportunities):
    opportunity_list = list(opportunities)
    opportunity_ids = [opportunity.id for opportunity in opportunity_list if getattr(opportunity, "id", None)]
    lead_ids = [
        opportunity.lead_id
        for opportunity in opportunity_list
        if getattr(opportunity, "lead_id", None)
    ]
    images_by_opportunity = _first_images_by_key(
        ProductReferenceImage.objects.filter(opportunity_id__in=opportunity_ids),
        "opportunity_id",
    )
    images_by_lead = _first_images_by_key(
        ProductReferenceImage.objects.filter(lead_id__in=lead_ids),
        "lead_id",
    )
    for opportunity in opportunity_list:
        opportunity.primary_reference_image = (
            images_by_opportunity.get(opportunity.id)
            or images_by_lead.get(getattr(opportunity, "lead_id", None))
        )
    return opportunity_list


def attach_primary_reference_images_to_production_orders(orders):
    order_list = list(orders)
    order_ids = [order.id for order in order_list if getattr(order, "id", None)]
    opportunity_ids = [
        order.opportunity_id
        for order in order_list
        if getattr(order, "opportunity_id", None)
    ]
    lead_ids = [
        order.lead_id
        for order in order_list
        if getattr(order, "lead_id", None)
    ]
    images_by_order = _first_images_by_key(
        ProductReferenceImage.objects.filter(production_order_id__in=order_ids),
        "production_order_id",
    )
    images_by_opportunity = _first_images_by_key(
        ProductReferenceImage.objects.filter(opportunity_id__in=opportunity_ids),
        "opportunity_id",
    )
    images_by_lead = _first_images_by_key(
        ProductReferenceImage.objects.filter(lead_id__in=lead_ids),
        "lead_id",
    )
    for order in order_list:
        order.primary_reference_image = (
            images_by_order.get(order.id)
            or images_by_opportunity.get(getattr(order, "opportunity_id", None))
            or images_by_lead.get(getattr(order, "lead_id", None))
        )
    return order_list


def _lead_quantity_text(lead):
    if not lead:
        return ""
    if getattr(lead, "order_quantity", ""):
        return lead.order_quantity
    min_qty = getattr(lead, "target_order_volume_min", None)
    max_qty = getattr(lead, "target_order_volume_max", None)
    if min_qty and max_qty:
        return f"{min_qty} - {max_qty} pcs"
    if min_qty:
        return f"{min_qty}+ pcs"
    if max_qty:
        return f"Up to {max_qty} pcs"
    return ""


def _reference_image_file(reference_image):
    return reference_image.image if reference_image and reference_image.image else None


def product_snapshot_for_lead(lead, reference_image=None):
    image_file = _reference_image_file(reference_image)
    product_type = getattr(lead, "primary_product_type", "") or ""
    category = getattr(lead, "product_category", "") or ""
    product = getattr(lead, "product_interest", "") or ""
    return {
        "image_file": image_file,
        "image_alt": getattr(reference_image, "caption", "") or product or "Product reference image",
        "title": product or category or product_type or "Product not set",
        "primary_type": product_type or "Type not set",
        "category": category or "Category not set",
        "quantity": _lead_quantity_text(lead) or "Quantity not set",
        "caption": getattr(reference_image, "caption", "") or "",
        "label": "Product Snapshot",
        "source_note": "",
    }


def product_snapshot_for_opportunity(opportunity, reference_image=None):
    lead = getattr(opportunity, "lead", None)
    image_file = _reference_image_file(reference_image)
    product_type = (
        getattr(opportunity, "product_type", "")
        or getattr(lead, "primary_product_type", "")
        or ""
    )
    category = getattr(opportunity, "product_category", "") or getattr(lead, "product_category", "") or ""
    product = getattr(lead, "product_interest", "") or category or product_type
    quantity = getattr(opportunity, "moq_units", None)
    return {
        "image_file": image_file,
        "image_alt": getattr(reference_image, "caption", "") or product or "Product reference image",
        "title": product or "Product not set",
        "primary_type": product_type or "Type not set",
        "category": category or "Category not set",
        "quantity": f"{quantity} units" if quantity else _lead_quantity_text(lead) or "Quantity not set",
        "caption": getattr(reference_image, "caption", "") or "",
        "label": "Product Snapshot",
        "source_note": "",
    }


def product_snapshot_for_production(order, reference_image=None):
    lead = getattr(order, "lead", None)
    opportunity = getattr(order, "opportunity", None)
    product = getattr(order, "product", None)
    product_type = (
        getattr(opportunity, "product_type", "")
        or getattr(lead, "primary_product_type", "")
        or ""
    )
    category = getattr(opportunity, "product_category", "") or getattr(lead, "product_category", "") or ""
    title = (
        getattr(product, "name", "")
        or getattr(order, "style_name", "")
        or getattr(lead, "product_interest", "")
        or category
        or getattr(order, "title", "")
    )

    image_file = None
    image_alt = title or "Product reference image"
    caption = ""
    source_note = "No snapshot uploaded"

    style_image = getattr(order, "style_image", None)
    if style_image and getattr(style_image, "name", ""):
        image_file = style_image
        source_note = "Production specific snapshot"
    else:
        reference_file = _reference_image_file(reference_image)
        if reference_file:
            image_file = reference_file
            image_alt = getattr(reference_image, "caption", "") or image_alt
            caption = getattr(reference_image, "caption", "") or ""
            if opportunity and getattr(reference_image, "opportunity_id", None) == getattr(opportunity, "id", None):
                source_note = "Using Opportunity snapshot"
            elif lead and getattr(reference_image, "lead_id", None) == getattr(lead, "id", None):
                source_note = "Using Lead snapshot"
            else:
                source_note = "Using linked production snapshot"
        elif product and getattr(product, "image", None):
            image_file = product.image
            source_note = "Using product library image"

    return {
        "image_file": image_file,
        "image_alt": image_alt,
        "title": title or "Product not set",
        "primary_type": product_type or "Type not set",
        "category": category or getattr(order, "color_info", "") or "Category not set",
        "quantity": f"{getattr(order, 'qty_total', 0) or 0} units",
        "caption": caption,
        "label": "Production Snapshot",
        "source_note": source_note,
    }
