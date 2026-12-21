from dataclasses import dataclass
from time import perf_counter

from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import transaction
from django.db.models import F
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from crm.models import (
    CRMAuditLog,
    CostingHeader,
    Customer,
    FavoriteRecord,
    Invoice,
    Lead,
    Opportunity,
    ProductionOrder,
    RecentSearch,
    RecentlyViewedRecord,
    SavedFilter,
    UserDashboardPreference,
)
from crm.services.operations_permissions import (
    ROLE_ADMIN,
    ROLE_CEO,
    ROLE_DIRECTOR,
    can_access_operations_module,
    has_operations_role,
    scope_sales_leads,
    scope_sales_opportunities,
)


def display_rows_subquery(queryset, *, values=None):
    """Batch existing ORM display queries without changing their projections.

    Django remains responsible for joins, field selection, scoping and ordering.
    The SQLite wrapper only packs those selected columns for the parent read.
    No results or authorization decisions are cached between requests.
    """
    import json
    from django.db.models import JSONField, Subquery

    class Rows(Subquery):
        output_field = JSONField()

        def as_sql(self, compiler, connection, template=None, **extra_context):
            if connection.vendor != "sqlite":
                raise NotImplementedError("Display row batching requires the configured SQLite backend")
            inner = self.query.get_compiler(connection=connection)
            sql, params = inner.as_sql(with_col_aliases=True)
            selected = inner.select

            def column(index):
                return connection.ops.quote_name(selected[index][2])

            def array(expressions):
                result = "JSON_ARRAY(" + ", ".join(expressions[:80]) + ")"
                for start in range(80, len(expressions), 40):
                    arguments = ", ".join("'$[#]', " + expression for expression in expressions[start:start + 40])
                    result = "JSON_INSERT(" + result + ", " + arguments + ")"
                return result

            def model_row(info):
                indexes = info["select_fields"]
                shape = {"fields": [selected[index][0].target.attname for index in indexes], "related": [], "extras": []}
                expressions = [column(index) for index in indexes]
                for child in info.get("related_klass_infos", []):
                    child_sql, child_shape = model_row(child)
                    relation = child["field"]
                    name = relation.remote_field.get_accessor_name() if child["reverse"] else relation.name
                    shape["related"].append((name, child_shape))
                    expressions.append(child_sql)
                return expressions, shape

            def nested(expressions):
                return array([nested(expression) if isinstance(expression, list) else expression for expression in expressions])

            if values is not None:
                selected_names = {alias: index for index, (_, _, alias) in enumerate(selected)}
                row_sql = array([column(selected_names[name]) for name in values])
                shape = {"values": list(values)}
            else:
                expressions, shape = model_row(inner.klass_info)
                for name, index in inner.annotation_col_map.items():
                    shape["extras"].append(name)
                    expressions.append(column(index))
                row_sql = nested(expressions)
            return (f"(SELECT JSON_OBJECT('shape', JSON(%s), 'rows', JSON_GROUP_ARRAY({row_sql})) FROM ({sql}))",
                    (json.dumps(shape, separators=(",", ":")), *params))

    return Rows(queryset)


def display_rows(payload, model, *, using="default", annotations=None):
    """Restore model values with Django's original database converters."""
    from django.db import connections
    connection = connections[using]
    if not payload:
        return []
    if isinstance(payload, str):
        import json
        payload = json.loads(payload)

    def loader(shape, cls):
        names = shape["fields"]
        primary = names.index(cls._meta.pk.attname)
        converters = []
        for name in names:
            field = cls._meta.get_field(name)
            expression = field.get_col(cls._meta.db_table)
            converters.append((expression, connection.ops.get_db_converters(expression) + expression.get_db_converters(connection)))
        children = [(name, cls._meta.get_field(name), loader(child, cls._meta.get_field(name).related_model)) for name, child in shape["related"]]

        def restore(row):
            if row[primary] is None:
                return None
            values = []
            for value, (expression, functions) in zip(row, converters):
                for converter in functions:
                    value = converter(value, expression, connection)
                values.append(value)
            obj = cls.from_db(using, names, values)
            index = len(names)
            for name, relation, restore_child in children:
                related = restore_child(row[index])
                index += 1
                obj._state.fields_cache[name] = related
                if related is not None and relation.one_to_one:
                    reverse = relation.field.name if relation.auto_created else relation.remote_field.get_accessor_name()
                    related._state.fields_cache[reverse] = obj
            for name, value in zip(shape["extras"], row[index:]):
                expression = (annotations or {}).get(name)
                if expression is not None:
                    for converter in connection.ops.get_db_converters(expression) + expression.get_db_converters(connection):
                        value = converter(value, expression, connection)
                setattr(obj, name, value)
            return obj
        return restore

    restore = loader(payload["shape"], model)
    return [restore(row) for row in payload["rows"]]


def display_values(payload, queryset):
    """Apply the same converters as the original values/aggregate queryset."""
    from django.db import connections
    connection = connections[queryset.db]
    result = []
    names = payload["shape"]["values"] if payload else []
    for raw in payload["rows"] if payload else []:
        row = dict(zip(names, raw))
        converted = {}
        for key, value in row.items():
            expression = queryset.query.resolve_ref(key)
            for converter in connection.ops.get_db_converters(expression) + expression.get_db_converters(connection):
                value = converter(value, expression, connection)
            converted[key] = value
        result.append(converted)
    return result


@dataclass(frozen=True)
class RecordConfig:
    model: type
    module: str
    record_type: str
    detail_route: str
    label_fields: tuple[str, ...]


RECORD_CONFIGS = {
    "customer": RecordConfig(Customer, "customers", "Customer", "customer_detail", ("customer_code", "account_brand", "contact_name")),
    "lead": RecordConfig(Lead, "leads", "Lead", "lead_detail", ("lead_id", "account_brand", "contact_name")),
    "opportunity": RecordConfig(Opportunity, "opportunities", "Opportunity", "opportunity_detail", ("opportunity_id",)),
    "quotation": RecordConfig(CostingHeader, "quotations", "Quotation", "cost_sheet_detail", ("quotation_number", "style_name", "brand")),
    "production": RecordConfig(ProductionOrder, "production", "Production Order", "production_detail", ("purchase_order_number", "title")),
    "invoice": RecordConfig(Invoice, "invoices", "Invoice", "invoice_view", ("invoice_number",)),
}

ROUTE_RECORD_TYPES = {
    "customer_detail": "customer",
    "lead_detail": "lead",
    "opportunity_detail": "opportunity",
    "cost_sheet_detail": "quotation",
    "cost_sheet_client_quotation": "quotation",
    "production_detail": "production",
    "invoice_view": "invoice",
}

DASHBOARD_WIDGETS = (
    ("kpis", "Key metrics"),
    ("workflow", "Workflow snapshot"),
    ("notifications", "Notification center"),
    ("operations", "Operations control"),
    ("favorites", "Favorites"),
    ("recent", "Recently viewed"),
    ("saved_filters", "Saved filters"),
    ("sales", "Sales overview"),
    ("production", "Production & shipping"),
    ("finance", "Financial overview"),
    ("team", "Sales team KPI"),
    ("personal", "Favorites & recent work"),
)


def _base_queryset(config, user):
    queryset = config.model.objects.all()
    if config.model is Lead:
        return scope_sales_leads(queryset, user)
    if config.model is Opportunity:
        return scope_sales_opportunities(queryset, user)
    if config.model is CostingHeader and has_operations_role(user, "Sales") and not has_operations_role(
        user, ROLE_CEO, ROLE_DIRECTOR, ROLE_ADMIN
    ):
        return queryset.filter(quoted_by=user)
    return queryset


def permitted_record(user, record_type, object_id):
    config = RECORD_CONFIGS.get(record_type)
    if not config or not can_access_operations_module(user, config.module):
        return None
    return _base_queryset(config, user).filter(pk=object_id).first()


def record_label(record, config):
    parts = [str(getattr(record, field, "") or "").strip() for field in config.label_fields]
    return next((part for part in parts if part), f"{config.record_type} #{record.pk}")[:220]


def _descriptor_for_record(record, config):
    if not record:
        return None
    try:
        target_url = reverse(config.detail_route, args=[record.pk])
    except NoReverseMatch:
        return None
    return {
        "record": record,
        "config": config,
        "record_type": config.record_type,
        "record_label": record_label(record, config),
        "target_url": target_url,
    }


def record_descriptor(user, record_type, object_id):
    config = RECORD_CONFIGS.get(record_type)
    if not config:
        return None
    return _descriptor_for_record(permitted_record(user, record_type, object_id), config)


def remember_permitted_record(request, record_type, record, *, is_favorite=None):
    """Reuse a record that the view already loaded through its scoped queryset.

    This request-only hint is for display/navigation, never write authorization.
    The module permission is still checked here; callers must enforce row scope.
    """
    config = RECORD_CONFIGS.get(record_type)
    if not config or not isinstance(record, config.model):
        return
    user = request.user
    descriptor = (
        _descriptor_for_record(record, config)
        if can_access_operations_module(user, config.module) else None
    )
    if descriptor is not None and is_favorite is not None:
        descriptor["is_favorite"] = bool(is_favorite)
    if descriptor is not None and hasattr(record, "_record_content_type_id"):
        descriptor["content_type_id"] = record._record_content_type_id
    request._crm_record_descriptor = ((user.pk, record_type, str(record.pk)), descriptor)


def descriptor_from_request(request):
    match = getattr(request, "resolver_match", None)
    record_type = ROUTE_RECORD_TYPES.get(getattr(match, "url_name", ""))
    object_id = (getattr(match, "kwargs", {}) or {}).get("pk")
    if not record_type or not object_id:
        return None
    key = (request.user.pk, record_type, str(object_id))
    cached = getattr(request, "_crm_record_descriptor", None)
    if cached is not None and cached[0] == key:
        return cached[1]
    descriptor = record_descriptor(request.user, record_type, object_id)
    request._crm_record_descriptor = (key, descriptor)
    return descriptor


def toggle_favorite(user, record_type, object_id):
    descriptor = record_descriptor(user, record_type, object_id)
    if not descriptor:
        return None
    content_type = ContentType.objects.get_for_model(descriptor["record"])
    lookup = {"user": user, "content_type": content_type, "object_id": object_id}
    existing = FavoriteRecord.objects.filter(**lookup).first()
    if existing:
        existing.delete()
        return False
    FavoriteRecord.objects.create(
        **lookup,
        record_type=descriptor["record_type"],
        record_label=descriptor["record_label"],
        target_url=descriptor["target_url"],
    )
    return True


def track_recent_record(user, descriptor):
    if not descriptor:
        return
    content_type_id = descriptor.get("content_type_id") or ContentType.objects.get_for_model(descriptor["record"]).pk
    lookup = {"user": user, "content_type_id": content_type_id, "object_id": descriptor["record"].pk}
    values = {
        "record_type": descriptor["record_type"],
        "record_label": descriptor["record_label"],
        "target_url": descriptor["target_url"],
        "viewed_at": timezone.now(),
    }
    from django.db import connection
    if connection.vendor == "sqlite":
        # Existing unique constraint makes first visits and revisits one atomic
        # upsert, avoiding update_or_create's read/savepoints on a cold visit.
        record = RecentlyViewedRecord(**lookup, **values)
        fields = [field for field in record._meta.concrete_fields if not field.primary_key]
        quote = connection.ops.quote_name
        table = quote(record._meta.db_table)
        columns = ", ".join(quote(field.column) for field in fields)
        updates = ", ".join(f'{quote(name)} = excluded.{quote(name)}' for name in values)
        params = [field.get_db_prep_save(getattr(record, field.attname), connection) for field in fields]
        with connection.cursor() as cursor:
            cursor.execute(f'INSERT INTO {table} ({columns}) VALUES ({", ".join(["%s"] * len(fields))}) '
                           f'ON CONFLICT ("user_id", "content_type_id", "object_id") DO UPDATE SET {updates}', params)
            cursor.execute(f'DELETE FROM {table} WHERE "id" IN (SELECT "id" FROM {table} '
                           'WHERE "user_id" = %s ORDER BY "viewed_at" DESC, "id" DESC LIMIT -1 OFFSET 20)', [user.pk])
        return
    # Most detail requests revisit an existing record. A single atomic UPDATE
    # preserves its timestamp/label without a read and savepoint. The existing
    # unique constraint and update_or_create handle concurrent first visits.
    if not RecentlyViewedRecord.objects.filter(**lookup).update(**values):
        RecentlyViewedRecord.objects.update_or_create(**lookup, defaults=values)
    stale_ids = list(
        RecentlyViewedRecord.objects.filter(user=user).order_by("-viewed_at", "-id").values_list("id", flat=True)[20:]
    )
    if stale_ids:
        RecentlyViewedRecord.objects.filter(pk__in=stale_ids).delete()


def remember_search(user, query):
    query = " ".join((query or "").split())[:160]
    if len(query) < 2:
        return
    normalized = query.casefold()
    with transaction.atomic():
        row, created = RecentSearch.objects.get_or_create(
            user=user,
            normalized_query=normalized,
            defaults={"query": query},
        )
        if not created:
            RecentSearch.objects.filter(pk=row.pk).update(
                query=query,
                search_count=F("search_count") + 1,
                searched_at=timezone.now(),
            )
    stale_ids = list(RecentSearch.objects.filter(user=user).values_list("id", flat=True)[10:])
    if stale_ids:
        RecentSearch.objects.filter(pk__in=stale_ids).delete()


def dashboard_personalization(user):
    is_fixed = user.is_superuser or has_operations_role(user, ROLE_CEO)
    preference = None if is_fixed else UserDashboardPreference.objects.filter(user=user).first()
    return {
        "dashboard_widgets": DASHBOARD_WIDGETS,
        "dashboard_layout_fixed": is_fixed,
        "dashboard_hidden_widgets": preference.hidden_widgets if preference else [],
        "dashboard_widget_order": preference.widget_order if preference else [],
        "dashboard_favorites": visible_personal_records(user, FavoriteRecord.objects.filter(user=user), limit=10),
        "dashboard_recent_records": visible_personal_records(user, RecentlyViewedRecord.objects.filter(user=user), limit=10),
        "dashboard_saved_filters": SavedFilter.objects.filter(user=user)[:10],
    }


def visible_personal_records(user, queryset, *, limit=10, batch=False):
    key_by_label = {config.record_type: key for key, config in RECORD_CONFIGS.items()}
    candidates = list(queryset[: max(limit * 2, 20)])
    ids_by_key = {}
    for item in candidates:
        key = key_by_label.get(item.record_type)
        if key:
            ids_by_key.setdefault(key, []).append(item.object_id)
    permitted = set()
    permission_queries = []
    for key, object_ids in ids_by_key.items():
        config = RECORD_CONFIGS[key]
        if not can_access_operations_module(user, config.module):
            continue
        scoped = _base_queryset(config, user).filter(pk__in=object_ids)
        if batch:
            from django.db.models import CharField, Value
            permission_queries.append(scoped.order_by().annotate(
                dashboard_record_key=Value(key, output_field=CharField())
            ).values_list("dashboard_record_key", "pk"))
        else:
            permitted.update((key, object_id) for object_id in scoped.values_list("pk", flat=True))
    if permission_queries:
        permitted.update(permission_queries[0].union(*permission_queries[1:], all=True))
    return [item for item in candidates if (key_by_label.get(item.record_type), item.object_id) in permitted][:limit]


def record_timeline(user, module, record_id, *, limit=50):
    module_name = "invoices" if module == "invoice" else module
    return CRMAuditLog.objects.filter(module=module_name, record_id=str(record_id)).select_related(
        "actor", "actor__employee_profile"
    )[:limit]


def can_manage_archives(user):
    return bool(user and user.is_authenticated and (user.is_superuser or has_operations_role(user, ROLE_CEO, ROLE_DIRECTOR, ROLE_ADMIN)))


def set_record_archived(user, record_type, object_id, archived):
    if not can_manage_archives(user):
        return None
    descriptor = record_descriptor(user, record_type, object_id)
    if not descriptor or not hasattr(descriptor["record"], "is_archived"):
        return None
    record = descriptor["record"]
    record.is_archived = bool(archived)
    record.archived_at = timezone.now() if archived else None
    record.archived_by = user if archived else None
    record.save(update_fields=("is_archived", "archived_at", "archived_by"))
    return descriptor


def save_request_performance(path, elapsed_ms, query_count):
    key = "crm:request-performance"
    samples = cache.get(key, [])
    samples.append({"path": path[:180], "elapsed_ms": round(elapsed_ms, 2), "query_count": query_count, "at": timezone.now().isoformat()})
    cache.set(key, samples[-100:], 86400)


def request_performance_summary():
    samples = cache.get("crm:request-performance", [])
    if not samples:
        return {"sample_count": 0, "average_response_ms": None, "average_query_count": None, "slowest": []}
    elapsed = [sample["elapsed_ms"] for sample in samples]
    queries = [sample["query_count"] for sample in samples if sample["query_count"] is not None]
    return {
        "sample_count": len(samples),
        "average_response_ms": round(sum(elapsed) / len(elapsed), 2),
        "average_query_count": round(sum(queries) / len(queries), 2) if queries else None,
        "slowest": sorted(samples, key=lambda sample: sample["elapsed_ms"], reverse=True)[:5],
    }
