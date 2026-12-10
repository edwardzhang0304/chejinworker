"""Certainty boundary for text findings, shared by all prepared-reply consumers.

Heuristic extraction is useful reviewer context, not proof that its guessed
subject/scope is correct. Only explicit local assertions may become hard errors.
"""
import re

from apps.wechat_ai_customer_service.adapters.vehicle_fields import (
    CONSUMPTION_UNITS, ENERGY_MEASURE_LABELS, PUBLIC_NUMERIC_UNITS, RATE_DISTANCE_PREFIX,
    is_exact_energy_quantity, numeric_field, public_number, same_public_unit,
)

_PUBLIC_PREDICATES = {
    'price': r'(?:的)?(?:实际)?(?:报价|售价|价格|车价)?(?:为|是)?',
    'mileage_km': r'(?:的)?(?:表显里程|里程)(?:为|是)?',
    'displacement': r'(?:的)?排量(?:为|是)?',
    'stock': r'(?:的)?库存(?:为|是|有)?',
}


def _exact_measurements(segments, occurrences, names):
    """Prove each field on its own, within a named vehicle's declarative sentence."""
    if not any(o.get('role') in ENERGY_MEASURE_LABELS for o in occurrences):
        return set()
    endings = {(o['segment_index'], o['end']): o for o in occurrences if o.get('product_id')}
    labels = {label: field for field, label in ENERGY_MEASURE_LABELS.items()}
    field_prefix = re.compile(rf"(?:的\s*)?(?P<distance>{RATE_DISTANCE_PREFIX})?(?P<label>" + "|".join(map(re.escape, labels))
                              + r")\s*(?:为|是|[:：])?\s*", re.I)
    ordered_names = sorted(names, key=len, reverse=True)
    confirmed = set()
    for index, segment in enumerate(segments):
        for sentence in re.finditer(r"([^。！？!?；;\n]+)([。！？!?；;]?)", segment):
            if sentence[2] in {"?", "？"} or not sentence[1].lstrip().startswith(tuple(ordered_names)):
                continue
            owner = None
            for item in re.finditer(r"[^，,、]+", sentence[1]):
                start = sentence.start() + item.start()
                content = item[0].rstrip()
                occurrence = endings.get((index, start + len(content)))
                annotation = re.search(r"[（(]([^（）()]+)[）)]$", content)
                if annotation:
                    bare = content[:annotation.start()].rstrip()
                    measured = endings.get((index, start + len(bare)))
                    if measured and same_public_unit(annotation[1], measured.get("unit")):
                        content, occurrence = bare, measured
                clause = content.strip()
                name = next((n for n in ordered_names if clause.startswith(n)), None)
                if name:
                    owner = names[name][0] if len(names[name]) == 1 else None
                    clause = clause[len(name):].lstrip()
                if any(n in clause for n in ordered_names):
                    owner = None
                label = field_prefix.match(clause)
                if not owner or not occurrence or occurrence.get('product_id') != owner:
                    if clause and not label:
                        owner = None
                    continue
                field = occurrence.get('role')
                value_text = occurrence['text']
                if not label and not (field in CONSUMPTION_UNITS and clause == value_text):
                    # A different explicit inventory field may carry the same subject;
                    # unrelated prose or reported speech cannot lend it to the next item.
                    predicate = _PUBLIC_PREDICATES.get(field)
                    if not predicate or not re.fullmatch(predicate, clause.removesuffix(value_text).strip()):
                        owner = None
                    continue
                if label and (labels[label["label"]] != field or (label["distance"] and field not in CONSUMPTION_UNITS)):
                    continue
                direct_value = value_text == clause or (label and value_text == clause[label.end():])
                if (occurrence['unit'] == PUBLIC_NUMERIC_UNITS[field] and direct_value
                        and is_exact_energy_quantity(value_text, field)
                        and numeric_field(field, str(occurrence.get('expected'))) is not None
                        and public_number(occurrence.get('value')) is not None):
                    confirmed.add((index, occurrence['start'], occurrence['end'], owner))
    return confirmed


def classify_fact_findings(plan, products, receipt, validation, *, for_clearance=False):
    segments = plan.get('reply_segments') or []
    errors = validation['errors']
    hard = [e for e in errors if e in {'model_declared_fact_conflict', 'unresolved_name_stock_denial'}]
    names = {}
    for product in products:
        name = product.get('name')
        if name:
            names.setdefault(name, []).append(str(product['id']))
    by_id = {str(p['id']): p for p in products}
    exact_measures = _exact_measurements(segments, validation['occurrences'], names) if for_clearance else set()
    certain_conflicts = []
    measurement_corrections = []
    explicit_price_spans = []
    for occurrence in validation['occurrences']:
        if occurrence.get('pending_policy_review'):
            continue
        segment = segments[occurrence['segment_index']]
        start, end = occurrence['start'], occurrence['end']
        product = by_id.get(occurrence.get('product_id'))
        certain = False
        explicit_price_span = None
        if product and occurrence.get('expected') is not None:
            name = product.get('name', '')
            pos = segment.rfind(name, 0, start) if name else -1
            # Full unique name, explicit immediate predicate and precise value.
            # Approximation, comparison, pronouns, shared subjects and prose
            # between the entity and number are left to the existing reviewer.
            predicate = _PUBLIC_PREDICATES.get(occurrence.get('role'))
            if pos >= 0 and names.get(name) == [str(product['id'])] and predicate:
                bridge = segment[pos + len(name):start]
                tail = segment[end:]
                prefix = re.split(r'[。；;！？!?，,]', segment[:pos])[-1]
                certain = bool(not prefix.strip()
                               and re.fullmatch(r'\s*[，,:：]?\s*' + predicate + r'\s*[:：]?\s*', bridge)
                               and (not tail or re.match(r'[。；;，,！!？?\s]', tail)))
                if certain and occurrence.get('role') == 'price':
                    explicit_price_span = (occurrence['segment_index'],pos,end)
            if (occurrence['segment_index'], start, end, occurrence['product_id']) in exact_measures:
                certain = True
                if not occurrence['verified']:
                    label = ENERGY_MEASURE_LABELS[occurrence['role']]
                    unit = occurrence['unit']
                    measurement_corrections.append(
                        f"{name}的{label}写成了{occurrence['value']}{unit}，该车记录为{occurrence['expected']}{unit}。")
        if not certain and occurrence.get('unit') == '万元':
            clause = re.split(r'[。；;！？!?，,]', segment[:start])[-1]
            # An explicit exact asking price absent from *every* candidate is
            # false independently of which preceding car the pronoun meant.
            # The lookup may return no vehicle, including an unresolved requested
            # name. Explicit seller quotes still require a current public price.
            if not occurrence.get("verified"):
                price_clause = clause
                requested_names = {
                    row[field] for row in receipt.get("name_results", [])
                    for field in ("text", "customer_name") if row.get(field) and row.get("kind") == "reference"
                }
                for name in sorted(requested_names, key=len, reverse=True):
                    if price_clause.startswith(name):
                        price_clause = price_clause[len(name):]
                        break
                explicit = re.fullmatch(
                    r'(?:这台车?|这辆车?|该车|本车)?(?:目前|当前|公开)?(?:售价|车价|报价|价格)(?:为|是)?\s*',
                    price_clause,
                )
                if explicit and re.fullmatch(r'[。！!；;，,\s]*', segment[end:]):
                    certain = all(public_number(p.get("price")) != public_number(occurrence["value"]) for p in products)
            certain = certain or bool(receipt.get('scan_complete') and products and re.fullmatch(r'(?:实际)?(?:报价|售价|车价)(?:为|是)?\s*', clause)
                and (end == len(segment) or re.match(r'[。；;，,！!？?\s]', segment[end:]))
                and all(p.get('price') is not None for p in products)
                and public_number(occurrence['value']) not in {public_number(p['price']) for p in products})
        if not occurrence.get('verified') and occurrence.get('unit') == '万元':
            from apps.wechat_ai_customer_service.workflows.catalog_budget import amount_role
            role = amount_role(segment, start)
            if role in {'服务费','手续费','定金','订金','首付','月供','利息','利率'}:
                # A seller's explicit payment term needs policy authority;
                # customer preferences have already been verified separately.
                clause = re.split(r'[。；;！？!?，,]', segment[:start])[-1]
                for name, ids in names.items():
                    if len(ids) == 1 and clause.startswith(name):
                        clause = clause[len(name):]
                        break
                if re.fullmatch(r'(?:预约|实际|本车|该车)?' + role + r'(?:为|是)?\s*', clause):
                    certain = True
        if occurrence.get('role') in {'stock_count', 'match_count', 'known_condition_match_count', 'scanned_count'}:
            # Explicit whole-scope totals have a program-owned count. Local
            # demonstratives (这两台) and model-year suffixes do not fit this.
            clause = re.split(r'[。；;！？!?，,]', segment[:start])[-1]
            certain = bool(occurrence.get('expected') is not None
                and re.fullmatch(r'(?:全店|库存|本店库存|当前库存|本次查询结果)(?:一共|总共|共有|有|共计|共)', clause)
                and re.fullmatch(r'[0-9０-９零一二两三四五六七八九十百]+(?:台|辆)', occurrence['text']))
        sentence_end = re.search(r'[。；;！？!?]|$', segment[end:])
        if sentence_end.group() in {'？','?'}:
            certain = False
        if certain and explicit_price_span is not None:
            explicit_price_spans.append(explicit_price_span)
        if occurrence.get('verified'):
            # A coincidentally matching value does not establish its role.
            # In particular, normalized measure units must agree with the
            # original surface unit; display scope cannot default to all cars.
            uncertain = (occurrence.get('role') == 'display_count'
                         or occurrence.get('product_id') and not certain)
            occurrence['disposition'] = 'semantic_pending' if uncertain else 'verified'
            continue
        occurrence['disposition'] = 'confirmed_conflict' if certain else 'semantic_pending'
        if certain:
            certain_conflicts.append(occurrence)
    if certain_conflicts:
        hard.append('confirmed_public_fact_conflict')
        hard.extend(measurement_corrections)
    if 'reply_recommendation_order_mismatch' in errors and explicit_price_spans:
        # A list consisting solely of explicit full-name/price assertions has
        # an observable order. Prose, aliases and references remain semantic.
        remainder = [list(s) for s in segments]
        for index, start, end in explicit_price_spans:
            remainder[index][start:end] = [' '] * (end-start)
        if all(re.fullmatch(r'[\s，,。；;]*', ''.join(s)) for s in remainder):
            hard.append('reply_recommendation_order_mismatch')
    pending = [e for e in errors if e not in hard]
    if any(o.get('disposition') == 'semantic_pending' for o in validation['occurrences']):
        pending.append('numeric_role_or_scope_unconfirmed')
    return {'hard_errors': list(dict.fromkeys(hard)),
            'semantic_findings': pending,
            'confirmed_conflicts': certain_conflicts,
            'decision': 'conflict' if hard else 'semantic_pending' if pending else 'verified'}


def blocking_fact_errors(findings, *, semantic_approved=False):
    """One pre/post-review boundary; uncertainty is never promoted to conflict.

    Callers may set semantic_approved only for a successful review of the exact
    current draft and authority. Protocol/source conflicts remain blocking.
    """
    return list(dict.fromkeys([
        *findings['hard_errors'],
        *([] if semantic_approved else findings['semantic_findings']),
    ]))
